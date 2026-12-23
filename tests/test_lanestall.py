"""`steward watch lanes` of a silent lane (`lanestall`): STALL only while nothing shows that its agent works,
soon once its turn ended without a report, and LONG for one that works on without a word (#824)."""

import datetime
import json
import os
import subprocess
import sys

import pytest
from helpers import TIMEOUT
from logfixtures import T0, report

from steward import codexhome, environment, lanerecord, lanes, lanewatch, process
from steward.dispatch import worktrees_dir
from steward.orcabackend import OrcaBackend

BEAT = "steward lane heartbeat --phase working; "
IDLE = "exec sleep 60"  # what the agent started runs, and does nothing: a hung build
WORKS = (
    "for n in $(seq 300); do sleep 60 & sleep 0.1; done; wait"  # it starts process after process, as a build
)
SAYS = {"lane.stall", "lane.long", "lane.prompt", "lane.unsent", "lane.dead"}
QUIET = "no heartbeat or phase change for {} (phase working)"
ENDED = "its turn ended {} ago without a report, and nothing it started works"


def judged(root, lane):
    """What `watch lanes` said of the lane, but for its commits."""
    rows = [row for row in lanes.history(root, lane) if row["kind"] in SAYS]
    return [(row["kind"].removeprefix("lane."), lanes.event_data(row)["text"]) for row in rows]


def at(start, minutes):
    return datetime.datetime.fromisoformat(start) + datetime.timedelta(minutes=minutes)


def tick(root, start, minutes, **env):
    clock = {"STEWARD_CLOCK": at(start, minutes).isoformat()}
    lanewatch._tick_lanes(root, {**os.environ, **clock, **env})


# What Orca shows of a Claude lane's agent at each tick: the minutes after its heartbeat, its activity, the
# minute of its last hook, and the minute from which it waits for a background run of its own.
@pytest.mark.parametrize(
    ("behaviour", "ticks", "said"),
    [
        (BEAT + IDLE, [(30, "working", 29), (60, "working", 58)], []),
        (BEAT + WORKS, [(m, "working", 2, 2) for m in (5, 15, 28)] + [(40, "unknown", None, 2)], []),
        (BEAT + WORKS, [(m, "unknown", None) for m in (5, 15, 28, 40)], []),
        (
            BEAT + IDLE,
            [(m, "working", 2, 2) for m in (5, 15, 26, 28)],
            [("stall", QUIET.format("28m"))],
        ),
        (BEAT + IDLE, [(m, "done", 2) for m in (5, 6, 9, 10)], [("stall", ENDED.format("7m"))]),
        (BEAT + WORKS, [(m, "done", 2) for m in (5, 8, 11, 28)], []),
        (IDLE, [(m, "done", 0) for m in (5, 8, 11)], []),
        (BEAT + "steward lane escalate --body blocked; " + IDLE, [(m, "done", 2) for m in (5, 8, 11)], []),
        (BEAT + IDLE, [(5, "unknown", None), (26, "unknown", None)], [("stall", QUIET.format("26m"))]),
        (BEAT + IDLE, [(5, "waiting", 2), (26, "waiting", 2)], [("stall", QUIET.format("26m"))]),
        (
            BEAT + IDLE,
            [(30, "done", 30), (91, "working", 90), (95, "working", 94), (120, "unknown", None)],
            [
                (
                    "long",
                    "a turn has run for 1h01m, last seen at work 1m ago, with no heartbeat or phase change "
                    "for 1h31m",
                ),
                ("stall", QUIET.format("2h00m")),
            ],
        ),
    ],
    ids=[
        *("its turn runs", "its background run works", "a long command works, no hook for long"),
        *("its background run hangs", "its turn ended", "its turn ended, what it started works"),
        *("at its prompt before its first turn", "it escalated, then ended its turn"),
        *("Orca cannot tell", "it waits on a prompt"),
        "it works on for very long, then hangs",
    ],
)
def test_an_orca_lane_is_stalled_only_while_nothing_shows_that_its_agent_works(orca, behaviour, ticks, said):
    # In one project 62 of 64 STALL lines named lanes that worked through a long turn or waited for a run of
    # their own (#824). A run that does nothing hides no lane, and what Orca cannot tell is a STALL as before.
    lab = orca
    lab.set_behaviour(behaviour)
    lane = lab.started("--kind", "investigate")
    if behaviour.startswith(BEAT):
        lab.wait_kind(lane, "lane.escalation" if "escalate" in behaviour else "lane.heartbeat")
    start, tree, before = lab.events(lane)[-1]["ts"], lanerecord.owned(lab.root, lane)["worktree"], set()

    def running():
        return {pid for pid, cwd in process.cwds().items() if cwd == tree}

    for minutes, activity, hook, *since in ticks:
        turn = {"stage": {"activity": activity}}
        if hook is not None:
            turn["observedAt"] = at(start, hook).timestamp() * 1000
        if since:
            turn["stage"]["backgroundWait"] = {
                "since": at(start, since[0]).timestamp() * 1000,
                "commands": ["make"],
            }
        if WORKS in behaviour:  # each look finds one more process running
            lab.wait(lambda seen=before: len(running() - seen) > 1, what="a new process", lane=lane)
            before = running()
        tick(lab.root, start, minutes, FAKE_ORCA_TURN=json.dumps(turn))
    assert judged(lab.root, lane) == said


def written(path, start, minutes, *rows):
    """The rows of a transcript, last written `minutes` after `start`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    os.utime(path, (at(start, minutes).timestamp(),) * 2)


META = {"type": "session_meta", "payload": {"source": "cli"}}
SUBAGENT = {"type": "session_meta", "payload": {"source": {"subagent": "review"}}}
STARTED, COMPLETE, ABORTED = (
    {"type": "event_msg", "payload": {"type": kind}}
    for kind in ("task_started", "task_complete", "turn_aborted")
)


@pytest.mark.parametrize(
    ("rows", "said"),
    [
        ([STARTED, COMPLETE, STARTED], []),
        ([STARTED, COMPLETE], [("stall", ENDED.format("9m"))]),
        ([STARTED, ABORTED], [("stall", ENDED.format("9m"))]),
    ],
    ids=["its turn runs", "its turn ended", "its turn was cut"],
)
def test_a_codex_lane_on_orca_is_judged_by_its_own_session_which_orca_hears_nothing_of(
    project, monkeypatch, rows, said
):
    # Its home is steward's, without Orca's hooks. A subagent's session there, the newest, is not the lane's.
    report(project, "lane_1", "lane.started", {"lane": "lane_1", "kind": "author", "backend": "orca"})
    record = {"backend": "orca", "agent": "codex", "dispatch": "ctx_1", "worktree": str(project / "no")}
    lanerecord.write_record(project, "lane_1", record)
    report(project, "lane_1", "lane.heartbeat", {"phase": "working"})
    monkeypatch.setattr(OrcaBackend, "alive", lambda self, lane: True)
    day = codexhome.codex_home(project, "lane_1") / "sessions/2026/10/16"
    for minutes in (12, 16, 20, 34):
        step = 11 if said else minutes - 1
        written(day / "rollout-1-own.jsonl", T0, step, META, *rows)
        written(day / "rollout-2-other.jsonl", T0, step, SUBAGENT, STARTED, COMPLETE)
        tick(project, T0, minutes)
    if said:  # ended at 11, first looked at at 12: 3 minutes on, at the tick of 16
        said = [("stall", ENDED.format("5m"))]
    assert judged(project, "lane_1") == said


@pytest.mark.parametrize("shows", ["its transcript", "a subagent's", "its log", "nothing"])
def test_a_plain_lane_whose_agent_writes_on_is_no_stall(plain, shows):
    # A headless agent runs one turn, whose steps Claude writes to its transcript, Codex to the lane's log.
    lab = plain
    lab.set_behaviour(BEAT + IDLE)
    lane = lab.started("--kind", "author", env={"STEWARD_CLOCK": T0})
    lab.wait_kind(lane, "lane.heartbeat")
    projects = environment.claude_dir(os.environ) / "projects" / "-tree"
    if shows == "its log":
        lanerecord.update_record(lab.root, lane, agent="codex")
    session = lanerecord.owned(lab.root, lane)["session"]
    paths = {
        "its transcript": projects / f"{session}.jsonl",
        "a subagent's": projects / session / "subagents" / "agent-1.jsonl",
        "its log": worktrees_dir(lab.root) / f"{lane}.log",
    }
    for minutes in (30, 60):
        if shows in paths:
            written(paths[shows], T0, minutes - 2)
        tick(lab.root, T0, minutes)
    assert judged(lab.root, lane) == ([("stall", QUIET.format("30m"))] if shows == "nothing" else [])


def test_what_an_agent_started_is_every_process_at_work_in_its_tree_but_the_agent_itself(
    tmp_path, monkeypatch
):
    # The agent's own work at its prompt is no work of the lane's; another agent it runs is. ps cuts what it
    # prints to COLUMNS, which a terminal's shell may export.
    monkeypatch.setenv("COLUMNS", "40")
    (tree := tmp_path / "tree").mkdir()
    for name in ("claude", "build"):
        (tmp_path / name).symlink_to(sys.executable)
    busy = "import sys, time; print(flush=True)\nwhile time.process_time() < 1.2: pass\nsys.stdin.read()"
    nested = f"import subprocess; subprocess.run([{str(tmp_path / 'build')!r}, '-c', {busy!r}], cwd='/')"
    agent = f"import subprocess; subprocess.run([{str(tmp_path / 'claude')!r}, '-c', {nested!r}])"
    child = subprocess.Popen(
        [tmp_path / "claude", "-c", agent], cwd=tree, stdin=subprocess.PIPE, stdout=subprocess.PIPE
    )
    try:
        child.stdout.readline()
        below = process.below(child.pid)
        deadline = datetime.datetime.now() + datetime.timedelta(seconds=TIMEOUT)
        while max((used := process.started(str(tree), "claude")).values()) < 1:
            assert datetime.datetime.now() < deadline, used
        assert len(below) == 2 and used.keys() == set(below)
    finally:
        child.communicate()


@pytest.mark.parametrize(
    ("said", "seconds"), [("0:03.50", 3.5), ("62:01.25", 3721.25), ("1-02:00:01", 93601), ("00:01:10", 70)]
)
def test_a_cpu_time_reads_the_same_as_macos_and_linux_write_it(said, seconds):
    assert process._seconds(said) == seconds
