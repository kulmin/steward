"""Each lane's lock, machine-local, outside its worktree: who takes it and how long one waits (`locked`)."""

from __future__ import annotations

import contextlib
import functools
import sys
from collections.abc import Iterator
from pathlib import Path

from steward import lanerecord, locks, safefiles
from steward.refusals import Refused

# Seconds a command waits for a lane's lock (`locked`) before it refuses: past any hold but a start's launch,
# and within a coordinator's tool call (two minutes by default), which then reads a refusal, not a kill.
LOCK_WAIT = 60.0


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
        locks.locked, lanerecord.local_file(root, lane, ".lock"), top=safefiles.local_dir(root), cause=cause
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
    return locks.held(lanerecord.local_file(root, lane, ".lock"), top=safefiles.local_dir(root), cause=cause)
