"""`steward watch checks <group>`: the project's own health checks, which project.toml declares (DESIGN §2).

Each check of the group starts once its interval has passed since its last start, and every tick looks at
each run without waiting on any, so a slow or hung check never delays another. A run is bounded by its
timeout, after which its whole process group is killed. It fails on any exit but 0, or the timeout, and the
first line of its output is its summary: `ALERT <check> <summary>` when it goes from ok, or never run, to
failing, `CLEAR <check>` when it recovers, each a `monitor:checks` event. What a check last was is read from
those events, so a restart writes no transition twice.
"""

from __future__ import annotations

import contextlib
import os
import select
import signal
import sqlite3
import subprocess
import time
import zoneinfo
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path

from steward import cache, config, events, lanecmd, log, plain, process, watch
from steward.dispatch import Refusal, Written

SUMMARY_BYTES = 4096  # of a run's output steward keeps, for its first line; it reads the rest and drops it
KINDS = ("check.alert", "check.clear")


@dataclass
class _Run:
    check: config.Check
    stack: contextlib.ExitStack  # holds its process group (`process.group`), which closing kills whole
    child: process.Leader
    began: float  # monotonic
    kept: bytearray = field(default_factory=bytearray)

    def read(self) -> None:
        """Take what the run's output holds now, keeping no more than SUMMARY_BYTES of it in all."""
        said = process.held(self.child.stdout.fileno())
        self.kept += said[: SUMMARY_BYTES - len(self.kept)]


class Runs:
    """What the runner of a group keeps from one tick to the next: each check's run in flight and when each
    is due to start again. Closed as the watcher ends, which kills every run in flight."""

    def __init__(self, root: Path, group: str):
        if not any(check.group == group for check in config.load(root).checks):
            raise Refusal("project.toml declares no check in the group ", Written(group))
        self.group = group
        self.started: dict[str, _Run] = {}
        self.due: dict[str, float] = {}  # monotonic

    def close(self) -> None:
        for run in self.started.values():
            run.stack.close()
        self.started.clear()


def _tick(root: Path, environ: dict[str, str], interval: float, runs: Runs) -> None:
    """Judge each run that ended or passed its timeout, then start each check of the group that is due. The
    runs in flight are judged before project.toml is read, so one the owner leaves invalid stops none."""
    for name, run in list(runs.started.items()):
        run.read()
        code = run.child.poll()
        if code is None and time.monotonic() - run.began < run.check.timeout:
            continue
        if code is not None:  # every byte the leader wrote is in the pipe now
            run.read()
            if not _ended(run.child.stdout.fileno()):  # a process it left behind holds the output
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(run.child.pid, signal.SIGKILL)
        run.stack.close()  # a run past its timeout: its whole group killed, its leader reaped
        del runs.started[name]
        line = next(filter(None, map(str.strip, run.kept.decode(errors="replace").splitlines())), "")
        if code is None:
            said = (f"timed out after {run.check.timeout} s", *((": ", Written(line)) if line else ()))
        elif code:
            said = (Written(line),) if line else (f"exited with status {code}",)
        else:
            said = None
        _judge(root, environ, runs.group, run.check, said)
    for check in config.load(root).checks:
        if check.group != runs.group or check.name in runs.started:
            continue
        if time.monotonic() < runs.due.get(check.name, 0):
            continue
        runs.due[check.name] = time.monotonic() + check.interval
        stack = contextlib.ExitStack()
        try:
            stack.enter_context(contextlib.suppress(process.Cancelled))  # a stop's: the watcher ends anyway
            child = stack.enter_context(
                process.group(  # its own group, which closing the stack kills whole
                    list(check.command),
                    cwd=root,
                    env=environ,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                )
            )
        except (OSError, ValueError) as error:  # no such program, or a NUL byte in its argv
            stack.close()
            _judge(root, environ, runs.group, check, ("cannot run: ", Written(str(error))))
            continue
        runs.started[check.name] = _Run(check, stack, child, time.monotonic())


def _ended(fd: int) -> bool:
    """Whether the pipe `fd`, which holds nothing now, is at its end: no process holds it open any more."""
    readable, _, _ = select.select([fd], [], [], 0)
    return bool(readable) and not os.read(fd, 1)


def _judge(root: Path, environ: dict[str, str], group: str, check: config.Check, said: tuple | None) -> None:
    """Write the transition a run of `check` makes, failing for what it `said` or ok for None, against what
    the events say it last was: ALERT once as it starts failing, CLEAR once as it recovers. A failure is
    the check's alone, said on stderr, and the next run judges it again."""
    try:
        with closing(cache.refresh(root)) as connection:
            was_failing = check.name in failing(connection)
        if (said is None) != was_failing:  # no transition
            return
        data = {"check": check.name, "group": group}
        if said is not None:
            data["text"] = plain.fitted(*said)  # with no secret, and cut to fit with no blob
        kind = "check.clear" if said is None else "check.alert"
        events.append(
            root, kind, actor="monitor:checks", subject=f"check:{check.name}", data=data, environ=environ
        )
    except cache.Busy:
        raise  # the cache's, not the check's: every other one would wait for it too
    except Exception as error:
        watch.say(check.name, error, f"checks {group}")


def failing(connection: sqlite3.Connection) -> dict[str, sqlite3.Row]:
    """Each check failing now, by name, with the ALERT event that said so: its last transition, in the log's
    order."""
    rows = connection.execute(
        f"SELECT subject, kind, ts, text FROM events WHERE actor = 'monitor:checks'"
        f" AND kind IN ({','.join('?' * len(KINDS))}) ORDER BY hlc, host, id",
        KINDS,
    )
    found: dict[str, sqlite3.Row] = {}
    for row in rows:
        name = (row["subject"] or "").removeprefix("check:")
        if row["kind"] == "check.alert":
            found[name] = row
        else:
            found.pop(name, None)
    return found


def view(root: Path, connection: sqlite3.Connection, zone: zoneinfo.ZoneInfo) -> list[str]:
    """`steward now`'s checks that project.toml declares and that fail now, each with its summary and since
    when, from the events alone: no runner need run. A summary shows no secret (`lanecmd.recordable`)."""
    declared = {check.name for check in config.load(root).checks}
    return [
        lanecmd.recordable(f"{name}  since {log.local(row['ts'], zone)}: ", Written(row["text"] or ""))
        for name, row in sorted(failing(connection).items())
        if name in declared
    ]


watch.WATCHERS["checks"] = watch.Watcher(
    "ALERT once when a check of the group project.toml declares starts failing, CLEAR once when it recovers; "
    "each check runs on its own interval",
    {"check.alert": "ALERT", "check.clear": "CLEAR"},
    _tick,
    lambda root, group: closing(Runs(root, group)),
    interval=1.0,
    grouped=True,
)
