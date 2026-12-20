"""The lease as the log holds it: the cache's `lease` table, projected from the lease events, the latest lease
it holds (`logged`) and `steward now`'s lines of it (`view`)."""

from __future__ import annotations

import sqlite3
import zoneinfo

from steward import cache, cacheingest, lanes, lease, log


# The `lease` table, projected from the events (DESIGN §3). A fenced event never reaches it
# (`cacheingest.ingest`).
def _project(connection: sqlite3.Connection, event: dict) -> None:
    data = event.get("data") if isinstance(event.get("data"), dict) else {}
    epoch, host = lanes.as_int(data.get("epoch")), lanes.as_text(data.get("host"))
    if epoch is None or host is None:  # a synced line's: foreign input
        return
    if event["kind"] == "lease.released":
        connection.execute(
            "UPDATE lease SET released_at = ? WHERE epoch = ? AND host = ?",
            (lanes.as_text(data.get("released_at")), epoch, host),
        )
    else:
        connection.execute(
            "INSERT OR REPLACE INTO lease VALUES (?, ?, ?, NULL, ?, ?)",
            (
                epoch,
                host,
                lanes.as_text(data.get("taken_at")),
                lanes.as_text(data.get("reason")),
                event["id"],
            ),
        )


def logged(connection: sqlite3.Connection) -> lease.Lease | None:
    """The latest lease the log holds, its highest epoch: `steward now`'s, and `steward alarm`'s while origin
    cannot be read."""
    latest = connection.execute("SELECT * FROM lease ORDER BY epoch DESC LIMIT 1").fetchone()
    if latest is None:
        return None
    return lease.Lease("", *(latest[key] for key in ("host", "epoch", "reason", "taken_at", "released_at")))


def view(connection: sqlite3.Connection, zone: zoneinfo.ZoneInfo) -> list[str]:
    """`steward now`'s lines of the lease: the latest the log holds, then each fenced event."""
    lease = logged(connection)
    if lease is None:
        return []
    fenced = connection.execute(
        f"SELECT *, {cache.UNDER} AS under FROM events WHERE {cache.FENCED} ORDER BY hlc, host, id"
    ).fetchall()
    return [lease.line(zone)] + [
        f"fenced: {log.local(row['ts'], zone)}  {row['host']}  {row['kind']}  {row['subject'] or '-'}: epoch "
        f"{row['epoch']}, written under epoch {row['under']}, never applied"
        for row in fenced
    ]


for _kind in ("lease.taken", "lease.stolen", "lease.released"):
    cacheingest.PROJECTIONS[_kind] = _project
