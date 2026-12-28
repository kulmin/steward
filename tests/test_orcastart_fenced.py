"""A failed Orca start's agent stopped (`OrcaStart._fence`): the worker `worker-start` left, or the
terminal steward opened for it, and the worktree kept until then, against the fake `orca-ide`
(`fakeorca.py`)."""

import json
from pathlib import Path

import orcafixtures
import pytest
from helpers import steward
from lanefixtures import CHOSEN
from orcafixtures import commands, data_of, orca_calls, worker_running

from steward import cli, orcaworkers

# The fixtures of the Orca lane tests
lab = orcafixtures.lab


def test_a_failed_start_whose_worker_cannot_be_stopped_keeps_its_worktree(lab, monkeypatch):
    lab.set_behaviour("exec sleep 60")
    monkeypatch.setenv("FAKE_ORCA_START_FAILS", orcaworkers.READINESS)
    monkeypatch.setenv("FAKE_ORCA_FAILS", "orchestration worker-stop")
    result = lab.start("--kind", "investigate")
    assert result.returncode == 1 and "the worktree stays" in result.stderr
    lane = lab.events()[0]["subject"].removeprefix("lane:")
    assert lab.kinds(lane)[-1] == "lane.refused" and lab.status(lane) == "failed"
    worktree = Path(data_of(lab, lane, "lane.started")["worktree"])
    assert worktree.is_dir() and "worktree rm" not in commands(lab)  # the agent may still write there
    # Orca refuses to fail the task of a worker that may run, and the refusal says so (#582).
    ((task, made),) = json.loads((lab.orca / "state.json").read_text())["tasks"].items()
    assert made["status"] != "failed"
    assert f". The task Orca would not mark failed: {task}. The Run: run_test" in result.stderr

    # The refusal recorded the dispatch, so once Orca answers again the retire stops it first, like any other.
    assert worker_running(lab)
    monkeypatch.delenv("FAKE_ORCA_START_FAILS")
    monkeypatch.delenv("FAKE_ORCA_FAILS")
    before = len(orca_calls(lab))
    assert steward("lane", "retire", lane, cwd=lab.root).returncode == 0
    assert lab.status(lane) == "retired" and not worktree.exists() and not worker_running(lab)
    retire = commands(lab)[before:]
    assert retire.index("orchestration worker-stop") < retire.index("worktree rm")


@pytest.mark.parametrize("terminal", ["closes", "none on record", "close fails"])
def test_a_failed_start_whose_dispatch_orca_forgot_cleans_up_once_its_terminal_is_gone(
    lab, monkeypatch, terminal
):
    # Orca forgot the dispatch a failed `worker-start` left, so `worker-stop` answers `dispatch_not_found`: no
    # worker of it runs, but its agent's terminal may. The start closes the terminal Orca still shows at the
    # worktree and removes the tree as any refused start does; with no terminal on record (an answer without
    # `effects`) or one it cannot close, it keeps the tree and names the retire that ends it (#305).
    lab.set_behaviour("exec sleep 60")
    if terminal == "none on record":
        monkeypatch.setenv("FAKE_ORCA_START_MALFORMED", "1")
    else:
        monkeypatch.setenv("FAKE_ORCA_START_FAILS", "dispatch_input")
    monkeypatch.setenv("FAKE_ORCA_FORGETS_DISPATCHES", "1")
    if terminal == "close fails":
        monkeypatch.setenv("FAKE_ORCA_CLOSE_FAILS", "1")
    result = lab.start("--kind", "investigate", "--agent", "codex")
    lane = lab.events()[0]["subject"].removeprefix("lane:")
    worktree = Path(data_of(lab, lane, "lane.started")["worktree"])
    assert result.returncode == 1 and len(result.stderr.splitlines()) == 1, result.stderr
    assert "orchestration worker-release" not in commands(lab)  # no worker of it to release
    if terminal == "closes":
        assert lab.kinds(lane)[-2:] == ["lane.refused", "lane.retired"], result.stderr
        assert not worktree.exists() and not worker_running(lab)
        order = commands(lab)
        assert order.index("terminal close") < order.index("worktree rm")
        return
    assert "stop the worker first" not in result.stderr and "--agent-stopped" in result.stderr, result.stderr
    assert lab.status(lane) == "failed" and worktree.is_dir() and worker_running(lab)
    assert "worktree rm" not in commands(lab)
    done = steward("lane", "retire", lane, "--agent-stopped", cwd=lab.root)
    assert done.returncode == 0 and lab.status(lane) == "retired" and not worktree.exists(), done.stderr


def test_a_start_cut_off_in_worker_start_stops_its_agent_and_keeps_its_work(lab, monkeypatch):
    # Nothing names the dispatch, but the terminal steward opened for the agent is on record: the retire
    # closes it, and keeps the tree, which holds the agent's draft.
    lab.set_behaviour("echo draft > notes.txt; exec sleep 60")
    start_worker = orcaworkers.start_worker

    def cut_off(*args):
        start_worker(*args)
        raise KeyboardInterrupt  # Ctrl-C, or the coordinator's tool timeout, before the dispatch is on record

    monkeypatch.setattr(orcaworkers, "start_worker", cut_off)
    monkeypatch.chdir(lab.root)
    (lab.tmp / "spec.md").write_text("Do the thing.")
    with pytest.raises(KeyboardInterrupt):
        start = ["lane", "start", *CHOSEN, "--kind", "author", "--agent", "codex"]
        cli.main([*start, "--spec", str(lab.tmp / "spec.md")])
    lane = lab.events()[0]["subject"].removeprefix("lane:")
    worktree = Path(data_of(lab, lane, "lane.started")["worktree"])
    lab.wait((worktree / "notes.txt").exists, what="the draft", lane=lane)
    refused = steward("lane", "retire", lane, cwd=lab.root)
    assert refused.returncode == 1 and "holds work" in refused.stderr, refused.stderr
    assert (worktree / "notes.txt").exists() and "orchestration worker-stop" not in commands(lab)
    assert not worker_running(lab) and "terminal close" in commands(lab)


@pytest.mark.parametrize("unreadable", ["text", "nested"])  # nested: a RecursionError, no ValueError (#200)
def test_a_failed_start_that_names_no_dispatch_keeps_its_tree_until_a_retire_stops_its_agent(
    lab, monkeypatch, unreadable
):
    # The worker runs, but no answer names its dispatch: the start keeps the tree. Its agent runs in the
    # terminal steward opened, which is on record, so the retire closes it and removes the tree.
    lab.set_behaviour("exec sleep 60")
    monkeypatch.setenv("FAKE_ORCA_START_UNREADABLE", unreadable)  # the worker runs, but no answer names it
    result = lab.start("--kind", "investigate", "--agent", "codex")
    assert result.returncode == 1 and "no dispatch names a worker" in result.stderr
    assert "Traceback" not in result.stderr and len(result.stderr.splitlines()) == 1, result.stderr
    lane = lab.events()[0]["subject"].removeprefix("lane:")
    assert lab.status(lane) == "failed"
    worktree = Path(data_of(lab, lane, "lane.started")["worktree"])
    assert worktree.is_dir() and worker_running(lab)

    monkeypatch.delenv("FAKE_ORCA_START_UNREADABLE")
    before = len(orca_calls(lab))
    retired = steward("lane", "retire", lane, cwd=lab.root)
    assert retired.returncode == 0, retired.stderr
    order = commands(lab)[before:]
    assert "orchestration worker-stop" not in order
    assert order.index("terminal close") < order.index("worktree rm")
    assert lab.status(lane) == "retired" and not worktree.exists() and not worker_running(lab)
