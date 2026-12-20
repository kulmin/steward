"""`steward inbox drain`: acknowledge the deliveries the coordinator processed, then print every one still
pending (`inbox`).

A long text is a blob, which syncs apart from its event: a delivery naming one not here yet is held back, so
the coordinator never acknowledges it unread, and printed by a later drain once it arrived.
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from collections.abc import Mapping
from pathlib import Path

from steward import (
    blobs,
    cache,
    events,
    inbox,
    inboxlog,
    lanecmd,
    lanerecord,
    lanes,
    log,
    orca,
    orcaworkers,
    watch,
)
from steward.orca import said
from steward.project import resolve, working_dir
from steward.refusals import Refusal, Refused, parts


def configure(parser: argparse.ArgumentParser) -> None:
    from steward.cli import global_options

    actions = parser.add_subparsers(title="actions", dest="action", metavar="<action>", required=True)
    drain = actions.add_parser(
        "drain",
        parents=[global_options()],
        help="print every pending delivery, after acknowledging the --ack ones",
        description="Acknowledge each --ack delivery (one you processed), retiring each lane whose done it "
        "holds as `steward lane retire` does, then print every delivery still pending, each entry under its "
        "`DELIVERY <id> <count> <types>` line. Acknowledge only what you processed: a delivery that arrived "
        "since the last drain stays pending and is printed again. "
        "--drop a kept Run first, once the terminal that coordinates it is closed.",
    )
    drain.add_argument(
        "--ack",
        action="append",
        default=[],
        metavar="<delivery>",
        help="a delivery you processed; may repeat",
    )
    drain.add_argument(
        "--drop",
        action="append",
        default=[],
        metavar="<run>",
        help="stop pulling a kept Orca Run, losing what it may hold: only once the terminal that coordinates "
        "it is closed, as a drain there logs it (refused in that terminal, or when Orca cannot say which Run "
        "this terminal coordinates); may repeat",
    )


def run(args: argparse.Namespace) -> int:
    environ = dict(os.environ)
    try:
        root = resolve(args.project, environ, working_dir()).root
        if args.ack:
            connection = cache.refresh(root)
            try:
                known = {
                    data["id"]: entries
                    for data, entries in inboxlog.deliveries(root, connection, pending=False)
                }
            finally:
                connection.close()
            unknown = [delivery for delivery in args.ack if delivery not in known]
            if unknown:
                raise Refused(f"no delivery {', '.join(unknown)}")
            for start in range(0, len(args.ack), lanes.BATCH):  # bounded, so each event stays under 4 KB
                acked = {"deliveries": args.ack[start : start + lanes.BATCH]}
                events.append(root, "inbox.acked", actor="root", data=acked, environ=environ)
            # Each lane whose done the coordinator acknowledged it processed, which this host launched and has
            # not retired, is retired, as the coordinator retired it by hand (#544), unless a handoff parks
            # it (`parking`), whose park retires it. Its retire keeps a tree that holds work, the lane
            # stopped, and says so, as `lane retire` does; one lane's refusal is said, and the drain goes on.
            launched = lanerecord.records(root)
            for lane in dict.fromkeys(
                (row["subject"] or "").removeprefix("lane:")
                for ident in args.ack
                for row in known[ident]
                if row and row["kind"] == "lane.done"
            ):
                launch = launched.get(lane, {"retired": True})
                if launch.get("retired") or launch.get("parking"):
                    continue
                try:
                    lanecmd.retire(
                        root, argparse.Namespace(lane=lane, agent_stopped=False, by_hand=False), environ
                    )
                except (*log.ERRORS, ValueError) as error:
                    print(log.inert(f"steward lane retire: {log.recordable(*parts(error))}"), file=sys.stderr)
        for orca_run in args.drop:
            _drop(root, environ, orca_run)
        # While this host's inbox watcher runs it is the mailbox's one consumer: a drain's pull would take
        # what wakes the watcher's wait (`orcainbox.OrcaInbox.inbox`).
        unpulled, _, _ = inbox.deliver(root, environ, actor="root", pull=not watch.running(root, "inbox"))
        for orca_run, why in unpulled.items():
            why = log.recordable(*why)
            print(log.shown(f"steward inbox {args.action}: Orca's Run {orca_run}: {why}"), file=sys.stderr)
        connection = cache.refresh(root)
        try:
            pending = inboxlog.deliveries(root, connection, pending=True)
        finally:
            connection.close()
    except (*log.ERRORS, ValueError) as error:
        print(log.inert(f"steward inbox {args.action}: {log.recordable(*parts(error))}"), file=sys.stderr)
        return 1
    for data, entries in pending:
        if None in entries:  # an entry's event syncs apart from the delivery: never acknowledged unseen
            held = f"{data['id']} held back until all its entries sync (drain again)"
            print(log.shown(f"steward inbox {args.action}: {held}"), file=sys.stderr)
            continue
        try:
            described = [_describe(root, row) for row in entries]
        except (blobs.BlobError, OSError) as error:
            held = f"{data['id']} held back until its blob syncs (drain again)"
            print(
                log.shown(f"steward inbox {args.action}: {held}: {log.recordable(*parts(error))}"),
                file=sys.stderr,
            )
            continue
        print(log.shown(f"DELIVERY {data['id']} {data.get('text', '')}"))
        for text in described:
            print("  " + "\n    ".join(map(log.inert, text.splitlines())))
    return 0


def _drop(root: Path, environ: Mapping[str, str], run: str) -> None:
    """Unkeep `run` on the owner's word, unless this terminal coordinates it, and so can pull what it holds:
    Orca must say which Run this terminal coordinates. Whether the terminal that coordinates it is still open
    nobody can tell here, so that is the owner's to know (`inbox._remedy`). A live lane's Run is pulled kept
    or not, and its last retire keeps it again."""
    if run not in inbox.kept(root):
        raise Refused(f"no kept Run {run}")
    try:
        mine = orcaworkers.current_run(environ, pull=True)
    except orca.OrcaError as error:
        raise Refusal(f"cannot tell whether this terminal can pull Run {run}: ", *said(error)) from None
    if mine == run:
        raise Refused(f"this terminal coordinates Run {run}, so a drain here pulls it")
    inbox.keep(root, run, False)


def _describe(root: Path, row: sqlite3.Row) -> str:
    """One entry as the coordinator reads it: the lane, the type, and what it says; a watcher's line as the
    watcher prints it."""
    data = lanes.event_data(row)
    kind = row["kind"]
    if kind == "inbox.line":
        return _text(root, data.get("line"))
    if kind == "inbox.message":
        subject = _text(root, data.get("subject"))
        heading = f"{data.get('lane') or '-'} {data.get('type')} {data.get('message')}: {subject}"
        return f"{heading}\n{_text(root, data.get('body'))}"
    lane = (row["subject"] or "").removeprefix("lane:")
    if kind == "lane.done":
        return f"{lane} worker_done {data.get('outcome')}: {_text(root, data.get('body'))}"
    if kind == "lane.ask":
        ask = lanes.message_id(row, data)
        options = inboxlog.listed(root, row, "options")
        choose = f" [{', '.join(options)}]" if options else ""
        return f"{lane} question {ask}: {_text(root, data.get('question'))}{choose}"
    return f"{lane} escalation: {_text(root, data.get('body'))}"


def _text(root: Path, value: object) -> str:
    return blobs.text_of(root, value).strip()
