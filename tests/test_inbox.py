"""`steward inbox`: what a drain delivers, holds back and acknowledges, on either backend."""

import os
import re
import subprocess
from pathlib import Path

from helpers import CHECKOUT, steward
from logfixtures import T0, forge, logged, masked, planted, report
from rootfixtures import on_host

from steward import blobs, cache, events, filesystem, inbox, inboxack, lanelive, lanelock, lanerecord, lanes
from steward.log import fitted
from steward.refusals import Written


def test_watch_inbox_delivers_the_same_lines_for_a_round_trip_on_either_backend(either_lab, watching):
    lab = either_lab
    go = lab.tmp / "go"
    lab.set_behaviour(
        f"""
        steward lane heartbeat --phase working
        steward lane ask --question "Which way?" --wait 30 > {lab.tmp}/answer
        while [ ! -e {go} ]; do sleep 0.05; done
        steward lane done --outcome succeeded --body "went left"
        exec sleep 60
        """
    )
    inbox = watching("inbox", lab.root)
    lines = [inbox.line()]
    lane = lab.started("--kind", "author")
    lines.append(inbox.line())  # readable at once through the pipe
    question = steward("inbox", "drain", cwd=lab.root).stdout
    assert re.fullmatch(rf"DELIVERY d_\w+ 1 question\n  {lane} question \S+: Which way\?\n", question)
    assert steward("lane", "reply", lane, "--body", "left", cwd=lab.root).returncode == 0
    acked = steward("inbox", "drain", "--ack", question.split()[1], cwd=lab.root)
    assert (acked.returncode, acked.stdout) == (0, "")
    go.touch()
    lines.append(inbox.line())
    done = steward("inbox", "drain", cwd=lab.root).stdout
    assert done.splitlines()[1] == f"  {lane} worker_done succeeded: went left"
    assert steward("inbox", "drain", "--ack", done.split()[1], cwd=lab.root).stdout == f"retired {lane}\n"
    inbox.quiet()  # the heartbeat, the reply and the acks are no deliveries
    assert [masked(line) for line in lines] == [
        "START inbox -",
        "DELIVERY d_* 1 question",
        "DELIVERY d_* 1 worker_done",
    ]


def test_the_ack_of_a_lanes_done_retires_it_and_keeps_a_tree_that_holds_work_stopped(plain):
    # The coordinator retired each lane by hand once it processed its done (#544): the ack of that done
    # retires it, as `lane retire` does, which keeps a tree that holds work, the lane stopped, and says why.
    # The ack of an escalation retires nothing, though its lane reported done since.
    lab, go, first = plain, plain.tmp / "go", plain.tmp / "first"
    lab.set_behaviour(  # the first lane escalates, then waits; the second drafts work it never commits
        f"""
        if [ ! -e {first} ]; then
          touch {first}
          steward lane escalate --body stuck
          while [ ! -e {go} ]; do sleep 0.05; done
        else
          echo draft > notes.txt
        fi
        steward lane done --outcome succeeded --body ok
        exec sleep 60
        """
    )
    clean = lab.started("--kind", "author")
    lab.wait_kind(clean, "lane.escalation")
    escalation = steward("inbox", "drain", cwd=lab.root).stdout
    assert escalation.splitlines()[1:] == [f"  {clean} escalation: stuck"]
    dirty = lab.started("--kind", "author")
    go.touch()
    lab.wait_kind(clean, "lane.done")
    lab.wait_kind(dirty, "lane.done")
    acked = steward("inbox", "drain", "--ack", escalation.split()[1], cwd=lab.root)
    assert acked.returncode == 0 and lab.status(clean) == "done", acked.stderr
    (heading, *entries) = acked.stdout.splitlines()
    assert re.fullmatch(r"DELIVERY d_\w+ 2 worker_done", heading) and len(entries) == 2, acked.stdout
    trees = {lane: Path(lanerecord.record(lab.root, lane)["worktree"]) for lane in (clean, dirty)}
    done = steward("inbox", "drain", "--ack", heading.split()[1], cwd=lab.root)
    assert (done.returncode, done.stdout) == (0, f"retired {clean}\n"), done.stderr
    assert lab.status(clean) == "retired" and not trees[clean].exists()
    held = f"not retired, its worktree kept ({filesystem.disk_use(trees[dirty])})"
    assert done.stderr.startswith(f"steward lane retire: stopped {dirty}, {held}: the worktree "), done.stderr
    assert "holds work" in done.stderr and len(done.stderr.splitlines()) == 1
    assert lab.status(dirty) == "stopped" and (trees[dirty] / "notes.txt").is_file()


def named(root):
    """The lanes `steward now` and doctor name as acknowledged and not retired, one list for each."""
    now, checks = (steward(command, cwd=root).stdout.splitlines() for command in ("now", "doctor"))
    assert not [line for line in checks if "lane.retire" in line and inboxack.STEP not in line]
    return [
        [re.search(r"lane_\w+", line)[0] for line in said if inboxack.STEP in line] for said in (now, checks)
    ]


def test_an_ack_ended_before_its_retires_is_finished_by_the_next_drain_and_named_until_then(plain):
    # Ended as a tool's time limit ends it, here while it waits for the first lane's lock: its `inbox.acked`
    # is logged and nothing retired (#825). While it runs, none of its lanes is named, not one whose turn has
    # not come either. The next drain says of each what the ack would have, also of one whose retire was ended
    # between its record and its event, and leaves a tree that holds work alone from then on. It first prints
    # what is pending, which no lane whose retire has to wait, nor a lock it cannot take, keeps back.
    lab = plain
    clean, dirty = (
        lab.worked("--kind", "author"),
        lab.worked("--kind", "author", did="echo draft > notes.txt"),
    )
    half = lab.worked("--kind", "author")
    delivery = steward("inbox", "drain", cwd=lab.root).stdout.split()[1]
    assert named(lab.root) == [[], []]  # not acknowledged yet
    with lanelock.locked(lab.root, clean):
        ack = subprocess.Popen(
            [CHECKOUT / "bin" / "steward", "inbox", "drain", "--ack", delivery], cwd=lab.root
        )
        try:
            lab.wait(lambda: logged(lab.root, "inbox.acked"), "the ack")
            assert named(lab.root) == [[], []] and ack.poll() is None
        finally:
            ack.kill()
            ack.wait()
        lanerecord.update_record(lab.root, half, retired=True)
        assert named(lab.root) == [[clean, dirty, half]] * 2
        lanerecord.update_record(lab.root, half, parking=True)  # its park retires it, no drain
        assert inboxack.unretired(lab.root) == [clean, dirty]
        lanerecord.update_record(lab.root, half, parking=False)
        report(lab.root, clean, "lane.escalation", {"body": "stuck"})
        other = cache.monitors_dir(lab.root) / "other"
        os.link(other.with_name(inboxack.LOCK), other)  # which steward refuses to lock
        refused = steward("inbox", "drain", cwd=lab.root)
        assert refused.returncode == 0 and refused.stderr.startswith("steward inbox drain: "), refused.stderr
        other.unlink()
        drain = subprocess.Popen(
            [CHECKOUT / "bin" / "steward", "inbox", "drain"],
            cwd=lab.root,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        told = drain.stdout.readline() + drain.stdout.readline()  # while the first lane's lock is held
        assert told == refused.stdout and told.endswith(f"  {clean} escalation: stuck\n")
    out, err = drain.communicate()
    assert (drain.returncode, out) == (0, f"retired {clean}\nretired {half}\n"), err
    assert err.startswith(f"steward lane retire: stopped {dirty}, not retired, its worktree kept (")
    assert [lab.status(lane) for lane in (clean, dirty, half)] == ["retired", "stopped", "retired"]
    assert named(lab.root) == [[], []]
    again = steward("inbox", "drain", cwd=lab.root)
    assert (again.returncode, again.stdout, again.stderr) == (0, told, "")


def test_a_running_lane_whose_acknowledged_done_only_the_log_tells_is_left_alone(plain):
    # Any lane may write the log: only an ack made on this host lets a drain stop a lane and remove its tree.
    lab = plain
    lab.set_behaviour("exec sleep 60")
    lane = lab.started("--kind", "author")
    done = {"outcome": "succeeded", "body": "ok"}
    lanes.append(lab.root, lane, "lane.done", done, os.environ, by=lanes.actor(lane))
    delivery = steward("inbox", "drain", cwd=lab.root).stdout.split()[1]
    events.append(lab.root, "inbox.acked", actor="root", data={"deliveries": [delivery]}, environ=os.environ)
    drained = steward("inbox", "drain", cwd=lab.root)
    assert (drained.returncode, drained.stdout, drained.stderr) == (0, "", "")
    assert lab.status(lane) == "done" and lanelive.lives(lab.root, lane)
    assert Path(lanerecord.record(lab.root, lane)["worktree"]).is_dir()


def test_an_ack_whose_retire_is_refused_still_acknowledges_its_done_and_leaves_the_lane_shown(orca):
    # A retire refused before its stop (here: no Orca CLI) is said, and the ack still stands: the coordinator
    # never processes that done again, and the lane stays `done` for `steward now` to show, until a drain
    # retires it.
    lab = orca
    lab.set_behaviour("steward lane done --outcome succeeded --body ok; exec sleep 60")
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.done")
    delivery = steward("inbox", "drain", cwd=lab.root).stdout.split()[1]
    acked = steward("inbox", "drain", "--ack", delivery, cwd=lab.root, env={"ORCA_CLI_COMMAND": "orca-gone"})
    assert acked.returncode == 0 and acked.stderr.startswith("steward lane retire: Orca: "), acked.stderr
    assert lab.status(lane) == "done"
    assert steward("inbox", "drain", cwd=lab.root).stdout == f"retired {lane}\n"


def test_a_delivery_that_arrives_between_the_drain_and_the_ack_of_another_is_drained_again(project):
    report(project, "lane_1", "lane.started", {"lane": "lane_1", "kind": "author", "backend": "plain"})
    report(project, "lane_1", "lane.ask", {"question": "Which way?", "options": ["left", "right"]})
    first = steward("inbox", "drain", cwd=project).stdout
    assert re.fullmatch(
        r"DELIVERY d_\w+ 1 question\n  lane_1 question \S+: Which way\? \[left, right\]\n", first
    )
    report(
        project,
        "lane_1",
        "lane.done",
        {"outcome": "failed", "body": "gave up\n  after two tries\n\tthen stopped"},
    )
    steward("inbox", "drain", cwd=project)  # its delivery exists before the ack of the first
    after_ack = steward("inbox", "drain", "--ack", first.split()[1], cwd=project).stdout
    assert re.fullmatch(
        r"DELIVERY d_\w+ 1 worker_done\n  lane_1 worker_done failed: gave up\n"
        r"      after two tries\n    \tthen stopped\n",  # its indentation kept, a tab too
        after_ack,
    )
    assert steward("inbox", "drain", cwd=project).stdout == after_ack  # still pending
    unknown = steward("inbox", "drain", "--ack", "d_unknown", cwd=project)
    assert unknown.returncode == 1 and "no delivery d_unknown" in unknown.stderr
    assert steward("inbox", "drain", "--ack", after_ack.split()[1], cwd=project).stdout == ""


def test_one_drain_acknowledges_more_deliveries_than_one_event_holds(project):
    acked = [f"d_{events.ulid(number)}" for number in range(3 * lanes.BATCH)]  # about 4.6 KB of ids
    for ident in acked:
        data = {"id": ident, "entries": [], "text": "0"}
        subject = f"delivery:{ident}"
        events.append(project, "inbox.delivery", actor="root", subject=subject, data=data, environ=os.environ)
    drained = steward("inbox", "drain", *(arg for ident in acked for arg in ("--ack", ident)), cwd=project)
    assert drained.returncode == 0 and drained.stdout == "", drained.stderr


def test_a_delivery_whose_blob_has_not_synced_is_held_back_until_it_has(project):
    report(project, "lane_1", "lane.started", {"lane": "lane_1", "kind": "author", "backend": "plain"})
    report(project, "lane_1", "lane.ask", {"question": "Which way?", "options": []})
    first = steward("inbox", "drain", cwd=project).stdout
    long = "went left " * 500  # past an event's 4 KB, so the body is a blob
    report(project, "lane_1", "lane.done", {"outcome": "succeeded", "body": long})
    (done,) = logged(project, "lane.done")
    body = done["data"]["body"]
    blob = blobs.path(project, body.removeprefix(blobs.PREFIX))
    content = blob.read_bytes()
    blob.unlink()  # the event synced, its blob not yet

    held = steward("inbox", "drain", cwd=project)
    assert held.returncode == 0 and held.stdout == first  # the other delivery still prints, whole
    assert "held back until its blob syncs" in held.stderr
    blob.write_bytes(content)
    drained = steward("inbox", "drain", cwd=project).stdout
    assert drained.startswith(first) and f"  lane_1 worker_done succeeded: {long.strip()}\n" in drained


def test_a_delivery_whose_entries_have_not_all_synced_is_held_back_until_they_have(project, tmp_path):
    with on_host(project, "lane-host"):
        started = {"lane": "lane_1", "backend": "plain"}
        lanes.append(project, "lane_1", "lane.started", started, os.environ, by="root")
        ask = {"question": "Which way?", "options": ["left"]}
        lanes.append(project, "lane_1", "lane.ask", ask, os.environ, by="lane:lane_1")
    with on_host(project, "drain-host"):
        drained = steward("inbox", "drain", cwd=project)
    expected = r"DELIVERY d_\w+ 1 question\n  lane_1 question \S+: Which way\? \[left\]\n"
    assert re.fullmatch(expected, drained.stdout)

    # Here the delivery synced, the lane host's log, with its ask, not yet.
    log = project / "state" / "log" / "lane-host"
    log.rename(tmp_path / "unsynced")
    with on_host(project, "here"):
        held = steward("inbox", "drain", cwd=project)
    assert held.returncode == 0 and held.stdout == ""
    assert "held back until all its entries sync" in held.stderr
    (tmp_path / "unsynced").rename(log)
    with on_host(project, "here"):
        assert steward("inbox", "drain", cwd=project).stdout == drained.stdout

    # A synced ask's `options` may be anything: one that is no list is no crash.
    odd = {"question": "And now?", "options": 5}
    with on_host(project, "lane-host"):
        lanes.append(project, "lane_1", "lane.ask", odd, os.environ, by="lane:lane_1")
    with on_host(project, "drain-host"):
        last = steward("inbox", "drain", cwd=project)
    assert last.returncode == 0 and last.stdout.endswith(": And now?\n"), last.stderr


def test_a_delivery_of_a_message_whose_type_a_lane_forged_long_with_the_blob_store_planted_is_recorded_inline(
    project,
):
    # Each delivery's text names its entries' types, an inbox.message's as its line holds it (#291).
    kind = "t" * 5000
    forge(project, "inbox.message", (T0, {"message": "msg_1", "type": kind, "body": "hi"}))
    store = planted(project)
    inbox.deliver(project, dict(os.environ), actor="root", pull=False)
    delivered = [event["data"]["text"] for event in logged(project, "inbox.delivery")]
    assert delivered == [fitted("1 ", Written(kind))]
    assert not any(store.iterdir())
