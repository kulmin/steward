"""Whether a silent lane hangs (`verdict`), by its agent's turn (`DispatchBackend.turn`) and by what the agent
started (`_moved`): STALL, or LONG for one that still works. What cannot be told is no sign of work, so a lane
steward cannot tell about is a STALL after `STALL` seconds."""

from __future__ import annotations

import contextlib

from steward import clock, orca, process, renewal
from steward.dispatch import DispatchBackend, Turn
from steward.lanes import Lane
from steward.refusals import Refused, Written

STALL = 25 * 60  # seconds a starting or running lane may show no sign of life or work
ENDED = 3 * 60  # seconds a turn may have ended without a report while nothing the agent started works
LONG = 90 * 60  # seconds after which a lane that works without a word is said once
LOOK = 60  # seconds between two looks at what a lane's agent started
BUSY = 2.0  # CPU seconds between two looks that show work: an idle server uses a fraction of one
# Each lane whose agent's own processes are looked at: when first and last, the CPU seconds each had used, and
# when one last worked, 0 for never
_LOOKS: dict[str, tuple[float, float, dict[int, float], float]] = renewal.KEPT.setdefault("looks", {})
_ENDS: dict[str, float] = renewal.KEPT.setdefault("ends", {})  # when each lane's turn was last seen to end


def verdict(
    backend: DispatchBackend, state: Lane, record: dict | None, last: str, life: float, now: float
) -> tuple[str, tuple[str, ...]] | None:
    """The event a lane that runs is due, and its text's parts: `lane.stall`, once nothing shows for STALL
    seconds that it lives or works, or once its turn ended ENDED seconds ago and nothing it started works;
    `lane.long`, once it works on without a word for LONG seconds. `last`: the kind of its last sign of life,
    and `life`, when that was; `record`: its launch record, None where steward cannot ask its backend."""
    lane, quiet, turn, first, moved = state.id, now - life, None, now, 0.0
    if not record or quiet < ENDED:
        _LOOKS.pop(lane, None)
    else:
        # Orca's refusal, or files or processes that cannot be read, tell nothing
        with contextlib.suppress(OSError, ValueError, Refused, orca.OrcaError):
            turn = backend.turn(lane)
        if turn and not turn.runs:
            _ENDS[lane] = turn.at
        if turn and turn.runs and now - turn.at < ENDED:
            _LOOKS.pop(lane, None)
        else:
            with contextlib.suppress(OSError, ValueError):
                first, moved = _moved(lane, record, now)
    worked = max(life, moved, turn.at if turn else 0)
    # Before its first heartbeat no turn may have begun, and one that escalated waits for the coordinator
    waits = state.phase is None or last == "lane.escalation"
    ended = turn and not turn.runs and not turn.waits and not waits
    if ended and now - worked >= ENDED and now - first >= ENDED:
        ago = clock.span(now - turn.at)
        return "lane.stall", (f"its turn ended {ago} ago without a report, and nothing it started works",)
    if now - worked >= STALL:
        silent = f"no heartbeat or phase change for {clock.span(quiet)} (phase "
        return "lane.stall", (silent, Written(state.phase or "-"), ")")
    if quiet >= LONG:
        return "lane.long", (
            f"{_doing(turn, max(life, _ENDS.get(lane, 0)), now)}, last seen at work "
            f"{clock.span(now - worked)} ago, with no heartbeat or phase change for {clock.span(quiet)}",
        )
    return None


def _doing(turn: Turn | None, began: float, now: float) -> str:
    """What a lane that works does, and for how long: a turn runs since its last sign of life or the last
    turn seen to end, whichever came later (`began`)."""
    if turn is None:
        return "what its agent started still works"
    if turn.runs:
        return f"a turn has run for {clock.span(now - began)}"
    return f"its turn ended {clock.span(now - turn.at)} ago, and what it started still works"


def _moved(lane: str, record: dict, now: float) -> tuple[float, float]:
    """When the processes the lane's agent started were first looked at, and when one last worked, 0 for
    never: between two looks a new one began, or they used BUSY seconds of CPU. One that only waits, for the
    network or for good, shows no work."""
    first, last, used, moved = _LOOKS.get(lane, (now, 0.0, None, 0.0))
    if now - last >= LOOK:
        seen = process.started(record["worktree"], record.get("agent") or "")
        if used is not None:
            began = seen.keys() - used.keys()
            moved = now if began or sum(seen[pid] - used[pid] for pid in seen) >= BUSY else moved
        _LOOKS[lane] = first, now, seen, moved
    return first, moved
