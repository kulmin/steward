"""The inbox's pull of Orca's mailbox: the Run it reads, what it takes, and what it says of one it cannot
read. Against the fake `orca-ide` (`fakeorca.py`)."""

import json
import os
import re
import signal
import subprocess
import threading
import time

import pytest
from helpers import steward
from lanefixtures import OTHER
from logfixtures import logged
from orcafixtures import DONE, fake_orca, orca_send, run_mailbox, taken
from wording import STEP

from steward import cache, inbox, inboxcmd, inboxwatch, lanecmd, lanelock, lanerecord, lanes, orcamessages
from steward.refusals import Refusal, Written


@pytest.mark.parametrize(
    "launch",
    [{"backend": "orca", "run": "run_x", "retired": True}, {"backend": "plain"}, {"backend": "orca"}],
    ids=["retired-orca", "live-plain", "orca-before-its-task"],
)
def test_the_inbox_pulls_no_run_but_one_a_live_orca_lane_recorded(project, launch):
    # A launch record stays after `lane retire`, and a plain lane reports to the log: were either counted,
    # every pull would ask Orca for a Run no lane reports to. A start records its Run once its task is made,
    # and a pull with no Run would read whatever mailbox the caller's terminal has.
    lanerecord.write_record(project, "lane_x", launch)
    assert lanerecord.orca_runs(lanerecord.records(project)) == {}


@pytest.mark.parametrize(
    "variables", [{}, {"TMUX": "/tmp/tmux-1/default,1,0"}], ids=["orca-terminal", "tmux"]
)
def test_the_inbox_pull_reads_the_run_from_its_coordinators_terminal_and_a_tmux_started_there(
    orca, variables
):
    # A tmux hands its sessions the ORCA_* of the terminal that started it (gate r1 on PR #51): from the
    # coordinator's terminal, its Run is still the coordinator's, so the pull reads it, as #81 left it. Here
    # a message only Orca holds.
    lab = orca
    lab.set_behaviour("exec sleep 60")
    lane = lab.started("--kind", "investigate")
    orca_send(lab, lane, "worker_done", "--subject", "done", "--body", "found it", "--outcome", "succeeded")
    drain = steward("inbox", "drain", cwd=lab.root, env=variables)
    assert drain.returncode == 0, drain.stderr
    assert re.fullmatch(
        rf"DELIVERY d_\w+ 1 worker_done\n  {lane} worker_done succeeded: found it\n", drain.stdout
    )
    assert taken(lab)


TMUX = {"TMUX": "/tmp/tmux-1/default,1,0"}
THIRD = {"ORCA_TERMINAL_HANDLE": "term_third", "ORCA_PANE_KEY": "pane_third"}  # a Run no lane reports to
REQUEST = r" Orchestration mutation request ID: [\w-]+\."  # Orca's, new for each refused call


@pytest.mark.parametrize(
    ("variables", "refusal"),
    [
        (OTHER, r"This coordinator terminal is bound to run_\w+, not run_test\."),
        ({**OTHER, **TMUX}, r"This coordinator terminal is no longer bound to Run run_test\."),
    ],
    ids=["another-runs-coordinator", "tmux-from-a-terminal-of-no-run"],
)
def test_a_pull_from_another_terminal_reads_no_mailbox_and_says_why(orca, variables, refusal):
    # Gate r3's probe 3 on PR #51: ORCA_* of a terminal that coordinates another Run, or none, as a tmux
    # started there hands on, name a mailbox Orca answers with ok and nothing of this project's. The pull
    # reads and takes none of it and says why, and the lane's report waits for the coordinator.
    lab = orca
    lab.set_behaviour("exec sleep 60")
    lane = lab.started("--kind", "investigate")
    orca_send(lab, lane, "worker_done", *DONE)
    if "TMUX" not in variables:  # that terminal's own Run, with a message in it
        env = {**os.environ, **variables}
        create = ["orca-ide", "orchestration", "run-create", "--objective", "theirs", "--json"]
        run = json.loads(subprocess.run(create, env=env, check=True, capture_output=True).stdout)
        send = ["orchestration", "send", "--to", f"run:{run['result']['run']['id']}", "--type", "status"]
        subprocess.run(["orca-ide", *send, "--subject", "theirs", "--json"], env=env, check=True)
    drain = steward("inbox", "drain", cwd=lab.root, env=variables)
    assert (drain.returncode, drain.stdout) == (0, "")
    why = re.escape(f"{lane} report there, and this process cannot pull it: orchestration check. Orca said: ")
    pulled = rf"steward inbox drain: Orca's Run run_test: {why}consumer_fenced: {refusal}{REQUEST}\n"
    assert re.fullmatch(pulled, drain.stderr)
    state = fake_orca(lab)
    assert not any(entry["read"] for entry in state["messages"].values())
    assert "lane.done" not in lab.kinds(lane)
    assert steward("inbox", "drain", cwd=lab.root).stdout.startswith("DELIVERY ")  # the coordinator's


def test_a_watcher_that_cannot_pull_the_run_of_a_live_orca_lane_says_so_once_and_once_more_when_it_is_kept(
    orca, watching
):
    # Gate r1's probe on PR #51: a watcher in a tmux, with an Orca lane live, pulled nothing and said
    # nothing. A tmux hands on the ORCA_* of the terminal that started it, here one of no Run. Once the
    # lane's retire keeps its Run, the watcher says so with what the owner can do, once (#153).
    lab = orca
    lab.set_behaviour("exec sleep 60")
    lane = lab.started("--kind", "investigate")
    # its ticks here stay well below the `LASTS` that would say it as lasting
    watcher = watching("inbox", lab.root, env={**OTHER, **TMUX}, interval=0.4)
    assert watcher.line() == "START inbox -"
    why = "consumer_fenced: This coordinator terminal is no longer bound to Run run_test."
    said = (
        rf"NOPULL run_test {lane} report there, and this process cannot pull it: orchestration check\. Orca "
        rf"said: {re.escape(why)}{REQUEST}"
    )
    assert re.fullmatch(said, watcher.line())
    watcher.quiet()  # several ticks, each refused as a new request: once
    assert steward("lane", "retire", lane, cwd=lab.root).returncode == 0
    said = (
        "NOPULL run_test it is kept with no live lane, and this process cannot pull it: orchestration check; "
    )
    remedy = "`steward inbox drain --drop run_test` stops pulling it, losing what it may hold. Orca said: "
    assert re.fullmatch(rf"{re.escape(said)}.*{re.escape(remedy + why)}{REQUEST}", watcher.line())
    watcher.quiet()


@pytest.mark.parametrize(
    ("terminal", "reader"),
    [({}, 0), (TMUX, 0), (OTHER, 1), (THIRD, None)],
    ids=["the-older-lanes", "the-older-lanes-from-its-tmux", "the-newer-lanes", "a-run-of-no-lane"],
)
def test_a_pull_reads_the_run_its_terminal_coordinates_and_names_each_other_run(orca, terminal, reader):
    # Gate r1 on PR #84: a coordinator that moved terminals got a new Run, so its live lanes report to two,
    # each of which Orca gives only to its own terminal. A pull reads the Run its terminal coordinates,
    # whichever lane is newer, and names the other with its lane, so neither goes silent; from a tmux started
    # in its Orca terminal too (#81), as asking which Run that is pulls it. A Run no live lane recorded is
    # never read, so its message stays unread.
    lab = orca
    lab.set_behaviour("exec sleep 60")
    started = [lab.started("--kind", "investigate"), lab.started("--kind", "investigate", env=OTHER)]
    for lane in started:
        orca_send(lab, lane, "worker_done", "--subject", "done", "--body", lane, "--outcome", "succeeded")
    env = {**os.environ, **THIRD}  # that terminal's own Run, with a message in it
    create = ["orca-ide", "orchestration", "run-create", "--objective", "theirs", "--json"]
    created = json.loads(subprocess.run(create, env=env, check=True, capture_output=True).stdout)
    third = created["result"]["run"]["id"]
    send = ["orchestration", "send", "--to", f"run:{third}", "--type", "status", "--subject", "theirs"]
    subprocess.run(["orca-ide", *send, "--json"], env=env, check=True, capture_output=True)
    run = {lane: lanerecord.record(lab.root, lane)["run"] for lane in started}
    mine = None if reader is None else started[reader]
    coordinated = run[mine] if mine else third
    drain = steward("inbox", "drain", cwd=lab.root, env=terminal)
    assert drain.returncode == 0, drain.stderr
    delivered = rf"DELIVERY d_\w+ 1 worker_done\n  {mine} worker_done succeeded: {mine}\n" if mine else ""
    assert re.fullmatch(delivered, drain.stdout)
    assert drain.stderr == "".join(
        f"steward inbox drain: Orca's Run {run[other]}: {other} report there, and this process cannot pull "
        f"it: this terminal coordinates another Run. The Run it coordinates: {coordinated}\n"
        for other in started
        if other != mine
    )
    assert not any(entry["read"] for entry in fake_orca(lab)["messages"].values() if entry["run_id"] == third)


def test_a_watcher_says_a_run_it_cannot_pull_once_though_orca_once_did_not_answer(project, monkeypatch):
    # Gate r1's probe on PR #84: refused, then unanswered, then refused again was said twice, each a line
    # that wakes the coordinator. A pull Orca did not answer tells nothing about the Run.
    lanerecord.write_record(project, "lane_x", {"backend": "orca", "run": "run_a"})
    answers = iter(
        [inbox.orca.OrcaError("refused"), inbox.orca.Unanswered("none"), inbox.orca.OrcaError("refused")]
    )

    def check(*args, **kwargs):
        raise next(answers)

    monkeypatch.setattr(inbox.orcamessages, "check", check)
    monkeypatch.setattr(inboxwatch, "_SAID", {})
    for _ in range(3):
        inboxwatch._tick(project, dict(os.environ), 0.0)
    assert [event["subject"] for event in logged(project, "inbox.nopull")] == ["run:run_a"]


@pytest.fixture
def ticks(project, monkeypatch):
    """Tick a new inbox watcher `times` times over the Run of the live lane `lane_x`, each check of it
    refused, or answered `answer`, with `cut` only the first; returns whether each NOPULL so far
    names the step of a lasting refusal."""
    lanerecord.write_record(project, "lane_x", {"backend": "orca", "run": "run_a"})
    monkeypatch.setattr(inbox.orcaworkers, "current_run", lambda *_, **__: "run_a")
    monkeypatch.setattr(inboxwatch, "_SAID", {})
    monkeypatch.setattr(inboxwatch, "_REFUSED", {})

    def tick(times, answer=None, cut=False):
        def check(*args, **kwargs):
            nonlocal answer
            if answer is None:
                raise inbox.orca.OrcaError("orchestration check: ", said=Written("refused"))
            given, answer = answer, None if cut else answer
            return given

        monkeypatch.setattr(orcamessages, "check", check)
        for _ in range(times):
            inboxwatch._tick(project, dict(os.environ), 0.01)
        said = [event["data"]["text"] for event in logged(project, "inbox.nopull")]
        return [f"{inboxwatch.STEP}. Orca said: refused" in text for text in said]

    return tick


@pytest.mark.parametrize("cut", [False, True], ids=["answered", "answered-then-refused-in-one-tick"])
def test_a_refusal_that_lasts_is_said_once_though_a_passing_one_was_and_again_once_a_pull_worked(ticks, cut):
    # #772: a restart of Orca's app used up the Run's one NOPULL, and the refusal that then came at every tick
    # for five hours was silent. A renewal of the watcher's code keeps what was said, not the count.
    assert ticks(inboxwatch.LASTS - 1) == [False]
    assert ticks(1) == [False, True]
    assert ticks(inboxwatch.LASTS + 1) == [False, True]
    inboxwatch._REFUSED.clear()  # as after a renewal
    assert ticks(inboxwatch.LASTS + 1) == [False, True]
    assert ticks(1, answer=[], cut=cut) == [False, True]
    assert ticks(inboxwatch.LASTS) == [False, True, False, True]


def test_a_refusal_said_to_last_is_not_said_again_as_another_run_comes_and_goes(ticks, project, monkeypatch):
    # Gate review 6453349357 on PR #784: a Run of an older terminal is pulled only while it is the lone one,
    # so each lane of this terminal's own Run that came and went had both its lines said again.
    monkeypatch.setattr(inbox.orcaworkers, "current_run", lambda *_, **__: "run_b")
    assert ticks(inboxwatch.LASTS) == [False, True]
    lanerecord.write_record(project, "lane_y", {"backend": "orca", "run": "run_b"})
    assert ticks(1, answer=[]) == [False, True]
    lanerecord.update_record(project, "lane_y", retired=True)
    assert ticks(inboxwatch.LASTS) == [False, True]


@pytest.mark.parametrize("between", ["a wait", "a lane's start", "a lane's lock", "a restart", "a sleep"])
def test_a_healthy_watcher_says_no_refusal_as_lasting(ticks, project, monkeypatch, between):
    # The time-based attempts on PR #778 took a sleep, a clock step, a restart and a held batch for a refusal
    # that lasts. A pull that waited or holds its batch was answered, and time without a tick counts nothing.
    refusals = inboxwatch.LASTS - 1
    if between == "a sleep":
        refusals = 2
    assert ticks(refusals) == [False]
    if between == "a wait":
        ticks(1, answer=[])
    elif between == "a restart":
        inboxwatch._SAID.clear()
        inboxwatch._REFUSED.clear()
    elif between == "a sleep":
        wall, monotonic = time.time, time.monotonic
        monkeypatch.setattr(time, "time", lambda: wall() + 36000)
        monkeypatch.setattr(time, "monotonic", lambda: monotonic() + 36000)
    else:
        if between == "a lane's lock":  # else its start, which has no dispatch on record yet
            lanerecord.update_record(project, "lane_x", dispatch="ctx_x")
            monkeypatch.setattr(lanelock, "LOCK_WAIT", 0.01)
        done = orcamessages.Message("msg_x", "worker_done", "done", "", None, {"dispatchId": "ctx_x"})
        with lanelock.locked(project, "lane_x"):
            assert ticks(inboxwatch.LASTS + 1, answer=[done]) == [False]
        assert not logged(project, "lane.done")
    assert not any(ticks(refusals))


def test_the_step_of_a_lasting_refusal_logs_what_waits_though_the_watcher_ran(orca, watching):
    # Armed where Orca refuses it the Run, the watcher leaves a report unread, and a drain leaves the pull to
    # that watcher, so the step stops it first (gate review 6452606242 on PR #778).
    lab = orca
    lab.set_behaviour("exec sleep 60")
    lane = lab.started("--kind", "investigate")
    orca_send(lab, lane, "worker_done", *DONE)
    watcher = watching("inbox", lab.root, env={**OTHER, **TMUX}, interval=0.05)
    assert watcher.line() == "START inbox -"
    assert inboxwatch.STEP not in watcher.line()
    assert inboxwatch.STEP in watcher.line(timeout=60)
    assert steward("inbox", "drain", cwd=lab.root).stdout == ""
    os.kill(json.loads((cache.monitors_dir(lab.root) / "inbox.json").read_text())["pid"], signal.SIGTERM)
    assert watcher.process.wait(timeout=20) == 0
    drained = steward("inbox", "drain", cwd=lab.root).stdout
    assert re.fullmatch(rf"DELIVERY d_\w+ 1 worker_done\n  {lane} worker_done succeeded: found it\n", drained)


def test_a_refusal_of_orca_that_no_event_can_hold_is_said_once_with_its_remedy(project, monkeypatch):
    # Orca's refusal of a kept Run's pull holds a token and a surrogate: NOPULL withholds only what Orca said,
    # keeps steward's reason and the owner's remedy, and is recorded once, not refused on every tick.
    lanerecord.write_record(project, "lane_x", {"backend": "orca", "run": "run_a", "retired": True})
    inbox.keep(project, "run_a", True)

    def check(*args, **kwargs):
        raise inbox.orca.OrcaError("orchestration check: ", Written("ghp_" + "A1b2" * 9 + " \ud800"))

    monkeypatch.setattr(inbox.orcamessages, "check", check)
    monkeypatch.setattr(inboxwatch, "_SAID", {})
    for _ in range(2):
        inboxwatch._tick(project, dict(os.environ), 0.0)
    (text,) = [event["data"]["text"] for event in logged(project, "inbox.nopull")]
    said = "it is kept with no live lane, and this process cannot pull it: orchestration check: withheld;"
    assert said in text and "`steward inbox drain --drop run_a` stops pulling it" in text, text
    assert "ghp_" not in text


@pytest.mark.parametrize("answer", ["refused", "another Run", "unanswered"])
def test_a_pull_says_what_orca_said_after_steward_s_words(project, monkeypatch, capsys, answer):
    # What Orca said, an error or the Run this terminal coordinates, shaped as a step, comes after the
    # owner's remedy for a kept Run, behind its marker, never read as steward's (#356).
    def refuse(*args, **kwargs):
        raise (inbox.orca.Unanswered if answer == "unanswered" else inbox.orca.OrcaError)(
            "orchestration check exited 1: " if answer == "unanswered" else "orchestration check: ",
            said=Written(STEP),
        )

    for run in ("run_a", "run_b") if answer == "another Run" else ("run_a",):
        lanerecord.write_record(project, f"lane_{run}", {"backend": "orca", "run": run, "retired": True})
        inbox.keep(project, run, True)
    monkeypatch.setattr(inbox.orcamessages, "check", refuse)
    monkeypatch.setattr(
        inbox.orcaworkers, "current_run", lambda *_, **__: STEP if answer == "another Run" else refuse()
    )
    unpulled = inbox.deliver(project, dict(os.environ), actor="root")[0]
    if answer == "unanswered":
        assert (unpulled, capsys.readouterr().err) == (
            {},
            f"steward: the Orca inbox: orchestration check exited 1. Orca said: {STEP}\n",
        )
        return
    why, said = (
        ("orchestration check", f"Orca said: {STEP}")
        if answer == "refused"
        else ("this terminal coordinates another Run", f"The Run it coordinates: {STEP}")
    )
    cannot = "it is kept with no live lane, and this process cannot pull it"
    told = f"{cannot}: {why}{inbox._remedy('run_a', [], None)}. {said}"
    assert lanecmd.recordable(*unpulled["run_a"]) == told


def test_a_drop_orca_cannot_answer_for_says_what_orca_said_last(project, monkeypatch):
    # Orca's refusal to name this terminal's Run, shaped as a step, comes behind its marker (#356).
    def refuse(*args, **kwargs):
        raise inbox.orca.OrcaError("orchestration run-current: ", said=Written(STEP))

    inbox.keep(project, "run_a", True)
    monkeypatch.setattr(inbox.orcaworkers, "current_run", refuse)
    with pytest.raises(Refusal) as refused:
        inboxcmd._drop(project, dict(os.environ), "run_a")
    said = (
        f"cannot tell whether this terminal can pull Run run_a: orchestration run-current. Orca said: {STEP}"
    )
    assert lanecmd.recordable(*refused.value.args) == said
    assert inbox.kept(project) == {"run_a"}


def test_a_pull_takes_every_batch_of_the_run_however_many_messages_wait(orca):
    # Gate r3's probe 2 on PR #51: Orca hands a pull 50 messages a batch at most (its peek, 100), so a lane's
    # report behind another lane's heartbeats is in a later batch, and still delivered.
    lab = orca
    lab.set_behaviour("exec sleep 60")
    beating, reporting = lab.started("--kind", "investigate"), lab.started("--kind", "investigate")
    orca_send(lab, beating, "heartbeat", "--subject", "alive", "--phase", "probing")
    state = fake_orca(lab)
    (beat,) = state["messages"].values()
    state["messages"] |= {f"msg_beat{n:02}": beat | {"id": f"msg_beat{n:02}"} for n in range(50)}
    (lab.orca / "state.json").write_text(json.dumps(state))  # its workers only sleep: no other writer
    orca_send(lab, reporting, "worker_done", *DONE)
    drain = steward("inbox", "drain", cwd=lab.root)
    assert drain.returncode == 0, drain.stderr
    assert re.fullmatch(
        rf"DELIVERY d_\w+ 1 worker_done\n  {reporting} worker_done succeeded: found it\n", drain.stdout
    )
    assert taken(lab)


def test_a_report_the_pull_meets_before_its_lane_logged_it_is_logged_and_delivered_once(orca):
    # Gate r3's probe 1 on PR #51: a lane holds its lock from its Orca send to its own event, as `lane done`
    # does. A pull that reads the report in between waits for that event, never writes a second one, and
    # says nothing (r3's peek named it as missed, for good).
    lab = orca
    lab.set_behaviour("exec sleep 60")
    lane = lab.started("--kind", "investigate")
    said = []
    pull = threading.Thread(
        target=lambda: said.append(inbox.deliver(lab.root, dict(os.environ), actor="root"))
    )
    with lanelock.locked(lab.root, lane):
        orca_send(lab, lane, "worker_done", *DONE)
        (message,) = run_mailbox(lab)
        pull.start()
        pull.join(timeout=1)
        assert pull.is_alive()  # waiting for the lane's lock
        data = {"outcome": "succeeded", "body": "found it", "message": message["id"]}
        lanes.append(lab.root, lane, "lane.done", data, os.environ, by=lanes.actor(lane))
    pull.join(timeout=20)
    assert said == [({}, {}, set())] and lab.kinds(lane).count("lane.done") == 1 and taken(lab)
    assert [event["data"]["text"] for event in logged(lab.root, "inbox.delivery")] == ["1 worker_done"]
