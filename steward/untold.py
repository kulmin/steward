"""What a check of `steward watch lanes` tells, or that it cannot tell, said once while that lasts (`told`).

`UNTOLD` is one set for the whole watcher, never one per module that asks: on one tick the relaunch of a plain
lane (`plainrelaunch`) and its DEAD verdict (`lanewatch`) each ask ps whether its agent runs, so a ps that
fails is said once for the lane, not once by each."""

from __future__ import annotations

from collections.abc import Callable

from steward import config, process, watch
from steward.refusals import Refused

# The lanes whose agent `watch lanes` last could not tell runs (ps or Orca), which it said
UNTOLD: set[str] = set()


def told(lane: str, check: Callable, unknown, failing: set[str]):
    """`check()`, what one of the lane's checks tells, or `unknown` while it cannot tell: ps fails (#339), or
    Orca refuses, times out or answers what steward does not read (`OrcaBackend._orca`). That is said once
    while it lasts, never on its text, which Orca makes new for each refusal, and the lane's other judgements
    go on: a lane whose agent cannot be told to run is taken to run, neither DEAD nor relaunched, and still
    judged STALL, PROMPT, UNSENT and UNPUSHED."""
    try:
        told = check()
    except (process.Unlisted, Refused, config.ConfigError) as error:
        if lane not in failing:
            failing.add(lane)
            watch.say(lane, error)
        return unknown
    failing.discard(lane)
    return told
