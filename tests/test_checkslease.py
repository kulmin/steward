"""`steward watch checks` under the lease: only its holder runs the checks, and a runner that loses it ends
its runs unjudged, reading it on its own clock (`checks`)."""

import argparse
import contextlib
import os
import re
import signal
import threading
import time

import checkfixtures
import leasefixtures
from checkfixtures import declare, transitions
from helpers import TIMEOUT, soon
from lanefixtures import hold
from leasefixtures import OTHER, SINCE, host, machine, run_armed, sync
from systemfixtures import signal_self, write_script

from steward import checks, children, lease, watch, watchcmd

# The fixture of the lease's tests
lab = leasefixtures.lab
# Each test's runner keeps nothing of another's (`checkfixtures.own_process`)
own_process = checkfixtures.own_process


def declare_check(root, script):
    """A check `c` of the group `prod` that runs `script` in `root` every second."""
    write_script(root / "c.sh", script)
    declare(root, ("c", "prod", "c.sh", 1, 60))


def test_only_the_lease_holder_runs_the_checks_so_a_host_that_cannot_reach_the_target_never_alerts(
    lab, monkeypatch
):
    # 2026-12-16 (#663): a host without the lease, whose ssh to the target failed, logged an ALERT every
    # minute, and the holder, whose check passed, cleared each one, its relay waking the coordinator for each
    # CLEAR. Only the holder runs the checks now; a runner a root armed elsewhere waits for the lease.
    failing = "ssh exit 255: sign_and_send_pubkey: signing failed"
    declare_check(lab.root, f"echo run >> runs\nif [ -e unreachable ]; then echo '{failing}'; exit 1; fi")
    other = machine(lab, OTHER)
    (other / "unreachable").touch()
    hold(lab.origin, host(lab.root))
    unheld, read = [], lease.hold

    def counted(*args):
        try:
            return read(*args)
        except lease.Unheld:
            unheld.append(None)
            raise

    def stop():
        with contextlib.suppress(AssertionError):  # asserted below
            soon(lambda: len(unheld) > 3, "three skipped ticks")
        signal_self(signal.SIGTERM)

    monkeypatch.setattr(lease, "hold", counted)
    assert run_armed(other, monkeypatch, "checks", "prod", threading.Timer(0, stop), interval=0.2) == 0
    assert len(unheld) > 3
    assert not (other / "runs").exists()  # it never ran there
    sync(other, lab.root)
    monkeypatch.setattr(children, "cancelled", False)  # which the stop set

    def ran():  # the holder's runner, whose check passes
        checks._tick(lab.root, runs.environ, 0.2, runs)
        return (lab.root / "runs").exists() and not runs.started

    with contextlib.closing(checks.Runs(lab.root, "prod", dict(os.environ))) as runs:
        soon(ran, "the holder's run")
    assert transitions(lab.root) == []  # no ALERT from either host, so no CLEAR for the relay to print


def test_a_check_runner_that_loses_the_lease_ends_its_runs_unjudged_and_runs_again_once_it_holds_it(
    lab, monkeypatch
):
    # As `github` and `inbox` do, it skips each tick while another host holds the lease; and a run it had in
    # flight goes on there no longer, nor is it judged, as the holder's runner judges the target now.
    declare_check(lab.root, "echo $$ >> runs\n[ $(wc -l < runs) -eq 1 ] && exec sleep 600\necho down; exit 1")
    hold(lab.origin, host(lab.root))
    runs, failed = lab.root / "runs", []

    def pids():
        return [int(line) for line in runs.read_text().split()] if runs.exists() else []

    def gone(pid):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        return False

    def steps():
        try:
            soon(pids, "the first run")
            hold(lab.origin, OTHER, epoch=2)  # stolen while it runs
            soon(lambda: gone(pids()[0]), "the end of the run in flight")
            assert len(pids()) == 1  # and none started meanwhile
            hold(lab.origin, host(lab.root), epoch=3)
            soon(lambda: transitions(lab.root), "the next run's verdict")
        except BaseException as error:
            failed.append(error)
        finally:
            signal_self(signal.SIGTERM)

    try:
        assert (
            run_armed(lab.root, monkeypatch, "checks", "prod", threading.Timer(0, steps), interval=0.2) == 0
        )
    finally:
        for pid in pids():
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
    assert not failed, failed
    assert transitions(lab.root) == [("check:c", "check.alert", "down")]  # the first run: never judged


def test_a_check_runner_started_by_hand_that_loses_the_lease_stops_with_nothing_judged(
    lab, monkeypatch, capsys
):
    # One started by hand stops with the LEASE line, as `github` and `inbox` do; a run that exited while
    # the lease was taken elsewhere, its outcome not yet written, is judged no more at its stop than at a
    # skipped tick, as the holder's runner judges the target now (#663). The read runs beside the ticks, so
    # the run exits once the tick that took none has rested, and the next tick waits on the read in flight.
    monkeypatch.setattr(watch, "INTERVAL", 0)  # it reads the lease as often as it ticks
    declare_check(lab.root, "until [ -e go ]; do sleep 0.05; done\necho down; exit 1")
    hold(lab.origin, host(lab.root))
    seen, readers, read, rest = [], [], lease.hold, watch.rest
    waiting, taken = threading.Event(), threading.Event()

    class Seen(checks.Runs):
        def __init__(self, *args):
            super().__init__(*args)
            seen.append(self)

    def stolen(*args):
        if seen and seen[0].started and not taken.is_set():  # a read begun once the run started
            readers.append(threading.current_thread())
            waiting.set()
            taken.wait(TIMEOUT)
        return read(*args)

    def resting(*args):
        rest(*args)
        if waiting.is_set() and not taken.is_set():
            (lab.root / "go").touch()
            (run,) = seen[0].started.values()
            soon(lambda: checks._exited(run.child), "the run's exit")
            hold(lab.origin, OTHER, epoch=2)
            taken.set()
            readers[0].join()

    monkeypatch.setattr(checks, "Runs", Seen)
    monkeypatch.setattr(lease, "hold", stolen)
    monkeypatch.setattr(watch, "rest", resting)
    monkeypatch.chdir(lab.root)
    action = argparse.Namespace(
        watcher="checks", group="prod", project=None, interval=None, wake=None, parent=None
    )
    assert watchcmd.run(action) == 1
    said = capsys.readouterr().err
    assert re.fullmatch(f"steward watch checks: LEASE: held by {OTHER} since {SINCE} \\(epoch 2\\)\n", said)
    assert transitions(lab.root) == []  # not the ALERT of the run that exited


def test_a_check_runner_reads_the_lease_on_its_own_clock_so_a_hung_read_delays_no_check(lab, monkeypatch):
    # The runner ticks every second to start each check that is due and end each run past its timeout, while
    # a read of the lease asks GitHub: about a second, and a minute or more where https hangs (#663). So it
    # reads at most once per `watch.INTERVAL`, one read at a time, beside its ticks, which act on the last
    # answer: here it ticks every 0.2 s and reads at most once a second, and its second read hangs.
    declare_check(lab.root, "echo run >> runs")
    hold(lab.origin, host(lab.root))
    began, ticks, failed, read, tick = [], [], [], lease.hold, watch.WATCHERS["checks"].tick
    hung = threading.Event()

    def hanging(*args):
        began.append(time.monotonic())
        if len(began) == 2:  # as an https ask on a locked keyring does
            hung.wait(TIMEOUT)
            raise children.Cancelled  # as its git call does once the stop came
        return read(*args)

    def counted(*args):
        ticks.append(len(began))
        tick(*args)

    def runs():
        return len((lab.root / "runs").read_text().split()) if (lab.root / "runs").exists() else 0

    def steps():
        try:
            soon(lambda: len(began) == 2, "the hung read")
            ran = runs()
            write_script(lab.root / "t.sh", "exec sleep 600")
            declare(lab.root, ("t", "prod", "t.sh", 600, 1))  # started now, past its timeout a second later
            soon(lambda: runs() >= ran + 2, "two more runs of c, a second apart")
            timed_out = [("check:t", "check.alert", "timed out after 1 s")]
            soon(lambda: transitions(lab.root) == timed_out, "t's timeout")
        except BaseException as error:
            failed.append(error)
        finally:
            signal_self(signal.SIGTERM)
            hung.set()

    monkeypatch.setattr(lease, "hold", hanging)
    monkeypatch.setitem(watch.WATCHERS, "checks", watch.WATCHERS["checks"]._replace(tick=counted))
    stopper = threading.Timer(0, steps)
    assert run_armed(lab.root, monkeypatch, "checks", "prod", stopper, interval=0.2, every=1) == 0
    assert not failed, failed
    assert len(began) == 2 and began[1] - began[0] > 0.9  # once a second at most, and never two at once
    assert ticks.count(2) > 1  # it ticks on through the hung read, and no tick reads
