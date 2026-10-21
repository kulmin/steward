"""Process identity (DESIGN §2): a PID counts as a lane's process only while its start time still matches.

A PID is reused once its process ends, so steward records the start time beside it and checks both before
every liveness check and every signal; a reused PID is treated as gone and never signalled. Before a signal it
also checks the command line, so even a PID and start time that match are signalled only while they still run
what steward started.

A process group steward starts for a call of its own (`group`) never outlives that call.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import time
from collections.abc import Iterator

REAP_WAIT = 2.0  # seconds a killed group's leader may take to be reaped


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
        if fields[0] == b"Z":  # field 3, state: a zombie has ended, only its parent has not reaped it
            return None
        return fields[19].decode()  # field 22, starttime: clock ticks after boot
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout
    if not state.strip() or state.strip().startswith("Z"):
        return None
    result = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True)
    return result.stdout.strip() or None


def command(pid: int) -> str | None:
    """The process's command line, its arguments joined by spaces, or None when no such process exists."""
    if sys.platform.startswith("linux"):
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as file:
                return file.read().replace(b"\0", b" ").decode(errors="replace").strip()
        except OSError:
            return None
    result = subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True)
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
    lacks any of `runs`. A leader that is gone while its group still has members (an agent orphaned by a
    killed supervisor) is still stopped: a PID is never reused while a process group of that number exists,
    so the group can only be the recorded one's.
    """
    if not pid or not started:
        return False
    if not alive(pid, started) and (start_time(pid) is not None or not _group_exists(pid)):
        return False  # the PID is another process's now, or nothing of the group is left
    if alive(pid, started) and not all(part in (command(pid) or "") for part in runs):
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


@contextlib.contextmanager
def group(argv: list[str], **options) -> Iterator[subprocess.Popen]:
    """Run `argv` (with Popen's `options`) as the leader of a process group of its own for the block. However
    the block is left (an exception, a signal `leave` makes one, `cancel`), a leader that is not reaped is
    killed with its whole group, and reaped within `REAP_WAIT` seconds: never by draining its pipes, which a
    process that left the group (a transport's `setsid` child) may hold open for as long as it lives. Once
    the leader has ended by itself, what is left of its group is a daemon it meant to leave (git's
    credential cache), which is never signalled. A signal `leave` takes while the leader starts ends steward
    once the leader is in this block's hands."""
    global _held
    child, _held = None, []
    try:
        try:
            child = subprocess.Popen(argv, start_new_session=True, **options)
            _running.add(child)
        finally:
            held, _held = _held, None
            if held:
                leave(held[0], None)
        if cancelled:  # cancelled before this process was in `_running`
            _kill(child)
        yield child
    finally:
        if child is not None:
            _kill(child)
            for pipe in (child.stdin, child.stdout, child.stderr):
                if pipe:
                    pipe.close()
            with contextlib.suppress(subprocess.TimeoutExpired):
                child.wait(REAP_WAIT)
            _running.discard(child)


def _kill(child: subprocess.Popen) -> None:
    """SIGKILL the group `child` leads unless `child` is reaped, which only the OS knows for sure: Popen
    records a reap after it, and a signal may come between."""
    try:
        os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
    except ChildProcessError:  # reaped: its group is gone, or a daemon it meant to leave
        return
    os.killpg(child.pid, signal.SIGKILL)


def leave(number: int, frame: object) -> None:
    """`cli.main`'s handler for SIGINT, SIGTERM and SIGHUP: steward leaves by an exception, Ctrl-C's
    KeyboardInterrupt or a SystemExit, so every `finally` runs; while `group` starts a process, once it can.
    """
    if _held is not None:
        _held.append(number)
    elif number == signal.SIGINT:
        raise KeyboardInterrupt
    else:
        sys.exit(128 + number)


def cancel() -> None:
    """End every group in flight and fail every later one at once, for a process that stops. Safe in a signal
    handler, which is where a watcher calls it: its own session keeps each group from Ctrl-C."""
    global cancelled
    cancelled = True
    for child in list(_running):
        _kill(child)


_running: set[subprocess.Popen] = set()  # the groups in flight, which `cancel` ends
_held: list[int] | None = None  # while `group` starts a process, the signals `leave` holds until it can act
cancelled = False
