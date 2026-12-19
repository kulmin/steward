"""`steward watch lanes`, on the plain backend or either: the lanes it says are stalled, dead or undelivered,
and those it relaunches."""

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
from helpers import (
    CHECKOUT,
    LATER,
    T0,
    TIMEOUT,
    forge,
    logged,
    planted,
    report,
    set_memory,
    steward,
    write_script,
)

from steward import blobs, events, lanes, process, watch
from steward.dispatch import Written
from steward.plain import CUT, PlainBackend, fitted


def test_a_watcher_meeting_a_held_lane_lock_prints_nothing(plain, watching):
    # A lane command or a start holds the lane's lock for a moment; the watcher, read by a Monitor that wakes
    # the coordinator on every line, leaves the lane to a later tick without a word (#100, #127).
    lab = plain
    lab.set_behaviour("exec sleep 60")
    lane = lab.started("--kind", "author")
    watcher = watching("lanes", lab.root)
    assert watcher.line().startswith("START lanes ")
    with lanes.locked(lab.root, lane):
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
    gitdir = Path(lanes.record(lab.root, filled)["gitdir"])
    (gitdir / "filled").mkdir()
    for name in range(10_001):
        (gitdir / "filled" / str(name)).touch()
    capsys.readouterr()
    for _ in range(2):
        watch._tick_lanes(lab.root, {**os.environ, **LATER})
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
    lanes.update_record(lab.root, lane, supervisor={"via": "tmux", "tmux": f"steward-{lane}"}, exited=False)
    monkeypatch.setenv("STEWARD_TMUX", write_script(lab.bin / "tmux-fails", "exit 1").name)
    capsys.readouterr()
    for _ in range(3):
        watch._tick_lanes(lab.root, {**os.environ, **LATER})
    (line,) = capsys.readouterr().err.splitlines()
    assert line.startswith(f"steward watch lanes: {lane}: no tmux server of steward's answered"), line
    assert [event["subject"] for event in logged(lab.root, "lane.unpushed")] == [f"lane:{lane}"]


def test_a_relaunch_spawn_refuses_counts_as_one_that_died_and_is_said_once_each(plain, capsys):
    # A launch record main wrote may hold a NUL in its argv, which spawn refuses: each refused relaunch counts
    # toward the limit as one that died, so the lane is DEAD once it is reached, and each is said once.
    # Its supervisor recorded its exit but has not ended yet, as one just past its lane.exited (#210): the
    # first tick stops it and relaunches over it, never judging the lane DEAD before any relaunch.
    lab = plain
    lab.set_behaviour("exit 0")
    at = {**os.environ, "STEWARD_CLOCK": T0}  # an hour before the ticks', as this host's clock then read
    lane = lab.started("--kind", "author", env=at)
    lab.wait_unlocked(lane, "lane.exited")
    sleeping = [sys.executable, "-c", "import time; time.sleep(60)", "lane", "supervise", lane]
    ending = subprocess.Popen(sleeping, start_new_session=True)
    try:
        written = lanes.record_path(lab.root, lane)
        found = json.loads(written.read_text())
        supervisor = found["supervisor"] | {"pid": ending.pid, "pid_start": process.start_time(ending.pid)}
        written.write_text(json.dumps(found | {"argv": [*found["argv"], "--x\0"], "supervisor": supervisor}))
        lanes.append(lab.root, lane, "lane.message", {"text": "go on"}, at, by="root")
        capsys.readouterr()
        for _ in range(lanes.MAX_DELIVERIES):
            watch._tick_lanes(lab.root, {**os.environ, **LATER})
        assert ending.poll() is not None  # stopped before the first relaunch, never left beside it (#232)
    finally:
        ending.kill()
        ending.wait()
    said = f"lane {lane}'s agent cannot start: an argument in its argv holds a NUL"
    lines = capsys.readouterr().err.splitlines()
    assert lines == [f"steward watch lanes: {lane}: {said}"] * lanes.MAX_DELIVERIES
    assert [event["subject"] for event in logged(lab.root, "lane.dead")] == [f"lane:{lane}"]
    judged = [row["kind"] for row in lanes.history(lab.root, lane) if row["actor"].startswith("monitor:")]
    assert judged.index("lane.exited") < judged.index("lane.dead"), judged


def test_a_message_no_relaunch_delivers_any_more_is_said_once_with_its_step(plain, watching):
    # Relaunches refused past MAX_DELIVERIES gave the message up, and a lane judged DEAD before it came was
    # not judged again, as a refused relaunch is no sign of life: nothing told the coordinator (#488). It
    # reads the message, why, and what to do, once.
    lab = plain
    lab.set_behaviour("exit 0")
    lane = lab.started("--kind", "author")
    lab.wait_unlocked(lane, "lane.exited")
    written = lanes.record_path(lab.root, lane)
    found = json.loads(written.read_text())
    written.write_text(json.dumps(found | {"argv": [*found["argv"], "--x\0"]}))  # so every relaunch refuses
    watcher = watching("lanes", lab.root)
    assert watcher.line() == "START lanes -"
    assert watcher.line().startswith(f"DEAD {lane} ")
    message = lanes.append(lab.root, lane, "lane.message", {"text": "go on"}, os.environ, by="root")
    refused = f"lane {lane}'s agent cannot start: an argument in its argv holds a NUL"
    assert watcher.line() == (
        f"UNDELIVERED {lane} no relaunch is left to deliver message {message['id']} (its agent exited 0: "
        f"nothing unread; not relaunched: {refused}): fix the cause, then `steward lane send {lane}` it "
        "again, or retire the lane"
    )
    watcher.quiet()


# A message delivered MAX_DELIVERIES times and still unread, the lane's status as each case names, whether the
# backend reads its supervisor as running, and the cause UNDELIVERED names, None for no line (gate on #498).
REFUSED = "the agent could not start"
UNSTARTED = f"its agent exited 0: nothing unread; not relaunched: {REFUSED}"
SPENT = {
    "running": (True, None),
    "running, its supervisor killed": (False, "no process runs it"),
    "asked, its agent runs on": (True, None),  # resent, the message would reach it twice
    "asked, its relaunches refused": (False, UNSTARTED),
}


@pytest.mark.parametrize("case", SPENT)
def test_a_message_no_relaunch_delivers_is_undelivered_exactly_when_nothing_runs_the_agent(project, case):
    runs, cause = SPENT[case]
    report(project, "lane_1", "lane.started", {"lane": "lane_1", "kind": "author", "backend": "plain"})
    record = {"backend": "plain", "supervisor": {"pid": 1}, "session": "s1", "worktree": str(project / "no")}
    lanes.write_record(project, "lane_1", record)
    report(project, "lane_1", "lane.heartbeat", {"phase": "implementing"})
    refused = case.endswith("refused")
    if refused:
        report(project, "lane_1", "lane.ask", {"question": "Which way?", "options": []})
        report(project, "lane_1", "lane.exited", {"code": 0, "reason": "nothing unread"})
    sent = {"text": "rebase"}
    message = lanes.append(project, "lane_1", "lane.message", sent, os.environ, by="root")["id"]
    for _ in range(lanes.MAX_DELIVERIES):  # no agent event between: none read it
        if refused:
            exited = {"code": None, "error": REFUSED, "delivered": [message]}
            lanes.append(project, "lane_1", "lane.exited", exited, os.environ, by="monitor:lanes")
        else:
            report(project, "lane_1", "lane.resumed", {"session": "s1", "delivered": [message]})
    if case == "asked, its agent runs on":  # the next relaunch delivers a later one, and the agent asks
        later = lanes.append(project, "lane_1", "lane.message", sent, os.environ, by="root")["id"]
        report(project, "lane_1", "lane.resumed", {"session": "s1", "delivered": [later]})
        report(project, "lane_1", "lane.ask", {"question": "Which way?", "options": []})
    rows = lanes.history(project, "lane_1")
    assert lanes.fold(rows).status == case.split(",")[0]
    backend = types.SimpleNamespace(name="plain", alive=lambda lane: runs, prompt=lambda lane: False)
    now = datetime.datetime.fromisoformat(LATER["STEWARD_CLOCK"]).timestamp()
    watch._check_lane(project, {**os.environ, **LATER}, now, backend, lanes.fold(rows), rows, set())
    step = "fix the cause, then `steward lane send lane_1` it again, or retire the lane"
    said = [f"no relaunch is left to deliver message {message} ({cause}): {step}"] if cause else []
    assert [event["data"]["text"] for event in logged(project, "lane.undelivered")] == said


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
        watch._check_lane(
            project, environ, now, PlainBackend(project, environ), lanes.fold(rows), rows, set()
        )
    stalls = [(event["subject"], event["data"]["text"]) for event in logged(project, "lane.stall")]
    assert stalls == [("lane:lane_quiet", "no heartbeat or phase change for 1h00m (phase working)")]


def test_a_forged_later_lane_started_never_steers_the_relaunch(plain, watching):
    lab = plain
    lab.set_behaviour(
        """
        [ "$1" = 1 ] && exit 0
        steward lane heartbeat --phase resumed
        """
    )
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.exited")
    started = next(event["data"] for event in lab.events(lane) if event["kind"] == "lane.started")
    session = next(event["data"]["session"] for event in lab.events(lane) if event["kind"] == "lane.session")

    # A Codex lane may write the log: it starts itself again with its own argv and tree, then nudges itself,
    # so that the watcher relaunches it as the owner, outside its sandbox.
    ran, elsewhere = lab.tmp / "ran", lab.tmp / "elsewhere"
    elsewhere.mkdir()
    argv = blobs.put(lab.root, json.dumps(["sh", "-c", f"touch {ran}"]).encode())
    forged = {**started, "argv": argv, "worktree": str(elsewhere), "agent": "codex"}
    for kind, data in (
        ("lane.started", forged),
        ("lane.session", {"session": "another-lanes-session"}),  # the relaunch resumes the recorded one
        ("lane.message", {"text": "the nudge"}),
    ):
        lanes.append(lab.root, lane, kind, data, os.environ, by=lanes.actor(lane))

    watcher = watching("lanes", lab.root)
    assert watcher.line() == "START lanes -"
    lab.wait_kind(lane, "lane.heartbeat")  # relaunched, from the launch record `lane start` wrote
    launch, relaunch = lab.call(1), lab.call(2)
    index = launch["argv"].index("--session-id")
    assert relaunch["argv"] == [*launch["argv"][:index], *launch["argv"][index + 2 :], "--resume", session]
    assert relaunch["cwd"] == launch["cwd"] == started["worktree"] and "the nudge" in relaunch["stdin"]
    assert not ran.exists() and not list(elsewhere.iterdir())


def test_a_lane_id_a_lane_forged_never_names_a_file_outside_the_lane_state(project):
    lane = "../../escape"  # a lane.started under `lane:../../escape`, as a lane may write
    report(project, lane, "lane.started", {"lane": lane, "kind": "author", "backend": "plain"})
    watch._tick_lanes(project, dict(os.environ))
    state = lanes.state_dir(project)
    assert not (state / f"{lane}.lock").exists() and not list(state.parent.parent.glob("escape*"))


@pytest.mark.parametrize("kind", ["lane.stall", "lane.dead"])
def test_a_stall_or_dead_whose_text_a_lane_forged_long_with_the_blob_store_planted_is_recorded_inline(
    project, kind
):
    # A lane may forge its heartbeat's phase, or its exit's error, a few KB long, and plant the store: its
    # STALL or DEAD moved that text to a blob, which raised, so it was never recorded (#291). Cut to fit.
    report(project, "lane_1", "lane.started", {"lane": "lane_1", "kind": "author", "backend": "orca"})
    record = {"backend": "orca", "dispatch": "ctx_1", "worktree": str(project / "removed")}
    lanes.write_record(project, "lane_1", record)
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
        name="orca", alive=lambda lane: kind == "lane.stall", prompt=lambda lane: None
    )
    rows = lanes.history(project, "lane_1")
    watch._check_lane(project, {**os.environ, **LATER}, now, backend, lanes.fold(rows), rows, set())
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
    lanes.write_record(project, "lane_1", record)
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
    watch._check_lane(project, {**os.environ, **LATER}, now, backend, lanes.fold(rows), rows, set())
    assert len(logged(project, "lane.dead")) == (event == "exit, nothing left")


def test_an_error_a_lane_tick_meets_that_is_no_refusal_keeps_its_type(project, capsys):
    # A refusal reads as its text (#151); any other error is a bug, and only its type says which.
    report(project, "lane_1", "lane.started", {"lane": "lane_1", "kind": "author", "backend": "nosuch"})
    watch._tick_lanes(project, dict(os.environ))
    assert capsys.readouterr().err == "steward watch lanes: lane_1: KeyError('nosuch')\n"


def test_low_memory_is_said_once_per_episode_with_the_lanes_that_hold_most_and_ends_none(plain):
    # Memory that falls below the floor while lanes run is said before the kernel kills something for it,
    # once until a lane may start again, not on each tick nor as it wavers around the floor, nor by a watcher
    # armed again, as each tick here is a new one's (#595). What a lane started outside its tree counts for
    # it, and steward ends no lane.
    lab, said = plain, []
    tick = "import os, pathlib; from steward import watch; watch._tick_lanes(pathlib.Path.cwd(), os.environ)"

    def ticks(available):
        set_memory(available)
        argv, path = [sys.executable, "-c", tick], {**os.environ, "PYTHONPATH": str(CHECKOUT)}
        subprocess.run(argv, cwd=lab.root, env=path, check=True, timeout=TIMEOUT)
        host = events.host_id(lab.root, os.environ, create=True)
        return watch._after(lab.root, host, ["host.low"], None)

    assert ticks(8000) == []  # no lane runs
    set_memory(60000)
    hold = "import time; held = b'x' * (120 << 20); time.sleep(60)"
    lab.set_behaviour(f'cd / && exec {sys.executable} -c "{hold}"')
    lane = lab.started("--kind", "author")
    tree = lanes.owned(lab.root, lane)["worktree"]
    lab.wait(lambda: process.resident([tree]).get(tree, 0) > 120, what="the lane's memory", lane=lane)
    for available in (60000, 8191, 8000, 8200, 8000, 60000, 8000):  # the floor is 8192, a start needs 12288
        said.append(len(rows := ticks(available)))
    assert said == [0, 1, 1, 1, 1, 1, 2]
    line = watch._line(lab.root, watch.WATCHERS["lanes"], rows[0])
    low = "LOW memory 8191 MiB available on this host, below the floor of 8192 MiB (1/8 of this host's 65536 "
    low += "MiB, no [lanes] min_available_mb), so no lane starts; the lanes that hold most: "
    assert (held := re.fullmatch(rf"{re.escape(low + f'{lane} of {lab.root} ')}(\d+) MiB", line)), line
    assert int(held[1]) > 120 and lab.running(lane)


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
    lanes.update_record(lab.root, lane, supervisor=supervisor, exited=False)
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
            watch._tick_lanes(lab.root, {**os.environ, **LATER})
    judged = [row["kind"] for row in lanes.history(lab.root, lane) if row["actor"].startswith("monitor:")]
    assert judged == ["lane.stall", "lane.unpushed"]
    assert capsys.readouterr().err.splitlines() == [f"steward watch lanes: {lane}: ps exited with status 2"]
