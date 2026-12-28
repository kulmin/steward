"""Lane state: the `lane.*` events of one lane folded into its status, process and messages (DESIGN §2, §3).

Every event of a lane has the subject `lane:<lane id>`. The cache projects them into the `lanes` table for
listing (`lanetable`); decisions (relaunch, refuse, wait for a reply) fold the lane's events directly, in log
order. No owner-side action takes its target from them, but from this host's launch record of the lane
(`lanerecord`).
"""

from __future__ import annotations

import contextlib
import functools
import math
import re
import sqlite3
from collections.abc import Mapping
from pathlib import Path

from steward import cache, clock, eventread, events, shapes
from steward.config import PR_READERS
from steward.refusals import Refused

TERMINAL = ("done", "failed", "stopped", "retired", "parked")
# Kinds only the agent itself writes: one of them after a relaunch shows it read what the relaunch delivered.
AGENT_KINDS = ("lane.heartbeat", "lane.ask", "lane.read", "lane.done", "lane.escalation")
MESSAGE_KINDS = ("lane.reply", "lane.message")
# Kinds that count only from root, which parks, redispatches and sends lanes: one of a lane's actor is no
# event, so a lane never makes itself parked, nor another lane started in its place (DESIGN §2)
ROOT_KINDS = ("lane.parked", "lane.redispatched", "lane.sent")
# A relaunch delivers an unacknowledged message again (at least once), but never more than this many times.
MAX_DELIVERIES = 3
ID = re.compile(f"lane_[{events.CROCKFORD}]{{26}}")  # a lane id as `new_id` makes it
BATCH = 50  # message ids per lane.resumed or lane.read, so each event stays under 4 KB


def new_id(environ: Mapping[str, str]) -> str:
    return "lane_" + events.ulid(clock.millis(clock.now(environ)))


def age(lane: str, began: int | None, environ: Mapping[str, str]) -> float:
    """Seconds between now and the lane's start on this machine, `began` on its launch record, whichever is
    first, so one dated ahead by a clock set back since is no longer young than any other. A record from
    before #779 holds none: the time its id holds (`new_id`), or inf for no id of steward's."""
    if began is None:
        if not ID.fullmatch(lane):
            return math.inf
        stamp = lane.removeprefix("lane_")[:10]
        began = functools.reduce(lambda value, digit: value * 32 + events.CROCKFORD.index(digit), stamp, 0)
    return abs(clock.millis(clock.now(environ)) - began) / 1000


def subject(lane: str) -> str:
    return f"lane:{lane}"


def actor(lane: str | None) -> str:
    """Who an event is logged by: `lane`, or `root` when the caller is none. Every writer that logs for its
    caller takes its actor from here, and that actor decides whether the write may make the host id
    (`events.append`)."""
    return f"lane:{lane}" if lane else "root"


def append(
    root: Path, lane: str, kind: str, data: dict, environ: Mapping[str, str], *, by: str, **options
) -> dict:
    """Write one event of `lane`. `by` is the actor: `root`, or `lane:<id>` (the lane and its supervisor);
    `options` are `events.append`'s `inline` and `contents`."""
    return events.append(root, kind, actor=by, subject=subject(lane), data=data, environ=environ, **options)


class Lane:
    """A lane as its events left it, from its `lane.started` (`started`) on."""

    def __init__(self, id: str, started: dict) -> None:
        self.id, self.started = id, started
        self.status = "starting"
        self.outcome: str | None = None
        self.pid: int | None = None
        self.pid_start: str | None = None
        self.tmux: str | None = None
        self.session: str | None = None
        # Orca: lane.dispatched's task, dispatch, Run and the worker's terminal
        self.dispatch: str | None = None
        self.task: str | None = None
        self.run: str | None = None
        self.terminal: str | None = None
        # Why the last launch's agent exited, while the lane is `exited` or `asked` since: nothing runs it.
        self.exited: str | None = None
        # The latest launch's exit, its event id and why, when its agent could not start
        # (`plainsupervise.unstarted`).
        self.unstarted: tuple[str, str] | None = None
        # Whether the latest launch is a relaunch whose supervisor recorded neither `lane.resumed` nor
        # `lane.exited` yet: one that ended so counts as one whose agent could not start
        # (`plainrelaunch.relaunch`).
        self.relaunching = False
        self.phase: str | None = None  # the last heartbeat's
        self.parked: dict | None = None  # its `lane.parked` data: what `steward lane redispatch` starts again
        # Ids are the event's own, or under Orca the Orca message id the event names in `message`.
        self.asks: dict[str, dict] = {}  # ask id → its lane.ask data
        self.messages: dict[str, dict] = {}  # lane.reply / lane.message id → event
        self.read: set[str] = set()
        self.checked: set[str] = set()  # those here by its last `lane check`, which logs its whole mailbox
        self.seen: set[str] = set()  # Orca message ids some event of the lane already records
        self.deliveries: dict[str, int] = {}  # message id → relaunches that delivered it

    def unread(self) -> list[dict]:
        """Replies and messages the agent has not read yet, oldest first."""
        return [event for key, event in self.messages.items() if key not in self.read]

    def through(self, message: object) -> list[str]:
        """The ids of its replies and messages up to `message`, oldest first, or none when it is not one."""
        ids = list(self.messages)
        return ids[: ids.index(message) + 1] if message in ids else []

    def deliverable(self) -> list[dict]:
        """The unread ones a relaunch may still deliver: each at most MAX_DELIVERIES times."""
        return [
            message for message in self.unread() if self.deliveries.get(message["id"], 0) < MAX_DELIVERIES
        ]

    def reply_to(self, ask: str) -> dict | None:
        return next(
            (event for event in self.messages.values() if event["data"].get("ask") == ask),
            None,
        )

    def given(self, ident: str | None) -> str | None:
        """The reply or message its home sent under `ident`, new for each, once it is here (`plain`)."""
        return next(
            (key for key, event in self.messages.items() if ident and event["data"].get("given") == ident),
            None,
        )

    def open_ask(self) -> str | None:
        """The latest ask that has no reply yet."""
        return next((key for key in reversed(self.asks) if self.reply_to(key) is None), None)


def next_status(status: str, kind: str, data: Mapping, asking: bool = False) -> str:
    """The status after one event, `asking` when the lane has an open ask. Settled states only move on to
    `stopped` or `retired`; a lane `handoff --park` retired is `parked` until a redispatch starts it again."""
    if kind in ("lane.retired", "lane.redispatched"):
        return "retired"
    if kind == "lane.parked":
        return "parked"
    if kind == "lane.stopped":
        return "retired" if status == "retired" else "stopped"
    if status in TERMINAL:
        return status
    if kind == "lane.done":
        return "done" if data.get("outcome") == "succeeded" else "failed"
    if kind == "lane.refused":  # after lane.started: the agent could not be launched
        return "failed"
    if kind == "lane.exited":  # nothing runs an agent that did not report done; one that waits for a reply
        return "asked" if asking else "exited"
    if kind == "lane.ask":
        return "asked"
    if kind in ("lane.heartbeat", "lane.resumed") or (kind == "lane.reply" and status == "asked"):
        return "running"
    return status


def fold(rows: list[sqlite3.Row]) -> Lane | None:
    """The lane described by its events in log order, or None before its `lane.started`. Its id is the
    events' subject, the lane they were read for, never a `lane` a lane wrote into its `lane.started`."""
    lane, pending, ran = None, [], None  # ran: the last agent's exit, while the lane is exited
    for row in rows:
        kind, data = row["kind"], event_data(row)
        if kind in ROOT_KINDS and row["actor"] != "root":
            continue
        if kind == "lane.started":
            lane = Lane(id=str(row["subject"]).removeprefix("lane:"), started=data)
            continue
        if lane is None:
            continue
        key = message_id(row, data)
        if isinstance(data.get("message"), str):
            lane.seen.add(data["message"])
        lane.status = next_status(lane.status, kind, data, kind == "lane.exited" and bool(lane.open_ask()))
        if kind == "lane.done" and lane.outcome is None:
            lane.outcome = data.get("outcome")
        elif kind == "lane.supervisor":  # a launch, so an earlier one's agent that could not start is past
            lane.pid, lane.pid_start, lane.tmux = data.get("pid"), data.get("pid_start"), data.get("tmux")
            lane.unstarted, lane.relaunching = None, data.get("relaunch") is True
        elif kind == "lane.exited":  # the agent's own error, else why the supervisor did not relaunch it
            error = as_text(data.get("error"))
            detail = error or as_text(data.get("reason")) or "-"
            code = as_int(data.get("code"))
            if code is None:  # a relaunch that ran no agent: the last agent's exit still holds
                lane.unstarted = (row["id"], error) if error else None
                lane.exited = "; ".join(filter(None, (ran, f"not relaunched: {detail}")))
            else:
                ran = lane.exited = f"its agent exited {code}: {detail}"
        elif kind == "lane.session":
            lane.session = data.get("session")
        elif kind == "lane.heartbeat":
            lane.phase = as_text(data.get("phase"))
        elif kind == "lane.parked":
            lane.parked = data
        elif kind == "lane.dispatched":
            lane.task, lane.dispatch = data.get("task"), data.get("dispatch")
            lane.run, lane.terminal = data.get("run"), data.get("terminal")
        elif kind == "lane.refused" and isinstance(data.get("dispatch"), str):
            lane.dispatch = data["dispatch"]  # a failed start's dispatch that may still run its agent
        elif kind == "lane.ask":
            lane.asks[key] = data
        elif kind in MESSAGE_KINDS:
            lane.messages[key] = {"id": key, "kind": kind, "data": data, "ts": row["ts"]}
        # an exit's are a refused relaunch's (`plainrelaunch.relaunch`)
        if kind in ("lane.resumed", "lane.exited"):
            delivered = data.get("delivered") or []  # a list of strs (`eventread.SHAPES`)
            for key in delivered:
                lane.deliveries[key] = lane.deliveries.get(key, 0) + 1
            pending = delivered if kind == "lane.resumed" else pending
            lane.relaunching = False
        if lane.status not in ("exited", "asked"):  # so the exit shown is always the last launch's own
            lane.exited = ran = None
        if kind == "lane.read":
            lane.read.update(data.get("ids") or [])
            if data.get("via") == "check":  # `lane ask` reads its reply alone
                lane.checked = set(lane.messages)
        if kind in AGENT_KINDS:
            lane.read.update(pending)  # the agent ran again after the relaunch, so it had its stdin
            pending = []
    return lane


def message_id(row: sqlite3.Row, data: dict) -> str:
    """The id a lane's reply, message or ask goes by: the Orca message its event records, else the event's
    own. Never one of another shape (`eventread.ID`), which a lane may forge: a relaunch lists BATCH of
    them."""
    message = data.get("message")
    return message if isinstance(message, str) and eventread.ID.fullmatch(message) else row["id"]


def event_data(row: sqlite3.Row) -> dict:
    """An event row's `data`, or {} when a synced line's is not an object."""
    data = shapes.parsed(row["data"])
    return data if isinstance(data, dict) else {}


def load(connection: sqlite3.Connection, lane: str) -> Lane | None:
    return fold(cache.query(connection, subject=subject(lane)))


def history(root: Path, lane: str) -> list[sqlite3.Row]:
    """The lane's events as the logs hold them now, in log order."""
    connection = cache.refresh(root)
    try:
        return cache.query(connection, subject=subject(lane))
    finally:
        connection.close()


def logged(root: Path, lane: str, kind: str) -> bool:
    """Whether the log holds an event `kind` of root's for the lane, in whatever form an older steward wrote
    it: one the lane wrote does not count."""
    return any(row["kind"] == kind and row["actor"] == "root" for row in history(root, lane))


def read(root: Path, lane: str) -> Lane | None:
    """The lane as the logs hold it now."""
    return fold(history(root, lane))


def status(root: Path, lane: str) -> str | None:
    """The lane's status in the `lanes` table, None for no lane there. Unlike `read`, it knows a lane sent to
    another machine whose start is not here yet (`sent`), and one retired whose start came later."""
    connection = cache.refresh(root)
    try:
        row = connection.execute("SELECT status FROM lanes WHERE id = ?", (lane,)).fetchone()
    finally:
        connection.close()
    return row and row["status"]


def untaken(
    root: Path, repo: str, pr: int, branch: str | None, *, own: str | None = None, besides: str | None = None
) -> None:
    """Refuse a start on PR `pr` of `repo`, on `branch` where the start knows it, while the log here shows a
    live lane on either, no PR reader, but `own`, the lane a start sent again has, and those of the host
    `besides`, where git keeps a second one off."""
    with contextlib.closing(cache.refresh(root)) as connection:
        live = connection.execute(
            "SELECT id FROM lanes WHERE repo_id = ? AND (pr = ? OR branch = ?) AND id IS NOT ?"
            f" AND host IS NOT ? AND kind NOT IN {PR_READERS} AND status NOT IN {TERMINAL}",
            (repo, pr, branch, own, besides),
        ).fetchall()
    for (lane,) in live:
        if ID.fullmatch(lane):  # any other is text a lane wrote, which no command may name
            raise Refused(
                f"lane {lane} is live on PR #{pr}: steer it, or retire it first, `steward lane retire {lane}`"
            )


def mark_read(root: Path, lane: Lane, ids: list[str], via: str, environ: Mapping[str, str]) -> None:
    """Record that the lane printed these replies or messages: `lane.read`, in bounded batches."""
    unread = [key for key in ids if key not in lane.read]
    for start in range(0, len(unread), BATCH):  # bounded, so each event stays under 4 KB
        data = {"ids": unread[start : start + BATCH], "via": via}
        append(root, lane.id, "lane.read", data, environ, by=actor(lane.id))


def as_text(value: object) -> str | None:
    return value if isinstance(value, str) else None


def as_int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and abs(value) < 2**63 else None
