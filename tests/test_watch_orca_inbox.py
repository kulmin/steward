"""The inbox watcher's wait on Orca's mailbox, which holds it so that no message there wakes the coordinator.
Against the fake `orca-ide` (`fakeorca.py`)."""

import contextlib
import json
import os
import signal
import subprocess
import time

import pytest
from helpers import CHECKOUT, soon, steward
from lanefixtures import OTHER
from logfixtures import masked
from orcafixtures import DONE, data_of, fake_orca, inbox_line, orca_send, run_mailbox, taken

from steward import cache, inbox, lanelock, lanes, orcainbox, process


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
    # itself, before the pull waits again, still can (`orcainbox.OrcaInbox.inbox`).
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
    with lanelock.locked(lab.root, lane):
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


def test_the_step_doctor_names_for_a_running_watcher_no_pull_of_which_ends_works(orca, watching):
    # A running watcher whose every pull Orca refuses (here one armed from another terminal) leaves its check
    # on record and its beat goes on, while a drain leaves the pull to it: so doctor's step stops it first
    # (#772). Followed as it reads, the drain logs what waited, and doctor is OK once the watcher is armed
    # again.
    lab = orca
    lab.set_behaviour("exec sleep 60")
    lane = lab.started("--kind", "investigate")
    stuck = watching("inbox", lab.root, env=OTHER)
    record, monitor = (cache.monitors_dir(lab.root) / name for name in (orcainbox.REQUEST, "inbox.json"))
    lab.wait(record.exists, what="the watcher's check on record")
    orca_send(lab, lane, "escalation", "--subject", "s", "--body", "help")
    os.utime(record, (time.time() - 600,) * 2)  # as after ten minutes of refusals
    status, detail = inbox_line(lab)
    stop, _, then = detail.partition("(`kill` the pid in `local/monitors/inbox.json`)")
    assert status == "FAIL" and "no pull of it ended for 10 min" in stop, detail
    assert "`steward inbox drain`" in then and "arm it again" in then, detail
    os.kill(json.loads(monitor.read_text())["pid"], signal.SIGTERM)
    assert stuck.process.wait(timeout=20) == 0
    drained = steward("inbox", "drain", cwd=lab.root)
    assert (drained.returncode, drained.stderr) == (0, "") and "escalation: help" in drained.stdout
    watching("inbox", lab.root, interval=60)
    lab.wait(lambda: waiting(lab), what="the watcher waiting on the Run's mailbox")
    assert inbox_line(lab)[0] == "OK"
