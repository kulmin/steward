"""The processes a lane leaves at work in its tree (#776), detached from its agent, so that the agent's stop
does not end them. Steward ends none, as nothing proves one is the lane's: a tmux server the lane started may
run the owner's sessions too. Its retire waits for them, then keeps the tree and names them (`left`), and
doctor names one whose tree is gone, by the same words (`named`) and step (`STEP`)."""

from __future__ import annotations

import time
from collections.abc import Collection
from pathlib import Path

from steward import process, refusals
from steward.refusals import Marked, Written

WAIT = 5.0  # seconds a process has to end by itself, as a git of Orca's there does
NAMED = 10  # processes a refusal names at most, so that the log keeps its step and their PIDs whole
STEP = (
    "if the owner uses it (a shell, an editor, a tmux server that lists a session of theirs), name it to them"
    " in your next reply; else, once `ps -o lstart=,command= -p <pid>` still shows it, run `kill <pid>`, "
    "then `kill -9 <pid>` if it runs on"
)


def left(tree: Path) -> Marked | None:
    """Why `tree`, a lane's whose agent is stopped, must stay, with the step: the processes still at work
    there after WAIT, the NAMED largest by memory named and the rest counted, or that steward cannot list
    them. None once none is left."""
    deadline = time.monotonic() + WAIT
    try:
        while (at_work := process.inside(str(tree))[0]) and time.monotonic() < deadline:
            time.sleep(0.05)
        found = list(named([pid for pid, _ in at_work]).values())
    except OSError as error:
        why = f"steward cannot tell whether a process still works in the worktree {tree}, so it stays; make "
        said = Marked((why, "`ps` work, and on macOS `lsof`, then retire the lane"))
        return said.marked("The system said", *refusals.parts(error))
    if not found:
        return None
    why = f"processes still work in the worktree {tree}, so it stays; for each, {STEP}; leave the "
    why += "lane stopped until none is left, then retire it"
    listed = [part for said in found[:NAMED] for part in ("; ", *said)][1:]
    if len(found) > NAMED:
        listed.append(f" and {len(found) - NAMED} more")
    return Marked((why,)).marked("The processes", *listed)


def named(pids: Collection[int]) -> dict[int, tuple[str, ...]]:
    """Each process of `pids` that still runs, the largest by memory first, as a refusal's parts name it:
    never by its arguments, which may hold a secret of the owner's, and a refusal lands in the log. Its age is
    as ps writes it."""
    return {
        pid: (f"{pid} (", Written(program), f"), running for {age} with {mib} MiB")
        for pid, (age, mib, program) in sorted(process.usage(pids).items(), key=lambda row: -row[1][1])
    }
