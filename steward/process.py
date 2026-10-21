"""Process identity (DESIGN §2): a PID counts as a lane's process only while its start time still matches.

A PID is reused once its process ends, so steward records the start time beside it and checks both before
every liveness check and every signal; a reused PID is treated as gone and never signalled. Before a signal it
also checks the command line, so even a PID and start time that match are signalled only while they still run
what steward started.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import time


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
