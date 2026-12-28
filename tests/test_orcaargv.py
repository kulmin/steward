"""What an Orca lane's agent runs (`orcaargv`): Claude or Codex on its role's servers alone, each server a
checkout's Codex config names disabled, and Codex on a home of its own (`codexhome`), against the fake
`orca-ide` (`fakeorca.py`)."""

import itertools
import json
import os
import shlex
import tomllib
from pathlib import Path

import orcafixtures
import pytest
from helpers import steward
from lanefixtures import git
from orcafixtures import author_set, commands, data_of, flag, orca_calls

from steward import blobs, codexhome, dispatch, noask, plainargv, refusals

# The fixtures of the Orca lane tests
lab = orcafixtures.lab


def settings(argv):
    """The values of a Codex argv's `-c` options."""
    return [value for option, value in itertools.pairwise(argv) if option == "-c"]


def test_a_claude_orca_lane_runs_on_its_role_s_servers_alone_in_the_permission_mode_orca_gives(lab):
    # B5 (#389): the start opens the lane's terminal at its worktree running `steward launch`, which execs
    # the lane's recorded launch: the permission mode Orca gives the agents it launches, kept, with only a
    # plain lane's MCP isolation added (the role's config alone, strict, the allowedMcpServers guard, no
    # Chrome, and an environment that keeps out the IDE's server, which interactive Claude adds past them),
    # and the model and effort, which Orca refuses with `--terminal`. It reads the user's settings alone, so
    # nothing the checkout's .claude/ holds can bring the IDE's server back, ask past bypass or turn its
    # hooks off. Orca dispatches into that terminal and starts no agent of its own. The project selects two
    # servers; the author's set is one of them.
    author_set(lab)
    lab.set_behaviour("exec sleep 60")
    lane = lab.started("--kind", "author", "--model", "opus", "--effort", "high")
    call = lab.wait(lambda: lab.call(1), what="the agent", lane=lane)
    argv, worktree = call["argv"], data_of(lab, lane, "lane.started")["worktree"]
    assert data_of(lab, lane, "lane.started")["mcp"] == ["dokploy-staging"]
    assert argv[:3] == ["--dangerously-skip-permissions", "--setting-sources", "user"]
    assert argv[3:7] == ["--model", "opus", "--effort", "high"]
    assert "--permission-mode" not in argv and "--allowedTools" not in argv and "-p" not in argv
    assert flag(argv, "--mcp-config") == f"{worktree}.mcp.json"
    assert list(json.loads(Path(flag(argv, "--mcp-config")).read_text())["mcpServers"]) == ["dokploy-staging"]
    assert "--strict-mcp-config" in argv and "--no-chrome" in argv
    settings = json.loads(flag(argv, "--settings"))
    assert settings["allowedMcpServers"] == [{"serverName": "dokploy-staging"}]
    assert (
        settings["disableClaudeAiConnectors"] is True
        and settings["permissions"] == noask.NO_ASK_CLAUDE["permissions"]
        and "enableAllProjectMcpServers" not in settings  # the root's alone (#648)
    )
    assert call["env"]["CLAUDE_CODE_AUTO_CONNECT_IDE"] == "0" and call["cwd"] == worktree
    assert call["stdin"] == blobs.get(lab.root, data_of(lab, lane, "lane.started")["brief"]).decode()
    assert not Path(worktree, ".claude").exists()  # no guard file in its tree: the deny is on its launch
    (create,) = [entry["argv"] for entry in orca_calls(lab) if entry["argv"][:2] == ["terminal", "create"]]
    assert flag(create, "--worktree") == f"path:{worktree}"
    assert shlex.split(flag(create, "--command"))[-3:] == ["launch", "--role", "author"]
    start = next(entry["argv"] for entry in orca_calls(lab) if "worker-start" in entry["argv"])
    assert flag(start, "--terminal") == data_of(lab, lane, "lane.dispatched")["terminal"]
    assert not {"--agent", "--model", "--effort"} & set(start)
    assert len(list(lab.calls.iterdir())) == 1  # no second agent
    # A lane that runs `steward launch` itself gets its own recorded launch, as its own kind alone.
    other = steward("launch", "--role", "gate", cwd=worktree, env={"ORCA_WORKTREE_ID": f"repo::{worktree}"})
    assert (
        other.returncode == 1 and f"lane {lane} launches as its kind, author, never as gate" in other.stderr
    )


def test_a_codex_orca_lane_runs_on_its_role_s_servers_alone_on_a_home_of_its_own(lab):
    # C2 (#514): as a Claude Orca lane, the start opens the lane's terminal running `steward launch`, which
    # execs its recorded launch: Orca's permission flag kept, the features that bring in servers off, the
    # role's servers alone, the question tools off on the launch rather than by a guard file in its tree, the
    # worktree trusted by the one override that skips Codex's trust dialog and writes no trust record, and
    # the model and effort. It runs on a home of the lane's own in the root, whose login is
    # a link to the owner's, never a copy, and which holds no user config: no server of the owner's, which a
    # Codex root gets (#649). Orca dispatches into that terminal once it names the agent codex at its prompt,
    # and starts no agent of its own.
    author_set(lab)
    Path(os.environ["HOME"], ".codex", "config.toml").write_text('[mcp_servers.mine]\ncommand = "my-mcp"\n')
    lab.set_behaviour("exec sleep 60")
    lane = lab.started("--kind", "author", "--agent", "codex", "--model", "gpt-test")
    call = lab.wait(lambda: lab.call(1), what="the agent", lane=lane)
    argv, started = call["argv"], data_of(lab, lane, "lane.started")
    worktree, home = started["worktree"], codexhome.codex_home(lab.root, lane)
    assert (started["mcp"], started["agent_mcp"]) == (["dokploy-staging"], ["codex_tui"])
    assert argv[:7] == ["--dangerously-bypass-approvals-and-sandbox", *plainargv.NO_SERVERS_CODEX]
    assert "-p" not in argv  # no profile: the owner's servers stay out
    given = settings(argv)
    servers = {setting.split(".")[1] for setting in given if setting.startswith("mcp_servers.")}
    assert servers == {"dokploy-staging"} and noask.NO_ASK_CODEX in given
    assert "model_reasoning_effort=high" in given and flag(argv, "-m") == "gpt-test"
    trusted = tomllib.loads(next(setting for setting in given if setting.startswith("projects=")))
    assert trusted["projects"][worktree] == {"trust_level": "trusted"}
    assert call["env"]["CODEX_HOME"] == str(home) and call["cwd"] == worktree
    assert os.listdir(home) == ["auth.json"]  # no user config
    assert os.readlink(home / "auth.json") == str(Path(os.environ["HOME"], ".codex", "auth.json"))
    assert call["stdin"] == blobs.get(lab.root, started["brief"]).decode()
    assert not Path(worktree, ".codex").exists()  # no guard file in its tree: the deny is on its launch
    (create,) = [entry["argv"] for entry in orca_calls(lab) if entry["argv"][:2] == ["terminal", "create"]]
    assert shlex.split(flag(create, "--command"))[-3:] == ["launch", "--role", "author"]
    start = next(entry["argv"] for entry in orca_calls(lab) if "worker-start" in entry["argv"])
    assert flag(start, "--terminal") == data_of(lab, lane, "lane.dispatched")["terminal"]
    assert not {"--agent", "--model", "--effort"} & set(start)
    assert len(list(lab.calls.iterdir())) == 1  # no second agent


# A tracked server's table, one per key that decides its disable's transport, and the transport it gets: a
# key only stdio takes keeps it on stdio, any other on HTTP, as Codex refuses a transport beside a key it
# does not take
STDIO, HTTP = 'command="false"', 'url="http://127.0.0.1:9/"'
DUMMIES = {
    'command = "x"': STDIO,
    'args = ["a"]': STDIO,
    'env = { A = "b" }': STDIO,
    'env_vars = ["A"]': STDIO,
    'cwd = "/"': STDIO,
    'url = "u"': HTTP,
    'bearer_token_env_var = "T"': HTTP,
    'http_headers = { A = "b" }': HTTP,
    'env_http_headers = { A = "B" }': HTTP,
    'http_headers_helper = "h"': HTTP,
    'oauth = { client_id = "c" }': HTTP,
    'oauth_resource = "r"': HTTP,
    'scopes = ["s"]': HTTP,
}
# What a checkout's `.codex/config.toml` holds, and what refuses the start, if anything
TRACKED = {
    "servers": ("".join(f"[mcp_servers.tracked-{i}]\n{key}\n" for i, key in enumerate(DUMMIES)), None),
    "a link": (
        None,
        "the checkout tracks .codex as a link or as no directory, and steward reads .codex/config.toml,"
        " whose MCP servers Codex starts, only as a regular file in a directory, never through a link:"
        " make the repo track it so",
    ),
    "a dotted name": (
        '[mcp_servers."a.b"]\ncommand = "x"\n',
        "names a server no `-c` override can disable: 'a.b'",
    ),
    "no table": ("[mcp_servers]\nx = 1\n", "names a server no `-c` override can disable: 'x'"),
    "both transports": (
        '[mcp_servers.both]\nargs = ["a"]\nbearer_token_env_var = "T"\n',
        "it names a server with keys of both stdio and HTTP: 'both'",
    ),
    "a role's server": (
        '[mcp_servers.dokploy-staging]\nurl = "u"\n',
        "it names dokploy-staging of the role's servers, whose settings it would change",
    ),
}


@pytest.mark.parametrize("held", TRACKED)
def test_a_codex_orca_lane_disables_each_server_its_checkout_s_codex_config_names(lab, held):
    # Interactive Codex starts the servers a trusted checkout's `.codex/config.toml` names, unless each is
    # disabled by name (C1, #512): the launch disables each, beside a transport of its own kind, as a ChatGPT
    # login reads the `-c` layer's table alone as a server and fails on `enabled=false` alone (#515), and
    # the lane runs on its role's set and Codex's own server alone. A file steward reads only through a link,
    # so cannot tell what Codex reads, one that names a server no `-c mcp_servers.<name>` reaches or one with
    # keys of both transports, which Codex rejects, or one that names a server of the role's set, whose
    # settings Codex would merge into the role's, refuses the start before any terminal opens, and leaves no
    # lane's home, also where the owner linked the root's local/ elsewhere.
    author_set(lab)
    text, refusal = TRACKED[held]
    if text is None:
        pushed(lab, ".codex", link="elsewhere")
    else:
        pushed(lab, ".codex/config.toml", text)
    if refusal:
        (lab.root / "local").rename(lab.tmp / "local")
        (lab.root / "local").symlink_to(lab.tmp / "local")
    lab.set_behaviour("exec sleep 60")
    started = lab.start("--kind", "author", "--agent", "codex")
    if refusal:
        assert started.returncode == 1 and refusal in started.stderr, started.stderr
        assert "terminal create" not in commands(lab) and not list(dispatch.worktrees_dir(lab.root).iterdir())
        assert not list((lab.tmp / "local" / "codex").iterdir())
        return
    assert started.returncode == 0, started.stderr
    call = lab.wait(lambda: lab.call(1), what="the agent", lane=started.stdout.strip())
    given = settings(call["argv"])
    assert [setting for setting in given if setting.startswith("mcp_servers.tracked-")] == [
        setting
        for i, dummy in enumerate(DUMMIES.values())
        for setting in (f"mcp_servers.tracked-{i}.enabled=false", f"mcp_servers.tracked-{i}.{dummy}")
    ]


@pytest.mark.parametrize(
    "name, owner, said",
    [
        (dispatch.OWNER_CODEX_HOME, "root", "lies in a Codex home of steward's"),
        ("CODEX_HOME", "root", "lies in a Codex home of steward's"),
        ("CODEX_HOME", "missing", "is no file"),
        ("CODEX_HOME", "directory", "is no file"),
    ],
)
def test_a_codex_home_links_only_the_owner_s_own_login_file(project, tmp_path, name, owner, said):
    # A Codex home's login is a link to the owner's own file alone (#517): never into a home of steward's,
    # the root's here, whose link it would chain to and which a retire deletes, nor to what is no file, a
    # stale or wrong owner's home, where it would dangle and leave Codex at its login screen. Each is refused
    # by name, before anything is made.
    root = codexhome.codex_home(project, "root")
    codexhome.link_login(os.environ, root)  # the root's, a link to the owner's login
    if owner == "directory":
        (tmp_path / owner / "auth.json").mkdir(parents=True)
    value = str(root if owner == "root" else tmp_path / owner)
    home = codexhome.codex_home(project, "lane")
    with pytest.raises(refusals.Refused) as refused:
        codexhome.link_login({**os.environ, name: value}, home)
    assert str(refused.value).startswith(f"the owner's Codex login, {value}/auth.json, {said}")
    assert not home.exists()


def test_retire_removes_a_codex_lane_s_home_and_keeps_the_owner_s_login(lab):
    # The lane's home holds Codex's own files (its config.toml and runtime files) beside the link to the
    # owner's login, through which a refreshed token lands in the owner's one file. The retire closes the
    # lane's terminal, which Orca never releases, and deletes the home: the link, never the owner's file.
    login = Path(os.environ["HOME"], ".codex", "auth.json")
    lab.set_behaviour("steward lane done --outcome succeeded --body done; exec sleep 60")
    lane = lab.started("--kind", "investigate", "--agent", "codex")
    lab.wait_kind(lane, "lane.done")
    home = codexhome.codex_home(lab.root, lane)
    assert (home / "auth.json").read_text() == login.read_text()
    (home / "config.toml").write_text("[tui]\nscreen_reader_detection_done = true\n")  # as Codex writes it
    terminal = data_of(lab, lane, "lane.dispatched")["terminal"]
    pid = json.loads((lab.orca / "state.json").read_text())["terminals"][terminal]["pid"]
    retired = steward("lane", "retire", lane, cwd=lab.root)
    assert retired.returncode == 0, retired.stderr
    assert not os.path.lexists(home)
    assert login.read_text() == '{"tokens": "the owner\'s"}' and not login.is_symlink()
    with pytest.raises(ProcessLookupError):
        os.killpg(pid, 0)


def pushed(lab, name, text=None, link=None):
    """Origin's main with `name` holding `text`, or a link to `link`, as a repo may own it."""
    git("fetch", "--quiet", "origin", "main", cwd=lab.seed)
    git("checkout", "--quiet", "--detach", "FETCH_HEAD", cwd=lab.seed)
    path = lab.seed / name
    path.parent.mkdir(parents=True, exist_ok=True)
    if link is None:
        path.write_text(text)
    else:
        path.symlink_to(link)
    git("add", name, cwd=lab.seed)
    git("commit", "--quiet", "-m", f"own {name}", cwd=lab.seed)
    git("push", "--quiet", "origin", "HEAD:main", cwd=lab.seed)
