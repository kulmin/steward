"""Each child steward waits on that may block (a git on a repository, an Orca CLI call, a tmux call, an
expectation's check) runs in a process group of its own (`group`), which ends with the call however steward
leaves it: an exception, a signal (`leave`), a watcher's stop (`cancel`).
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import select
import selectors
import signal
import subprocess
import sys
import termios
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from typing import NoReturn

from steward import process

TICK = 0.05  # seconds at most between `Leader.communicate`'s looks for its leader's exit


class Cancelled(BaseException):
    """What a group did after `cancel` is no result, so nothing records it: a BaseException, as
    KeyboardInterrupt is, so no handler of a failed call takes it for one."""


@contextlib.contextmanager
def group(
    argv: list[str],
    starting: Callable[[], contextlib.AbstractContextManager] = lambda: STARTING,
    **options,
) -> Iterator[subprocess.Popen]:
    """Run `argv` (with Popen's `options`) as the leader of a session and process group of its own for the
    block, started within `starting` alone: `STARTING`, or `gitrun.bounded`, which holds it as it sets the
    limits a git keeps, so no other start, on any thread, keeps them too (a check's beside a watcher's lease
    read, #663). However the block is left (its end, an exception, a signal `leave` takes, `cancel`), the
    group of a call that never finished (a leader the block has not reaped, or one whose `communicate` has not
    returned) is SIGKILLed whole and its leader then reaped within process.REAP_WAIT seconds, never by
    draining its pipes, which a process that left the group (a transport's `setsid` child) may hold open as
    long as it lives; `leave` and `cancel` kill it at once, and the block's end reaps it. The group of a call
    that finished is not signalled here: `Leader.communicate` has killed it whole if anything still held the
    call's output, or else left it alone (git's credential cache, a daemon that closed that output). After
    `cancel`, whatever the block raised or returned, it raises Cancelled."""
    global _held
    child, main = None, threading.current_thread() is threading.main_thread()  # where `leave` acts
    if main:
        _held = []
    try:
        try:
            with starting():
                child = Leader(argv, start_new_session=True, **options)
            _running.add(child)
        finally:  # a signal that landed while the leader started acts now that `leave` can end it
            if main:
                held, _held = _held, None
                if held:
                    leave(held[0], None)
        if cancelled:
            raise Cancelled
        yield child
    finally:
        if child is not None:
            _kill(child)
            with contextlib.suppress(subprocess.TimeoutExpired):
                child.wait(process.REAP_WAIT)
            for pipe in (child.stdin, child.stdout, child.stderr):
                if pipe:
                    pipe.close()
            _running.discard(child)
        if cancelled:  # a call `cancel` cut short may still time out or fail: no result either way
            raise Cancelled


class Leader(subprocess.Popen):
    """A group's leader (`group`), whose `communicate` returns once the leader has exited, never waiting for
    its output to close, which a process that left the group (a transport's `setsid` child) may hold as long
    as it lives (#134): an answered call returns its answer, and one `cancel` cut short returns within TICK.
    Each turn looks for the exit before anything else, then reads or writes for at most TICK seconds, and
    only then may its timeout end the try. Once the leader has exited, every byte it wrote is in its pipes (a
    writer cannot exit while its write waits), so it reads what each pipe holds then, all of it and no more,
    whatever the clock says: what comes later is another process's. If a pipe has not reached its end then,
    it SIGKILLs the leader's whole group, a member that closed the output too: its leader is not reaped yet,
    so its number is still its group's, never another's. As Popen's, a retried `communicate` loses no output;
    the output is bytes, or, in text mode, text in its pipe's encoding, its newlines as they are."""

    _said: dict | None = None  # each output pipe's reads so far, kept across a retried `communicate`
    _unfinished = False  # from a `communicate`'s start until it returns: `_kill` ends the group meanwhile

    def communicate(self, input: bytes | None = None, timeout: float | None = None) -> tuple:
        self._unfinished = True
        if self._said is None:
            self._said = {pipe: [] for pipe in (self.stdout, self.stderr) if pipe}
            self._input = memoryview(input or b"")
        deadline = None if timeout is None else time.monotonic() + timeout
        with selectors.DefaultSelector() as selector:
            for pipe in self._said:
                if not pipe.closed:
                    selector.register(pipe, selectors.EVENT_READ)
            if self.stdin and not self.stdin.closed:
                if self._input:
                    selector.register(self.stdin, selectors.EVENT_WRITE)
                else:
                    self.stdin.close()
            late = False
            while selector.get_map():
                exited = self.poll() is not None
                if exited:
                    for key in list(selector.get_map().values()):
                        if key.fileobj is self.stdin:  # nothing reads it now
                            selector.unregister(self.stdin)
                            self.stdin.close()
                            continue
                        self._said[key.fileobj].append(held(key.fd))
                    ready = selector.select(0)  # which pipe is at its end
                elif late:
                    raise subprocess.TimeoutExpired(self.args, timeout)
                else:
                    left = None if deadline is None else deadline - time.monotonic()
                    ready = selector.select(TICK if left is None else min(TICK, left))
                for key, _ in ready:
                    if key.fileobj is self.stdin:
                        try:
                            self._input = self._input[os.write(key.fd, self._input[: select.PIPE_BUF]) :]
                        except BrokenPipeError:  # it reads no more
                            self._input = self._input[:0]
                        if not self._input:
                            selector.unregister(self.stdin)
                            self.stdin.close()
                    elif read := os.read(key.fd, 32768):
                        self._said[key.fileobj].append(read)
                    else:
                        selector.unregister(key.fileobj)
                        key.fileobj.close()
                if exited:
                    break
                late = deadline is not None and time.monotonic() >= deadline
            if selector.get_map():  # the leader has exited, and another process holds its output
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(self.pid, signal.SIGKILL)
        self.wait(None if deadline is None else max(0, deadline - time.monotonic()))
        said = {pipe: b"".join(reads) for pipe, reads in self._said.items()}
        if self.text_mode:
            said = {pipe: read.decode(pipe.encoding, pipe.errors) for pipe, read in said.items()}
        self._unfinished = False
        return said.get(self.stdout), said.get(self.stderr)


def held(fd: int) -> bytes:
    """What the pipe `fd` holds now, all of it and no more: once its writer has exited, every byte that
    writer wrote, whatever the clock says (`Leader.communicate`, and the lane supervisor's tee, #330)."""
    waiting = int.from_bytes(fcntl.ioctl(fd, termios.FIONREAD, bytes(4)), sys.byteorder)
    reads = []
    while waiting > 0 and (read := os.read(fd, waiting)):
        reads.append(read)
        waiting -= len(read)
    return b"".join(reads)


def _kill(child: Leader) -> None:
    """SIGKILL the group `child` leads while its call has not finished: while it is not reaped (Popen records
    each reap it makes), or a `communicate` of it has not returned. Until it is reaped, the leader, a
    zombie too, holds its group's number for it, so the kill never reaches another group, and reaches every
    member however the leader ended. It never waits, so a signal handler that
    interrupted the main thread inside Popen's poll or wait never waits for the lock that thread holds."""
    if child.returncode is None or child._unfinished:
        with contextlib.suppress(ProcessLookupError, PermissionError):  # macOS: a group of zombies is EPERM
            os.killpg(child.pid, signal.SIGKILL)


def become(argv: list[str], environ: Mapping[str, str]) -> NoReturn:
    """Exec `argv` in steward's place, without the ignored signals CPython would hand on, as Popen does."""
    for number in (signal.SIGPIPE, signal.SIGXFSZ):
        signal.signal(number, signal.SIG_DFL)
    os.execvpe(argv[0], argv, environ)


def leave(number: int, frame: object) -> None:
    """`cli.main`'s handler for SIGINT, SIGTERM and SIGHUP: end every group in flight, then go on as without
    it, a Ctrl-C's KeyboardInterrupt or the signal's default action. One that lands while `group` starts a
    leader on the main thread is held until the leader is in its hands; never one while another thread starts
    one (a watcher's lease read, #663), as only the main thread may act on it."""
    if _held is not None:
        _held.append(number)
        return
    for child in list(_running):
        _kill(child)
    if number == signal.SIGINT:
        raise KeyboardInterrupt
    change_handler(number, signal.SIG_DFL)
    os.kill(os.getpid(), number)


@contextlib.contextmanager
def unstopped() -> Iterator[None]:
    """Hold a SIGINT, SIGTERM or SIGHUP back until the block is left; it acts then."""
    masked = signal.pthread_sigmask(signal.SIG_BLOCK, ())  # apart: the next raises for a stop before it
    try:
        signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT, signal.SIGTERM, signal.SIGHUP})
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, masked)


def change_handler(number: int, handler: signal.Handlers) -> None:
    """Ignore SIGINT, SIGTERM or SIGHUP, or give it its default action, though one may be on its way.
    `signal.signal` alone runs the handlers of the signals noted and only then changes: one noted between the
    two finds no handler to run, which Python says with a traceback. Held back, it meets the new one."""
    with unstopped():
        signal.signal(number, handler)


def cancel() -> None:
    """End every group in flight and make every block of `group` raise Cancelled, for a watcher that stops.
    Safe in a signal handler, which is where a watcher calls it."""
    global cancelled
    cancelled = True
    for child in list(_running):
        _kill(child)


def catch(handler: Callable[[int, object], None], *numbers: int) -> None:
    """Install `handler` for each signal of `numbers` the caller does not ignore: one ignored (nohup's
    SIGHUP, a background job's SIGINT) stays ignored."""
    for number in numbers:
        if signal.getsignal(number) != signal.SIG_IGN:
            signal.signal(number, handler)


_running: set[Leader] = set()  # the groups in flight, which `leave` and `cancel` end
STARTING = threading.Lock()  # held by each start of a group (`group`), and by `gitrun.bounded` throughout
_held: list[int] | None = None  # while `group` starts one on the main thread, the signals `leave` holds
cancelled = False
