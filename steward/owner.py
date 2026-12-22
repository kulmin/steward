"""`steward owner request|resolve`: what only the owner can give, and this host's record of it.

An owner request is what root needs that only the owner can give (a secret steward does not hold, a
production write, money), with why and the exact step for the owner (#448). Root records it instead of
asking, works on meanwhile, and the watcher repeats it, further apart each time (REMIND), until root resolves
it or the check command it was given passes (#541). Each request, its resolve and its last reminder live in
machine-local state no lane may write (`REQUESTS`), the one record `steward now`, doctor and the watcher
read: the log's `owner.*` events, which a Codex lane may write, are information only, so a lane never puts a
step before the owner nor hides one. A lease release carries each open one's digest to the next machine,
whose `resume` takes it from the log (`carry`, `take`); its check stays on the host where it was given.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from collections.abc import Mapping
from pathlib import Path

from steward import (
    cache,
    clock,
    events,
    expect,
    lanes,
    log,
    safefiles,
    scrub,
    shapes,
)
from steward.project import resolve, working_dir
from steward.refusals import Refused, parts

# Seconds from an open owner request to its first reminder, from that to the second, and between each later
# one: nobody may read root's terminal for days (#541)
REMIND = (3600, 4 * 3600, 24 * 3600)
SCHEDULE = "{} h after it is recorded, {} h after that, then every {} h".format(*(s // 3600 for s in REMIND))
REQUEST_ID = re.compile(f"req_[{events.CROCKFORD}]{{26}}")  # as `owner request` makes them
# In `local/monitors/`, no lane's to write: every owner request of this host's, by `owner request`, `resolve`,
# the reminders and `resume` (`take`), each written whole by rename under the expectations' lock
REQUESTS = "owner.requests"
REQUEST = {
    **dict.fromkeys(("id", "need", "why", "step", "at", "reminded_at", "state", "reason"), str),
    "reminders": range(2**31),  # how many it had; none in a record from before #541
    # The key and text of its OWNER or MET line, decided but not yet given, and the key and actor of its
    # `owner.resolved`, decided but not yet logged: each under a key no lane can know before it is used, so
    # a step that fails is done again under the same key and never twice (`expectwatch._requests_tick`,
    # `settle`)
    "pending": (str, str),
    "resolve": (str, str),
    # The key and text of the last such line it gave, which a Claude root's relay prints
    # (`expectwatch._lines`)
    "last": (str, str),
}
LOGGED = ("id", "need", "why", "step", "at")  # what `owner.requested` logs of a request


def configure(parser: argparse.ArgumentParser) -> None:
    from steward.cli import global_options

    actions = parser.add_subparsers(title="actions", dest="action", metavar="<action>", required=True)
    request = actions.add_parser(
        "request",
        parents=[global_options()],
        help="record what only the owner can give; prints its id",
        description="Record what only the owner can give, instead of asking them. `steward now` and doctor "
        f"show it, and `steward watch expectations` repeats it {SCHEDULE} until it is resolved, by "
        "`steward owner resolve` or once its --check command exits 0.",
    )
    request.add_argument("--need", required=True, help="what only the owner can give")
    request.add_argument("--why", required=True, help="what it unblocks")
    request.add_argument(
        "--step",
        required=True,
        help="the exact step for the owner, for example \"put the bucket's key in the vault as entry X with "
        '`steward secret set`"',
    )
    request.add_argument(
        "--check",
        metavar="<command>",
        help="a shell command, run in the project root, that exits 0 once the owner took the step and not "
        "before, for example `test ! -e <old folder>` after a rename",
    )
    resolved = actions.add_parser(
        "resolve",
        parents=[global_options()],
        help="resolve an owner request, given or withdrawn",
        description="Resolve an owner request: the owner gave it, or withdrew it.",
    )
    resolved.add_argument("id", help="the request's id, as `steward owner request` printed it")
    resolved.add_argument("--reason", default="", help="how, for the log")


def run(args: argparse.Namespace) -> int:
    environ = dict(os.environ)
    try:
        root = resolve(args.project, environ, working_dir()).root
        # never between the watcher's decision of a line and its store, nor its clear
        with expect.locked(root):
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
                if args.check is not None:
                    expect.write_check(root, expect.check_path(root, ident, REQUEST_ID), args.check)
                # Inline, so a request too long for one event is refused, not shown as a blob reference.
                _logged(root, "owner.requested", data, environ, inline=tuple(data))
                store(root, [*found, {**data, "state": "open"}])
                print(ident)
                return 0
            request = next((each for each in found if each["id"] == args.id), None)
            if request is None:
                raise Refused(f"no owner request {args.id}")
            if request["state"] == "open":
                # Refused as its log refuses it, secret-shaped or not UTF-8, before it is stored: a stored
                # resolve the log refuses for good would stop `settle` for every request (#541).
                scrub.check(args.reason)
                key = events.ulid(clock.millis(clock.now(environ)))
                request |= {"state": "resolved", "reason": args.reason, "resolve": [key, "root"]}
                store(root, found)
            settle(root, environ, found)  # again on a retry, which logs it only if it is not yet
    except (*log.ERRORS, ValueError) as error:
        print(log.inert(f"steward owner {args.action}: {log.recordable(*parts(error))}"), file=sys.stderr)
        return 1
    return 0


def _logged(
    root: Path, kind: str, data: dict, environ: Mapping[str, str], actor: str = "root", **how: tuple[str, ...]
) -> None:
    subject = f"request:{data['id']}"
    events.append(root, kind, actor=actor, subject=subject, data=data, environ=environ, **how)


def requests(root: Path) -> list[dict]:
    """Every owner request this host's record holds (`REQUESTS`), resolved ones too. A hand may write it, so
    an entry counts only with each field of its shape, and an id `owner request` makes."""
    found = shapes.stored(cache.monitors_dir(root) / REQUESTS, [{}], top=safefiles.local_dir(root)) or []
    return [each for each in found if _shaped(each)]


def _shaped(each: object) -> bool:
    """Whether `each` is an owner request of its shape: each field a string, its id one `owner request`
    makes."""
    return (
        shapes.fits(each, REQUEST)
        and all(isinstance(each.get(key), str) for key in (*LOGGED, "state"))
        and REQUEST_ID.fullmatch(each["id"]) is not None
    )


def open_requests(root: Path) -> list[dict]:
    """The owner requests not yet resolved, the oldest first: what `steward now`, doctor and the reminders
    show."""
    return sorted(
        (each for each in requests(root) if each["state"] == "open"), key=lambda r: (r["at"], r["id"])
    )


def store(root: Path, found: list[dict]) -> None:
    safefiles.replace(cache.monitors_dir(root) / REQUESTS, json.dumps(found), top=safefiles.local_dir(root))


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
    with expect.locked(root):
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
        store(root, found)
    return taken, skipped


def settle(root: Path, environ: Mapping[str, str], found: list[dict]) -> None:
    """Log `owner.resolved` for each request of `found` whose resolve is not logged yet (`resolve`), unless
    the log holds it under its key already, then store `found`: under the expectations' lock, so a resolve
    whose log write or store failed, by `owner resolve` or the watcher, is logged at the next try, by either,
    and never twice."""
    owed = [each for each in found if each.get("resolve")]
    connection = cache.refresh(root)
    try:
        logged = {
            lanes.event_data(row).get("key")
            for each in owed
            for row in cache.query(connection, kind="owner.resolved", subject=f"request:{each['id']}")
        }
    finally:
        connection.close()
    for each in owed:
        key, actor = each["resolve"]
        if key not in logged:
            data = {"id": each["id"], "reason": each["reason"], "key": key}
            _logged(root, "owner.resolved", data, environ, actor)
        each["resolve"] = None
    store(root, found)
