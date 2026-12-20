"""What every watcher of `steward watch` shares (DESIGN §2): what one is (`Watcher`) and which there are
(`WATCHERS`, `instances`), whether one runs on this host (`running`), how a step of its fails (`attempt`,
`say`) and how its line reaches the root (`deliver`). Each watcher's module registers its own (`names`);
`watchcmd` runs one, and `relay` prints their lines for a Claude root."""

from __future__ import annotations

import contextlib
import signal
import sqlite3
import sys
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import NamedTuple

from steward import cache, children, config, events, lanes, locks, log, refusals, safefiles

ERRORS = (*log.ERRORS, ValueError)
INTERVAL = 10.0  # seconds between ticks
PROBED = 1.0  # seconds a starting watcher retries its lock, which a `running` probe holds for an instant
STOPS = {signal.SIGTERM, signal.SIGINT}  # what stops a watcher or the relay (`stopped`)
LINE = "watch.line"  # a line a watcher a Claude root armed gives outside its events (`deliver`)
Armed = tuple[
    str, dict[str, str]
]  # the agent of the root that armed a watcher, and the watcher's environment


class Watcher(NamedTuple):
    help: str
    tags: dict[str, str]  # the kind of each event the watcher writes → the tag of its line
    # Write the events of what changed, given the interval, which a tick that waits for a change scales, what
    # `owns` made of the root, the group and the environment: what one tick leaves to the next, which the
    # watcher closes as it ends however it ends, and the `armed` a line it gives itself goes by (`deliver`).
    tick: Callable[..., None]
    owns: Callable[[Path, str | None, dict[str, str]], contextlib.AbstractContextManager] = lambda *_: (
        contextlib.nullcontext()
    )
    interval: float = INTERVAL  # the default seconds between its ticks
    grouped: bool = False  # one runs per group project.toml declares: `steward watch <name> <group>`
    leased: bool = False  # it acts on shared external state, so it starts only where the lease is held
    # The lines it gives by `deliver` alone, not as events of its own, by key, as this host's own record holds
    # them (`owner`'s requests): the only lines of a `LINE` a relay prints, so one a lane logs in that
    # form prints nothing it did not give.
    lines: Callable[[Path], dict[str, str]] = lambda root: {}
    # Whether it may leave for the tool's new code (`renewal.Renewal.go`), as nothing it started runs, given
    # what `owns` made and whether it is to leave, so it starts nothing meanwhile.
    rests: Callable[[object, bool], bool] = lambda owned, leaving: True
    # Whether its next tick starts at once, however soon this one ended, given what `owns` made: which then
    # waits in its stead (the inbox's holder of its Run, #634). Asked only after a tick that ran clean.
    hastens: Callable[[object], bool] = lambda owned: False
    # What a leased one does with what `owns` made as it skips a tick for a lease it knows it lost, and no
    # read in flight may find it here still (`watchcmd._Lease.renewed`), or stops for it, before `owns`
    # closes (`watchcmd._holds`): stop what it started, so none of it goes on, nor is judged, beside the
    # holder's (the check runner's runs, #663).
    unheld: Callable[[object], None] = lambda owned: None


WATCHERS: dict[str, Watcher] = {}  # each watcher's module registers it (`registered`)


def told(root: Path, environ: Mapping[str, str], name: str) -> set[str]:
    """The cause of each `<name>.stuck` this host's watcher `name` logged that still stands: no
    `<name>.cleared` since names it, and no other event of its own, each of which says it works again, came
    since: by the log, so a watcher started again says nothing twice."""
    host = events.host_id(root, environ, create=True)
    with contextlib.closing(cache.refresh(root)) as connection:
        rows = cache.query(connection, kind=name, host=host, actor=f"monitor:{name}")
    causes = set()
    for row in rows:
        cause = lanes.event_data(row).get("cause")
        if row["kind"] == f"{name}.stuck":
            causes.add(cause)
        elif row["kind"] == f"{name}.cleared":
            causes.discard(cause)
        else:
            causes.clear()
    return causes


def registered() -> dict[str, Watcher]:
    """`WATCHERS` with every watcher in it, whichever modules a caller imported before: read it here."""
    from steward import (  # noqa: F401 - register theirs, import this
        checks,
        expectwatch,
        githubwatch,
        inboxwatch,
        lanewatch,
        restartwatch,
        syncplan,
        toolwatch,
    )

    return WATCHERS


def names() -> list[str]:
    """Every watcher's name, sorted: the ones `steward watch` takes."""
    return sorted(registered())


def instances(root: Path) -> list[str]:
    """Every watcher that wakes the coordinator, as `steward watch` takes it: each one's name, a grouped one's
    with each group project.toml declares (`checks <group>`), in place of its name: the ones doctor, `now`
    and the viewer name."""
    groups = sorted({check.group for check in config.load(root).checks})
    return [
        each
        for name in names()
        for each in ([f"{name} {g}" for g in groups] if WATCHERS[name].grouped else [name])
    ]


def running(root: Path, name: str) -> bool:
    """Whether this host's `steward watch <name>` runs (`instances`), by the lock it holds while it runs: the
    one test of a live watcher, as no event can record an end a kill -9 makes (#174)."""
    cause = f"steward cannot read the lock of `steward watch {name}`, so it cannot tell whether it runs"
    return locks.held(lock_file(root, name), top=safefiles.local_dir(root), cause=cause)


def relaying(root: Path) -> bool:
    """Whether a relay runs on this host, by the lock each holds shared while it runs (`relay`)."""
    cause = "steward cannot read the relay's lock, so it cannot tell whether one runs"
    return locks.held(lock_file(root, "relay"), top=safefiles.local_dir(root), cause=cause, exclusive=True)


def lock_file(root: Path, name: str) -> Path:
    return cache.monitors_dir(root) / f"{name}.lock"


def serves(root: Path, name: str, pid: int) -> bool:
    """Whether the lock of `steward watch <name>` names the root `pid` as the one its last holder ran for."""
    with contextlib.suppress(OSError):
        return safefiles.contents(lock_file(root, name), top=safefiles.local_dir(root)) == str(pid).encode()
    return False


def attempt(name: str, *steps: Callable[[], object]) -> bool:
    """Run the steps of a start, a tick or a stop: a failure is one line on stderr and the watcher runs on,
    the next tick trying again; one several steps meet (the refresh each runs, failing on the same file) is
    one line too. Returns whether none failed."""
    failures: dict[str, None] = {}
    for step in steps:
        try:
            step()
        except BrokenPipeError:  # the reader is gone: the watcher ends
            raise
        except cache.Busy as error:  # the next tick does all this one could not
            failures[f"skipped a tick: {error}"] = None
            break
        except children.Cancelled:  # the watcher stops
            break
        except ERRORS as error:
            failures[log.recordable(*refusals.parts(error))] = None
    for failure in failures:
        print(log.shown(f"steward watch {name}: {failure}"), file=sys.stderr, flush=True)
    return not failures


def say(subject: str, error: Exception, watcher: str = "lanes") -> None:
    """One line on stderr for what a tick met on one subject, a lane or an expectation: a refusal as it reads,
    any other error with its type."""
    if isinstance(error, ERRORS):
        said = refusals.parts(error)
    else:  # its type is steward's to name; only its arguments are what the error said
        said = (name := type(error).__name__, refusals.Written(repr(error).removeprefix(name)))
    text = f"steward watch {watcher}: {subject}: {log.recordable(*said)}"
    print(log.shown(text), file=sys.stderr, flush=True)


def stopped() -> Callable[[], bool]:
    """Whether a SIGTERM or SIGINT came, for a watcher's or the relay's loop, which reads it between ticks: a
    stop raised mid-tick could land inside a write or a cache transaction, between a line and its cursor, or
    be taken for a failed tick and swallowed. A stop also cancels the tick's process group, an Orca call that
    may wait for minutes (the inbox's pull) or a check, so the tick ends at once and records nothing of it."""
    stops: list[int] = []

    def stop(signum: int, frame: object) -> None:
        stops.append(signum)
        children.cancel()

    children.catch(stop, *STOPS)
    signal.pthread_sigmask(signal.SIG_UNBLOCK, STOPS)  # once caught: one held over its exec (`Renewal.go`)
    return lambda: bool(stops)


def rest(started: float, interval: float, done: Callable[[], bool]) -> None:
    """Sleep until `interval` past `started`, the tick's start, so a tick that waited for a change is not
    followed by a sleep, or until `done`."""
    while not done() and time.monotonic() < started + interval:
        time.sleep(min(0.1, interval))


def after(
    root: Path, host: str, kinds: list[str], cursor: list[str] | None, actor: str | None = None
) -> list[sqlite3.Row]:
    """This host's events of `kinds`, of `actor` alone when given, after `cursor`, in the log's order: what
    the watcher (`watchcmd._emit`) and the relay print."""
    mine = " AND actor = ?" if actor else ""
    connection = cache.refresh(root)
    try:
        return connection.execute(
            f"SELECT * FROM events WHERE host = ?{mine} AND kind IN ({','.join('?' * len(kinds))})"
            " AND (hlc, host, id) > (?, ?, ?) ORDER BY hlc, host, id",
            (host, *([actor] if actor else []), *kinds, *(cursor or ("", "", ""))),
        ).fetchall()
    finally:
        connection.close()


def line_of(root: Path, watcher: Watcher, row: sqlite3.Row) -> str | None:
    """The line of a watcher's event, as the watcher (`watchcmd._emit`) and the relay print it; of a `LINE`,
    the one this host's record holds under its key (`Watcher.lines`), whatever the event says; else None."""
    ident = row["subject"].partition(":")[2]
    if row["kind"] == LINE:
        return watcher.lines(root).get(ident)
    return f"{watcher.tags[row['kind']]} {ident} {row['text'] or ''}" if row["kind"] in watcher.tags else None


def deliver(root: Path, line: str, armed: Armed | None, *, event: str, actor: str) -> None:
    """Give a watcher's `line`, the line of `event`: print it, or `armed` by a root, which names that root's
    agent and this watcher's environment (`watchcmd._watch`), log it once (`entry`), as nobody reads this
    watcher's stdout: a Codex root's as its inbox entry, which `inbox.wake` wakes it for (C5), a Claude root's
    as a `LINE`, which its relay prints (`relay`, #540)."""
    if armed is None:
        print(log.shown(line), flush=True)
    elif armed[0] == "codex":
        from steward import inbox  # which imports this module

        inbox.wake(root, armed[1], event=event, line=line, actor=actor)
    else:
        entry(root, armed[1], LINE, event=event, line=line, actor=actor)


def entry(root: Path, environ: Mapping[str, str], kind: str, *, event: str, line: str, actor: str) -> str:
    """The id of the `kind` event holding `line`, the line of `event`, logged here unless it is already, so a
    line is logged once however often it is given (`deliver`)."""
    subject = f"line:{event}"
    connection = cache.refresh(root)
    try:
        logged = cache.query(connection, kind=kind, subject=subject)
    finally:
        connection.close()
    if logged:
        return logged[0]["id"]
    return events.append(root, kind, actor=actor, subject=subject, data={"line": line}, environ=environ)["id"]
