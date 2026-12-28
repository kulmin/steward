"""`steward handoff --park`: each live lane checked that it can be parked (`live_lanes`), then told to push
its work and report done, waited for, and retired as a park, for `steward lane redispatch` on the next machine
(`park_lanes`)."""

from __future__ import annotations

import time
from pathlib import Path

from steward import expect, handoffsync, laneaction, lanerecord, laneretire, lanes, log
from steward.park import briefed
from steward.refusals import Marked, Refusal, Refused, Written, parts

PARK_WAIT = 600.0  # seconds `--park` waits for the lanes it told to report done
# What `--park` tells each live lane (`steward lane send`)
PARK = (
    "`steward handoff --park` parks this lane, so the project can move to another machine: commit your work "
    "in progress and push it to your branch (on no branch, leave your worktree clean at the commit it "
    "started at), add what you found and what is left to your report (open one with `steward report write` "
    "if you have none), then `steward lane done`. The next machine starts a lane from your brief and that "
    "report, on your branch or, if you have none, at your PR's head."
)
_say = log.say


def live_lanes(root: Path, environ: dict[str, str]) -> list[str]:
    """Each live lane of this host's that `--park` has not told yet, each refused, by name, unless its record
    and the log show it can be parked: the start its record holds the digest of is in the log, with a brief
    that can be read here (`park.briefed`), which a redispatch starts it again from, so an older steward's
    record, which holds none, refuses; and, but for a gate, it can be told (`deliverable`)."""
    live = []
    for lane, launch in lanerecord.records(root).items():
        state = lanes.read(root, lane)
        if launch.get("retired") or launch.get("parking") or state is None or state.status in lanes.TERMINAL:
            continue
        unbriefed = "; no redispatch could start it again, so let it finish and retire it, then hand off"
        briefed(root, lane, launch.get("started"), unbriefed)
        if launch["kind"] != "gate":
            try:
                laneaction.owner_backend(root, lane, environ).deliverable(lane, "lane.message")
            except Refused as error:
                raise _untold(lane, error) from None
        live.append(lane)
    return live


def _untold(lane: str, error: Refused) -> Refusal:
    """The refusal of a park that cannot tell the lane, by what `error`, its backend's refusal, says."""
    cannot = Marked((f"lane {lane} cannot be told to park: ",)).then(*parts(error))
    return Refusal(*cannot.then(f"; retire it with `steward lane retire {lane}` instead, then hand off"))


def park_lanes(root: Path, live: list[str], environ: dict[str, str]) -> None:
    """Park each lane of this host's `live` names, and each one an earlier run began to (DESIGN §6.6 step 1):
    record each as `parking` on its launch record, then tell each but a gate, which has nothing to push, to
    push its work and report done (`PARK`), once (`_told`); wait, at most PARK_WAIT, until each lane told has
    settled; then retire each as a park (`laneretire.retire`), a gate as it is: its agent stopped, its tree
    clean and its HEAD on origin's branch, it is recorded `parked` with that branch's tip and its report.
    Safe to make again: a run again tells only the lanes not told yet, waits for those told, and parks each
    settled one, a park cut off after any of its writes too; a lane told that is retired otherwise, or
    parked, is past. One that cannot be told, one that does not settle in time, and one whose park keeps its
    tree, refuse by name."""
    for lane in live:  # recorded before it is told, so a run cut off between the two tells it (below)
        lanerecord.update_record(root, lane, parking=True)
    # Each to park and not past: not retired, or retired by its park, cut off before its `lane.parked`; and
    # of them each but a gate, whose done it waits for, told while it has not settled and the log holds no
    # park message of root's to it yet, so once
    parks, told = [], []
    for lane, launch in lanerecord.records(root).items():
        state = lanes.read(root, lane)
        if not launch.get("parking") or not state or state.parked is not None:
            continue
        if launch.get("retired") and not launch.get("parked"):
            continue
        parks.append(lane)
        if launch["kind"] == "gate":
            continue
        told.append(lane)
        if state.status not in lanes.TERMINAL and not _told(root, lane):
            try:
                laneaction.owner_backend(root, lane, environ).send(lane, PARK)
            except Refused as error:  # left as it was: a run again checks it as a live lane (`live_lanes`)
                lanerecord.update_record(root, lane, parking=False)
                raise _untold(lane, error) from None
            _say(f"lanes: told {lane} to park")
    deadline = time.monotonic() + PARK_WAIT
    while unsettled := {
        lane: status for lane in told if (status := laneaction.state(root, lane).status) not in lanes.TERMINAL
    }:
        if time.monotonic() >= deadline:
            late = (
                f"lanes told to park have not reported done in {PARK_WAIT:g} s; let each finish (`steward "
                "lane show <lane>`), or retire one that cannot (`steward lane retire <lane>`), then `steward "
                "handoff --park` again, which waits for them again"
            )
            named = ", ".join(f"{lane} ({status})" for lane, status in sorted(unsettled.items()))
            raise Refusal(*Marked((late,)).marked("The lanes", Written(named)))
        time.sleep(handoffsync.POLL)
    for lane in parks:
        # As `lane retire` closes them; before the park, as a run again skips a lane recorded parked
        expect.close_lane(root, environ, lane)
        try:
            _, comma, folder = laneretire.retire(root, lane, False, environ, park=True).partition(",")
        except laneretire.Kept as kept:
            stopped = (f"lane {lane} is stopped, not parked{kept.held}: ", *parts(kept))
            raise Refusal(
                *Marked(stopped).then("; once that is cleared, `steward handoff --park` parks it")
            ) from None
        if (state := laneaction.state(root, lane)).status == "parked":
            _say(f"lanes: parked {lane} at {state.parked.get('head')}{comma}{folder}")


def _told(root: Path, lane: str) -> bool:
    """Whether the log holds root's park message to the lane (`PARK`), as its backend's `send` writes it: one
    of the lane's own actor tells it nothing."""
    return any(
        row["kind"] == "lane.message" and row["actor"] == "root" and lanes.event_data(row).get("text") == PARK
        for row in lanes.history(root, lane)
    )
