"""`steward expect add|close|list`, `steward owner request|resolve` and `steward watch expectations`: what
root expects, and by when, and what only the owner can give.

An expectation is met when its lane reports done or its check command succeeds, and overdue once its due time
passes before that; `lane start` opens one per lane ("worker_done by due"). The `expectations` table is their
projection.

An owner request is what root needs that only the owner can give (a secret steward does not hold, a
production write, money), with why and the exact step for the owner (#448). Root records it instead of
asking, works on meanwhile, and the watcher repeats it every REMIND seconds until root resolves it. Each
request, its resolve and its last reminder live in machine-local state no lane may write (`REQUESTS`), the
one record `steward now`, doctor and the watcher read: the log's `owner.*` events, which a Codex lane may
write, are information only, so a lane never puts a step before the owner nor hides one. A lease release
carries each open one's digest to the next machine, whose `resume` takes it from the log (`carry`, `take`).

A check command runs as the owner, outside any lane's sandbox, so the watcher runs only this host's copy of
it, which `expect add` writes to machine-local state no lane may write. The log and the cache record it too,
but a Codex lane may write both, so a command found only there never runs. Nor may an id found there name
another file: only an id `expect add` could have made leads to a check.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import zoneinfo
from collections.abc import Mapping
from pathlib import Path

from steward import cache, clock, config, events, lanes, log, plain, process, watch
from steward.config import parse_duration
from steward.dispatch import Refused, Written, parts
from steward.lanes import as_text
from steward.project import resolve

CHECK_TIMEOUT = 60  # seconds a check command may run
REMIND = 3600  # seconds from an open owner request, or its last reminder, to its next reminder
IDENT = re.compile(f"exp_[{events.CROCKFORD}]{{26}}")  # as `expect add` makes them: never a path
REQUEST_ID = re.compile(f"req_[{events.CROCKFORD}]{{26}}")  # as `owner request` makes them
# In `local/monitors/`, no lane's to write: every owner request of this host's, by `owner request`, `resolve`,
# the reminders and `resume` (`take`), each written whole by rename under the expectations' lock
REQUESTS = "owner.requests"
# `reminder` names the last reminder's event (`remind`)
REQUEST = dict.fromkeys(
    ("id", "need", "why", "step", "at", "reminded_at", "state", "reason", "reminder"), str
)
LOGGED = ("id", "need", "why", "step", "at")  # what `owner.requested` logs of a request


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
    except (*log.ERRORS, ValueError) as error:
        print(log.inert(f"steward expect {args.action}: {log.recordable(*parts(error))}"), file=sys.stderr)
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


def configure_owner(parser: argparse.ArgumentParser) -> None:
    from steward.cli import global_options

    actions = parser.add_subparsers(title="actions", dest="action", metavar="<action>", required=True)
    request = actions.add_parser(
        "request",
        parents=[global_options()],
        help="record what only the owner can give; prints its id",
        description="Record what only the owner can give, instead of asking them. `steward now` and doctor "
        f"show it, and `steward watch expectations` repeats it every {REMIND // 60} minutes until it is "
        "resolved.",
    )
    request.add_argument("--need", required=True, help="what only the owner can give")
    request.add_argument("--why", required=True, help="what it unblocks")
    request.add_argument(
        "--step",
        required=True,
        help="the exact step for the owner, for example \"put the bucket's key in the vault as entry X with "
        '`steward secret set`"',
    )
    resolved = actions.add_parser(
        "resolve",
        parents=[global_options()],
        help="resolve an owner request, given or withdrawn",
        description="Resolve an owner request: the owner gave it, or withdrew it.",
    )
    resolved.add_argument("id", help="the request's id, as `steward owner request` printed it")
    resolved.add_argument("--reason", default="", help="how, for the log")


def run_owner(args: argparse.Namespace) -> int:
    environ = dict(os.environ)
    try:
        root = resolve(args.project, environ, Path.cwd()).root
        with _locked(root):  # never between the watcher's look and its reminder
            found = requests(root)
            if args.action == "request":
                now = clock.now(environ)
                ident = "req_" + events.ulid(clock.millis(now))
                data = {
                    "id": ident,
                    "need": args.need,
                    "why": args.why,
                    "step": args.step,
                    "at": clock.iso(now),
                }
                # Inline, so a request too long for one event is refused, not shown as a blob reference.
                _logged(root, "owner.requested", data, environ, inline=tuple(data))
                _store(root, [*found, {**data, "state": "open"}])
                print(ident)
                return 0
            request = next((each for each in found if each["id"] == args.id), None)
            if request is None:
                raise Refused(f"no owner request {args.id}")
            if request["state"] == "open":
                _logged(root, "owner.resolved", {"id": args.id, "reason": args.reason}, environ)
                request |= {"state": "resolved", "reason": args.reason}
                _store(root, found)
    except (*log.ERRORS, ValueError) as error:
        print(log.inert(f"steward owner {args.action}: {log.recordable(*parts(error))}"), file=sys.stderr)
        return 1
    return 0


def _logged(root: Path, kind: str, data: dict, environ: Mapping[str, str], **how: tuple[str, ...]) -> None:
    subject = f"request:{data['id']}"
    events.append(root, kind, actor="root", subject=subject, data=data, environ=environ, **how)


def requests(root: Path) -> list[dict]:
    """Every owner request this host's record holds (`REQUESTS`), resolved ones too. A hand may write it, so
    an entry counts only with each field of its shape, and an id `owner request` makes."""
    found = events.stored(cache.monitors_dir(root) / REQUESTS, [{}], top=events.local_dir(root)) or []
    return [each for each in found if _shaped(each)]


def _shaped(each: object) -> bool:
    """Whether `each` is an owner request of its shape: each field a string, its id one `owner request`
    makes."""
    return (
        events.fits(each, REQUEST)
        and all(isinstance(each.get(key), str) for key in (*LOGGED, "state"))
        and REQUEST_ID.fullmatch(each["id"]) is not None
    )


def open_requests(root: Path) -> list[dict]:
    """The owner requests not yet resolved, the oldest first: what `steward now`, doctor and the reminders
    show."""
    return sorted(
        (each for each in requests(root) if each["state"] == "open"), key=lambda r: (r["at"], r["id"])
    )


def _store(root: Path, found: list[dict]) -> None:
    events.replace(cache.monitors_dir(root) / REQUESTS, json.dumps(found), top=events.local_dir(root))


def _digest(request: Mapping) -> str:
    """What a lease release carries of an open request (`carry`): the digest of what its event logged."""
    fields = {key: request.get(key) for key in LOGGED}
    return hashlib.sha256(json.dumps(fields, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def carry(root: Path) -> tuple[tuple[str, str], ...]:
    """Each open owner request, with its digest, which a lease release carries to the next machine."""
    return tuple((each["id"], _digest(each)) for each in open_requests(root))


def take(root: Path, carried: tuple[tuple[str, str], ...], released_at: str) -> tuple[list[str], list[str]]:
    """`resume`'s take of the owner requests the release it took over from carried (`carry`), made at
    `released_at`: each one this host's record lacks, from root's `owner.requested` in the log whose digest
    is the carried one, as a lane may forge another; and each open here from before that release that it
    does not carry, resolved elsewhere since, is resolved. A run again finds each as the first left it, and
    one resolved since stays so. Returns the ids taken, and each id under which it skipped an event of
    another shape."""
    wanted = dict(carried)
    with _locked(root):
        found = requests(root)
        known = {each["id"] for each in found}
        connection = cache.refresh(root)
        try:
            rows = [
                (ident, row)
                for ident in wanted.keys() - known
                for row in cache.query(
                    connection, kind="owner.requested", subject=f"request:{ident}", actor="root"
                )
            ]
        finally:
            connection.close()
        taken, skipped = [], []
        for ident, row in rows:
            data = lanes.event_data(row)
            entry = {**{key: data.get(key) for key in LOGGED}, "state": "open"}
            if not _shaped(entry):
                skipped.append(ident)
            elif entry["id"] not in known and _digest(entry) == wanted.get(entry["id"]):
                found.append(entry)
                known.add(entry["id"])
                taken.append(entry["id"])
        for each in found:
            if each["state"] == "open" and each["id"] not in wanted and each["at"] <= released_at:
                each |= {"state": "resolved", "reason": "not open at the lease's release"}
        _store(root, found)
    return taken, skipped


def remind(root: Path, environ: Mapping[str, str]) -> None:
    """OWNER for each open owner request REMIND seconds after it was recorded or last reminded of: an event of
    this watcher's (`expect.reminded`), so the watcher gives it as it gives every line, and a Claude root's
    relay prints it (#540). Its text comes from this host's record alone, never from the log (`_text`): the
    record is stored first, naming the reminder by a fresh key no lane can know ahead, so an event a lane
    logs in its form gives no line, and a lane's copy of a reminder gives no line it did not."""
    now = clock.now(environ)
    due = clock.iso(now - datetime.timedelta(seconds=REMIND))
    with _locked(root):
        found = requests(root)
        reminded = [
            each
            for each in found
            if each["state"] == "open" and (each.get("reminded_at") or each["at"]) <= due
        ]
        for each in reminded:
            each |= {"reminded_at": clock.iso(now), "reminder": events.ulid(clock.millis(now))}
        if reminded:
            _store(root, found)
        for each in reminded:
            data = {"id": each["id"], "reminder": each["reminder"]}
            subject = f"request:{each['id']}"
            events.append(
                root,
                "expect.reminded",
                actor="monitor:expectations",
                subject=subject,
                data=data,
                environ=environ,
            )


def _text(root: Path, row: sqlite3.Row) -> str | None:
    """The text of the expectations watcher's line of `row`: an OWNER line's from this host's record of its
    request (`remind`), only while it is open and names this reminder last; every other line's its event's."""
    if row["kind"] != "expect.reminded":
        return row["text"] or ""
    ident, reminder = row["subject"].partition(":")[2], lanes.event_data(row).get("reminder")
    for each in requests(root) if isinstance(reminder, str) else ():
        if (each["id"], each["state"], each.get("reminder")) == (ident, "open", reminder):
            return plain.fitted(Written(each["need"]), ": ", Written(each["step"]))
    return None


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
    remind(root, environ)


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
    "OVERDUE once past the due time, MET when the lane reports done or the check passes, and OWNER for "
    f"each open owner request every {REMIND // 60} minutes",
    {"expect.overdue": "OVERDUE", "expect.met": "MET", "expect.reminded": "OWNER"},
    lambda root, environ, *_: tick(root, environ),
    text=_text,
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
