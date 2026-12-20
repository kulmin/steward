"""`steward watch <name>`: monitors that print one flushed line per change (DESIGN §2).

A tick writes each change it finds as an event of the watcher (`monitor:<name>`), and then every such event
after the watcher's cursor is printed as `<TAG> <subject> <text>`, the cursor moving past it. The cursor and
a heartbeat live in a machine-local monitor file, written by temporary file and rename, which the cache's
`monitors` table reads. So a watcher killed and re-armed prints at most the line in flight again, with the
same subject, and never loses one, even after `steward cache rebuild`.
"""

from __future__ import annotations

import argparse
import contextlib
import functools
import json
import math
import os
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

from steward import (
    cache,
    children,
    clock,
    eventread,
    events,
    lanes,
    lease,
    log,
    process,
    refusals,
    relay,
    safefiles,
    shapes,
    watch,
)
from steward.project import resolve, working_dir
from steward.refusals import Refused
from steward.renewal import HOLDS, RENEWED, Renewal

HELD = 10 * 60  # seconds a leased watcher trusts its last read of the lease here while its reads fail


def configure(parser: argparse.ArgumentParser) -> None:
    every = watch.names()
    parser.epilog = (
        f"A running watcher goes on with the tool's new code by itself, its lock in {RENEWED}; {HOLDS}."
    )
    relays = "relay: a Claude root's one Monitor, printing every line of the watchers armed for that root"
    parser.add_argument(
        "watcher",
        choices=[*every, "relay"],
        help="; ".join([*(f"{name}: {watch.WATCHERS[name].help}" for name in every), relays]),
    )
    parser.add_argument(
        "group", nargs="?", help="the group of checks `checks` runs, as project.toml names it"
    )
    own = [
        f"{name}: {watch.WATCHERS[name].interval:g}"
        for name in every
        if watch.WATCHERS[name].interval != watch.INTERVAL
    ]
    parser.add_argument(
        "--interval",
        type=_interval,
        metavar="<s>",
        help=f"seconds between ticks ({'; '.join(own)}; the others: {watch.INTERVAL:g})",
    )
    armed = parser.add_mutually_exclusive_group()
    armed.add_argument(
        "--wake",
        type=int,
        metavar="<pid>",
        help="deliver each line to the Codex root on Orca, process <pid>, as an inbox entry, and wake it "
        "through its Orca Run; end once that process ends (`steward root` or `adopt` arms it)",
    )
    armed.add_argument(
        "--parent",
        type=int,
        metavar="<pid>",
        help="run for the Claude root, process <pid>, whose relay prints its lines; end once that process "
        "ends (`steward root`, `steward adopt` and the relay arm it)",
    )


def _interval(text: str) -> float:
    try:
        seconds = float(text)
    except ValueError:
        seconds = math.nan
    if not (math.isfinite(seconds) and seconds > 0):  # 0, a negative or NaN would never sleep
        raise argparse.ArgumentTypeError(f"not a number of seconds above 0: {text}")
    return seconds


def usage(args: argparse.Namespace) -> None:
    """A usage error, exit 2, for arguments argparse takes but the watcher does not; a running watcher's trial
    of the tool's new code (`cli.main`) checks them too, so none goes over to code that refuses them."""
    watcher = watch.WATCHERS.get(args.watcher)
    if watcher is None and (args.group or args.wake or args.parent):
        takes = "takes no group, --wake or --parent"
    elif watcher and watcher.grouped != bool(args.group):
        takes = "takes the group of checks it runs" if watcher.grouped else "takes no group"
    else:
        return
    print(f"steward watch: usage error: `steward watch {args.watcher}` {takes}", file=sys.stderr)
    raise SystemExit(2)


def run(args: argparse.Namespace) -> int:
    # `ready` foresees the next start, which reads the cwd anew, so it reads it anew too, never this start's
    # (`working_dir`): a cwd removed since refuses that start (`cli._refusal`), which must not take over.
    renewal = Renewal(os.environ.pop(RENEWED, None), lambda: resolve(args.project, environ, Path.cwd()))
    environ, watcher, parent = dict(os.environ), watch.WATCHERS.get(args.watcher), args.wake or args.parent
    try:
        usage(args)
        ended = process.ends(parent) if parent else None  # the root that armed it has ended
        if ended and ended() and renewal.handed is None:  # gone over, it records its stop (#749)
            return 0
        root = resolve(args.project, environ, working_dir()).root
        if watcher is None:
            return relay.relay(root, environ, args.interval or relay.RELAYED, renewal)
        interval = args.interval or watcher.interval
        agent = "codex" if args.wake else "claude" if args.parent else None
        return _watch(root, args.watcher, args.group, interval, environ, ended, agent, renewal, parent or 0)
    except watch.ERRORS as error:  # a refusal may name what a lane or Orca wrote
        print(
            log.inert(f"steward watch {args.watcher}: {log.recordable(*refusals.parts(error))}"),
            file=sys.stderr,
        )
        return 1
    finally:  # gone over to new code that refused its start, which its code before recorded (#753)
        if watcher and renewal.handed is not None:
            with contextlib.suppress(*watch.ERRORS):
                root = resolve(args.project, environ, working_dir()).root
                _record(root, args.watcher, args.group, environ, renewal.own, "monitor.stopped")


def _watch(
    root: Path,
    kind: str,
    group: str | None,
    interval: float,
    environ: dict[str, str],
    ended: Callable[[], bool] | None = None,
    agent: str | None = None,
    renewal: Renewal | None = None,
    parent: int = 0,
) -> int:
    """Run `steward watch <kind> [<group>]`, the watcher `name` (`watch.instances`), whose events are its
    kind's (`monitor:<kind>`) and, for a grouped one, of its group alone. With `ended`, whether the root that
    armed it (`arming.arm`, `relay._rearm`) has ended, it ends once that root does, a kill -9 too, and never
    stops before: it waits for its lock however long another holds it, as one armed by that root's predecessor
    ends within a tick, and a leased one waits for the lease, as the root may take it later or lose it for a
    while, holding its lock meanwhile, so it reads as running (#540). It never waits for one of the same root,
    its `parent`, which the lock's file names: armed twice, it would take over from the first once a handoff
    stops that. With `agent` too, that root's, it gives each line to that root (`watch.deliver`) in place of
    printing it. Gone over to the tool's new code (`Renewal`), it is the same watcher to every reader: no
    event, no START, and its `started_at`, as `alarmcheck` reads it. A SIGTERM or SIGINT stops it at any
    point, its wait for its lock too, with its stop event once it has recorded its start (#746)."""
    stopped = watch.stopped()  # before anything else, so no stop takes the signal's default action

    def done() -> bool:
        return stopped() or bool(ended and ended())

    renewal = renewal or Renewal()
    watcher, directory = watch.registered()[kind], cache.monitors_dir(root)
    name = f"{kind} {group}" if group else kind
    runs = f"steward cannot take the lock of `steward watch {name}`, so it does not run"
    owns = watcher.owns(root, group, environ)  # first, so a group it refuses leaves no lock file behind
    asked = time.monotonic()

    def settled() -> bool:
        # within it, a probe may be what holds the lock
        if done() or time.monotonic() < asked + watch.PROBED:
            return done()
        return watch.serves(root, name, parent)

    if ended is None:
        waits = {"timeout": watch.PROBED, "until": done}
    else:
        waits = {"timeout": math.inf, "until": settled}
    lock = renewal.lock(root, name, runs, **waits)
    armed = (agent, environ) if agent else None
    with lock as alone, owns as owned:
        if done() and renewal.handed is None:  # while it waited for its lock: it started nothing, unlike one
            return 0  # gone over to new code, whose start its code before recorded (#749)
        if not alone:
            raise Refused(f"another `steward watch {name}` runs for this project on this host")
        os.ftruncate(alone, 0)
        os.pwrite(alone, str(parent).encode(), 0)
        said: list[str] = []  # the line said for the last read of the lease that failed or refused (`_holds`)
        kept = renewal.own  # from the code before
        leased = None
        if watcher.leased and not done():  # one gone over as it ended reads no lease: it only stops
            read = functools.partial(_holds, root, name, environ, said, ended is not None)
            leased = _Lease(read, kept.get("since"), max(interval, watch.INTERVAL))
        file, actor = directory / f"{name}.json", f"monitor:{kind}"
        host = kept.get("host") or events.host_id(root, environ, create=True)
        # none yet, or one written by hand
        earlier = kept if "cursor" in kept else shapes.stored(file, cache.MONITOR, top=directory.parent) or {}
        beat = clock.iso(clock.now(environ))
        monitor = {"host": host, "pid": os.getpid()}
        monitor |= {"started_at": kept.get("started_at", beat), "last_beat": beat}
        monitor |= {"last_event": earlier.get("last_event"), "cursor": earlier.get("cursor")}
        _save(root, file, monitor)
        record = functools.partial(_record, root, kind, group, environ, monitor)
        if renewal.handed is None:
            record("monitor.started", pid=os.getpid())

        def rests(leaving: bool) -> bool:  # and never goes over to new code while it reads the lease
            return not (leased and leased.reading()) and watcher.rests(owned, leaving)

        try:
            if renewal.handed is None:
                print(log.shown(f"START {name} {monitor['last_event'] or '-'}"), flush=True)
            while not done():
                renewal.go(alone, done, rests, **monitor, since=leased and leased.since)
                since, pending = None, False
                if leased:  # before the tick's start, so a read due each interval is begun each interval
                    try:
                        since, pending = leased.renewed()
                    except Refused:  # the LEASE line of one started by hand, which ends its runs unjudged
                        watcher.unheld(owned)
                        raise
                    if since is None and not pending:  # the lease is known lost, not merely read long ago
                        watcher.unheld(owned)
                started, ticks = time.monotonic(), not leased or since is not None
                # only a tick that ran, and ran clean, may skip its rest: a skipped or failed one rests,
                # whatever its pull left (#634)
                hastens = (
                    ticks
                    and watch.attempt(
                        name,
                        lambda: watcher.tick(root, environ, interval, owned, armed),
                        lambda: _emit(root, watcher, actor, group, monitor, file, done, armed),
                    )
                    and watcher.hastens(owned)
                )
                monitor["last_beat"] = clock.iso(clock.now(environ))
                _save(root, file, monitor)
                if not hastens:  # one skipped beside a read in flight is tried again once it answered, so
                    # an interval past `HELD` acts on that answer and not on one an interval older
                    waits = not ticks and pending
                    watch.rest(
                        started, interval, lambda waits=waits: done() or (waits and not leased.reading())
                    )
        except BrokenPipeError:  # the reader is gone: nothing more can be printed
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        finally:
            # information only: a watcher a signal's default action ends records no stop (`watch.running`)
            if leased and leased.reading():  # the read in flight ends at once, at its root's end as at a
                children.cancel()  # stop, so nothing runs unpoliced, nor the next root's watcher waits on it
            if leased and leased.thread:
                leased.thread.join()
            record("monitor.stopped")
            renewal.handed = None  # it owes no stop now (`run`)
        return 0


class _Lease:
    """A leased watcher's reads of the lease (`_holds`): one as it starts, then each in a thread of its own,
    never two at once, begun at most once per `watch.INTERVAL`, or per its interval where that is longer
    (`github`'s minute), but once the last answer that found the lease here lapses at the latest, `HELD` after
    the read that gave it, so each tick acts on the last answer, by the same `HELD` rule, and a holder's
    answer never goes past `HELD` with no read begun, where its ticks hasten (the inbox's), nor after a read
    that failed. A slow or hung read (an https ask that waits for its timeout before ssh answers) then never
    delays a tick, nor what a tick polices: the check runner's, every second, enforces each run's timeout and
    starts each check that is due (#663)."""

    def __init__(self, read: Callable[[float | None], float | None], since: float | None, every: float):
        self.read, self.every, self.asked = read, every, time.monotonic()
        self.since = read(since)
        self.thread: threading.Thread | None = None
        self.refused: Refused | None = None

    def renewed(self) -> tuple[float | None, bool]:
        """The last answer (`_holds`), once the next read is begun where it is due, and None past `HELD` after
        it, as a read in flight that long has found nothing yet (#548); and whether it is pending: a read in
        flight may yet renew an answer that found the lease here, as against one that found it gone or a read
        that failed past `HELD`. Whether a read is in flight is taken before the answer, so a read that ends
        between the two is never taken for none. The LEASE line one started by hand read is raised. A read
        with no thread to be had is a read that failed, tried again once the next is due, and `thread` is only
        ever one that started, which a stop joins."""
        if self.refused:
            raise self.refused
        lapses = math.inf if self.since is None else self.since + HELD
        if not self.reading() and time.monotonic() >= min(self.asked + self.every, lapses):
            self.asked = time.monotonic()
            thread = threading.Thread(target=self._read, name="lease read")
            try:
                thread.start()
            except RuntimeError:  # "can't start new thread"
                pass
            else:
                self.thread = thread
        reading, since = self.reading(), self.since
        held = since is not None and time.monotonic() < since + HELD
        return (since if held else None), reading and since is not None

    def reading(self) -> bool:
        return self.thread is not None and self.thread.is_alive()

    def _read(self) -> None:
        try:
            self.since = self.read(self.since)
        except Refused as error:
            self.refused = error


def _holds(
    root: Path, name: str, environ: dict[str, str], said: list[str], armed: bool, since: float | None
) -> float | None:
    """When (`time.monotonic`) the read that last found the lease held here began, or None to skip the tick:
    read from origin as a leased watcher starts and again on its own clock (`_Lease`). On a host that does
    not hold it, one started by hand refuses, or stops, with the LEASE line (`lease.Unheld`), so it polls
    beside the holder's no longer than until that read (DESIGN §6.2), while one a root `armed` skips the tick
    and waits for it, as no one would start it again before the root's restart (#540). A read that fails
    keeps `since` for `HELD` after it, so a watcher that holds the lease does its own work on through a stall
    (#548), while one that lost it unseen (a steal, its own release, a change read and then a fetch or log
    that failed) polls beside the holder's no longer; past it, or before any read found the lease here, it
    skips the tick. A read a stop cuts short keeps `since` too, as it found nothing. Each line, a failure and
    whether it ticks on or skips, is said on stderr once, until a read succeeds (`said`)."""
    asked = time.monotonic()
    try:
        lease.hold(root, environ)
    except lease.Unheld as error:
        if not armed:
            raise
        since, failure = None, log.recordable(*refusals.parts(error))
    except children.Cancelled:  # the watcher stops, which says nothing of the lease: no run of its is unheld
        return since
    except watch.ERRORS as error:
        failure = log.recordable(*refusals.parts(error))
        since = since if since is not None and time.monotonic() < since + HELD else None
    else:
        said.clear()
        return asked
    what = "skipped a tick" if since is None else "ticks on the lease it last read"
    line = log.shown(f"steward watch {name}: {what}: {failure}")
    if said != [line]:
        print(line, file=sys.stderr, flush=True)
        said[:] = [line]
    return since


def _record(
    root: Path, kind: str, group: str | None, environ: dict[str, str], monitor: dict, event: str, **data: int
) -> None:
    """Record the start or stop (`event`) of `steward watch <kind> [<group>]`, with its cursor (`_cursor`)."""
    name = f"{kind} {group}" if group else kind
    data = {"watcher": name, **data, "cursor": _cursor(monitor)}
    append = functools.partial(events.append, root, event, actor=f"monitor:{kind}", subject=f"monitor:{name}")
    watch.attempt(name, lambda: append(data=data, environ=environ))


def _cursor(monitor: dict) -> str | None:
    """The last event the watcher printed, as its start and stop record it: only an id steward makes
    (`eventread.ID`), as a hand or a lane may write the watcher's file, a few KB long, and its event would
    then need a blob, whose store a lane may have planted (#291)."""
    return last if (last := monitor.get("last_event")) and eventread.ID.fullmatch(last) else None


def _emit(
    root: Path,
    watcher: watch.Watcher,
    actor: str,
    group: str | None,
    monitor: dict,
    file: Path,
    done: Callable[[], bool],
    armed: watch.Armed | None = None,
) -> None:
    """Print the watcher's events after its cursor, a grouped one's of its group alone, moving the cursor past
    each once it is printed and flushed, or once it is passed over as another group's, so a tick reads only
    the rows logged since the last; `last_event` stays the last printed. Once `done`, it prints nothing more:
    a Monitor's end may come mid-tick, and a line printed after it would reach no one. `armed` by a Codex
    root, it delivers each line to that root (`watch.deliver`) in place of printing it: once it is its inbox
    entry, whose wake only tries, the cursor moves past it; an entry that cannot be logged leaves the cursor
    before it, for the next tick. `armed` by a Claude root, it gives none, as that root's relay prints each
    event."""
    for row in watch.after(root, monitor["host"], list(watcher.tags), monitor["cursor"], actor):
        if done():
            return
        at = [row["hlc"], row["host"], row["id"]]
        # Not SQLite's json_extract, which raises on data nested past its limit, as a lane may forge it:
        # `lanes.event_data` never raises. The tick's own save keeps a cursor moved past a row passed over.
        line = (
            None
            if group and lanes.event_data(row).get("group") != group
            else watch.line_of(root, watcher, row)
        )
        if line is None:
            monitor["cursor"] = at
            continue
        if not armed or armed[0] == "codex":
            watch.deliver(root, line, armed, event=row["id"], actor=actor)
        monitor["cursor"], monitor["last_event"] = at, row["id"]
        _save(root, file, monitor)


def _save(root: Path, file: Path, monitor: dict) -> None:
    safefiles.replace(file, json.dumps(monitor), top=safefiles.local_dir(root))
