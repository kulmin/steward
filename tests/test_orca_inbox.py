"""The inbox's pull of Orca's mailbox: the Run it reads, the wait that holds it, and what it says of one it
cannot read. Against the fake `orca-ide` (`fakeorca.py`)."""

import contextlib
import json
import os
import re
import signal
import subprocess
import threading
import time

import pytest
from helpers import CHECKOUT, STEP, logged, masked, soon, steward
from lanefixtures import data_of, fake_orca

from steward import inbox, lanecmd, lanes, process
from steward.dispatch import Refusal, Written


def run_mailbox(lab):
    return [entry for entry in fake_orca(lab)["messages"].values() if entry["to_handle"] == "run:run_test"]


def taken(lab):
    return all(entry["read"] for entry in run_mailbox(lab))


def orca_send(lab, lane, kind, *args):
    ids = data_of(lab, lane, "lane.dispatched")
    ids = ["--task-id", ids["task"], "--dispatch-id", ids["dispatch"], "--from", ids["terminal"]]
    sent = subprocess.run(
        ["orca-ide", "orchestration", "send", "--type", kind, *ids, *args, "--json"], capture_output=True
    )
    assert sent.returncode == 0, sent.stdout


def waiters(lab):
    """The waits on the Run's mailbox, each with its pid and when it times out."""
    return fake_orca(lab)["waiters"].get("run:run_test", []) if (lab.orca / "state.json").exists() else []


def waiting(lab):
    """How many waits on the Run's mailbox wait for more than another second: after a batch, the pull's and
    the holder it started (#634)."""
    return sum(waiter["until"] > time.time() + 1 for waiter in waiters(lab))


@pytest.mark.parametrize("backend", ["auto", "plain"], ids=["as-started", "plain-since"])
def test_the_orca_inbox_watcher_holds_the_run_mailbox_so_no_report_wakes_the_coordinator(
    orca, watching, monkeypatch, backend
):
    # Orca wakes the coordinator's terminal for a Run message while no waiter holds the mailbox (#25;
    # orca-ide 1.4.256), and 2 s after one no wait took at its arrival (#547, 1.4.269: here at once, so a
    # take apart from the wait the message woke is nudged), and marks a dispatch's heartbeats read on its
    # worker_done. So the watcher's wait takes a heartbeat as it lands and its pull waits again, within the
    # interval, and the wait the worker_done that ends a lane finds takes it: also once dispatch.backend says
    # plain, as an Orca lane started before reports to the Run all the same.
    monkeypatch.setenv("FAKE_ORCA_REPOINT", "0")
    lab = orca
    lab.set_behaviour("exec sleep 60")
    lane = lab.started("--kind", "investigate")
    lab.configure(backend=backend)
    inbox = watching("inbox", lab.root, interval=60)
    assert inbox.line() == "START inbox -"
    lab.wait(lambda: waiting(lab), what="the watcher waiting on the Run's mailbox")
    orca_send(lab, lane, "heartbeat", "--subject", "alive", "--phase", "probing")
    lab.wait(lambda: taken(lab) and waiting(lab) == 2, what="the heartbeat taken as the pull waits again")
    assert lanes.read(lab.root, lane).phase == "probing"
    orca_send(lab, lane, "worker_done", "--subject", "done", "--body", "found it", "--outcome", "succeeded")
    assert masked(inbox.line()) == "DELIVERY d_* 1 worker_done"  # a heartbeat is no delivery
    nudged = [(entry["type"], entry["nudged"]) for entry in run_mailbox(lab)]
    assert nudged == [("heartbeat", False), ("worker_done", False)]


def test_the_inbox_watcher_holds_the_run_while_the_first_lanes_worker_starts(orca, watching, monkeypatch):
    # A start records its Run once its task is made, before `worker-start` waits for the agent to take its
    # brief, so the watcher already waits on the Run when that agent sends with `orca-ide` directly, as
    # Orca's preamble tells it to, and Orca wakes no one for it (#25). worker-start answers only once the row
    # saw the watcher wait (#433).
    lab = orca
    lab.set_behaviour("exec sleep 60")
    monkeypatch.setenv("FAKE_ORCA_AWAIT", "start")
    watcher = watching("inbox", lab.root, interval=0.2)
    assert watcher.line() == "START inbox -"
    start = subprocess.Popen(
        [CHECKOUT / "bin" / "steward", "lane", "start", "--spec", "-", "--kind", "investigate"],
        cwd=lab.root,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    start.stdin.write("Do the thing.")
    start.stdin.close()
    try:
        lab.wait(lambda: waiting(lab), what="the watcher waiting on the Run")
        assert start.poll() is None  # still in `worker-start`
    finally:
        for task in fake_orca(lab)["tasks"]:
            (lab.orca / f"await.start.{task}").touch()
    assert start.wait(timeout=30) == 0, start.stderr.read()


def test_the_orca_inbox_watcher_delivers_a_plain_lanes_report_within_its_interval(orca, watching):
    # With lanes of both backends live (an Orca lane started before the project went back to plain), the
    # pull waits on the Run's mailbox, which a plain lane's report never reaches: it is in the log alone, so
    # it must end that wait within the interval, not when the wait or the next Orca batch does.
    lab = orca
    lab.set_behaviour('[ -n "$STEWARD_LANE" ] || exec sleep 60\n')  # a plain lane's agent exits at once
    lab.started("--kind", "investigate")
    lab.configure(backend="plain")
    lane = lab.started("--kind", "investigate")
    lab.wait_kind(lane, "lane.exited")
    inbox = watching("inbox", lab.root, interval=2)  # its pull waits up to 24 s
    assert inbox.line() == "START inbox -"
    lab.wait(lambda: waiting(lab), what="the watcher waiting on the Run's mailbox")
    done = steward("lane", "done", "--outcome", "succeeded", "--body", "found it", env=lab.lane_env(lane))
    assert done.returncode == 0, done.stderr
    assert masked(inbox.line(timeout=4)) == "DELIVERY d_* 1 worker_done"


@pytest.mark.parametrize(
    "launch",
    [{"backend": "orca", "run": "run_x", "retired": True}, {"backend": "plain"}, {"backend": "orca"}],
    ids=["retired-orca", "live-plain", "orca-before-its-task"],
)
def test_the_inbox_pulls_no_run_but_one_a_live_orca_lane_recorded(project, launch):
    # A launch record stays after `lane retire`, and a plain lane reports to the log: were either counted,
    # every pull would ask Orca for a Run no lane reports to. A start records its Run once its task is made,
    # and a pull with no Run would read whatever mailbox the caller's terminal has.
    lanes.write_record(project, "lane_x", launch)
    assert lanes.orca_runs(lanes.records(project)) == {}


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


OTHER = {"ORCA_TERMINAL_HANDLE": "term_other", "ORCA_PANE_KEY": "pane_other"}  # not the coordinator's
TMUX = {"TMUX": "/tmp/tmux-1/default,1,0"}
THIRD = {"ORCA_TERMINAL_HANDLE": "term_third", "ORCA_PANE_KEY": "pane_third"}  # a Run no lane reports to
DONE = ["--subject", "done", "--body", "found it", "--outcome", "succeeded"]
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
    watcher = watching("inbox", lab.root, env={**OTHER, **TMUX}, interval=0.2)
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
    run = {lane: lanes.record(lab.root, lane)["run"] for lane in started}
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
    lanes.write_record(project, "lane_x", {"backend": "orca", "run": "run_a"})
    answers = iter(
        [inbox.orca.OrcaError("refused"), inbox.orca.Unanswered("none"), inbox.orca.OrcaError("refused")]
    )

    def check(*args, **kwargs):
        raise next(answers)

    monkeypatch.setattr(inbox.orca, "check", check)
    monkeypatch.setattr(inbox, "_SAID", {})
    for _ in range(3):
        inbox._tick(project, dict(os.environ), 0.0)
    assert [event["subject"] for event in logged(project, "inbox.nopull")] == ["run:run_a"]


def test_a_refusal_of_orca_that_no_event_can_hold_is_said_once_with_its_remedy(project, monkeypatch):
    # Orca's refusal of a kept Run's pull holds a token and a surrogate: NOPULL withholds only what Orca said,
    # keeps steward's reason and the owner's remedy, and is recorded once, not refused on every tick.
    lanes.write_record(project, "lane_x", {"backend": "orca", "run": "run_a", "retired": True})
    inbox.keep(project, "run_a", True)

    def check(*args, **kwargs):
        raise inbox.orca.OrcaError("orchestration check: ", Written("ghp_" + "A1b2" * 9 + " \ud800"))

    monkeypatch.setattr(inbox.orca, "check", check)
    monkeypatch.setattr(inbox, "_SAID", {})
    for _ in range(2):
        inbox._tick(project, dict(os.environ), 0.0)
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
        lanes.write_record(project, f"lane_{run}", {"backend": "orca", "run": run, "retired": True})
        inbox.keep(project, run, True)
    monkeypatch.setattr(inbox.orca, "check", refuse)
    monkeypatch.setattr(
        inbox.orca, "current_run", lambda *_, **__: STEP if answer == "another Run" else refuse()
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
    monkeypatch.setattr(inbox.orca, "current_run", refuse)
    with pytest.raises(Refusal) as refused:
        inbox._drop(project, dict(os.environ), "run_a")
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
    with lanes.locked(lab.root, lane):
        orca_send(lab, lane, "worker_done", *DONE)
        (message,) = run_mailbox(lab)
        pull.start()
        pull.join(timeout=1)
        assert pull.is_alive()  # waiting for the lane's lock
        data = {"outcome": "succeeded", "body": "found it", "message": message["id"]}
        lanes.append(lab.root, lane, "lane.done", data, os.environ, by=lanes.actor(lane))
    pull.join(timeout=20)
    assert said == [({}, {}, True)] and lab.kinds(lane).count("lane.done") == 1 and taken(lab)
    assert [event["data"]["text"] for event in logged(lab.root, "inbox.delivery")] == ["1 worker_done"]


def test_the_orca_inbox_watcher_delivers_a_heartbeat_no_lane_owns_within_its_interval(orca, watching):
    # Such a heartbeat is logged as an `inbox.message`, an entry to deliver: the pull takes it and waits on
    # only until its interval ends, not its whole wait.
    lab = orca
    lab.set_behaviour("exec sleep 60")
    lab.started("--kind", "investigate")  # the pull reads the Run a live Orca lane recorded
    inbox = watching("inbox", lab.root, interval=2)  # its pull waits up to 24 s
    assert inbox.line() == "START inbox -"
    lab.wait(lambda: waiting(lab), what="the watcher waiting on the Run's mailbox")
    beat = ["orchestration", "send", "--to", "run:run_test", "--type", "heartbeat", "--subject", "alive"]
    subprocess.run(["orca-ide", *beat, "--json"], check=True, capture_output=True)
    assert masked(inbox.line(timeout=8)) == "DELIVERY d_* 1 heartbeat"


def test_the_orca_inbox_watcher_holds_the_run_mailbox_while_it_waits_out_the_interval_of_such_a_heartbeat(
    orca, watching
):
    # Taking that heartbeat and returning at once would leave nothing holding the mailbox until the next
    # tick, so a report sent well within the interval would wake the coordinator. One sent during the take
    # itself, before the pull waits again, still can (`OrcaBackend.inbox`).
    lab = orca
    lab.set_behaviour("exec sleep 60")
    lab.started("--kind", "investigate")
    inbox = watching("inbox", lab.root, interval=20)
    assert inbox.line() == "START inbox -"
    lab.wait(lambda: waiting(lab), what="the watcher waiting on the Run's mailbox")
    beat = ["orchestration", "send", "--to", "run:run_test", "--type", "heartbeat", "--subject", "alive"]
    subprocess.run(["orca-ide", *beat, "--json"], check=True, capture_output=True)
    lab.wait(lambda: taken(lab), what="the heartbeat taken")
    # the bound tells the fix from the bug: the same pull waits again at once, while a pull that returned
    # waits again only at the next tick, the interval (20 s) after the take. Not a hang bound: kept below
    # the interval, or the bug passes too.
    soon(lambda: waiting(lab) == 2, "wait again in the pull that took it", timeout=10)
    status = ["orchestration", "send", "--to", "run:run_test", "--type", "status", "--subject", "busy"]
    subprocess.run(["orca-ide", *status, "--json"], check=True, capture_output=True)
    nudged = [(entry["type"], entry["nudged"]) for entry in run_mailbox(lab)]
    assert nudged == [("heartbeat", False), ("status", False)]


def test_the_watchers_holder_takes_a_run_message_as_its_wait_times_out_until_the_lane_retired(
    orca, watching, monkeypatch
):
    # The pull's holder outlives its wait's timeout (#30): a message sent as the next wait starts (a second
    # here, as the CLI's start-up) is logged once, not nudged. Once the lane's retire left its Run kept, its
    # pulls end and no wait holds it, so Orca nudges again (gate review 5757090493).
    lab = orca
    lab.set_behaviour("exec sleep 60")
    lane = lab.started("--kind", "investigate")
    monkeypatch.setenv("FAKE_ORCA_CHECK_DELAY", "1")
    watcher = watching("inbox", lab.root, interval=0.3)  # its pull waits up to 3.6 s
    assert watcher.line() == "START inbox -"
    lab.wait(lambda: waiting(lab), what="the watcher waiting on the Run's mailbox")
    first = min(waiters(lab), key=lambda waiter: waiter["until"])["pid"]
    lab.wait(lambda: first not in [waiter["pid"] for waiter in waiters(lab)], what="its first wait timed out")
    status = ["orchestration", "send", "--to", "run:run_test", "--type", "status", "--subject", "busy"]
    subprocess.run(["orca-ide", *status, "--json"], check=True, capture_output=True)
    assert masked(watcher.line()) == "DELIVERY d_* 1 status"
    logged = [event["data"]["subject"] for event in lab.events() if event["kind"] == "inbox.message"]
    assert logged == ["busy"]
    assert steward("lane", "retire", lane, cwd=lab.root).returncode == 0
    lab.wait(lambda: not inbox.kept(lab.root), what="the Run's last pull")
    subprocess.run(["orca-ide", *status, "--json"], check=True, capture_output=True)
    assert [entry["nudged"] for entry in run_mailbox(lab)] == [False, True]


def test_the_orca_inbox_watcher_holds_the_run_from_a_batch_it_takes_until_its_next_tick_waits(orca, watching):
    # #634: a lane's agent sends a `status` seconds after its `lane done`, and lanes report together, and Orca
    # types its nudge for a Run message no wait is there for. So the batch the pull takes holds the Run: while
    # the pull waits for the lane's lock to log it, as `lane done` holds that lock from its send to its event,
    # and until the next tick waits, at once rather than after the rest of its interval.
    lab = orca
    lab.set_behaviour("exec sleep 60")
    lane = lab.started("--kind", "investigate")
    inbox = watching("inbox", lab.root, interval=30)
    assert inbox.line() == "START inbox -"
    lab.wait(lambda: waiting(lab), what="the watcher waiting on the Run's mailbox")
    with lanes.locked(lab.root, lane):
        orca_send(lab, lane, "worker_done", *DONE)
        lab.wait(lambda: taken(lab) and waiting(lab), what="the worker_done taken as a holder waits")
        status = ["orchestration", "send", "--to", "run:run_test", "--type", "status", "--subject", "busy"]
        subprocess.run(["orca-ide", *status, "--json"], check=True, capture_output=True)
        data = {"outcome": "succeeded", "body": "found it", "message": run_mailbox(lab)[0]["id"]}
        lanes.append(lab.root, lane, "lane.done", data, os.environ, by=lanes.actor(lane))
    assert masked(inbox.line()) == "DELIVERY d_* 1 worker_done"
    # the bound tells the fix from the bug: the next tick takes the status at once, where it took it only
    # once the interval (30 s from the tick's start) was over. Not a hang bound: kept below the interval.
    assert masked(inbox.line(timeout=10)) == "DELIVERY d_* 1 status"
    assert [(entry["type"], entry["nudged"]) for entry in run_mailbox(lab)] == [
        ("worker_done", False),
        ("status", False),
    ]


def test_a_stop_ends_the_orca_inbox_watchers_wait_at_once(orca, watching):
    lab = orca
    lab.set_behaviour("exec sleep 60")
    lab.started("--kind", "investigate")
    inbox = watching("inbox", lab.root, interval=60)  # its pull waits up to 12 minutes
    assert inbox.line() == "START inbox -"
    lab.wait(lambda: waiting(lab), what="the watcher waiting on the Run's mailbox")
    pulls = [(pid, process.start_time(pid)) for pid in (waiter["pid"] for waiter in waiters(lab))]
    inbox.process.send_signal(signal.SIGINT)  # Ctrl-C, which the Orca CLI in its own session never gets
    assert inbox.process.wait(timeout=5) == 0
    lab.wait(lambda: not any(process.alive(*pull) for pull in pulls), what="the pull's Orca CLIs ended")


def test_an_orca_inbox_watcher_killed_after_its_import_loses_and_repeats_nothing_when_rearmed(orca, watching):
    lab = orca
    lab.set_behaviour("exec sleep 60")
    asking, finished = lab.started("--kind", "investigate"), lab.started("--kind", "investigate")
    aside = ["orchestration", "send", "--to", "run:run_test", "--type", "status", "--subject", "aside"]
    subprocess.run(["orca-ide", *aside, "--json"], check=True, capture_output=True)
    terminal = data_of(lab, asking, "lane.dispatched")["terminal"]
    ask = ["orchestration", "ask", "--question", "Which way?", "--from", terminal, "--timeout-ms", "1"]
    subprocess.run(["orca-ide", *ask, "--json"], capture_output=True)  # times out at once, as `lane ask`'s
    orca_send(lab, asking, "escalation", "--subject", "Blocked", "--body", "stuck")
    orca_send(
        lab, finished, "worker_done", "--subject", "done", "--body", "went left", "--outcome", "succeeded"
    )
    lines = ["DELIVERY d_* 4 status,question,escalation,worker_done"]

    # A long interval: the watcher's first wait takes the messages that wait already, then logs them.
    inbox = watching("inbox", lab.root, interval=60)
    assert inbox.line() == "START inbox -"
    delivered = inbox.line()
    assert [masked(delivered)] == lines
    assert taken(lab)
    assert steward("inbox", "drain", cwd=lab.root).stdout.splitlines()[0] == delivered
    # the batch's holder and the next tick's pull, which starts at once, both registered: the kill below then
    # leaves no CLI that the row does not end
    lab.wait(lambda: waiting(lab) == 2, what="the batch's holder and the next pull waiting on the Run")
    inbox.process.kill()
    inbox.rest()
    for waiter in waiters(lab):  # killed outright, it leaves its holder and wait to their timeout: end them
        with contextlib.suppress(ProcessLookupError):
            os.kill(waiter["pid"], signal.SIGKILL)

    rearmed = watching("inbox", lab.root)
    assert rearmed.line().startswith("START inbox ")
    repeated = []
    with contextlib.suppress(AssertionError):  # no line within a second
        repeated.append(rearmed.line(timeout=1))
    assert repeated in ([], [delivered])  # at most the line in flight when it was killed, again
    rearmed.quiet()
    drained = steward("inbox", "drain", cwd=lab.root).stdout.splitlines()
    assert [masked(drained[0]), drained[1].split()[:2], drained[1].split(": ")[-1]] == [
        *lines,
        ["-", "status"],
        "aside",
    ]
    assert [line.split()[:2] for line in drained[2:]] == [
        [asking, "question"],
        [asking, "escalation:"],
        [finished, "worker_done"],
    ]
    assert [lab.kinds(asking).count(kind) for kind in ("lane.ask", "lane.escalation")] == [1, 1]
