"""`steward now`, the current state generated from the cache (DESIGN §3), and `steward pin|unpin`.

After a compaction or a resume, root reads `steward now`, never a summary. It shows the live lanes with their
kind, model and effort, PR, age and phase; the lane slots in use, the memory limit the lanes of every project
on this host share (`[lanes]`) with where it comes from, and the other projects' live lanes; lanes whose
agent exited before it reported done, with why; settled lanes not yet retired, one whose ack left it so with
the step; stopped lanes with the reason their worktree was kept; lanes `handoff --park` parked, each with the
command that starts it again; starts this host left unfinished before `lane.started`, with their worktree;
the open PRs `steward watch github` mirrors, with their head, CI and gate verdict; root's open owner
requests, each with why and the owner's step; open lane questions, marking the lanes that wait for them;
overdue expectations; the watchers, whether each runs, with their last beat; and root's pins.
"""

from __future__ import annotations

import argparse
import collections
import contextvars
import datetime
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import zoneinfo
from collections.abc import Collection, Mapping
from pathlib import Path

from steward import (
    blobs,
    cache,
    cacheingest,
    checks,
    clock,
    config,
    eventread,
    events,
    gitrun,
    lanelive,
    lanemodel,
    lanerecord,
    lanes,
    leaselog,
    log,
    owner,
    shapes,
    watch,
)
from steward.lanes import as_text
from steward.project import resolve, working_dir
from steward.refusals import Refused, parts

LIVE = ("starting", "running", "asked", "sent")  # sent: to another machine, no word of which is here yet
# Where the host says how much memory is available, which the floor is held against (`host_memory`): Linux;
# and macOS, which has no /proc, in pages of the size vm_stat's first line names
MEMINFO = "/proc/meminfo"
VM_STAT = "/usr/bin/vm_stat"
VM_COUNTS = (b"page size of", b"Pages free:", b"Pages inactive:", b"Pages speculative:")
# The part of the host's memory that is the floor while a project sets none (`floor`): what running lanes may
# still grow by is more on a host that holds more of them, so a share of its memory and no size
FLOOR_PART = 8
# The MiB a start keeps for a lane until it is RAMP old (`memory`): over twice the highest peak seen in a
# short sample of lanes, a margin chosen, not measured (#595, DESIGN §2). A project whose lanes run more
# (builds, a dev stack) sets a higher floor
LANE_MB = 2048
RAMP = 30 * 60  # seconds
# While `steward view` renders a page: every text `text` returns, which that page's version is made of.
SHOWN: contextvars.ContextVar[list[str] | None] = contextvars.ContextVar("shown", default=None)


def run(args: argparse.Namespace) -> int:
    environ = dict(os.environ)
    try:
        root = resolve(args.project, environ, working_dir()).root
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
    from steward import githubwatch, heavy, inboxack  # which import gate, lanestart or this module

    unretired = inboxack.unretired(root, connection)
    live, exited, settled, stopped, parked, questions = [], [], [], [], [], []
    for row in rows:
        state = states[row["id"]]
        # A synced lane.started may lack its kind (#483)
        kind = f"{row['kind'] or '-'}  {lanemodel.shown(row)}"
        if row["status"] in LIVE:
            age = _age(now, row["started_at"])
            phase = state.phase if state and state.phase else "-"
            if state and state.exited and state.unread() and row["id"] not in lanerecord.launched(root):
                phase = f"its agent ended with a message unread: {state.exited}"  # none here relaunches it
            if state and (unread := state.unread()):
                phase += f"; unread: {', '.join(message['id'] for message in unread)}"
            if row["status"] == "sent":
                phase = f"no word from {row['host']} in the log here yet"
            live.append(f"{row['id']}  {kind}  {row['status']}  {where(row)}  {age}  {phase}")
        elif row["status"] == "exited":
            exited.append(f"{row['id']}  {kind}  {where(row)}: {state.exited}")
        elif row["status"] == "stopped":
            receipt = shapes.parsed(row["retire_receipt"]) or {}  # a lane.stopped's data
            reason = as_text(receipt.get("reason")) or "-"
            stopped.append(f"{row['id']}  {kind}  {where(row)}: {reason}")
        elif row["status"] == "parked":  # what `steward resume` lists for its re-dispatch (§6.6 step 8)
            # Its head only as steward writes one: a lane can write a park in root's form
            head = (state.parked or {}).get("head") if state else None
            at = f" at {head[:12]}" if isinstance(head, str) and gitrun.SHA.fullmatch(head) else ""
            # A command names a lane id alone: any other id is the log's text, which a lane may write
            named = lanerecord.NAME.fullmatch(row["id"])
            then = (
                f"steward lane redispatch {row['id']}"
                if named
                else "no lane id steward writes, so no command"
            )
            parked.append(
                f"{row['id'] if named else shlex.quote(row['id'])}  {kind}  {where(row)}{at}: {then}"
            )
        else:
            step = f": {inboxack.STEP}" if row["id"] in unretired else ""
            settled.append(f"{row['id']}  {kind}  {row['status']}  {where(row)}{step}")
        for ask, data in state.asks.items() if state and row["status"] in LIVE else ():
            if state.reply_to(ask) is None:
                waiting = " (waiting)" if row["status"] == "asked" and ask == state.open_ask() else ""
                questions.append(f"{row['id']}{waiting}  ask {ask}: {text(root, data.get('question'))}")
    unfinished = [
        f"{lane}  {record['kind']}  {record.get('worktree') or '-'}"
        for lane, record in _unfinished(
            root, {row["id"] for row in connection.execute("SELECT id FROM lanes")}
        ).items()
    ]
    watchers = []
    # Every one, as doctor names them: one that never ran here has no file (#174).
    for name in watch.instances(root):
        row = monitors.get(name)
        beat, pid = (log.local(row["last_beat"], zone), row["pid"]) if row else ("-", "-")
        state = "running" if watch.running(root, name) else "stopped"
        watchers.append(f"{name}  {state}  last beat {beat}  pid {pid}")
    found = {
        "Lease": leaselog.view(connection, zone),
        "Live lanes": live,
        "Lane budget": budget(config.load(root), connection, environ)[0],
        "Heavy runs": heavy.view(root, environ, zone),
        "Exited before done": exited,
        "Settled, not retired": settled,
        "Stopped, worktree kept": stopped,
        "Parked, to re-dispatch": parked,
        "Unfinished starts": unfinished,
        "Open PRs": githubwatch.view(root, connection, now),
        "Failing checks": checks.view(root, connection, zone, "check.alert"),
        "Unchecked checks": checks.view(root, connection, zone, "check.unable"),
        "Owner requests": [
            f"{each['id']}  since {log.local(each['at'], zone)}: {each['need']}; why: {each['why']}; "
            f"step: {each['step']}"
            for each in owner.open_requests(root)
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


def _unfinished(root: Path, logged: Collection[str]) -> dict[str, dict]:
    """This host's starts not among `logged`, the log's lanes read before this reads the records, and not
    retired, by lane id: one under way, or one killed before its `lane.started` (in its checkout, say), which
    logged nothing, so only its launch record names it."""
    return {
        lane: record
        for lane, record in lanerecord.records(root).items()
        if lane not in logged and not record.get("retired")
    }


def budget(
    project: config.Config, connection: sqlite3.Connection, environ: Mapping[str, str]
) -> tuple[list[str], list[str]]:
    """The lane slots in use, then the host's memory limit (`memory`), each a line, as `steward now`, doctor
    and the view show them, the memory available, which changes on every look, last; and why `lane start`
    refuses, if it does."""
    used, full = slots(project, connection)
    shown, low = memory(project, environ)
    return [used, *shown], [why for why in (full, low) if why]


def slots(
    project: config.Config, connection: sqlite3.Connection, besides: str | None = None
) -> tuple[str, str | None]:
    """This host's lane slots in use, a line, and why `lane start` refuses one more past `[lanes] max`, if it
    does. A slot is a live lane's that this host has a launch record of, one it cannot read too, never another
    host's in the log they share (#788), or its unfinished start's (`_unfinished`), but for `besides`, the
    lane a resume stops, whose slot it takes: a start takes its slot as it writes its launch record, under the
    lock it counts under (`startchecks.room`). The log's lanes are read once, before the records, so a start
    logged meanwhile still counts."""
    status = {row["id"]: row["status"] for row in connection.execute("SELECT id, status FROM lanes")}
    live = {lane for lane in lanerecord.launched(project.root) if status.get(lane) in LIVE}
    used = len((live | _unfinished(project.root, status).keys()) - {besides})
    most = project.lanes_max
    if not most:
        return f"{used} lane slots in use on this host, no [lanes] max", None
    full = f"every lane slot on this host is in use ({used} of [lanes] max {most}): wait for one to settle"
    return f"{used} of {most} lane slots in use on this host", full if used >= most else None


def memory(
    project: config.Config, environ: Mapping[str, str], besides: str | None = None
) -> tuple[list[str], str | None]:
    """The limit the lanes of every project on this host share, in lines: the memory a lane starts with at the
    least and where that comes from, the live lanes of the other projects, and the memory available; and why
    `lane start` refuses, if it does: less is available, or it cannot be read. A start leaves the `floor`
    free once its lane, and each one started on the host in the last RAMP (but `besides`, the lane a resume
    stops), has grown to LANE_MB, which no reading shows yet (#595). A lane older than that counts by what it
    uses alone, so one its coordinator left behind keeps nothing for good. A registry that cannot be read
    refuses no start either: the lanes it would name go uncounted, and the line of the other projects says
    so."""
    try:
        available, total = host_memory(environ)
    except Refused as error:
        return [str(error)], str(error)
    host = lanelive.on_host(project.root, environ)
    least, source = floor(project, total)
    young = sum(
        lane != besides
        and lanes.age(lane, (lanerecord.record(root, lane) or {}).get("began"), environ) < RAMP
        for root, lane in host.live
    )
    needs = least + LANE_MB * (1 + young)
    limit = f"a lane starts with {needs} MiB of memory available: a floor of {least} MiB ({source}), "
    limit += f"{LANE_MB} for the lane"
    if young:
        limit += f" and {LANE_MB * young} for {young} started on this host in the last {clock.span(RAMP)}"
    elsewhere = f"live lanes of other projects on this host cannot be told, so none is counted: {host.unread}"
    if host.unread is None:
        found = {**collections.Counter(root for root, _ in host.live), **host.untold}
        named = [f"{root}: {said}" for root, said in found.items() if root != project.root]
        elsewhere = f"live lanes of other projects on this host: {', '.join(named) or 'none'}"
    low = f"the host has {available} MiB of memory available, and {limit}" if available < needs else None
    return [limit, elsewhere, f"{available} MiB of memory available"], low


def floor(project: config.Config, total: int) -> tuple[int, str]:
    """The MiB of available memory lane starts leave free on a host of `total` MiB, and where that comes from:
    `[lanes] min_available_mb`, else a share of this host's, never written to project.toml, which syncs to
    hosts of other sizes."""
    if project.min_available_mb:
        return project.min_available_mb, "[lanes] min_available_mb"
    return total // FLOOR_PART, f"1/{FLOOR_PART} of this host's {total} MiB, no [lanes] min_available_mb"


def host_memory(environ: Mapping[str, str]) -> tuple[int, int]:
    """The host's memory available and in all, in MiB; Refused while it cannot be read. Available as `free`
    and psutil count it, never as free memory alone, which leaves out the cache the kernel gives back, nor
    with swap: Linux's MemAvailable, `free`'s available column; on macOS, vm_stat's pages free, inactive and
    speculative. `STEWARD_MEMINFO` names a file in /proc/meminfo's form to read in its place."""
    given = environ.get("STEWARD_MEMINFO")
    source = given or (VM_STAT if sys.platform == "darwin" else MEMINFO)
    try:
        if source == VM_STAT:
            said = subprocess.run([VM_STAT], capture_output=True).stdout
            found = dict(re.findall(rb"(page size of|Pages \w+:) +(\d+)", said))
            page, *pages = (int(found[key]) for key in VM_COUNTS)
            total = os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
            return page * sum(pages) // 2**20, total // 2**20
        with open(source, "rb") as file:
            found = dict(re.findall(rb"(?m)^(Mem\w+): +(\d+) kB$", file.read()))
        return int(found[b"MemAvailable"]) // 1024, int(found[b"MemTotal"]) // 1024
    except (OSError, ValueError, KeyError) as error:
        why = error.strerror if isinstance(error, OSError) else "no count of available memory"
        raise Refused(
            f"the host's memory cannot be read ({source}: {why}), so the floor lane starts leave free cannot "
            "be checked"
        ) from None


def text(root: Path, value: object) -> str:
    """A field's text, read from its blob when it was moved to one. `steward view` shows it too, and adds it
    to `SHOWN`."""
    try:
        found = blobs.text_of(root, value)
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
    started = clock.aware(started_at)
    return clock.span((now - started).total_seconds()) if started else "-"


def configure_pin(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("text", nargs="+", help="the priority; several words are joined with spaces")


def run_pin(args: argparse.Namespace) -> int:
    environ = dict(os.environ)
    try:
        root = resolve(args.project, environ, working_dir()).root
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
        root = resolve(args.project, environ, working_dir()).root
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
    if not isinstance(data.get("id"), str) or not eventread.ID.fullmatch(data["id"]):  # as `unpin` names it
        return
    if event["kind"] == "pin.added":
        connection.execute(
            "INSERT OR REPLACE INTO pins(id, text) VALUES (?, ?)", (data["id"], as_text(data.get("text")))
        )
    else:
        connection.execute("DELETE FROM pins WHERE id = ?", (data["id"],))


cacheingest.PROJECTIONS["pin.added"] = _project
cacheingest.PROJECTIONS["pin.removed"] = _project
