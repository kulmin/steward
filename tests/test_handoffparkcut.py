"""`steward handoff --park` cut off after any of its writes (`systemfixtures.cut`), and the run again that
finishes it once: a size split of `test_handoffpark.py`, which would be over 400 lines with it."""

import os
from pathlib import Path

import handofffixtures
import pytest
from handofffixtures import park
from lanefixtures import WAIT, git, stop
from leasefixtures import commit, read
from systemfixtures import Cut, cut

from steward import (
    cli,
    expect,
    handoff,
    handoffpark,
    handoffsync,
    laneaction,
    lanerecord,
    laneremove,
    lanes,
    leasechange,
)
from steward import park as park_module

# The fixtures of handoff's tests
lab = handofffixtures.lab
syncthing = handofffixtures.syncthing


# The fake agent of a lane the park cut-off rows park: it reports it runs, so a row parks it only then and no
# park wait races its start (#654); once root's park message is in its log, never one of its own actor's, and
# the park waits for it (`{go}`), it commits and pushes its work, writes its report and reports done
PARKING = (
    "steward lane heartbeat --phase working\n"
    "until steward lane show \"$STEWARD_LANE\" | grep -q '  root  lane.message  .*parks this lane'; do "
    "sleep 0.05; done\n"
    "until [ -e {go} ]; do sleep 0.05; done\n"
    "steward lane check > /dev/null\n"
    "git commit --quiet --allow-empty -m wip && git push --quiet origin HEAD\n"
    'id=$(steward report write --kind investigation --title wip) && echo left | steward report append "$id"\n'
    "steward lane done --outcome succeeded --body parked\n"
)


def _any(*args, **kwargs):
    return True


def _kind(kind):
    return lambda root, lane, event, *args, **kwargs: event == kind


def _field(key):
    return lambda *args, **kwargs: key in kwargs


# Each write of `handoff --park` for a live lane, in order, by where a row cuts the park off just after it
# (`systemfixtures.cut`, at the call that makes the next write): `(owner, name, when)`. Before the first,
# nothing is written. A redispatch from where its park recorded the tip and no `lane.parked` names the retire
# that records it (`UNRECORDED`), and from where its agent is stopped and no tip recorded, following the lane
PARK_CUTS = {
    "untold": (lanerecord, "update_record", _field("parking")),  # nothing
    "parking": (laneaction.BACKENDS["plain"], "send", _any),  # its record says `parking`; not told
    "told": (laneaction, "state", _any),  # told (root's `lane.message`): its done waits
    "waited": (expect, "close_lane", _any),  # nothing: its done reported
    "stopped": (laneremove, "remove", _any),  # its expectations closed, its agent stopped, its tree checked
    "removed": (lanerecord, "update_record", _field("parked")),  # its tree removed
    "tipped": (lanerecord, "update_record", _field("retired")),  # its record holds the tip checked (`parked`)
    "retired": (lanes, "append", _kind("lane.retired")),  # its record says retired
    "receipted": (park_module, "vouching", _any),  # root's `lane.retired`
    "vouched": (lanes, "append", _kind("lane.parked")),  # the vouch record holds it
    "parked": (handoff, "_stop_watchers", _any),  # root's `lane.parked`, every check made again
    "logged": (leasechange, "release", _any),  # `run.ended` and `handoff`, fsynced and in the index
    "released": (handoffsync, "synced", _any),  # the release, which vouches for it
}

UNRECORDED = ("tipped", "retired", "receipted", "vouched")

REDISPATCHED = ("stopped", "removed", *UNRECORDED)


@pytest.mark.parametrize("cut_at", PARK_CUTS)
def test_a_park_cut_off_after_any_of_its_writes_is_finished_once_by_a_run_again(
    lab, syncthing, monkeypatch, capsys, cut_at
):
    go, look = lab.tmp / "go", laneaction.state
    lab.set_behaviour(PARKING.format(go=go))
    lane = lab.started("--kind", "author")
    branch, worktree = f"steward/{lane.lower()}", Path(lanerecord.record(lab.root, lane)["worktree"])
    lab.wait_kind(lane, "lane.heartbeat")
    monkeypatch.setattr(handoffpark, "PARK_WAIT", WAIT)
    # The lane finishes only once a park waits for it, after it decided whom to tell: so a run again after the
    # tell finds it live
    monkeypatch.setattr(laneaction, "state", lambda root, lane: go.touch() or look(root, lane))
    # A message root sent the lane before the park, which is no park message
    environ, own = dict(os.environ), lanes.actor(lane)
    lanes.append(lab.root, lane, "lane.message", {"text": "carry on"}, environ, by="root")
    try:
        with monkeypatch.context() as patched:
            cut(patched, *PARK_CUTS[cut_at])
            with pytest.raises(Cut):
                park(capsys)
        if cut_at not in ("untold", "parking", "told"):  # it went on, and reported done
            lab.wait_kind(lane, "lane.done")
        # What a lane writes in its own name steers nothing: a park message and a park of its own actor, and a
        # report another lane opens in its name, the latest
        lanes.append(lab.root, lane, "lane.message", {"text": handoffpark.PARK}, environ, by=own)
        lanes.append(lab.root, lane, "lane.parked", {"head": "ab" * 20, "report": None}, environ, by=own)
        opened = {"kind": "investigation", "title": "not its own", "lane": lane}
        lanes.append(lab.root, "lane_2", "report.opened", opened, environ, by="lane:lane_2")
        if cut_at in REDISPATCHED:
            assert cli.main(["lane", "redispatch", lane]) == 1
            remedy = (
                f"its park was cut off before it recorded it parked; `steward lane retire {lane}` records"
                if cut_at in UNRECORDED
                else f"follow it with `steward lane show {lane}`"
            )
            assert remedy in capsys.readouterr().err
        park(capsys)
        # Told once, retired and parked once, at its branch's tip, with its own report; vouched for by the
        # release; its tree gone, its expectation closed
        roots = [event for event in lab.events(lane) if event["actor"] == "root"]
        assert [event["data"] for event in roots if event["kind"] == "lane.message"] == [
            {"text": "carry on"},
            {"text": handoffpark.PARK},
        ]
        assert [event["kind"] for event in roots].count("lane.retired") == 1
        (parked,) = [event["data"] for event in roots if event["kind"] == "lane.parked"]
        (report,) = [event["id"] for event in lab.events(lane) if event["kind"] == "report.opened"]
        assert parked == {"head": git("rev-parse", branch, cwd=lab.origin), "report": report}
        assert f"parked: {lane}:{lanerecord.record(lab.root, lane)['started']}" in commit(lab.origin)[1]
        assert not os.path.lexists(worktree)
        query = "SELECT state FROM expectations WHERE lane = ?"
        assert read(lab.root, lambda connection: [row[0] for row in connection.execute(query, (lane,))]) == [
            "closed"
        ]
    finally:
        stop(lab)


def test_a_lane_that_settles_after_a_park_cut_off_before_its_tell_is_parked_untold_by_a_run_again(
    lab, syncthing, monkeypatch, capsys
):
    go = lab.tmp / "go"
    lab.set_behaviour(
        f"until [ -e {go} ]; do sleep 0.05; done\n"
        "git commit --quiet --allow-empty -m wip && git push --quiet origin HEAD\n"
        "steward lane done --outcome succeeded --body finished\n"
    )
    lane = lab.started("--kind", "author")
    monkeypatch.setattr(handoffpark, "PARK_WAIT", WAIT)
    try:
        with monkeypatch.context() as patched:
            cut(patched, *PARK_CUTS["parking"])
            with pytest.raises(Cut):
                cli.main(["handoff", "--park"])
        go.touch()  # it reports done on its own, untold
        lab.wait_kind(lane, "lane.done")
        park(capsys)
        roots = [event for event in lab.events(lane) if event["actor"] == "root"]
        assert "lane.message" not in [event["kind"] for event in roots]
        (parked,) = [event["data"] for event in roots if event["kind"] == "lane.parked"]
        assert parked["head"] == git("rev-parse", f"steward/{lane.lower()}", cwd=lab.origin)
    finally:
        stop(lab)
