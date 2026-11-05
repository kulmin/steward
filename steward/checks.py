"""`steward watch checks <group>`: the project's own health checks, which project.toml declares (DESIGN §2).

Each check of the group starts once its interval has passed since its last start, and every tick looks at
each run without waiting on any, so a slow or hung check never delays another, then reads every run's output
for the rest of the tick. A run is bounded by its timeout, after which its whole process group is killed.
It fails on any exit but 0, or the timeout, and the first line of its output is its summary:
`ALERT <check> <summary>` when it goes from ok, or never run, to failing, `CLEAR <check>` when it recovers,
each a `monitor:checks` event. What a check last was is read from those events, so a restart writes no
transition twice.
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
TAGS = {"check.alert": "ALERT", "check.clear": "CLEAR"}  # the kind of each event the runner writes → its tag


@dataclass
class _Run:
    check: config.Check
    stack: contextlib.ExitStack  # holds its process group (`process.group`), which closing kills whole
    child: process.Leader
    began: float  # monotonic
    kept: bytearray = field(default_factory=bytearray)
    size: int = 0  # bytes of its output read in all, of which it keeps the first SUMMARY_BYTES

    def keep(self, said: bytes) -> bytes:
        """Keep what of `said`, the output read next, fits SUMMARY_BYTES in all, and return all of it."""
        self.kept += said[: SUMMARY_BYTES - len(self.kept)]
        self.size += len(said)
        return said

    def summary(self) -> str:
        """The first line of the run's output that is not blank, or "". No bound cuts a secret: what steward
        kept is scrubbed before the line is taken from it, and when steward dropped the rest, the line that
        bound cut is not read at all. When what is read holds a secret anywhere, the summary is all of it,
        which `plain.fitted` then withholds whole."""
        text = self.kept.decode(errors="replace")
        if self.size > len(self.kept):
            text = text[: text.rfind("\n") + 1]
        line = next(filter(None, map(str.strip, text.splitlines())), "")
        return text if log.unrecordable(text) else line


class Runs:
    """What the runner of a group keeps from one tick to the next: each check's run in flight, the outcome
    of each run that ended until its transition is written, and when each check is due to start again.
    Closed as the watcher ends, which kills every run in flight."""

    def __init__(self, root: Path, group: str):
        if not any(check.group == group for check in config.load(root).checks):
            raise Refusal("project.toml declares no check in the group ", Written(group))
        self.group = group
        self.started: dict[str, _Run] = {}
        self.ended: dict[str, tuple[config.Check, tuple | None]] = {}  # each one's check and what it `said`
        self.due: dict[str, float] = {}  # monotonic

    def drain(self, end: float) -> None:
        """Read what each run in flight says until `end` (monotonic), or until no output is open any more,
        keeping each run's first SUMMARY_BYTES and dropping the rest, so no check waits on a full pipe and
        none holds more memory than that. A stop (`process.cancel`) ends it at once, with Cancelled."""
        reading = {run.child.stdout.fileno(): run for run in self.started.values()}
        while reading and (left := end - time.monotonic()) > 0:
            readable, _, _ = select.select(list(reading), [], [], min(0.1, left))
            if process.cancelled:
                raise process.Cancelled
            for fd in readable:
                if not reading[fd].keep(os.read(fd, 65536)):  # at its end
                    del reading[fd]

    def close(self) -> None:
        for run in self.started.values():
            with contextlib.suppress(process.Cancelled):  # a stop's: the watcher ends anyway
                run.stack.close()
        self.started.clear()


def _tick(root: Path, environ: dict[str, str], interval: float, runs: Runs) -> None:
    """Take the outcome of each run that ended or passed its timeout and write each outcome's transition,
    then start each check of the group that is due, then read the output of the runs in flight until the
    interval ends. The outcomes are written before project.toml is read, so one the owner leaves invalid
    stops none, and one a busy cache stops waits in `runs` for the next tick. The output is read however the
    tick ended, so no check waits on it. A run a stop (`process.cancel`) killed is never judged: closing its
    group raises Cancelled, which ends the tick."""
    end = time.monotonic() + interval
    try:
        for name, run in list(runs.started.items()):
            code = run.child.poll()
            if code is None and time.monotonic() - run.began < run.check.timeout:
                continue
            if code is not None:  # every byte the leader wrote is in the pipe now
                run.keep(process.held(run.child.stdout.fileno()))
                if not _ended(run.child.stdout.fileno()):  # a process it left behind holds the output
                    with contextlib.suppress(ProcessLookupError, PermissionError):
                        os.killpg(run.child.pid, signal.SIGKILL)
            del runs.started[name]
            run.stack.close()  # a run past its timeout: its whole group killed, its leader reaped
            line = run.summary()
            if code is None:
                said = (f"timed out after {run.check.timeout} s", *((": ", Written(line)) if line else ()))
            elif code:
                said = (Written(line),) if line else (f"exited with status {code}",)
            else:
                said = None
            runs.ended[name] = (run.check, said)
        for name, (check, said) in list(runs.ended.items()):
            _judge(root, environ, runs.group, check, said)
            del runs.ended[name]
        for check in config.load(root).checks:
            if check.group != runs.group or check.name in runs.started or check.name in runs.ended:
                continue
            if time.monotonic() < runs.due.get(check.name, 0):
                continue
            runs.due[check.name] = time.monotonic() + check.interval
            stack = contextlib.ExitStack()
            try:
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
                runs.ended[check.name] = (check, ("cannot run: ", Written(str(error))))
                continue
            runs.started[check.name] = _Run(check, stack, child, time.monotonic())
    finally:
        runs.drain(end)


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
        f" AND kind IN ({','.join('?' * len(TAGS))}) ORDER BY hlc, host, id",
        list(TAGS),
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
    TAGS,
    _tick,
    lambda root, group: closing(Runs(root, group)),
    interval=1.0,
    grouped=True,
)
