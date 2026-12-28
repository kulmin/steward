"""`steward handoff [--to <device> | --here] [--park]`: the lease holder gives up the lease and leaves nothing
behind that the next machine needs (DESIGN §6.6); with `--here`, for a root about to move to another directory
of this machine (docs/move-root.md), it keeps the lease, skips the sync's checks and wait, pauses Syncthing
(`move.pause`) and records the root's path for init at the new one (`move.moving`).

Every check runs first, in DESIGN's order, against the truth at that moment (origin, Orca, Syncthing, each
asked then), and refuses at the first that fails, with its reason and remedy, before anything is changed: the
lanes, the code, the inbox, what is left of each lane on this host, the vault and Syncthing; but `--park`,
once every check has passed over every lane but those it parks, first parks each live lane
(`handoffpark.park_lanes`), for the next machine to redispatch, safe to make again, and then makes every
check again. Only then does handoff act: it stops this host's watchers, locks the vault's agent, records the
coordinator's run as ended, writes its `handoff` event, fsyncs the log, checks that Syncthing's index holds
it, releases the lease at that event's epoch (`leasechange.release`), and last waits, bounded, for Syncthing
to report the project's folder in sync. Each step is safe to run again: every run, a run again too, makes
every check against the state then, and then every step; only the events and the release check their own
state: `run.ended` and `handoff` are each written once for the work this host did at the epoch before them, so
a run again writes them again only once this host logged something else there since, as a watcher it stops
again does, with a lease or none (`_done`); and a lease this host's own handoff released is not released
again. Any other host refuses with the LEASE line, so nothing runs on a non-holder.

The checks, and their order around the park, are `handoffchecks`'; the park is `handoffpark`'s; what handoff
asks Syncthing, its checks and its wait, is `handoffsync`'s; this module runs them and makes handoff's own
steps.
"""

from __future__ import annotations

import argparse
import os
import signal
import sys
import time
import zoneinfo
from pathlib import Path

from steward import (
    cache,
    config,
    eventread,
    events,
    handoffchecks,
    handoffsync,
    lanerecord,
    lease,
    leasechange,
    log,
    move,
    park,
    process,
    safefiles,
    secretclient,
    shapes,
    toolupdate,
    watch,
)
from steward.project import resolve, working_dir
from steward.refusals import Marked, Refused, parts

STOP_WAIT = 30.0  # seconds a watcher has to end once handoff asked it to
OWN = ("run.ended", "handoff")  # the events handoff writes, once for the work before them (`_done`)
_say = log.say


def configure(parser: argparse.ArgumentParser) -> None:
    where = parser.add_mutually_exclusive_group()
    where.add_argument(
        "--to",
        metavar="<device>",
        help="the Syncthing device (its name or ID) taking over; by default every connected one sharing "
        "the project's folder",
    )
    where.add_argument(
        "--here",
        action="store_true",
        help="the project stays on this machine, its root about to move to another directory "
        "(docs/move-root.md): this host keeps the lease, no Syncthing device is checked or waited for, and "
        "Syncthing stays paused until `steward init` at the new path",
    )
    parser.add_argument(
        "--park",
        action="store_true",
        help="park each live lane: tell it to push its work and report done, then record it parked, with its "
        "branch, head, brief and report, for `steward lane redispatch` on the next machine",
    )


def run(args: argparse.Namespace) -> int:
    environ = dict(os.environ)
    try:
        root = resolve(args.project, environ, working_dir()).root
        _handoff(root, args.to, args.park, environ, args.here)
    except handoffsync.Left as error:
        print(log.inert(f"steward handoff: {log.recordable(*parts(error))}"), file=sys.stderr)
        return 1
    except watch.ERRORS as error:  # a refusal may quote what git, Orca or Syncthing said
        refusal = Marked(parts(error)).then("; `steward handoff` again is safe")
        print(log.inert(f"steward handoff: {log.recordable(*refusal)}"), file=sys.stderr)
        return 1
    return 0


def _handoff(root: Path, to: str | None, park: bool, environ: dict[str, str], staying: bool) -> None:
    project = config.load(root)
    handoffchecks.readable(root)  # first, as the lease's state and every check read what it covers
    zone = zoneinfo.ZoneInfo(project.timezone)
    here = events.host_id(root, environ, create=True)
    repo = lease.arbiter(project)
    held = None
    if repo is not None:
        source, url = lease.origin(root, repo)
        held = lease.current(root, source, url, here, environ)
    epoch = held.epoch if held else eventread.latest(root, environ)[1]
    released = bool(held and held.host == here and held.released_at)
    done = _done(root, here, epoch, released)
    if repo is not None and not (
        held is not None and held.host == here and (not released or ("handoff" in done and not staying))
    ):
        raise lease.refusal(held, zone)
    # Every run makes every step, whatever an earlier one did, so a watcher or an unlocked agent started after
    # the release, which takes no lease, ends again; only the events and the release check their own state
    scan, devices = handoffchecks.checked(root, project, to, park, environ, staying)
    cursors = _stop_watchers(root)
    handoffchecks.inbox_drained(root)  # again: a watcher may have delivered an entry before it stopped
    secretclient.lock(root, argparse.Namespace(), environ)
    _say("vault: no conflict copy, and no agent holds it unlocked")
    if staying:
        # Never during an update of the tool in this root, whose init would resume the sync; the next one
        # finds both records, and waits for the move
        with toolupdate.alone(root):
            move.moving(root)
            folders = move.pause(root, environ)  # the last that can refuse: none left paused
        if folders:
            held = ", ".join(folders)
            _say(f"sync: Syncthing folders {held} stay paused until `steward init` at the new path")
    if "run.ended" not in done:
        runs = [launch["run"] for launch in lanerecord.records(root).values() if launch.get("run")]
        data = {"run": runs[-1] if runs else None}
        events.append(root, "run.ended", actor="root", data=data, environ=environ, epoch=epoch)
    _say("inbox: drained and acknowledged; the coordinator's run is recorded as ended")
    if "handoff" not in done:
        data = {"epoch": epoch, "to": to, "cursors": cursors}
        events.append(root, "handoff", actor="root", data=data, environ=environ, epoch=epoch)
    _fsync(root, here)  # before the release, so no power loss after it loses the event
    if staying:
        _say(f"log: the handoff is logged at epoch {epoch} and fsynced")
        _say("lease: kept by this host, as the project stays on this machine")
        _say("handed off: move the root, then run `steward init` and `steward resume` at its new path")
        return
    log_area = eventread.log_dir(root) / here  # and what it wrote is in Syncthing's index, so a peer gets it
    handoffsync.index_holds(root, scan, environ, {log_area: _days(log_area)})
    _say(f"log: the handoff is logged at epoch {epoch}, fsynced and in Syncthing's index")
    if held is None:
        _say("lease: none, as project.toml names no ops or primary repo")
    elif released:  # once, by this host's own handoff
        _say(f"lease: {held.line(zone)}")
    else:
        _say(leasechange.release(root, source, url, held, environ, zone, _vouching(root)))
    handoffsync.synced(scan, devices, to, environ)
    _say("handed off: the next machine takes over with `steward resume`")


def _vouching(root: Path) -> tuple[tuple[str, str], ...]:
    """What the release vouches for (DESIGN §6.6): each lane of the vouch record (`park.vouched`) no
    redispatch used up, with the digest of its start: this host's parks, and the lanes the lease's last
    release vouched for, which each later release carries on until a redispatch uses it up; never by the
    log, which a lane may write."""
    return tuple((lane, digest) for lane, (digest, used) in sorted(park.vouched(root).items()) if not used)


def _days(log: Path) -> list[Path]:
    """A host's day files of the log, as `eventread` reads them: never a conflict copy Syncthing made of
    one."""
    return [log / name for name in eventread.day_names(log)]


def _stop_watchers(root: Path) -> dict[str, str | None]:
    """Stop each `steward watch` running on this host, found by the lock it holds, as project.toml may no
    longer name its group, as a Monitor's stop does (SIGTERM), and wait until its lock is free; returns each
    one's final cursor: the last event it printed, as its file holds it, and only an id steward makes
    (`eventread.ID`), as a hand or a lane may write that file, a few KB long, and the `handoff` event would
    then need a blob, whose store a lane may have planted (#291)."""
    cursors, kinds = {}, watch.names()
    for lock in sorted(handoffchecks.names_in(cache.monitors_dir(root))):
        name = lock.removesuffix(".lock")  # `checks <group>` too
        if name == lock or name.partition(" ")[0] not in kinds or not watch.running(root, name):
            continue
        file = cache.monitors_dir(root) / f"{name}.json"
        pid = (shapes.stored(file, cache.MONITOR, top=safefiles.local_dir(root)) or {}).get("pid")
        argv = (process.command(pid) or "").split() if pid else []
        if not ({"watch", *name.split()} <= set(argv)):
            raise Refused(f"`steward watch {name}` runs, but no process of it is on record; stop it yourself")
        os.kill(pid, signal.SIGTERM)
        deadline = time.monotonic() + STOP_WAIT
        while watch.running(root, name):
            if time.monotonic() >= deadline:
                raise Refused(f"`steward watch {name}` (pid {pid}) did not stop; stop it yourself")
            time.sleep(0.05)
        monitor = shapes.stored(file, cache.MONITOR, top=safefiles.local_dir(root)) or {}
        last = monitor.get("last_event")
        cursors[name] = last if last and eventread.ID.fullmatch(last) else None
        _say(f"monitor: stopped `steward watch {name}`, its final cursor {cursors[name] or '-'}")
    return cursors


def _done(root: Path, here: str, epoch: int, released: bool) -> set[str]:
    """Which of handoff's own events (`OWN`) this host logged at `epoch` since it last did anything else
    there, so a run again writes neither until this host logs something else there: any other event of this
    host's at that epoch but the lease's release (and the floor its push reserves first, `log.reserved`) is
    new work, which a handoff then hands off anew. Once this host has `released` the lease at `epoch`, so at
    its last release there: its handoff released it only with no other event between, and what it logged
    since counts not (a `steward note` takes no lease)."""
    query = (
        "WITH mine AS (SELECT kind, hlc FROM events WHERE host = ?1 AND epoch = ?2 AND (NOT ?5 OR hlc < ("
        "SELECT max(hlc) FROM events WHERE host = ?1 AND epoch = ?2 AND kind = 'lease.released'))) "
        "SELECT DISTINCT kind FROM mine WHERE kind IN (?3, ?4) AND hlc > coalesce(("
        "SELECT max(hlc) FROM mine WHERE kind NOT IN (?3, ?4, 'log.reserved', 'lease.released')), '')"
    )
    connection = cache.refresh(root)
    try:
        return {row["kind"] for row in connection.execute(query, (here, epoch, *OWN, released))}
    finally:
        connection.close()


def _fsync(root: Path, here: str) -> None:
    """Flush this host's log, each day file and its directory, to disk."""
    directory = eventread.log_dir(root) / here
    for path in [*_days(directory), directory]:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
