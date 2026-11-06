"""`steward watch checks <group>`: the project's own health checks, which project.toml declares (DESIGN §2).

Each check of the group starts once its interval has passed since its last start, and every tick looks at
each run without waiting on any, so a slow or hung check never delays another. A run writes its output to a
file of its own, never to the runner, so nothing the runner does between two looks delays it or changes its
outcome. A run is bounded by its timeout, after which its whole process group is killed. It fails on any exit
but 0, or the timeout, and the first line of its output is its summary: `ALERT <check> <summary>` when it goes
from ok, or never run, to failing, `CLEAR <check>` when it recovers, each a `monitor:checks` event. What a
check last was is read from those events, so a restart writes no transition twice.
"""

from __future__ import annotations

import contextlib
import os
import resource
import signal
import sqlite3
import subprocess
import tempfile
import time
import zoneinfo
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import IO

from steward import cache, config, events, lanecmd, log, plain, process, watch
from steward.dispatch import Refusal, Written

OUTPUT_BYTES = 4 * 2**20  # the largest file a run may write (RLIMIT_FSIZE), its output's file among them
SUMMARY_BYTES = 4096  # of a run's output steward reads, for its first line
TAGS = {"check.alert": "ALERT", "check.clear": "CLEAR"}  # the kind of each event the runner writes → its tag


def _bounded() -> None:
    """In a run's process before it executes the check: no file of it grows past OUTPUT_BYTES, and a write
    past that fails (EFBIG), as on a full disk, for the check to handle, instead of killing it (SIGXFSZ)."""
    resource.setrlimit(resource.RLIMIT_FSIZE, (OUTPUT_BYTES, OUTPUT_BYTES))
    signal.signal(signal.SIGXFSZ, signal.SIG_IGN)


@dataclass
class _Run:
    check: config.Check
    stack: contextlib.ExitStack  # holds its output's file and its process group, which closing kills whole
    output: IO[bytes]  # unnamed, in `local/`, bounded by `_bounded`: gone once the stack and the group close
    child: process.Leader
    began: float  # monotonic

    def summary(self) -> str:
        """The first line of the run's output that is not blank, or "". No bound cuts a secret: what steward
        read is scrubbed before the line is taken from it, and when the output goes on past it, the line that
        bound cut is not read at all. When what is read holds a secret anywhere, the summary is all of it,
        which `plain.fitted` then withholds whole."""
        read = os.pread(self.output.fileno(), SUMMARY_BYTES, 0)
        lines = read.decode(errors="replace").splitlines(keepends=True)
        if os.fstat(self.output.fileno()).st_size > len(read):
            del lines[-1:]  # the line the bound cut
        text = "".join(lines)
        line = next(filter(None, map(str.strip, lines)), "")
        return text if log.unrecordable(text) else line


class Runs:
    """What the runner of a group keeps from one tick to the next: each check's run in flight, the outcome
    of each run that ended until its transition is written, and when each check is due to start again.
    Closed as the watcher ends, which kills every run in flight and writes every outcome kept."""

    def __init__(self, root: Path, group: str, environ: dict[str, str]):
        if not any(check.group == group for check in config.load(root).checks):
            raise Refusal("project.toml declares no check in the group ", Written(group))
        self.root, self.group, self.environ = root, group, environ
        self.started: dict[str, _Run] = {}
        self.ended: dict[str, tuple[config.Check, tuple | None]] = {}  # each one's check and what it `said`
        self.due: dict[str, float] = {}  # monotonic

    def end(self, name: str, code: int | None, judged: bool = True) -> None:
        """End the run of `name`, whose leader exited with `code`, or which is past its timeout (None): kill
        what is left of its group and keep its outcome until its transition is written, unless it is not
        `judged`, as one the runner's end kills. A run the runner's stop (`process.cancel`) killed is never
        judged either, while one that had exited by then still is, by its code."""
        run = self.started.pop(name)
        with contextlib.suppress(ProcessLookupError, PermissionError):  # its number is its group's while
            os.killpg(run.child.pid, signal.SIGKILL)  # the group lives, its leader reaped or not
        line = run.summary()
        with contextlib.suppress(process.Cancelled):  # a stop's: the watcher ends after this tick
            run.stack.close()  # its leader reaped, its output's file removed
        if not judged or (process.cancelled and code in (None, -signal.SIGKILL)):
            return
        if code is None:
            said = (f"timed out after {run.check.timeout} s", *((": ", Written(line)) if line else ()))
        elif code:
            said = (Written(line),) if line else (f"exited with status {code}",)
        else:
            said = None
        self.ended[name] = (run.check, said)

    def write(self) -> None:
        """Write the transition of each outcome kept, in turn; a busy cache leaves it and the rest kept."""
        for name, (check, said) in list(self.ended.items()):
            _judge(self.root, self.environ, self.group, check, said)
            del self.ended[name]

    def close(self) -> None:
        """At the watcher's end: what a busy cache leaves unwritten then is named on stderr."""
        for name, run in list(self.started.items()):
            code = run.child.poll()
            self.end(name, code, judged=code is not None)
        try:
            self.write()
        except cache.Busy as error:
            watch.say(", ".join(self.ended), error, f"checks {self.group}")


def _tick(root: Path, environ: dict[str, str], interval: float, runs: Runs) -> None:
    """Take the outcome of each run that exited or passed its timeout and write each outcome's transition,
    then start each check of the group that is due. A run that exited is judged by its exit status however
    late the runner looks, as nothing the runner does reaches it. The outcomes are written before
    project.toml is read, so one the owner leaves invalid stops none, and one a busy cache stops waits in
    `runs`, as does every check's next start."""
    for name, run in list(runs.started.items()):
        code = run.child.poll()
        if code is not None or time.monotonic() - run.began >= run.check.timeout:
            runs.end(name, code)
    runs.write()
    for check in config.load(root).checks:
        if check.group != runs.group or check.name in runs.started:
            continue
        if time.monotonic() < runs.due.get(check.name, 0):
            continue
        runs.due[check.name] = time.monotonic() + check.interval
        stack = contextlib.ExitStack()
        output = stack.enter_context(tempfile.TemporaryFile(dir=events.local_dir(root)))  # noqa: SIM115
        try:
            child = stack.enter_context(
                process.group(  # its own group, which closing the stack kills whole
                    list(check.command),
                    cwd=root,
                    env=environ,
                    stdin=subprocess.DEVNULL,
                    stdout=output,
                    stderr=subprocess.STDOUT,
                    preexec_fn=_bounded,
                )
            )
        except (OSError, ValueError) as error:  # no such program, or a NUL byte in its argv
            stack.close()
            runs.ended[check.name] = (check, ("cannot run: ", Written(str(error))))
            continue
        runs.started[check.name] = _Run(check, stack, output, child, time.monotonic())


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
    lambda root, group, environ: closing(Runs(root, group, environ)),
    interval=1.0,
    grouped=True,
)
