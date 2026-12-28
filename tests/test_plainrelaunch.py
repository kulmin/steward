"""The relaunch of a plain lane nothing runs (`plainrelaunch`): resumed in its session for a reply or a
message, never once it reported done or settled, at most three times for an agent that crashes every time, a
message whose blob has not synced waited for, one it cannot read said once, and an agent that could not start
said once per failed launch."""

import contextlib
import errno
import json
import os
import subprocess
import sys

import plainfixtures
import pytest
from helpers import steward
from plainfixtures import AWS, codex_profile, use_tmux
from systemfixtures import write_script
from wording import WITHHELD

from steward import (
    agenttmp,
    blobs,
    cli,
    lanelock,
    lanerecord,
    lanes,
    lanewatch,
    plainrelaunch,
    plainspawn,
    process,
    scrub,
)
from steward.safefiles import REMEDY

# The fixtures of the plain lane tests
lab = plainfixtures.lab


@pytest.mark.parametrize("lab", ["owner"], indirect=True)  # for steward's tmux socket
@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_a_lane_that_exited_after_ask_is_resumed_in_its_session_by_the_reply(lab, monkeypatch, agent):
    if agent == "codex":
        use_tmux(monkeypatch, lab)  # only the supervisor sees Codex's thread id on the tmux path
    lab.set_behaviour(
        """
        if [ "$1" = 1 ]; then
            [ "$2" = codex ] && echo '{"type":"thread.started","thread_id":"thread-42"}'
            steward lane ask --question "ok?" --wait 0
            exit 0
        fi
        steward lane heartbeat --phase resumed
        """
    )
    lane = lab.started("--kind", "author", "--agent", agent)
    lab.wait_kind(lane, "lane.exited")
    assert lab.status(lane) == "asked"
    assert steward("lane", "reply", lane, "--body", "go ahead", cwd=lab.root).returncode == 0
    lab.wait_kind(lane, "lane.heartbeat")

    kinds = lab.kinds(lane)
    assert kinds.count("lane.ask") == 1
    tail = [kind for kind in kinds if kind in ("lane.ask", "lane.exited", "lane.reply", "lane.resumed")]
    assert tail[:4] == ["lane.ask", "lane.exited", "lane.reply", "lane.resumed"]
    session = [event["data"]["session"] for event in lab.events(lane) if event["kind"] == "lane.session"]
    launch, relaunch = lab.call(1)["argv"], lab.call(2)["argv"]
    if agent == "claude":
        index = launch.index("--session-id")
        assert session == [launch[index + 1]]
        assert relaunch == launch[:index] + launch[index + 2 :] + ["--resume", session[0]]
    else:
        assert session == ["thread-42"]
        assert "--ignore-user-config" in launch and not [arg for arg in launch if "mcp_servers" in arg]
        # Nor the servers Codex's default features bring in: a ChatGPT login's apps and plugins, a skill's
        # dependencies; a relaunch keeps the switches.
        switches = [f"features.{name}=false" for name in ("apps", "plugins", "skill_mcp_dependency_install")]
        assert all(launch[launch.index(switch) - 1] == "-c" for switch in switches)
        assert relaunch[: len(launch)] == launch
        # No command leaves the sandbox because its model asked, whatever Codex's own default (#896)
        assert launch[launch.index('approval_policy="never"') - 1] == "-c"
        # The shared repo's config and hooks are never writable to the lane, only what a commit writes, and
        # of steward's root the state, the cache's own directory and the lane's own folder (#842), never one
        # holding the launch records or the watchers' check copies.
        writable = {
            path for path, access in codex_profile(launch).items() if access == "write" and path[0] == "/"
        }
        common = lab.source / ".git"
        gitdir = lanerecord.owned(lab.root, lane)["gitdir"]
        shared = [str(common / name) for name in ("objects", "refs", "logs", "lfs")]
        own = str(agenttmp.own_tmp(lab.root, lane))
        assert writable == {str(lab.root / "state"), str(lab.root / "local" / "cache"), own, *shared, gitdir}
        assert (lab.root / "local" / "cache").is_dir()  # so its `steward heavy` can keep a ticket there
        assert relaunch == [*launch, "resume", "thread-42", "-"]
    assert "go ahead" in lab.call(2)["stdin"]


def test_a_message_to_an_exited_lane_relaunches_it_and_a_settled_lane_refuses_one(lab):
    lab.set_behaviour(
        """
        [ "$1" = 2 ] && steward lane done --outcome succeeded --body "read it"
        exit 0
        """
    )
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.exited")
    # Its supervisor recorded its exit but has not ended yet (#232): the send stops it before it relaunches.
    sleeping = [sys.executable, "-c", "import time; time.sleep(60)", "lane", "supervise", lane]
    ending = subprocess.Popen(sleeping, start_new_session=True)
    try:
        stand_in = {"pid": ending.pid, "pid_start": process.start_time(ending.pid), "via": "background"}
        lanerecord.update_record(lab.root, lane, supervisor=stand_in)
        sent = steward("lane", "send", lane, "--body", "also do this", cwd=lab.root)
        assert sent.returncode == 0, sent.stderr
        assert ending.poll() is not None
    finally:
        ending.kill()
        ending.wait()
    lab.wait_kind(lane, "lane.exited", count=2)
    assert "also do this" in lab.call(2)["stdin"]
    assert lab.status(lane) == "done"

    late = steward("lane", "send", lane, "--body", "one more", cwd=lab.root)
    assert late.returncode == 1 and "done" in late.stderr
    assert lab.kinds(lane).count("lane.message") == 1
    assert lab.call(3) is None
    retried = steward("lane", "done", "--outcome", "failed", "--body", "retry", env=lab.lane_env(lane))
    assert retried.returncode == 1 and lab.kinds(lane).count("lane.done") == 1


def test_a_relaunch_stops_the_last_supervisor_before_it_starts_the_next(lab, monkeypatch):
    # The last supervisor recorded its exit but has not ended yet (#232): the relaunch's start finds it
    # already gone, never beside the next one for a moment (#270).
    lab.set_behaviour("exit 0")
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.exited")
    sleeping = [sys.executable, "-c", "import time; time.sleep(60)", "lane", "supervise", lane]
    ending = subprocess.Popen(sleeping, start_new_session=True)
    gone, popen = [], subprocess.Popen

    def started(argv, *args, **kwargs):
        if "supervise" in argv:
            gone.append(ending.poll() is not None)
        return popen(argv, *args, **kwargs)

    try:
        stand_in = {"pid": ending.pid, "pid_start": process.start_time(ending.pid), "via": "background"}
        lanerecord.update_record(lab.root, lane, supervisor=stand_in)
        monkeypatch.setattr(subprocess, "Popen", started)
        with lanelock.locked(lab.root, lane):
            plainspawn.spawn(lab.root, lane, dict(os.environ), relaunch=True)
    finally:
        ending.kill()
        ending.wait()
    assert gone == [True]
    lab.wait_kind(lane, "lane.exited", count=2)


def test_a_lane_that_reported_done_is_not_relaunched_for_a_message_it_left_unread(lab):
    go = lab.tmp / "go"
    lab.set_behaviour(
        f"""
        while [ ! -e {go} ]; do sleep 0.05; done
        steward lane done --outcome succeeded --body "finished without checking"
        """
    )
    lane = lab.started("--kind", "author")
    # Nor while its supervisor runs, though the lane wrote a lane.exited: never two agents in one tree.
    lanes.append(lab.root, lane, "lane.exited", {}, os.environ, by=lanes.actor(lane))
    assert steward("lane", "send", lane, "--body", "too late", cwd=lab.root).returncode == 0
    assert lab.kinds(lane).count("lane.supervisor") == 1
    go.touch()
    lab.wait_kind(lane, "lane.exited", count=2)
    assert lab.call(2) is None and "lane.resumed" not in lab.kinds(lane)


def test_a_delivery_the_relaunched_agent_never_acted_on_is_delivered_again(lab):
    # The relaunch crashes before any lane command, so the reply on its stdin may be lost: deliver it again.
    lab.set_behaviour(
        """
        case "$1" in
            1) steward lane ask --question "ok?" --wait 0 ;;
            2) exit 1 ;;
            *) steward lane heartbeat --phase resumed ;;
        esac
        """
    )
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.exited")
    assert steward("lane", "reply", lane, "--body", "again", cwd=lab.root).returncode == 0
    lab.wait_kind(lane, "lane.heartbeat")
    assert "again" in lab.call(2)["stdin"] and "again" in lab.call(3)["stdin"]
    lab.wait_kind(lane, "lane.exited", count=2)
    assert lab.call(4) is None


def test_an_agent_that_crashes_on_every_relaunch_is_relaunched_at_most_three_times(lab):
    lab.set_behaviour(
        """
        [ "$1" = 1 ] && steward lane ask --question "ok?" --wait 0 && exit 0
        exit 1
        """
    )
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.exited")
    assert steward("lane", "reply", lane, "--body", "again", cwd=lab.root).returncode == 0
    lab.wait_kind(lane, "lane.exited", count=2)
    assert all("again" in lab.call(number)["stdin"] for number in (2, 3, 4)) and lab.call(5) is None
    exited = [event["data"] for event in lab.events(lane) if event["kind"] == "lane.exited"][-1]
    assert exited["code"] == 1 and "did not act on its unread messages" in exited["reason"]


@pytest.mark.parametrize("failure", ["tmux", "oserror", "bug"])
def test_a_send_whose_relaunch_failed_leaves_the_next_send_to_try_again(lab, monkeypatch, capsys, failure):
    # A relaunch that failed started nothing, so the lane is left as it was: a second send tries again, never
    # refused as one whose supervisor may still start (gate r4 on PR #260). Each failure says its message is
    # recorded, so none is sent again: the next working relaunch delivers each once (#484). A bug says it in a
    # note on its own type and traceback, never as a refusal that hides it.
    lab.set_behaviour("exit 0")
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.exited")
    end_supervisor = plainspawn.end_supervisor
    if failure == "tmux":
        tmux = write_script(lab.bin / "tmux-fails", "echo no server >&2; exit 1")
        monkeypatch.setenv("STEWARD_TMUX", tmux.name)
        monkeypatch.setattr(plainspawn, "SESSION_RETRY", 0)
        said, after = "tmux new-session failed", ". Tmux said: no server"
    else:

        def failing(*_args):
            if failure == "bug":
                raise TypeError("a bug")
            raise OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr(plainspawn, "end_supervisor", failing)
        said, after = "[Errno 28] No space left on device", ""
    monkeypatch.chdir(lab.root)
    for body in ("go on", "and then"):
        with pytest.raises(TypeError) if failure == "bug" else contextlib.nullcontext() as raised:
            assert cli.main(["lane", "send", lane, "--body", body]) == 1
        message = lab.events(lane)[-1]
        assert message["kind"] == "lane.message" and message["data"]["text"] == body
        recorded = (
            f"message {message['id']} is recorded, and its agent reads it once the lane runs again: do not "
            "send it again"
        )
        if failure == "bug":  # its own type, raised where it was, the words a note on it
            assert raised.traceback[-1].name == "failing" and raised.value.__notes__ == [recorded]
        else:
            assert capsys.readouterr().err == f"steward lane send: {said}; {recorded}{after}\n"
    sent = [event["id"] for event in lab.events(lane) if event["kind"] == "lane.message"]
    monkeypatch.setenv("STEWARD_TMUX", "steward-test-no-tmux")
    monkeypatch.setattr(plainspawn, "end_supervisor", end_supervisor)
    lanewatch._tick_lanes(lab.root, dict(os.environ))
    lab.wait_kind(lane, "lane.resumed")
    # The first relaunch's: this agent reads nothing, so its supervisor delivers them again (MAX_DELIVERIES)
    resumed = next(event for event in lab.events(lane) if event["kind"] == "lane.resumed")
    assert resumed["data"]["delivered"] == sent


@pytest.mark.parametrize("marker", [{"relaunch": False}, {}], ids=["start", "older"])
def test_a_start_whose_supervisor_records_nothing_is_never_charged_by_the_next_relaunch(lab, capsys, marker):
    # The last launch is a start whose supervisor recorded nothing (`relaunch: false`), or one an older
    # steward recorded without the key: no relaunch of the watcher's ended silently (#251), so the next
    # relaunch charges the message no exit and says nothing.
    lane = lab.started("--kind", "author")
    lab.wait_unlocked(lane, "lane.exited")
    launched = next(event["data"] for event in lab.events(lane) if event["kind"] == "lane.supervisor")
    supervisor = {key: value for key, value in launched.items() if key != "relaunch"} | marker
    lanes.append(lab.root, lane, "lane.supervisor", supervisor, os.environ, by="root")
    lanes.append(lab.root, lane, "lane.message", {"text": "go on"}, os.environ, by="root")
    capsys.readouterr()
    assert plainrelaunch.relaunch(lab.root, dict(os.environ), lanes.read(lab.root, lane))
    # The relaunch's own exit, which its supervisor writes after it marks the record exited (#324); a charge
    # would be written before `plainrelaunch.relaunch` returns.
    lab.wait_kind(lane, "lane.exited", count=2)
    assert [event["data"]["code"] for event in lab.events(lane) if event["kind"] == "lane.exited"] == [0, 0]
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("linked", ["blob", "fan-out"])
def test_a_relaunch_whose_message_cannot_be_read_is_one_exit_per_relaunch_said_once(lab, capsys, linked):
    # A long message's text is a blob, which a lane may rewrite before a relaunch delivers it (#245): each
    # relaunch is one exit, counted toward the limit and said once, and none delivers it. A link left at its
    # name, even one to nothing, or at its fan-out directory is there, so refused, never waited for as a blob
    # still syncing (#254), on both readers, the watcher's and the supervisor's (#268).
    lab.set_behaviour("exit 0")
    lane = lab.started("--kind", "author")
    lab.wait_unlocked(lane, "lane.exited")
    message = lanes.append(lab.root, lane, "lane.message", {"text": "go on " * 1000}, os.environ, by="root")
    sha = message["data"]["text"].removeprefix(blobs.PREFIX)
    store = lab.root / "state" / "blobs"
    elsewhere = lab.tmp / "elsewhere"
    if linked == "blob":
        at = blobs.path(lab.root, sha)
        at.unlink()
        refused = (
            f"blob {sha} in {store} is a symlink or not a regular file, so it is refused: {blobs.FOREIGN}"
        )
    else:
        at = store / sha[:2]
        at.rename(elsewhere)
        refused = f"{at} is a link, so steward does not use it: {REMEDY}. It leads to: {elsewhere}"
    at.symlink_to(elsewhere)
    capsys.readouterr()
    for attempt in range(lanes.MAX_DELIVERIES):
        assert plainrelaunch.relaunch(lab.root, dict(os.environ), lanes.read(lab.root, lane))
        lab.wait_unlocked(lane, "lane.exited", count=attempt + 2)
    assert not plainrelaunch.relaunch(lab.root, dict(os.environ), lanes.read(lab.root, lane))
    error = f"the agent could not start: a message to it cannot be read: {refused}"
    exits = [event["data"] for event in lab.events(lane) if event["kind"] == "lane.exited"][1:]
    assert exits == [{"code": None, "error": error, "delivered": [message["id"]]}] * lanes.MAX_DELIVERIES
    assert "lane.resumed" not in lab.kinds(lane)
    lines = capsys.readouterr().err.splitlines()
    assert lines == [f"steward watch lanes: {lane}: {error}"] * lanes.MAX_DELIVERIES


def test_a_message_whose_blob_has_not_synced_yet_waits_for_it_counting_no_delivery(lab, capsys):
    # A long message's text is a blob, which syncs apart from its event (#254): a relaunch's batch stops
    # before it, the watcher holds the next relaunch back, saying so once and counting nothing, and delivers
    # it on the tick after it arrived.
    lab.set_behaviour("exit 0")
    lane = lab.started("--kind", "author")
    lab.wait_unlocked(lane, "lane.exited")
    lab.set_behaviour("steward lane heartbeat --phase reading")
    first = lanes.append(lab.root, lane, "lane.message", {"text": "go on"}, os.environ, by="root")
    text = "and then " * 1000
    message = lanes.append(lab.root, lane, "lane.message", {"text": text}, os.environ, by="root")
    sha = message["data"]["text"].removeprefix(blobs.PREFIX)
    blobs.path(lab.root, sha).unlink()
    assert plainrelaunch.relaunch(lab.root, dict(os.environ), lanes.read(lab.root, lane))
    lab.wait_unlocked(lane, "lane.exited", count=2)
    held = {"code": 0, "reason": "its next message's blob has not synced here yet"}
    assert [event["data"] for event in lab.events(lane) if event["kind"] == "lane.exited"][1:] == [held]
    capsys.readouterr()
    for _tick in range(2):
        lanewatch._tick_lanes(lab.root, dict(os.environ))
    assert lab.kinds(lane).count("lane.supervisor") == 2
    assert lanes.read(lab.root, lane).deliveries == {first["id"]: 1}
    waits = f"its relaunch waits, however long, for message {message['id']}'s blob to sync here"
    missing = f"no blob {sha} in {lab.root / 'state' / 'blobs'}"
    said = f"{waits} (retire the lane should it never arrive): {missing}"
    assert capsys.readouterr().err.splitlines() == [f"steward watch lanes: {lane}: {said}"]
    blobs.put(lab.root, text.encode())
    lanewatch._tick_lanes(lab.root, dict(os.environ))
    lab.wait_kind(lane, "lane.resumed", count=2)
    resumed = [event["data"]["delivered"] for event in lab.events(lane) if event["kind"] == "lane.resumed"]
    assert resumed == [[first["id"]], [message["id"]]]
    lab.wait(lambda: lab.call(3), what="the relaunched agent", lane=lane)
    assert text in lab.call(3)["stdin"]


def test_a_relaunch_held_for_a_message_whose_id_holds_a_token_withholds_only_the_id(lab, monkeypatch, capsys):
    # A message's id is Orca's, or a field of a line a lane forged: a secret-shaped one, as short as an id
    # may be, is withheld alone, never the cause or the remedy the watcher names (#273).
    lab.set_behaviour("exit 0")
    lane = lab.started("--kind", "author")
    lab.wait_unlocked(lane, "lane.exited")
    sha = "0" * 64  # a blob that never synced here
    with monkeypatch.context() as forged:  # a line no append of steward's scrubbed
        forged.setattr(scrub, "check", lambda text: None)
        data = {"text": blobs.PREFIX + sha, "message": AWS}
        lanes.append(lab.root, lane, "lane.message", data, os.environ, by="root")
    capsys.readouterr()
    assert plainrelaunch.relaunch(lab.root, dict(os.environ), lanes.read(lab.root, lane))
    said = "its relaunch waits, however long, for message withheld's blob to sync here (retire the lane"
    withheld = WITHHELD.replace("GitHub token", "AWS access key id")
    assert capsys.readouterr().err.startswith(f"steward watch lanes: {lane}: {withheld}{said}")


def test_an_agent_that_could_not_start_is_said_once_per_failed_launch_until_the_next(monkeypatch, capsys):
    # What the watcher says follows the latest launch: a later failure is said again, after an agent that ran
    # or with another cause, and a launch since a failure, or an agent's own coded exit, says nothing.
    unstarted = {"code": None, "error": "the agent could not start: gone", "delivered": []}
    events = [
        ("lane.started", {}),
        ("lane.supervisor", {}),
        ("lane.exited", unstarted),
        ("lane.supervisor", {}),
        ("lane.resumed", {"delivered": []}),
        ("lane.heartbeat", {}),
        ("lane.resumed", {"delivered": []}),  # the agent ran and exited, with more to read
        ("lane.exited", unstarted),
        ("lane.exited", {**unstarted, "error": "tmux new-session failed: no server"}),  # a refused spawn
        ("lane.supervisor", {}),
        ("lane.exited", {"code": 1, "error": "Not logged in", "reason": "nothing unread"}),
    ]
    rows = [
        {"id": f"e{index}", "kind": kind, "subject": "lane:lane_1", "data": json.dumps(data)}
        for index, (kind, data) in enumerate(events)
    ]
    monkeypatch.setattr(plainrelaunch, "_UNSTARTED", {})
    said = []
    for end in range(1, len(rows) + 1):
        for _tick in range(2):
            plainrelaunch._say_unstarted(lanes.fold(rows[:end]))
        said.append(capsys.readouterr().err)
    line = "steward watch lanes: lane_1: {}\n".format
    gone, refused = line(unstarted["error"]), line("tmux new-session failed: no server")
    assert said == ["", "", gone, "", "", "", "", gone, refused, "", ""]
    monkeypatch.setattr(plainrelaunch, "_UNSTARTED", {})  # a watcher started while the relaunched agent runs
    plainrelaunch._say_unstarted(lanes.fold(rows[:6]))
    assert capsys.readouterr().err == ""
