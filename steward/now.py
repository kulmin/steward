"""`steward now`, the current state generated from the cache (DESIGN §3), and `steward pin|unpin`.

After a compaction or a resume, root reads `steward now`, never a summary. It shows the live lanes with their
kind, PR, age and phase; the lane slots in use and the available memory against the floor (`[lanes]`); lanes
whose agent exited before it reported done, with why; settled lanes not yet retired; stopped lanes with the
reason their worktree was kept; lanes `handoff --park` parked, each with the command that starts it again;
starts this host left unfinished before `lane.started`, with their worktree; the open PRs `steward watch
github` mirrors, with their head, CI and gate verdict; root's open owner requests, each with why and the
owner's step; open lane questions, marking the lanes that wait for them; overdue expectations; the watchers,
whether each runs, with their last beat; and root's pins.
"""

from __future__ import annotations

import argparse
import contextvars
import datetime
import os
import shlex
import sqlite3
import sys
import zoneinfo
from collections.abc import Mapping
from pathlib import Path

from steward import blobs, cache, clock, config, dispatch, events, lanes, log, plain, watch
from steward.dispatch import Refused, parts
from steward.lanes import as_text
from steward.project import resolve

LIVE = ("starting", "running", "asked")
MEMINFO = "/proc/meminfo"  # where Linux says how much memory is available, which the floor is held against
# While `steward view` renders a page: every text `text` returns, which that page's version is made of.
SHOWN: contextvars.ContextVar[list[str] | None] = contextvars.ContextVar("shown", default=None)


def run(args: argparse.Namespace) -> int:
    environ = dict(os.environ)
    try:
        root = resolve(args.project, environ, Path.cwd()).root
        zone = zoneinfo.ZoneInfo(config.load(root).timezone)
        connection = cache.refresh(root)
        try:
            found = sections(root, connection, zone, environ)
        finally:
            connection.close()
    except (*log.ERRORS, ValueError) as error:
        print(log.inert(f"steward now: {log.recordable(*parts(error))}"), file=sys.stderr)
        return 1
    show(found)
    return 0


def show(found: dict[str, list[str]]) -> None:
    """Print `sections`' content, each title, then its lines indented, `none` for a section without one:
    `steward now`'s output, and the report `steward resume` ends with."""
    for title, lines in found.items():
        print(title)
        for line in lines or ["none"]:
            print(f"  {line}")
    sys.stdout.flush()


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
    monitors = {row["name"]: row for row in connection.execute("SELECT * FROM monitors")}
    pins = connection.execute("SELECT * FROM pins ORDER BY id").fetchall()
    live, exited, settled, stopped, parked, questions = [], [], [], [], [], []
    for row in rows:
        state = states[row["id"]]
        kind = row["kind"] or "-"  # a synced lane.started may lack it (#483)
        if row["status"] in LIVE:
            age = _age(now, row["started_at"])
            phase = state.phase if state and state.phase else "-"
            live.append(f"{row['id']}  {kind}  {row['status']}  {where(row)}  {age}  {phase}")
        elif row["status"] == "exited":
            exited.append(f"{row['id']}  {kind}  {where(row)}: {state.exited}")
        elif row["status"] == "stopped":
            receipt = events.parsed(row["retire_receipt"]) or {}  # a lane.stopped's data
            reason = as_text(receipt.get("reason")) or "-"
            stopped.append(f"{row['id']}  {kind}  {where(row)}: {reason}")
        elif row["status"] == "parked":  # what `steward resume` lists for its re-dispatch (§6.6 step 8)
            # Its head only as steward writes one: a lane can write a park in root's form
            head = (state.parked or {}).get("head") if state else None
            at = f" at {head[:12]}" if isinstance(head, str) and dispatch.SHA.fullmatch(head) else ""
            # A command names a lane id alone: any other id is the log's text, which a lane may write
            named = lanes.NAME.fullmatch(row["id"])
            then = (
                f"steward lane redispatch {row['id']}"
                if named
                else "no lane id steward writes, so no command"
            )
            parked.append(
                f"{row['id'] if named else shlex.quote(row['id'])}  {kind}  {where(row)}{at}: {then}"
            )
        else:
            settled.append(f"{row['id']}  {kind}  {row['status']}  {where(row)}")
        for ask, data in state.asks.items() if state and row["status"] in LIVE else ():
            if state.reply_to(ask) is None:
                waiting = " (waiting)" if row["status"] == "asked" and ask == state.open_ask() else ""
                questions.append(f"{row['id']}{waiting}  ask {ask}: {text(root, data.get('question'))}")
    # A start killed before its lane.started (in its checkout, say) logged nothing; only its launch record
    # names it.
    started = {row["id"] for row in connection.execute("SELECT id FROM lanes")}
    unfinished = [
        f"{lane}  {record['kind']}  {record.get('worktree') or '-'}"
        for lane, record in lanes.records(root).items()
        if lane not in started and not record.get("retired")
    ]
    from steward import checks, expect, lease, pr  # which import this module

    watchers = []
    # Every one, as doctor names them: one that never ran here has no file (#174).
    for name in watch.instances(root):
        row = monitors.get(name)
        beat, pid = (log.local(row["last_beat"], zone), row["pid"]) if row else ("-", "-")
        state = "running" if watch.running(root, name) else "stopped"
        watchers.append(f"{name}  {state}  last beat {beat}  pid {pid}")
    found = {
        "Lease": lease.view(connection, zone),
        "Live lanes": live,
        "Lane budget": budget(config.load(root), connection)[0],
        "Exited before done": exited,
        "Settled, not retired": settled,
        "Stopped, worktree kept": stopped,
        "Parked, to re-dispatch": parked,
        "Unfinished starts": unfinished,
        "Open PRs": pr.view(root, connection, now),
        "Failing checks": checks.view(root, connection, zone),
        "Owner requests": [
            f"{each['id']}  since {log.local(each['at'], zone)}: {each['need']}; why: {each['why']}; "
            f"step: {each['step']}"
            for each in expect.open_requests(root)
        ],
        "Open lane questions": questions,
        "Overdue expectations": [
            f"{row['id']}  {row['lane'] or '-'}  due {log.local(row['due_at'], zone)}: {row['what']}"
            for row in overdue
        ],
        "Watchers": watchers,
        "Pins": [f"{row['id']}  {row['text']}" for row in pins],
    }
    # A lane writes text shown here (its phase, its exit) and may write its own log.
    return {title: [log.shown(line) for line in lines] for title, lines in found.items()}


def budget(
    project: config.Config, connection: sqlite3.Connection, besides: str | None = None
) -> tuple[list[str], list[str]]:
    """The lane slots in use and the host's available memory against the floor (`[lanes]` in project.toml),
    each a line, as `steward now` and doctor show them; and why `lane start` refuses, if it does. A slot is a
    live lane's, but for `besides`, the lane a resume stops. The memory is read only while a floor is set, as
    the available column of `free`, never its free one, which leaves out the cache the kernel gives back."""
    live = connection.execute(
        f"SELECT count(*) FROM lanes WHERE status IN ({', '.join('?' * len(LIVE))}) AND id IS NOT ?",
        (*LIVE, besides),
    ).fetchone()[0]
    most, floor = project.lanes_max, project.min_available_mb
    shown = [f"{live} of {most} lane slots in use" if most else f"{live} lane slots in use, no [lanes] max"]
    refused = []
    if most and live >= most:
        refused.append(f"every lane slot is in use ({live} live, [lanes] max {most}): wait for one to settle")
    if floor:
        try:
            with open(MEMINFO, "rb") as file:
                available = int(next(line for line in file if line.startswith(b"MemAvailable:")).split()[1])
            available //= 1024
        except (OSError, ValueError, IndexError, StopIteration) as error:  # no /proc on macOS
            said = f"{MEMINFO}: {error.strerror if isinstance(error, OSError) else 'no MemAvailable count'}"
            shown.append(f"available memory unreadable ({said}), floor {floor} MiB")
            refused.append(
                f"the host's available memory cannot be read ({said}), so its floor ([lanes] "
                "min_available_mb) cannot be checked"
            )
        else:
            shown.append(f"{available} MiB of memory available, floor {floor} MiB")
            if available < floor:
                refused.append(
                    f"the host has {available} MiB of memory available, below the floor of {floor} MiB "
                    "([lanes] min_available_mb)"
                )
    return shown, refused


def text(root: Path, value: object) -> str:
    """A field's text, read from its blob when it was moved to one. `steward view` shows it too, and adds it
    to `SHOWN`."""
    try:
        found = plain.text_of(root, value)
    except (blobs.BlobError, OSError):  # a blob syncs apart from its event
        found = "(its text is in a blob not readable here yet)"
    if (shown := SHOWN.get()) is not None:
        shown.append(found)
    return found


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
    except (*log.ERRORS, ValueError) as error:
        print(log.inert(f"steward pin: {log.recordable(*parts(error))}"), file=sys.stderr)
        return 1
    print(ident)
    return 0


def configure_unpin(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("id", help="the pin's id, as `steward pin` printed it")


def run_unpin(args: argparse.Namespace) -> int:
    environ = dict(os.environ)
    try:
        root = resolve(args.project, environ, Path.cwd()).root
        connection = cache.refresh(root)
        try:
            known = connection.execute("SELECT 1 FROM pins WHERE id = ?", (args.id,)).fetchone()
        finally:
            connection.close()
        if known is None:
            raise Refused(f"no pin {args.id}")
        data = {"id": args.id}
        events.append(root, "pin.removed", actor="root", subject=f"pin:{args.id}", data=data, environ=environ)
    except (*log.ERRORS, ValueError) as error:
        print(log.inert(f"steward unpin: {log.recordable(*parts(error))}"), file=sys.stderr)
        return 1
    return 0


# The `pins` table, projected from the events (DESIGN §3).
def _project(connection: sqlite3.Connection, event: dict) -> None:
    data = event.get("data") if isinstance(event.get("data"), dict) else {}
    if not isinstance(data.get("id"), str) or not events.ID.fullmatch(data["id"]):  # as `unpin` names it
        return
    if event["kind"] == "pin.added":
        connection.execute(
            "INSERT OR REPLACE INTO pins(id, text) VALUES (?, ?)", (data["id"], as_text(data.get("text")))
        )
    else:
        connection.execute("DELETE FROM pins WHERE id = ?", (data["id"],))


cache.PROJECTIONS["pin.added"] = _project
cache.PROJECTIONS["pin.removed"] = _project
