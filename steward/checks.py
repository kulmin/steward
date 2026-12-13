"""`steward watch checks <group>`: the project's own health checks, which project.toml declares (DESIGN §2).

Each check of the group starts once its interval has passed since its last start, and every tick looks at
each run without waiting on any, so a slow or hung check never delays another. A reader of each run's own
reads its output for as long as the run lasts, so nothing the runner does between two looks delays a run or
changes its outcome. A run is bounded by its timeout, after which its whole process group is killed. It
fails on any exit but 0, or the timeout, and the first line of its output is its summary:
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
import threading
import time
import zoneinfo
from contextlib import closing
from pathlib import Path
from typing import IO, NamedTuple

from steward import cache, config, events, log, plain, process, watch
from steward.dispatch import Refusal, Written

SUMMARY_BYTES = 4096  # of a run's output its reader keeps, for its first line; it drops the rest
TAGS = {"check.alert": "ALERT", "check.clear": "CLEAR"}  # the kind of each event the runner writes → its tag


class _Reader(threading.Thread):
    """Reads a run's output, its stdout and stderr's one pipe, from its start to its end, whatever the runner
    is doing meanwhile (a wait on the cache's lock, a long tick), so no check ever waits on a full pipe. It
    keeps the first SUMMARY_BYTES and drops the rest, and it never touches the cache."""

    def __init__(self, pipe: IO[bytes]):
        super().__init__(daemon=True)
        self.fd = pipe.fileno()
        self.kept = bytearray()
        self.more = False  # whether the output went on past what it kept
        self.ended = threading.Event()  # the run's leader has exited or was killed

    def keep(self, said: bytes) -> bytes:
        room = SUMMARY_BYTES - len(self.kept)
        self.kept += said[:room]
        self.more = self.more or len(said) > room
        return said

    def run(self) -> None:
        poll = select.poll()  # no descriptor of its own, so it runs out of none
        poll.register(self.fd, select.POLLIN)
        while not self.ended.is_set():
            if poll.poll(process.TICK * 1000) and not self.keep(os.read(self.fd, 65536)):
                return  # at its end
        self.keep(process.held(self.fd))  # what is left of the leader's output: the pipe holds all of it now

    def summary(self) -> str:
        """Once the run's leader has exited or was killed: the first line of its output that is not blank, or
        "". No bound cuts a secret: what was kept is scrubbed before the line is taken from it, and when the
        output went on past it, a last line the bound cut short of its line break is not read at all. When
        what is kept holds a secret anywhere, the summary is all of it, which `plain.fitted` withholds."""
        self.ended.set()
        self.join()
        lines = self.kept.decode(errors="replace").splitlines(keepends=True)
        if self.more and lines and lines[-1].splitlines() == lines[-1:]:
            del lines[-1]  # the line the bound cut: no line break ends it
        text = "".join(lines)
        line = next(filter(None, map(str.strip, lines)), "")
        return text if log.unrecordable(text) else line


class _Run(NamedTuple):
    check: config.Check
    stack: contextlib.ExitStack  # holds its process group, which closing kills whole, its leader reaped
    child: process.Leader
    reader: _Reader
    began: float  # monotonic


class Runs:
    """What the runner of a group keeps from one tick to the next: each check's run in flight, the outcome
    of each run that ended until its transition is written, and when each check is due to start again.
    Closed as the watcher ends, which kills every run in flight and writes every outcome kept."""

    def __init__(self, root: Path, group: str, environ: dict[str, str]):
        # One gone over to the tool's new code ran before, so it runs on, whatever project.toml holds by now
        if not ("watcher" in watch.KEPT or any(each.group == group for each in config.load(root).checks)):
            raise Refusal("project.toml declares no check in the group ", Written(group))
        self.root, self.group, self.environ = root, group, environ
        self.started: dict[str, _Run] = {}
        self.ended: dict[str, tuple[config.Check, tuple | None]] = {}  # each one's check and what it `said`
        self.due: dict[str, float] = watch.KEPT.setdefault("due", {})  # monotonic
        self.leaving = False  # for the tool's new code, so no run starts (`rests`)

    def rests(self, leaving: bool) -> bool:
        """Whether no run is in flight, nor an outcome unwritten: the tool's new code waits for both, and each
        run ends by its own timeout at the latest; a check due meanwhile starts there."""
        self.leaving = leaving
        return not (self.started or self.ended)

    def end(self, name: str, late: bool = False, last: bool = False) -> None:
        """End the run of `name`: kill what is left of its group, reap its leader and keep its outcome until
        its transition is written. The runner's own kill took the run only when the kernel had not said its
        leader exited (`_exited`) just before it and its status is SIGKILL's, or none: then it is timed out
        if the runner killed it for its timeout (`late`), and not judged if for its end (`last`). Every other
        run is judged by its own status, a late one and one at the runner's end included. After a stop
        (`process.cancel`, which kills every group) a status of SIGKILL's, or none, is not judged at all. The
        group is signalled before its leader is reaped, so its number is still its group's (DESIGN §2)."""
        run = self.started.pop(name)
        signalled = not _exited(run.child)  # the kill below is the runner's: its leader still ran
        with contextlib.suppress(ProcessLookupError, PermissionError):  # macOS: a group of zombies is EPERM
            os.killpg(run.child.pid, signal.SIGKILL)
        line = run.reader.summary()
        with contextlib.suppress(process.Cancelled):  # a stop's: the watcher ends after this tick
            run.stack.close()  # its leader reaped, its pipe closed
        code = run.child.returncode
        killed = code in (None, -signal.SIGKILL)
        ours = killed and signalled  # the runner's own kill took it
        if (ours and last) or (killed and process.cancelled):
            return
        if ours and late:
            said = (f"timed out after {run.check.timeout} s", *((": ", Written(line)) if line else ()))
        elif code == 0:
            said = None
        else:
            said = (Written(line),) if line else (f"exited with status {code}",)
        self.ended[name] = (run.check, said)

    def write(self) -> None:
        """Write the transition of each outcome kept, in turn; a busy cache leaves it and the rest kept."""
        for name, (check, said) in list(self.ended.items()):
            _judge(self.root, self.environ, self.group, check, said)
            del self.ended[name]

    def close(self) -> None:
        """At the watcher's end, which kills every run in flight: what a busy cache leaves unwritten then is
        named on stderr."""
        for name in list(self.started):
            self.end(name, last=True)
        try:
            self.write()
        except cache.Busy as error:
            watch.say(", ".join(self.ended), error, f"checks {self.group}")


def _tick(root: Path, environ: dict[str, str], interval: float, runs: Runs, *_) -> None:
    """Take the outcome of each run that exited or passed its timeout and write each outcome's transition,
    then start each check of the group that is due. A run that exited is judged by its exit status however
    late the runner looks, as nothing the runner does reaches it. The outcomes are written before
    project.toml is read, so one the owner leaves invalid stops none, and one a busy cache stops waits in
    `runs`, as does every check's next start."""
    for name, run in list(runs.started.items()):
        if _exited(run.child):
            runs.end(name)
        elif time.monotonic() - run.began >= run.check.timeout:
            runs.end(name, late=True)
    runs.write()
    if runs.leaving:
        return
    for check in config.load(root).checks:
        if check.group != runs.group or check.name in runs.started:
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
            reader = _Reader(child.stdout)
            reader.start()
        except Exception as error:  # the check's: no such program, a NUL byte in its argv, no pipe, process
            stack.close()  # or thread to be had; a stop's Cancelled is no Exception
            runs.ended[check.name] = (check, ("cannot run: ", Written(str(error))))
            continue
        runs.started[check.name] = _Run(check, stack, child, reader, time.monotonic())


def _exited(child: process.Leader) -> bool:
    """Whether the kernel says the run's leader has exited, through its exit notice, which reaps nothing:
    until it is reaped, its number is its group's, never another's, so `Runs.end` may signal the group. Only
    `Runs.end` reaps a run's leader. When the kernel does not say (a kqueue's descriptor cannot be had, a
    call fails), the leader still runs: no kill and no verdict, and its timeout still governs. Linux:
    `waitid`, which takes no descriptor and reports a leader only once its every thread has exited. macOS,
    whose Python has no `waitid`: a kqueue's NOTE_EXIT, which a leader that exited already refuses with
    ESRCH."""
    try:
        if hasattr(os, "waitid"):
            return os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None
        with closing(select.kqueue()) as queue:
            notice = select.kevent(child.pid, select.KQ_FILTER_PROC, select.KQ_EV_ADD, select.KQ_NOTE_EXIT)
            try:
                queue.control([notice], 0)
            except ProcessLookupError:  # no process left to watch: a zombie, as only `Runs.end` reaps it
                return True
            return bool(queue.control(None, 1, 0))
    except OSError:
        return False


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
        f" AND kind IN ({','.join('?' * len(TAGS))}) AND NOT {cache.FENCED} ORDER BY hlc, host, id",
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
    when, from the events alone: no runner need run. A summary shows no secret (`log.recordable`)."""
    declared = {check.name for check in config.load(root).checks}
    return [
        log.recordable(f"{name}  since {log.local(row['ts'], zone)}: ", Written(row["text"] or ""))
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
    rests=Runs.rests,
)
