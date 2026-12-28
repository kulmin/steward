"""`steward root` (`launch.run_root`): where and on what the root session starts, Claude or Codex, its MCP
servers and the owner's, a Codex root's home, login and notes, and no question to the owner."""

import itertools
import json
import os
import subprocess
import tomllib
from pathlib import Path

import pytest
from helpers import steward
from rootfixtures import codex_root_env
from systemfixtures import write_script

from steward import (
    arming,
    cache,
    codexhome,
    config,
    doctor,
    eventread,
    init,
    noask,
    plainargv,
    process,
    safefiles,
)
from steward.config import AGENTS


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
    toml.write_text(text)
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
    for effort in ("medium", "low"):  # as init leaves project.toml, with no effort, then with one
        started = steward("root", "--agent", "codex", cwd=checkout)
        assert started.returncode == 0, started.stderr
        assert f"model_reasoning_effort={effort}\n" in called.read_text()
        toml.write_text(text.replace('codex_effort = ""', 'codex_effort = "low"'))
    cwd, home, *argv = called.read_text().splitlines()
    assert Path(cwd) == project and home == str(codexhome.codex_home(project, "root"))
    assert sorted(os.listdir(home)) == ["AGENTS.md", "auth.json", "owner.config.toml"]
    assert os.readlink(Path(home, "auth.json")) == str(login)
    assert tomllib.loads(Path(home, "owner.config.toml").read_text()) == {"mcp_servers": owners}
    assert argv[:7] == ["--dangerously-bypass-approvals-and-sandbox", *plainargv.NO_SERVERS_CODEX]
    assert argv[argv.index("-p") + 1] == "owner" and "TOKEN" not in json.dumps(argv)
    assert argv[argv.index("-m") + 1] == "gpt-test"
    given = [value for option, value in itertools.pairwise(argv) if option == "-c"]
    assert noask.NO_ASK_CODEX in given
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
