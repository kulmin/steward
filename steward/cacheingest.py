"""Reading the event logs into the cache (DESIGN §3), on each refresh (`cache.refresh`): the bytes each day
file gained since the last (`ingest`), each valid line as an `events` row SQLite can hold (`_row`), and each
new event projected into the cache's tables in log order by its kind's function (`PROJECTIONS`), a fenced one
never."""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Callable
from pathlib import Path

from steward import cachesearch, clock, eventread, shapes
from steward.refusals import Written

INSERT = "INSERT OR IGNORE INTO events VALUES (?,?,?,?,?,?,?,?,?,?,?,?)"

# Event kind → the function that projects it into the cache's tables (`cache.SCHEMA`). Later slices register
# their kinds; every other kind, including one a newer steward wrote, stays in `events` only.
PROJECTIONS: dict[str, Callable[[sqlite3.Connection, dict], None]] = {}


def ingest(connection: sqlite3.Connection, root: Path, warnings: list[tuple[str, ...]]) -> bool:
    """Read the bytes each file gained since the last refresh, adding a warning per line skipped, as a
    refusal's parts, and each line skipped for its clock alone once this host's clock is within clock.AHEAD
    of it, as one is after its NTP sync (`ahead`). False when a rebuild is needed instead."""
    known = {row["path"]: (row["offset"], row["size"]) for row in connection.execute("SELECT * FROM files")}
    log, physical = eventread.log_dir(root), clock.millis(clock.now(os.environ))
    seen, new = set(), []
    for file in eventread.log_files(root):
        name = file.relative_to(log).as_posix()
        seen.add(name)
        size = file.stat().st_size
        offset, recorded = known.get(name, (0, -1))
        if size < recorded:
            return False
        if size == recorded == offset:
            continue  # nothing unread; a withheld tail is read again, as a hand may rewrite it
        rows, end, first, skipped = [], offset, 0, 0
        for position, (line, after) in enumerate(eventread.complete_lines(root, file, offset), 1):
            end = after
            if line is not None and not line.strip():
                continue
            row = _row(line, physical)
            if row is None:
                if late := _row(line, clock.MAX_WALL):  # skipped for its clock alone
                    start, wall = after - len(line) - 1, clock.Hlc.parse(late[3]).wall
                    connection.execute("INSERT INTO ahead VALUES (?, ?, ?)", (name, start, wall))
                first, skipped = first or position, skipped + 1
                continue
            # A repeated id (synced input) is ignored, so it reaches neither search nor the projections.
            if connection.execute(INSERT, row).rowcount:
                rows.append(row)
        if skipped:  # one warning a file, however many invalid lines; its name is synced, foreign input
            more = f" and {skipped - 1} more" if skipped > 1 else ""
            where = f", line {first} after byte {offset}{more}"
            warnings.append(("steward: skipped an invalid line in ", Written(str(file)), where))
        cachesearch.index(connection, ((row[7], row[0], row[9]) for row in rows if row[9]))
        connection.execute("INSERT OR REPLACE INTO files VALUES (?, ?, ?)", (name, end, max(size, end)))
        new.extend(rows)
    if known.keys() - seen:
        return False
    bound = (physical + clock.AHEAD,)
    due = connection.execute("SELECT path, offset FROM ahead WHERE wall <= ?", bound).fetchall()
    for name, offset in due:
        line, _ = next(eventread.complete_lines(root, log / name, offset), (None, 0))
        row = _row(line, physical)
        if row is not None and connection.execute(INSERT, row).rowcount:
            cachesearch.index(connection, [(row[7], row[0], row[9])] if row[9] else [])
            new.append(row)
    connection.execute("DELETE FROM ahead WHERE wall <= ?", bound)
    projected = sorted(
        (row for row in new if row[7] in PROJECTIONS), key=lambda row: (row[3], row[4], row[0])
    )
    first = (projected[0][3], projected[0][4], projected[0][0]) if projected else None
    if first and first < _last_projected(connection, {row[0] for row in new}):
        return False  # a late event (another host's, just synced) lands before projected ones: replay all
    newest = "SELECT epoch, host FROM lease ORDER BY epoch DESC LIMIT 1"
    under = connection.execute(newest).fetchone() or (0, None)
    for row in projected:
        # fenced (`cache.FENCED`)
        if (row[5] if isinstance(row[5], int) else 0) < under[0] and row[4] != under[1]:
            continue
        PROJECTIONS[row[7]](connection, json.loads(row[11]))
        if row[7].startswith("lease."):
            under = connection.execute(newest).fetchone() or (0, None)
    return True


def _last_projected(connection: sqlite3.Connection, new: set[str]) -> tuple:
    """The (hlc, host, id) of the last event a projection already saw, or () when there is none."""
    kinds = list(PROJECTIONS)
    rows = connection.execute(
        f"SELECT hlc, host, id FROM events WHERE kind IN ({','.join('?' * len(kinds))})"
        " ORDER BY hlc DESC, host DESC, id DESC",
        kinds,
    )
    return next((tuple(row) for row in rows if row[2] not in new), ())


def _row(line: bytes | None, physical: int) -> tuple | None:
    """The `events` row for a log line, or None when it is not one (or None, a line past the bound): an
    invalid line (`eventread.accepted` at this host's wall clock, `physical`), or one SQLite cannot hold.
    Other hosts' lines are foreign input."""
    event = eventread.accepted(line, physical)
    if event is None:
        return None
    data = event.get("data")
    text = data.get("text") if isinstance(data, dict) else None
    try:
        stored = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        # What `log --json` prints: re-encoded here, where a line too deeply nested is skipped, since a
        # reader's stack may decode or encode it no more (#492)
        encoded = json.dumps(event, separators=(",", ":"))
    except RecursionError:  # dumps nests less deeply than loads
        return None
    row = (
        event["id"],
        event.get("v"),
        event.get("ts"),
        event["hlc"],
        event["host"],
        event.get("epoch"),
        event.get("actor"),
        event["kind"],
        event.get("subject"),
        text if isinstance(text, str) else None,
        stored,
        encoded,
    )
    return row if all(map(shapes.bindable, row)) else None
