"""What `steward inbox drain --ack` does with a delivery (`retire`): it marks each lane whose `lane.done` it
holds on this host's own record (`acked`), logs `inbox.acked`, then retires them. An ack may be ended at any
point of that, by a tool's time limit, say: every drain retires the lanes one left so (`unretired`), and
`steward now` and doctor name them until then."""

from __future__ import annotations

import contextlib
import sqlite3
import sys
from collections.abc import Collection, Iterable
from pathlib import Path

from steward import cache, events, farlanes, inboxlog, lanerecord, lanerun, lanes, locks, log, safefiles
from steward.refusals import Refused, parts

LOCK = "inbox.ack.lock"  # in `local/monitors/`: a drain holds it shared while it acknowledges and retires
SETTLED = ("done", "failed")  # a lane's status from its done until its retire
STEP = "its done is acknowledged, but it is not retired: `steward inbox drain` retires it, or says why not"


def retire(root: Path, environ: dict[str, str], acks: list[str], besides: Collection[str] = ()) -> list[str]:
    """Log the deliveries `acks` acknowledged and retire their lanes (`_processed`), or with none given those
    an earlier ack left, but `besides`, one lane's refusal said and the next one's retire going on. Returns
    the lanes. A retire keeps a tree that holds work, the lane stopped (#544)."""
    if acks:
        due = _processed(root, acks)
    else:
        with contextlib.closing(cache.refresh(root)) as connection:
            due = [lane for lane in unretired(root, connection) if lane not in besides]
        if not due:
            return []
    cause = "steward cannot take the lock of its acknowledgements, so it acknowledges and retires nothing"
    lock, top = cache.monitors_dir(root) / LOCK, safefiles.local_dir(root)
    with locks.locked(lock, top=top, cause=cause, shared=True):
        for lane in due if acks else ():  # before the log says so, so that no cut leaves one unmarked
            if lanerecord.record(root, lane):
                lanerecord.update_record(root, lane, acked=True)
            else:
                farlanes.rewrite(root, lane, {"acked": True})
        for start in range(0, len(acks), lanes.BATCH):  # bounded, so each event stays under 4 KB
            data = {"deliveries": acks[start : start + lanes.BATCH]}
            events.append(root, "inbox.acked", actor="root", data=data, environ=environ)
        for lane in due:
            if not acks and lanes.status(root, lane) not in SETTLED:
                continue  # an ack that ended since the look retired it, or kept its tree
            # The log here may not say so yet of one on another machine, but home's record does (#834)
            if not (lanerecord.record(root, lane) or farlanes.record(root, lane) or {}).get("acked"):
                continue
            try:
                lanerun.retire(root, lane, environ)
            except (*log.ERRORS, ValueError) as error:
                print(log.inert(f"steward lane retire: {log.recordable(*parts(error))}"), file=sys.stderr)
    return due


def _processed(root: Path, acks: list[str]) -> list[str]:
    """Each lane whose done the deliveries `acks` hold that this host has a record of (`_records`) and has not
    retired."""
    with contextlib.closing(cache.refresh(root)) as connection:
        known = {
            data["id"]: entries for data, entries in inboxlog.deliveries(root, connection, pending=False)
        }
    if unknown := [delivery for delivery in acks if delivery not in known]:
        raise Refused(f"no delivery {', '.join(unknown)}")
    rows = (row for ident in acks for row in known[ident] if row and row["kind"] == "lane.done")
    found = dict.fromkeys((row["subject"] or "").removeprefix("lane:") for row in rows)
    return [lane for lane, record in _records(root, found).items() if not record.get("retired")]


def unretired(root: Path, connection: sqlite3.Connection) -> list[str]:
    """Each lane an ack marked (`acked`) that is still done or failed, as its retire was ended before or in,
    or could not begin (Orca did not answer, say); none while an ack runs, which may still retire it. By this
    host's record alone, never the log's `inbox.acked`, which a lane may write: a drain stops these lanes.
    `connection` is the caller's, as the viewer's may only read the cache."""
    rows = connection.execute("SELECT id FROM lanes WHERE status IN (?, ?) ORDER BY id", SETTLED)
    records = _records(root, [lane for (lane,) in rows])
    left = [lane for lane, record in records.items() if record.get("acked")]
    lock, top = cache.monitors_dir(root) / LOCK, safefiles.local_dir(root)
    cause = "steward cannot read the lock of its acknowledgements, so it cannot tell whether an ack runs"
    return [] if not left or locks.held(lock, top=top, cause=cause, exclusive=True) else left


def _records(root: Path, found: Iterable[str]) -> dict[str, dict]:
    """This host's record of each lane of `found` that it launched or sent to another machine, but of one a
    handoff parks (`parking`), whose park retires it."""
    launched = lanerecord.records(root)
    records = {lane: launched.get(lane) or farlanes.record(root, lane) for lane in found}
    return {lane: record for lane, record in records.items() if record and not record.get("parking")}
