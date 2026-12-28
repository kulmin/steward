"""A lane's start (`lanestart.start`): its spawn when the record of its supervisor fails, a start cut off
before its launch and a command waiting for one, what it leaves of the owner's git config, the agent and
environment its lane runs with, its expectation, and no tree made through a link."""

import contextlib
import errno
import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import plainfixtures
import pytest
from helpers import CHECKOUT, steward
from lanefixtures import CHOSEN, git
from plainfixtures import worktree_of

from steward import (
    cli,
    dispatch,
    gitrun,
    lanebrief,
    lanelock,
    lanerecord,
    lanes,
    lanewatch,
    owngit,
    process,
    refusals,
)
from steward.safefiles import REMEDY

# The fixtures of the plain lane tests
lab = plainfixtures.lab


@pytest.mark.parametrize("ended", [True, False], ids=["ended", "unended"])
@pytest.mark.parametrize("path", ["start", "send", "watch"])
def test_a_spawn_whose_record_fails_starts_no_agent_and_says_what_may_still_run(
    lab, monkeypatch, capsys, path, ended
):
    # The supervisor runs before the record of its pid is written. When that write fails, as on a full disk,
    # it starts no agent, as the record does not name it, and the spawn ends it (#489). Should the end fail
    # too, as off Linux when ps fails, the refusal says it may still run, and no path takes the lane for one
    # that started nothing: a start keeps its tree and launch, and a relaunch counts no failed launch. Nor
    # does the supervisor left start a second writer beside the next relaunch's.
    monkeypatch.chdir(lab.root)
    if path != "start":
        lane = lab.started("--kind", "author")
        lab.wait_unlocked(lane, "lane.exited")
    started, update, stop_group = [], lanerecord.update_record, process.stop_group

    def fails(root, lane, **changes):
        if pid := (changes.get("supervisor") or {}).get("pid"):
            started.append(pid)
            raise OSError(errno.ENOSPC, "No space left on device")
        return update(root, lane, **changes)

    def unlisted(pid, *args, **kwargs):  # as ps fails off Linux, before any signal
        if pid in started and not ended:
            raise process.Unlisted("ps: cannot run")
        return stop_group(pid, *args, **kwargs)

    monkeypatch.setattr(lanerecord, "update_record", fails)
    monkeypatch.setattr(process, "stop_group", unlisted)
    if path == "start":
        (lab.tmp / "spec.md").write_text("Do the thing.")
        assert (
            cli.main(["lane", "start", *CHOSEN, "--kind", "author", "--spec", str(lab.tmp / "spec.md")]) == 1
        )
        lane = lab.events()[0]["subject"].removeprefix("lane:")
    elif path == "send":
        assert cli.main(["lane", "send", lane, "--body", "go on"]) == 1
    else:
        lanes.append(lab.root, lane, "lane.message", {"text": "go on"}, dict(os.environ), by="root")
        lanewatch._tick_lanes(lab.root, dict(os.environ))
    (supervisor,) = started
    lab.wait(lambda: process.start_time(supervisor) is None, what="the supervisor's end")
    said = f"the lane's supervisor {supervisor} may still run, as its launch record could not be written: "
    said += f"[Errno 28] No space left on device; steward cannot list the processes in lane {lane}'s "
    said += f"supervisor's process group {supervisor}, so cannot tell what is left; stop the lane's agent"
    if ended:
        said = (
            "the lane's supervisor is stopped, as its launch record could not be written: [Errno 28] No space"
        )
    counted = [event for event in lab.events(lane) if event["actor"] == "monitor:lanes"]
    assert said in (counted[-1]["data"]["error"] if path == "watch" and ended else capsys.readouterr().err)
    assert len(counted) == (path == "watch" and ended)  # a relaunch whose agent could not start
    record = lanerecord.owned(lab.root, lane)
    if path == "start":
        assert record["launched"] is not ended and Path(record["worktree"]).is_dir() is not ended
        assert (lab.status(lane) == "retired") is ended
    assert os.listdir(lab.calls) == ["1.json"] if path != "start" else not lab.calls.exists()  # none its own


@pytest.mark.parametrize(
    "at",
    [
        *("adding", "added", "added, a resume", "checking out", "another's", "made", "refused"),
        *("work", "work, no index", "lock", "older"),
        pytest.param(
            "unreadable", marks=pytest.mark.skipif(os.geteuid() == 0, reason="root reads any directory")
        ),
    ],
)
def test_a_start_cut_off_before_its_launch_is_named_by_now_until_lane_retire_removes_it(
    either_lab, monkeypatch, at
):
    # Killed while git adds the tree, whose registration git then keeps locked, or once it did, before the
    # record names that registration (#608), as its checkout began too, or with it on record. The retire frees
    # the branch each time, as a start refused there does itself, and leaves the registration of another tree,
    # whose directory is gone, one in the lane's name too. Work left in the tree, the owner's lock, and a tree
    # and a lock steward cannot read keep it until they are gone, and only work in a tree checked out is to be
    # committed; an older steward's record, which names no commit checked out, is refused.
    lab = either_lab
    registrations = lab.source / ".git" / "worktrees"
    git("worktree", "add", "--quiet", "--detach", str(lab.tmp / "owner"), cwd=lab.source)
    shutil.rmtree(lab.tmp / "owner")
    how, branch, resumed = ("--branch", "steward/fix-it"), "steward/fix-it", []
    if at == "added, a resume":
        resumed = [lab.started("--kind", "author", "--pr", "7")]
        how, branch = ("--pr", "7", "--resume", *resumed), "feature"

    module, name, last = {
        "made": (lanebrief, "preamble", ()),
        "work": (gitrun, "git", ("rev-parse", "--absolute-git-dir")),  # the tree checked out
        "refused": (gitrun, "git", ("rev-parse", "--absolute-git-dir")),
    }.get(at, (owngit, "source_git", ("worktree", "add")))
    called = getattr(module, name)

    def cut_off(*args, **kwargs):
        answer = called(*args, **kwargs)
        if any(word not in args for word in last):
            return answer
        if at == "refused":
            raise refusals.Refused("refused")
        if at in ("adding", "unreadable"):
            (registrations / Path(args[-2]).name / "locked").write_text("initializing\n")
        elif at == "checking out":
            (registrations / Path(args[-2]).name / "index.lock").touch()
        raise KeyboardInterrupt  # Ctrl-C, or the coordinator's tool timeout: nothing is logged

    (lab.tmp / "spec.md").write_text("Do the thing.")
    with monkeypatch.context() as patched:
        patched.setattr(module, name, cut_off)
        patched.chdir(lab.root)
        with contextlib.nullcontext() if at == "refused" else pytest.raises(KeyboardInterrupt):
            cli.main(["lane", "start", *CHOSEN, "--kind", "author", *how, "--spec", str(lab.tmp / "spec.md")])
    (lane,) = set(lanerecord.records(lab.root)) - set(resumed)
    worktree = lanerecord.owned(lab.root, lane)["worktree"]
    if at == "refused":
        assert lab.kinds(lane) == ["lane.refused", "lane.retired"]
    else:
        assert lab.events(lane) == [] and f"{lane}  author  {worktree}" in steward("now", cwd=lab.root).stdout
    if at == "another's":
        shutil.copy(registrations / "owner" / "gitdir", registrations / lane / "gitdir")
    notes, why = Path(worktree, "notes"), None
    if at.startswith("work"):
        why = "has no index and holds work; its" if "no index" in at else "holds work; commit and push it"
        notes.write_text("mine")
    elif at == "lock":
        why = "git keeps it locked"
        git("worktree", "lock", "--reason", "inspecting", worktree, cwd=lab.source)
    elif at == "unreadable":
        why = "is not readable and searchable by you"
        (registrations / lane / "locked").chmod(0)
        Path(worktree).chmod(0)
    elif at == "older":
        why = "has no git directory on record"
        lab.write_record(lane, without=("checked_out",))
    if why:
        kept = steward("lane", "retire", lane, cwd=lab.root)
        assert kept.returncode == 1 and why in kept.stderr and kept.stderr.count("\n") == 1, kept.stderr
        assert os.path.isdir(worktree) and (registrations / lane / "HEAD").is_file()
        if at == "older":
            return
        if at == "unreadable":
            Path(worktree).chmod(0o755)
            (registrations / lane / "locked").chmod(0o644)
        notes.unlink() if notes.exists() else git("worktree", "unlock", worktree, cwd=lab.source)
    retired = steward("lane", "retire", lane, cwd=lab.root)
    assert retired.returncode == 0 and not os.path.exists(worktree), retired.stderr
    assert (registrations / "owner").is_dir() and (registrations / lane).is_dir() == (at == "another's")
    if at == "another's":
        return
    following = lab.worked("--kind", "author", *how)
    assert git("branch", "--show-current", cwd=worktree_of(lab, following)) == branch


# `lane start`, paused just before its expectation, as a start descheduled there would be, until `go` exists
# or `seconds` pass.
PAUSED_START = """
import os, sys, time
sys.path.insert(0, {checkout!r})
from steward import cli, lanes
append = lanes.append
def paused(root, lane, kind, *args, **kwargs):
    deadline = time.monotonic() + {seconds}
    while kind == "expect.added" and not os.path.exists({go!r}) and time.monotonic() < deadline:
        time.sleep(0.05)
    return append(root, lane, kind, *args, **kwargs)
lanes.append = paused
argv = ["lane", "start", "--model", "opus", "--effort", "high", "--spec", "-", "--kind", "author"]
sys.exit(cli.main(argv))
"""


def start_in_background(lab, go, seconds):
    script = PAUSED_START.format(checkout=str(CHECKOUT), go=str(go), seconds=seconds)
    argv = [sys.executable, "-c", script]
    start = subprocess.Popen(argv, cwd=lab.root, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    start.stdin.write("Do the thing.")
    start.stdin.close()

    def paused():
        return [lane for lane, record in lanerecord.records(lab.root).items() if record.get("brief")]

    (lane,) = lab.wait(paused, what="the start")
    return start, lane


def test_a_retire_during_the_start_waits_for_it_and_retires_the_lane_it_launched(lab):
    # The retire neither removes the tree the start makes, nor lets the start log the lane back to life or
    # leave it an expectation that goes OVERDUE; its wait, read by no human, prints nothing (#100).
    lab.set_behaviour("exec sleep 60")
    start, lane = start_in_background(lab, lab.tmp / "never", 2)
    retire = steward("lane", "retire", lane, cwd=lab.root)
    assert start.wait(timeout=30) == 0 and start.stdout.read().strip() == lane
    assert retire.returncode == 0 and retire.stderr == ""
    kinds = lab.kinds(lane)
    assert kinds.index("lane.started") < kinds.index("lane.retired") and "lane.refused" not in kinds
    assert lab.status(lane) == "retired" and lane not in steward("now", cwd=lab.root).stdout
    assert steward("expect", "list", cwd=lab.root).stdout == ""


@pytest.mark.parametrize("terminal", [True, False], ids=["terminal", "piped"])
def test_a_command_waiting_for_a_start_refuses_once_its_bound_passes(lab, monkeypatch, capsys, terminal):
    # A human at a terminal is told what the command waits for; a Monitor or a tool call reads one line.
    go = lab.tmp / "go"
    lab.set_behaviour("exec sleep 60")
    start, lane = start_in_background(lab, go, 10)
    monkeypatch.setattr(lanelock, "LOCK_WAIT", 0.5)
    monkeypatch.chdir(lab.root)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: terminal)
    code = cli.main(["lane", "retire", lane])
    go.touch()
    assert start.wait(timeout=30) == 0 and lab.status(lane) == "starting"  # the start went on
    *waiting, refused = capsys.readouterr().err.splitlines()
    if terminal:
        (notice,) = waiting
        assert notice.startswith(f"steward: lane {lane} is locked, by its start") and "up to 0.5 s" in notice
    else:
        assert waiting == []
    assert code == 1 and refused.startswith(f"steward lane retire: lane {lane} is still locked after 0.5 s")


@pytest.mark.parametrize(
    ("kind", "added"),
    [
        ("gate", b""),
        (
            "author",
            b'[branch "steward/work"]\n\tremote = origin\n\tpushRemote = origin\n'
            b"\tmerge = refs/heads/steward/work\n",
        ),
    ],
    ids=["gate", "author"],
)
def test_a_lane_start_leaves_the_owners_git_config_as_it_was_but_for_its_branchs_push_keys(lab, kind, added):
    # Steward changes no git config of the owner's checkout to have a watcher read a push (#407): a gate's
    # start leaves it byte for byte, an author's adds only its branch's keys, so the lane's `git push` updates
    # origin's branch of its name.
    config = lab.source / ".git" / "config"
    before = config.read_bytes()
    gate = ("--pr", "7", "--head", git("rev-parse", "feature", cwd=lab.seed))
    lane = lab.started("--kind", kind, *(gate if kind == "gate" else ("--branch", "steward/work")))
    lab.wait_kind(lane, "lane.exited")
    assert config.read_bytes() == before + added


@pytest.mark.parametrize("project", ["it's Bob's $x `y`"], indirect=True)  # a root the command must quote
def test_a_fix_round_runs_no_build_file_a_lane_wrote_with_the_coordinators_environment(lab):
    # The PR's branch holds a build file a lane wrote, which the repo's setup runs: steward runs no setup, so
    # it never reads a variable only the coordinator has nor writes outside the worktree; the brief has the
    # lane run it first, as one of its own commands, quoted exactly, its backticks and lines too (#141), and
    # that command, as printed, runs it whatever the root's name and gives its exit code (#896).
    leaked = dispatch.worktrees_dir(lab.root) / "leaked"
    (lab.seed / "build.sh").write_text(f'echo "$COORDINATOR_TOKEN" > {shlex.quote(str(leaked))}\n')
    git("add", "build.sh", cwd=lab.seed)
    git("commit", "--quiet", "-m", "build", cwd=lab.seed)
    git("push", "--quiet", "origin", "feature", "feature:refs/pull/7/head", cwd=lab.seed)
    setup = "sh build.sh\necho '```' > /dev/null\nexit 7"
    lab.configure(setup=setup)
    lane = lab.started("--kind", "author", "--pr", "7", env={"COORDINATOR_TOKEN": "coordinator-only"})
    call = lab.wait(lambda: lab.call(1), what="the lane's agent", lane=lane)
    assert not leaked.exists() and Path(worktree_of(lab, lane), "build.sh").exists()
    told = call["stdin"].split("exit code and output\n```\n")[1]
    command, script = told.split("\n```\n", 1)
    assert script.startswith(f"````\n{setup}\n````\n")
    ran = subprocess.run(["sh", "-c", command], cwd=worktree_of(lab, lane), env={"PATH": os.environ["PATH"]})
    assert ran.returncode == 7 and leaked.exists()


def test_without_agent_the_lane_uses_dispatch_agent_not_the_coordinators(lab):
    lab.configure(agent="codex")
    lane = lab.started("--kind", "investigate", env={"CLAUDECODE": "1"})
    lab.wait_kind(lane, "lane.exited")
    argv = lab.call(1)["argv"]
    assert argv[:3] == ["exec", "--json", "--ignore-user-config"]
    # No interactive question to the owner: Codex's question tools are off (#448)
    assert argv[argv.index("tools.experimental_request_user_input={enabled=false}") - 1] == "-c"


def test_the_expectation_is_due_after_due_or_the_kinds_default(lab):
    clock = {"STEWARD_CLOCK": "2026-10-16T10:00:00Z"}
    given = lab.started("--kind", "author", "--due", "30m", env=clock)
    default = lab.started(
        "--kind", "gate", "--pr", "7", "--head", git("rev-parse", "feature", cwd=lab.seed), env=clock
    )
    due = {
        event["data"]["lane"]: event["data"]["due_at"]
        for event in lab.events()
        if event["kind"] == "expect.added"
    }
    assert due == {given: "2026-10-16T10:30:00.000Z", default: "2026-10-16T11:00:00.000Z"}


def test_a_first_start_makes_no_tree_through_a_link_in_place_of_local_worktrees(lab):
    # A start makes the lane's tree in local/worktrees (`prepare`): on main a link a lane put there led the
    # tree, and the record's real path, into the link's target (#227). The start refuses in one line,
    # steward's cause and remedy first and where the link leads behind its marker, and makes nothing there.
    at, other = lab.root / "local" / "worktrees", lab.tmp / "other"
    at.parent.mkdir(exist_ok=True)
    other.mkdir()
    at.symlink_to(other)
    kept = lab.start("--kind", "author")
    told = f"{at} is a link, so steward does not use it: {REMEDY}. It leads to: {other}\n"
    assert kept.returncode == 1 and kept.stderr.endswith(told) and kept.stderr.count("\n") == 1, kept.stderr
    assert list(other.iterdir()) == []
    assert [str(other) in json.dumps(launch) for launch in lanerecord.records(lab.root).values()] == [False]
