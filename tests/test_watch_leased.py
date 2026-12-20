"""A leased watcher (`watchcmd`): it stops with the LEASE line once this host no longer holds the lease, a
root's waits for it, and how it ticks and rests while its reads of the lease fail, hang or skip."""

import argparse
import contextlib
import os
import re
import signal
import threading
import time

import checkfixtures
import leasefixtures
import pytest
from helpers import TIMEOUT, soon
from lanefixtures import hold
from leasefixtures import OTHER, SINCE, host, run_armed
from systemfixtures import signal_self

from steward import children, lease, locks, process, renewal, safefiles, watch, watchcmd

# The fixture of the lease's tests
lab = leasefixtures.lab
# Each test's watcher keeps nothing of another's (`checkfixtures.own_process`)
own_process = checkfixtures.own_process


def test_a_leased_watcher_stops_with_the_lease_line_once_this_host_no_longer_holds_the_lease(
    lab, monkeypatch, capsys
):
    hold(lab.origin, host(lab.root))
    ticks = []

    def tick(*_):  # it ticks on the last answer until the read that follows finds the lease elsewhere
        ticks.append(None)
        if len(ticks) == 1:
            hold(lab.origin, OTHER, epoch=2)  # released here and taken there, or stolen

    monkeypatch.setitem(watch.WATCHERS, "leased", watch.Watcher("", {}, tick, interval=0.05, leased=True))
    monkeypatch.setattr(watch, "INTERVAL", 0)  # it reads the lease as often as it ticks
    monkeypatch.chdir(lab.root)
    action = argparse.Namespace(
        watcher="leased", group=None, project=None, interval=None, wake=None, parent=None
    )
    assert watchcmd.run(action) == 1
    said = capsys.readouterr().err
    assert re.fullmatch(f"steward watch leased: LEASE: held by {OTHER} since {SINCE} \\(epoch 2\\)\n", said)


def run_leased(lab, monkeypatch, watcher, stopper):
    """The exit code of `watcher`, run as the watcher `leased` a root armed until `stopper`, a timer started
    beside it, stops it with SIGTERM."""
    monkeypatch.setitem(watch.WATCHERS, "leased", watcher)
    return run_armed(lab.root, monkeypatch, "leased", None, stopper)


def test_a_leased_watcher_a_root_armed_waits_for_the_lease_holding_its_lock_and_never_stops_for_it(
    lab, monkeypatch, capsys
):
    # `steward root` arms the watchers before the root takes the lease, and one that stopped comes back only
    # by a re-arm (#540). So one a root armed takes its lock first, which doctor reads as running, and skips
    # each tick while origin cannot be read or this host does not hold the lease, saying why once.
    reads, ticks, failed, skipped = [], [], [], []
    read = lease.hold

    def holding(*args):
        try:
            read(*args)
        except lease.Unheld:
            reads.append("unheld")
            raise
        except BaseException:
            reads.append("failed")
            raise
        reads.append("held")

    def tick(*_):  # it ticks on the last answer until the read that follows finds the lease elsewhere
        ticks.append(len(reads))
        if len(ticks) == 1:
            hold(lab.origin, OTHER, epoch=2)  # released here and taken there, or stolen

    def steps():
        try:
            for done, then in [
                (lambda: "failed" in reads, lambda: away.rename(lab.origin)),
                (lambda: "unheld" in reads, lambda: hold(lab.origin, host(lab.root))),
                # the second read since, begun once the first had found it elsewhere: no tick runs on
                (lambda: ticks and reads[ticks[0] :].count("unheld") > 1, lambda: skipped.append(len(ticks))),
            ]:
                deadline = time.monotonic() + 20
                while not done():
                    assert time.monotonic() < deadline, f"stuck after {reads}"
                    time.sleep(0.02)
                assert watch.running(lab.root, "leased")  # doctor's "not running" would send for the owner
                then()
            time.sleep(0.5)  # ten ticks' time, none of which runs without the lease
        except BaseException as error:
            failed.append(error)
        finally:
            signal_self(signal.SIGTERM)  # the root's end would do as well

    monkeypatch.setattr(lease, "hold", holding)
    away = lab.tmp / "away"
    lab.origin.rename(away)  # offline: the read fails
    watcher = watch.Watcher("", {}, tick, interval=0.05, leased=True)
    assert run_leased(lab, monkeypatch, watcher, threading.Timer(0, steps)) == 0
    assert not failed, failed
    assert [len(ticks)] == skipped
    said = capsys.readouterr().err.splitlines()
    said = [line.removeprefix("steward watch leased: skipped a tick: ") for line in said]
    assert len(said) == 3 and said[0].startswith("git ls-remote ") and "failed" in said[0], said
    assert said[1].startswith("LEASE: no machine holds it, as origin has no refs/steward/lease: take it")
    assert re.fullmatch(f"LEASE: held by {OTHER} since {SINCE} \\(epoch 2\\)", said[2])


def test_a_leased_watcher_whose_root_ends_ends_its_lease_read_in_flight_at_once(lab, monkeypatch):
    # A root's end stops its watchers with no signal, so with no `children.cancel` (#540). Joined to its end,
    # a lease read whose git hangs kept the check runner's runs unpoliced, and its lock from the next root's
    # runner, for up to twice `GIT_WAIT`: it ends at once, as at a stop (#663).
    hold(lab.origin, host(lab.root))
    reads, ended, read = [], [], lease.hold

    def hanging(*args):  # the read as it starts finds the lease here, and the next one's git hangs
        reads.append(None)
        if len(reads) == 1:
            return read(*args)
        with children.group(["sleep", "60"]) as child:
            child.communicate()

    def steps():
        soon(lambda: len(reads) > 1, "the hung read")
        ended.append(time.monotonic())

    monkeypatch.setattr(lease, "hold", hanging)
    monkeypatch.setattr(process, "ends", lambda pid: lambda: bool(ended))
    watcher = watch.Watcher("", {}, lambda *_: None, interval=0.05, leased=True)
    monkeypatch.setitem(watch.WATCHERS, "leased", watcher)
    assert run_armed(lab.root, monkeypatch, "leased", None, threading.Timer(0, steps)) == 0
    assert time.monotonic() - ended[0] < 10  # not the 60 s of its git


@pytest.mark.parametrize("renewed", [False, True])
def test_a_leased_watcher_whose_lease_read_fails_ticks_on_the_hold_it_last_read_and_says_why_once(
    lab, monkeypatch, capsys, renewed
):
    # A read that fails says why, once, and skips none of the watcher's own work while the last read found
    # the lease here (#548); one that never found it here skips its ticks (the armed watcher's test above).
    # One gone over to new code has the read of the code before, and nothing kept in another shape (#585).
    hold(lab.origin, host(lab.root))
    reads, ticks, read = [], [], lease.hold
    if renewed:
        lab.origin.rename(lab.tmp / "away")
        (lab.tmp / "lock").write_text(repr({"nopull": ["a"], "watcher": {"since": time.monotonic()}}))
        monkeypatch.setenv(renewal.RENEWED, str(os.open(lab.tmp / "lock", os.O_RDWR)))

    def offline(*args):
        reads.append(None)
        if len(reads) == 2 and not renewed:
            lab.origin.rename(lab.tmp / "away")  # offline from here on: every read fails
        return read(*args)

    def tick(*_):
        ticks.append(len(reads))
        if len(reads) > 2:  # the third read begun, so two failed, and it ticks on
            signal_self(signal.SIGTERM)

    monkeypatch.setattr(lease, "hold", offline)
    watcher = watch.Watcher("", {}, tick, interval=0.05, leased=True)
    stuck = threading.Timer(20, signal_self, (signal.SIGTERM,))  # a watcher that skips its ticks
    assert run_leased(lab, monkeypatch, watcher, stuck) == 0
    assert ticks[-1] > 2
    said = capsys.readouterr().err.splitlines()
    assert len(said) == 1, said
    assert said[0].startswith("steward watch leased: ticks on the lease it last read: git ls-remote ")
    assert "failed" in said[0]


@pytest.mark.parametrize("held", [False, True], ids=["skipped", "failed"])
def test_a_leased_watcher_that_hastens_rests_its_interval_after_a_tick_it_skipped_or_that_failed(
    lab, monkeypatch, capsys, held
):
    # A watcher may start its next tick at once after one that left what waits in its stead (`hastens`, the
    # inbox's holder of its Run, #634), but not after a tick it skipped, as the lease is not held here, nor
    # after one that failed: each would read the lease from origin again at once, and fail again, without end.
    hold(lab.origin, host(lab.root) if held else OTHER)
    reads, ticks, skipped, read = [], [], [], lease.hold

    def counted(*args):
        reads.append(None)
        return read(*args)

    def tick(*_):
        ticks.append(None)
        raise ValueError("it fails")

    def stop():  # once its loop runs: a stop during its start would end it before its first tick
        deadline = time.monotonic() + 20
        while not (ticks or skipped) and time.monotonic() < deadline:
            time.sleep(0.02)
        time.sleep(0.5)  # many reads' time, back to back
        signal_self(signal.SIGTERM)

    monkeypatch.setattr(lease, "hold", counted)
    hastens = watch.Watcher(
        "", {}, tick, interval=60, leased=True, hastens=lambda owned: True, unheld=skipped.append
    )
    assert run_leased(lab, monkeypatch, hastens, threading.Timer(0, stop)) == 0
    assert (len(reads), len(ticks)) == (1, int(held)), capsys.readouterr().err


@pytest.mark.parametrize(
    "where", ["read", "lock"], ids=["in its first lease read", "while it waits for its lock"]
)
def test_a_watcher_stopped_while_it_starts_stops_cleanly(lab, monkeypatch, where):
    # It caught a stop only once its first lease read, the monitor save and its start event were done, so a
    # stop before took the signal's default action: no stop event, and in a test the pytest worker's end
    # (#746). Each stop here is sent from inside the start, so it lands there however fast the host is.
    hold(lab.origin, host(lab.root))
    ticks, stuck, read = [], [], lease.hold

    def stopping(step):
        def stop(*args):
            signal_self(signal.SIGTERM)
            return step(*args)

        return stop

    if where == "read":
        monkeypatch.setattr(lease, "hold", stopping(read))
    else:  # another holds its lock, and past `watch.PROBED` it asks whether that one serves its root
        monkeypatch.setattr(watch, "serves", stopping(lambda *_: False))
    # a hang ends as its root's end would, and fails the test
    monkeypatch.setattr(process, "ends", lambda pid: lambda: bool(stuck))
    watcher = watch.Watcher("", {}, lambda *_: ticks.append(None), interval=0.05, leased=True)
    monkeypatch.setitem(watch.WATCHERS, "leased", watcher)
    lock = watch.lock_file(lab.root, "leased")
    held = locks.locked(lock, top=safefiles.local_dir(lab.root), cause="") if where == "lock" else None
    with held or contextlib.nullcontext():
        hang = threading.Timer(TIMEOUT, stuck.append, (None,))
        assert run_armed(lab.root, monkeypatch, "leased", None, hang) == 0
    assert not (stuck or ticks)
    kinds = [event["kind"] for event in lab.events() if event["kind"].startswith("monitor.")]
    assert kinds == (["monitor.started", "monitor.stopped"] if where == "read" else [])


def test_a_leased_watcher_gone_over_to_new_code_as_its_root_ended_stops_with_no_lease_read(lab, monkeypatch):
    # Its first read, from origin, could hold its lock through the network's timeouts from the next root's
    reads = []
    monkeypatch.setattr(lease, "hold", lambda *_: reads.append(None))
    monkeypatch.setattr(process, "ends", lambda pid: lambda: True)
    monkeypatch.setitem(watch.WATCHERS, "leased", watch.Watcher("", {}, lambda *_: None, leased=True))
    lock = watch.lock_file(lab.root, "leased")
    lock.parent.mkdir(parents=True, exist_ok=True)
    handed = os.open(lock, os.O_RDWR | os.O_CREAT)  # the lock its code before held over the exec
    monkeypatch.setenv(renewal.RENEWED, str(handed))
    assert run_armed(lab.root, monkeypatch, "leased", None, threading.Timer(TIMEOUT, lambda: None)) == 0
    kinds = [event["kind"] for event in lab.events() if event["kind"].startswith("monitor.")]
    assert not reads and kinds == ["monitor.stopped"]


def test_a_leased_watcher_whose_interval_outlasts_held_ticks_on_the_read_begun_with_the_tick_it_skipped(
    lab, monkeypatch
):
    # `--interval` may be longer than `HELD`. As each tick acts on the last answer (#663), the read begun with
    # a tick was an interval old by the next, so every tick after the first was skipped, however each read
    # went. A tick skipped beside a read in flight is tried again once that read has answered, and nothing it
    # started is unheld meanwhile: the check runner's runs would else never be judged.
    ticks, unheld = [], []

    def tick(*_):
        ticks.append(None)
        if len(ticks) == 2:
            signal_self(signal.SIGTERM)

    def read(*_):  # `_holds`: each read finds the lease here, after a while, as one from origin does
        asked = time.monotonic()
        time.sleep(0.05)
        return asked

    monkeypatch.setattr(watchcmd, "HELD", 0.2)
    monkeypatch.setattr(watchcmd, "_holds", read)
    watcher = watch.Watcher("", {}, tick, interval=0.3, leased=True, unheld=unheld.append)
    stuck = threading.Timer(5, signal_self, (signal.SIGTERM,))  # a watcher that skips its ticks
    assert run_leased(lab, monkeypatch, watcher, stuck) == 0
    assert (len(ticks), unheld) == (2, [])


def test_a_leased_watcher_that_never_found_the_lease_here_rests_its_interval_between_skipped_ticks(
    lab, monkeypatch
):
    # A root arms its watchers before it takes the lease (#540), so on a host that does not hold it each one
    # skips its ticks with no read in flight until its next read is due. It rests its interval after each,
    # as it waits for no read: spinning, it would load a host the owner runs other projects on (#663).
    loops = []
    monkeypatch.setattr(watchcmd, "_holds", lambda *_: None)
    watcher = watch.Watcher("", {}, lambda *_: None, interval=0.3, leased=True, unheld=loops.append)
    monkeypatch.setitem(watch.WATCHERS, "leased", watcher)
    stop = threading.Timer(1, signal_self, (signal.SIGTERM,))
    assert run_armed(lab.root, monkeypatch, "leased", None, stop, every=10) == 0  # no read due meanwhile
    assert 1 <= len(loops) < 10  # a rest of 0.3 s each makes 4; one that spins makes thousands
