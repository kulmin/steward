"""`steward watch lanes`: how it relaunches a lane, and what it says of a message no relaunch delivers."""

import datetime
import json
import os
import subprocess
import sys
import types

import pytest
from logfixtures import LATER, T0, logged, report

from steward import blobs, lanerecord, lanes, lanewatch, process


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
        written = lanerecord.record_path(lab.root, lane)
        found = json.loads(written.read_text())
        supervisor = found["supervisor"] | {"pid": ending.pid, "pid_start": process.start_time(ending.pid)}
        written.write_text(json.dumps(found | {"argv": [*found["argv"], "--x\0"], "supervisor": supervisor}))
        lanes.append(lab.root, lane, "lane.message", {"text": "go on"}, at, by="root")
        capsys.readouterr()
        for _ in range(lanes.MAX_DELIVERIES):
            lanewatch._tick_lanes(lab.root, {**os.environ, **LATER})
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
    written = lanerecord.record_path(lab.root, lane)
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
    lanerecord.write_record(project, "lane_1", record)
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
    lanewatch._check_lane(project, {**os.environ, **LATER}, now, backend, lanes.fold(rows), rows, set())
    step = "fix the cause, then `steward lane send lane_1` it again, or retire the lane"
    said = [f"no relaunch is left to deliver message {message} ({cause}): {step}"] if cause else []
    assert [event["data"]["text"] for event in logged(project, "lane.undelivered")] == said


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
