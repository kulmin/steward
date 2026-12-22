"""`steward expect add|close|list`: what root expects, and by when; and what an owner request shares with
an expectation: this host's copy of a check command (`check_path`, `write_check`) and the expectations' lock
(`locked`).

An expectation is met when its lane reports done or its check command succeeds, and overdue once its due time
passes before that; `lane start` opens one per lane ("worker_done by due"). The `expectations` table is their
projection.

`steward watch expectations` says MET and OVERDUE (`expectwatch`), and what only the owner can give is
`steward owner`'s (`owner`).

A check command runs as the owner, outside any lane's sandbox, so the watcher runs only this host's copy of
it, which `expect add` or `owner request` writes to machine-local state no lane may write. The log and the
cache record an expectation's too, but a Codex lane may write both, so a command found only there never runs.
Nor may an id found there name another file: only an id `expect add` could have made leads to a check.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
import os
import re
import sqlite3
import sys
import zoneinfo
from collections.abc import Iterator, Mapping
from pathlib import Path

from steward import (
    cache,
    cacheingest,
    cli,
    clock,
    config,
    eventread,
    events,
    lanerecord,
    lanes,
    locks,
    log,
    safefiles,
    scrub,
)
from steward.config import parse_duration
from steward.lanes import as_text
from steward.project import resolve, working_dir
from steward.refusals import Refused, parts

IDENT = re.compile(f"exp_[{events.CROCKFORD}]{{26}}")  # as `expect add` makes them: never a path


def configure(parser: argparse.ArgumentParser) -> None:
    from steward.cli import global_options

    actions = parser.add_subparsers(title="actions", dest="action", metavar="<action>", required=True)

    def action(name: str, help: str, description: str) -> argparse.ArgumentParser:
        return actions.add_parser(name, parents=[global_options()], help=help, description=description)

    add = action(
        "add",
        "expect something by a due time; prints its id",
        "Expect something by a due time. `steward watch expectations` prints MET once its lane reports done "
        "or its --check command exits 0, and OVERDUE once the due time passes first.",
    )
    add.add_argument("--what", required=True, help='what you expect, for example "#12\'s gate verdict"')
    add.add_argument(
        "--due", required=True, type=duration, metavar="<duration>", help="when, from now: 90m, 2h, 1d"
    )
    add.add_argument("--lane", help="the lane (or Orca dispatch) whose done meets it")
    add.add_argument(
        "--check", metavar="<command>", help="a shell command, run in the project root, that meets it"
    )
    close = action("close", "close an expectation; it prints nothing more", "Close an expectation.")
    close.add_argument("id")
    close.add_argument("--reason", default="", help="why, for the log")
    action("list", "list the open and overdue expectations", "List the open and overdue expectations.")


def run(args: argparse.Namespace) -> int:
    environ = dict(os.environ)
    try:
        root = resolve(args.project, environ, working_dir()).root
        return ACTIONS[args.action](root, args, environ)
    except (*log.ERRORS, ValueError) as error:
        print(log.inert(f"steward expect {args.action}: {log.recordable(*parts(error))}"), file=sys.stderr)
        return 1


def duration(text: str) -> int:
    try:
        return parse_duration(text)
    except ValueError as error:
        raise argparse.ArgumentTypeError(str(error)) from None


def add(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    now = clock.now(environ)
    ident = "exp_" + events.ulid(clock.millis(now))
    lane = lanerecord.resolve(root, args.lane, owner=False) if args.lane is not None else None  # only for MET
    # One sent to another machine has no start here yet
    if lane is not None and lanes.read(root, lane) is None and lanes.status(root, lane) != "sent":
        raise Refused(f"no lane {args.lane} in {root}")
    data = {"id": ident, "lane": lane, "what": args.what, "check": args.check}
    data["due_at"] = clock.iso(now + datetime.timedelta(seconds=args.due))
    subject = lanes.subject(lane) if lane else f"expect:{ident}"
    # Inline, so a label too long for one event is refused rather than shown as a blob reference.
    inline = ("id", "lane", "what", "due_at")
    with write_check(root, check_path(root, ident), args.check):
        events.append(
            root, "expect.added", actor="root", subject=subject, data=data, environ=environ, inline=inline
        )
    print(ident)
    return 0


@contextlib.contextmanager
def write_check(root: Path, path: Path | None, command: str | None) -> Iterator[None]:
    """This host's copy of a check command, if one is given, at its `check_path`, made before the block that
    records its entry and removed when that is refused (#805); a blank one would always pass, and a
    secret-shaped or non-UTF-8 one is refused before the file is made (#801)."""
    if command is None:
        yield
        return
    scrub.check(cli.filled(command, "--check"))
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL  # never through a link, here or on the way
    descriptor = safefiles.regular(path, flags, 0o600, top=safefiles.local_dir(root))
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            file.write(command)
        yield
    except Exception:  # not an interrupt, which may come once the entry is on record
        path.unlink(missing_ok=True)
        raise


def close(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    with locked(root):  # never between the watcher's look and its MET or OVERDUE
        state = state_of(root, args.id)
        if state is None:
            raise Refused(f"no expectation {args.id}")
        if state != "closed":
            _close(root, environ, args.id, args.reason)
    return 0


def close_lane(root: Path, environ: Mapping[str, str], lane: str) -> None:
    """Close the open and overdue expectations of a lane `lane retire` or a `lane start --resume` stopped, so
    none is OVERDUE later."""
    with locked(root):
        connection = cache.refresh(root)
        try:
            rows = connection.execute(
                "SELECT id FROM expectations WHERE lane = ? AND state IN ('open', 'overdue')", (lane,)
            ).fetchall()
        finally:
            connection.close()
        for row in rows:
            _close(root, environ, row["id"], "closed: its lane is stopped")


def _close(root: Path, environ: Mapping[str, str], ident: str, reason: str) -> None:
    data = {"id": ident, "reason": reason}
    events.append(root, "expect.closed", actor="root", subject=f"expect:{ident}", data=data, environ=environ)


def state_of(root: Path, ident: str) -> str | None:
    connection = cache.refresh(root)
    try:
        row = connection.execute("SELECT state FROM expectations WHERE id = ?", (ident,)).fetchone()
    finally:
        connection.close()
    return row["state"] if row else None


def locked(root: Path) -> contextlib.AbstractContextManager[bool]:
    """The lock `expect close` and the watcher's MET or OVERDUE take, reached from `local/` (#227)."""
    judges = "steward cannot take the expectations' lock, so it neither closes nor judges one"
    path = cache.monitors_dir(root) / "expectations.state.lock"
    return locks.locked(path, top=safefiles.local_dir(root), cause=judges)


def list_open(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    zone = zoneinfo.ZoneInfo(config.load(root).timezone)
    connection = cache.refresh(root)
    try:
        rows = connection.execute(
            "SELECT * FROM expectations WHERE state IN ('open', 'overdue') ORDER BY due_at, id"
        ).fetchall()
    finally:
        connection.close()
    for row in rows:
        due = log.local(row["due_at"], zone)
        print(log.shown(f"{row['id']}  {row['state']:<7}  due {due}  {row['lane'] or '-'}  {row['what']}"))
    return 0


ACTIONS = {"add": add, "close": close, "list": list_open}


def check_path(root: Path, ident: str, shape: re.Pattern = IDENT) -> Path | None:
    """This host's copy of the check command of an expectation, or with `owner.REQUEST_ID` of an owner
    request, beside the watchers' cursors. None for an id not of that `shape`, such as `/abs/file` or `../x`
    in a forged line: it would name a lane's file, or a forged expectation an owner request's check."""
    if not shape.fullmatch(ident):
        return None
    return cache.monitors_dir(root) / "checks" / ident


# The `expectations` table, projected from the events (DESIGN §3).
def _project(connection: sqlite3.Connection, event: dict) -> None:
    data = event.get("data") if isinstance(event.get("data"), dict) else {}
    ident, kind, at = data.get("id"), event["kind"], as_text(event.get("ts"))
    if not isinstance(ident, str) or not eventread.ID.fullmatch(ident):  # a forged one, which `_close` names
        return
    if kind == "expect.added":  # the first: a lane's later one under the same id never rewrites it
        connection.execute(
            "INSERT OR IGNORE INTO expectations(id, lane, what, check_cmd, created_at, due_at, state)"
            " VALUES (?,?,?,?,?,?,'open')",
            (
                ident,
                as_text(data.get("lane")),
                as_text(data.get("what")),
                as_text(data.get("check")),
                at,
                as_text(data.get("due_at")),
            ),
        )
    elif kind == "expect.met":
        connection.execute(
            "UPDATE expectations SET state = 'met', met_at = ? WHERE id = ? AND state IN ('open', 'overdue')",
            (at, ident),
        )
    elif kind == "expect.overdue":
        connection.execute(
            "UPDATE expectations SET state = 'overdue' WHERE id = ? AND state = 'open'", (ident,)
        )
    else:
        connection.execute(
            "UPDATE expectations SET state = 'closed', closed_reason = ? WHERE id = ?",
            (as_text(data.get("reason")), ident),
        )


for _kind in ("expect.added", "expect.met", "expect.overdue", "expect.closed"):
    cacheingest.PROJECTIONS[_kind] = _project
