"""A resume and the lane slots (`lanestart.start`, `startchecks.room`): a start past the cap refused and a
resume taking the slot of the lane it stops, a start refused for the slots stopping no lane, and a resume
refused once it stopped its lane saying how to run it again, doing the rest of its end when one step fails."""

import contextlib
import errno
import os
import re
import shutil
import sys
import threading

import plainfixtures
import pytest
from helpers import TIMEOUT
from lanefixtures import CHOSEN, git
from logfixtures import T0, forge
from rootfixtures import limit_lanes
from startfixtures import ONE_STARTED
from systemfixtures import set_memory

from steward import (
    cache,
    cli,
    expect,
    gitfetch,
    lanelock,
    lanerecord,
    lanes,
    locks,
    plain,
    plainspawn,
    plaintmux,
    refusals,
)
from steward.project import register, registry_path

# The fixtures of the plain lane tests
lab = plainfixtures.lab


FULL = "every lane slot on this host is in use (1 of [lanes] max 1): wait for one to settle"


def test_lane_start_refuses_past_the_lane_cap_and_a_resume_takes_the_slot_of_the_lane_it_stops(lab):
    # `[lanes] max` counts the lanes live or starting (#543): a start past it is refused by name and writes no
    # launch record, while a resume stops the lane it takes over, so it takes that lane's slot. Another host's
    # live lane in the log takes none here (#788).
    lab.set_behaviour("exec sleep 60")
    limit_lanes(lab.root, max=1)
    forge(lab.root, "lane.started", (T0, {"lane": "lane_1", "kind": "author", "backend": "plain"}))
    assert lab.status("lane_1") == "starting"
    lane = lab.started("--kind", "author", "--pr", "7")
    refused = lab.start("--kind", "author")
    assert (refused.returncode, refused.stderr) == (1, f"steward lane start: {FULL}\n")
    assert list(lanerecord.records(lab.root)) == [lane]
    resumed = lab.started("--kind", "author", "--pr", "7", "--resume", lane)
    assert lanerecord.owned(lab.root, lane)["resumed_by"] == resumed


def _resume(lab, lane):
    """`lane start --resume lane`, in this process, as its patches leave it: its exit code."""
    (spec := lab.tmp / "spec.md").write_text("Do the thing.")
    argv = ["lane", "start", *CHOSEN, "--kind", "author", "--pr", "7", "--resume", lane, "--spec", str(spec)]
    return cli.main(argv)


@pytest.mark.parametrize("cause", ["cap", "lock", "cache"])
def test_a_start_refused_for_the_lane_slots_stops_no_lane(lab, monkeypatch, capsys, cause):
    # A start refused for the lane slots, at the cap, by their lock or by the cache they are counted from,
    # changes nothing (#543): they are counted before anything is made, so a resume refused stops no lane. At
    # the cap, the slots but the resumed lane's are full, here with a start left unfinished.
    lab.set_behaviour("exec sleep 60")
    lane = lab.started("--kind", "author", "--pr", "7")
    lab.wait_ran(lane)
    limit_lanes(lab.root, max=1)
    monkeypatch.chdir(lab.root)
    status, lock = lab.status(lane), registry_path(os.environ).parent
    if cause == "cap":
        lanerecord.write_record(lab.root, "lane_unfinished", {"backend": "plain", "kind": "author"})
    elif cause == "lock":  # no directory of steward's there to lock
        shutil.rmtree(lock)
        lock.write_text("")
    records = lanerecord.records(lab.root)

    def busy(root, **_):
        raise cache.Busy("database is locked")

    with monkeypatch.context() as start:  # only for the start, never the lab's own steps
        if cause == "cache":
            start.setattr(cache, "refresh", busy)
        code = _resume(lab, lane)
    said = capsys.readouterr().err
    assert code == 1, said
    if cause == "cap":
        assert said == f"steward lane start: {FULL}\n"
    assert lanerecord.records(lab.root) == records
    assert lab.status(lane) == status and "lane.stopped" not in lab.kinds(lane)


def _stopped(lab, lane, retired="", launched=None):
    """The words of a resume refused once it has stopped `lane`: where its commits are, and how to run it
    again, once the lane it names is `retired` too; or what lists both lanes, once the new one `launched`."""
    branch = lanerecord.owned(lab.root, lane)["branch"]
    tip = git("rev-parse", branch, cwd=lab.source)
    then = f": once the cause is put right{retired}, run `steward lane start --resume {lane}` again"
    if launched:
        then = f", or in lane {launched} where its agent committed since: `steward now` lists both"
    return f"; lane {lane} is stopped, its commits on branch {branch} at {tip}{then}"


@pytest.mark.parametrize("last", ["slot", "memory"])
def test_a_start_that_takes_the_room_a_resume_freed_refuses_the_resume_with_how_to_run_it_again(
    lab, monkeypatch, capsys, last
):
    # A start counts the slots and the host's memory again as it takes its own, by its launch record, under
    # the one lock of the host's starts (#543, #595), so two never both take the last, though they are of two
    # projects: here one takes what a resume freed as it stopped its lane, holding the lock while the resume
    # waits for it, and the resume, refused once it has stopped that lane, says the lane lost nothing and how
    # to resume it again.
    lab.set_behaviour("exec sleep 60")
    lane = lab.started("--kind", "author", "--pr", "7")
    monkeypatch.chdir(lab.root)
    if last == "slot":
        limit_lanes(lab.root, max=1)
        root, taken, full = lab.root, "lane_other", FULL
    else:
        set_memory(5000, total=16384)  # for one lane
        register(root := lab.tmp / "other", os.environ)
        (root / "local").mkdir(parents=True)
        taken, full = (
            lanes.new_id(os.environ),
            "the host has 5000 MiB of memory available, and " + ONE_STARTED,
        )
    home, real, flocked = registry_path(os.environ).parent, gitfetch.resolve_target, locks.flocked
    held, asked, starting = threading.Event(), threading.Event(), contextlib.ExitStack()

    def other():
        starting.enter_context(lanelock.locked(root, taken))  # as its start holds it, till the resume refused
        with locks.flocked(os.open(home, os.O_RDONLY)):
            held.set()
            asked.wait(TIMEOUT)  # until the resume asks for the lock, or ended without
            lanerecord.write_record(root, taken, {"backend": "plain", "kind": "author"})

    taker = threading.Thread(target=other)

    def asks(descriptor, **how):
        if os.path.samestat(os.fstat(descriptor), os.stat(home)):
            asked.set()
        return flocked(descriptor, **how)

    def resolve_target(*args, **kwargs):  # once the resume has stopped its lane
        taker.start()
        assert held.wait(TIMEOUT)
        monkeypatch.setattr(locks, "flocked", asks)
        return real(*args, **kwargs)

    monkeypatch.setattr(gitfetch, "resolve_target", resolve_target)
    with starting:
        code = _resume(lab, lane)
        asked.set()
        taker.join(TIMEOUT)
    said = capsys.readouterr().err
    assert code == 1, said
    assert re.fullmatch(rf"steward lane start: lane_\w+: {re.escape(full + _stopped(lab, lane))}\n", said)
    assert taken in lanerecord.records(root) and lab.status(lane) == "stopped"
    assert set(lanerecord.records(lab.root)) - {taken} == {lane}


@pytest.mark.parametrize("cause", ["hand-over", "fetch", "lane's lock", "lock", "cache", "checkout"])
def test_a_resume_refused_once_it_stopped_its_lane_says_how_to_run_it_again(lab, monkeypatch, capsys, cause):
    # The hand-over's end, once the worktree is detached, the fetch (#601), the new lane's lock, the slots' or
    # the cache they are counted from as a start takes its slot (#543), or the checkout may refuse a resume
    # that has stopped its lane: each says where the lane's commits are and how to resume it again, and is
    # logged.
    lab.set_behaviour("exec sleep 60")
    lane = lab.started("--kind", "author", "--pr", "7")
    lab.wait_ran(lane)
    limit_lanes(lab.root, max=1)
    monkeypatch.chdir(lab.root)
    lock, real = registry_path(os.environ).parent, gitfetch.resolve_target

    def busy(*_, **__):
        raise cache.Busy("database is locked")

    def unmade(*_):
        raise refusals.Refusal("no checkout")

    def resolve_target(*args, **kwargs):  # once the resume has stopped its lane, before the second count
        if cause == "fetch":
            lab.origin.rename(lab.tmp / "gone")
        elif cause == "checkout":
            start.setattr(plain, "add_worktree", unmade)
        elif cause == "lane's lock":  # no file can be made there
            lanerecord.state_dir(lab.root).chmod(0o500)
        elif cause == "lock":  # no directory of steward's there to lock
            shutil.rmtree(lock)
            lock.write_text("")
        else:
            start.setattr(cache, "refresh", busy)
        return real(*args, **kwargs)

    records = lanerecord.records(lab.root)
    with monkeypatch.context() as start:  # only for the start, never the lab's own steps
        start.setattr(gitfetch, "resolve_target", resolve_target)
        if cause == "hand-over":
            start.setattr(expect, "close_lane", busy)
        code = _resume(lab, lane)
    lanerecord.state_dir(lab.root).chmod(0o700)
    said = capsys.readouterr().err
    assert code == 1, said
    assert said.startswith("steward lane start: lane_") and _stopped(lab, lane) in said
    if cause in ("hand-over", "cache"):
        assert "database is locked" in said
    (refused,) = (event["data"]["reason"] for event in lab.events() if event["kind"] == "lane.refused")
    assert _stopped(lab, lane) in refused
    left = {
        each: record for each, record in lanerecord.records(lab.root).items() if not record.get("retired")
    }
    assert left == records and lab.status(lane) == "stopped"


def _full(call, when):
    """`call`, on a disk that is full once it is to write `when`."""

    def fails(*args, **kwargs):
        if when in (*args, *kwargs):
            raise OSError(errno.ENOSPC, "No space left on device")
        return call(*args, **kwargs)

    return fails


@pytest.mark.parametrize("failed", ["print", "log", "removal", "launch"])
def test_a_refused_resume_does_the_rest_of_its_end_when_one_step_fails(lab, monkeypatch, capsys, failed):
    # A refusal whose words no one reads any more is still logged and its lane retired; one that cannot be
    # logged, or whose worktree's removal cannot be recorded, still names its cause and steps that work, the
    # lane slot it may still hold included (#601). Once the new lane may have launched, its agent may have
    # committed, so the step never says to run the resume again, which would refuse for good.
    lab.set_behaviour("exec sleep 60")
    lane = lab.started("--kind", "author", "--pr", "7")
    limit_lanes(lab.root, max=1)
    monkeypatch.chdir(lab.root)

    def refused(*_, **__):
        raise plaintmux.Unanswered("no answer")

    def unread(*_):
        raise BrokenPipeError(errno.EPIPE, "Broken pipe")

    with monkeypatch.context() as start:
        start.setattr(*(plainspawn, "spawn") if failed == "launch" else (plain, "add_worktree"), refused)
        if failed == "print":
            start.setattr(sys.stderr, "write", unread)
        elif failed == "log":
            start.setattr(lanes, "append", _full(lanes.append, "lane.refused"))
        elif failed == "removal":
            start.setattr(lanerecord, "update_record", _full(lanerecord.update_record, "removing"))
        code = _resume(lab, lane)
    said = capsys.readouterr().err
    (new,) = set(lanerecord.records(lab.root)) - {lane}
    assert code == 1, said
    if failed == "print":
        assert lab.kinds(new) == ["lane.refused", "lane.retired"]
        return
    words = {"removal": {"retired": f" and lane {new} is retired"}, "launch": {"launched": new}}
    assert f"steward lane start: {new}: no answer{_stopped(lab, lane, **words.get(failed, {}))}" in said, said
    if failed == "log":
        assert said.endswith(
            f"steward lane start: {new}: its refusal is not all logged: [Errno 28] No space left on device; "
            f"its record may hold a slot until `steward lane retire {new}`\n"
        )
        assert cli.main(["lane", "retire", new]) == 0 and _resume(lab, lane) == 0


@pytest.mark.parametrize(
    ("unwritten", "what"),
    [("lane.supervisor", "supervisor"), ("resumed_by", "expectation"), ("expect.added", "expectation")],
)
def test_a_start_that_cannot_record_all_once_its_agent_runs_warns_and_keeps_its_lane_live(
    lab, monkeypatch, capsys, unwritten, what
):
    # The agent runs, so a `lane.refused` would log a healthy lane failed, for good (#601).
    lab.set_behaviour("exec sleep 60")
    lane = lab.started("--kind", "author", "--pr", "7")
    monkeypatch.chdir(lab.root)
    with monkeypatch.context() as start:
        start.setattr(lanes, "append", _full(lanes.append, unwritten))
        start.setattr(lanerecord, "update_record", _full(lanerecord.update_record, unwritten))
        code = _resume(lab, lane)
    out, said = capsys.readouterr()
    (new,) = set(lanerecord.records(lab.root)) - {lane}
    # the fixture ends only what the log names
    plainspawn.end_supervisor(new, lanerecord.owned(lab.root, new))
    cause = f"its {what} is not logged: [Errno 28] No space left on device"
    assert (code, out, said) == (0, f"{new}\n", f"steward lane start: {new}: it runs; {cause}\n")
    assert "lane.refused" not in lab.kinds(new) and lab.status(new) not in lanes.TERMINAL
