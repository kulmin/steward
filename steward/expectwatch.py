"""`steward watch expectations`: MET or OVERDUE for each expectation (`expect`), and MET or OWNER for
each open owner request (`owner`), each line given once.

It runs only this host's copy of a check command, as the owner, and gives an owner request's lines from this
host's record alone, never from the log, which a lane may write.
"""

from __future__ import annotations

import contextlib
import datetime
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

from steward import (
    cache,
    children,
    clock,
    events,
    expect,
    lanes,
    log,
    owner,
    safefiles,
    watch,
)
from steward.refusals import Written

CHECK_TIMEOUT = 60  # seconds a check command may run
PASSED = "its check passed"  # the reason of a request the watcher resolves


def _requests_tick(
    root: Path, environ: Mapping[str, str], given: set[str], armed: watch.Armed | None
) -> None:
    """MET for each open owner request whose check passes, which resolves it, then OWNER for each other one
    whose reminder is due (`owner.REMIND`), given here from this host's record alone, never from the log, and
    delivered as `watchcmd._emit` delivers a line (`watch.deliver`), each exactly once whatever single step
    fails (#541). Each line is decided under the lock and stored, with the request's new state, as `pending`
    under a fresh key; delivered outside the lock, as delivering to a Codex root waits on Orca for minutes;
    then cleared under the lock again, kept as the request's `last`, which a Claude root's relay prints from
    (`_lines`). A line whose delivery failed is delivered at the next tick under the same key, which
    `watch.entry` logs as one entry, and one delivered whose clearing failed is not given again by this
    watcher, which remembers its key (`given`)."""
    passed = {
        each["id"]
        for each in owner.open_requests(root)
        if _passes(root, expect.check_path(root, each["id"], owner.REQUEST_ID), environ)
    }
    now = clock.now(environ)
    with expect.locked(root):  # decided on the record as it is now: a check may run a minute
        found = owner.requests(root)
        decided = False
        for each in found:
            if each["state"] != "open" or each.get("pending"):
                continue
            count = each.get("reminders") or 0
            due = clock.iso(now - datetime.timedelta(seconds=owner.REMIND[min(count, len(owner.REMIND) - 1)]))
            if each["id"] in passed:
                text = log.fitted('"', Written(each["need"]), f'": {PASSED}')
                line = f"MET {each['id']} {text}"
                key = events.ulid(clock.millis(now))
                each |= {"state": "resolved", "reason": PASSED, "resolve": [key, "monitor:expectations"]}
            elif (each.get("reminded_at") or each["at"]) <= due:
                text = log.fitted(Written(each["need"]), ": ", Written(each["step"]))
                line = f"OWNER {each['id']} {text}"
                each |= {"reminded_at": clock.iso(now), "reminders": count + 1}
            else:
                continue
            # Under a key no lane can know ahead, as a lane may log an entry of a line (`watch.entry`) under
            # one of its own.
            each["pending"], decided = [events.ulid(clock.millis(now)), line], True
        if decided:
            owner.store(root, found)
    for key, line in (each["pending"] for each in found if each.get("pending")):
        if key not in given:
            watch.deliver(root, line, armed, event=key, actor="monitor:expectations")
            given.add(key)
    with expect.locked(root):
        found = owner.requests(root)
        cleared = set()
        for each in found:
            if each.get("pending") and each["pending"][0] in given:
                cleared.add(each["pending"][0])
                each["last"], each["pending"] = each["pending"], None
        if cleared or any(each.get("resolve") for each in found):
            owner.settle(root, environ, found)
    given -= cleared


def tick(
    root: Path, environ: Mapping[str, str], armed: watch.Armed | None = None, given: set[str] | None = None
) -> None:
    """MET for an open or overdue expectation whose lane reported done or whose check passes, else OVERDUE
    once for an open one past its due time; then the owner requests' lines, of which the watcher remembers
    the keys it gave in `given` (`_requests_tick`), and a lone tick none."""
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
            elif row["check_cmd"] and _passes(root, expect.check_path(root, row["id"]), environ):
                met = "its check passed"
            # Decided on the state as it is now, under the lock `expect close` takes: a check may run a
            # minute.
            with expect.locked(root):
                state = expect.state_of(root, row["id"])
                what = Written(row["what"])  # a lane may forge it, a few KB long: cut to fit, with no blob
                if met and state in ("open", "overdue"):
                    _write(root, environ, "expect.met", row["id"], log.fitted('"', what, f'": {met}'))
                elif not met and state == "open" and row["due_at"] and row["due_at"] <= now:
                    text = log.fitted('"', what, '" was due ', Written(row["due_at"]))
                    _write(root, environ, "expect.overdue", row["id"], text)
        except cache.Busy:
            raise  # the cache's, not the expectation's: every other one would wait for it too
        except Exception as error:
            watch.say(row["id"], error, "expectations")
    _requests_tick(root, environ, set() if given is None else given, armed)


def _lines(root: Path) -> dict[str, str]:
    """Each owner request's OWNER or MET line by its key, pending or the last given (`_requests_tick`), the
    only lines of the watcher's own a Claude root's relay prints (`watch.Watcher.lines`)."""
    given = (
        pair for each in owner.requests(root) for pair in (each.get("pending"), each.get("last")) if pair
    )
    return dict(given)


def _passes(root: Path, check: Path | None, environ: Mapping[str, str]) -> bool:
    """Whether this host's copy of the check exits 0; one recorded only in the log or the cache never runs. A
    copy that cannot run, which a hand or a lane wrote, fails its expectation alone, in one line on stderr."""
    if check is None:
        return False
    try:
        command = safefiles.contents(check, top=safefiles.local_dir(root)).decode()
    except FileNotFoundError:
        return False
    except (OSError, ValueError) as error:  # unreadable (`safefiles.contents`), or not UTF-8
        failure = error
    else:
        try:
            # its own group, which a timeout ends whole; once cancelled, raises Cancelled
            with children.group(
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
    "OVERDUE once past the due time, MET when the lane reports done or the check passes, MET when an open "
    f"owner request's check passes, and OWNER for each other one {owner.SCHEDULE}",
    {"expect.overdue": "OVERDUE", "expect.met": "MET"},
    lambda root, environ, _, given, armed: tick(root, environ, armed, given),
    lambda *_: contextlib.nullcontext(set()),  # the keys of the owner requests' lines it gave
    lines=_lines,
)
