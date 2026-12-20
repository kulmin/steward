"""What restarting onto an installed update shares (`restartwatch`, DESIGN §2): the lock that keeps a restart
and a lane start or retire apart (`held_off`), the record of the installed version each target was last tried
for (`TRIED`), the version an agent names and whether one is newer, the end of a process, and the events a
restart logs. `steward root` reads the installed version here too (`installed`).
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import signal
import subprocess
import time
from collections.abc import Iterator, Mapping
from pathlib import Path

from steward import cache, children, events, locks, log, process, safefiles, shapes, watch
from steward.refusals import Refused, parts

VERSION = re.compile(r"\d+(?:\.\d+)+")
TRIED = "restart.tried"  # in `local/monitors/`: the installed version each target was last tried for
HOLD = "restarting.lock"  # in `local/monitors/`: a lane start or retire holds it shared, a restart alone
HELD_WAIT = 300.0  # seconds a lane start or retire waits for a restart
ENDS = ((signal.SIGTERM, 30.0), (signal.SIGKILL, 10.0))  # how a session or the app ends, and each one's wait


@contextlib.contextmanager
def held_off(root: Path) -> Iterator[None]:
    """Where the coordinator starts or retires a lane, which a restart would break: no restart begins
    meanwhile, and one under way is waited for, HELD_WAIT at most. A lane's own command holds nothing, as a
    Codex lane's sandbox cannot open the lock: its report waits for Orca instead (`orca.GAP`)."""
    with _hold(root, timeout=HELD_WAIT, shared=True) as free:
        if not free:
            raise Refused(f"steward still restarts Orca or the coordinator after {HELD_WAIT:g} s: try again")
        yield


@contextlib.contextmanager
def holding(roots: list[Path]) -> Iterator[bool]:
    """Whether this process holds the restart lock of each of `roots`, none of which a lane start or retire
    holds then; at once."""
    with contextlib.ExitStack() as stack:
        yield all(stack.enter_context(_hold(root, timeout=0)) for root in roots)


def _hold(root: Path, **how) -> contextlib.AbstractContextManager[int]:
    cause = "steward cannot take the lock a restart takes, so it cannot tell whether one runs"
    return locks.locked(cache.monitors_dir(root) / HOLD, top=safefiles.local_dir(root), cause=cause, **how)


def tried(root: Path) -> dict:
    path = cache.monitors_dir(root) / TRIED
    return shapes.stored(path, {"session": str, "orca": str}, top=safefiles.local_dir(root)) or {}


def record_tried(root: Path, target: str, version: str) -> None:
    """Record that `target` is tried for `version`, before anything is ended, so it is never tried again."""
    text = json.dumps({**tried(root), target: version})
    safefiles.replace(cache.monitors_dir(root) / TRIED, text, top=safefiles.local_dir(root))


def newer(installed: str | None, running: str | None) -> bool:
    if not (installed and running and VERSION.fullmatch(installed) and VERSION.fullmatch(running)):
        return False
    return tuple(map(int, installed.split("."))) > tuple(map(int, running.split(".")))


def installed(agent: str, environ: Mapping[str, str]) -> str | None:
    """The version `<agent> --version` names, as the next start runs it, or None when it names none. It reads
    nothing of the terminal `steward root` runs in."""
    pipes = {"stdin": subprocess.DEVNULL, "stdout": subprocess.PIPE}
    try:
        with children.group([agent, "--version"], env=dict(environ), **pipes) as child:
            said = child.communicate(timeout=30)[0].decode(errors="replace")
    except (OSError, subprocess.TimeoutExpired):
        return None
    return (found := VERSION.search(said)) and found[0]


def end(processes: list[tuple[int, str | None]]) -> list[int]:
    """Ask each process to end, then kill each that has not; those that still run, by PID, one steward may
    not signal too. A process whose start time is no longer the one given ended already, and is never
    signalled."""
    left = processes
    for number, wait in ENDS:
        for pid, started in left:
            if process.alive(pid, started):
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.kill(pid, number)
        deadline = time.monotonic() + wait
        while (left := [each for each in left if process.alive(*each)]) and time.monotonic() < deadline:
            time.sleep(0.1)
        if not left:
            return []
    return [pid for pid, _ in left]


# What steward says of it.


def failed(root: Path, environ: Mapping[str, str], what: str, said: str, error: Exception) -> None:
    text = log.fitted(f"{said}; steward tries again only for a newer version. The cause: ", *parts(error))
    log_event(root, environ, "restart.failed", f"restart:{what}", text)


def log_event(
    root: Path, environ: Mapping[str, str], kind: str, subject: str, text: str, *versions: str | None
) -> None:
    data = {"text": text, **dict(zip(("from", "to"), versions, strict=False))}
    try:
        events.append(root, kind, actor="monitor:restart", subject=subject, data=data, environ=environ)
    except watch.ERRORS as error:
        watch.say(subject, error, "restart")
