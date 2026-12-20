"""Bare `steward alarm`, which the timer `steward alarm on` places runs (`alarm`, #545): whether the
coordinator of each project registered here looks down, and a desktop notification naming each one that
does."""

from __future__ import annotations

import argparse
import datetime
import json
import os
import sys
import time
import zoneinfo
from pathlib import Path

from steward import alarm, cache, clock, events, lease, leaselog, log, refusals, safefiles, shapes, watch
from steward.config import load
from steward.inboxlog import unacknowledged
from steward.project import ProjectError, registered, resolve, working_dir

# How long a coordinator's watchers may go unbeaten, or an inbox entry unacknowledged, before `steward alarm`
# says it looks down: a watcher beats every few seconds, and a root drains each delivery as it wakes
DOWN = 10 * 60
# In `local/`: the first of the runs of `steward alarm` that have found the root down in a row, and the wall
# clock's lead on the monotonic clock at the last (`_down`)
ALARMED = "alarmed"
# Seconds that lead may move between two runs before the host is read as having slept, rebooted or had its
# clock set between them
SLEPT = 60


def run(args: argparse.Namespace) -> int:
    """`steward alarm`, which the timer `steward alarm on` places runs every few minutes (#545), outside every
    coordinator's session: a desktop notification for each project registered here whose coordinator looks
    down (`_down`), naming it; with `--project`, for that project alone. 1 when one could not be raised."""
    environ = dict(os.environ)
    try:
        roots = [resolve(args.project, environ, working_dir()).root] if args.project else registered(environ)
    except ProjectError as error:
        print(log.inert(f"steward alarm: {log.recordable(*refusals.parts(error))}"), file=sys.stderr)
        return 1
    code = 0
    for root in roots:
        try:
            why = _down(root, environ)
        except watch.ERRORS as error:  # a root moved away, or one it cannot read: the others are still told
            print(
                log.inert(f"steward alarm: {root}: {log.recordable(*refusals.parts(error))}"), file=sys.stderr
            )
            continue
        if why:
            body = f"{root}: {why}; look at its terminal, or start it again there with `steward root`"
            print(log.inert(f"DOWN {body}"), flush=True)
            try:
                alarm.notify(f"steward: {root.name}'s coordinator looks down", body)
            except refusals.Refused as error:
                print(log.inert(f"steward alarm: {log.recordable(*refusals.parts(error))}"), file=sys.stderr)
                code = 1
    return code


def _down(root: Path, environ: dict[str, str]) -> str | None:
    """Why the coordinator of `root` looks down (`_why`), said only once the runs that have found it so in a
    row span DOWN with this host awake and its clock unset between each two (ALARMED): the wall clock, which
    every age is read by, runs on across a suspend, a reboot or a clock set, which the monotonic clock does
    not, so the first run after one may read a healthy root's beats and entries as old, and this leaves that
    root DOWN from that run to beat and acknowledge. A run that finds it up, or does not check it, ends the
    streak, as the root that comes next is measured from then. Both clocks are read at one moment, after
    every read the verdict judges, so no read's length moves it: a beat written during a slow lease read is
    not ahead of the clock, and a slow run's lead is not a sleep's."""
    read = _read(root, environ)
    moment = clock.now(environ)
    lead = moment.timestamp() - time.monotonic()
    why = _why(root, moment, *read) if read else None
    local = safefiles.local_dir(root)
    if why is None:
        (local / ALARMED).unlink(missing_ok=True)
        return None
    streak = shapes.stored(local / ALARMED, (str, float), top=local)
    first = streak[0] if streak and abs(lead - streak[1]) <= SLEPT else clock.iso(moment)
    safefiles.replace(local / ALARMED, json.dumps([first, lead]), top=local)
    return why if first <= clock.iso(moment - datetime.timedelta(seconds=DOWN)) else None


def _read(root: Path, environ: dict[str, str]) -> tuple[list, str | None] | None:
    """The watchers of `root` (their start and last beat) and when its oldest unacknowledged inbox entry was
    logged, or None where the alarm does not check it: only where this host holds the lease, or no repo
    arbitrates one, as the holder's own timer speaks for the others."""
    offline = False
    try:
        lease.hold(root, environ, reconcile=False)
    except lease.Unheld:
        return None
    except refusals.Refused:  # origin cannot be read (offline, no credentials here): the log's lease decides
        offline = True
    connection = cache.refresh(root)
    try:
        if offline and not lease.holds(
            leaselog.logged(connection), events.host_id(root, environ, create=True)
        ):
            return None
        return connection.execute("SELECT started_at, last_beat FROM monitors").fetchall(), unacknowledged(
            root, connection
        )
    finally:
        connection.close()


def _why(root: Path, moment: datetime.datetime, monitors: list, waiting: str | None) -> str | None:
    """Why the coordinator of `root` looks down at `moment`, or None: no watcher has beaten for DOWN, which
    catches a root that ended (an Orca restart, a closed terminal), as its watchers end with it, or an inbox
    entry (a lane's report) has waited that long unacknowledged, which catches a root whose process lives but
    cannot act (a usage limit, a sign-in), as its watchers still beat. An entry waits from the later of its
    logging and the start of the watchers beating now, which a root's restart resets (#540), as no root could
    act on it before: a backlog that built while none ran is the new root's to drain. A moment later than
    `moment` was written before the clock was set back, so it shows nothing of now."""
    now, since = clock.iso(moment), clock.iso(moment - datetime.timedelta(seconds=DOWN))

    def seen(at: str | None) -> str:
        return at if at and at <= now else ""

    started = [seen(row["started_at"]) for row in monitors if seen(row["last_beat"]) >= since]
    if not started:
        return f"no watcher has beaten for {clock.span(DOWN)}"
    if waiting and max(seen(waiting), min(started)) < since:
        zone = zoneinfo.ZoneInfo(load(root).timezone)
        return f"an inbox entry has waited unacknowledged since {log.local(waiting, zone)}"
    return None
