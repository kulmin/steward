"""This host's root, which the watchers run for (`claim`, `armed`), and the watchers armed for it (`arm`),
each started in a session of its own; and why none is armed for a root on record (`away`)."""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
from pathlib import Path

from steward import (
    cache,
    config,
    dispatch,
    events,
    lanes,
    lease,
    leaselog,
    process,
    refusals,
    safefiles,
    shapes,
    watch,
)
from steward.refusals import Refusal, Refused

ROOT = "root.armed"  # this host's last root (`claim`), which the watchers run for and a relay re-arms for
# What that file holds; `adopted`: whether `steward adopt` recorded it, not `steward root`; `home`: the
# agent's directory that holds its files; for Codex `session`: the conversation it resumes, and `version`: the
# one `steward root` started (`restartwatch.Session`)
ARMED = {
    "pid": range(1, 2**31),
    "started": str,
    "agent": str,
    "adopted": bool,
    "session": str,
    "home": Path,
    "version": str,
}
UNHELD = "this machine does not hold the lease: once it does, run `steward adopt`"  # `away`


def claim(root: Path, agent: str, adopted: int | None = None, **known: str | None) -> dict:
    """Record the root the watchers run for (`ROOT`), by its pid and start time, so a reused pid is never it,
    in place of any other, and return the record: this process, which `steward root` execs its agent in, or
    the session `adopted`, for which this is the one write that makes it the root (`adopt.run`); with
    what is `known` of its conversation (`ARMED`)."""
    pid = adopted or os.getpid()
    last = {"pid": pid, "started": process.start_time(pid), "agent": agent, "adopted": bool(adopted), **known}
    safefiles.replace(cache.monitors_dir(root) / ROOT, json.dumps(last), top=safefiles.local_dir(root))
    return last


def claimed(root: Path, session: list[int]) -> dict | None:
    """The record of this host's last root while it runs (`armed`), when that is the `session`; None while no
    root runs, and refused while another does."""
    if (last := armed(root)) is None or last["pid"] in session:
        return last
    raise Refused(f"another session coordinates {root} and still runs: {last['agent']}, pid {last['pid']}")


def armed(root: Path) -> dict | None:
    """This host's last root (`claim`), while it runs. None once it ended, and for a session `steward root`
    did not start, as `claude --resume` starts one, until it runs `steward adopt`."""
    last = recorded(root)
    return last if last and process.alive(last["pid"], last["started"]) else None


def recorded(root: Path) -> dict | None:
    """This host's last root (`claim`), whether or not it still runs."""
    return shapes.stored(cache.monitors_dir(root) / ROOT, ARMED, top=safefiles.local_dir(root))


def claude_root(root: Path) -> dict | None:
    """This host's last root while it runs (`armed`), when it is a Claude one, for which alone a relay arms
    the watchers (`relay._rearm`)."""
    last = armed(root)
    return last if last and last["agent"] == "claude" else None


def away(root: Path, environ: dict[str, str]) -> str | None:
    """Why no watcher is armed for a root on record (`relay._rearm`, `steward adopt`) and what ends that, or
    None: `steward handoff` stopped them on purpose, whatever it did with the lease, and nothing took the
    project up here since: `steward resume` (`run.started`), `steward root`, or this host taking the lease,
    never an adoption's start; or the last lease this host's log holds is not this host's, but never before a
    first one, which a root may take, nor in a project that has no lease now (`lease.arbiter`)."""
    here = events.host_id(root, environ, create=True)
    with contextlib.closing(cache.refresh(root)) as connection:
        last = leaselog.logged(connection)
        rows = connection.execute(
            "SELECT kind, data FROM events WHERE host = ? AND actor = 'root'"
            " AND kind IN ('handoff', 'run.started', 'root.started', 'lease.taken', 'lease.stolen')"
            " ORDER BY hlc DESC, id DESC",
            (here,),
        )
        turns = (row["kind"] for row in rows if not lanes.event_data(row).get("adopted"))
        if next(turns, None) == "handoff":
            return (
                "`steward handoff` stopped them, and the project was not taken up here since: only if it is"
                " to go on here, run `steward resume`, then `steward adopt`, or start it with `steward root`"
            )
    if last is not None and not lease.holds(last, here) and lease.arbiter(config.load(root)):
        return UNHELD
    return None


def arm(root: Path, environ: dict[str, str], agent: str, pid: int) -> list[str]:
    """Start every watcher that wakes the coordinator and does not run for the root `pid` (`claim`) yet, and
    return the names of all: `steward root` before it execs the root's agent, which keeps its pid, and
    `steward adopt` for the session it runs in. Each runs at the root in a session of its own, so no signal of
    the terminal's, nor the end of a Claude root's Monitor, reaches it, and ends with that root. A Codex
    root's (C5, #519) run with `--wake`, never `inbox`, whose waiter would keep Orca from nudging the root
    (C1); a Claude root's with `--parent`, `inbox` too, their lines printed by the relay its one Monitor runs
    (`relay`, #540), which arms again each one that stopped since (`relay._rearm`). One that still runs for an
    earlier root ends within a tick, and a new one waits for its lock however long that takes, but for one of
    the same root, armed twice as it started, which leaves (`watchcmd._watch`)."""
    names = [name for name in watch.instances(root) if not (agent == "codex" and name == "inbox")]
    start(root, environ, not_running(root, names, pid), "--wake" if agent == "codex" else "--parent", pid)
    return names


def not_running(root: Path, names: list[str], pid: int | None = None) -> list[str]:
    """The watchers of `names` that do not run (`watch.running`), or not for the root `pid`, to start each:
    also one whose lock steward cannot read, so it keeps no other from its start, and its own log says why."""

    def runs(name: str) -> bool:
        with contextlib.suppress(*watch.ERRORS):
            return watch.running(root, name) and (pid is None or watch.serves(root, name, pid))
        return False

    return [name for name in names if not runs(name)]


def start(root: Path, environ: dict[str, str], names: list[str], flag: str, pid: int) -> None:
    """Start each watcher of `names` for the root `pid` (`arm`), in a session of its own, its stderr its log
    in `local/monitors/` (`<name>.log`), as nothing of the terminal's is read once the agent draws there. One
    that cannot be started keeps no other from it: refused once each was tried, naming those that failed."""
    launcher = [sys.executable, str(dispatch.CHECKOUT / "bin" / "steward"), "--project", str(root), "watch"]
    failed: list[str] = []
    for name in names:
        log_file = cache.monitors_dir(root) / f"{name}.log"
        try:
            with os.fdopen(
                safefiles.own_file(log_file, "data", top=safefiles.local_dir(root)), "ab"
            ) as stderr:
                subprocess.Popen(
                    [*launcher, *name.split(), flag, str(pid)],
                    cwd=root,
                    env=environ,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=stderr,
                    start_new_session=True,
                )
        except watch.ERRORS as error:
            failed += [f"`steward watch {name}` does not start: ", *refusals.parts(error), "; "]
    if failed:
        raise Refusal(*failed[:-1])
