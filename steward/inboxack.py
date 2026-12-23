"""What `steward inbox drain --ack` does with a delivery (`acknowledge`): it logs `inbox.acked`, then retires
each lane whose `lane.done` the delivery holds. An ack may be ended at any point of that, by a tool's time
limit, say: every drain first finds the lanes one left so (`unretired`) and retires them too, and `steward
now` and doctor name them until then."""

from __future__ import annotations

import contextlib
import sys
from collections.abc import Mapping
from pathlib import Path

from steward import (
    cache,
    events,
    farlanes,
    inboxlog,
    lanerecord,
    lanerun,
    lanes,
    locks,
    log,
    safefiles,
)
from steward.refusals import Refused, parts

LOCK = "inbox.ack.lock"  # in `local/monitors/`: a drain holds it shared while it acknowledges and retires
STEP = "its done is acknowledged, but it is not retired: `steward inbox drain` retires it, or says why not"


def acknowledge(root: Path, acks: list[str], environ: dict[str, str]) -> None:
    """Log the deliveries `acks` acknowledged, then retire their lanes and those an earlier ack left, one
    lane's refusal said and the next one's retire going on."""
    due = unretired(root)
    cause = "steward cannot take the lock of its acknowledgements, so it acknowledges nothing"
    with locks.locked(_lock(root), top=safefiles.local_dir(root), cause=cause, shared=True):
        for lane in dict.fromkeys([*due, *_acknowledged(root, acks, environ)]):
            try:
                lanerun.retire(root, lane, environ)
            except (*log.ERRORS, ValueError) as error:
                print(log.inert(f"steward lane retire: {log.recordable(*parts(error))}"), file=sys.stderr)


def _acknowledged(root: Path, acks: list[str], environ: Mapping[str, str]) -> list[str]:
    """Log `acks` acknowledged; returns each lane whose done they hold, which the coordinator so processed,
    that this host launched, or sent to another machine, and has not retired, unless a handoff parks it
    (`parking`), whose park retires it. Its retire keeps a tree that holds work, the lane stopped (#544)."""
    if not acks:
        return []
    with contextlib.closing(cache.refresh(root)) as connection:
        known = {
            data["id"]: entries for data, entries in inboxlog.deliveries(root, connection, pending=False)
        }
    if unknown := [delivery for delivery in acks if delivery not in known]:
        raise Refused(f"no delivery {', '.join(unknown)}")
    for start in range(0, len(acks), lanes.BATCH):  # bounded, so each event stays under 4 KB
        data = {"deliveries": acks[start : start + lanes.BATCH]}
        events.append(root, "inbox.acked", actor="root", data=data, environ=environ)
    launched, found = lanerecord.records(root), []
    for row in (row for ident in acks for row in known[ident] if row and row["kind"] == "lane.done"):
        lane = (row["subject"] or "").removeprefix("lane:")
        launch = launched.get(lane, {"retired": farlanes.record(root, lane) is None})
        if not (launch.get("retired") or launch.get("parking")):
            found.append(lane)
    return found


def unretired(root: Path) -> list[str]:
    """Each lane whose done is acknowledged and whose retire an ack was ended before or in, or could not
    begin (Orca did not answer, say), that this host launched or sent to another machine; none while an ack
    runs, which may still retire it. Never one whose retire kept its tree, which is `stopped`, or `kept` on
    another machine whose log is not here yet, nor one a handoff parks."""
    launched = lanerecord.records(root)
    with contextlib.closing(cache.refresh(root)) as connection:
        settled = {
            lanes.subject(lane): lane
            for (lane,) in connection.execute("SELECT id FROM lanes WHERE status IN ('done', 'failed')")
            if launched.get(lane) or farlanes.record(root, lane)
        }
        if not settled:
            return []
        acked = inboxlog.acknowledged(root, connection)
        done = [row["subject"] for row in cache.query(connection, kind="lane.done") if row["id"] in acked]
    found = [settled[subject] for subject in dict.fromkeys(done) if subject in settled]
    cause = "steward cannot read the lock of its acknowledgements, so it cannot tell whether an ack runs"
    if not found or locks.held(_lock(root), top=safefiles.local_dir(root), cause=cause, exclusive=True):
        return []
    # As each is now: an ack that ended since the log was read above retired or stopped its lanes
    return [
        lane
        for lane in found
        if (record := lanerecord.record(root, lane) or farlanes.record(root, lane))
        and not (record.get("parking") or record.get("kept"))
        and lanes.status(root, lane) in ("done", "failed")
    ]


def _lock(root: Path) -> Path:
    return cache.monitors_dir(root) / LOCK
