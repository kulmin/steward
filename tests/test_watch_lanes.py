"""`steward watch lanes`: the lanes it judges stalled or dead, and what else a tick says of lanes and host."""

import contextlib
import datetime
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest
from helpers import CHECKOUT, TIMEOUT, steward
from logfixtures import LATER, T0, forge, logged, planted, report
from systemfixtures import set_memory, write_script

from steward import events, lanelock, lanerecord, lanes, lanewatch, process, watch
from steward.log import CUT, fitted
from steward.plain import PlainBackend
from steward.project import register
from steward.refusals import Written


def test_a_watcher_meeting_a_held_lane_lock_prints_nothing(plain, watching):
    # A lane command or a start holds the lane's lock for a moment; the watcher, read by a Monitor that wakes
    # the coordinator on every line, leaves the lane to a later tick without a word (#100, #127).
    lab = plain
    lab.set_behaviour("exec sleep 60")
    lane = lab.started("--kind", "author")
    watcher = watching("lanes", lab.root)
    assert watcher.line().startswith("START lanes ")
    with lanelock.locked(lab.root, lane):
        time.sleep(1)  # several ticks' worth: each meets the held lock
    watcher.quiet()
    watcher.stop()
    assert watcher.rest() == ([], "")


def test_watch_lanes_stall_dead_unpushed_and_a_waiting_lane_relaunched_once_its_reply_lands(plain, watching):
    lab = plain
    lab.set_behaviour(
        f"""
        case "$(git branch --show-current)" in
            steward/stalls|steward/dies) steward lane heartbeat --phase working; exec sleep 60 ;;
            steward/fails)  # as `claude -p` fails: its final result's message, then exit 1
                steward lane heartbeat --phase working
                echo "You've hit your weekly limit · resets 3am"
                exit 1 ;;
            steward/hangs) exec sleep 60 ;;  # hangs before its first heartbeat, so stays starting
            steward/asks)
                if [ -e {lab.tmp}/asked ]; then steward lane done --outcome succeeded --body read; exit 0; fi
                touch {lab.tmp}/asked
                steward lane ask --question "ok?" --wait 0
                exec sleep 60 ;;
            steward/commits)
                git commit --quiet --allow-empty -m local
                steward lane done --outcome succeeded --body ok ;;
        esac
        """
    )
    old = {"STEWARD_CLOCK": T0, "GIT_COMMITTER_DATE": T0, "GIT_AUTHOR_DATE": T0}
    stalls, hangs, dies, fails, asks, commits = (
        lab.started("--kind", "author", "--branch", f"steward/{name}", env=old)
        for name in ("stalls", "hangs", "dies", "fails", "asks", "commits")
    )
    for lane, kind in (
        (stalls, "lane.heartbeat"),
        (dies, "lane.heartbeat"),
        (fails, "lane.exited"),
        (asks, "lane.ask"),
        (commits, "lane.exited"),
    ):
        lab.wait_kind(lane, kind)
    lab.wait(lambda: len(os.listdir(lab.calls)) == 6, what="every agent", lane=hangs)
    assert lab.status(fails) == "exited"  # never running: nothing runs an agent that failed

    def supervisor(lane):
        return next(event["data"] for event in lab.events(lane) if event["kind"] == "lane.supervisor")

    dead = supervisor(dies)
    process.stop_group(dead["pid"], dead["pid_start"])  # the lane's process is gone, with no lane.exited
    orphaned = supervisor(asks)
    # Its agent lives on, orphaned, while the lane waits; but without /proc steward finds no such agent and
    # relaunches nothing (DESIGN, "Process identity"), so there the agent ends too
    end = os.kill if Path("/proc").is_dir() else os.killpg
    end(orphaned["pid"], signal.SIGKILL)
    lab.wait(lambda: not process.alive(orphaned["pid"], orphaned["pid_start"]), what="the supervisor")

    # A synced line is foreign input: a lane started without a worktree is judged, and ends nothing; one
    # naming no lane is its subject's, so it is reported once, not again on every tick.
    malformed = {"lane": "lane_bad", "kind": "author", "backend": "plain"}
    lanes.append(lab.root, "lane_bad", "lane.started", malformed, {**os.environ, **old}, by="lane:lane_bad")
    nameless = {"kind": "author", "backend": "plain"}
    lanes.append(lab.root, "lane_none", "lane.started", nameless, {**os.environ, **old}, by="lane:lane_none")
    # A lane may name another tree and repo for the owner's git (and settle again): UNPUSHED reads the
    # launch record's.
    started = next(event["data"] for event in lab.events(commits) if event["kind"] == "lane.started")
    forged = {**started, "worktree": str(lab.tmp / "elsewhere"), "repo": "elsewhere"}
    for kind, data in (("lane.started", forged), ("lane.done", {"outcome": "succeeded", "body": "ok"})):
        lanes.append(lab.root, commits, kind, data, {**os.environ, **old}, by=lanes.actor(commits))

    watcher = watching("lanes", lab.root, LATER)
    assert watcher.line() == "START lanes -"
    lines = {watcher.line() for _ in range(7)}
    assert lines == {
        "STALL lane_bad no heartbeat or phase change for 1h00m (phase -)",
        "STALL lane_none no heartbeat or phase change for 1h00m (phase -)",
        f"STALL {stalls} no heartbeat or phase change for 1h00m (phase working)",
        f"STALL {hangs} no heartbeat or phase change for 1h00m (phase -)",
        f"DEAD {dies} no process runs it (running)",
        f"DEAD {fails} no process runs it (its agent exited 1: You've hit your weekly limit · resets 3am)",
        f"UNPUSHED {commits} 1 commits not pushed, the oldest for 1h00m",
    }
    watcher.quiet()  # each once; the lane waiting for its reply is neither stalled nor dead

    assert steward("lane", "reply", asks, "--body", "yes", cwd=lab.root, env=LATER).returncode == 0
    lab.wait_kind(asks, "lane.done")  # relaunched by the watcher, since no supervisor runs it
    assert subprocess.run(["pgrep", "-g", str(orphaned["pid"])], capture_output=True).returncode == 1
    calls = [lab.call(number) for number in range(1, 9)]
    runs = [call for call in calls if call and call["env"]["STEWARD_LANE"] == asks]
    assert len(runs) == 2 and "yes" in runs[1]["stdin"]  # relaunched once, with the reply
    watcher.quiet()


def test_a_lane_past_the_walks_bound_is_said_once_and_the_tick_checks_the_other_lanes(plain, capsys):
    # A live lane may fill its git directory past the bound of the link check that runs before every git of
    # steward's there (#197): each tick stops reading it there, says once that it cannot check that lane,
    # naming the bound, and checks the other lanes as ever.
    lab = plain
    lab.set_behaviour(
        "git commit --quiet --allow-empty -m local && steward lane done --outcome succeeded --body ok"
    )
    old = {"STEWARD_CLOCK": T0, "GIT_COMMITTER_DATE": T0, "GIT_AUTHOR_DATE": T0}
    filled, other = (
        lab.started("--kind", "author", "--branch", f"steward/{name}", env=old)
        for name in ("filled", "other")
    )
    for lane in (filled, other):
        lab.wait_kind(lane, "lane.exited")
    gitdir = Path(lanerecord.record(lab.root, filled)["gitdir"])
    (gitdir / "filled").mkdir()
    for name in range(10_001):
        (gitdir / "filled" / str(name)).touch()
    capsys.readouterr()
    for _ in range(2):
        lanewatch._tick_lanes(lab.root, {**os.environ, **LATER})
    (line,) = capsys.readouterr().err.splitlines()
    assert line.startswith(f"steward watch lanes: {filled}: "), line
    assert f"{gitdir} holds more than 10,000 entries, past which steward reads no further" in line
    assert [event["subject"] for event in logged(lab.root, "lane.unpushed")] == [f"lane:{other}"]


def test_a_supervisor_no_tmux_server_can_name_is_said_once_and_the_tick_still_checks_its_commits(
    plain, monkeypatch, capsys
):
    # A relaunch's new-session that timed out may still have started its supervisor, which each tick asks
    # tmux about: while no server answers, that is said once, not on every tick, and the lane's unpushed
    # commits are still said (gate r2 on PR #260).
    lab = plain
    lab.set_behaviour("git commit --quiet --allow-empty -m local")
    old = {"STEWARD_CLOCK": T0, "GIT_COMMITTER_DATE": T0, "GIT_AUTHOR_DATE": T0}
    lane = lab.started("--kind", "author", env=old)
    lab.wait_unlocked(lane, "lane.exited")
    lanerecord.update_record(
        lab.root, lane, supervisor={"via": "tmux", "tmux": f"steward-{lane}"}, exited=False
    )
    monkeypatch.setenv("STEWARD_TMUX", write_script(lab.bin / "tmux-fails", "exit 1").name)
    capsys.readouterr()
    for _ in range(3):
        lanewatch._tick_lanes(lab.root, {**os.environ, **LATER})
    (line,) = capsys.readouterr().err.splitlines()
    assert line.startswith(f"steward watch lanes: {lane}: no tmux server of steward's answered"), line
    assert [event["subject"] for event in logged(lab.root, "lane.unpushed")] == [f"lane:{lane}"]


def test_a_heartbeat_that_lands_after_the_watchers_snapshot_is_no_stall(project):
    environ = {**os.environ, **LATER}
    now = datetime.datetime.fromisoformat(LATER["STEWARD_CLOCK"]).timestamp()
    for lane in ("lane_quiet", "lane_beats"):
        report(project, lane, "lane.started", {"lane": lane, "kind": "author", "backend": "plain"})
        report(project, lane, "lane.heartbeat", {"phase": "working"})  # an hour before `now`
    snapshots = {lane: lanes.history(project, lane) for lane in ("lane_quiet", "lane_beats")}
    # The lane's heartbeat takes no lock, so it may land between the tick's snapshot and its decision.
    report(project, "lane_beats", "lane.heartbeat", {"phase": "testing"}, clock=LATER["STEWARD_CLOCK"])
    for rows in snapshots.values():
        lanewatch._check_lane(
            project, environ, now, PlainBackend(project, environ), lanes.fold(rows), rows, set()
        )
    stalls = [(event["subject"], event["data"]["text"]) for event in logged(project, "lane.stall")]
    assert stalls == [("lane:lane_quiet", "no heartbeat or phase change for 1h00m (phase working)")]


def test_a_lane_id_a_lane_forged_never_names_a_file_outside_the_lane_state(project):
    lane = "../../escape"  # a lane.started under `lane:../../escape`, as a lane may write
    report(project, lane, "lane.started", {"lane": lane, "kind": "author", "backend": "plain"})
    lanewatch._tick_lanes(project, dict(os.environ))
    state = lanerecord.state_dir(project)
    assert not (state / f"{lane}.lock").exists() and not list(state.parent.parent.glob("escape*"))


@pytest.mark.parametrize("kind", ["lane.stall", "lane.dead"])
def test_a_stall_or_dead_whose_text_a_lane_forged_long_with_the_blob_store_planted_is_recorded_inline(
    project, kind
):
    # A lane may forge its heartbeat's phase, or its exit's error, a few KB long, and plant the store: its
    # STALL or DEAD moved that text to a blob, which raised, so it was never recorded (#291). Cut to fit.
    report(project, "lane_1", "lane.started", {"lane": "lane_1", "kind": "author", "backend": "orca"})
    record = {"backend": "orca", "dispatch": "ctx_1", "worktree": str(project / "removed")}
    lanerecord.write_record(project, "lane_1", record)
    said = "w" * 5000
    if kind == "lane.stall":
        forge(project, "lane.heartbeat", (T0, {"phase": said}))
        text = fitted("no heartbeat or phase change for 1h00m (phase ", Written(said), ")")
    else:
        forge(project, "lane.exited", (T0, {"code": 1, "error": said}))
        text = fitted("its Orca worker no longer runs (", Written(f"its agent exited 1: {said}"), ")")
    store = planted(project)
    now = datetime.datetime.fromisoformat(LATER["STEWARD_CLOCK"]).timestamp()
    backend = types.SimpleNamespace(
        name="orca",
        alive=lambda lane: kind == "lane.stall",
        prompt=lambda lane: None,
        work=lambda lane: None,
    )
    rows = lanes.history(project, "lane_1")
    lanewatch._check_lane(project, {**os.environ, **LATER}, now, backend, lanes.fold(rows), rows, set())
    assert [event["data"]["text"] for event in logged(project, kind)] == [text] and CUT in text
    assert not any(store.iterdir())


# What lands between the tick's snapshot of a running lane and its lock, while nothing runs the lane (#351).
# Each but an exit that leaves nothing leaves the lane asked, or a reply or message the next tick relaunches
# it for: neither is DEAD. FIRST stands for the id of the first of them.
FIRST = "<first>"
RACES = {
    "ask": [("lane", "lane.ask", {"question": "Which way?", "options": []})],
    "exit": [
        ("root", "lane.message", {"text": "rebase"}),
        ("lane", "lane.resumed", {"session": "s1", "delivered": [FIRST]}),
        ("lane", "lane.exited", {"code": None, "error": "the agent could not start", "delivered": []}),
    ],
    "reply": [
        ("lane", "lane.ask", {"question": "Which way?", "options": []}),
        ("lane", "lane.exited", {"code": 0, "reason": "nothing unread"}),
        ("root", "lane.reply", {"ask": FIRST, "text": "left"}),
        ("root", "lane.supervisor", {"pid": 1, "relaunch": True}),
    ],
    "lane send": [
        ("lane", "lane.exited", {"code": 0, "reason": "nothing unread"}),
        ("root", "lane.message", {"text": "rebase"}),
        ("root", "lane.supervisor", {"pid": 1, "relaunch": True}),
    ],
    "relaunch": [
        ("root", "lane.message", {"text": "rebase"}),
        ("lane", "lane.resumed", {"session": "s1", "delivered": [FIRST]}),
    ],
    "exit, nothing left": [("lane", "lane.exited", {"code": 1, "reason": "nothing unread"})],
}


@pytest.mark.parametrize("event", RACES)
def test_a_lane_running_in_the_snapshot_is_judged_dead_as_its_events_under_the_lock_leave_it(project, event):
    report(project, "lane_1", "lane.started", {"lane": "lane_1", "kind": "author", "backend": "plain"})
    record = {"backend": "plain", "supervisor": {"pid": 1}, "session": "s1", "worktree": str(project / "no")}
    lanerecord.write_record(project, "lane_1", record)
    report(project, "lane_1", "lane.heartbeat", {"phase": "implementing"})
    rows = lanes.history(project, "lane_1")
    for by, kind, data in RACES[event]:
        if first := lanes.history(project, "lane_1")[len(rows) :]:
            data = json.loads(json.dumps(data).replace(json.dumps(FIRST), json.dumps(first[0]["id"])))
        actor = "root" if by == "root" else lanes.actor("lane_1")
        lanes.append(project, "lane_1", kind, data, {**os.environ, "STEWARD_CLOCK": T0}, by=actor)
    assert lanes.fold(rows).status == "running"
    backend = types.SimpleNamespace(name="plain", alive=lambda lane: False, prompt=lambda lane: False)
    now = datetime.datetime.fromisoformat(LATER["STEWARD_CLOCK"]).timestamp()
    lanewatch._check_lane(project, {**os.environ, **LATER}, now, backend, lanes.fold(rows), rows, set())
    assert len(logged(project, "lane.dead")) == (event == "exit, nothing left")


def test_an_error_a_lane_tick_meets_that_is_no_refusal_keeps_its_type(project, capsys):
    # A refusal reads as its text (#151); any other error is a bug, and only its type says which.
    report(project, "lane_1", "lane.started", {"lane": "lane_1", "kind": "author", "backend": "nosuch"})
    lanewatch._tick_lanes(project, dict(os.environ))
    assert capsys.readouterr().err == "steward watch lanes: lane_1: KeyError('nosuch')\n"


def test_low_memory_is_said_once_per_episode_with_the_lanes_that_hold_most_and_ends_none(plain):
    # Memory that falls below the floor while lanes run is said before the kernel kills something for it,
    # once until a lane may start again, not on each tick nor as it wavers around the floor, nor by a watcher
    # armed again, as each tick here is a new one's (#595). What a lane started outside its tree counts for
    # it, and steward ends no lane. Until a lane of the project's own holds more than the 2 GiB a start
    # keeps for one, nothing is said, nor recorded as said (#917). A `ps` that reports twenty times what is
    # held grows the lane.
    lab, said = plain, []
    tick = (
        "import os, pathlib; from steward import lanewatch;"
        " lanewatch._tick_lanes(pathlib.Path.cwd(), os.environ)"
    )

    grown, real = lab.tmp / "grown", shutil.which("ps")
    grown.mkdir()
    scaled = f"{real} \"$@\" | awk '{{print $1, $2, $3 * 20}}'"
    write_script(grown / "ps", f'[ "$1" = -A ] || exec {real} "$@"\n{scaled}')

    def ticks(available, ps=""):
        set_memory(available)
        argv, path = [sys.executable, "-c", tick], {**os.environ, "PYTHONPATH": str(CHECKOUT)}
        path["PATH"] = f"{ps}{os.pathsep}{path['PATH']}" if ps else path["PATH"]
        subprocess.run(argv, cwd=lab.root, env=path, check=True, timeout=TIMEOUT)
        host = events.host_id(lab.root, os.environ, create=True)
        return watch.after(lab.root, host, ["host.low"], None)

    assert ticks(8000, grown) == []  # no lane runs
    set_memory(60000)
    hold = "import time; held = b'x' * (120 << 20); time.sleep(60)"
    lab.set_behaviour(f'cd / && exec {sys.executable} -c "{hold}"')
    lane = lab.started("--kind", "author")
    tree = lanerecord.owned(lab.root, lane)["worktree"]
    lab.wait(lambda: process.resident([tree]).get(tree, 0) > 120, what="the lane's memory", lane=lane)
    assert ticks(8000) == []  # its lane holds little
    for available in (8191, 8000, 8200, 8000, 60000, 8000):  # the floor is 8192, a start needs 12288
        said.append(len(rows := ticks(available, grown)))
    assert said == [1, 1, 1, 1, 1, 2]
    line = watch.line_of(lab.root, watch.WATCHERS["lanes"], rows[0])
    low = "LOW memory 8191 MiB available on this host, below the floor of 8192 MiB (1/8 of this host's 65536 "
    low += "MiB, no [lanes] min_available_mb), so no lane starts; the lanes that hold most: "
    assert (held := re.fullmatch(rf"{re.escape(low + f'{lane} of {lab.root} ')}(\d+) MiB", line)), line
    assert int(held[1]) > 2048 and lab.running(lane)


# The MiB a live lane of the project's own and one of another project hold (None: it has none; else why it
# cannot be told), and the LOW lines that makes
@pytest.mark.parametrize(
    ("own", "theirs", "lines"),
    [
        (2048, 9000, 0),
        (2049, 0, 1),
        (None, 9000, 0),
        ("damaged record", 0, 1),
        ("unreadable lanes folder", 0, 1),
        ("unlisted processes", 0, 1),
        (None, "unlisted processes", 0),
    ],
)
def test_low_memory_is_said_only_where_a_lane_of_the_projects_own_holds_much_or_may(
    project, tmp_path, monkeypatch, request, own, theirs, lines
):
    register(other := tmp_path / "other", os.environ)
    (other / "local").mkdir(parents=True)
    used = {}

    def resident(tops):
        if "unlisted processes" in (own, theirs):
            raise OSError("no processes listed")
        return {tree: used[tree] for tree in tops if tree in used}

    monkeypatch.setattr(process, "resident", resident)
    set_memory(8000)
    with contextlib.ExitStack() as live:
        for root, lane, held in ((project, "lane_own", own), (other, "lane_other", theirs)):
            if held is None:
                continue
            used[tree := str(root / lane)] = held
            lanerecord.write_record(root, lane, {"backend": "plain", "kind": "author", "worktree": tree})
            live.enter_context(lanelock.locked(root, lane))  # as its start holds it
        if own == "damaged record":
            lanerecord.record_path(project, "lane_own").write_text("{")
        if own == "unreadable lanes folder":
            folder = lanerecord.state_dir(project)
            folder.chmod(0)
            request.addfinalizer(lambda: folder.chmod(0o700))
        lanewatch._memory(project, dict(os.environ))
    assert len(logged(project, "host.low")) == lines


@pytest.mark.parametrize("answers", [False, True])
def test_a_lane_whose_supervisor_ps_cannot_tell_about_is_said_once_and_judged_stall_and_unpushed(
    plain, monkeypatch, capsys, answers
):
    # Off Linux, steward asks ps whether a lane's supervisor runs. While ps fails, the tick says the system's
    # error once and takes the lane to run: never DEAD, never relaunched for its unread message, and still
    # STALL and UNPUSHED, which need no ps (#339). ps fails at once, or after it answered that no process
    # holds the pid, so the relaunch asks again under the lane's lock.
    lab = plain
    lab.set_behaviour("git commit --quiet --allow-empty -m local")
    old = {"STEWARD_CLOCK": T0, "GIT_COMMITTER_DATE": T0, "GIT_AUTHOR_DATE": T0}
    lane = lab.started("--kind", "author", env=old)
    lab.wait_unlocked(lane, "lane.exited")
    ended = subprocess.Popen(["true"])
    ended.wait()
    supervisor = {"via": "background", "pid": ended.pid, "pid_start": None, "unlisted": True}
    lanerecord.update_record(lab.root, lane, supervisor=supervisor, exited=False)
    lanes.append(lab.root, lane, "lane.message", {"text": "go on"}, {**os.environ, **old}, by="root")
    stand_ins = lab.tmp / "stand-ins"
    stand_ins.mkdir()
    answered, real = stand_ins / "answered", shutil.which("ps")
    write_script(stand_ins / "ps", f'[ -e {answered} ] && exit 2\ntouch {answered}\nexec {real} "$@"')
    if not answers:
        answered.touch()
    capsys.readouterr()
    with monkeypatch.context() as patched:
        patched.setenv("PATH", f"{stand_ins}{os.pathsep}{os.environ['PATH']}")
        patched.setattr(sys, "platform", "darwin")
        for _ in range(3):
            lanewatch._tick_lanes(lab.root, {**os.environ, **LATER})
    judged = [row["kind"] for row in lanes.history(lab.root, lane) if row["actor"].startswith("monitor:")]
    assert judged == ["lane.stall", "lane.unpushed"]
    assert capsys.readouterr().err.splitlines() == [f"steward watch lanes: {lane}: ps exited with status 2"]
