"""`steward watch relay`, a Claude root's one Monitor (#540): it prints each line the watchers armed for that
root give, from its cursor on, and arms again each of them that stopped (`_rearm`)."""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

from steward import arming, cache, events, lanes, log, safefiles, shapes, watch
from steward.renewal import Renewal

RELAYED = 2.0  # seconds between the relay's reads of the log
RELAY = "relay.cursor"  # the relay's cursor; not `.json`, which names a watcher's file here (`cache`)


def relay(root: Path, environ: dict[str, str], interval: float, renewal: Renewal | None = None) -> int:
    """`steward watch relay`, the one Monitor a Claude root arms (#540): print each line the watchers of this
    host wrote since the relay's cursor, as each prints it, moving the cursor past it once it is printed and
    flushed, until it is stopped. It prints no START, so a re-arm wakes the root for nothing, and takes no
    watcher's lock, only its own, shared, which doctor probes (`watch.relaying`): a re-arm never refuses, and
    two relays at once only repeat a line, with its subject. As it starts, it arms each watcher of its root
    that does not run (`_rearm`), so a re-arm brings back one that stopped. It starts after its cursor
    (`_relay_start`), and goes on with the tool's new code once that is here (`Renewal`), which is no start:
    it arms none then, as `steward handoff` may have stopped them."""
    # the Monitor's end, which between a line and its cursor would repeat that line; first, so no stop takes
    # the signal's default action (#746)
    stopped = watch.stopped()
    renewal = renewal or Renewal()
    local, file = safefiles.local_dir(root), cache.monitors_dir(root) / RELAY
    host = renewal.own.get("host") or events.host_id(root, environ, create=True)
    watchers = {f"monitor:{name}": watch.WATCHERS[name] for name in watch.names()}
    kinds = sorted({watch.LINE, *(kind for watcher in watchers.values() for kind in watcher.tags)})
    cause = "steward cannot take the relay's lock, so it does not run"
    with renewal.lock(root, "relay", cause, shared=True) as lock:
        if renewal.handed is None:
            watch.attempt("relay", lambda: _rearm(root, environ))
        if not (cursor := renewal.own.get("cursor")):
            cursor = _relay_start(root, host, shapes.stored(file, (str, str, str), top=local))

        def tick() -> None:
            nonlocal cursor
            for row in watch.after(root, host, kinds, cursor):
                if stopped():  # the Monitor has ended, maybe before this tick did: no line reaches it now
                    return
                # An event of a watcher's kind by another actor, which a lane may forge: passed over.
                watcher = watchers.get(row["actor"])
                if watcher and (line := watch.line_of(root, watcher, row)):
                    print(log.shown(line), flush=True)
                cursor = [row["hlc"], row["host"], row["id"]]
                safefiles.replace(file, json.dumps(cursor), top=local)

        try:
            while not stopped():
                renewal.go(lock, stopped, host=host, cursor=cursor)
                started = time.monotonic()
                watch.attempt("relay", tick)
                watch.rest(started, interval, stopped)
        except BrokenPipeError:  # the reader is gone: the relay ends
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
    return 0


def _rearm(root: Path, environ: dict[str, str]) -> None:
    """Start each watcher that does not run for this host's last root, while it runs and is a Claude one
    (`arming.claude_root`): one that crashed or stopped since, or a group of checks added since. Each is
    started from a child that ends at once, so it is in no process tree of the relay's, which the end of its
    Monitor ends, and ends with that root (`--parent`). None while `arming.away` says why."""
    if not (armed := arming.claude_root(root)) or arming.away(root, environ):
        return
    if not (down := arming.not_running(root, watch.instances(root))):
        return
    child = os.fork()
    if child == 0:
        try:
            watch.attempt("relay", lambda: arming.start(root, environ, down, "--parent", armed["pid"]))
        finally:
            os._exit(0)
    os.waitpid(child, 0)


def _relay_start(root: Path, host: str, cursor: list[str] | None) -> list[str]:
    """Where a relay starts: at its `cursor`, or later at the `root.started` of the root that followed this
    host's last Codex root, as that one's watchers gave each line until then as an inbox entry (C5), or at the
    log's end while it is the last root; never at a Claude root's start, whose relay may have left lines
    unprinted. With no cursor yet, at this host's last `root.started`, else at the log's end, so the history
    of watchers that printed their own lines is never printed again."""
    connection = cache.refresh(root)
    try:
        later = None  # the start of the root that followed the one at hand
        for row in connection.execute(
            "SELECT * FROM events WHERE host = ? AND kind = 'root.started'"
            " ORDER BY hlc DESC, host DESC, id DESC",
            (host,),
        ):
            at = [row["hlc"], row["host"], row["id"]]
            if not cursor:  # none yet: this host's last root
                return at
            if at <= cursor:
                return cursor
            if lanes.event_data(row).get("agent") == "codex":
                cursor = later
                break
            later = at
        if cursor:
            return cursor
        last = connection.execute(
            "SELECT hlc, host, id FROM events ORDER BY hlc DESC, host DESC, id DESC LIMIT 1"
        )
        found = last.fetchone()
    finally:
        connection.close()
    return list(found) if found else ["", "", ""]
