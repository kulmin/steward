"""`steward watch lanes` of a silent lane (`lanewatch._silent`): STALL only while its agent's own records
show no work, soon once its turn ended without a report, and LONG for one that works on in silence (#824)."""

import datetime
import json
import os

import pytest
from faketools import FIXTURES
from logfixtures import T0, report

from steward import codexhome, environment, lanerecord, lanes, lanewatch, orca, orcaworkers
from steward.dispatch import worktrees_dir
from steward.orcabackend import OrcaBackend
from steward.plain import PlainBackend

QUIET = "no heartbeat or phase change for {} (phase {})"
SESSION = "7f55a6eb-4cc4-4bd2-a4d0-f0a11b74a6fc"
# What Orca answered of a lane whose turn ended over a background shell, and of one over a background subagent
RECORDED = json.loads((FIXTURES / "orca" / "worker-list-waits.json").read_text())
SHELL, SUBAGENT = (row["projection"]["stage"] for row in RECORDED["result"]["workers"])


def at(minutes):
    return datetime.datetime.fromisoformat(T0) + datetime.timedelta(minutes=minutes)


def started(project, monkeypatch, backend, agent="claude"):
    """A lane at T0 whose agent runs, by its launch record."""
    report(project, "lane_1", "lane.started", {"lane": "lane_1", "kind": "author", "backend": backend.name})
    launch = {"dispatch": "ctx_1", "run": "run_1", "supervisor": {"pid": 1}, "session": SESSION}
    record = {"backend": backend.name, "agent": agent, "worktree": str(project / "no"), **launch}
    lanerecord.write_record(project, "lane_1", record)
    monkeypatch.setattr(backend, "prompt", lambda self, lane: False)
    monkeypatch.setattr(PlainBackend, "alive", lambda self, lane: True)


def said(project, minutes, before=lambda minute: None):
    """The STALL and LONG a tick a minute said of the lane, with the minute, `before` run ahead of each."""
    for minute in range(1, minutes + 1):
        before(minute)
        lanewatch._tick_lanes(project, {**os.environ, "STEWARD_CLOCK": at(minute).isoformat()})
    rows = [row for row in lanes.history(project, "lane_1") if row["kind"] in ("lane.stall", "lane.long")]
    minute = {at(each).timestamp(): each for each in range(minutes + 1)}
    times = [minute[datetime.datetime.fromisoformat(row["ts"]).timestamp()] for row in rows]
    texts = [(row["kind"].removeprefix("lane."), lanes.event_data(row)["text"]) for row in rows]
    return [(time, *text) for time, text in zip(times, texts, strict=True)]


def hooks(last):
    """Orca's answer of an agent whose turn runs, a hook each minute until `last`."""
    return lambda minute: ({"activity": "working"}, min(minute, last))


def ended(last):
    return lambda minute: ({"activity": "done"}, last) if minute >= last else hooks(last)(minute)


def waits(since):
    wait = SHELL["backgroundWait"] | {"since": at(since).timestamp() * 1000}
    return lambda minute: (SHELL | {"backgroundWait": wait}, since)


def until(*parts):
    """Each answer of `parts` until its minute, that one included."""
    return lambda minute: next(answer(minute) for last, answer in parts if minute <= last)


def refused(minute):
    raise orca.OrcaError("worker-list: no answer")


def prompts(minute):
    return {"activity": "waiting"}, minute


BEAT = (0, "lane", "lane.heartbeat", {"phase": "working"})
ASK = (0, "lane", "lane.ask", {"question": "Which way?", "options": []})
ESCALATION = (0, "lane", "lane.escalation", {"body": "blocked"})
MESSAGE = (4, "root", "lane.message", {"text": "go on", "message": "msg_1"})
NOTICE = (4, "lane", "lane.escalation", {"body": "1 message is still unread", "latest": "msg_1"})  # Orca's
READ = (5, "lane", "lane.read", {"ids": ["msg_1"]})
STEPS = "no heartbeat or phase change for 1h30m; its turn runs, its last step 0s ago"
WAITS = (
    "no heartbeat or phase change for 1h30m; its turn ended 1h28m ago, and it waits for its run: "
    "sleep 40; echo slept"
)


# The lane's events, what Orca answers of its agent at each minute, and what is said by the last
@pytest.mark.parametrize(
    ("events", "answers", "last", "lines"),
    [
        (
            [BEAT],
            hooks(100),
            200,
            [(90, "long", STEPS), (125, "stall", QUIET.format("2h05m", "working"))],
        ),
        ([BEAT], hooks(2), 60, [(27, "stall", QUIET.format("27m", "working"))]),
        ([BEAT], lambda minute: (SUBAGENT, 2), 60, [(27, "stall", QUIET.format("27m", "working"))]),
        ([BEAT], waits(2), 200, [(90, "long", WAITS)]),
        (
            [BEAT],
            until((40, waits(2)), (99, ended(41))),
            60,
            [(44, "stall", "its turn ended 3m ago without a report")],
        ),
        ([BEAT], ended(2), 60, [(5, "stall", "its turn ended 3m ago without a report")]),
        ([], ended(0), 60, [(25, "stall", QUIET.format("25m", "-"))]),
        ([ASK, BEAT], ended(2), 60, [(27, "stall", QUIET.format("27m", "working"))]),
        ([ESCALATION, BEAT], ended(2), 60, [(27, "stall", QUIET.format("27m", "working"))]),
        (
            [BEAT, MESSAGE],
            until((4, hooks(4)), (99, ended(5))),
            60,
            [(30, "stall", QUIET.format("30m", "working"))],
        ),
        (
            [BEAT, ESCALATION, MESSAGE, NOTICE, READ],
            ended(6),
            60,
            [(9, "stall", "its turn ended 3m ago without a report")],
        ),
        (
            [BEAT],
            until((30, prompts), (200, hooks(100))),
            200,
            [
                (25, "stall", QUIET.format("25m", "working")),
                (90, "long", STEPS),
                (125, "stall", QUIET.format("2h05m", "working")),
            ],
        ),
        (
            [BEAT],
            until((29, hooks(29)), (30, refused), (39, hooks(39)), (42, prompts), (99, hooks(50))),
            89,
            [(75, "stall", QUIET.format("1h15m", "working"))],
        ),
        ([BEAT], refused, 60, [(25, "stall", QUIET.format("25m", "working"))]),
    ],
    ids=[
        *("it works for very long, then hangs", "it hangs in its turn", "it waits for a subagent"),
        *("it waits for a background shell", "its background shell ended, then its turn"),
        *("its turn ended", "at its prompt before its first turn", "its ask is open", "it escalated"),
        *("a message it has not read", "its escalation was answered", "a prompt, long work, then a hang"),
        *("ticks that cannot read its turn", "Orca never answers"),
    ],
)
def test_an_orca_lane_is_stalled_only_while_its_agent_shows_no_work(
    project, monkeypatch, events, answers, last, lines
):
    # In one project 62 of 64 STALL lines named lanes that worked through a long turn or waited for a run of
    # their own (#824). What Orca cannot tell is a STALL as before.
    started(project, monkeypatch, OrcaBackend)
    now = 0

    def workers(environ, run):
        stage, hook = answers(now)
        shown = {"stage": stage, "liveness": {"observedAt": at(hook).timestamp() * 1000}}
        row = {"dispatchId": "ctx_1", "taskId": "task_1", "dispatchStatus": "dispatched", "projection": shown}
        return orcaworkers.read_workers({"workers": [row]})

    def happen(minute):
        nonlocal now
        now = minute
        for when, by, kind, data in events:
            if max(when, 1) == minute:
                clock = {**os.environ, "STEWARD_CLOCK": at(when).isoformat()}
                lanes.append(
                    project, "lane_1", kind, data, clock, by="root" if by == "root" else "lane:lane_1"
                )

    monkeypatch.setattr(orcaworkers, "workers", workers)
    monkeypatch.setattr(OrcaBackend, "unsent", lambda self, lane: None)
    assert said(project, last, happen) == lines


def written(path, minutes, *rows):
    """The rows of a transcript, last written `minutes` after T0."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    os.utime(path, (at(minutes).timestamp(),) * 2)


def meta(payload):
    return {"type": "session_meta", "payload": payload}


STARTED, COMPLETE, ABORTED = (
    {"type": "event_msg", "payload": {"type": kind}}
    for kind in ("task_started", "task_complete", "turn_aborted")
)


@pytest.mark.parametrize(
    ("rows", "line"),
    [
        ([STARTED, COMPLETE, STARTED], (36, "stall", QUIET.format("36m", "working"))),
        ([STARTED, COMPLETE], (14, "stall", "its turn ended 3m ago without a report")),
        ([STARTED, ABORTED], (14, "stall", "its turn ended 3m ago without a report")),
    ],
    ids=["its turn runs", "its turn ended", "its turn was cut"],
)
def test_a_codex_lane_on_orca_is_judged_by_its_own_session_which_orca_hears_nothing_of(
    project, monkeypatch, rows, line
):
    # Its home is steward's, without Orca's hooks. Newer sessions there, of a subagent, of a `codex exec` it
    # ran and one that names none, are not the lane's.
    started(project, monkeypatch, OrcaBackend, "codex")
    report(project, "lane_1", "lane.heartbeat", {"phase": "working"})
    monkeypatch.setattr(OrcaBackend, "alive", lambda self, lane: True)
    monkeypatch.setattr(OrcaBackend, "unsent", lambda self, lane: None)
    day = codexhome.codex_home(project, "lane_1") / "sessions/2026/10/16"
    written(day / "rollout-1.jsonl", 11, meta({"source": "cli"}), *rows)
    others = ({"source": {"subagent": "review"}}, {"source": "exec"}, "none")
    for number, payload in enumerate(others, start=2):
        written(day / f"rollout-{number}.jsonl", 11, meta(payload), STARTED, COMPLETE)
    assert said(project, 40) == [line]


@pytest.mark.parametrize("shows", ["its transcript", "a subagent's", "its log", "nothing"])
def test_a_plain_lane_whose_agent_writes_on_is_no_stall(project, monkeypatch, shows):
    # A headless agent runs one turn, whose steps Claude writes to its transcript, Codex to the lane's log.
    started(project, monkeypatch, PlainBackend, "codex" if shows == "its log" else "claude")
    report(project, "lane_1", "lane.heartbeat", {"phase": "working"})
    projects = environment.claude_dir(os.environ) / "projects" / "-tree"
    paths = {
        "its transcript": projects / f"{SESSION}.jsonl",
        "a subagent's": projects / SESSION / "subagents" / "agent-1.jsonl",
        "its log": worktrees_dir(project) / "lane_1.log",
    }
    if shows in paths:
        written(paths[shows], 20)
    minute = 45 if shows in paths else 25
    assert said(project, 60) == [(minute, "stall", QUIET.format(f"{minute}m", "working"))]
