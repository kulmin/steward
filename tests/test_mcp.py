import itertools
import json
import os
import re
import shlex
import subprocess
import tomllib
from pathlib import Path

import pytest
from helpers import CHECKOUT, codex_root_env, steward, write_script

from steward import config, dispatch, events, init, launch, mcp, orcabackend, plain
from steward.config import AGENTS, ConfigError
from steward.dispatch import Refused

# One server of each access, a read one on prod, and one whose header comes from the vault
CATALOG = """
[servers.docs-a]
transport = "http"
url = "https://docs.example/mcp"
access = "docs"
agents = ["claude", "codex"]

[servers.read-a]
transport = "http"
url = "https://read.example/mcp"
auth = "oauth"
access = "read"
environments = ["staging"]
agents = ["claude", "codex"]

[servers.prod-r]
transport = "http"
url = "https://prod-read.example/mcp"
auth = "oauth"
access = "read"
environments = ["prod"]
agents = ["claude", "codex"]

[servers.staging-w]
transport = "stdio"
command = "staging-mcp"
access = "write"
environments = ["staging"]
agents = ["claude", "codex"]

[servers.prod-w]
transport = "stdio"
command = "prod-mcp"
access = "prod-write"
environments = ["prod"]
agents = ["claude", "codex"]

[servers.header-h]
transport = "http"
url = "https://header.example/mcp"
auth = "header"
entries = { Authorization = "header-h" }
access = "docs"
agents = ["claude", "codex"]
"""
ALL = ["docs-a", "read-a", "prod-r", "staging-w", "prod-w", "header-h"]


@pytest.fixture
def catalogued(tmp_path, monkeypatch):
    """Write a project.toml of `[mcp]` text at a root, with the test catalog, and load it."""
    (tmp_path / "catalog.toml").write_text(CATALOG)
    monkeypatch.setattr(mcp, "CATALOG", tmp_path / "catalog.toml")

    def load(text, prefix=""):
        (tmp_path / "project.toml").write_text(f'[secrets]\nagent_prefix = "{prefix}"\n\n{text}')
        return config.load(tmp_path)

    return load


@pytest.mark.parametrize(
    ("role", "server", "rule"),
    [
        ("gate", "staging-w", "a gate has nothing with write or prod-write access"),
        ("author", "prod-w", "an author has no prod-write server"),
        ("investigate", "staging-w", "an investigator has docs and read servers only"),
        ("accept", "prod-r", "acceptance has nothing on prod"),
    ],
)
def test_a_role_set_past_its_hard_limit_refuses_naming_the_server_and_the_rule(
    catalogued, role, server, rule
):
    # DESIGN §7 item 3: steward, not the owner's care, keeps a gate off write servers, an author off
    # prod-write, an investigator on docs and read, and acceptance off prod, its read servers too.
    project = catalogued(
        f"[mcp]\nservers = {json.dumps(ALL)}\n\n[mcp.roles]\n{role} = [{json.dumps(server)}]\n"
    )
    with pytest.raises(ConfigError, match=f"mcp.roles.{role} names {server}, .*: {rule}"):
        mcp.sets(project)


@pytest.mark.parametrize(
    ("text", "said"),
    [
        ('[mcp]\nservers = ["docs-a", "absent"]\n', "mcp.servers names absent, which steward's catalog"),
        (
            '[mcp]\nservers = ["docs-a"]\n\n[mcp.roles]\ngate = ["read-a"]\n',
            "mcp.roles.gate names read-a, which mcp.servers does not select",
        ),
    ],
)
def test_a_server_off_the_catalog_or_the_project_set_refuses(catalogued, text, said):
    with pytest.raises(ConfigError, match=re.escape(said)):
        mcp.sets(catalogued(text))


def test_each_role_project_toml_leaves_unset_gets_its_default_and_a_set_one_exactly_its_own(catalogued):
    # A role [mcp.roles] does not set gets the project's servers its default accesses take, within its limit;
    # one it sets gets those it names, within its limit, even the write a default never adds.
    project = catalogued(f'[mcp]\nservers = {json.dumps(ALL)}\n\n[mcp.roles]\naccept = ["staging-w"]\n')
    names = {role: [server.name for server in servers] for role, servers in mcp.sets(project).items()}
    assert names == {
        "coordinator": ALL,
        "author": ["docs-a", "read-a", "prod-r", "header-h"],
        "gate": ["docs-a", "header-h"],
        "investigate": ["docs-a", "read-a", "prod-r", "header-h"],
        "accept": ["staging-w"],
    }
    # Acceptance's default keeps to its limit too: the prod read server the author and investigator get is not
    # its.
    unset = catalogued(f"[mcp]\nservers = {json.dumps(ALL)}\n")
    assert [server.name for server in mcp.sets(unset)["accept"]] == ["docs-a", "read-a", "header-h"]


def test_a_server_that_reads_the_vault_is_refused_by_name_where_no_prefix_names_its_entries(catalogued):
    # Its entries are named under secrets.agent_prefix, the one group `steward secret` reads: with none, a
    # header server and an env server refuse by name before anything is written.
    with pytest.raises(Refused, match=r"MCP server header-h reads vault entries .* leaves it empty"):
        mcp.rendered(catalogued('[mcp]\nservers = ["header-h"]\n'), "gate", "claude")
    text = mcp.CATALOG.read_text().replace(
        'command = "staging-mcp"\n', 'command = "staging-mcp"\nauth = "env"\nentries = { KEY = "staging" }\n'
    )
    mcp.CATALOG.write_text(text)
    with pytest.raises(Refused, match=r"MCP server staging-w reads vault entries .* leaves it empty"):
        mcp.rendered(catalogued('[mcp]\nservers = ["staging-w"]\n'), "coordinator", "claude")


@pytest.mark.parametrize("agent", AGENTS)
def test_an_http_server_s_header_comes_from_steward_secret_header_at_each_connection_by_entry_name(
    catalogued, agent
):
    # The agent runs the helper at each connection, which prints the header JSON from the vault: the config
    # names the entry alone, as a lane reads it, in `/` (`mcp.IN_ROOT`'s reason), never the value (#389).
    project = catalogued('[mcp]\nservers = ["header-h"]\n', prefix="agents/app/")
    worktree = plain.worktrees_dir(project.root) / "lane_x"
    worktree.mkdir(parents=True)
    argv = mcp.arguments(project, mcp.rendered(project, "gate", agent), agent, worktree)
    if agent == "claude":
        how = json.loads(Path(argv[1]).read_text())["mcpServers"]["header-h"]
        helper = how.pop("headersHelper")
        assert how == {"type": "http", "url": "https://header.example/mcp"}
    else:
        how = tomllib.loads("\n".join(argv[1::2]))["mcp_servers"]["header-h"]
        helper = how.pop("http_headers_helper")
        assert how == {"url": "https://header.example/mcp"}
    named = [f"STEWARD_PROJECT={project.root}", "STEWARD_LANE=lane_x"]
    header = ["secret", "header", "Authorization=agents/app/header-h"]
    assert shlex.split(helper) == ["cd", "/", "&&", "exec", "env", *named, str(mcp.STEWARD), *header]


# Real claude.ai connectors' URLs, as the account's list holds them: Claude Docs, Stripe's bare origin in its
# one exact form, GitHub's with a trailing slash, Hugging Face's and Supabase's with a query; and the other
# forms Claude reads as one endpoint: case, a user, a port, a `\`, a `*` in the user or fragment or one a
# `..` removes, a query on the bare origin, a dot segment after `//`, another scheme's escaped host, and the
# bare origin's exact form followed by a newline, which Claude's caller removes before its matcher runs
ACCEPTED = (
    "https://api.anthropic.com/v1/pages/mcp",
    "https://mcp.stripe.com/",
    "https://api.githubcopilot.com/mcp/",
    "https://huggingface.co/mcp?login",
    "https://mcp.supabase.com/mcp?project_ref=abcdefghijklmnopqrst&read_only=true",
    "HTTPS://user*@Docs-Connector.example:8443\\mcp#*",
    "https://docs-connector.example/x/*/..",
    "https://docs-connector.example?login",
    "https://docs-connector.example//.",
    "mcp+x://%2A.Docs-Connector.example/mcp",
    "https://mcp.stripe.com/\n",
)
# Each entry Claude 2.1.322's matcher admits more than one endpoint by, with the reason steward gives: `*`;
# a `*` in the scheme, host (escaped or fullwidth too), port, path or query; every path that parses to `/`
# with no query, not ending in `/` once tabs and newlines are removed, which it reads as the whole host; and
# an entry that names no network host, as a connector's name or a file URL
WILDCARD, HOST_WIDE = "Claude reads its '*' as a wildcard", "Claude would match every path on this host"
REFUSED = {
    "*": "Claude matches every server by '*'",
    "*\n": "Claude matches every server by '*'",
    "*://docs-connector.example/mcp": WILDCARD,
    "https://*.docs-connector.example/mcp": WILDCARD,
    "https://%2A.docs-connector.example/mcp": WILDCARD,
    "https://\uff0a.docs-connector.example/mcp": WILDCARD,
    "https://docs-connector.example:*/mcp": WILDCARD,
    "https://docs-connector.example/mcp/*": WILDCARD,
    "https://docs-connector.example/mcp?*": WILDCARD,
    "https://docs-connector.example": HOST_WIDE,
    "https://docs-connector.example?": HOST_WIDE,
    "https://docs-connector.example:443": HOST_WIDE,
    "https://docs-connector.example/?": HOST_WIDE,
    "https://docs-connector.example/#f": HOST_WIDE,
    "https://docs-connector.example#f": HOST_WIDE,
    "https://user@docs-connector.example": HOST_WIDE,
    "https://docs-connector.example/ ": HOST_WIDE,
    "https://docs-connector.example/.": HOST_WIDE,
    "https://docs-connector.example/mcp/.%2E": HOST_WIDE,
    "https://docs-connector.example/mcp/.\t.": HOST_WIDE,
    "https://docs-connector.example\\": HOST_WIDE,
    "claude.ai Docs": "it names no network host",
    "file://docs-connector.example/mcp": "it names no network host",
}


@pytest.mark.parametrize("url", [*ACCEPTED, *REFUSED])
def test_a_connector_entry_is_refused_exactly_when_claude_would_match_more_than_one_endpoint_by_it(url):
    # A wider match would admit servers nobody listed, the user config's among them (decision 18); every
    # entry Claude matches as one endpoint is kept, whatever its form.
    reason = launch.refusal(url)
    assert reason is None if url in ACCEPTED else reason.startswith(REFUSED[url])


@pytest.mark.parametrize(
    ("agent", "connectors"),
    [
        ("claude", []),
        ("claude", list(ACCEPTED)),
        ("claude", ["https://docs-connector.example"]),
    ],
)
def test_steward_root_starts_the_coordinator_on_its_set_with_its_config_inside_the_root(
    project, fake_bin, tmp_path, agent, connectors
):
    # The root session gets the coordinator's servers alone, as a lane gets its role's, from a config in the
    # root's own local/, never beside a lane's tree or outside the root, reading the vault as no lane. Claude
    # keeps only the claude.ai connectors project.toml lists (decision 18), by URL, the one key Claude 2.1.322
    # admits a connector by, and with one URL entry it admits every remote server by URL alone, the root's
    # http servers too. `root.started` records the set and those URLs. A connector listed by name, or by a
    # URL Claude matches past its one endpoint, which would admit servers nobody listed, refuses before
    # anything is written.
    toml = project / "project.toml"
    text = toml.read_text().replace('agent_prefix = ""', 'agent_prefix = "agents/app/"')
    text = text.replace("servers = []", 'servers = ["dokploy-staging", "cloudflare"]', 1)
    toml.write_text(text.replace("connectors = []", f"connectors = {json.dumps(connectors)}", 1))
    argv_file, env_file = tmp_path / "argv", tmp_path / "env"
    write_script(fake_bin / agent, f'printf "%s\\n" "$@" > "{argv_file}"; env > "{env_file}"')
    started = steward("root", "--agent", agent, cwd=project)
    logged = [json.loads(line) for day in events.log_files(project) for line in day.read_text().splitlines()]
    if connectors and connectors[0] in REFUSED:
        assert started.returncode == 1
        assert f"lists {connectors[0]!r}: {HOST_WIDE}." in started.stderr
        assert "a bare origin ending in '/', as 'https://mcp.stripe.com/'" in started.stderr
        assert not argv_file.exists() and "root.started" not in [event["kind"] for event in logged]
        assert not (project / "local" / "root.mcp.json").exists()
        return
    assert started.returncode == 0, started.stderr
    argv = argv_file.read_text().splitlines()
    (event,) = [event for event in logged if event["kind"] == "root.started"]
    assert event["data"] == {
        "agent": agent,
        "mcp": ["dokploy-staging", "cloudflare"],
        "connectors": connectors,
    }
    config = Path(argv[argv.index("--mcp-config") + 1])
    assert config == project / "local" / "root.mcp.json"
    servers = json.loads(config.read_text())["mcpServers"]
    assert servers["dokploy-staging"]["env"] == {"STEWARD_PROJECT": str(project)}  # as no lane
    settings = json.loads(argv[argv.index("--settings") + 1])
    assert settings["allowedMcpServers"] == [
        {"serverName": "dokploy-staging"},
        {"serverUrl": "https://mcp.cloudflare.com/mcp"},
        *({"serverUrl": url} for url in connectors),
    ]
    kept = bool(connectors)
    assert settings["disableClaudeAiConnectors"] is not kept and ("--strict-mcp-config" in argv) is not kept
    assert "--no-chrome" in argv
    assert "CLAUDE_CODE_AUTO_CONNECT_IDE=0" in env_file.read_text().splitlines()


def test_a_codex_root_starts_as_a_codex_orca_lane_at_the_root_on_a_home_of_its_own(
    project, fake_bin, tmp_path
):
    # C3 (#516): Codex skips the user config that would bring in its servers, model and effort only on a home
    # that holds none of it, so the root runs on one in its own local/, whose login is a link to the owner's,
    # never a copy that a refresh would sign out. It starts as a Codex Orca lane does: the coordinator's set
    # alone, the features that bring in servers off, the question tools off, the server the root's tracked
    # .codex/config.toml names disabled, project.toml's model and effort, and the root trusted by the one
    # override that writes no trust record; at the root, whatever the cwd, so that trust is where it runs.
    # `root.started` names the set and the server Codex adds of its own. A restart keeps the link.
    toml = project / "project.toml"
    text = toml.read_text().replace('agent_prefix = ""', 'agent_prefix = "agents/app/"')
    text = text.replace("servers = []", 'servers = ["dokploy-staging", "cloudflare"]', 1)
    text = text.replace('codex_model = ""', 'codex_model = "gpt-test"', 1)
    toml.write_text(re.sub(r"codex_effort = \"\w+\"", 'codex_effort = "low"', text, count=1))
    with (project / ".codex" / "config.toml").open("a") as tracked:
        tracked.write('\n[mcp_servers.tracked]\nurl = "https://tracked.example/mcp"\n')
    login = Path.home() / ".codex" / "auth.json"
    called = tmp_path / "called"
    write_script(fake_bin / "codex", f'{{ pwd; printf "%s\\n" "$CODEX_HOME" "$@"; }} > "{called}"')
    checkout = project / "src" / "app"
    checkout.mkdir(parents=True)
    for _ in range(2):
        started = steward("root", "--agent", "codex", cwd=checkout)
        assert started.returncode == 0, started.stderr
    cwd, home, *argv = called.read_text().splitlines()
    assert Path(cwd) == project and home == str(orcabackend.codex_home(project, "root"))
    assert sorted(os.listdir(home)) == ["AGENTS.md", "auth.json"]
    assert os.readlink(Path(home, "auth.json")) == str(login)
    assert argv[:7] == ["--dangerously-bypass-approvals-and-sandbox", *plain.NO_SERVERS_CODEX]
    assert argv[argv.index("-m") + 1] == "gpt-test"
    given = [value for option, value in itertools.pairwise(argv) if option == "-c"]
    assert dispatch.NO_ASK_CODEX in given and "model_reasoning_effort=low" in given
    trusted = tomllib.loads(next(setting for setting in given if setting.startswith("projects=")))
    assert trusted["projects"][str(project)] == {"trust_level": "trusted"}
    overrides = tomllib.loads("\n".join(setting for setting in given if setting.startswith("mcp_servers.")))
    assert list(overrides["mcp_servers"]) == ["dokploy-staging", "cloudflare", "tracked"]
    assert overrides["mcp_servers"]["tracked"] == {"enabled": False, "url": "http://127.0.0.1:9/"}
    assert "STEWARD_LANE" not in json.dumps(overrides)
    logged = [json.loads(line) for day in events.log_files(project) for line in day.read_text().splitlines()]
    recorded = {"agent": "codex", "mcp": ["dokploy-staging", "cloudflare"], "connectors": []}
    assert [event["data"] for event in logged if event["kind"] == "root.started"] == 2 * [
        {**recorded, "agent_mcp": ["codex_tui"]}
    ]


def test_the_memory_export_holds_the_index_and_every_note_whole_and_nothing_else(project):
    # C7 (#524): a Codex root knows the project's facts as a Claude root does, from the notes in memory/: the
    # index first, then each note, whole and as its bytes. What is no note is left out: a folder init moved a
    # machine's notes aside into, a Syncthing conflict copy (doctor names both), a link, which could lead to
    # any file, and a file not named *.md.
    memory = project / "memory"
    notes = {
        "MEMORY.md": b"- [Early](1-early.md) \xe2\x80\x94 hook\n- [Fact](fact.md)\n",
        "1-early.md": b"---\nname: early\n---\n\nsorts before the index, \xff kept\n",
        "fact.md": b"---\nname: fact\n---\n\nno newline at its end",
    }
    for name, body in notes.items():
        (memory / name).write_bytes(body)
    (memory / "unmerged-host-2026-11-15").mkdir()
    (memory / "unmerged-host-2026-11-15" / "aside.md").write_text("ASIDE")
    (memory / "fact.sync-conflict-20261115-120000-ABCDEFG.md").write_text("CONFLICT")
    (project / "outside.md").write_text("OUTSIDE")
    (memory / "linked.md").symlink_to(project / "outside.md")
    (memory / "draft.txt").write_text("DRAFT")
    exported = steward("memory", "export", cwd=project)
    assert exported.returncode == 0, exported.stderr
    path = orcabackend.codex_home(project, "root") / "AGENTS.md"
    assert exported.stdout == f"exported: 3 notes from {memory} to {path}\n"
    _, *sections = path.read_bytes().split(b"\n## ")
    ended = {name: body if body.endswith(b"\n") else body + b"\n" for name, body in notes.items()}
    assert sections == [name.encode() + b"\n\n" + body for name, body in ended.items()]


def test_the_memory_export_writes_the_root_s_codex_home_alone_never_the_owner_s_or_through_a_link(
    project, isolated_env
):
    # It writes only the home steward made in the root, whatever CODEX_HOME says, and replaces a link planted
    # in its file's place rather than writing through it to the owner's Codex home, which stays as it was.
    owner = isolated_env / ".codex"
    (owner / "AGENTS.md").write_text("the owner's own")
    home = orcabackend.codex_home(project, "root")
    home.mkdir(parents=True)
    (home / "AGENTS.md").symlink_to(owner / "AGENTS.md")
    (project / "memory" / "fact.md").write_text("a fact")
    before = {path: path.read_bytes() for path in owner.iterdir()}
    exported = steward("memory", "export", cwd=project, env={"CODEX_HOME": str(owner)})
    assert exported.returncode == 0, exported.stderr
    assert {path: path.read_bytes() for path in owner.iterdir()} == before
    assert not (home / "AGENTS.md").is_symlink() and b"a fact" in (home / "AGENTS.md").read_bytes()


def test_a_codex_root_starts_on_the_notes_as_they_are_at_each_start(project, fake_bin, tmp_path):
    # `steward root --agent codex` exports before it launches, so a note saved between two starts is in the
    # second one's instructions, never only in a stale export.
    seen = tmp_path / "seen"
    session = f'cat "$CODEX_HOME/AGENTS.md" >> "{seen}"; echo END >> "{seen}"'
    write_script(fake_bin / "codex", f'[ "$1" = --version ] && exit\n{session}')  # as Codex: no session
    (project / "memory" / "MEMORY.md").write_text("- [First](first.md)\n")
    (project / "memory" / "first.md").write_text("FIRST FACT\n")
    assert steward("root", "--agent", "codex", cwd=project).returncode == 0
    (project / "memory" / "second.md").write_text("SECOND FACT\n")
    started = steward("root", "--agent", "codex", cwd=project)
    assert started.returncode == 0, started.stderr
    first, second, _ = seen.read_text().split("END\n")
    assert "FIRST FACT" in first and "SECOND FACT" not in first
    assert "FIRST FACT" in second and "SECOND FACT" in second


@pytest.mark.parametrize("cause", ["override", "no memory"])
def test_a_codex_root_starts_on_the_notes_or_not_at_all(project, fake_bin, tmp_path, cause):
    # Codex loads AGENTS.override.md in place of the home's AGENTS.md, so a root started beside one would run
    # without the notes: the export refuses, naming it. That refusal, or an error of the export's own (here
    # memory/ gone), stops the root before Codex starts.
    called = tmp_path / "called"
    write_script(fake_bin / "codex", f'touch "{called}"')
    home = orcabackend.codex_home(project, "root")
    if cause == "override":
        home.mkdir(parents=True)
        named = home / "AGENTS.override.md"
        named.write_text("standing orders")
    else:
        named = project / "memory"
        named.rename(tmp_path / "aside")
    started = steward("root", "--agent", "codex", cwd=project)
    assert started.returncode == 1 and not called.exists()
    assert started.stderr.startswith("steward root: ") and str(named) in started.stderr


def test_a_codex_root_started_inside_a_codex_root_runs_on_the_owner_s_login(project, tmp_path):
    # The second root finds the owner's home, never the first's (#517): its home's link is to the owner's
    # login, as the first made it, so it starts, on that home.
    inside = codex_root_env(project, tmp_path / "first")
    again = codex_root_env(project, tmp_path / "second", env=inside)
    home = orcabackend.codex_home(project, "root")
    assert again["CODEX_HOME"] == inside["CODEX_HOME"] == str(home)
    assert os.readlink(home / "auth.json") == str(Path.home() / ".codex" / "auth.json")


def test_a_codex_root_never_runs_on_a_login_that_is_no_link_to_the_owner_s(project, fake_bin, tmp_path):
    # A file in the link's place is a copy of a login, or another one, which steward neither deletes nor runs
    # on: the start is refused before Codex runs or the start is recorded.
    home = orcabackend.codex_home(project, "root")
    home.mkdir(parents=True)
    (home / "auth.json").write_text('{"tokens": "a copy"}')
    called = tmp_path / "called"
    write_script(fake_bin / "codex", f'touch "{called}"')
    started = steward("root", "--agent", "codex", cwd=project)
    assert started.returncode == 1
    assert f"{home / 'auth.json'} is no link to the owner's Codex login" in started.stderr
    assert not called.exists() and (home / "auth.json").read_text() == '{"tokens": "a copy"}'
    logged = [json.loads(line) for day in events.log_files(project) for line in day.read_text().splitlines()]
    assert "root.started" not in [event["kind"] for event in logged]


@pytest.mark.parametrize("backend", ["plain", "orca"])
def test_a_codex_root_on_the_plain_backend_says_nothing_will_wake_it_and_still_starts(
    project, fake_bin, tmp_path, backend
):
    # DESIGN §2 Known limits: Orca's nudge wakes an idle Codex root with no inbox waiter (C1), and on plain
    # nothing does, so a plain one says so, and how to run it on Orca, as it starts.
    toml = project / "project.toml"
    toml.write_text(toml.read_text().replace('backend = "auto"', f'backend = "{backend}"', 1))
    called = tmp_path / "called"
    write_script(fake_bin / "codex", f'touch "{called}"')
    started = steward("root", "--agent", "codex", cwd=project)
    assert started.returncode == 0 and called.exists(), started.stderr
    notice = "where nothing wakes an idle Codex: it drains only when a turn starts"
    assert (notice in started.stderr) is (backend == "plain")
    if backend == "plain":
        assert "start it in the root's Orca terminal with dispatch.backend auto or orca" in started.stderr


@pytest.mark.parametrize("agent", AGENTS)
def test_no_root_launch_can_put_a_question_to_the_owner_whatever_its_guard_files_or_its_cwd(
    project, fake_bin, tmp_path, agent
):
    # #448: the root session's agent may never ask the owner. A root without its guard files (one made
    # before #448), started from a repo's checkout, its own git root, where Claude would not read the root's
    # file anyway, still launches with the question tool denied on its own command line.
    for name in dispatch.NO_ASK_FILES.values():
        (project / name).unlink(missing_ok=True)
    argv_file = tmp_path / "argv"
    write_script(fake_bin / agent, f'printf "%s\\n" "$@" > "{argv_file}"')
    checkout = project / "src" / "app"
    checkout.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(checkout)], check=True)
    started = steward("root", "--agent", agent, cwd=checkout)
    assert started.returncode == 0, started.stderr
    # It writes both, for a session started there without those flags, and says what Codex's gives (#593)
    assert started.stderr.count("has full access to this machine") == 1
    assert all(guarded for guarded, _ in init.guard_root(project, write=False).values())
    argv = argv_file.read_text().splitlines()
    if agent == "claude":
        settings = json.loads(argv[argv.index("--settings") + 1])
        assert settings["permissions"] == dispatch.NO_ASK_CLAUDE["permissions"]
    else:
        assert argv[argv.index(dispatch.NO_ASK_CODEX) - 1] == "-c"


@pytest.mark.parametrize("agent", AGENTS)
def test_a_stdio_server_starts_in_the_root_directory_never_in_the_lane_s_worktree(catalogued, agent):
    # The agent starts it outside the lane's sandbox, in its own cwd unless told otherwise: in the worktree,
    # `npx` would run a package the lane put in its node_modules, with the server's vault entries.
    mcp.CATALOG.write_text(mcp.CATALOG.read_text().replace('command = "staging-mcp"', 'command = "pwd"'))
    project = catalogued('[mcp]\nservers = ["staging-w"]\n')
    worktree = plain.worktrees_dir(project.root) / "lane_x"
    worktree.mkdir(parents=True)
    argv = mcp.arguments(project, mcp.rendered(project, "coordinator", agent), agent, worktree)
    if agent == "claude":
        how = json.loads(Path(argv[1]).read_text())["mcpServers"]["staging-w"]
    else:
        how = tomllib.loads("\n".join(argv[1::2]))["mcp_servers"]["staging-w"]
    started = subprocess.run([how["command"], *how["args"]], cwd=worktree, capture_output=True, check=True)
    assert started.stdout == b"/\n"


def test_mcp_render_gives_each_agent_exactly_the_role_s_servers_with_vault_entry_names_only(project):
    # Decision 17's catalog: the author's set is dokploy-staging alone, though the project selects two more.
    # Its key reaches the server through `steward secret run` by its entry's name, so neither the Claude
    # config nor Codex's overrides hold anything but these names and paths.
    toml = project / "project.toml"
    text = toml.read_text().replace('agent_prefix = ""', 'agent_prefix = "agents/app/"')
    text = text.replace("servers = []", 'servers = ["cloudflare", "dokploy-staging", "dokploy-prod"]')
    toml.write_text(re.sub(r"(?m)^\[mcp\.roles\].*$", '[mcp.roles]\nauthor = ["dokploy-staging"]', text))
    worktree = plain.worktrees_dir(project) / "lane_x"
    entries = ["DOKPLOY_API_KEY=agents/app/dokploy-staging", "DOKPLOY_URL=agents/app/dokploy-staging:URL"]
    expected = {
        "command": "/bin/sh",
        "args": [
            *mcp.IN_ROOT,
            str(CHECKOUT / "bin" / "steward"),
            "secret",
            "run",
            "--env",
            entries[0],
            "--env",
            entries[1],
            "--",
            "npx",
            "-y",
            "@dokploy/mcp",
        ],
        "env": {"STEWARD_PROJECT": str(project), "STEWARD_LANE": "lane_x"},
    }

    def render(agent):
        result = steward(
            "mcp", "render", "--agent", agent, "--role", "author", "--worktree", worktree, cwd=project
        )
        assert result.returncode == 0, result.stderr
        return shlex.split(result.stdout)

    claude = render("claude")
    assert claude == ["--mcp-config", f"{worktree}.mcp.json"]
    written = json.loads((plain.worktrees_dir(project) / "lane_x.mcp.json").read_text())
    assert written == {"mcpServers": {"dokploy-staging": {"type": "stdio", **expected}}}
    codex = render("codex")
    assert codex[::2] == ["-c"] * (len(codex) // 2)
    assert tomllib.loads("\n".join(codex[1::2])) == {"mcp_servers": {"dokploy-staging": expected}}
    listed = steward("mcp", "list", "--role", "coordinator", cwd=project)
    assert listed.stdout.splitlines() == [
        "cloudflare  prod-write  prod  claude,codex",
        "dokploy-staging  write  staging  claude,codex",
        "dokploy-prod  prod-write  prod  claude,codex",
    ]
