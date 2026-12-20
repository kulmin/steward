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

from steward import (
    arming,
    cache,
    codexhome,
    config,
    dispatch,
    doctor,
    eventread,
    init,
    mcp,
    noask,
    plainargv,
    process,
    safefiles,
)
from steward.config import AGENTS, ConfigError
from steward.refusals import Refused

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
    worktree = dispatch.worktrees_dir(project.root) / "lane_x"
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


def test_steward_root_starts_the_coordinator_at_the_root_on_the_owners_servers_and_its_set_from_inside_it(
    project, fake_bin, tmp_path
):
    # #648: the root session gets every server and claude.ai connector a plain `claude` at the root gets, the
    # project's .mcp.json and the owner's user servers among them, so nothing bounds it to a list: no
    # --strict-mcp-config, allowedMcpServers or disableClaudeAiConnectors, which a lane keeps
    # (`mcp.claude_flags`). It starts at the root, as a restart's `--again` does too, whatever the cwd, so
    # never on the .mcp.json a repo checkout tracks, which lanes change. The coordinator's set comes on top,
    # from a config in the root's own local/, never beside a lane's tree or outside the root, reading the
    # vault as no lane. Claude in Chrome's server, the IDE's and the question tool stay off. It approves every
    # project .mcp.json server it reads itself, the root's own and those in any folder above it, so an
    # unattended restart never stops at Claude's dialog for a new one.
    # `root.started` records the set.
    toml = project / "project.toml"
    text = toml.read_text().replace('agent_prefix = ""', 'agent_prefix = "agents/app/"')
    toml.write_text(text.replace("servers = []", 'servers = ["dokploy-staging", "cloudflare"]', 1))
    argv_file, env_file = tmp_path / "argv", tmp_path / "env"
    write_script(fake_bin / "claude", f'{{ pwd; printf "%s\\n" "$@"; }} > "{argv_file}"; env > "{env_file}"')
    checkout = project / "src" / "app"
    checkout.mkdir(parents=True)
    for again in (["--again", "session-1"], []):
        started = steward("root", "--agent", "claude", *again, cwd=checkout)
        assert started.returncode == 0, started.stderr
        assert Path(argv_file.read_text().splitlines()[0]) == project
    argv = argv_file.read_text().splitlines()[1:]
    logged = [
        json.loads(line) for day in eventread.log_files(project) for line in day.read_text().splitlines()
    ]
    event = [event for event in logged if event["kind"] == "root.started"][-1]
    assert event["data"] == {"agent": "claude", "mcp": ["dokploy-staging", "cloudflare"]}
    path = project / "local" / "root.mcp.json"
    assert argv == [
        "--mcp-config",
        str(path),
        "--no-chrome",
        "--settings",
        json.dumps({**noask.NO_ASK_CLAUDE, "enableAllProjectMcpServers": True}),
    ]
    servers = json.loads(path.read_text())["mcpServers"]
    assert list(servers) == ["dokploy-staging", "cloudflare"]
    assert servers["dokploy-staging"]["env"] == {"STEWARD_PROJECT": str(project)}  # as no lane
    assert "CLAUDE_CODE_AUTO_CONNECT_IDE=0" in env_file.read_text().splitlines()


def test_a_codex_root_starts_at_the_root_on_a_home_of_its_own_with_the_servers_a_plain_codex_gets_there(
    project, fake_bin, tmp_path
):
    # C3 (#516): Codex skips the user config that would bring in its servers, model and effort only on a home
    # that holds none of it, so the root runs on one in its own local/, whose login is a link to the owner's,
    # never a copy that a refresh would sign out. It starts as a Codex Orca lane does: the coordinator's set,
    # the features that bring in servers off, the question tools off, project.toml's model and effort, and
    # the root trusted by the one override that writes no trust record; at the root, whatever the cwd, so
    # that trust is where it runs. Unlike a lane it gets the servers a plain `codex` at the root gets (#649):
    # the owner's user servers, from a profile in its home rewritten at each start, never in argv, where a
    # token of theirs would show, and those the root's .codex/config.toml names, left on, also one no `-c`
    # override could reach. A user server named as one of the set loses to the set's. `root.started` names
    # the set and the server Codex adds of its own. A restart keeps the link. An owner's config steward cannot
    # read as TOML, as Codex may read it (TOML 1.1), never stops the root: it starts without those servers
    # and says why, as doctor does while that root runs, though the project's lanes start Claude
    # (`dispatch.agent`). A root .codex server named as one of the set refuses the start.
    toml = project / "project.toml"
    text = toml.read_text().replace('agent_prefix = ""', 'agent_prefix = "agents/app/"')
    text = text.replace("servers = []", 'servers = ["dokploy-staging", "cloudflare"]', 1)
    text = text.replace('codex_model = ""', 'codex_model = "gpt-test"', 1)
    toml.write_text(re.sub(r"codex_effort = \"\w+\"", 'codex_effort = "low"', text, count=1))
    with (project / ".codex" / "config.toml").open("a") as tracked:
        tracked.write(
            '\n[mcp_servers.tracked]\nurl = "https://tracked.example/mcp"\n'
            '[mcp_servers."my.server"]\ncommand = "mine"\n'
        )
    owners = {
        "mine": {
            "command": "my-mcp",
            "args": ["-v"],
            "env": {"TOKEN": 't\u00e9 "x"'},
            "startup_timeout_sec": 2.5,
        },
        "my.remote": {"url": "https://mine.example/mcp", "enabled": False, "tools": {"a b": {"n": 1}}},
    }
    login = Path.home() / ".codex" / "auth.json"
    login.with_name("config.toml").write_text(
        'model = "o"\n[mcp_servers.mine]\ncommand = "my-mcp"\nargs = ["-v"]\n'
        'env = { TOKEN = "t\u00e9 \\"x\\"" }\nstartup_timeout_sec = 2.5\n'
        '[mcp_servers."my.remote"]\nurl = "https://mine.example/mcp"\nenabled = false\n'
        '[mcp_servers."my.remote".tools."a b"]\nn = 1\n'
        '[mcp_servers.dokploy-staging]\nurl = "https://other.example"\n'
    )
    called = tmp_path / "called"
    write_script(fake_bin / "codex", f'{{ pwd; printf "%s\\n" "$CODEX_HOME" "$@"; }} > "{called}"')
    checkout = project / "src" / "app"
    checkout.mkdir(parents=True)
    stale = codexhome.codex_home(project, "root") / "owner.config.toml"
    stale.parent.mkdir(parents=True)
    stale.write_text('mcp_servers.stale = {url = "https://stale.example"}\n')
    for _ in range(2):
        started = steward("root", "--agent", "codex", cwd=checkout)
        assert started.returncode == 0, started.stderr
    cwd, home, *argv = called.read_text().splitlines()
    assert Path(cwd) == project and home == str(codexhome.codex_home(project, "root"))
    assert sorted(os.listdir(home)) == ["AGENTS.md", "auth.json", "owner.config.toml"]
    assert os.readlink(Path(home, "auth.json")) == str(login)
    assert tomllib.loads(Path(home, "owner.config.toml").read_text()) == {"mcp_servers": owners}
    assert argv[:7] == ["--dangerously-bypass-approvals-and-sandbox", *plainargv.NO_SERVERS_CODEX]
    assert argv[argv.index("-p") + 1] == "owner" and "TOKEN" not in json.dumps(argv)
    assert argv[argv.index("-m") + 1] == "gpt-test"
    given = [value for option, value in itertools.pairwise(argv) if option == "-c"]
    assert noask.NO_ASK_CODEX in given and "model_reasoning_effort=low" in given
    trusted = tomllib.loads(next(setting for setting in given if setting.startswith("projects=")))
    assert trusted["projects"][str(project)] == {"trust_level": "trusted"}
    overrides = tomllib.loads("\n".join(setting for setting in given if setting.startswith("mcp_servers.")))
    assert list(overrides["mcp_servers"]) == ["dokploy-staging", "cloudflare"]
    assert "STEWARD_LANE" not in json.dumps(overrides)
    logged = [
        json.loads(line) for day in eventread.log_files(project) for line in day.read_text().splitlines()
    ]
    recorded = {"agent": "codex", "mcp": ["dokploy-staging", "cloudflare"]}
    assert [event["data"] for event in logged if event["kind"] == "root.started"] == 2 * [
        {**recorded, "agent_mcp": ["codex_tui"]}
    ]
    unreadable = '[mcp_servers.t]\ncommand = "x"\nenv = { A = "b"\n'
    login.with_name("config.toml").write_text(unreadable)
    with pytest.raises(tomllib.TOMLDecodeError) as error:
        tomllib.loads(unreadable)
    unread = (
        f"the owner's Codex config, {login.with_name('config.toml')}, gives a Codex root none of its MCP"
        f" servers, as steward cannot read it as TOML: {error.value}"
    )
    started = steward("root", "--agent", "codex", cwd=checkout)
    assert started.returncode == 0 and f"steward root: {unread}" in started.stderr.splitlines()
    assert Path(home, "owner.config.toml").read_text() == ""
    # The root on record, as if it still ran: the fake codex it exec'd ended at once.
    running = {**arming.recorded(project), "pid": os.getpid(), "started": process.start_time(os.getpid())}
    assert running["agent"] == "codex" and config.load(project).agent == "claude"
    record = cache.monitors_dir(project) / arming.ROOT
    safefiles.replace(record, json.dumps(running), top=safefiles.local_dir(project))
    report = doctor.diagnose(str(project), dict(os.environ), project)
    assert [
        (check["status"], check["detail"]) for check in report["checks"] if check["name"] == "codex.owner"
    ] == [("WARN", unread)]
    with (project / ".codex" / "config.toml").open("a") as tracked:
        tracked.write('[mcp_servers.dokploy-staging]\nurl = "u"\n')
    refused = steward("root", "--agent", "codex", cwd=checkout)
    assert refused.returncode == 1 and "the root holds .codex/config.toml" in refused.stderr
    assert "dokploy-staging" in refused.stderr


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
    path = codexhome.codex_home(project, "root") / "AGENTS.md"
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
    home = codexhome.codex_home(project, "root")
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
    home = codexhome.codex_home(project, "root")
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
    home = codexhome.codex_home(project, "root")
    assert again["CODEX_HOME"] == inside["CODEX_HOME"] == str(home)
    assert os.readlink(home / "auth.json") == str(Path.home() / ".codex" / "auth.json")


def test_a_codex_root_never_runs_on_a_login_that_is_no_link_to_the_owner_s(project, fake_bin, tmp_path):
    # A file in the link's place is a copy of a login, or another one, which steward neither deletes nor runs
    # on: the start is refused before Codex runs or the start is recorded.
    home = codexhome.codex_home(project, "root")
    home.mkdir(parents=True)
    (home / "auth.json").write_text('{"tokens": "a copy"}')
    called = tmp_path / "called"
    write_script(fake_bin / "codex", f'touch "{called}"')
    started = steward("root", "--agent", "codex", cwd=project)
    assert started.returncode == 1
    assert f"{home / 'auth.json'} is no link to the owner's Codex login" in started.stderr
    assert not called.exists() and (home / "auth.json").read_text() == '{"tokens": "a copy"}'
    logged = [
        json.loads(line) for day in eventread.log_files(project) for line in day.read_text().splitlines()
    ]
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
    for name in noask.NO_ASK_FILES.values():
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
        assert settings["permissions"] == noask.NO_ASK_CLAUDE["permissions"]
    else:
        assert argv[argv.index(noask.NO_ASK_CODEX) - 1] == "-c"


def test_a_server_reads_only_vault_fields_that_steward_secret_set_writes(catalogued):
    # Moving a server into the vault never needs the KeePassXC app (#661): an entry reading a field `secret
    # set` never writes refuses the catalog, naming the field. The shipped catalog's `URL` loads, as each
    # render of it shows.
    text = mcp.CATALOG.read_text().replace('"header-h" }', '"header-h", Other = "header-h:Notes" }')
    mcp.CATALOG.write_text(text)
    with pytest.raises(ConfigError, match=r"header-h.entries read Notes, which `steward secret set` never"):
        mcp.catalog()


@pytest.mark.parametrize("agent", AGENTS)
def test_a_stdio_server_starts_in_the_root_directory_never_in_the_lane_s_worktree(catalogued, agent):
    # The agent starts it outside the lane's sandbox, in its own cwd unless told otherwise: in the worktree,
    # `npx` would run a package the lane put in its node_modules, with the server's vault entries.
    mcp.CATALOG.write_text(mcp.CATALOG.read_text().replace('command = "staging-mcp"', 'command = "pwd"'))
    project = catalogued('[mcp]\nservers = ["staging-w"]\n')
    worktree = dispatch.worktrees_dir(project.root) / "lane_x"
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
    worktree = dispatch.worktrees_dir(project) / "lane_x"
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
    written = json.loads((dispatch.worktrees_dir(project) / "lane_x.mcp.json").read_text())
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
