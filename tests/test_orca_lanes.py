"""Lanes on the Orca backend end to end, against the fake `orca-ide` that replays recorded output
(`fakeorca.py`): a lane's round trip, and a lane shown by its dispatch."""

import json
import os

import orcafixtures
from helpers import steward
from lanefixtures import RULE, WAIT_CAP, git
from orcafixtures import commands, data_of, flag, orca_calls
from startfixtures import skill

from steward import blobs, dispatch, lanerecord
from steward.orcabackend import OrcaBackend

# The fixtures of the Orca lane tests
lab = orcafixtures.lab


def test_an_orca_lane_round_trip(lab):
    go, finish, answer = lab.tmp / "go", lab.tmp / "finish", lab.tmp / "answer"
    lab.set_behaviour(
        f"""
        while [ ! -e {go} ]; do sleep 0.05; done
        steward lane heartbeat --phase implementing
        steward lane ask --question "Which way?" --options left,right --wait {WAIT_CAP + 30} > {answer}
        steward lane check > {lab.tmp}/check
        steward lane check >> {lab.tmp}/check
        while [ ! -e {finish} ]; do sleep 0.05; done
        steward lane done --outcome succeeded --body "did it"
        """
    )
    spec = "Build\tthe thing, naïvely.\n"  # a tab and letters past ASCII reach the agent as they are
    lane = lab.started("--kind", "author", "--issue", "4", spec=spec)
    assert lab.status(lane) == "starting"
    dispatched = data_of(lab, lane, "lane.dispatched")
    task, dispatch_id = dispatched["task"], dispatched["dispatch"]
    assert task.startswith("task_") and dispatch_id.startswith("ctx_")

    go.touch()
    # The ask id is printed before the wait, while no reply exists, so an agent's tool timeout never loses it:
    # its wait outlasts this one.
    asked = lab.wait(lambda: answer.exists() and answer.read_text(), what="the ask id", lane=lane)
    lab.wait_kind(lane, "lane.ask")
    ask_id = data_of(lab, lane, "lane.ask")["message"]  # under Orca the ask id is the Orca message id
    assert asked == f"{ask_id}\n"
    assert lab.status(dispatch_id) == "asked"  # `lane show` takes the dispatch id too
    sent = steward("lane", "send", lane, "--body", "steer left", cwd=lab.root)
    assert sent.returncode == 0, sent.stderr
    reply = steward("lane", "reply", dispatch_id, "--body", "left", cwd=lab.root)
    assert reply.returncode == 0, reply.stderr
    again = steward("lane", "reply", lane, "--ask", ask_id, "--body", "right", cwd=lab.root)
    assert again.returncode == 1 and "already has a reply" in again.stderr
    assert commands(lab).count("orchestration reply") == 1  # two coordinators never both answer
    finish.touch()
    lab.wait_kind(lane, "lane.done")
    assert lab.status(lane) == "done"

    # The same events as on the plain backend, plus lane.dispatched once worker-start returned.
    kinds = [kind for kind in lab.kinds(lane) if not kind.startswith(("lane.read", "expect."))]
    assert kinds == [
        "lane.started",
        "lane.dispatched",
        "lane.heartbeat",
        "lane.ask",
        "lane.message",
        "lane.reply",
        "lane.done",
    ]
    assert answer.read_text() == f"{ask_id}\nleft\n"
    # The lane read the message once, and took it from its mailbox, so Orca holds nothing unread for it.
    assert (lab.tmp / "check").read_text() == f"message {sent.stdout.strip()}: steer left\n"
    mailbox = json.loads((lab.orca / "state.json").read_text())["messages"].values()
    assert all(entry["read"] for entry in mailbox if entry["to_handle"] == f"dispatch:{dispatch_id}")

    # Steward made the worktree under the root, as the plain backend does, and dispatched the worker into it.
    worktree = data_of(lab, lane, "lane.started")["worktree"]
    assert worktree == str(dispatch.worktrees_dir(lab.root) / lane)
    start = next(call["argv"] for call in orca_calls(lab) if "worker-start" in call["argv"])
    assert flag(start, "--worktree") == f"path:{worktree}"
    assert git("branch", "--show-current", cwd=worktree) == f"steward/{lane.lower()}"

    # Every lane message carries both ids and goes out as the worker's terminal.
    terminal = dispatched["terminal"]
    reports = [
        call["argv"]
        for call in orca_calls(lab)
        if call["argv"][:2] == ["orchestration", "send"] and "--to" not in call["argv"]
    ]
    assert [flag(argv, "--type") for argv in reports] == ["heartbeat", "worker_done"]
    assert flag(reports[-1], "--outcome") == "succeeded"  # Orca refuses a worker_done without one
    for argv in reports:
        assert (flag(argv, "--task-id"), flag(argv, "--dispatch-id"), flag(argv, "--from")) == (
            task,
            dispatch_id,
            terminal,
        )
    asks = [call["argv"] for call in orca_calls(lab) if call["argv"][:2] == ["orchestration", "ask"]]
    assert asks and all(flag(argv, "--from") == terminal for argv in asks)

    # The worker ran the lane commands in the worktree with no steward variable, and got the one brief.
    call = lab.call(1)
    assert call["cwd"] == worktree and not [name for name in call["env"] if name.startswith("STEWARD_")]
    started = data_of(lab, lane, "lane.started")
    assert call["stdin"] == blobs.get(lab.root, started["brief"]).decode()
    positions = [call["stdin"].index(part) for part in (skill("steward-lane"), spec, RULE)]
    assert call["stdin"].startswith(f"# Steward lane {lane}\n") and positions == sorted(positions)


def test_a_lane_launched_on_another_host_still_shows_by_its_dispatch(lab):
    lab.set_behaviour("exec sleep 60")
    lane = lab.started("--kind", "investigate")
    dispatch_id = data_of(lab, lane, "lane.dispatched")["dispatch"]
    lanerecord.record_path(lab.root, lane).unlink()  # as on a host this lane's events synced to
    shown = steward("lane", "show", dispatch_id, "--json", cwd=lab.root)
    assert shown.returncode == 0 and json.loads(shown.stdout)["lane"]["id"] == lane
    assert lanerecord.resolve(lab.root, dispatch_id) == dispatch_id  # but no owner action takes it


def test_a_running_lane_whose_agent_orca_heard_no_hook_of_shows_no_work(lab):
    # Orca lists its worker as running, and says that it cannot verify its agent, not that the agent ended,
    # for which it shows no work either: so steward cannot tell what the agent last did (#841).
    lab.set_behaviour("exec sleep 60")
    lane, backend = lab.started("--kind", "author"), OrcaBackend(lab.root, dict(os.environ))
    shown = backend._worker(lanerecord.owned(lab.root, lane)).projection
    assert (shown["stage"]["worker"], shown["liveness"]["verdict"]) == ("ready", "unverifiable")
    assert backend.alive(lane) and backend.work(lane) is None
