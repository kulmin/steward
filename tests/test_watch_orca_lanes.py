"""`steward watch lanes` of lanes on Orca: what it reads of their worker and terminal, against the fake
`orca-ide` (`fakeorca.py`)."""

import datetime
import fcntl
import json
import os
import types
from pathlib import Path

import pytest
from helpers import steward
from lanefixtures import git
from logfixtures import LATER, T0, logged, report
from orcafixtures import data_of, fake_orca

from steward import inbox, laneaction, lanerecord, lanes, lanewatch, orcaterminals, watch
from steward.log import fitted
from steward.orcabackend import OrcaBackend
from steward.refusals import Written


def test_an_orca_lane_a_reply_wakes_before_the_lock_is_dead_once_its_worker_is_gone(project):
    # Nothing relaunches an Orca lane, so the reply it can no longer read leaves it DEAD on this tick.
    report(project, "lane_1", "lane.started", {"lane": "lane_1", "kind": "author", "backend": "orca"})
    record = {"backend": "orca", "dispatch": "ctx_1", "worktree": str(project / "removed")}
    lanerecord.write_record(project, "lane_1", record)
    report(project, "lane_1", "lane.ask", {"question": "Which way?", "options": []})
    rows = lanes.history(project, "lane_1")
    reply = {"ask": rows[-1]["id"], "text": "left"}
    lanes.append(project, "lane_1", "lane.reply", reply, os.environ, by="root")
    assert lanes.fold(lanes.history(project, "lane_1")).status == "running"
    backend = types.SimpleNamespace(name="orca", alive=lambda lane: False, prompt=lambda lane: None)
    now = datetime.datetime.fromisoformat(LATER["STEWARD_CLOCK"]).timestamp()
    lanewatch._check_lane(project, {**os.environ, **LATER}, now, backend, lanes.fold(rows), rows, set())
    assert len(logged(project, "lane.dead")) == 1


def test_watch_lanes_reports_an_orca_lane_dead_once_its_worker_no_longer_runs(orca, watching):
    lab = orca
    lab.set_behaviour("steward lane heartbeat --phase working; exec sleep 60")
    lives, stopped = lab.started("--kind", "investigate"), lab.started("--kind", "investigate")
    for lane in (lives, stopped):
        lab.wait_kind(lane, "lane.heartbeat")
    lab.reported(stopped)
    watcher = watching("lanes", lab.root)
    assert watcher.line() == "START lanes -"
    assert watcher.line() == f"DEAD {stopped} its Orca worker no longer runs (running)"
    watcher.quiet()


def test_watch_lanes_reports_an_orca_lane_whose_agent_waits_on_a_prompt_at_its_first_tick(orca, watching):
    # A gate's agent sat 25 minutes on Claude Code's prompt for a command it could not check, which bypass
    # mode does not skip, and only STALL said anything (#332). Orca shows the wait: the watcher's first tick
    # says it, its next one comes only after the test, and a later tick says the same prompt no more. A lane
    # that only works is said nothing of.
    lab = orca
    lab.set_behaviour(
        """
        steward lane heartbeat --phase reviewing > /dev/null 2>&1
        if [ "$1" = 1 ]; then
            printf '%s\\n' 'Bash command' "  sh -c 'rm -rf build'" \\
                'This shell -c script runs rm and could not be checked.' 'Do you want to proceed?'
        else
            echo 'Reviewing the diff'
        fi
        exec sleep 60
        """
    )
    lane, works = lab.started("--kind", "investigate"), lab.started("--kind", "investigate")
    for each, last in ((lane, "proceed?\n"), (works, "diff\n")):
        screen = lab.orca / f"{data_of(lab, each, 'lane.dispatched')['terminal']}.log"
        lab.wait(lambda path=screen, end=last: path.read_text().endswith(end), what="its screen", lane=each)
    watcher = watching("lanes", lab.root, interval=600)
    assert watcher.line() == "START lanes -"
    assert watcher.line() == (
        f"PROMPT {lane} its agent waits on an input prompt; its terminal shows: Bash command sh -c 'rm -rf "
        "build' This shell -c script runs rm and could not be checked. Do you want to proceed?"
    )
    watcher.quiet()
    lanewatch._tick_lanes(lab.root, dict(os.environ))
    assert lab.kinds(lane).count("lane.prompt") == 1


def after_dispatch(lab, lane, seconds):
    """A clock `seconds` after the lane's dispatch, as `STEWARD_CLOCK`, for a tick that judges it."""
    at = datetime.datetime.fromisoformat(
        next(e["ts"] for e in lab.events(lane) if e["kind"] == "lane.dispatched")
    )
    return {"STEWARD_CLOCK": (at + datetime.timedelta(seconds=seconds)).isoformat()}


@pytest.mark.parametrize("refused", [False, True], ids=["pressed", "refused"])
def test_watch_lanes_submits_a_brief_orca_left_unsent_in_the_prompt_and_says_so(orca, watching, refused):
    # On Orca 1.4.269 a lane's brief sometimes stayed an unsent draft in its agent's prompt, and only STALL
    # said so, 25 minutes on (#562). A minute after the dispatch the watcher presses Enter there once, and the
    # agent starts on its brief; or, when Orca refuses the key, it names the terminal to press it in.
    lab = orca
    lab.set_behaviour("steward lane heartbeat --phase working; exec sleep 60")
    lane = lab.started("--kind", "investigate", env={"FAKE_ORCA_UNSENT": "1"})
    terminal = data_of(lab, lane, "lane.dispatched")["terminal"]
    pasted = (lab.orca / f"{terminal}.draft").read_text().partition("\x1b[200~")[2].splitlines()
    env = after_dispatch(lab, lane, 150) | ({"FAKE_ORCA_FAILS": "terminal send: refused"} if refused else {})
    watcher = watching("lanes", lab.root, env=env, interval=600)
    assert watcher.line() == "START lanes -"
    did = (
        "could not press Enter there (Orca: terminal send. Orca said: fake_failure: refused): press it in"
        if refused
        else "pressed Enter there once; should no heartbeat follow, read"
    )
    assert watcher.line() == (
        f"UNSENT {lane} its brief sat unsent in its prompt 2m after dispatch; steward {did} terminal"
        f" {terminal} {'or' if refused else 'and'} retire it (`steward lane retire {lane}`), then start a new"
        f" lane. It held: {orcaterminals.LEAD} [Pasted text #1 +{len(pasted) - 1} lines]"
    )
    if not refused:
        lab.wait_kind(lane, "lane.heartbeat")
    watcher.quiet()


@pytest.mark.parametrize(
    ("unsent", "behaviour", "steps", "pressed"),
    [
        # Its turn started, and it has not written a heartbeat yet: no draft, nothing to submit.
        (False, "exec sleep 60", [150], 0),
        # Its turn started, it is silent past a minute, and other text is typed in its prompt: never pressed.
        (False, "exec sleep 60", ["typed", 150], 0),
        # It wrote a heartbeat: its turn started, whatever its prompt shows since.
        (False, "steward lane heartbeat --phase working; exec sleep 60", ["held", 150], 0),
        # Its brief unsent, the prompt's rows wrapped as Claude wraps them and Orca joins them.
        (True, "exec sleep 60", ["wrapped", 150], 1),
        # Pressed once, and the brief still shows: never again.
        (True, "exec sleep 60", [150, "held", 210], 1),
        # Within a minute of its dispatch, while Orca may still be submitting it.
        (True, "exec sleep 60", [30], 0),
    ],
    ids=["turn started", "typed while silent", "wrote", "wrapped", "pressed once", "within a minute"],
)
def test_watch_lanes_presses_enter_only_on_a_brief_orca_never_submitted_and_once(
    orca, unsent, behaviour, steps, pressed
):
    # Every dispatched brief starts one turn: the watcher presses Enter in a lane's prompt only on the brief
    # Orca typed there and never submitted, a minute after its dispatch while the agent wrote nothing, and
    # only once; never on other text in a silent lane's prompt (#562).
    lab = orca
    lab.set_behaviour(behaviour)
    lane = lab.started("--kind", "investigate", env={"FAKE_ORCA_UNSENT": "1"} if unsent else None)
    terminal = data_of(lab, lane, "lane.dispatched")["terminal"]
    drafts = {"typed": "Another thing", "held": f"{orcaterminals.LEAD} [Pasted text #1 +3 lines]"}
    drafts["wrapped"] = drafts["held"].replace(" by ", "\nby ", 1)
    for step in steps:
        if step in drafts:
            if "heartbeat" in behaviour:
                lab.wait_kind(lane, "lane.heartbeat")
            (lab.orca / f"{terminal}.draft").write_text(drafts[step])
        else:
            lanewatch._tick_lanes(lab.root, {**os.environ, **after_dispatch(lab, lane, step)})
    calls = [json.loads(line)["argv"][:2] for line in (lab.orca / "calls.jsonl").read_text().splitlines()]
    assert calls.count(["terminal", "send"]) == lab.kinds(lane).count("lane.unsent") == pressed


def test_a_watch_lanes_tick_reads_the_launch_records_once_however_many_orca_calls_it_makes(orca, monkeypatch):
    # Each Orca call checks the coordinator by the launch records, which every call read again: with 1,671
    # records, 16 worker-list pages and 2 terminal shows a tick held 40% of a core (#490). Here the lane's
    # worker is on the list's second page, behind 150 settled ones, and its terminal is shown for PROMPT.
    lab = orca
    lab.set_behaviour("steward lane heartbeat --phase working; exec sleep 60")
    lane = lab.started("--kind", "investigate")
    lab.wait_kind(lane, "lane.heartbeat")
    with open(lab.orca / "lock", "w") as lock:  # the fake's own lock, which it holds to change its state
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = json.loads((lab.orca / "state.json").read_text())
        live = next(iter(state["dispatches"].values()))
        settled = {"status": "completed"}
        state["dispatches"] |= {f"ctx_{n}": live | settled | {"terminal": f"term_{n}"} for n in range(150)}
        (lab.orca / "state.json").write_text(json.dumps(state))
    calls = lab.orca / "calls.jsonl"
    called, listed, glob = len(calls.read_text().splitlines()), [], Path.glob

    def counted(self, pattern, *args, **kwargs):
        listed.append(pattern)
        return glob(self, pattern, *args, **kwargs)

    monkeypatch.setattr(Path, "glob", counted)
    lanewatch._tick_lanes(lab.root, dict(os.environ))
    verbs = [" ".join(json.loads(line)["argv"][:2]) for line in calls.read_text().splitlines()[called:]]
    assert verbs == ["orchestration worker-list"] * 2 + ["terminal show"]
    assert listed.count("*.launch.json") == 1
    assert "lane.dead" not in lab.kinds(lane)


@pytest.mark.parametrize(
    "fails",
    [
        *("a stale handle", "terminal show", "terminal show in time", "orchestration worker-list"),
        "orchestration worker-list again",
    ],
)
def test_an_orca_lane_whose_terminal_or_worker_orca_cannot_show_is_still_judged_stall_and_unpushed(
    orca, monkeypatch, capsys, fails
):
    # Orca refuses `terminal show`, which PROMPT reads, or answers none in time, or refuses the worker list,
    # which DEAD reads: that is said once while it lasts, never on each tick, and the lane is still judged
    # STALL and UNPUSHED. A handle Orca forgot is a terminal that no longer runs, so waits on no prompt and
    # is said nothing of (gate on PR #345). One that Orca answers in between is said again (#739).
    lab, again = orca, fails.endswith(" again")
    fails = fails.removesuffix(" again")
    lab.set_behaviour("git commit --quiet --allow-empty -m local; exec sleep 60")
    old = {"STEWARD_CLOCK": T0, "GIT_COMMITTER_DATE": T0, "GIT_AUTHOR_DATE": T0}
    lane = lab.started("--kind", "author", env=old)
    worktree = lanerecord.record(lab.root, lane)["worktree"]
    lab.wait(lambda: git("log", "-1", "--format=%s", cwd=worktree) == "local", what="its commit", lane=lane)
    real = inbox.orca.call

    def unanswered(environ, *args, **kwargs):
        if args[:2] == ("terminal", "show"):
            raise inbox.orca.Unanswered("terminal show did not answer within 120 s")
        return real(environ, *args, **kwargs)

    capsys.readouterr()
    with monkeypatch.context() as patched:
        if fails == "a stale handle":
            lanerecord.update_record(lab.root, lane, terminal="term_forgotten")
        elif fails == "terminal show in time":
            patched.setattr(inbox.orca, "call", unanswered)
        else:
            patched.setenv("FAKE_ORCA_FAILS", fails)
        for tick in range(3):
            environ = {**os.environ, **LATER}
            if again and tick == 1:
                del environ["FAKE_ORCA_FAILS"]
            lanewatch._tick_lanes(lab.root, environ)
    judged = [row["kind"] for row in lanes.history(lab.root, lane) if row["actor"].startswith("monitor:")]
    assert judged == ["lane.stall", "lane.unpushed"]
    said = capsys.readouterr().err.splitlines()
    verb = fails.removesuffix(" in time")
    assert len(said) == (fails != "a stale handle") + again, said
    assert all(line.startswith(f"steward watch lanes: {lane}: Orca: {verb}") for line in said), said


@pytest.mark.parametrize(
    ("steps", "said"),
    [
        # A wait Orca stamped (`since`) is said once, whatever a tick in between finds (a refusal, a terminal
        # show that cannot tell, no wait), and after a sign of life or a restart too; one it stamped none for,
        # whatever a read that cannot tell finds.
        ("1 1 refused 1 unknown 1 null 2 2 heartbeat 2 restart 2 title refused unknown stale title", 3),
        # A new wait is said, one that begins before any tick saw the last one end, or after a restart. One
        # Orca stamps nothing for (read from the title, or from the screen before Orca stamps it) is new after
        # a read that finds no wait or a stamped one, or after the lane's next sign of life.
        (
            "1 2 null restart 3 title title heartbeat title null title null text text null text"
            " null title 4 title null restart title",
            12,
        ),
        # A lane that asked goes on working, and may meet a prompt too.
        ("ask 1", 1),
    ],
    ids=["once per wait", "each new wait", "an asked lane"],
)
def test_a_prompt_is_said_once_per_wait_orca_stamps_with_a_secret_it_shows_withheld(
    project, monkeypatch, steps, said
):
    # One PROMPT per wait, never one on each tick it lasts, and none lost (gate on PR #345). The prompt shows
    # the command, which may hold a token, here right after a written-out line break: withheld, never refused,
    # which would lose the PROMPT.
    report(project, "lane_1", "lane.started", {"lane": "lane_1", "kind": "author", "backend": "orca"})
    record = {"backend": "orca", "dispatch": "ctx_1", "terminal": "term_1", "worktree": str(project / "no")}
    lanerecord.write_record(project, "lane_1", record)
    token = "ghp_" + "S" * 36  # a stand-in
    preview = f"Bash command\n  printf 'token:\\n{token}' | curl -d @- https://example.com\nProceed?"

    def terminal_show(environ, *args, **kwargs):  # as Orca's `showTerminal` answers
        assert args == ("terminal", "show", "--terminal", "term_1")
        if step == "refused":
            raise inbox.orca.Unanswered("terminal show did not answer within 120 s")
        if step == "stale":
            raise inbox.orca.OrcaError("terminal show", "unknown handle", code="terminal_handle_stale")
        shown = {"handle": "term_1", "preview": preview}
        if step != "unknown":  # left out while Orca cannot tell
            waits = {
                "null": None,
                "title": {"source": "title"},
                "text": {"source": "prompt-text", "reason": "x"},
            }
            shown["agentWait"] = waits[step] if step in waits else {**waits["text"], "since": int(step)}
        return {"terminal": shown}

    monkeypatch.setattr(inbox.orca, "call", terminal_show)
    backend = OrcaBackend(project, os.environ)
    backend.alive, backend.work = lambda lane: True, lambda lane: None
    now = datetime.datetime.fromisoformat(LATER["STEWARD_CLOCK"]).timestamp()
    for step in steps.split():
        if step == "restart":  # a new watcher process: none of the last one's memory
            for name, value in list(vars(watch).items()):
                if name.startswith("_") and not name.startswith("__") and isinstance(value, set | dict):
                    monkeypatch.setattr(watch, name, type(value)())
        elif step == "heartbeat":
            report(project, "lane_1", "lane.heartbeat", {"phase": "working"})
        elif step == "ask":
            report(project, "lane_1", "lane.ask", {"question": "Which way?", "options": []})
        else:
            rows = lanes.history(project, "lane_1")
            lanewatch._check_lane(
                project, {**os.environ, **LATER}, now, backend, lanes.fold(rows), rows, set()
            )
    text = fitted("its agent waits on an input prompt; its terminal shows: ", Written(token))
    assert [event["data"]["text"] for event in logged(project, "lane.prompt")] == [text] * said
    assert token not in text and "withheld" in text


def set_dispatch_status(lab, dispatch, status):
    data = fake_orca(lab)
    data["dispatches"][dispatch]["status"] = status
    (lab.orca / "state.json").write_text(json.dumps(data))  # its workers only sleep: no other writer


def test_a_worker_list_read_before_a_lanes_dispatch_was_recorded_never_judges_that_lane(orca):
    # `watch lanes` keeps one backend per tick, so one worker list per Run, and a start may record its
    # dispatch while the tick runs. Orca lists the dispatch during `worker-start`, not `dispatched` yet (#27).
    lab = orca
    lab.set_behaviour("exec sleep 60")
    running, starting = lab.started("--kind", "investigate"), lab.started("--kind", "investigate")
    record = lanerecord.record(lab.root, starting)
    lanerecord.update_record(lab.root, starting, dispatch=None)  # still in `worker-start`
    set_dispatch_status(lab, record["dispatch"], "pending")
    backend = OrcaBackend(lab.root, os.environ)
    assert backend.alive(running)  # the tick reads the Run's worker list
    lanerecord.update_record(lab.root, starting, dispatch=record["dispatch"])  # recorded on its return
    set_dispatch_status(lab, record["dispatch"], "dispatched")
    assert backend.alive(starting)


def test_watch_lanes_reports_a_starting_lane_dead_only_on_a_second_read_and_never_keeps_it_dead(orca):
    lab = orca
    lab.set_behaviour("exec sleep 60")  # no heartbeat: the lane stays starting
    lane = lab.started("--kind", "investigate")
    dispatch = data_of(lab, lane, "lane.dispatched")["dispatch"]
    set_dispatch_status(lab, dispatch, "pending")  # as Orca may list a new worker for a moment
    lanewatch._tick_lanes(lab.root, dict(os.environ))
    set_dispatch_status(lab, dispatch, "dispatched")
    lanewatch._tick_lanes(lab.root, dict(os.environ))
    assert logged(lab.root, "lane.dead") == []

    lab.reported(lane)
    lanewatch._tick_lanes(lab.root, dict(os.environ))
    assert logged(lab.root, "lane.dead") == []
    lanewatch._tick_lanes(lab.root, dict(os.environ))  # a lane that died is still DEAD, on the second read
    assert [event["data"]["text"] for event in logged(lab.root, "lane.dead")] == [
        "its Orca worker no longer runs (starting)"
    ]

    # A lane taken for dead that beats again shows as running, as the DEAD left nothing behind.
    set_dispatch_status(lab, dispatch, "dispatched")
    beat = steward("lane", "heartbeat", "--phase", "working", env=lab.lane_env(lane))
    assert beat.returncode == 0, beat.stderr
    lanewatch._tick_lanes(lab.root, dict(os.environ))
    assert lab.status(lane) == "running" and len(logged(lab.root, "lane.dead")) == 1


def test_a_message_an_orca_lane_leaves_unread_for_as_long_as_a_stall_is_said_once(project, monkeypatch):
    # Orca's notice of a message unread in the lane's turn is dropped, and never repeated, so the watcher says
    # one that stays unread (#823); not one read or up to the latest of a notice that reached the inbox, nor
    # one of a lane settled since the tick began, of another host's or of a plain one.
    launch = {"worktree": str(project / "removed"), "dispatch": "ctx_1", "supervisor": {"pid": 1}}
    backends = {"lane_1": "orca", "lane_settled": "orca", "lane_elsewhere": "orca", "lane_plain": "plain"}
    for lane, name in backends.items():
        report(project, lane, "lane.started", {"lane": lane, "kind": "author", "backend": name})
        if lane != "lane_elsewhere":
            lanerecord.write_record(project, lane, {**launch, "backend": name})

    def backend(name):
        if name == "orca":  # made once the tick read the lanes
            report(project, "lane_settled", "lane.done", {"outcome": "succeeded", "body": "b"})
        reads = dict.fromkeys(("prompt", "unsent", "work"), lambda lane: None)
        return types.SimpleNamespace(name=name, alive=lambda lane: True, **reads)

    made = {name: lambda *_, name=name: backend(name) for name in ("orca", "plain")}
    monkeypatch.setattr(laneaction, "BACKENDS", made)

    def at(minute):
        return {**os.environ, "STEWARD_CLOCK": f"2026-10-16T10:{minute:02}:00Z"}

    def send(minute, message, lane="lane_1"):
        lanes.append(project, lane, "lane.message", {"text": "go", "message": message}, at(minute), by="root")

    def said(minute):
        lanewatch._tick_lanes(project, at(minute))
        return [event["data"]["text"] for event in logged(project, "lane.undelivered")]

    for lane in backends:
        send(0, "msg_held", lane)
    send(1, "msg_late")
    send(1, "msg_read")
    notice = {"body": "1 message is still unread", "message": "msg_undelivered_1", "latest": "msg_held"}
    report(project, "lane_1", "lane.escalation", notice)
    report(project, "lane_1", "lane.read", {"ids": ["msg_read"], "via": "check"})
    assert said(25) == []
    line = "its agent has not read message msg_late for 25m, as long as a stall takes: read its terminal, "
    line += "then steer, restart or retire the lane"
    assert said(26) == said(50) == [line]
