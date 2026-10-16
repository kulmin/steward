"""Lane state: the `lane.*` events of one lane folded into its status, process and messages (DESIGN §2, §3).

Every event of a lane has the subject `lane:<lane id>`. The cache projects them into the `lanes` table for
listing; decisions (relaunch, refuse, wait for a reply) fold the lane's events directly, in log order.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import sqlite3
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from steward import cache, clock, events

TERMINAL = ("done", "failed", "stopped", "retired")
# Kinds only the agent itself writes: one of them after a relaunch shows it read what the relaunch delivered.
AGENT_KINDS = ("lane.heartbeat", "lane.ask", "lane.read", "lane.done", "lane.escalation")
MESSAGE_KINDS = ("lane.reply", "lane.message")
# A relaunch delivers an unacknowledged message again (at least once), but never more than this many times.
MAX_DELIVERIES = 3
BATCH = 50  # message ids per lane.resumed or lane.read, so each event stays under 4 KB


def new_id(environ: Mapping[str, str]) -> str:
    return "lane_" + events.ulid(clock.millis(clock.now(environ)))


def subject(lane: str) -> str:
    return f"lane:{lane}"


def actor(lane: str) -> str:
    return f"lane:{lane}"


def append(
    root: Path, lane: str, kind: str, data: dict, environ: Mapping[str, str], *, by: str, inline: tuple = ()
) -> dict:
    """Write one event of `lane`. `by` is the actor: `root`, or `lane:<id>` (the lane and its supervisor)."""
    return events.append(
        root, kind, actor=by, subject=subject(lane), data=data, environ=environ, inline=inline
    )


@dataclass
class Lane:
    id: str
    started: dict
    status: str = "starting"
    outcome: str | None = None
    pid: int | None = None
    pid_start: str | None = None
    tmux: str | None = None
    session: str | None = None
    exited: bool = False  # the last supervisor wrote lane.exited: nothing runs the agent now
    asks: dict[str, dict] = field(default_factory=dict)  # ask id → its lane.ask data
    messages: dict[str, dict] = field(default_factory=dict)  # lane.reply / lane.message id → event
    read: set[str] = field(default_factory=set)
    deliveries: dict[str, int] = field(default_factory=dict)  # message id → relaunches that delivered it

    def unread(self) -> list[dict]:
        """Replies and messages the agent has not read yet, oldest first."""
        return [event for key, event in self.messages.items() if key not in self.read]

    def reply_to(self, ask: str) -> dict | None:
        return next(
            (event for event in self.messages.values() if event["data"].get("ask") == ask),
            None,
        )

    def open_ask(self) -> str | None:
        """The latest ask that has no reply yet."""
        return next((key for key in reversed(self.asks) if self.reply_to(key) is None), None)


def next_status(status: str, kind: str, data: Mapping) -> str:
    """The status after one event. Settled states only move on to `stopped` or `retired`."""
    if kind == "lane.retired":
        return "retired"
    if kind == "lane.stopped":
        return "retired" if status == "retired" else "stopped"
    if status in TERMINAL:
        return status
    if kind == "lane.done":
        return "done" if data.get("outcome") == "succeeded" else "failed"
    if kind == "lane.refused":  # after lane.started: the agent could not be launched
        return "failed"
    if kind == "lane.ask":
        return "asked"
    if kind in ("lane.heartbeat", "lane.resumed") or (kind == "lane.reply" and status == "asked"):
        return "running"
    return status


def fold(rows: list[sqlite3.Row]) -> Lane | None:
    """The lane described by its events in log order, or None before its `lane.started`."""
    lane, pending = None, []
    for row in rows:
        kind, data = row["kind"], _data(row)
        if kind == "lane.started":
            lane = Lane(id=str(data.get("lane")), started=data)
            continue
        if lane is None:
            continue
        lane.status = next_status(lane.status, kind, data)
        if kind == "lane.done" and lane.outcome is None:
            lane.outcome = data.get("outcome")
        elif kind == "lane.supervisor":
            lane.pid, lane.pid_start, lane.tmux = data.get("pid"), data.get("pid_start"), data.get("tmux")
            lane.exited = False
        elif kind == "lane.exited":
            lane.exited = True
        elif kind == "lane.session":
            lane.session = data.get("session")
        elif kind == "lane.ask":
            lane.asks[row["id"]] = data
        elif kind in MESSAGE_KINDS:
            lane.messages[row["id"]] = {"id": row["id"], "kind": kind, "data": data}
        elif kind == "lane.resumed":
            delivered = [key for key in data.get("delivered", []) if isinstance(key, str)]
            for key in delivered:
                lane.deliveries[key] = lane.deliveries.get(key, 0) + 1
            pending = delivered
        if kind == "lane.read":
            lane.read.update(key for key in data.get("ids", []) if isinstance(key, str))
        if kind in AGENT_KINDS:
            lane.read.update(pending)  # the agent ran again after the relaunch, so it had its stdin
            pending = []
    return lane


def _data(row: sqlite3.Row) -> dict:
    try:
        data = json.loads(row["data"])
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def load(connection: sqlite3.Connection, lane: str) -> Lane | None:
    return fold(cache.query(connection, subject=subject(lane)))


def read(root: Path, lane: str, environ: Mapping[str, str]) -> Lane | None:
    """The lane as the logs hold it now."""
    connection = cache.refresh(root, environ)
    try:
        return load(connection, lane)
    finally:
        connection.close()


def worktrees(root: Path, environ: Mapping[str, str]) -> dict[str, Path]:
    """Lane id → worktree, for every lane not yet retired."""
    connection = cache.refresh(root, environ)
    try:
        rows = connection.execute(
            "SELECT id, worktree_path FROM lanes WHERE status != 'retired' AND worktree_path IS NOT NULL"
        ).fetchall()
    finally:
        connection.close()
    return {row["id"]: Path(row["worktree_path"]) for row in rows}


def at(root: Path, cwd: Path, environ: Mapping[str, str]) -> str | None:
    """The lane whose recorded worktree holds `cwd`, if any."""
    return next((lane for lane, path in worktrees(root, environ).items() if cwd.is_relative_to(path)), None)


def state_dir(root: Path, environ: Mapping[str, str]) -> Path:
    """Machine-local lane state (the lane locks): `~/.local/state/steward/lanes/<project-id>/`."""
    state_home = environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
    return Path(state_home) / "steward" / "lanes" / cache.project_id(root)


@contextlib.contextmanager
def locked(root: Path, lane: str, environ: Mapping[str, str]) -> Iterator[None]:
    """Hold the lane's lock. The supervisor, `lane reply` and `lane send` take it, so a reply never lands
    between the supervisor's last look for unread messages and its `lane.exited`. It lives outside the
    lane's sandbox: the lane's own commands never take it."""
    directory = state_dir(root, environ)
    directory.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(directory / f"{lane}.lock", os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


# The `lanes` table, projected from the events (DESIGN §3).
def _project(connection: sqlite3.Connection, event: dict) -> None:
    data = event.get("data") if isinstance(event.get("data"), dict) else {}
    lane = str(event.get("subject", "")).removeprefix("lane:")
    kind = event["kind"]
    if kind == "lane.started":
        connection.execute(
            "INSERT OR REPLACE INTO lanes(id, host, kind, repo_id, pr, issue, spec_blob, rules, base_ref,"
            " branch, worktree_path, backend, agent, model, effort, session_id, status, started_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'starting',?)",
            (
                lane,
                _text(event.get("host")),
                _text(data.get("kind")),
                _text(data.get("repo")),
                _int(data.get("pr")),
                _int(data.get("issue")),
                _text(data.get("spec")),
                json.dumps(data.get("rules", [])),
                _text(data.get("base")),
                _text(data.get("branch")),
                _text(data.get("worktree")),
                _text(data.get("backend")),
                _text(data.get("agent")),
                _text(data.get("model")),
                _text(data.get("effort")),
                _text(data.get("session")),
                _text(event.get("ts")),
            ),
        )
        return
    row = connection.execute("SELECT status FROM lanes WHERE id = ?", (lane,)).fetchone()
    if row is None:
        return
    if kind == "lane.done" and row["status"] in TERMINAL:
        return  # a settled lane keeps its first outcome
    status = next_status(row["status"], kind, data)
    connection.execute("UPDATE lanes SET status = ? WHERE id = ?", (status, lane))
    if kind == "lane.supervisor":
        connection.execute(
            "UPDATE lanes SET pid = ?, pid_start = ? WHERE id = ?",
            (_int(data.get("pid")), _text(data.get("pid_start")), lane),
        )
    elif kind == "lane.session":
        connection.execute("UPDATE lanes SET session_id = ? WHERE id = ?", (_text(data.get("session")), lane))
    elif kind == "lane.done":
        connection.execute(
            "UPDATE lanes SET outcome = ?, summary = ?, done_at = ? WHERE id = ?",
            (_text(data.get("outcome")), _text(data.get("body")), _text(event.get("ts")), lane),
        )
    elif kind in ("lane.stopped", "lane.retired"):
        connection.execute(
            "UPDATE lanes SET retire_receipt = ?, retired_at = ? WHERE id = ?",
            (
                json.dumps(data),
                _text(event.get("ts")) if kind == "lane.retired" else None,
                lane,
            ),
        )


def _project_expectation(connection: sqlite3.Connection, event: dict) -> None:
    data = event.get("data") if isinstance(event.get("data"), dict) else {}
    if not isinstance(data.get("id"), str):
        return
    connection.execute(
        "INSERT OR REPLACE INTO expectations(id, lane, what, created_at, due_at, state)"
        " VALUES (?,?,?,?,?,'open')",
        (
            data["id"],
            _text(data.get("lane")),
            _text(data.get("what")),
            _text(event.get("ts")),
            _text(data.get("due_at")),
        ),
    )


def _text(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and abs(value) < 2**63 else None


for _kind in (
    "lane.started",
    "lane.supervisor",
    "lane.session",
    "lane.heartbeat",
    "lane.ask",
    "lane.reply",
    "lane.resumed",
    "lane.done",
    "lane.stopped",
    "lane.retired",
    "lane.refused",
):
    cache.PROJECTIONS[_kind] = _project
cache.PROJECTIONS["expect.added"] = _project_expectation
