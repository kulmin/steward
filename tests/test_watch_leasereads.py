"""A leased watcher's reads of the lease (`watchcmd._Lease`, `_holds`): the last read that found it here,
their invariants over random answers, and a signal during one; a size split of `test_watch_leased.py`."""

import contextlib
import os
import random
import signal
import threading
import types

import leasefixtures
import pytest
from helpers import TIMEOUT, signal_self
from lanefixtures import hold
from leasefixtures import host

from steward import children, lease, watch, watchcmd

# The fixture of the lease's tests
lab = leasefixtures.lab


def test_a_leased_watcher_trusts_the_last_read_that_found_the_lease_here_for_held_after_it(
    lab, monkeypatch, capsys
):
    # One that lost the lease unseen while its reads fail (a steal, its own release) must not poll beside the
    # holder's for longer than `HELD` after the last read that found the lease here (#548, DESIGN §6.2), and
    # each such read renews it, so one that holds it ticks on through a stall however long it has run. The
    # watcher's clock moves only as each read takes `took`, so the row is the same on any host. A read a stop
    # cuts short found nothing, so the holder's runs it judges at its end are not unheld (#663).
    hold(lab.origin, host(lab.root))
    clock, read = {"now": 0.0, "took": 0.0}, lease.hold

    def timed(*args):
        try:
            if clock.pop("stop", False):
                raise children.Cancelled  # what each git call raises once a stop came (`children.cancel`)
            return read(*args)
        finally:
            clock["now"] += clock["took"]

    monkeypatch.setattr(lease, "hold", timed)
    monkeypatch.setattr(watchcmd, "time", types.SimpleNamespace(monotonic=lambda: clock["now"]))
    said: list[str] = []

    def holds(at, took, since):
        clock.update(now=at, took=took)
        return watchcmd._holds(lab.root, "leased", dict(os.environ), said, False, since)

    held = watchcmd.HELD
    assert holds(0, 1, None) == 0
    assert holds(held + 1, 1, 0) == held + 1  # a held read renews the trust
    clock["stop"] = True
    assert holds(held + 2, 1, held + 1) == held + 1  # a stop cut it short: still held
    lab.origin.rename(lab.tmp / "away")  # offline from here on: every read fails
    assert holds(2 * held - 1, 1, held + 1) == held + 1  # within it: ticks on
    assert holds(2 * held, 0.5, held + 1) == held + 1
    assert holds(2 * held + 0.5, 1, held + 1) is None  # begun within it, ended past it: skips
    assert holds(2 * held + 2, 1, None) is None
    lines = capsys.readouterr().err.splitlines()
    assert [line.split(": git ls-remote ")[0] for line in lines] == [
        "steward watch leased: ticks on the lease it last read",
        "steward watch leased: skipped a tick",
    ], lines


@pytest.mark.parametrize("every", [watch.INTERVAL, 0.6 * watchcmd.HELD, 2 * watchcmd.HELD])
def test_a_watcher_s_lease_reads_keep_their_invariants_over_random_sequences_of_answers(monkeypatch, every):
    # Each gate round of #663 found one more sequence of lease reads that broke `_Lease`'s timing. Over fixed
    # random sequences of answers (found here, found elsewhere, failed, hung, no thread to be had) and tick
    # times, with a fake clock and threads that answer once it reaches their end, each tick checks:
    # (a) while the last answer that found the lease here stands, a read is in flight, or begun, once it
    # lapses `HELD` after the read that gave it; (b) the answer is that one while it is within `HELD`, else
    # None, so a holder's tick runs and is never unheld while a read found the lease here within `HELD` and
    # none since found it elsewhere; and it is pending exactly while a read in flight may still renew it, so
    # a lease known lost is unheld at once; (c) no busy loop: a skipped tick waits on pending only while a
    # read is in flight, and reads begin at most twice per `HELD` or interval, whichever is shorter.
    held, now, answering = watchcmd.HELD, [0.0], []
    monkeypatch.setattr(watchcmd, "time", types.SimpleNamespace(monotonic=lambda: now[0]))

    class Thread:  # a read that starts at once, or finds no thread to be had, and answers at its end
        def __init__(self, target, name):
            self.target, self.alive = target, False

        def start(self):
            self.outcome = rng.choice(["here", "elsewhere", "failed", "nothread"])
            if self.outcome == "nothread":
                raise RuntimeError("can't start new thread")
            hung = rng.random() < 0.15
            self.began, self.alive = now[0], True
            self.end = now[0] + (rng.uniform(held / 2, 2 * held) if hung else rng.uniform(0.1, 30))
            begun.append(self)

        def is_alive(self):
            return self.alive

    monkeypatch.setattr(watchcmd, "threading", types.SimpleNamespace(Thread=Thread))

    def read(since):  # `_holds`, by the answer drawn for this read
        outcome, began = answering[0]
        if outcome == "here":
            return began
        if outcome == "failed":
            return since if since is not None and now[0] < since + held else None
        return None

    def answer(thread):  # and what the answers say: when the read that last found the lease here began
        nonlocal found
        now[0], answering[:] = thread.end, [(thread.outcome, thread.began)]
        thread.target()
        thread.alive = False
        if thread.outcome == "here":
            found = thread.began
        elif thread.outcome == "elsewhere" or (found is not None and now[0] >= found + held):
            found = None

    def where():
        return f"seed {seed}, at {now[0]}, found {found}, reads {[(r.began, r.outcome) for r in begun[-5:]]}"

    for seed in range(30):
        rng, begun, now[0] = random.Random(seed), [], 0.0
        answering[:] = [(rng.choice(["here", "elsewhere"]), 0.0)]
        leased = watchcmd._Lease(read, None, every)
        found = 0.0 if answering[0][0] == "here" else None
        for _ in range(300):
            reading = leased.reading()
            tick = now[0] + rng.choice([rng.uniform(0, every / 4), every, held / 3])
            if reading and rng.random() < 0.3:
                tick = leased.thread.end  # a skipped tick, resting until the read in flight answers
            if reading and leased.thread.end <= tick:
                answer(leased.thread)
            now[0] = tick
            since, pending = leased.renewed()
            lapsed = found is not None and now[0] >= found + held
            assert not lapsed or leased.reading() or leased.asked == now[0], f"(a) no read begun: {where()}"
            assert since == (None if found is None or lapsed else found), f"(b) answer {since}: {where()}"
            assert pending == (leased.reading() and found is not None), f"(b) pending {pending}: {where()}"
            assert leased.thread is None or leased.thread in begun, where()  # only one that started is joined
            if len(begun) >= 3:
                assert begun[-1].began - begun[-3].began >= min(every, held), f"(c) reads: {where()}"


def test_a_signal_that_lands_while_the_lease_read_starts_a_git_acts_on_the_main_thread(monkeypatch):
    # The lease read starts its gits on a thread of its own (#663). A stop or hangup that lands then must act
    # where `leave` alone can act, on the main thread: held for the read's thread, it raised there, and the
    # read took it for a failed read, so the watcher ran on.
    handled, raised = threading.Event(), []

    @contextlib.contextmanager
    def landing():  # the signal lands while the git's leader starts
        signal_self(signal.SIGINT)
        handled.wait(TIMEOUT)
        yield

    def read():
        try:
            with children.group(["true"], starting=landing):
                pass
        except BaseException as error:
            raised.append(error)

    monkeypatch.setattr(children, "_running", set())
    handler = signal.signal(signal.SIGINT, children.leave)
    reader = threading.Thread(target=read)
    try:
        with pytest.raises(KeyboardInterrupt):  # what `leave` makes of a SIGINT, at once
            reader.start()
            handled.wait(10)
    finally:
        handled.set()
        reader.join()
        signal.signal(signal.SIGINT, handler)
    assert not raised
