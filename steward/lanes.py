"""Lane state: the `lane.*` events of one lane folded into its status, process and messages (DESIGN §2, §3).

Every event of a lane has the subject `lane:<lane id>`. The cache projects them into the `lanes` table for
listing; decisions (relaunch, refuse, wait for a reply) fold the lane's events directly, in log order.

A Codex lane may write the log, so no owner-side action takes its target from a lane's events: what runs and
where, which process is stopped, which Orca dispatch is stopped or messaged, which worktree is removed and
which session is resumed all come from this host's launch record of the lane (`record`), which only steward
writes, to machine-local state no lane may write. A lane with no record here is refused, never guessed at.
"""

from __future__ import annotations

import contextlib
import functools
import json
import math
import os
import re
import sqlite3
import sys
from collections.abc import Collection, Iterator, Mapping
from pathlib import Path
from typing import NamedTuple

from steward import cache, cacheingest, clock, eventread, events, locks, log, safefiles, samefile, shapes
from steward.dispatch import TMP_NAMES
from steward.project import ProjectError, registered
from steward.refusals import Refusal, Refused, Written, parts

TERMINAL = ("done", "failed", "stopped", "retired", "parked")
# Kinds only the agent itself writes: one of them after a relaunch shows it read what the relaunch delivered.
AGENT_KINDS = ("lane.heartbeat", "lane.ask", "lane.read", "lane.done", "lane.escalation")
MESSAGE_KINDS = ("lane.reply", "lane.message")
# Kinds that count only from root, which `handoff --park` and `lane redispatch` write: one of a lane's
# actor is no event, so a lane never makes itself parked, nor another lane started in its place (DESIGN §2)
ROOT_KINDS = ("lane.parked", "lane.redispatched")
# A relaunch delivers an unacknowledged message again (at least once), but never more than this many times.
MAX_DELIVERIES = 3
BATCH = 50  # message ids per lane.resumed or lane.read, so each event stays under 4 KB
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")  # a lane id as a file name: never `../x`
# Seconds a command waits for a lane's lock (`locked`) before it refuses: past any hold but a start's launch,
# and within a coordinator's tool call (two minutes by default), which then reads a refusal, not a kill.
LOCK_WAIT = 60.0


def new_id(environ: Mapping[str, str]) -> str:
    return "lane_" + events.ulid(clock.millis(clock.now(environ)))


def age(lane: str, environ: Mapping[str, str]) -> float:
    """Seconds between now and the lane's start, which its id holds (`new_id`), whichever is first, so one
    dated ahead by a clock set back since is no longer young than any other; inf for no id of steward's."""
    stamp = lane.removeprefix("lane_")
    if len(stamp) != 26 or not set(stamp) <= set(events.CROCKFORD):
        return math.inf
    made = functools.reduce(lambda value, digit: value * 32 + events.CROCKFORD.index(digit), stamp[:10], 0)
    return abs(clock.millis(clock.now(environ)) - made) / 1000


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
        # (`lanewatch._relaunch`).
        self.relaunching = False
        self.phase: str | None = None  # the last heartbeat's
        self.parked: dict | None = None  # its `lane.parked` data: what `steward lane redispatch` starts again
        # Ids are the event's own, or under Orca the Orca message id the event names in `message`.
        self.asks: dict[str, dict] = {}  # ask id → its lane.ask data
        self.messages: dict[str, dict] = {}  # lane.reply / lane.message id → event
        self.read: set[str] = set()
        self.seen: set[str] = set()  # Orca message ids some event of the lane already records
        self.deliveries: dict[str, int] = {}  # message id → relaunches that delivered it

    def unread(self) -> list[dict]:
        """Replies and messages the agent has not read yet, oldest first."""
        return [event for key, event in self.messages.items() if key not in self.read]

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
            lane.messages[key] = {"id": key, "kind": kind, "data": data}
        # an exit's are a refused relaunch's (`lanewatch._relaunch`)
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


def read(root: Path, lane: str) -> Lane | None:
    """The lane as the logs hold it now."""
    return fold(history(root, lane))


def resolve(root: Path, ident: str, *, owner: bool = True) -> str:
    """The lane id `ident` names: a lane id as it is, or the Orca dispatch this host's launch record of a lane
    names. For an owner-side action never a `lane.dispatched` of the log, where a lane could claim another
    lane's dispatch; a read (`owner=False`) also takes the log's, so another host's lane resolves too. A lane
    id in another case is the record's own name, on any filesystem: never `ident` as typed, whose record a
    case-folding one (macOS's APFS) opens all the same, logging its events under a phantom id (#482)."""
    launches = records(root)
    if (lane := named(launches, ident)) in launches:
        return lane
    found = next((lane for lane, launch in launches.items() if launch.get("dispatch") == ident), None)
    if found or owner:
        return found or ident
    connection = cache.refresh(root)
    try:
        row = connection.execute(
            "SELECT id FROM lanes WHERE id = ? OR dispatch_id = ? ORDER BY id = ? DESC", (ident, ident, ident)
        ).fetchone()
    finally:
        connection.close()
    return row["id"] if row else ident


def mark_read(root: Path, lane: Lane, ids: list[str], via: str, environ: Mapping[str, str]) -> None:
    """Record that the lane printed these replies or messages: `lane.read`, in bounded batches."""
    unread = [key for key in ids if key not in lane.read]
    for start in range(0, len(unread), BATCH):  # bounded, so each event stays under 4 KB
        data = {"ids": unread[start : start + BATCH], "via": via}
        append(root, lane.id, "lane.read", data, environ, by=actor(lane.id))


def worktrees(launches: Mapping[str, dict]) -> dict[str, Path]:
    """Lane id → worktree, for every lane this host launched and has not retired. From the launch records
    (`records`), never the log or the cache, which a lane may write: a role rests on these (the module
    docstring)."""
    return {
        lane: Path(launch["worktree"])
        for lane, launch in launches.items()
        if launch.get("worktree") and not launch.get("retired")
    }


def orca_runs(launches: Mapping[str, dict], kept: Collection[str] = ()) -> dict[str, list[str]]:
    """Orca Run → the lanes this host launched on Orca and has not retired that recorded it at their start:
    the coordinator's Runs, which these lanes report to; and each Run `kept` (`inbox.kept`), with none once
    all its lanes retired, so no message names every lane a Run ever had (#149), or a watcher's wake went to
    before any lane recorded it (`inbox.wake`). From the launch records, as `worktrees`, in their order, and
    then the kept Runs none of them records."""
    runs: dict[str, list[str]] = {}
    for lane, launch in launches.items():
        if launch["backend"] == "orca" and launch.get("run"):
            live = runs.setdefault(launch["run"], [])
            if not launch.get("retired"):
                live.append(lane)
    for run in sorted(kept):
        runs.setdefault(run, [])
    return {run: live for run, live in runs.items() if live or run in kept}


def named(launches: Mapping[str, dict], lane: str) -> str:
    """The name of the one launch record (`records`) that `lane` names in any case, else `lane` as it is: what
    every entry point takes a lane id through (`resolve`, `environment.role`), never the id as typed, whose
    record a case-folding filesystem opens all the same (#482)."""
    if lane in launches:
        return lane
    found = [name for name in launches if name.casefold() == lane.casefold()]
    return found[0] if len(found) == 1 else lane


def at(launches: Mapping[str, dict], cwd: Path) -> str | None:
    """The lane whose recorded worktree holds `cwd`, if any: which lane a cwd is, for `environment.role`. The
    cwd is physical (getcwd), so each worktree compares by identity past every link (`samefile.within`): a
    symlinked `local/`, or a worktree recorded in another case, still finds its lane, and one past a chain of
    links Python cannot resolve holds none (`samefile.real`)."""
    return next(
        (lane for lane, path in worktrees(launches).items() if samefile.within(cwd, path)),
        None,
    )


def state_dir(root: Path) -> Path:
    """Machine-local lane state (the lane locks and launch records): `<root>/local/lanes/`."""
    return safefiles.local_dir(root) / "lanes"


@contextlib.contextmanager
def locked(root: Path, lane: str, *, wait: float | None = None) -> Iterator[bool]:
    """Hold the lane's lock. The supervisor, `lane reply` and `lane send` take it, so a reply never lands
    between the supervisor's last look for unread messages and its `lane.exited`. It lives outside the
    worktree: a plain lane's own commands never take it; an Orca lane's take it around each Orca send and
    its event, so the coordinator's inbox never writes that event a second time.

    `lane start` holds it through its checkout and its agent's launch, which Orca may take long over, so a
    command that has to wait refuses after LOCK_WAIT, in one line naming the lane: the coordinator never hangs
    on a lane's start. It says it waits only on a terminal, where a human may wonder: a watcher's Monitor, a
    coordinator's tool call or a log reads a wait that gets the lock as nothing at all (#100).

    Only a watcher (`watch lanes`, the inbox watcher's pull) says how long it waits (`wait`) and gets whether
    it holds the lock, never a refusal: `lane retire` holds it while Orca removes the tree, up to
    `orca.CALL_TIMEOUT`, longer than LOCK_WAIT, and a refusal would wake the coordinator with nothing to act
    on. A command a human or the coordinator runs, `inbox drain` among them, refuses as above (#127). One the
    system refuses gives steward's cause first (`locks.locked`)."""
    cause = f"steward cannot take lane {lane}'s lock, so it leaves the lane as it is"
    lock = functools.partial(
        locks.locked, _local(root, lane, ".lock"), top=safefiles.local_dir(root), cause=cause
    )
    if wait is not None:
        with lock(timeout=wait) as free:
            yield free
        return
    with lock(timeout=0) as free:
        if free:
            yield True
            return
    held_by = "by its start until it launches or refuses, or by another steward command"
    if sys.stderr.isatty():
        print(f"steward: lane {lane} is locked, {held_by}; waiting up to {LOCK_WAIT:g} s", file=sys.stderr)
    with lock(timeout=LOCK_WAIT) as free:
        if not free:
            raise Refused(f"lane {lane} is still locked after {LOCK_WAIT:g} s, {held_by}; try again later")
        yield True


def held(root: Path, lane: str) -> bool:
    """Whether a process holds the lane's lock now; it is released when that process ends, however."""
    cause = f"steward cannot read lane {lane}'s lock, so it cannot tell whether a command holds it"
    return locks.held(_local(root, lane, ".lock"), top=safefiles.local_dir(root), cause=cause)


def _local(root: Path, lane: str, suffix: str) -> Path:
    """A machine-local file of the lane; a lane id of a forged event could otherwise be `../../x`."""
    if not NAME.fullmatch(lane):
        raise Refused(f"not a lane id: {lane!r}")
    return state_dir(root) / f"{lane}{suffix}"


# This host's launch record of a lane: written by `lane start`; the supervisor steward spawned, the Orca
# worker it dispatched and the agent's session are each added by the steward process that made them. The only
# source of an owner-side action on the lane (the module docstring).

LEGACY = (
    "lane {lane} has no launch record on this host: it was started on another host, or before steward kept "
    "one, and its events may be a lane's own, so steward does not act on it from them"
)


# What a launch record holds (`lanestart.start`, the backends), each field also None, and no other key is
# read: each as its writer, on main too, gives it. A path or an argv item as git or the file system gave it,
# and an agent's option as an older steward wrote it (`shapes.fits`); every other str as UTF-8, the worktree
# too, as the project root and the lane id are. A path holds no NUL; an argv item may, as project.toml gave
# it.
RECORD = {
    **dict.fromkeys(("backend", "agent", "kind", "repo", "slug", "branch", "checked_out"), str),
    "pr": int,  # the PR a gate gates, which `gate record` trusts from here alone, never from the log
    "worktree": {str, Path},
    # `parked`: origin's tip of the lane's branch, which its park checked holds its HEAD (`laneretire.retire`)
    # `started`: the digest of its `lane.started` (`park.digested`), which a park vouches for
    # `redispatching`: the parked lane a redispatch started this one in place of (`lanestart.start`)
    # `guard`: what a Codex Orca start before #514 wrote at its agent's guard file in the tree
    **dict.fromkeys(
        ("session", "brief", "resumed_by", "removing", "parked", "started", "redispatching", "guard"), str
    ),
    **dict.fromkeys(("task", "dispatch", "run", "terminal"), str),
    **dict.fromkeys(("model", "effort", "resolved", "gitdir", "source"), Path),
    # `identity`: the tree's directory as its Orca start made it, or, before #574, as its first retire found
    # it, `<st_dev>:<st_ino>` (`orcatree.restored`)
    "identity": str,
    "server": Path,  # the socket of steward's tmux server for a plain lane (`plaintmux.server`), since #449
    "tmp": [Path],
    # What a plain lane's agent's temporary roots are, set or unset (`plainspawn.spawn`)
    "tmp_env": dict.fromkeys(TMP_NAMES, Path),
    # Whether the start made the agent its own temporary directory (`lanestart.start`), unrecorded before #427
    # `parking`: whether `handoff --park` told the lane to park (`handoffpark.park_lanes`)
    # `opened`: whether steward opened the lane's terminal, an Orca lane's (`orcastart.OrcaStart._launch`)
    **dict.fromkeys(("launched", "retired", "exited", "tmp_own", "parking", "opened"), bool),
    "argv": [shapes.ARGUMENT],
    # A pid, as a C int, and whether ps could not tell its start time (`plainspawn._identified`); `sent`, the
    # epoch second before a new-session was sent, whether it relaunched, and the id of the lane's last event
    # then (`plainspawn.resolve`).
    "supervisor": {
        "pid": range(1, 2**31),
        "pid_start": str,
        "unlisted": bool,
        "via": str,
        "tmux": str,
        "sent": int,
        "relaunch": bool,
        "after": str,
    },
}


def record_path(root: Path, lane: str) -> Path:
    return _local(root, lane, ".launch.json")


def write_record(root: Path, lane: str, record: dict) -> None:
    """Write the lane's launch record once, at `lane start`."""
    flags = (
        os.O_WRONLY | os.O_CREAT | os.O_EXCL
    )  # never through a link, here or on the way (`safefiles.regular`)
    descriptor = safefiles.regular(record_path(root, lane), flags, 0o600, top=safefiles.local_dir(root))
    with os.fdopen(descriptor, "w", encoding="utf-8") as file:
        json.dump(record, file)


def update_record(root: Path, lane: str, **changes) -> dict:
    """Add `changes` to the lane's launch record, by temporary file and rename, under the record's own lock
    (callers may hold the lane's lock, which is not reentrant). Refused for a change not of RECORD, which
    `record` would read as none: an id or a session from Orca or an agent that UTF-8 cannot take."""
    if wrong := next((key for key in changes if not shapes.fits({key: changes[key]}, RECORD)), None):
        raise Refusal(f"lane {lane}'s launch record cannot hold its {wrong} ", Written(repr(changes[wrong])))
    path, local = record_path(root, lane), safefiles.local_dir(root)
    cause = f"steward cannot take the lock of lane {lane}'s launch record, so it leaves the record as it is"
    with locks.locked(path.with_name(f"{lane}.launch.lock"), top=local, cause=cause):
        updated = {**owned(root, lane), **changes}
        safefiles.replace(path, json.dumps(updated), top=local)
    return updated


def record(root: Path, lane: str) -> dict | None:
    """The lane's launch record on this host, or None when it has none (or only an older steward's, which
    named the agent, argv and worktree alone)."""
    found = shapes.stored(record_path(root, lane), RECORD, top=safefiles.local_dir(root)) or {}
    return found if found.get("backend") in ("plain", "orca") else None


def owned(root: Path, lane: str) -> dict:
    """The lane's launch record on this host; refused for a lane that has none."""
    found = record(root, lane)
    if found is None:
        raise Refused(LEGACY.format(lane=lane))
    return found


def write_gate(root: Path, lane: str) -> tuple[dict | None, tuple[str, ...] | None]:
    """The lane's launch record on this host and, when the write gate refuses the lane's own commands, why
    (a refusal's parts, the lane as its caller named it `Written`): a lane writes only while this host holds a
    record of it that is not retired. `doctor` reports the same refusal, so the two never differ."""
    try:
        launch = record(root, lane)
    except Refused as error:  # an id no file may have
        return None, parts(error)
    if launch is None or launch.get("retired"):
        state = "retired" if launch else "no lane"
        return launch, (Written(lane), f" is {state} in {root}, so it writes nothing there")
    return launch, None


_READ: dict[Path, dict[str, dict]] | None = None  # each root's `records` within `once`


@contextlib.contextmanager
def once() -> Iterator[None]:
    """Within it, `records` reads each root's launch records once and answers that read again, so a record
    written meanwhile is read at the next: a `watch lanes` tick, whose every Orca call checks the coordinator
    by them (`orcacoordinator.coordinator`), reads them once, however many pages and calls it makes (#490)."""
    global _READ
    _READ = {}
    try:
        yield
    finally:
        _READ = None


def records(root: Path) -> dict[str, dict]:
    """Lane id → launch record, for every lane this host has one of."""
    if _READ is not None and root in _READ:
        return _READ[root]
    directory, found = state_dir(root), {}
    for path in sorted(directory.glob("*.launch.json")) if directory.is_dir() else ():
        lane = path.name.removesuffix(".launch.json")
        if NAME.fullmatch(lane) and (launch := record(root, lane)) is not None:
            found[lane] = launch
    if _READ is not None:
        _READ[root] = found
    return found


GONE = "not there"  # why `on_host` cannot tell a root's lanes when no directory is at its path


class OnHost(NamedTuple):
    live: list[tuple[Path, str]]  # each live lane, with its project's root
    untold: dict[Path, str]  # each root whose lanes cannot be told, and why
    unread: str | None  # why the registry cannot be read, so of which only the caller's own root is here


def on_host(own: Path, environ: Mapping[str, str]) -> OnHost:
    """Each live lane of every project on this host, `own` the caller's, registered or not: one not retired
    that still starts, whose supervisor runs, or in whose worktree any process works, as the agent does, a
    settled one's that waits for its retire too. By the processes and the lane's lock, which its start holds
    from before its record until its agent runs, never the log: a lane that a reboot or a kill ended stays
    `running` there for good. What steward cannot read, a launch record or the processes, counts as live,
    never as ended. Each root is judged once (`host_roots`)."""
    try:
        roots, unread = host_roots(own, environ), None
    except ProjectError as error:
        roots, unread = [own], log.recordable(*parts(error))
    live, untold = [], {}
    for root in roots:
        try:
            names = sorted(os.listdir(state_dir(root)))
        except FileNotFoundError:  # it never had a lane, or it moved away
            if not os.path.isdir(root):
                untold[root] = GONE
            continue
        except OSError:
            untold[root] = "lanes steward cannot read"
            continue
        for name in names:
            lane = name.removesuffix(".launch.json")
            if lane != name and NAME.fullmatch(lane) and _lives(root, lane):
                live.append((root, lane))
    return OnHost(live, untold, unread)


def host_roots(own: Path, environ: Mapping[str, str]) -> list[Path]:
    """Every project root on this host, `own` the caller's first, registered or not, each once whatever names
    an earlier steward registered it by (`samefile.same`). ProjectError when the registry cannot be read."""
    roots = [own]
    for root in registered(environ):
        if not any(samefile.same(root, kept) for kept in roots):
            roots.append(root)
    return roots


def _lives(root: Path, lane: str) -> bool:
    from steward import plainspawn, process  # plainspawn imports this module

    try:
        # First: a start that lets go of it after this has its agent on record or at work by then, for the
        # reads below, and one that let go before it too
        starts = held(root, lane)
        launch = shapes.stored(record_path(root, lane), RECORD, top=safefiles.local_dir(root))
        if launch is None:
            return True
        if launch.get("retired"):
            return False
        tree = launch.get("worktree")
        return starts or plainspawn.running(launch) or bool(tree and process.inside(tree)[0])
    except (OSError, Refused):  # the processes cannot be listed, or the lock not read
        return True


# The `lanes` table, projected from the events (DESIGN §3).
def _project(connection: sqlite3.Connection, event: dict) -> None:
    data = event.get("data") if isinstance(event.get("data"), dict) else {}
    lane = str(event.get("subject", "")).removeprefix("lane:")
    kind = event["kind"]
    if kind in ROOT_KINDS and event.get("actor") != "root":
        return
    if kind == "lane.started":
        connection.execute(
            "INSERT OR REPLACE INTO lanes(id, host, kind, repo_id, pr, issue, spec_blob, rules, base_ref,"
            " branch, worktree_path, backend, agent, model, effort, session_id, status, started_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'starting',?)",
            (
                lane,
                as_text(event.get("host")),
                as_text(data.get("kind")),
                as_text(data.get("repo")),
                as_int(data.get("pr")),
                as_int(data.get("issue")),
                as_text(data.get("spec")),
                json.dumps(data.get("rules", [])),
                as_text(data.get("base")),
                as_text(data.get("branch")),
                as_text(data.get("worktree")),
                as_text(data.get("backend")),
                as_text(data.get("agent")),
                as_text(data.get("model")),
                as_text(data.get("effort")),
                as_text(data.get("session")),
                as_text(event.get("ts")),
            ),
        )
        return
    row = connection.execute("SELECT status, outcome FROM lanes WHERE id = ?", (lane,)).fetchone()
    if row is None:
        return
    if kind == "lane.done" and row["outcome"] is not None:
        return  # a lane keeps its first outcome, as `fold` does, even one it reported once it settled
    if kind == "lane.exited":  # asked or exited by the lane's open ask: its events up to this one decide
        before = connection.execute(
            "SELECT * FROM events WHERE subject = ? AND (hlc, host, id) <= (?, ?, ?)"
            f" AND NOT {cache.FENCED} ORDER BY hlc, host, id",
            (subject(lane), event["hlc"], event["host"], event["id"]),
        ).fetchall()
        state = fold(before)
        status = state.status if state else row["status"]  # a synced subject may lack the `lane:` prefix
    else:
        status = next_status(row["status"], kind, data)
    connection.execute("UPDATE lanes SET status = ? WHERE id = ?", (status, lane))
    if kind == "lane.supervisor":
        connection.execute(
            "UPDATE lanes SET pid = ?, pid_start = ? WHERE id = ?",
            (as_int(data.get("pid")), as_text(data.get("pid_start")), lane),
        )
    elif kind == "lane.session":
        connection.execute(
            "UPDATE lanes SET session_id = ? WHERE id = ?", (as_text(data.get("session")), lane)
        )
    elif kind == "lane.dispatched":
        connection.execute(
            "UPDATE lanes SET task_id = ?, dispatch_id = ?, run_id = ?, terminal_handle = ? WHERE id = ?",
            (
                as_text(data.get("task")),
                as_text(data.get("dispatch")),
                as_text(data.get("run")),
                as_text(data.get("terminal")),
                lane,
            ),
        )
    elif kind == "lane.refused" and isinstance(data.get("dispatch"), str):
        connection.execute("UPDATE lanes SET dispatch_id = ? WHERE id = ?", (data["dispatch"], lane))
    # Each id as steward writes it, else none: a lane can write either in root's form, and `lane show` prints
    # each as the lane's report and the lane redispatched in its place
    elif kind == "lane.parked":
        report = as_text(data.get("report"))
        report = report if report and eventread.ID.fullmatch(report) else None
        connection.execute("UPDATE lanes SET report_id = ? WHERE id = ?", (report, lane))
    elif kind == "lane.redispatched":
        new = as_text(data.get("as"))
        connection.execute(
            "UPDATE lanes SET redispatched_as = ? WHERE id = ?",
            (new if new and NAME.fullmatch(new) else None, lane),
        )
    elif kind == "lane.done":
        connection.execute(
            "UPDATE lanes SET outcome = ?, summary = ?, done_at = ? WHERE id = ?",
            (as_text(data.get("outcome")), as_text(data.get("body")), as_text(event.get("ts")), lane),
        )
    elif kind in ("lane.stopped", "lane.retired"):
        connection.execute(
            "UPDATE lanes SET retire_receipt = ?, retired_at = ? WHERE id = ?",
            (
                json.dumps(data),
                as_text(event.get("ts")) if kind == "lane.retired" else None,
                lane,
            ),
        )


def as_text(value: object) -> str | None:
    return value if isinstance(value, str) else None


def as_int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and abs(value) < 2**63 else None


for _kind in (
    "lane.started",
    "lane.supervisor",
    "lane.session",
    "lane.dispatched",
    "lane.heartbeat",
    "lane.ask",
    "lane.reply",
    "lane.resumed",
    "lane.done",
    "lane.exited",
    "lane.stopped",
    "lane.retired",
    "lane.refused",
    "lane.parked",
    "lane.redispatched",
):
    cacheingest.PROJECTIONS[_kind] = _project
