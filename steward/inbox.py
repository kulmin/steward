"""`steward inbox drain` and `steward watch inbox`: lane reports reach the coordinator as deliveries.

An inbox entry is a lane's `lane.done`, `lane.ask` or `lane.escalation`, or an `inbox.message`: a message in
the coordinator's Orca mailbox that is none of these. The Orca backend first pulls its mailbox into the log
(DESIGN §2), so both backends deliver the same entries. A delivery (`inbox.delivery`) groups the entries no
earlier delivery holds, and stays pending until `inbox drain --ack <delivery>` acknowledges it
(`inbox.acked`): the coordinator acknowledges only what it processed, so a delivery that lands meanwhile is
drained again. Delivery is at least once; the coordinator skips a delivery id it has already handled.

A long text is a blob, which syncs apart from its event: a delivery naming one not here yet is held back, so
the coordinator never acknowledges it unread, and printed by a later drain once it arrived.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sqlite3
import sys
from collections.abc import Mapping
from pathlib import Path

from steward import blobs, cache, clock, config, environment, events, lanecmd, lanes, orca, plain, watch
from steward.dispatch import Refused
from steward.orcabackend import OrcaBackend
from steward.project import resolve

HELP = "drain the lane reports delivered to the coordinator, acknowledging those it processed"
TYPES = {"lane.done": "worker_done", "lane.ask": "question", "lane.escalation": "escalation"}
ENTRY_KINDS = (*TYPES, "inbox.message")
MAILBOX = "unpulled:mailbox"  # the subject of the Orca mailbox's being unreadable


def configure(parser: argparse.ArgumentParser) -> None:
    from steward.cli import global_options

    actions = parser.add_subparsers(title="actions", dest="action", metavar="<action>", required=True)
    drain = actions.add_parser(
        "drain",
        parents=[global_options()],
        help="print every pending delivery, after acknowledging the --ack ones",
        description="Acknowledge each --ack delivery (one you processed), then print every delivery still "
        "pending, each entry under its `DELIVERY <id> <count> <types>` line. Acknowledge only what you "
        "processed: a delivery that arrived since the last drain stays pending and is printed again.",
    )
    drain.add_argument(
        "--ack",
        action="append",
        default=[],
        metavar="<delivery>",
        help="a delivery you processed; may repeat",
    )


def run(args: argparse.Namespace) -> int:
    environ = dict(os.environ)
    try:
        root = resolve(args.project, environ, Path.cwd()).root
        if args.ack:
            connection = cache.refresh(root, environ)
            try:
                known = {data["id"] for data, _ in _deliveries(root, connection, pending=False)}
            finally:
                connection.close()
            unknown = [delivery for delivery in args.ack if delivery not in known]
            if unknown:
                raise Refused(f"no delivery {', '.join(unknown)}")
            for start in range(0, len(args.ack), lanes.BATCH):  # bounded, so each event stays under 4 KB
                acked = {"deliveries": args.ack[start : start + lanes.BATCH]}
                events.append(root, "inbox.acked", actor="root", data=acked, environ=environ)
        for subject, text in deliver(root, environ, actor="root"):
            print(f"steward inbox {args.action}: {subject.partition(':')[2]} {text}", file=sys.stderr)
        connection = cache.refresh(root, environ)
        try:
            pending = _deliveries(root, connection, pending=True)
        finally:
            connection.close()
    except (*lanecmd.ERRORS, ValueError) as error:
        print(f"steward inbox {args.action}: {error}", file=sys.stderr)
        return 1
    for data, entries in pending:
        if None in entries:  # an entry's event syncs apart from the delivery: never acknowledged unseen
            held = f"{data['id']} held back until all its entries sync (drain again)"
            print(f"steward inbox {args.action}: {held}", file=sys.stderr)
            continue
        try:
            described = [_describe(root, row) for row in entries]
        except (blobs.BlobError, OSError) as error:
            held = f"{data['id']} held back until its blob syncs (drain again)"
            print(f"steward inbox {args.action}: {held}: {error}", file=sys.stderr)
            continue
        print(f"DELIVERY {data['id']} {data.get('text', '')}")
        for text in described:
            print("  " + "\n    ".join(text.splitlines()))
    return 0


def deliver(
    root: Path, environ: Mapping[str, str], *, actor: str, interval: float = 0.0
) -> list[tuple[str, str]]:
    """Pull the Orca mailbox into the log when the backend is Orca's (a watcher's pull, given its `interval`,
    waits until the log holds an entry to deliver), then group the entries no delivery holds into deliveries.
    Each step under its own lock, so two pulls never log one message twice and a watcher and a drain never
    deliver one entry twice. A drain never waits for the pull lock, which a watcher keeps (`_pull_lock`).

    When `auto` picks plain while a lane this host launched on Orca is unsettled (in a tmux started from the
    coordinator's Orca terminal, say, whose inherited `ORCA_*` it ignores), returns what that pull misses,
    each as its subject and what to say: never pulling with the inherited variables, it only peeks."""
    directory = cache.monitors_dir(root, environ)
    configured = config.load(root).backend
    chosen, why = environment.backend(configured, environ, root)
    unpulled = []
    if chosen == "orca":
        with _pull_lock(directory / "inbox.pull.lock", watcher=bool(interval)) as alone:
            if alone:
                try:
                    OrcaBackend(root, environ).inbox(interval, lambda: bool(_fresh(root, environ)))
                except Refused as error:  # what the log holds is still delivered
                    print(f"steward: the orca inbox: {error}", file=sys.stderr, flush=True)
    else:
        while _KEPT:  # a watcher whose pull is no longer Orca's (its setting changed) leaves it to a drain
            _KEPT.pop().__exit__(None, None, None)
        if configured == "auto":  # `dispatch.backend = "plain"` asks for no Orca pull, so it misses nothing
            unpulled = _unpulled(root, environ, f"{why}: {orca.in_terminal(environ, root)[1]}")
    with watch.locked(directory / "inbox.deliver.lock"):
        fresh = _fresh(root, environ)
        for start in range(0, len(fresh), lanes.BATCH):  # bounded, so each event stays under 4 KB
            batch = fresh[start : start + lanes.BATCH]
            ident = "d_" + events.ulid(clock.millis(clock.now(environ)))
            types = ",".join(dict.fromkeys(_type(row) for row in batch))
            data = {"id": ident, "entries": [row["id"] for row in batch], "text": f"{len(batch)} {types}"}
            events.append(
                root, "inbox.delivery", actor=actor, subject=f"delivery:{ident}", data=data, environ=environ
            )
    return unpulled


_KEPT: list = []  # the inbox watcher's hold on the Orca pull lock


def _pull_lock(lock: Path, *, watcher: bool):
    """The Orca pull's lock. The watcher keeps it from its first pull until it ends, as the batch each of its
    pulls leaves holds the mailbox until the next pull acknowledges it; a drain takes it only when no other
    holds it. So a drain pulls whenever no Orca watcher runs, beside a plain one too, and never acknowledges
    a watcher's batch."""
    if not watcher:
        return watch.locked(lock, timeout=0)
    if not _KEPT:
        _KEPT.append(watch.locked(lock))
        _KEPT[0].__enter__()
    return contextlib.nullcontext(True)


def _unpulled(root: Path, environ: Mapping[str, str], why: str) -> list[tuple[str, str]]:
    """While a lane this host launched on Orca is unsettled, what the coordinator's Orca mailbox holds that
    no event records, which only a pull from the coordinator's Orca terminal logs: each such message of the
    lanes as `unpulled:<message>`, or the mailbox itself as MAILBOX when it cannot be read."""
    live = _orca_lanes(root, environ)
    if not live:
        return []
    remedy = (
        f"this pull reads the plain backend ({why}); `steward inbox drain` in the coordinator's Orca "
        "terminal at the project root pulls"
    )
    try:
        found = OrcaBackend(root, environ).unpulled()
    except Refused as error:
        text = (
            f"the coordinator's Orca mailbox cannot be read ({error}), so a message of "
            f"{', '.join(live)} that has no event stays there unnamed; {remedy} it"
        )
        return [(MAILBOX, text)]
    return [
        (f"unpulled:{message.id}", f"{lane} {message.type} has no event and is unread in Orca; {remedy} it")
        for lane, message in found
    ]


def _orca_lanes(root: Path, environ: Mapping[str, str]) -> list[str]:
    """The lanes this host's launch records put on Orca that are not settled."""
    launched = {lane for lane, record in lanes.records(root, environ).items() if record["backend"] == "orca"}
    connection = cache.refresh(root, environ)
    try:
        rows = connection.execute(
            f"SELECT id FROM lanes WHERE status NOT IN ({','.join('?' * len(lanes.TERMINAL))}) ORDER BY id",
            lanes.TERMINAL,
        ).fetchall()
    finally:
        connection.close()
    return [row["id"] for row in rows if row["id"] in launched]


def _fresh(root: Path, environ: Mapping[str, str]) -> list[sqlite3.Row]:
    """The entries no delivery holds, in log order."""
    connection = cache.refresh(root, environ)
    try:
        held = {key for data, _ in _deliveries(root, connection, pending=False) for key in data["entries"]}
        return [row for row in _entries(connection) if row["id"] not in held]
    finally:
        connection.close()


def _entries(connection: sqlite3.Connection) -> list[sqlite3.Row]:
    return connection.execute(
        f"SELECT * FROM events WHERE kind IN ({','.join('?' * len(ENTRY_KINDS))}) ORDER BY hlc, host, id",
        ENTRY_KINDS,
    ).fetchall()


def _deliveries(
    root: Path, connection: sqlite3.Connection, *, pending: bool
) -> list[tuple[dict, list[sqlite3.Row | None]]]:
    """Each delivery's data and entries, in log order, None for an entry (or the blob of an over-long entry
    list) not synced here yet; with `pending`, only those not acknowledged."""
    acked = set()
    for row in cache.query(connection, kind="inbox.acked"):
        with contextlib.suppress(blobs.BlobError, OSError):  # its blob not synced yet: nothing acked yet
            acked.update(_list(root, row, "deliveries"))
    entries = {row["id"]: row for row in _entries(connection)}
    found = []
    for row in cache.query(connection, kind="inbox.delivery"):
        data = lanes.event_data(row)
        if isinstance(data.get("id"), str) and not (pending and data["id"] in acked):
            try:
                data["entries"] = _list(root, row, "entries")
                found.append((data, [entries.get(key) for key in data["entries"]]))
            except (blobs.BlobError, OSError):
                data["entries"] = []
                found.append((data, [None]))
    return found


def _list(root: Path, row: sqlite3.Row, key: str) -> list[str]:
    """The strings an event lists under `key`: a synced line's may be anything, and a list too long for its
    line is a blob of its JSON (BlobError or OSError until that blob syncs)."""
    value = lanes.event_data(row).get(key)
    if isinstance(value, str):
        try:
            value = json.loads(plain.text_of(root, value))
        except (ValueError, RecursionError):
            return []
    return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []


def _type(row: sqlite3.Row) -> str:
    return TYPES.get(row["kind"]) or str(lanes.event_data(row).get("type"))


def _describe(root: Path, row: sqlite3.Row) -> str:
    """One entry as the coordinator reads it: the lane, the type, and what it says."""
    data = lanes.event_data(row)
    kind = row["kind"]
    if kind == "inbox.message":
        subject = _text(root, data.get("subject"))
        heading = f"{data.get('lane') or '-'} {data.get('type')} {data.get('message')}: {subject}"
        return f"{heading}\n{_text(root, data.get('body'))}"
    lane = (row["subject"] or "").removeprefix("lane:")
    if kind == "lane.done":
        return f"{lane} worker_done {data.get('outcome')}: {_text(root, data.get('body'))}"
    if kind == "lane.ask":
        ask = data["message"] if isinstance(data.get("message"), str) else row["id"]
        options = _list(root, row, "options")
        choose = f" [{', '.join(options)}]" if options else ""
        return f"{lane} question {ask}: {_text(root, data.get('question'))}{choose}"
    return f"{lane} escalation: {_text(root, data.get('body'))}"


def _text(root: Path, value: object) -> str:
    return plain.text_of(root, value).strip()


def _refuse(root: Path, environ: Mapping[str, str]) -> str | None:
    """Phase 1 has no lease (DESIGN §2): one inbox watcher per project, so none while the log shows one on
    another host that never stopped. This host's is the watcher lock."""
    host = events.host_id(environ)
    connection = cache.refresh(root, environ)
    try:
        rows = connection.execute(
            "SELECT host, kind, ts FROM events WHERE actor = 'monitor:inbox' AND host != ?"
            " AND kind IN ('monitor.started', 'monitor.stopped') ORDER BY hlc, host, id",
            (host,),
        ).fetchall()
    finally:
        connection.close()
    last = {row["host"]: row for row in rows}
    running = [row for row in last.values() if row["kind"] == "monitor.started"]
    if running:
        row = running[0]
        return (
            f"an inbox watcher started on {row['host']} at {row['ts']} and never stopped; stop it there first"
        )
    return None


def _tick(root: Path, environ: dict[str, str], interval: float) -> None:
    """Deliver, and announce each miss once, by this host's watcher events (DESIGN §2), so a re-arm repeats
    none: a message stays announced, and the mailbox's being unreadable until a tick that does not find it
    so (`inbox.readable`)."""
    unpulled = dict(deliver(root, environ, actor="monitor:inbox", interval=interval))
    connection = cache.refresh(root, environ)
    try:
        rows = connection.execute(
            "SELECT subject, kind FROM events WHERE actor = 'monitor:inbox' AND host = ?"
            " AND kind IN ('inbox.unpulled', 'inbox.readable') ORDER BY hlc, host, id",
            (events.host_id(environ),),
        ).fetchall()
    finally:
        connection.close()
    last = {row["subject"]: row["kind"] for row in rows}
    for subject, text in unpulled.items():
        if last.get(subject) != "inbox.unpulled":
            events.append(
                root,
                "inbox.unpulled",
                actor="monitor:inbox",
                subject=subject,
                data={"text": text},
                environ=environ,
            )
    if MAILBOX not in unpulled and last.get(MAILBOX) == "inbox.unpulled":
        events.append(root, "inbox.readable", actor="monitor:inbox", subject=MAILBOX, environ=environ)


watch.WATCHERS["inbox"] = watch.Watcher(
    "DELIVERY lines for lane reports on either backend, and UNPULLED once for an Orca message of a lane that "
    "this watcher cannot pull; read them with `steward inbox drain`",
    {"inbox.delivery": "DELIVERY", "inbox.unpulled": "UNPULLED"},
    _tick,
    _refuse,
)
