"""A batch of Orca's mailbox the inbox watcher holds or a pull took (`orcainbox`, `orcamessages.Spare`):
logged once by a later pull, however that pull or Orca's CLI ends, under the check the pull put on record,
against the fake `orca-ide` (`fakeorca.py`)."""

import contextlib
import json
import os
import re
import time

import orcafixtures
import pytest
from helpers import steward
from lanefixtures import OTHER
from orcafixtures import NO_RUN, data_of, inbox_line, mailbox, raw, watcher_runs

from steward import (
    cache,
    children,
    events,
    inbox,
    inboxwatch,
    lanelock,
    lanerecord,
    orca,
    orcainbox,
    orcamessages,
    watch,
)

# The fixtures of the Orca lane tests
lab = orcafixtures.lab


def test_the_watchers_holder_takes_nothing_and_keeps_its_run_until_a_pull_reads_what_woke_it(
    lab, monkeypatch
):
    # The watcher's pull leaves a holder on its Run past its wait's timeout (#30). Under orca-ide 1.4.256,
    # which marks what a check returns read as it returns it, the holder only peeks, so a message that wakes
    # it stays for the next pull, which logs it (#475); the Run stays kept until then. A message ends every
    # CLI of the wait it woke, as the watcher's stop between two ticks ends its holder, with nothing raised
    # (gate review 5757090493). Each wait a holder joins ends only by a message or once the row saw the
    # holder wait (FAKE_ORCA_AWAIT), never by a tick (#431).
    raw("orchestration", "run-create", "--objective", "steward")
    environ = dict(os.environ)
    held = {**environ, "FAKE_ORCA_AWAIT": "wait"}
    status = ["orchestration", "send", "--to", "run:run_test", "--type", "status", "--subject"]
    holders, hold = [], orcamessages.Spare.hold

    def waiting(pid):
        state = json.loads((lab.orca / "state.json").read_text())
        return pid in [waiter["pid"] for waiter in state["waiters"].get("run:run_test", [])]

    def holding(self, environ, run, wait):  # at its pull's halfway
        (pull,) = children._running
        hold(self, environ, run, wait)
        (holder,) = children._running - {pull}
        lab.wait(lambda: waiting(holder.pid), what="the holder's wait")
        holders.append(holder)
        if holders[1:]:  # a tick's: its pull's wait times out, and its holder waits on
            (lab.orca / f"await.wait.{pull.pid}").touch()
        else:  # a batch comes as both wait
            raw(*status, "late")

    def live_tick():  # a pull that starts while the lane is live, and waits 0.6 s
        with monkeypatch.context() as live:
            live.setattr(lanerecord, "orca_runs", lambda *_: {"run_test": ["lane_x"]})
            inboxwatch._tick(lab.root, held, 0.05, spare)

    monkeypatch.setattr(orcamessages.Spare, "hold", holding)
    monkeypatch.setattr(children, "cancelled", False)  # which the stop below sets
    with watch.WATCHERS["inbox"].owns() as spare:
        woke = orcamessages.check(
            held, run="run_test", peek=True, wait=1.0, until=lambda: False, every=0.05, spare=spare
        )
        assert woke and children._running == set()
        orcamessages.check(environ, run="run_test")  # takes it
        lanerecord.write_record(lab.root, "lane_x", {"backend": "orca", "run": "run_test", "retired": True})
        inbox.keep(lab.root, "run_test", True)  # as its retire wrote both while the pull below waited
        live_tick()
        raw(*status, "woke")  # the holder that outlived it, which wakes for it
        lab.wait(lambda: not waiting(holders[-1].pid), what="the holder's wake")
        for _ in range(2):  # the next pull reads it; the one after finds the Run empty, and starts no holder
            inboxwatch._tick(lab.root, environ, 0.05, spare)
        logged = [event["data"]["subject"] for event in lab.events() if event["kind"] == "inbox.message"]
        assert logged == ["woke"] and not inbox.kept(lab.root) and children._running == set()
        live_tick()
        children.cancel()  # as `steward watch` stops
    assert len(holders) == 3 and children._running == set()


UUID = "0b3f2c1e-5d4a-4c3b-9a2f-1e0d9c8b7a6f"  # a request id as steward makes them


@pytest.mark.parametrize("pull", ["unanswered", "ended", "fenced"])
def test_a_batch_the_watcher_holds_keeps_its_run_until_a_watcher_pull_logs_it(lab, monkeypatch, pull):
    # The watcher holds a lane's message while the lane's lock is held, and the lane's retire then ends the
    # Run's last live lane, leaving the pull to the watcher. The pull's wait took the held message, and Orca
    # answers it again to a pull under the same request (#547). A pull that logs nothing (Orca does not
    # answer, its wait `until` ends first, or Orca refuses a terminal that does not coordinate the Run) leaves
    # the Run kept, and doctor names it; the watcher's next pull logs the message once, and once a pull finds
    # the mailbox empty neither a pull nor doctor reads the Run (#140).
    monkeypatch.setattr(lanelock, "LOCK_WAIT", 0.1)
    lab.set_behaviour("exec sleep 60")
    lane = lab.started("--kind", "author")
    dispatched = data_of(lab, lane, "lane.dispatched")
    ids = ["--task-id", dispatched["task"], "--dispatch-id", dispatched["dispatch"]]
    raw("orchestration", "send", "--type", "escalation", "--subject", "s", "--body", "late", *ids)
    with lanelock.locked(lab.root, lane):
        inbox.deliver(lab.root, dict(os.environ), actor="monitor:inbox", interval=0.1)
    assert "lane.escalation" not in lab.kinds(lane)
    with watcher_runs(lab):
        assert steward("lane", "retire", lane, cwd=lab.root).returncode == 0
    if pull == "unanswered":

        def unanswered(*args, **kwargs):
            raise orca.Unanswered("no answer in time")

        with monkeypatch.context() as patched:
            patched.setattr(orcamessages, "check", unanswered)
            inbox.deliver(lab.root, dict(os.environ), actor="monitor:inbox", interval=0.1)
    elif pull == "ended":

        def ended(*args, **kwargs):
            raise orca.Ended

        with monkeypatch.context() as patched:
            patched.setattr(orca, "_run", ended)
            inbox.deliver(lab.root, dict(os.environ), actor="monitor:inbox", interval=0.1)
    else:
        assert "consumer_fenced" in steward("inbox", "drain", cwd=lab.root, env=OTHER).stderr
    pulled = "orca (Run run_test, kept with no live lane); this terminal coordinates it, so its pulls read it"
    assert inbox_line(lab) == ("OK", pulled)
    inbox.deliver(lab.root, dict(os.environ), actor="monitor:inbox", interval=0.1)
    assert lab.kinds(lane).count("lane.escalation") == 1 and inbox_line(lab) == ("OK", pulled)
    inbox.deliver(lab.root, dict(os.environ), actor="root")
    assert lab.kinds(lane).count("lane.escalation") == 1 and inbox_line(lab) == NO_RUN


def test_a_message_orca_showed_a_wait_until_cut_off_is_logged_by_the_next_pull(lab, monkeypatch):
    # The watcher's wait ends by its `until` after Orca answered it, before steward read that answer. Orca
    # took the message under the wait's request, which the next pull asks again, so it logs it (#547).
    lab.set_behaviour("exec sleep 60")
    lane = lab.started("--kind", "author")
    dispatched = data_of(lab, lane, "lane.dispatched")
    ids = ["--task-id", dispatched["task"], "--dispatch-id", dispatched["dispatch"]]
    raw("orchestration", "send", "--type", "escalation", "--subject", "s", "--body", "late", *ids)
    run = orca._run

    def cut_off(command, args, environ, timeout, until=None, every=0.0):
        answer = run(command, args, environ, timeout)  # Orca answers
        if until:  # and the wait's `until` holds before steward reads it
            raise orca.Ended
        return answer

    with monkeypatch.context() as patched:
        patched.setattr(orca, "_run", cut_off)
        inbox.deliver(lab.root, dict(os.environ), actor="monitor:inbox", interval=0.1)
    assert "lane.escalation" not in lab.kinds(lane)
    inbox.deliver(lab.root, dict(os.environ), actor="monitor:inbox", interval=0.1)
    assert lab.kinds(lane).count("lane.escalation") == 1


def test_a_batch_the_watcher_holds_is_logged_once_after_a_pull_of_the_run_the_coordinator_moved_to(
    lab, monkeypatch
):
    # The watcher holds a lane's message while the lane's lock is held, and the retire keeps its Run for the
    # watcher. The coordinator then moves to another terminal, starts a lane on a new Run there, and drains
    # it. Each Run keeps its own request on record, so a drain in the old terminal still asks Orca again for
    # the batch the held wait took, and logs the message once (#547).
    monkeypatch.setattr(lanelock, "LOCK_WAIT", 0.1)
    lab.set_behaviour("exec sleep 60")
    lane = lab.started("--kind", "author")
    dispatched = data_of(lab, lane, "lane.dispatched")
    ids = ["--task-id", dispatched["task"], "--dispatch-id", dispatched["dispatch"]]
    raw("orchestration", "send", "--type", "escalation", "--subject", "s", "--body", "late", *ids)
    with lanelock.locked(lab.root, lane):
        inbox.deliver(lab.root, dict(os.environ), actor="monitor:inbox", interval=0.1)
    with watcher_runs(lab):
        assert steward("lane", "retire", lane, cwd=lab.root).returncode == 0
    lab.started("--kind", "author", env=OTHER)
    assert steward("inbox", "drain", cwd=lab.root, env=OTHER).returncode == 0
    assert "lane.escalation" not in lab.kinds(lane)
    assert steward("inbox", "drain", cwd=lab.root).returncode == 0
    assert lab.kinds(lane).count("lane.escalation") == 1


SLOW = str(orcainbox.REPLAY_WAIT + 0.5)  # seconds Orca's CLI takes to start a `check`, past a drain's bound


@pytest.mark.parametrize("record", ["no wait", "waiting"])
@pytest.mark.parametrize("pull", ["drain", "retire", "watcher"])
def test_a_batch_orca_took_is_logged_once_by_the_next_pull_however_slowly_orcas_cli_starts(
    lab, monkeypatch, pull, record
):
    # A pull's check takes a lane's message and its answer is lost: a drain's check, which does not wait, or
    # the watcher's, which does. Orca's CLI then starts more slowly than a drain's replay bound. Whichever
    # pull comes next, a drain, the retire's own or the watcher's, asks the check on record again as first
    # asked, reaches Orca, and logs the message once (#547).
    lab.set_behaviour("exec sleep 60")
    lane = lab.started("--kind", "author")
    dispatched = data_of(lab, lane, "lane.dispatched")
    ids = ["--task-id", dispatched["task"], "--dispatch-id", dispatched["dispatch"]]
    raw("orchestration", "send", "--type", "escalation", "--subject", "s", "--body", "late", *ids)
    check = orcamessages.check

    def lost(environ, **kwargs):
        check(environ, **kwargs)  # Orca takes the batch; its answer is lost
        raise orca.Unanswered("no answer in time")

    first = {"actor": "root"} if record == "no wait" else {"actor": "monitor:inbox", "interval": 0.1}
    with monkeypatch.context() as patched:
        patched.setattr(orcamessages, "check", lost)
        inbox.deliver(lab.root, dict(os.environ), **first)
    assert all(entry["read"] for entry in mailbox(lab, "run:run_test"))  # taken
    assert "lane.escalation" not in lab.kinds(lane)
    monkeypatch.setenv("FAKE_ORCA_CHECK_DELAY", SLOW)
    if pull == "watcher":
        inbox.deliver(lab.root, dict(os.environ), actor="monitor:inbox", interval=0.1)
    else:
        pulled = steward(*(["inbox", "drain"] if pull == "drain" else ["lane", "retire", lane]), cwd=lab.root)
        assert (pulled.returncode, pulled.stderr) == (0, "")
    assert lab.kinds(lane).count("lane.escalation") == 1


@pytest.mark.parametrize("pull", ["drain", "retire"])
def test_a_pull_with_no_interval_asks_a_wait_on_record_again_briefly_and_the_next_drain_logs_what_came(
    lab, monkeypatch, pull
):
    # The watcher put its long wait on record and died before Orca saw it, and Orca's CLI starts more slowly
    # than a drain's replay bound. A pull with no interval, a drain's or the retire's own, asks that wait
    # again only for as long as a check that does not wait takes, plus a moment, and so ends a few seconds
    # after its own call; it keeps the check on record, held, and says why. The next drain finds that check
    # cut off and logs the message that came since (#547).
    lab.set_behaviour("exec sleep 60")
    lane = lab.started("--kind", "author")
    record = cache.monitors_dir(lab.root) / orcainbox.REQUEST
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(json.dumps({"run_test": [events.uuid4(), 60_000]}))
    monkeypatch.setenv("FAKE_ORCA_CHECK_DELAY", SLOW)
    begun = time.monotonic()
    pulled = steward(*(["inbox", "drain"] if pull == "drain" else ["lane", "retire", lane]), cwd=lab.root)
    assert pulled.returncode == 0 and time.monotonic() - begun < 3 * float(SLOW) + orcainbox.REPLAY_WAIT
    held = r"a later pull asks Orca for its batch again, as the check on record did not answer in [\d.]+ s"
    assert re.search(held + r" \(drain again\)\n\Z", pulled.stderr)
    raw("orchestration", "send", "--to", "run:run_test", "--type", "status", "--subject", "since")
    drained = steward("inbox", "drain", cwd=lab.root)
    logged = [event["data"]["subject"] for event in lab.events() if event["kind"] == "inbox.message"]
    assert (drained.returncode, drained.stderr, logged) == (0, "", ["since"])


@pytest.mark.parametrize(
    "request_on_record",
    [f'["{UUID}", Infinity]', f'["{UUID}", NaN]', '["not-a-uuid", 6000]'],
    ids=["infinite wait", "NaN wait", "id no UUID"],
)
def test_a_request_on_record_steward_did_not_write_is_none(lab, request_on_record):
    # A hand or a lane may write the pull's record: what steward never writes there reads as no record, so
    # it never reaches Orca's argv, and the drain takes and logs the message under a request of its own.
    lab.set_behaviour("exec sleep 60")
    lane = lab.started("--kind", "author")
    dispatched = data_of(lab, lane, "lane.dispatched")
    ids = ["--task-id", dispatched["task"], "--dispatch-id", dispatched["dispatch"]]
    raw("orchestration", "send", "--type", "escalation", "--subject", "s", "--body", "late", *ids)
    record = cache.monitors_dir(lab.root) / orcainbox.REQUEST
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(f'{{"run_test": {request_on_record}}}')
    drained = steward("inbox", "drain", cwd=lab.root)
    assert (drained.returncode, drained.stderr) == (0, "") and lab.kinds(lane).count("lane.escalation") == 1


def cut_off_wait(lab, monkeypatch):
    """The watcher's pull, its wait cut off once Orca keeps the check under its id, before it took anything;
    returns that check, which stays on record."""
    run = orca._run

    def kept():
        return "receipts" in json.loads((lab.orca / "state.json").read_text())

    def cut_off(command, args, environ, timeout, until=None, every=0.0):
        return run(command, args, environ, timeout, until and kept, 0.05)

    with monkeypatch.context() as patched:
        patched.setattr(orca, "_run", cut_off)
        inbox.deliver(lab.root, dict(os.environ), actor="monitor:inbox", interval=0.1)
    return on_record(lab)


def on_record(lab):
    return json.loads((cache.monitors_dir(lab.root) / orcainbox.REQUEST).read_text()).get("run_test")


@pytest.mark.parametrize("taken", ["cut off", "held"])
def test_a_check_on_record_that_another_cli_asks_is_logged_from_the_runs_history_and_taken_anew(
    lab, monkeypatch, taken
):
    # The watcher's check stays on record: its wait cut off before Orca took anything, or its batch taken and
    # a lane's worker_done held while the lane's lock is held. Orca's CLI then changes (an upgrade), so Orca
    # refuses the check on record as asked with other arguments. The next pull logs from the Run's history
    # what that check took, forgets it and takes under a new id: the lane's report is logged once (#639).
    monkeypatch.setattr(lanelock, "LOCK_WAIT", 0.1)
    lab.set_behaviour("exec sleep 60")
    lane = lab.started("--kind", "author")
    dispatched = data_of(lab, lane, "lane.dispatched")
    ids = ["--task-id", dispatched["task"], "--dispatch-id", dispatched["dispatch"]]
    done = ["orchestration", "send", "--type", "worker_done", "--subject", "s", "--outcome", "succeeded"]
    if taken == "held":
        raw(*done, *ids)
        with lanelock.locked(lab.root, lane):
            inbox.deliver(lab.root, dict(os.environ), actor="monitor:inbox", interval=0.1)
    else:
        cut_off_wait(lab, monkeypatch)
        raw(*done, *ids)
    asked = on_record(lab)
    monkeypatch.setenv("FAKE_ORCA_CLI", "another")
    inbox.deliver(lab.root, dict(os.environ), actor="monitor:inbox", interval=0.1)
    assert lab.kinds(lane).count("lane.done") == 1
    assert on_record(lab) != asked


def test_a_check_on_record_orca_died_under_is_forgotten_and_all_that_waits_is_logged_oldest_first(
    lab, monkeypatch
):
    # Orca died under the watcher's wait and refuses its id for ever, so no pull waited again, and each
    # message drew Orca's nudge and stayed unread for hours (#772). The next pull forgets that id and takes
    # anew: all that waits is logged once, oldest first, also more than Orca's history of the Run shows.
    lab.set_behaviour("exec sleep 60")
    lab.started("--kind", "author")
    asked = cut_off_wait(lab, monkeypatch)
    raw("orchestration", "send", "--to", "run:run_test", "--type", "status", "--subject", "0")
    state = json.loads((lab.orca / "state.json").read_text())
    (first,) = state["messages"].values()
    waiting = [str(n) for n in range(101)]  # one more than `check --all` answers
    state["messages"] = {f"msg_{n}": first | {"id": f"msg_{n}", "subject": n} for n in waiting}
    (lab.orca / "state.json").write_text(json.dumps(state))
    monkeypatch.setenv("FAKE_ORCA_DIED", "1")
    inbox.deliver(lab.root, dict(os.environ), actor="monitor:inbox", interval=0.1)
    assert asked and on_record(lab) != asked
    inbox.deliver(lab.root, dict(os.environ), actor="root")  # what the watcher's next pulls would take
    logged = [event["data"]["subject"] for event in lab.events() if event["kind"] == "inbox.message"]
    assert logged == waiting


def test_a_batch_the_watcher_holds_after_one_it_logged_keeps_its_run_until_a_watcher_pull_logs_it(
    lab, monkeypatch
):
    # One watcher pull logs and takes a lane's heartbeat; then the lane's retire takes its lock and the lane
    # sends again, so the pull holds its second message. The retire then ends the
    # Run's last live lane, and the watcher's next pull still reads the Run: the message is logged once
    # (#140), and the next pull, finding the mailbox empty, unkeeps the Run.
    monkeypatch.setattr(lanelock, "LOCK_WAIT", 0.1)
    lab.set_behaviour("exec sleep 60")
    lane = lab.started("--kind", "author")
    dispatched = data_of(lab, lane, "lane.dispatched")
    ids = ["--task-id", dispatched["task"], "--dispatch-id", dispatched["dispatch"]]
    raw("orchestration", "send", "--type", "heartbeat", "--subject", "alive", *ids)
    check, retiring = orcamessages.check, contextlib.ExitStack()
    calls = []

    def second(environ, **kwargs):
        calls.append(kwargs)
        if (
            len(calls) == 2
        ):  # once the heartbeat is logged, the retire takes the lane's lock, and it writes again
            retiring.enter_context(lanelock.locked(lab.root, lane))
            raw("orchestration", "send", "--type", "escalation", "--subject", "s", "--body", "late", *ids)
        return check(environ, **kwargs)

    with retiring, monkeypatch.context() as patched:
        patched.setattr(orcamessages, "check", second)
        inbox.deliver(lab.root, dict(os.environ), actor="monitor:inbox", interval=0.1)
    assert "lane.heartbeat" in lab.kinds(lane) and "lane.escalation" not in lab.kinds(lane)
    with watcher_runs(lab):
        assert steward("lane", "retire", lane, cwd=lab.root).returncode == 0
    inbox.deliver(lab.root, dict(os.environ), actor="monitor:inbox", interval=0.1)
    assert lab.kinds(lane).count("lane.escalation") == 1
    inbox.deliver(lab.root, dict(os.environ), actor="root")
    assert lab.kinds(lane).count("lane.escalation") == 1 and inbox_line(lab) == NO_RUN
