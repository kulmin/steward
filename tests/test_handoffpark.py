"""`steward handoff --park` (`handoffpark`): each live lane told to park, waited for and parked, or, before
any lane is told, each case parking cannot change refused by name; a live gate parked as it is, never told."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import handofffixtures
import pytest
from handofffixtures import drained, logged, park, refused, told, unchanged
from lanefixtures import git, stop

from steward import blobs, cli, filesystem, handoffpark, laneaction, lanerecord, lanes, process, refusals
from steward.move import PAUSED
from steward.project import register

# The fixtures of handoff's tests
lab = handofffixtures.lab
syncthing = handofffixtures.syncthing


# What the fake agent of a lane `handoff --park` tells does once it reads the message, by the state a row puts
# it in, then it reports done: it pushes its work to its branch (`pushed`), pushes it only to another branch
# (`absent`), or pushes its branch and then a commit only to another branch (`behind`)
TOLD = {
    "pushed": "git push --quiet origin HEAD",
    "absent": "git push --quiet origin HEAD:refs/heads/elsewhere",
    "behind": "git push --quiet origin HEAD && git commit --quiet --allow-empty -m more && "
    "git push --quiet origin HEAD:refs/heads/elsewhere",
}


@pytest.mark.parametrize("state", TOLD)
def test_a_handoff_parks_each_live_lane_or_refuses_by_name_handing_nothing_off(
    lab, syncthing, monkeypatch, capsys, state
):
    lab.set_behaviour(
        "until steward lane check | grep -q 'parks this lane'; do sleep 0.05; done\n"
        "git commit --quiet --allow-empty -m wip\n"
        f"{TOLD[state]}\n"
        "steward lane done --outcome succeeded --body parked\n"
    )
    lane = lab.started("--kind", "author")
    branch = f"steward/{lane.lower()}"
    worktree = Path(lanerecord.record(lab.root, lane)["worktree"])
    try:
        # Named while it has not reported done
        assert told(lab, monkeypatch, capsys, lane).startswith(
            "steward handoff: lanes told to park have not reported done in 0 s; let each finish (`steward "
            "lane show <lane>`), or retire one that cannot (`steward lane retire <lane>`), then `steward "
            "handoff --park` again, which waits for them again; `steward handoff` again is safe. The lanes: "
            f"{lane} ("
        )
        # Its done report is in the inbox: a run again refuses there before it parks
        assert "the inbox: 1 entries are not delivered yet" in refused(capsys, "--park")
        assert unchanged(lab)
        assert "lane.parked" not in lab.kinds(lane) and worktree.is_dir()
        drained(capsys)
        if state != "pushed":  # once it is drained, a run again stops it, its tree kept, as its HEAD is not
            # on its branch
            said = refused(capsys, "--park")
            assert unchanged(lab)
            assert "lane.parked" not in lab.kinds(lane) and worktree.is_dir()
            must = (
                f"lane {lane} is stopped, not parked, its worktree kept ({filesystem.disk_use(worktree)}): "
            )
            must = f"steward handoff: {must}origin's branch of lane {lane} must hold its HEAD for a park: "
            assert said.startswith(must)
            assert lab.kinds(lane)[-1] == "lane.stopped"
            if state == "absent":
                assert "origin has no ref of the exact name steward fetches; push it" in said
            else:
                head = git("rev-parse", "HEAD", cwd=worktree)
                assert (
                    f"it does not; push its HEAD there from its worktree {worktree}, then park it again"
                    in said
                )
                assert said.endswith(f". The branch: {branch}. Its HEAD: {head}\n")
            return
        # Once it is drained, a run again parks it, told once, at its branch's tip on origin
        assert cli.main(["handoff", "--park"]) == 0
        assert lab.kinds(lane).count("lane.message") == 1
        assert lab.kinds(lane)[-2:] == ["lane.retired", "lane.parked"] and not worktree.exists()
        (parked,) = logged(lab, "lane.parked")
        assert parked["data"]["head"] == git("rev-parse", branch, cwd=lab.origin)
    finally:
        stop(lab)


# What each case leaves that parking cannot change, which `--park` refuses before it tells, stops or parks any
# lane: a lane it does not park, in the log, settled and not retired (`settled`, probe P2), or on this host's
# record alone, not retired (`unretired`) (step 1); an undelivered inbox entry (3); a retired lane's
# supervisor still running, and a parked lane's worktree there again (4); a dirty tool checkout (2), a
# conflict copy of the vault (5), a `--to` device that shares nothing (6); and a second live lane, by its
# record and the log: its brief not in the store, its record an older steward's, with no digest of its start
# and no repo (`unrecorded`, before #125), its agent exited before it had a session, its tmux new-session
# unanswered, or, on Orca, never dispatched
BEFORE = {
    "settled": "lanes are not retired; ",
    "unretired": "lanes are not retired; ",
    "inbox": "the inbox: 1 entries are not delivered yet",
    "supervisor": "lane lane_2's supervisor (pid ",
    "reappeared": "lane lane_2 is parked, but its worktree ",
    "code": "has changes git has not committed",
    "vault": "a Syncthing conflict copy of the vault is there",
    "device": "no device of that name or ID shares the Syncthing folder that holds",
    "unpausable": "steward cannot pause Syncthing",
    "moving": " holds Syncthing paused for its own move",  # another root, at the path it is registered at
    "moved": " holds Syncthing paused for its own move",  # and one moved, registered at its old path alone
    "unbriefed": "'s brief cannot be read here: no blob ",
    "unrecorded": "'s brief cannot be read here: no `lane.started` in the log here is the start steward "
    "recorded of it",
    "exited": " cannot be told to park: lane {lane} exited before its agent had a session, so nothing can "
    "resume it",
    "unresolved": " cannot be told to park: lane {lane}'s supervisor, whose tmux new-session gave no answer, "
    "may still start, so nothing is sent",
    "undispatched": " cannot be told to park: lane {lane} was never dispatched to an Orca worker from this "
    "host",
}

UNTOLD = "; retire it with `steward lane retire {lane}` instead, then hand off"

UNPARKED = "; no redispatch could start it again, so let it finish and retire it, then hand off"

SECOND = ("unbriefed", "unrecorded", "exited", "unresolved", "undispatched")  # a second live lane's cases

HERE = ("unpausable", "moving", "moved")  # what only `--here` asks: whether Syncthing can be paused for it


@pytest.mark.parametrize("state", BEFORE)
def test_a_park_refuses_what_parking_cannot_change_before_it_tells_any_lane(
    lab, syncthing, monkeypatch, capsys, isolated_env, state
):
    lab.set_behaviour("until steward lane check | grep -q 'parks this lane'; do sleep 0.05; done\n")
    told = [lab.started("--kind", "author")]
    monkeypatch.setattr(handoffpark, "PARK_WAIT", 1)
    environ, sleeper = dict(os.environ), None
    try:
        if state in SECOND:
            told.append(second := lab.started("--kind", "author", spec="Do the other thing."))
            # Its supervisor on record, so no write of the start's comes after a case's
            lab.wait(lambda: (lanerecord.record(lab.root, second).get("supervisor") or {}).get("pid"))
            path = lanerecord.record_path(lab.root, second)
            record = json.loads(path.read_text())
        if state == "unbriefed":
            sha = blobs.ref(b"Do the other thing.").removeprefix(blobs.PREFIX)
            (lab.root / "state" / "blobs" / sha[:2] / sha).unlink()
        elif state == "unrecorded":
            path.write_text(
                json.dumps({key: record[key] for key in record if key not in ("slug", "started")})
            )
        elif state == "exited":
            lanerecord.update_record(lab.root, second, exited=True, session=None)
        elif state == "unresolved":
            lanerecord.update_record(lab.root, second, supervisor={"tmux": "steward-x"})
        elif state == "undispatched":
            lanerecord.update_record(lab.root, second, backend="orca")
        elif state == "code":
            (lab.tool / "README").write_text("changed\n")
        elif state == "vault":
            (lab.root / "vault").mkdir(exist_ok=True)
            (lab.root / "vault" / "agents.sync-conflict-20261106-120000-PEERPEE.kdbx").write_bytes(b"kdbx")
        elif state in ("settled", "inbox"):  # it reported done; retired too, its report not delivered
            started = {"lane": "lane_2", "backend": "plain"}
            lanes.append(lab.root, "lane_2", "lane.started", started, environ, by="root")
            done = {"outcome": "succeeded", "body": "ok"}
            lanes.append(lab.root, "lane_2", "lane.done", done, environ, by="lane:lane_2")
            if state == "inbox":
                lanes.append(lab.root, "lane_2", "lane.retired", {}, environ, by="root")
        elif state == "unretired":
            lanerecord.write_record(lab.root, "lane_2", {"backend": "plain", "kind": "author"})
        elif state == "supervisor":
            sleeper = subprocess.Popen(["sleep", "60"])
            supervisor = {"pid": sleeper.pid, "pid_start": process.start_time(sleeper.pid)}
            record = {"backend": "plain", "retired": True, "supervisor": supervisor}
            lanerecord.write_record(lab.root, "lane_2", record)
        elif state == "reappeared":
            tree = lab.root / "local" / "worktrees" / "lane_2"
            tree.mkdir(parents=True)
            record = {"backend": "plain", "retired": True, "parking": True, "parked": "ab" * 20}
            lanerecord.write_record(lab.root, "lane_2", {**record, "worktree": str(tree)})
            lanes.append(lab.root, "lane_2", "lane.parked", {"head": "ab" * 20}, environ, by="root")
        elif state == "unpausable":
            syncthing.configure(isolated_env, "127.0.0.1:1")  # no Syncthing answers there
        elif state in ("moving", "moved"):
            other = lab.tmp / "other" if state == "moving" else isolated_env / "Projects" / "Other"
            (other / "local").mkdir(parents=True)
            (other / "project.toml").touch()
            (other / "local" / PAUSED).write_text("projects")
            if state == "moving":
                register(other, os.environ)
        here = ["--here"] if state in HERE else []
        said = refused(capsys, "--park", *here, *(["--to", "no-such-device"] if state == "device" else []))
        if len(told) == 2:  # named, with its remedy
            assert said.startswith(f"steward handoff: lane {told[1]}{BEFORE[state].format(lane=told[1])}")
            remedy = UNPARKED if state in ("unbriefed", "unrecorded") else UNTOLD.format(lane=told[1])
            assert said.endswith(f"{remedy}; `steward handoff` again is safe\n")
        else:
            assert BEFORE[state] in said
            status = {"settled": "done", "unretired": "not retired on this host"}.get(state)
            assert status is None or said.endswith(f". The lanes: lane_2 ({status})\n")
        assert unchanged(lab) and not syncthing.patched
        for lane in told:  # each still live, untold, unstopped, its tree there
            assert "lane.message" not in lab.kinds(lane) and not lanerecord.record(lab.root, lane).get(
                "parking"
            )
            assert not {"lane.stopped", "lane.retired"} & set(lab.kinds(lane))
            assert Path(lanerecord.record(lab.root, lane)["worktree"]).is_dir()
    finally:
        if sleeper:
            sleeper.kill()
            sleeper.wait()
        stop(lab)


def test_a_park_stops_a_live_gate_and_parks_it_as_it_is_never_telling_it(lab, syncthing, monkeypatch, capsys):
    head = git("rev-parse", "refs/pull/7/head", cwd=lab.origin)
    lab.set_behaviour("until steward lane check | grep -q 'parks this lane'; do sleep 0.05; done\n")
    gate = lab.started("--kind", "gate", "--pr", "7", "--head", head)
    monkeypatch.setattr(handoffpark, "PARK_WAIT", 1)
    try:
        assert cli.main(["handoff", "--park"]) == 0
        out = capsys.readouterr().out
        assert f"lanes: parked {gate} at {head}\n" in out and "told" not in out
        assert "lane.message" not in lab.kinds(gate)
        assert lab.kinds(gate)[-2:] == ["lane.retired", "lane.parked"]
        (parked,) = logged(lab, "lane.parked")
        assert parked["data"] == {"head": head, "report": None}
    finally:
        stop(lab)


def test_a_park_of_a_lane_whose_record_names_no_repo_asks_the_origin_project_toml_names(
    lab, syncthing, monkeypatch, capsys
):
    lab.set_behaviour(
        "until steward lane check | grep -q 'parks this lane'; do sleep 0.05; done\n"
        "git commit --quiet --allow-empty -m wip && git push --quiet origin HEAD\n"
        "steward lane done --outcome succeeded --body parked\n"
    )
    lane = lab.started("--kind", "author")
    lab.wait(lambda: (lanerecord.record(lab.root, lane).get("supervisor") or {}).get("pid"))
    path = lanerecord.record_path(lab.root, lane)  # as an older steward's names none (#125)
    path.write_text(json.dumps({k: v for k, v in json.loads(path.read_text()).items() if k != "slug"}))
    try:
        told(lab, monkeypatch, capsys, lane)
        park(capsys)
        (parked,) = logged(lab, "lane.parked")
        assert parked["data"]["head"] == git("rev-parse", f"steward/{lane.lower()}", cwd=lab.origin)
    finally:
        stop(lab)


@pytest.mark.parametrize("state", ["untellable", "unread"])
def test_a_park_refuses_a_lane_it_cannot_tell_or_whose_head_it_cannot_read(
    lab, syncthing, monkeypatch, capsys, state
):
    lab.set_behaviour(
        "until steward lane check | grep -q 'parks this lane'; do sleep 0.05; done\n"
        if state == "untellable"
        else "steward lane done --outcome succeeded --body done\n"
    )
    lane = lab.started("--kind", "author")
    launch = lanerecord.record(lab.root, lane)
    try:
        if state == "untellable":

            def unsent(backend, lane, body):
                raise refusals.Refused("tmux cannot reach it")

            monkeypatch.setattr(laneaction.BACKENDS["plain"], "send", unsent)
        else:  # told by an earlier run, it reported done, which the coordinator drained, an ack that leaves
            # it to the park; then its tree and git directory went
            lanerecord.update_record(lab.root, lane, parking=True)
            lab.wait_kind(lane, "lane.exited")
            assert cli.main(["inbox", "drain"]) == 0
            delivery = capsys.readouterr().out.split()[1]
            assert cli.main(["inbox", "drain", "--ack", delivery]) == 0
            shutil.rmtree(launch["worktree"])
            shutil.rmtree(launch["gitdir"])
        said = refused(capsys, "--park")
        assert unchanged(lab) and "lane.parked" not in lab.kinds(lane)
        if state == "untellable":
            assert said.startswith(
                f"steward handoff: lane {lane} cannot be told to park: tmux cannot reach it; retire it with "
                f"`steward lane retire {lane}` instead, then hand off"
            )
            assert "lane.message" not in lab.kinds(lane) and not lanerecord.record(lab.root, lane).get(
                "parking"
            )
        else:
            assert said.startswith(
                f"steward handoff: lane {lane} is stopped, not parked: steward cannot read lane {lane}'s "
                "HEAD, so it cannot tell whether origin holds it; "
            )
    finally:
        stop(lab)
