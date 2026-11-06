"""`steward expect add|close|list` and `steward watch expectations`: what root expects, and by when.

An expectation is met when its lane reports done or its check command succeeds, and overdue once its due time
passes before that; `lane start` opens one per lane ("worker_done by due"). The `expectations` table is their
projection.

A check command runs as the owner, outside any lane's sandbox, so the watcher runs only this host's copy of
it, which `expect add` writes to machine-local state no lane may write. The log and the cache record it too,
but a Codex lane may write both, so a command found only there never runs. Nor may an id found there name
another file: only an id `expect add` could have made leads to a check.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
import os
import re
import sqlite3
import subprocess
import sys
import zoneinfo
from collections.abc import Mapping
from pathlib import Path

from steward import cache, clock, config, events, lanecmd, lanes, log, plain, process, watch
from steward.config import parse_duration
from steward.dispatch import Refused, Written, parts
from steward.lanes import as_text
from steward.project import resolve

CHECK_TIMEOUT = 60  # seconds a check command may run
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
        "--due", required=True, type=_duration, metavar="<duration>", help="when, from now: 90m, 2h, 1d"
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
        root = resolve(args.project, environ, Path.cwd()).root
        return ACTIONS[args.action](root, args, environ)
    except (*lanecmd.ERRORS, ValueError) as error:
        print(
            log.inert(f"steward expect {args.action}: {lanecmd.recordable(*parts(error))}"), file=sys.stderr
        )
        return 1


def _duration(text: str) -> int:
    try:
        return parse_duration(text)
    except ValueError as error:
        raise argparse.ArgumentTypeError(str(error)) from None


def add(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    now = clock.now(environ)
    ident = "exp_" + events.ulid(clock.millis(now))
    lane = lanes.resolve(root, args.lane, owner=False) if args.lane else None  # only for MET
    if lane and lanes.read(root, lane) is None:
        raise Refused(f"no lane {args.lane} in {root}")
    if args.check:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL  # never through a link, here or on the way
        descriptor = events.regular(_check_path(root, ident), flags, 0o600, top=events.local_dir(root))
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            file.write(args.check)
    data = {"id": ident, "lane": lane, "what": args.what, "check": args.check}
    data["due_at"] = clock.iso(now + datetime.timedelta(seconds=args.due))
    subject = lanes.subject(lane) if lane else f"expect:{ident}"
    # Inline, so a label too long for one event is refused rather than shown as a blob reference.
    inline = ("id", "lane", "what", "due_at")
    events.append(
        root, "expect.added", actor="root", subject=subject, data=data, environ=environ, inline=inline
    )
    print(ident)
    return 0


def close(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    with _locked(root):  # never between the watcher's look and its MET or OVERDUE
        state = _state(root, args.id)
        if state is None:
            raise Refused(f"no expectation {args.id}")
        if state != "closed":
            _close(root, environ, args.id, args.reason)
    return 0


def close_lane(root: Path, environ: Mapping[str, str], lane: str) -> None:
    """Close the open and overdue expectations of a lane `lane retire` or a `lane start --resume` stopped, so
    none is OVERDUE later."""
    with _locked(root):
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


def _state(root: Path, ident: str) -> str | None:
    connection = cache.refresh(root)
    try:
        row = connection.execute("SELECT state FROM expectations WHERE id = ?", (ident,)).fetchone()
    finally:
        connection.close()
    return row["state"] if row else None


def _locked(root: Path) -> contextlib.AbstractContextManager[bool]:
    """The lock `expect close` and the watcher's MET or OVERDUE take, reached from `local/` (#227)."""
    judges = "steward cannot take the expectations' lock, so it neither closes nor judges one"
    path = cache.monitors_dir(root) / "expectations.state.lock"
    return watch.locked(path, top=events.local_dir(root), cause=judges)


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


def tick(root: Path, environ: Mapping[str, str]) -> None:
    """MET for an open or overdue expectation whose lane reported done or whose check passes, else OVERDUE
    once for an open one past its due time."""
    now = clock.iso(clock.now(environ))
    connection = cache.refresh(root)
    try:
        rows = connection.execute(
            "SELECT * FROM expectations WHERE state IN ('open', 'overdue') ORDER BY created_at, id"
        ).fetchall()
        done = {
            row["subject"]
            for row in connection.execute(
                f"SELECT subject FROM events WHERE kind = 'lane.done' AND NOT {cache.FENCED}"
            )
        }
    finally:
        connection.close()
    for row in rows:
        # Any error is the expectation's alone, as `watch lanes` judges each lane: a lane may forge one, at a
        # `ts` that sorts it first (#291).
        try:
            met = None
            if row["lane"] and lanes.subject(row["lane"]) in done:
                met = "its lane reported done"
            elif row["check_cmd"] and _passes(root, _check_path(root, row["id"]), environ):
                met = "its check passed"
            # Decided on the state as it is now, under the lock `expect close` takes: a check may run a
            # minute.
            with _locked(root):
                state = _state(root, row["id"])
                what = Written(row["what"])  # a lane may forge it, a few KB long: cut to fit, with no blob
                if met and state in ("open", "overdue"):
                    _write(root, environ, "expect.met", row["id"], plain.fitted('"', what, f'": {met}'))
                elif not met and state == "open" and row["due_at"] and row["due_at"] <= now:
                    text = plain.fitted('"', what, '" was due ', Written(row["due_at"]))
                    _write(root, environ, "expect.overdue", row["id"], text)
        except cache.Busy:
            raise  # the cache's, not the expectation's: every other one would wait for it too
        except Exception as error:
            watch.say(row["id"], error, "expectations")


def _check_path(root: Path, ident: str) -> Path | None:
    """This host's copy of an expectation's check command, beside the watchers' cursors. None for an id that
    `expect add` never makes, such as `/abs/file` or `../x` in a forged line: it would name a lane's file."""
    if not IDENT.fullmatch(ident):
        return None
    return cache.monitors_dir(root) / "checks" / ident


def _passes(root: Path, check: Path | None, environ: Mapping[str, str]) -> bool:
    """Whether this host's copy of the check exits 0; one recorded only in the log or the cache never runs. A
    copy that cannot run, which a hand or a lane wrote, fails its expectation alone, in one line on stderr."""
    if check is None:
        return False
    try:
        command = events.contents(check, top=events.local_dir(root)).decode()
    except FileNotFoundError:
        return False
    except (OSError, ValueError) as error:  # unreadable (`events.contents`), or not UTF-8
        failure = error
    else:
        try:
            with process.group(  # its own group, which a timeout ends whole; once cancelled, raises Cancelled
                ["sh", "-c", command],
                cwd=root,
                env=dict(environ),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,  # the watcher's stdout holds only its lines; stderr stays visible
            ) as child:
                try:
                    return child.wait(timeout=CHECK_TIMEOUT) == 0
                except subprocess.TimeoutExpired:
                    return False
        except (OSError, ValueError) as error:  # a NUL byte, or longer than one argument may be
            failure = error
    text = f"steward watch expectations: {check.name}: its check cannot run: {failure}"
    print(log.shown(text), file=sys.stderr, flush=True)
    return False


def _write(root: Path, environ: Mapping[str, str], kind: str, ident: str, text: str) -> None:
    data = {"id": ident, "text": text}
    events.append(
        root, kind, actor="monitor:expectations", subject=f"expect:{ident}", data=data, environ=environ
    )


watch.WATCHERS["expectations"] = watch.Watcher(
    "OVERDUE once past the due time, MET when the lane reports done or the check passes",
    {"expect.overdue": "OVERDUE", "expect.met": "MET"},
    lambda root, environ, *_: tick(root, environ),
)


# The `expectations` table, projected from the events (DESIGN §3).
def _project(connection: sqlite3.Connection, event: dict) -> None:
    data = event.get("data") if isinstance(event.get("data"), dict) else {}
    ident, kind, at = data.get("id"), event["kind"], as_text(event.get("ts"))
    if not isinstance(ident, str) or not events.ID.fullmatch(ident):  # a forged one, which `_close` names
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
    cache.PROJECTIONS[_kind] = _project
