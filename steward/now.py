"""`steward now`, the current state generated from the cache (DESIGN §3), and `steward pin|unpin`.

After a compaction or a resume, root reads `steward now`, never a summary. It shows the live lanes with their
kind, PR, age and phase; lanes whose agent exited before it reported done, with why; settled lanes not yet
retired; stopped lanes with the reason their worktree was kept; starts this host left unfinished before
`lane.started`, with their worktree; open lane questions, marking the lanes that wait for them; overdue
expectations; the watchers with their last beat; and root's pins.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import sqlite3
import sys
import zoneinfo
from collections.abc import Mapping
from pathlib import Path

from steward import blobs, cache, clock, config, events, lanecmd, lanes, log, plain
from steward.dispatch import Refused
from steward.lanes import as_text
from steward.project import resolve

HELP = "show the current state: lanes, questions, expectations, watchers and pins"
PIN_HELP = "pin a current priority, shown by `steward now`; prints its id"
UNPIN_HELP = "remove a pin"
LIVE = ("starting", "running", "asked")


def run(args: argparse.Namespace) -> int:
    environ = dict(os.environ)
    try:
        root = resolve(args.project, environ, Path.cwd()).root
        zone = zoneinfo.ZoneInfo(config.load(root).timezone)
        connection = cache.refresh(root, environ)
        try:
            found = sections(root, connection, zone, environ)
        finally:
            connection.close()
    except (*lanecmd.ERRORS, ValueError) as error:
        print(f"steward now: {error}", file=sys.stderr)
        return 1
    for title, lines in found.items():
        print(title)
        for line in lines or ["none"]:
            print(f"  {line}")
    return 0


def sections(
    root: Path, connection: sqlite3.Connection, zone: zoneinfo.ZoneInfo, environ: Mapping[str, str]
) -> dict[str, list[str]]:
    """The `steward now` content: each section's title and its lines. `steward view` shows it too."""
    now = clock.now(environ)
    rows = connection.execute(
        "SELECT * FROM lanes WHERE status != 'retired' ORDER BY started_at, id"
    ).fetchall()
    states = {row["id"]: lanes.load(connection, row["id"]) for row in rows}
    overdue = connection.execute(
        "SELECT * FROM expectations WHERE state = 'overdue' ORDER BY due_at, id"
    ).fetchall()
    monitors = connection.execute("SELECT * FROM monitors ORDER BY name").fetchall()
    pins = connection.execute("SELECT * FROM pins ORDER BY id").fetchall()
    live, exited, settled, stopped, questions = [], [], [], [], []
    for row in rows:
        state = states[row["id"]]
        if row["status"] in LIVE:
            age = _age(now, row["started_at"])
            phase = state.phase if state and state.phase else "-"
            live.append(f"{row['id']}  {row['kind']}  {row['status']}  {where(row)}  {age}  {phase}")
        elif row["status"] == "exited":
            exited.append(f"{row['id']}  {row['kind']}  {where(row)}: {state.exited}")
        elif row["status"] == "stopped":
            reason = json.loads(row["retire_receipt"] or "{}").get("reason")
            stopped.append(f"{row['id']}  {row['kind']}  {where(row)}: {reason}")
        else:
            settled.append(f"{row['id']}  {row['kind']}  {row['status']}  {where(row)}")
        for ask, data in state.asks.items() if state and row["status"] in LIVE else ():
            if state.reply_to(ask) is None:
                waiting = " (waiting)" if row["status"] == "asked" and ask == state.open_ask() else ""
                question = " ".join(text(root, data.get("question")).split())
                questions.append(f"{row['id']}{waiting}  ask {ask}: {question}")
    # A start killed before its lane.started (in setup, say) logged nothing; only its launch record names it.
    started = {row["id"] for row in connection.execute("SELECT id FROM lanes")}
    unfinished = [
        f"{lane}  {record['kind']}  {record.get('worktree') or '-'}"
        for lane, record in lanes.records(root, environ).items()
        if lane not in started and not record.get("retired")
    ]
    found = {
        "Live lanes": live,
        "Exited before done": exited,
        "Settled, not retired": settled,
        "Stopped, worktree kept": stopped,
        "Unfinished starts": unfinished,
        "Open lane questions": questions,
        "Overdue expectations": [
            f"{row['id']}  {row['lane'] or '-'}  due {log.local(row['due_at'], zone)}: {row['what']}"
            for row in overdue
        ],
        "Watchers": [
            f"{row['name']}  last beat {log.local(row['last_beat'], zone)}  pid {row['pid']}"
            for row in monitors
        ],
        "Pins": [f"{row['id']}  {row['text']}" for row in pins],
    }
    # Each on one line: a lane writes text shown here (its phase, its exit) and may write its own log, so a
    # line break in it must never add a line or a section root takes for steward's.
    return {
        title: [" ".join(filter(None, map(str.strip, line.splitlines()))) for line in lines]
        for title, lines in found.items()
    }


def text(root: Path, value: object) -> str:
    """A field's text, read from its blob when it was moved to one. `steward view` shows it too."""
    try:
        return plain.text_of(root, value)
    except (blobs.BlobError, OSError):  # a blob syncs apart from its event
        return "(its text is in a blob not readable here yet)"


def where(row: sqlite3.Row) -> str:
    """Where a lane works: its PR, else its branch."""
    return f"PR #{row['pr']}" if row["pr"] else row["branch"] or "-"


def _age(now: datetime.datetime, started_at: object) -> str:
    """How long ago a lane started, or `-` for a time a synced line left missing, malformed or naive."""
    try:
        started = datetime.datetime.fromisoformat(str(started_at))
    except ValueError:
        return "-"
    return clock.span((now - started).total_seconds()) if started.tzinfo else "-"


def configure_pin(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("text", nargs="+", help="the priority; several words are joined with spaces")


def run_pin(args: argparse.Namespace) -> int:
    environ = dict(os.environ)
    try:
        root = resolve(args.project, environ, Path.cwd()).root
        ident = "pin_" + events.ulid(clock.millis(clock.now(environ)))
        data = {"id": ident, "text": " ".join(args.text)}
        # Inline, so a pin too long for one event is refused rather than shown as a blob reference.
        inline = ("id", "text")
        events.append(
            root, "pin.added", actor="root", subject=f"pin:{ident}", data=data, environ=environ, inline=inline
        )
    except (*lanecmd.ERRORS, ValueError) as error:
        print(f"steward pin: {error}", file=sys.stderr)
        return 1
    print(ident)
    return 0


def configure_unpin(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("id", help="the pin's id, as `steward pin` printed it")


def run_unpin(args: argparse.Namespace) -> int:
    environ = dict(os.environ)
    try:
        root = resolve(args.project, environ, Path.cwd()).root
        connection = cache.refresh(root, environ)
        try:
            known = connection.execute("SELECT 1 FROM pins WHERE id = ?", (args.id,)).fetchone()
        finally:
            connection.close()
        if known is None:
            raise Refused(f"no pin {args.id}")
        data = {"id": args.id}
        events.append(root, "pin.removed", actor="root", subject=f"pin:{args.id}", data=data, environ=environ)
    except (*lanecmd.ERRORS, ValueError) as error:
        print(f"steward unpin: {error}", file=sys.stderr)
        return 1
    return 0


# The `pins` table, projected from the events (DESIGN §3).
def _project(connection: sqlite3.Connection, event: dict) -> None:
    data = event.get("data") if isinstance(event.get("data"), dict) else {}
    if not isinstance(data.get("id"), str):
        return
    if event["kind"] == "pin.added":
        connection.execute(
            "INSERT OR REPLACE INTO pins(id, text) VALUES (?, ?)", (data["id"], as_text(data.get("text")))
        )
    else:
        connection.execute("DELETE FROM pins WHERE id = ?", (data["id"],))


cache.PROJECTIONS["pin.added"] = _project
cache.PROJECTIONS["pin.removed"] = _project
