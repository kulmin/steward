"""This host's launch record of each lane, and where a lane's machine-local files are (`state_dir`).

A Codex lane may write the log, so no owner-side action takes its target from a lane's events: what runs and
where, which process is stopped, which Orca dispatch is stopped or messaged, which worktree is removed and
which session is resumed all come from this host's launch record of the lane (`record`), which only steward
writes, to machine-local state no lane may write. A lane with no record here is refused, never guessed at.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
from collections.abc import Callable, Collection, Iterator, Mapping
from pathlib import Path

from steward import cache, locks, safefiles, samefile, shapes
from steward.dispatch import TMP_NAMES
from steward.refusals import Refusal, Refused, Written, parts

NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")  # a lane id as a file name: never `../x`
FAR = ".far.json"  # home's record of a lane it sent to another machine (`farlanes`)


def resolve(root: Path, ident: str, *, owner: bool = True) -> str:
    """The lane id `ident` names: a lane id as it is, or the Orca dispatch this host's launch record of a lane
    names. For an owner-side action never a `lane.dispatched` of the log, where a lane could claim another
    lane's dispatch; a read (`owner=False`) also takes the log's, so another host's lane resolves too. A lane
    id in another case is the record's own name, on any filesystem: never `ident` as typed, whose record a
    case-folding one (macOS's APFS) opens all the same, logging its events under a phantom id (#482)."""
    launches = {lane: {} for lane in sent(root)} | records(root)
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


def local_file(root: Path, lane: str, suffix: str) -> Path:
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
    "began": int,  # this machine's clock at the lane's start, in milliseconds (`lanes.age`), since #779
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
    # The commits steward may have put at the lane's ref on GitHub, its last push's last; and the work it is
    # known to hold (`keep.Taken`)
    "kept": [str],
    "saved": [str],
    # What a plain lane's agent's temporary roots are, set or unset (`plainspawn.spawn`)
    "tmp_env": dict.fromkeys(TMP_NAMES, Path),
    # Whether the start made the agent its own temporary directory (`lanestart.start`), unrecorded before #427
    # `parking`: whether `handoff --park` told the lane to park (`handoffpark.park_lanes`)
    # `acked`: whether the coordinator acknowledged the lane's done (`inboxack.retire`)
    # `opened`: whether steward opened the lane's terminal, an Orca lane's (`orcastart.OrcaStart._launch`)
    # `ran`: whether a supervisor of a plain lane's ever got to run its agent (`plainsupervise._supervise`)
    **dict.fromkeys(("launched", "retired", "exited", "tmp_own", "parking", "acked", "opened", "ran"), bool),
    "lost": bool,  # whether its worktree was gone before its retire could look at it (`laneretire.retire`)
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
    return local_file(root, lane, ".launch.json")


def write_record(root: Path, lane: str, record: dict) -> None:
    """Write the lane's launch record once, at `lane start`."""
    flags = (
        os.O_WRONLY | os.O_CREAT | os.O_EXCL
    )  # never through a link, here or on the way (`safefiles.regular`)
    descriptor = safefiles.regular(record_path(root, lane), flags, 0o600, top=safefiles.local_dir(root))
    with os.fdopen(descriptor, "w", encoding="utf-8") as file:
        json.dump(record, file)


def update_record(root: Path, lane: str, **changes) -> dict:
    """Add `changes` to the lane's launch record (`rewrite`). Refused for a change not of RECORD, which
    `record` would read as none: an id or a session from Orca or an agent that UTF-8 cannot take."""
    if wrong := next((key for key in changes if not shapes.fits({key: changes[key]}, RECORD)), None):
        raise Refusal(f"lane {lane}'s launch record cannot hold its {wrong} ", Written(repr(changes[wrong])))
    return rewrite(root, lane, record_path(root, lane), "launch record", owned, changes)


def rewrite(
    root: Path, lane: str, path: Path, name: str, read: Callable, changes: dict | None
) -> dict | None:
    """Add `changes` to what `read` finds in the lane's record at `path`, by temporary file and rename, or
    remove the record for None, under its own lock (callers may hold the lane's lock, which is not reentrant):
    so no change waits for a command that holds the lane. One removed meanwhile stays so."""
    local = safefiles.local_dir(root)
    cause = f"steward cannot take the lock of lane {lane}'s {name}, so it leaves the record as it is"
    with locks.locked(path.with_suffix(".lock"), top=local, cause=cause):
        if changes is None:
            path.unlink()
        elif (kept := read(root, lane)) is not None:
            updated = {**kept, **changes}
            safefiles.replace(path, json.dumps(updated), top=local)
            return updated
    return None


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


def launched(root: Path) -> list[str]:
    """The id of every lane this host has a launch record file of, by the file's name: one steward cannot read
    too, which `records` leaves out."""
    directory = state_dir(root)
    paths = sorted(directory.glob("*.launch.json")) if directory.is_dir() else ()
    return [lane for path in paths if NAME.fullmatch(lane := path.name.removesuffix(".launch.json"))]


def sent(root: Path) -> list[str]:
    """Each lane this host sent to another machine (`farlanes`), by its record of it."""
    return sorted(path.name.removesuffix(FAR) for path in state_dir(root).glob(f"*{FAR}"))


def records(root: Path) -> dict[str, dict]:
    """Lane id → launch record, for every lane this host has one of that steward can read."""
    if _READ is not None and root in _READ:
        return _READ[root]
    found = {lane: launch for lane in launched(root) if (launch := record(root, lane)) is not None}
    if _READ is not None:
        _READ[root] = found
    return found
