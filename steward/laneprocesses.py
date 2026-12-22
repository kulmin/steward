"""The processes a lane leaves at work in its tree (#776), detached from its agent, so that the agent's stop
does not end them: its retire ends the lane's own, or keeps the tree and names them (`end`), and doctor names
one whose tree is gone, by the same words (`about`) and step (`BY_HAND`)."""

from __future__ import annotations

import os
import signal
import time
from pathlib import Path

from steward import clock, process, refusals
from steward.refusals import Marked, Written

GRACE = 5.0  # seconds a process has to end after its SIGTERM, or by itself, as a git of Orca's there does
BY_HAND = (
    "once `ps -o lstart=,command= -p <pid>` still shows it, run `kill <pid>`, then `kill -9 <pid>` if it "
    "runs on"
)


def end(tree: Path, marker: str | None) -> Marked | None:
    """End each process at work in `tree`, a lane's whose agent is stopped, that holds `marker`
    (`DispatchBackend.marker`): SIGTERM, then SIGKILL once GRACE passed, each to that process alone, so none
    outside the tree. Any other there, as the owner's shell, or each on macOS, which shows no process's
    environment, is waited for and never signalled. None once none is left, else why the tree must stay, with
    the step, and each process behind its marker."""
    asked: set[tuple[int, str]] = set()
    deadline = time.monotonic() + GRACE
    try:
        while left := {pid: said for pid, _ in process.inside(str(tree))[0] if (said := about(pid))}:
            late = time.monotonic() - deadline
            if late > process.REAP_WAIT:
                break
            for pid in left:
                started = process.start_time(pid)
                if not (started and marker and process.holds(pid, marker)):
                    continue
                if late > 0:
                    process.signal_one(pid, started, signal.SIGKILL)
                elif (pid, started) not in asked:
                    process.signal_one(pid, started, signal.SIGTERM)
                    asked.add((pid, started))
            time.sleep(0.05)
    except OSError as error:
        why = f"steward cannot tell whether a process still works in the worktree {tree}, so it stays; make "
        said = Marked((why, "`ps` work, and on macOS `lsof`, then retire the lane"))
        return said.marked("The system said", *refusals.parts(error))
    if not left:
        return None
    why = f"processes still work in the worktree {tree}, which steward could not end or cannot tell are "
    said = Marked((why, f"the lane's, so it stays; end each: {BY_HAND}; then retire the lane"))
    return said.marked("The processes", Written("; ".join(f"{pid}, {what}" for pid, what in left.items())))


def about(pid: int) -> str | None:
    """How long process `pid` has run, the memory it holds and its command line, or None for one that has
    ended or is another user's, which steward neither ends nor names."""
    user, seconds, mib = process.usage(pid) or (None, 0, 0)
    if user != os.geteuid():
        return None
    return f"running for {clock.span(seconds)} with {mib} MiB: {process.command(pid) or '?'}"
