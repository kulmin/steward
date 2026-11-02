"""Process identity (DESIGN §2): a PID counts as a lane's process only while its start time still matches.

A PID is reused once its process ends, so steward records the start time beside it and checks both before
every liveness check and every signal; a reused PID is treated as gone and never signalled. Before a signal it
also checks the command line, so even a PID and start time that match are signalled only while they still run
what steward started, or no program at all, as a leader in its exit window.

Each child steward waits on that may block (a git on a repository, an Orca CLI call, a tmux call, an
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
import time
from collections.abc import Callable, Iterator


def start_time(pid: int) -> str | None:
    """The process's start time as the OS reports it, or None when no such process exists."""
    if pid <= 0:
        return None
    if sys.platform.startswith("linux"):
        try:
            with open(f"/proc/{pid}/stat", "rb") as file:
                stat = file.read()
        except OSError:
            return None
        # The command name in field 2 may hold spaces and parentheses; the fields after its last `)` do not.
        fields = stat[stat.rfind(b")") + 2 :].split()
        if fields[0] in (b"Z", b"X"):  # field 3, state: ended, not reaped yet (Z) or being reaped (X)
            return None
        return fields[19].decode()  # field 22, starttime: clock ticks after boot
    # ps's output decoded with replacements, as a `/proc` read is: under a locale that is not UTF-8, its
    # lstart's month names may not be, and a command line may be any bytes.
    ps = {"capture_output": True, "text": True, "errors": "replace"}
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], **ps).stdout
    if not state.strip() or state.strip().startswith("Z"):
        return None
    result = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], **ps)
    return result.stdout.strip() or None


def command(pid: int) -> str | None:
    """The process's command line, its arguments joined by spaces, or None when no such process exists."""
    if sys.platform.startswith("linux"):
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as file:
                return file.read().replace(b"\0", b" ").decode(errors="replace").strip()
        except OSError:
            return None
    result = subprocess.run(
        ["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True, errors="replace"
    )
    return result.stdout.strip() or None


def alive(pid: int | None, started: str | None) -> bool:
    """Whether the process recorded as (`pid`, `started`) still runs: same PID and same start time."""
    return bool(pid and started) and start_time(pid) == started


def stop_group(
    pid: int | None, started: str | None, grace: float = 5.0, *, runs: tuple[str, ...] = ()
) -> bool:
    """End the process group the recorded process leads: SIGTERM, then, once the leader has ended or
    `grace` seconds passed, SIGKILL for whatever is left of the group.

    Never signals a PID whose start time differs from the recorded one, nor a live leader whose command line
    lacks any of `runs`. One whose command line reads empty runs no program: it is in its exit window, its
    memory released before it is a zombie (#337), so its group is still the recorded one's. A leader that is
    gone while its group still has members (an agent orphaned by a killed supervisor, a child the agent left),
    or that had ended before its start time was recorded, is still stopped: a PID is never reused while a
    process group of that number exists, so the group can only be the recorded one's. Raises
    PermissionError when the group holds only processes steward may not signal.
    """
    if not pid:
        return False
    if not alive(pid, started) and (start_time(pid) is not None or not _group_exists(pid)):
        return False  # the PID is another process's now, or nothing of the group is left
    if alive(pid, started) and (shown := command(pid)) and not all(part in shown for part in runs):
        return False  # not what steward started there
    try:
        os.killpg(pid, signal.SIGTERM)
    except ProcessLookupError:
        return False
    deadline = time.monotonic() + grace
    while alive(pid, started) and time.monotonic() < deadline:
        time.sleep(0.05)
    with contextlib.suppress(ProcessLookupError):
        os.killpg(pid, signal.SIGKILL)
    return True


def _group_exists(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


REAP_WAIT = 2.0  # seconds steward waits for a killed group's leader to be reaped
TICK = 0.05  # seconds at most between `Leader.communicate`'s looks for its leader's exit


class Cancelled(BaseException):
    """What a group did after `cancel` is no result, so nothing records it: a BaseException, as
    KeyboardInterrupt is, so no handler of a failed call takes it for one."""


@contextlib.contextmanager
def group(argv: list[str], **options) -> Iterator[subprocess.Popen]:
    """Run `argv` (with Popen's `options`) as the leader of a session and process group of its own for the
    block. However the block is left (its end, an exception, a signal `leave` takes, `cancel`), the group of a
    call that never finished (a leader the block has not reaped, or one whose `communicate` has not
    returned) is SIGKILLed whole and its leader then reaped within REAP_WAIT seconds, never by draining its
    pipes, which a process that left the group (a transport's `setsid` child) may hold open as long as it
    lives; `leave` and `cancel` kill it at once, and the block's end reaps it. The group of a call that
    finished is not signalled here: `Leader.communicate` has killed it whole if anything still held the
    call's output, or else left it alone (git's credential cache, a daemon that closed that output). After
    `cancel`, whatever the block raised or returned, it raises Cancelled."""
    global _held
    child, _held = None, []
    try:
        try:
            child = Leader(argv, start_new_session=True, **options)
            _running.add(child)
        finally:  # a signal that landed while the leader started acts now that `leave` can end it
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
                child.wait(REAP_WAIT)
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
    it SIGKILLs the leader's whole group, a member that closed the output too, as `stop_group` kills a group
    whose leader is gone: a PID is never reused while a group of that number exists. As Popen's, a retried
    `communicate` loses no output; the output is bytes, or, in text mode, text in its pipe's encoding, its
    newlines as they are."""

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


def leave(number: int, frame: object) -> None:
    """`cli.main`'s handler for SIGINT, SIGTERM and SIGHUP: end every group in flight, then go on as without
    it, a Ctrl-C's KeyboardInterrupt or the signal's default action. One that lands while `group` starts a
    leader is held until the leader is in its hands."""
    if _held is not None:
        _held.append(number)
        return
    for child in list(_running):
        _kill(child)
    if number == signal.SIGINT:
        raise KeyboardInterrupt
    signal.signal(number, signal.SIG_DFL)
    os.kill(os.getpid(), number)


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
_held: list[int] | None = None  # while `group` starts a leader, the signals `leave` holds until it can act
cancelled = False
