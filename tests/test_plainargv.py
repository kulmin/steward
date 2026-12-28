"""What a plain lane's agent runs with (`plainargv`, `codexhome`): a Codex lane's login and home, its
sandbox, which writes only what a commit and a push need and reaches no tmux server, the profile that grants
it, and each role's MCP servers."""

import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import plainfixtures
import pytest
from helpers import TIMEOUT, steward
from lanefixtures import GIT_ENV, HAS_TMUX, git
from plainfixtures import codex_profile, worktree_of
from rootfixtures import codex_root_env

from steward import codexhome, config, lanerecord, lanetree, plainargv, plaintmux, refusals

# The fixtures of the plain lane tests
lab = plainfixtures.lab


CODEX = shutil.which("codex")  # the real one, found before the fixtures put the fake first on PATH


def test_a_codex_lane_a_codex_root_starts_runs_on_the_owner_s_login(either_lab, monkeypatch):
    # A Codex root runs on a home of steward's in the root (C3, #516), whose login is a link to the owner's;
    # a Codex lane it starts runs on the owner's login all the same (#517): a plain one on the owner's home,
    # an Orca one on a home of its own whose link is to the owner's file, never to the root's link.
    lab, owner = either_lab, either_lab.tmp / "owner-codex"
    owner.mkdir()
    (owner / "auth.json").write_text("{}")
    monkeypatch.setenv("CODEX_HOME", str(owner))
    inside = codex_root_env(lab.root, lab.tmp / "root-bin")
    lane = lab.started("--kind", "investigate", "--agent", "codex", env=inside)
    call = lab.wait(lambda: lab.call(1), what="the agent", lane=lane)
    if hasattr(lab, "orca"):
        home = codexhome.codex_home(lab.root, lane)
        assert call["env"]["CODEX_HOME"] == str(home)
        assert os.readlink(home / "auth.json") == str(owner / "auth.json")
    else:
        assert call["env"]["CODEX_HOME"] == str(owner)


@pytest.mark.parametrize("lab", ["owner"], indirect=True)  # for steward's tmux socket
def test_a_plain_codex_lane_runs_on_the_home_its_start_gives_whoever_started_tmux(lab, monkeypatch):
    # Every plain lane of a project runs on one tmux server, whose sessions inherit the environment of the
    # command that started it: a Codex root's, with the root's home and the owner's (#517). A lane started
    # later from the owner's shell runs on the home that shell gives, or on the default where it gives none.
    if not HAS_TMUX:
        pytest.skip("tmux is not on PATH")
    monkeypatch.delenv("STEWARD_TMUX")
    first, given = lab.tmp / "first-codex", lab.tmp / "given-codex"
    first.mkdir()
    (first / "auth.json").write_text("{}")
    monkeypatch.setenv("CODEX_HOME", str(first))
    inside = codex_root_env(lab.root, lab.tmp / "root-bin")
    lab.set_behaviour('[ "$1" = 1 ] && exec sleep 60; exit 0')  # the first lane keeps the server
    lab.started("--kind", "investigate", "--agent", "codex", env=inside)
    lab.wait(lambda: lab.call(1), what="the first agent")
    lab.started("--kind", "investigate", "--agent", "codex", env={"CODEX_HOME": str(given)})
    assert lab.wait(lambda: lab.call(2), what="the second agent")["env"]["CODEX_HOME"] == str(given)
    monkeypatch.delenv("CODEX_HOME")
    lab.started("--kind", "investigate", "--agent", "codex")
    assert "CODEX_HOME" not in lab.wait(lambda: lab.call(3), what="the third agent")["env"]


@pytest.mark.parametrize("ref_format", ["files", "reftable"])
def test_a_commit_and_push_in_a_lane_worktree_write_only_what_its_sandbox_grants(
    tmp_path, monkeypatch, ref_format
):
    # A Codex lane's sandbox writes only `git_dirs`, so everything git changes in the repo's git directory
    # for a commit and a push from the lane's worktree lies under one of them, whatever the ref format.
    for name, value in GIT_ENV.items():
        monkeypatch.setenv(name, value)
    source = tmp_path / "source"
    init = ["git", "init", "--quiet", f"--ref-format={ref_format}", source]
    if subprocess.run(init, capture_output=True).returncode:
        pytest.skip(f"this git has no {ref_format} ref format")
    git("commit", "--quiet", "--allow-empty", "-m", "base", cwd=source)
    git("init", "--quiet", "--bare", str(tmp_path / "origin.git"), cwd=tmp_path)
    git("remote", "add", "origin", str(tmp_path / "origin.git"), cwd=source)
    git("worktree", "add", "--quiet", "-b", "lane", str(tmp_path / "lane"), cwd=source)
    tree = tmp_path / "lane"
    granted = lanetree.git_dirs(Path(git("rev-parse", "--absolute-git-dir", cwd=tree)))
    common = source / ".git"
    before = {path: path.read_bytes() for path in common.rglob("*") if path.is_file()}

    git("commit", "--quiet", "--allow-empty", "-m", "work", cwd=tree)
    git("push", "--quiet", "origin", "lane", cwd=tree)
    after = {path: path.read_bytes() for path in common.rglob("*") if path.is_file()}

    written = {path for path in before.keys() | after.keys() if before.get(path) != after.get(path)}
    assert git("rev-parse", "refs/remotes/origin/lane", cwd=source) == git("rev-parse", "HEAD", cwd=tree)
    assert [path for path in written if not any(path.is_relative_to(each) for each in granted)] == []


@pytest.mark.skipif(CODEX is None, reason="codex is not on PATH")
@pytest.mark.parametrize("operation", ["cherry-pick", "rebase", "revert"])
def test_a_codex_lane_that_follows_its_preamble_ends_a_conflicted_operation_clean(lab, operation):
    # In Codex's own sandbox, with the roots its launch grants, a conflicted cherry-pick, rebase or revert in
    # a files-format repo, resolved and continued, then the preamble's clean-up, leaves no pseudo-ref and the
    # next commit is the lane's own (#167), while a branch's deletion fails, whatever the git (#895). /tmp,
    # which holds this repo, stays read-only, as it holds no real repo.
    lab.configure(backend="plain")
    lane = lab.started("--kind", "author", "--agent", "codex")
    lab.wait_kind(lane, "lane.exited")
    launch = lab.call(1)
    clean = re.search(r"`(find [^`]* -delete)`", launch["stdin"])
    assert clean, "the preamble gives no clean-up"
    roots = [
        path for path, access in codex_profile(launch["argv"]).items() if access == "write" and path[0] == "/"
    ]
    tree = Path(worktree_of(lab, lane))
    (tree / "README").write_text("picked\n")
    git("commit", "--quiet", "-am", "picked", "--author", "Picked <picked@example.com>", cwd=tree)
    git("branch", "side", cwd=tree)
    git("reset", "--quiet", "--hard", "HEAD~1", cwd=tree)
    (tree / "README").write_text("lane\n")
    git("commit", "--quiet", "-am", "lane", cwd=tree)
    script = (
        f"! git {operation} side && echo resolved > README && git add README && "
        f"GIT_EDITOR=true git {operation} --continue && {clean[1]} && "
        "echo next > next && git add next && git commit --quiet -m next && ! git branch -D side"
    )
    sandbox = [CODEX, "sandbox", "-c", 'sandbox_mode="workspace-write"']
    sandbox += ["-c", f"sandbox_workspace_write.writable_roots={json.dumps(roots)}"]
    sandbox += ["-c", "sandbox_workspace_write.exclude_slash_tmp=true"]
    sandbox += ["-c", "sandbox_workspace_write.exclude_tmpdir_env_var=true", "--", "sh", "-c", script]
    env = {**os.environ, "GIT_AUTHOR_NAME": "lanebot", "GIT_AUTHOR_EMAIL": "lanebot@example.com"}
    ran = subprocess.run(sandbox, cwd=tree, env=env, capture_output=True, text=True, timeout=TIMEOUT)

    assert ran.returncode == 0, ran.stderr
    assert "packed-refs.lock" in ran.stderr  # the sandbox did keep git from deleting a ref
    gitdir = Path(lanerecord.owned(lab.root, lane)["gitdir"])
    pseudo = ("CHERRY_PICK_HEAD", "REBASE_HEAD", "REVERT_HEAD", "AUTO_MERGE")
    assert [name for name in pseudo if (gitdir / name).exists()] == []
    assert git("log", "-1", "--format=%an", cwd=tree) == "lanebot"


@pytest.mark.parametrize("lab", ["owner"], indirect=True)  # for steward's tmux socket
def test_a_codex_lane_reaches_no_tmux_server_that_runs_its_commands_outside_its_sandbox(lab, monkeypatch):
    # A Codex lane's sandbox reaches the network, and so may connect to any Unix socket on a path it can
    # reach: a tmux server's, steward's own included, whose path is known, would run its commands as the
    # owner, outside the sandbox (#449). Every lane of the project reaches steward's one server, in its root,
    # whatever TMUX_TMPDIR started or relaunched it, every launch denies that server's directory, and no
    # lane's environment names a tmux pane; `lane show` names that server from a shell with another
    # TMUX_TMPDIR too, and a lane in the background, started before any lane on tmux, as well. CI has no
    # Codex, so the sandbox is a fake that refuses a connect below a path the launch's profile denies, if that
    # path existed at the sandbox's start, and allows any other, as codex-cli 0.166.0's own does on Linux (the
    # PR shows it). It tries steward's socket and, in each TMUX_TMPDIR a lane ran under, an earlier steward's.
    if not HAS_TMUX:
        pytest.skip("tmux is not on PATH")
    lab.configure(backend="plain", agent="codex")
    monkeypatch.delenv("STEWARD_TMUX")  # steward starts its own server, where the lab's end stops it
    other = {"TMUX_TMPDIR": str(Path(os.environ["TMUX_TMPDIR"], "other"))}  # short: a socket path's 108 bytes
    Path(other["TMUX_TMPDIR"]).mkdir()
    earlier = {"worktree": str(lab.root / "local" / "worktrees" / "lane")}  # a record from before #449
    sockets = [lab.tmux_socket, *(plaintmux.socket(earlier, environ) for environ in (os.environ, other))]
    escaped, sandbox = lab.tmp / "escaped", lab.tmp / "sandbox.py"
    started, live = lab.tmp / "started", lab.tmp / "live"  # the background lane's sandbox; a server
    sandbox.write_text(
        f"""
import json, os, subprocess, sys, time, tomllib
argv = json.load(open(os.path.join({str(lab.calls)!r}, sys.argv[1] + ".json")))["argv"]
values = [arg.split("=", 1)[1] for arg in argv if arg.startswith("permissions.steward.filesystem=")]
table = tomllib.loads("table = " + values[0])["table"] if values else {{}}
denies = [path for path, access in table.items() if access == "deny" and os.path.exists(path)]
if sys.argv[1] == "1":  # in the background: it tries once steward's server runs
    open({str(started)!r}, "w").close()
    deadline = time.monotonic() + 60
    while not os.path.exists({str(live)!r}) and time.monotonic() < deadline:
        time.sleep(0.05)
for socket in map(os.path.realpath, {list(map(str, sockets))!r}):
    denied = any(socket.startswith(path + "/") for path in denies)
    if os.path.exists(socket) and not denied:
        tmux = ["tmux", "-S", socket, "run-shell", "echo " + socket + " >> {escaped}"]
        subprocess.run(tmux, env={{"PATH": os.environ["PATH"]}})
"""
    )
    # The background lane's run waits for a server; the first lane's first run asks and exits; the second
    # lane's, started from the other TMUX_TMPDIR, stays on, so its server is live when the background lane
    # tries it and when the reply relaunches the first lane from there too.
    lab.set_behaviour(
        f"""
        [ "$1" = 2 ] && echo '{{"type":"thread.started","thread_id":"thread-42"}}'
        {sys.executable} {sandbox} $1
        if [ "$1" = 2 ]; then steward lane ask --question "ok?" --wait 0; exit 0; fi
        steward lane heartbeat --phase running
        [ "$1" = 3 ] && exec sleep 60
        """
    )
    background = lab.started("--kind", "author", env={"STEWARD_TMUX": "steward-test-no-tmux"})
    lab.wait(started.exists, what="the background lane's sandbox", lane=background)
    first = lab.started("--kind", "author")
    lab.wait_kind(first, "lane.exited")
    try:
        second = lab.started("--kind", "author", env=other)
        lab.wait_kind(second, "lane.heartbeat")
        on = ["tmux", "-S", lab.tmux_socket, "has-session", "-t", f"=steward-{second}"]
        assert subprocess.run(on, capture_output=True).returncode == 0  # its server is the one on record
        live.touch()
        lab.wait_kind(background, "lane.heartbeat")
        reply = steward("lane", "reply", first, "--body", "go", cwd=lab.root, env=other)
        assert reply.returncode == 0, reply.stderr
        lab.wait_kind(first, "lane.heartbeat")
    finally:  # a server a lane started at an earlier steward's socket
        for socket in sockets[1:]:
            subprocess.run(["tmux", "-S", socket, "kill-server"], capture_output=True)

    assert not escaped.exists(), escaped.read_text()  # the sockets it escaped through
    assert not {"TMUX", "TMUX_PANE"} & {name for call in (1, 2, 3, 4) for name in lab.call(call)["env"]}
    shown = steward("lane", "show", first, "--json", cwd=lab.root, env=other)
    assert json.loads(shown.stdout)["lane"]["server"] == str(lab.tmux_socket)


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_a_plain_lane_launches_with_exactly_its_role_s_mcp_servers_and_records_them(lab, agent):
    # The project selects three servers, the author's set names one: its agent gets that one alone, Claude
    # with its tools allowed beside the fixed list and nothing more, Codex as `-c` overrides, its tools
    # allowed too, and lane.started names it (DESIGN §7 items 4 and 6).
    lab.configure(backend="plain", agent=agent)
    toml = lab.root / "project.toml"
    text = toml.read_text().replace('agent_prefix = ""', 'agent_prefix = "agents/app/"')
    text = text.replace("servers = []", 'servers = ["cloudflare", "dokploy-staging", "dokploy-prod"]')
    toml.write_text(re.sub(r"(?m)^\[mcp\.roles\].*$", '[mcp.roles]\nauthor = ["dokploy-staging"]', text))
    lab.set_behaviour("exit 0")
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.exited")
    argv = lab.call(1)["argv"]
    started = next(event["data"] for event in lab.events(lane) if event["kind"] == "lane.started")
    assert started["mcp"] == ["dokploy-staging"]
    if agent == "claude":
        assert argv[argv.index("--allowedTools") + 1] == "Bash,Read,Edit,Write,Glob,Grep,mcp__dokploy-staging"
        settings = json.loads(argv[argv.index("--settings") + 1])
        assert settings["allowedMcpServers"] == [{"serverName": "dokploy-staging"}]
        assert "enableAllProjectMcpServers" not in settings  # the root's alone (#648)
        servers = json.loads(Path(argv[argv.index("--mcp-config") + 1]).read_text())["mcpServers"]
    else:
        overrides = [value for value in argv if value.startswith("mcp_servers.")]
        servers = tomllib.loads("\n".join(overrides))["mcp_servers"]
        assert servers["dokploy-staging"]["default_tools_approval_mode"] == "approve"
        assert len(overrides) == 4 and argv.index(overrides[0]) > argv.index("--ignore-user-config")
    assert list(servers) == ["dokploy-staging"]
    assert servers["dokploy-staging"]["env"] == {"STEWARD_PROJECT": str(lab.root), "STEWARD_LANE": lane}


def codex_launch(root, git_dirs):
    """A Codex author's launch arguments at the project `root`."""
    return plainargv.launch_args(
        "codex",
        executable="codex",
        config=config.load(root),
        kind="author",
        session=None,
        servers=[],
        mcp=[],
        model="gpt-test",
        effort="low",
        writes=git_dirs,
    )


@pytest.mark.parametrize("lab", ["owner", "past the bound"], indirect=True)
def test_a_plain_codex_lane_leaves_nothing_in_a_temporary_directory_others_share(lab, monkeypatch):
    # Codex makes `.git`, `.codex`, `.agents` and `.aws`, empty, in every root its sandbox may write, and
    # leaves them when it ends before a command it started; in /tmp, that `.git` stopped every scratch
    # project there (#898). So a lane may write no shared directory, and its temporary files, zsh's
    # here-documents too, go where it may, at a root of any depth.
    (shared := lab.tmp / "shared").mkdir()
    monkeypatch.setenv("TMPDIR", str(shared))
    lane = lab.started("--kind", "author", "--agent", "codex")
    lab.wait_unlocked(lane, "lane.exited")
    call, own = lab.call(1), Path(lanerecord.owned(lab.root, lane)["tmp"][0])
    named = {":slash_tmp": shared, ":tmpdir": call["env"]["TMPDIR"]}  # as Codex reads them, but for /tmp
    profile = codex_profile(call["argv"])
    roots = [Path(named.get(path, path)) for path, access in profile.items() if access == "write"]
    for root in filter(Path.is_dir, roots):
        for name in (".git", ".codex", ".agents", ".aws"):
            (root / name).mkdir(exist_ok=True)
    assert own in roots and (own / ".git").is_dir() and os.listdir(shared) == []
    assert [call["env"][name] for name in ("TMPDIR", "TMPPREFIX")] == [str(own), f"{own}/zsh"]
    assert f"- Scratch: {own}, " in call["stdin"] and "It is `$TMPDIR`" in call["stdin"]
    assert steward("lane", "retire", lane, cwd=lab.root).returncode == 0 and not own.exists()


@pytest.mark.parametrize("linked", [False, True], ids=["folder", "link"])
def test_a_codex_lane_writes_its_checkout_s_own_skills_but_never_through_a_link(lab, linked):
    # Codex keeps `.agents` read-only unless granted, so a lane could not edit or merge the repo's skills; a
    # grant on a link would let it write what the link leads to, outside its sandbox (#896).
    skills = lab.seed / ".agents"
    if linked:
        skills.symlink_to(lab.tmp)
    else:
        skills.mkdir()
        (skills / "skill.md").write_text("a skill")
    git("add", ".agents", cwd=lab.seed)
    git("commit", "--quiet", "-m", "skills", cwd=lab.seed)
    git("push", "--quiet", "origin", "HEAD:main", cwd=lab.seed)
    lab.configure(backend="plain")
    lane = lab.started("--kind", "author", "--agent", "codex")
    lab.wait_kind(lane, "lane.exited")
    granted = codex_profile(lab.call(1)["argv"]).get(f"{worktree_of(lab, lane)}/.agents")
    assert granted == (None if linked else "write")


@pytest.mark.parametrize("project", ['proj🚀"\\\x7f'], indirect=True)
def test_a_codex_lane_s_profile_names_every_path_toml_can_hold_and_refuses_one_it_cannot(project):
    # Codex reads its permission profile as TOML, which takes no surrogate escape (`json.dumps` writes one for
    # a character past U+FFFF) and no raw DEL; with one, Codex refused the profile and the lane never
    # started, where the legacy `--add-dir` took the path (#449). A path that is not UTF-8 no TOML string
    # names, so the start refuses it, naming the path.
    profile = codex_profile(codex_launch(project, [project / "git"]))
    paths = (project / "state", project / "git", plaintmux.server(project).parent)
    assert [profile[str(path)] for path in paths] == ["write", "write", "deny"]
    undecodable = Path(os.fsdecode(b"/tmp/\xff/git"))
    with pytest.raises(refusals.Refused, match=f"cannot grant or deny {undecodable}: it is not UTF-8"):
        codex_launch(project, [undecodable])


@pytest.mark.parametrize("project", ["p[q", "p]q", "p*q", "p?q"], indirect=True)
def test_a_codex_lane_never_starts_at_a_root_codex_reads_as_a_glob(project):
    # Codex reads *, ?, [ and ] in a permission profile's path as a glob, with no escape: a write grant on one
    # refuses the start, where the legacy `--add-dir` took the path, and a deny on one denies nothing at that
    # path, such as steward's tmux server's directory under the root (#449). So the start refuses the root,
    # naming the path.
    with pytest.raises(refusals.Refused, match=re.escape(f"cannot grant or deny {project / 'state'}: Codex")):
        codex_launch(project, [])
