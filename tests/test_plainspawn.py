"""A plain lane's launch whose tmux call was cut off (`plainspawn.unresolved`, `resolve`): a start or a
relaunch that may still have started the lane, its supervisor that never ran or resumed and died, and a
supervisor no tmux server can name, retired once the owner stopped its agent."""

import os
import shlex
import signal
import subprocess
import threading
import time
from pathlib import Path

import plainfixtures
import pytest
from helpers import CHECKOUT
from plainfixtures import STEP, use_tmux, worktree_of
from systemfixtures import write_script

from steward import (
    children,
    cli,
    filesystem,
    lanerecord,
    lanes,
    lanewatch,
    plainrelaunch,
    plainspawn,
    plaintmux,
    process,
)

# The fixtures of the plain lane tests
lab = plainfixtures.lab


@pytest.mark.parametrize(
    "launch", ["start", "start, socket deleted", "start, socket taken", "relaunch", "send"]
)
@pytest.mark.parametrize("lab", ["owner"], indirect=True)  # for steward's tmux socket
def test_a_tmux_call_cut_off_by_its_bound_may_still_have_started_the_lane(lab, monkeypatch, capsys, launch):
    # A new-session cut off by its bound can still make the session once its server answers again (gate r1 on
    # PR #260: the server stopped, then resumed). Its outcome is unknown: a start keeps its worktree, which
    # its retire removes only once it stopped the late agent, and never while no server answers, as one whose
    # socket was deleted may still run it (Codex on PR #260); a relaunch counts no failed launch, the lane is
    # not judged DEAD, and the watcher's next tick records the late supervisor (#231). Meanwhile nothing
    # launches it again: a start again for the same work, or a send again, refuses (gate r2 on PR #260). A
    # server another start made at the deleted socket is not the one that may run it (Codex on PR #260), even
    # one made while the new-session waited (gate r3 on PR #260).
    lab.configure(backend="plain")
    monkeypatch.chdir(lab.root)
    use_tmux(monkeypatch, lab)
    server = int(
        subprocess.run(["tmux", "-S", lab.tmux_socket, "display", "-p", "#{pid}"], capture_output=True).stdout
    )
    if launch in ("relaunch", "send"):
        lab.set_behaviour("exit 0")
        lane = lab.started("--kind", "author")
        lab.wait_unlocked(lane, "lane.exited")
    if launch == "relaunch":
        lanes.append(lab.root, lane, "lane.message", {"text": "go on"}, os.environ, by="root")
    lab.set_behaviour("sleep 600")
    monkeypatch.setattr(plaintmux, "TMUX_WAIT", 2 if launch == "start, socket taken" else 1)
    other = ["tmux", "-S", lab.tmux_socket]  # a server made anew there, without the lane's session
    if launch == "start, socket taken":  # made once the new-session is sent, which goes on to the first
        held = lab.tmux_socket.with_name("held")
        os.link(lab.tmux_socket, held)
        taking = f"rm {lab.tmux_socket} && {shlex.join(map(str, other))} new-session -d -s other && shift 2"
        script = f'[ "$3" = new-session ] && {taking} && exec tmux -S {held} "$@"\nexec tmux "$@"\n'
        monkeypatch.setenv("STEWARD_TMUX", write_script(lab.bin / "tmux-taken", script).name)
    (lab.tmp / "spec.md").write_text("Do the thing.")
    start = ["lane", "start", "--kind", "author", "--spec", str(lab.tmp / "spec.md")]
    os.kill(server, signal.SIGSTOP)
    try:
        if launch.startswith("start"):
            assert cli.main(start) == 1
            lane = lab.events()[-1]["subject"].removeprefix("lane:")
        elif launch == "send":
            assert cli.main(["lane", "send", lane, "--body", "go on"]) == 1
            assert cli.main(["lane", "send", lane, "--body", "go on"]) == 1  # again, while it is unknown
        else:
            lanewatch._tick_lanes(lab.root, dict(os.environ))
    finally:
        os.kill(server, signal.SIGCONT)
    said, *again = capsys.readouterr().err.splitlines()
    assert (
        f"tmux new-session gave no answer in {plaintmux.TMUX_WAIT} s" in said and "do not try again" in said
    )
    session = f"steward-{lane}"
    if launch == "send":
        (message,) = (event for event in lab.events(lane) if event["kind"] == "lane.message")
        recorded = f"; message {message['id']} is recorded, and its agent reads it once the lane runs again"
        assert said.endswith(f"{recorded}: do not send it again")
        (refusal,) = again
        assert refusal.endswith(
            f"lane {lane}'s supervisor, whose tmux new-session gave no answer, may still start, so "
            "nothing is sent: what is recorded for it reaches its agent once it runs; wait for "
            "`steward watch lanes`, which finds out whether it does"
        )
        lab.wait_kind(lane, "lane.resumed")  # the late supervisor delivered the message, once
        (resumed,) = (event for event in lab.events(lane) if event["kind"] == "lane.resumed")
        assert resumed["data"]["delivered"] == [message["id"]]
    else:
        assert again == []
    if launch.startswith("start"):
        record = lanerecord.owned(lab.root, lane)
        assert record["launched"] and Path(record["worktree"]).is_dir() and lab.status(lane) == "failed"
        lab.wait(lambda: lab.call(1), what="the late session's agent", lane=lane)
        assert cli.main(start) == 1 and list(lanerecord.records(lab.root)) == [lane]  # no second lane
        (refusal,) = capsys.readouterr().err.splitlines()
        assert f"lane {lane}, started for the same kind, repo, PR and issue, may still start" in refusal
        if launch != "start":
            if launch == "start, socket deleted":
                lab.tmux_socket.unlink()  # its server goes on, unseen
            assert cli.main(["lane", "retire", lane]) == 1 and Path(record["worktree"]).is_dir()
            (refusal,) = capsys.readouterr().err.splitlines()
            said = (
                "no tmux server of steward's answered"
                if launch == "start, socket deleted"
                else "started after"
            )
            assert said in refusal and lab.status(lane) == "stopped"
            if launch == "start, socket taken":
                ended = int(subprocess.run([*other, "display", "-p", "#{pid}"], capture_output=True).stdout)
                subprocess.run([*other, "kill-server"], check=True)
                lab.wait(lambda: process.start_time(ended) is None, what="the other server's end")
                lab.tmux_socket.unlink(missing_ok=True)
            os.kill(server, signal.SIGUSR1)  # the remedy: the server makes its socket anew
            lab.wait(lab.tmux_socket.exists, what="the socket made anew")
        # The retire finds the late supervisor through tmux and stops it before it removes the tree: the
        # lab's leak check fails on an agent left running.
        assert cli.main(["lane", "retire", lane]) == 0 and not Path(record["worktree"]).exists()
        return
    assert not [row for row in lanes.history(lab.root, lane) if row["actor"] == "monitor:lanes"]
    lab.wait_kind(lane, "lane.resumed")  # the late supervisor delivered the message
    lab.wait(lambda: lab.call(2), what="the relaunched agent", lane=lane)
    lanewatch._tick_lanes(lab.root, dict(os.environ))  # the tick that resolves it
    started = lanerecord.owned(lab.root, lane)["supervisor"]  # what a stop ends
    assert started["tmux"] == session and process.alive(started["pid"], started["pid_start"])
    lanewatch._tick_lanes(lab.root, dict(os.environ))
    rows = lanes.history(lab.root, lane)
    assert not [row for row in rows if row["actor"] == "monitor:lanes"]  # no failed launch, no DEAD
    assert lab.status(lane) == "running" and capsys.readouterr().err == ""
    process.stop_group(started["pid"], started["pid_start"], grace=1)


def test_a_relaunch_a_stopped_watcher_cut_off_may_still_have_started_the_lane(lab, monkeypatch):
    # A watcher's stop ends its relaunch's new-session as its bound does, with the same unknown outcome: the
    # supervisor is recorded with no pid, so a watcher started again finds out before it relaunches (Codex on
    # PR #260).
    lab.set_behaviour("exit 0")
    lane = lab.started("--kind", "author")
    lab.wait_unlocked(lane, "lane.exited")
    lanes.append(lab.root, lane, "lane.message", {"text": "go on"}, os.environ, by="root")
    asked = lab.tmp / "asked"
    monkeypatch.setenv("STEWARD_TMUX", write_script(lab.bin / "tmux-hangs", f"touch {asked}; sleep 30").name)
    monkeypatch.setattr(children, "cancelled", False)
    stopping = threading.Thread(
        target=lambda: (lab.wait(asked.exists, what="the new-session"), children.cancel())
    )
    stopping.start()
    try:
        with pytest.raises(children.Cancelled):
            lanewatch._tick_lanes(lab.root, dict(os.environ))
    finally:
        stopping.join()
    assert plainspawn.unresolved(lanerecord.owned(lab.root, lane))


@pytest.mark.parametrize("lab", ["owner"], indirect=True)  # for steward's tmux socket
def test_a_relaunch_cut_off_whose_supervisor_never_ran_counts_as_a_failed_launch(lab, monkeypatch):
    # A relaunch whose new-session timed out, and whose supervisor ended before it recorded anything or never
    # ran, counts toward the limit as any relaunch's does once a server older than the send answers without
    # its session, so the watcher never relaunches it uncounted (#251; Codex on PR #260).
    use_tmux(monkeypatch, lab)
    lab.set_behaviour("exit 0")
    lane = lab.started("--kind", "author")
    lab.wait_unlocked(lane, "lane.exited")
    message = lanes.append(lab.root, lane, "lane.message", {"text": "go on"}, os.environ, by="root")
    shown = subprocess.run(
        ["tmux", "-S", lab.tmux_socket, "display", "-p", "#{start_time}"], capture_output=True
    )
    lab.wait(lambda: time.time() >= int(shown.stdout) + 1, what="a second past the server's start")
    script = '[ "$3" = new-session ] && exec sleep 30\nexec tmux "$@"'
    monkeypatch.setenv("STEWARD_TMUX", write_script(lab.bin / "tmux-never-runs", script).name)
    monkeypatch.setattr(plaintmux, "TMUX_WAIT", 1)
    for _tick in range(3):  # the relaunch, cut off; the tick that finds no session; the tick that counts it
        assert plainrelaunch.relaunch(lab.root, dict(os.environ), lanes.read(lab.root, lane))
    error = "the lane's supervisor ended before it recorded anything; the lane's log may say why"
    exits = [event["data"] for event in lab.events(lane) if event["kind"] == "lane.exited"][1:]
    assert exits == [{"code": None, "error": error, "delivered": [message["id"]]}]


@pytest.mark.parametrize("lab", ["owner"], indirect=True)  # for steward's tmux socket
@pytest.mark.parametrize("found", ["pid found", "no pid"])
def test_a_relaunch_cut_off_whose_supervisor_resumed_then_died_counts_no_failed_launch(
    lab, monkeypatch, found
):
    # A relaunch whose new-session timed out, and whose supervisor recorded its resume before the tick that
    # finds it out, then died, counts as spawn's does: its message is delivered again as after any relaunch,
    # and no failed launch is counted, whether tmux still named the session or it had ended (gate r4 on PR
    # #260).
    use_tmux(monkeypatch, lab)
    lab.set_behaviour("exit 0")
    lane = lab.started("--kind", "author")
    lab.wait_unlocked(lane, "lane.exited")
    message = lanes.append(lab.root, lane, "lane.message", {"text": "go on"}, os.environ, by="root")
    server = ["tmux", "-S", lab.tmux_socket]
    shown = subprocess.run([*server, "display", "-p", "#{start_time} #{pid}"], capture_output=True)
    start, pid = map(int, shown.stdout.split())
    lab.wait(lambda: time.time() >= start + 1, what="a second past the server's start")
    lab.set_behaviour("sleep 600")
    monkeypatch.setattr(plaintmux, "TMUX_WAIT", 1)
    os.kill(pid, signal.SIGSTOP)
    try:
        lanewatch._tick_lanes(lab.root, dict(os.environ))  # the relaunch, cut off
    finally:
        os.kill(pid, signal.SIGCONT)
    lab.wait_unlocked(lane, "lane.resumed")  # the late supervisor delivered the message
    if found == "pid found":
        lanewatch._tick_lanes(lab.root, dict(os.environ))  # the tick that resolves it
        started = lanerecord.owned(lab.root, lane)["supervisor"]
        process.stop_group(started["pid"], started["pid_start"], grace=1)
    else:
        named = [*server, "list-panes", "-t", f"=steward-{lane}", "-F", "#{pane_pid}"]
        late = int(subprocess.run(named, capture_output=True).stdout)
        process.stop_group(late, process.start_time(late), grace=1)
        gone = [*server, "has-session", "-t", f"=steward-{lane}"]
        lab.wait(lambda: subprocess.run(gone, capture_output=True).returncode, what="the session's end")
        lanewatch._tick_lanes(lab.root, dict(os.environ))  # the tick that finds no session
    lanewatch._tick_lanes(lab.root, dict(os.environ))  # the relaunch
    lab.wait_kind(lane, "lane.resumed", count=2)
    assert not [row for row in lanes.history(lab.root, lane) if row["actor"] == "monitor:lanes"]
    assert lanes.read(lab.root, lane).deliveries == {message["id"]: 2}


@pytest.mark.parametrize("lab", ["owner"], indirect=True)  # for steward's tmux socket
def test_a_start_stopped_while_its_new_session_waits_leaves_the_launch_unknown(lab, monkeypatch):
    # A SIGTERM, as a coordinator's tool time limit sends, ends `lane start` with nothing recorded after it:
    # the record written before the new-session was sent says the launch is unknown, so the same start again
    # refuses (gate r3 on PR #260).
    lab.configure(backend="plain")
    monkeypatch.chdir(lab.root)
    use_tmux(monkeypatch, lab)
    asked = lab.tmp / "asked"
    script = f'[ "$3" = new-session ] && touch {asked} && exec sleep 30\nexec tmux "$@"'
    monkeypatch.setenv("STEWARD_TMUX", write_script(lab.bin / "tmux-waits", script).name)
    (lab.tmp / "spec.md").write_text("Do the thing.")
    start = ["lane", "start", "--kind", "author", "--spec", str(lab.tmp / "spec.md")]
    starting = subprocess.Popen([CHECKOUT / "bin" / "steward", *start], stderr=subprocess.PIPE, text=True)
    lab.wait(lambda: asked.exists() or starting.poll() is not None, what="the new-session or the start's end")
    assert asked.exists(), starting.stderr.read()  # a start refused before its new-session says why
    starting.terminate()
    assert starting.wait(timeout=10) == -signal.SIGTERM
    (lane,) = lanerecord.records(lab.root)
    assert plainspawn.unresolved(lanerecord.owned(lab.root, lane))
    assert cli.main(start) == 1 and list(lanerecord.records(lab.root)) == [lane]


@pytest.mark.parametrize("lab", ["owner"], indirect=True)  # for steward's tmux socket
def test_a_lane_resumed_once_its_agent_stopped_blocks_no_later_resume_of_the_same_work(lab, monkeypatch):
    # A resume with `--agent-stopped` of a lane whose launch is unknown leaves it resumed into the new lane,
    # not retired: the next round's resume, of that new lane, is not refused for it (gate r3 on PR #260).
    use_tmux(monkeypatch, lab)
    lab.set_behaviour(
        """
        git commit --quiet --allow-empty -m "not pushed"
        steward lane done --outcome succeeded --body paused
        """
    )
    paused = lab.started("--kind", "author", "--pr", "7")
    lab.wait_kind(paused, "lane.exited")
    # No time of its new-session's send on record: the server that answers started since, without its session.
    unknown = {"via": "tmux", "tmux": f"steward-{paused}"}
    lanerecord.update_record(lab.root, paused, supervisor=unknown, exited=False)
    lab.set_behaviour("exec sleep 60")
    lane = lab.started("--kind", "author", "--pr", "7", "--resume", paused, "--agent-stopped")
    assert plainspawn.unresolved(lanerecord.owned(lab.root, paused))
    lab.started("--kind", "author", "--pr", "7", "--resume", lane)


def test_a_supervisor_no_tmux_server_can_name_retires_once_the_owner_stopped_its_agent(
    lab, monkeypatch, capsys
):
    # A supervisor whose new-session timed out may run while no tmux server answers: `lane retire` refuses and
    # records the lane stopped, and the way out it names, `--agent-stopped` once the owner stopped the agent,
    # retires it (#231).
    lab.set_behaviour("exit 0")
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.exited")
    lanerecord.update_record(
        lab.root, lane, supervisor={"via": "tmux", "tmux": f"steward-{lane}"}, exited=False
    )
    # What tmux says, here shaped as a step, only after steward's cause and step, behind its marker (#322)
    tmux = write_script(lab.bin / "tmux-fails", f"printf '%s\\n' '{STEP}' >&2; exit 1")
    monkeypatch.setenv("STEWARD_TMUX", tmux.name)
    monkeypatch.chdir(lab.root)
    assert cli.main(["lane", "retire", lane]) == 1 and lab.status(lane) == "stopped"
    held = f"not retired, its worktree kept ({filesystem.disk_use(worktree_of(lab, lane))})"
    assert capsys.readouterr().err == (
        f"steward lane retire: stopped {lane}, {held}: its tmux session steward-{lane} may still run: "
        f"no tmux server of steward's answered for lane {lane}'s session steward-{lane}, which a new-session "
        "that gave no answer may have started; if steward's tmux server for this project still runs, its "
        "socket was deleted: send that server SIGUSR1, which makes the socket anew; once none runs, stop the "
        f"lane's agent and whatever it left yourself, then retire or resume {lane} with `--agent-stopped`. "
        f"Tmux said: {STEP}\n"
    )
    assert cli.main(["lane", "retire", lane, "--agent-stopped"]) == 0 and lab.status(lane) == "retired"
