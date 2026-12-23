"""The inbox's entries and deliveries as the log holds them (`inbox`): the entries no delivery holds yet
(`fresh`), each delivery with its entries, acknowledged or not (`deliveries`), the entries the coordinator
acknowledged (`acknowledged`), and the oldest it has still to process (`unacknowledged`)."""

from __future__ import annotations

import contextlib
import sqlite3
from pathlib import Path

from steward import blobs, cache, eventread, lanes, shapes

TYPES = {"lane.done": "worker_done", "lane.ask": "question", "lane.escalation": "escalation"}
ENTRY_KINDS = (*TYPES, "inbox.message", "inbox.line")


def fresh(root: Path) -> list[sqlite3.Row]:
    """The entries no delivery holds, in log order."""
    connection = cache.refresh(root)
    try:
        held = {key for data, _ in deliveries(root, connection, pending=False) for key in data["entries"]}
        return [row for row in _entries(connection) if row["id"] not in held]
    finally:
        connection.close()


def _entries(connection: sqlite3.Connection) -> list[sqlite3.Row]:
    return connection.execute(
        f"SELECT * FROM events WHERE kind IN ({','.join('?' * len(ENTRY_KINDS))}) AND NOT {cache.FENCED}"
        " ORDER BY hlc, host, id",
        ENTRY_KINDS,
    ).fetchall()


def deliveries(
    root: Path, connection: sqlite3.Connection, *, pending: bool
) -> list[tuple[dict, list[sqlite3.Row | None]]]:
    """Each delivery's data and entries, in log order, None for an entry (or the blob of an over-long entry
    list) not synced here yet; with `pending`, only those not acknowledged. One whose id steward never makes
    (`eventread.ID`), which a lane may forge, is none, so no ack lists it."""
    acked = set()
    for row in cache.query(connection, kind="inbox.acked"):
        with contextlib.suppress(blobs.BlobError, OSError):  # its blob not synced yet: nothing acked yet
            acked.update(listed(root, row, "deliveries"))
    entries = {row["id"]: row for row in _entries(connection)}
    found = []
    for row in cache.query(connection, kind="inbox.delivery"):
        data = lanes.event_data(row)
        known = isinstance(data.get("id"), str) and eventread.ID.fullmatch(data["id"])
        if known and not (pending and data["id"] in acked):
            try:
                data["entries"] = listed(root, row, "entries")
                found.append((data, [entries.get(key) for key in data["entries"]]))
            except (blobs.BlobError, OSError):
                data["entries"] = []
                found.append((data, [None]))
    return found


def acknowledged(root: Path, connection: sqlite3.Connection) -> set[str]:
    """The id of each entry an acknowledged delivery holds, and no pending one."""
    pending = {key for data, _ in deliveries(root, connection, pending=True) for key in data["entries"]}
    return {
        key for data, _ in deliveries(root, connection, pending=False) for key in data["entries"]
    } - pending


def unacknowledged(root: Path, connection: sqlite3.Connection) -> str | None:
    """When the oldest entry no acknowledged delivery holds was logged, delivered yet or not: what the
    coordinator has still to process (`alarmcheck`)."""
    acked = acknowledged(root, connection)
    return min((row["ts"] for row in _entries(connection) if row["id"] not in acked), default=None)


def listed(root: Path, row: sqlite3.Row, key: str) -> list[str]:
    """The strings an event lists under `key`: a synced line's may be anything, and a list too long for its
    line is a blob of its JSON (BlobError or OSError until that blob syncs)."""
    value = lanes.event_data(row).get(key)
    if isinstance(value, str):
        value = shapes.parsed(blobs.text_of(root, value))
    return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []
