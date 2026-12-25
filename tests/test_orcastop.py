"""An Orca lane's stop by retire or resume (`orcastop`): its worker stopped and released, then its agent's
terminal closed, and the lane recorded stopped only once it is, against the fake `orca-ide`
(`fakeorca.py`)."""

import contextlib
import json
import os
import re
import subprocess
import time
from pathlib import Path

import orcafixtures
import pytest
from helpers import steward
from orcafixtures import answered, commands, data_of, flag, orca_calls, raw, worker_running
from systemfixtures import write_script

from steward import (
    agenttmp,
    cli,
    dispatch,
    filesystem,
    lanelock,
    lanerecord,
    orcastart,
    orcaterminals,
    orcaworkers,
)
from steward.orcabackend import OrcaBackend

# The fixtures of the Orca lane tests
lab = orcafixtures.lab


def test_a_plain_retire_closes_the_terminal_a_refused_claude_start_could_not_close_before_any_dispatch(
    lab, monkeypatch, capsys
):
    # A start whose prompt never came and whose terminal steward could not close keeps that terminal on
    # record, with no dispatch: the terminal steward opened names the agent, so a plain `lane retire` closes
    # it and removes the tree, with no `--agent-stopped`.
    monkeypatch.setenv("FAKE_CLAUDE_DIALOG", "1")
    monkeypatch.setenv("FAKE_ORCA_CLOSE_FAILS", "1")
    monkeypatch.setattr(orcastart, "PROMPT_WAIT", 1.0)
    monkeypatch.chdir(lab.root)
    (lab.tmp / "spec.md").write_text("Do the thing.")
    assert cli.main(["lane", "start", "--kind", "author", "--spec", str(lab.tmp / "spec.md")]) == 1
    assert "`steward lane retire` closes" in capsys.readouterr().err
    lane = lab.events()[0]["subject"].removeprefix("lane:")
    record = lanerecord.record(lab.root, lane)
    assert record["opened"] and record["terminal"] and not record.get("dispatch")
    pid = json.loads((lab.orca / "state.json").read_text())["terminals"][record["terminal"]]["pid"]
    monkeypatch.delenv("FAKE_ORCA_CLOSE_FAILS")
    assert cli.main(["lane", "retire", lane]) == 0, capsys.readouterr().err
    assert lab.status(lane) == "retired" and not Path(record["worktree"]).exists()
    with pytest.raises(ProcessLookupError):
        os.killpg(pid, 0)


def test_retire_closes_the_terminal_steward_opened_for_a_claude_lane_which_orca_never_releases(lab):
    # Orca never releases a terminal it did not open, whatever its release answers (B3, #387), so the retire
    # closes the lane's terminal itself before it removes the worktree, and its agent is gone.
    lab.set_behaviour("steward lane done --outcome succeeded --body done; exec sleep 60")
    lane = lab.started("--kind", "investigate")
    lab.wait_kind(lane, "lane.done")
    terminal = data_of(lab, lane, "lane.dispatched")["terminal"]
    pid = json.loads((lab.orca / "state.json").read_text())["terminals"][terminal]["pid"]
    before = len(orca_calls(lab))
    retired = steward("lane", "retire", lane, cwd=lab.root)
    assert retired.returncode == 0, retired.stderr
    order = commands(lab)[before:]
    assert (
        order.index("orchestration worker-release")
        < order.index("terminal close")
        < order.index("worktree rm")
    )
    with pytest.raises(ProcessLookupError):
        os.killpg(pid, 0)


def test_a_retire_that_takes_the_lane_lock_first_is_its_only_retirement(lab, monkeypatch):
    # A `lane retire` takes the lane's lock just before another one does, which does not retire it again over
    # the first one's receipt.
    lab.set_behaviour("exec sleep 60")
    lane, locked, first = lab.started("--kind", "investigate"), lanelock.locked, []

    @contextlib.contextmanager
    def retired_first(root, lane):
        if not first:
            first.append(steward("lane", "retire", lane, cwd=lab.root))
        with locked(root, lane):
            yield

    monkeypatch.setattr(lanelock, "locked", retired_first)
    assert cli.main(["lane", "retire", lane]) == 0
    assert first[0].returncode == 0, first[0].stderr
    (receipt,) = [event["data"] for event in lab.events(lane) if event["kind"] == "lane.retired"]
    assert "head" in receipt  # the retire's, not a self-retire's


@pytest.mark.parametrize("command", ["retire", "resume"])
def test_a_retire_or_resume_whose_worker_stop_never_ran_leaves_the_lane_running(lab, command):
    # No Orca process started for the worker-stop, so nothing stopped: nothing is recorded and the lane goes
    # on (#115). Steward refuses it with no coordinator evidence (typed in a tmux session the coordinator's
    # terminal started) or no Orca CLI on PATH; Popen starts none for a CLI that cannot exec (no shebang, or
    # one naming no interpreter) or a dispatch id holding a NUL. A resume's `require` refuses all but the
    # first before its stop, as Orca does not answer, so the resume runs that one alone.
    finish = lab.tmp / "finish"
    lab.set_behaviour(
        f"while [ ! -e {finish} ]; do sleep 0.1; done; steward lane done --outcome succeeded --body done"
    )
    lane = lab.started("--kind", "author", "--pr", "7")
    lab.wait(lambda: lab.running(lane), what="the worker", lane=lane)
    kinds, status, before = lab.kinds(lane), lab.status(lane), len(orca_calls(lab))
    dispatched = lanerecord.owned(lab.root, lane)["dispatch"]
    unexecutable, uninterpreted = lab.tmp / "no-shebang", lab.tmp / "no-interpreter"
    unexecutable.write_text("echo never\n")
    uninterpreted.write_text("#!/nonexistent/interpreter\n")
    for path in (unexecutable, uninterpreted):
        path.chmod(0o755)
    stop = "Orca: orchestration worker-stop: "  # only the stop says it so
    unstarted = f"{stop}the Orca CLI did not start. The system said: "
    gone = "Orca: the Orca CLI was not found. Its name: "
    refusals = [
        ({"TMUX": f"{lab.tmp}/no-tmux,1,0"}, dispatched, f"{stop}refused: this is no coordinator's"),
        ({"ORCA_CLI_COMMAND": "orca-gone"}, dispatched, f"{gone}orca-gone\n"),
        ({"ORCA_CLI_COMMAND": str(unexecutable)}, dispatched, f"{unstarted}[Errno 8] Exec format error"),
        ({"ORCA_CLI_COMMAND": str(uninterpreted)}, dispatched, f"{unstarted}[Errno 2] No such file"),
        ({}, dispatched + chr(0), f"{unstarted}embedded null byte"),
    ]
    for env, dispatch_id, why in refusals[:1] if command == "resume" else refusals:
        lanerecord.update_record(lab.root, lane, dispatch=dispatch_id)
        if command == "retire":
            refused = steward("lane", "retire", lane, cwd=lab.root, env=env)
        else:
            refused = lab.start("--kind", "author", "--pr", "7", "--resume", lane, env=env)
        assert refused.returncode == 1 and why in refused.stderr, refused.stderr
        assert "worker-stop" not in str(orca_calls(lab)[before:])
        assert lab.kinds(lane) == kinds and lab.status(lane) == status and lab.running(lane)
    lanerecord.update_record(lab.root, lane, dispatch=dispatched)
    finish.touch()
    lab.wait_kind(lane, "lane.done")


@pytest.mark.parametrize(
    "ran, failing",
    [
        ("orchestration worker-stop", "orchestration worker-release"),
        ("orchestration worker-release", "terminal show"),
    ],
)
def test_a_stop_whose_later_orca_call_never_ran_records_the_lane_stopped(
    lab, fake_bin, monkeypatch, ran, failing
):
    # Once `worker-stop` ran, the worker may be stopped, so a later call Popen cannot start (the CLI replaced
    # by one with no shebang, as an update might leave it) fails the stop like any other, recorded (#115).
    lab.set_behaviour("steward lane done --outcome succeeded --body paused; exec sleep 60")
    lane = lab.started("--kind", "author", "--pr", "7")
    lab.wait_kind(lane, "lane.done")
    worktree = Path(lanerecord.owned(lab.root, lane)["worktree"])
    cli, broken = fake_bin / "orca-breaks", lab.tmp / "broken"
    write_script(
        cli,
        f'''"{fake_bin / "orca-ide"}" "$@"; code=$?
        if [ "$1 $2" = "{ran}" ]; then echo never > {broken}; chmod 755 {broken}; mv {broken} {cli}; fi
        exit $code''',
    )
    monkeypatch.setenv("ORCA_CLI_COMMAND", str(cli))
    before = len(orca_calls(lab))
    refused = steward("lane", "retire", lane, cwd=lab.root)
    said = f"Orca could not stop lane {lane}'s worker ({failing}: the Orca CLI did not start); retire or "
    assert refused.returncode == 1 and said in refused.stderr, refused.stderr
    assert ". The system said: [Errno 8] Exec format error: " in refused.stderr
    assert lab.kinds(lane)[-1] == "lane.stopped" and said in data_of(lab, lane, "lane.stopped")["reason"]
    assert commands(lab)[before:][-1] == ran and worktree.is_dir()


def test_a_kept_terminal_orca_shows_at_another_name_of_the_lanes_worktree_is_closed(project, monkeypatch):
    # Orca names a terminal's worktree as it found the path, which may be another name of the lane's: through
    # an owner's link to the root, or in another case where the filesystem folds it. The stop still closes
    # the worker's terminal Orca kept, as one at the lane's worktree (#228).
    lane, worktree = "lane_x", project / "local" / "worktrees" / "lane_x"
    worktree.mkdir(parents=True)
    (project.parent / "linked").symlink_to(project)
    record = {"backend": "orca", "dispatch": "ctx_1", "terminal": "term_1", "worktree": str(worktree)}
    lanerecord.write_record(project, lane, record)
    closed = []
    shown = str(project.parent / "linked" / "local" / "worktrees" / lane)
    monkeypatch.setattr(orcaworkers, "stop_worker", lambda *_: None)
    monkeypatch.setattr(orcaworkers, "release_worker", lambda *_: "retained")
    monkeypatch.setattr(orcaterminals, "terminal_worktree", lambda *_: None if closed else shown)
    monkeypatch.setattr(orcaterminals, "close_terminal", lambda _, terminal: closed.append(terminal))
    assert OrcaBackend(project, os.environ).stop(lane, False) is None and closed == ["term_1"]


def test_retire_stops_the_orca_worker_first_then_keeps_a_dirty_worktree(lab, monkeypatch):
    # Kept too, and named with its size, is the lane's own folder, which its brief names (#842). At last it
    # deletes that folder and Claude Code's own directory for the tree, outside the root, which an agent at a
    # root this deep uses: where the start recorded it, whatever the retire's environment says (#427).
    lab.set_behaviour("echo draft > notes.txt; exec sleep 60")
    lane = lab.started("--kind", "author")
    dispatch_id = data_of(lab, lane, "lane.dispatched")["dispatch"]
    worktree = Path(data_of(lab, lane, "lane.started")["worktree"])
    top = os.path.realpath(os.environ["CLAUDE_CODE_TMPDIR"])
    own, tmp = map(Path, lanerecord.owned(lab.root, lane)["tmp"])
    assert own == agenttmp.own_tmp(lab.root, lane)
    (own / "dump.sql").write_text("a copy of the database")
    assert tmp == Path(top, f"claude-{os.getuid()}", re.sub("[^a-zA-Z0-9]", "-", os.path.realpath(worktree)))
    (tmp / "scratchpad").mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_CODE_TMPDIR", str(lab.tmp / "elsewhere"))
    lab.wait(lambda: (worktree / "notes.txt").exists(), what="the draft", lane=lane)
    assert f"\n- Scratch: {own}, " in lab.call(1)["stdin"]

    kept = steward("lane", "retire", dispatch_id, cwd=lab.root)  # the dispatch id names the lane
    assert kept.returncode == 1 and "uncommitted" in kept.stderr
    assert f"), its folder {own} kept ({filesystem.disk_use(own)}): " in kept.stderr
    assert lab.status(lane) == "stopped" and worktree.is_dir() and (own / "dump.sql").exists()
    assert "worktree rm" not in commands(lab)
    worker = json.loads((lab.orca / "state.json").read_text())["dispatches"][dispatch_id]
    with pytest.raises(ProcessLookupError):
        os.killpg(worker["pid"], 0)

    (worktree / "notes.txt").unlink()
    monkeypatch.setenv("FAKE_ORCA_RM_FAILS", "1")  # Orca keeps it registered: refused, retried later
    failed = steward("lane", "retire", lane, cwd=lab.root)
    assert failed.returncode == 1 and "worktree rm" in failed.stderr
    assert lab.status(lane) == "stopped" and worktree.is_dir()
    monkeypatch.delenv("FAKE_ORCA_RM_FAILS")
    assert steward("lane", "retire", lane, cwd=lab.root).returncode == 0
    order = commands(lab)
    assert order.index("orchestration worker-stop") < order.index("worktree rm")
    assert lab.status(lane) == "retired" and not worktree.exists()
    assert not os.path.lexists(tmp) and not os.path.lexists(own)


@pytest.mark.parametrize("release", ["retained", "released, closed and forgotten"])
def test_a_lane_retired_right_after_its_worker_done_has_its_idle_agent_closed_first(
    lab, monkeypatch, release
):
    # A settled worker's agent still idles in its terminal, which worker-stop leaves. Orca retains one it did
    # not open while it runs, so the retire closes that terminal itself and confirms it is gone (#241); once
    # the owner closed it, Orca answers it released and shows it exited or forgets its handle, and the retire
    # then goes on (#26).
    lab.set_behaviour("steward lane done --outcome succeeded --body done; exec sleep 60")
    lane = lab.started("--kind", "investigate", "--agent", "codex")
    lab.wait_kind(lane, "lane.done")
    (pid,) = [
        entry["pid"] for entry in json.loads((lab.orca / "state.json").read_text())["dispatches"].values()
    ]
    if "forgotten" in release:
        monkeypatch.setenv("FAKE_ORCA_FORGETS_CLOSED", "1")
        raw("terminal", "close", "--terminal", data_of(lab, lane, "lane.dispatched")["terminal"])
    before = len(orca_calls(lab))
    retired = steward("lane", "retire", lane, cwd=lab.root)
    assert retired.returncode == 0, retired.stderr
    assert lab.status(lane) == "retired"
    with pytest.raises(ProcessLookupError):
        os.killpg(pid, 0)
    order = commands(lab)[before:]
    closed = ["terminal close"] if release == "retained" else []
    assert [
        verb for verb in order if verb in ("orchestration worker-release", "terminal close", "worktree rm")
    ] == [
        "orchestration worker-release",
        *closed,
        "worktree rm",
    ]


@pytest.mark.parametrize(
    "case", ["its close fails", "its close leaves it live", "the record names another lane's"]
)
def test_a_retire_refuses_while_a_retained_terminal_runs_that_it_cannot_close_as_its_lanes(
    lab, monkeypatch, case
):
    # The retire closes only the terminal on the lane's launch record, and only while Orca shows it at the
    # lane's worktree; one it cannot close it names in one line, and the lane stays stopped with its tree
    # until the owner stopped the agent and says so.
    lab.set_behaviour("steward lane done --outcome succeeded --body done; exec sleep 60")
    lane = lab.started("--kind", "investigate")
    lab.wait_kind(lane, "lane.done")
    if case != "the record names another lane's":
        knob = "FAKE_ORCA_CLOSE_FAILS" if case == "its close fails" else "FAKE_ORCA_CLOSE_LEAVES"
        monkeypatch.setenv(knob, "1")
        terminal = data_of(lab, lane, "lane.dispatched")["terminal"]
    else:
        terminal = data_of(lab, lab.started("--kind", "investigate"), "lane.dispatched")["terminal"]
        lanerecord.update_record(lab.root, lane, terminal=terminal)
    before = len(orca_calls(lab))
    refused = steward("lane", "retire", lane, cwd=lab.root)
    assert refused.returncode == 1 and len(refused.stderr.splitlines()) == 1, refused.stderr
    told = f"Orca did not close the terminal of lane {lane}'s worker (worker-release), "
    assert told in refused.stderr and "close it, then retire" in refused.stderr
    assert f". The terminal: {terminal}" in refused.stderr
    assert lab.status(lane) == "stopped" and "worktree rm" not in commands(lab)
    dispatches = json.loads((lab.orca / "state.json").read_text())["dispatches"].values()
    assert not any(entry.get("closed") for entry in dispatches if entry["terminal"] == terminal)
    retired = steward("lane", "retire", lane, "--agent-stopped", cwd=lab.root)  # as on plain (#298)
    assert retired.returncode == 0 and lab.status(lane) == "retired", retired.stderr
    if case == "the record names another lane's":
        assert "terminal close" not in commands(lab)[before:]


def test_a_retire_during_the_start_waits_for_the_dispatch_and_stops_it(lab, monkeypatch):
    # worker-start has started the worker but not answered yet: a retire in between must not find no dispatch
    # and remove the tree the worker already writes. Nothing the fake sees orders the retire's wait for the
    # start's lock, so a row whose retire started after worker-start answered skips (#431).
    lab.set_behaviour("exec sleep 60")
    monkeypatch.setenv("FAKE_ORCA_START_DELAY", "3")
    start = subprocess.Popen(
        [dispatch.CHECKOUT / "bin" / "steward", "lane", "start", "--spec", "-", "--kind", "investigate"],
        cwd=lab.root,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    start.stdin.write("Do the thing.")
    start.stdin.close()
    state = lab.orca / "state.json"
    lab.wait(lambda: state.exists() and json.loads(state.read_text())["dispatches"], what="the worker")
    (lane,) = {
        event["subject"].removeprefix("lane:") for event in lab.events() if event["kind"] == "lane.started"
    }

    began = time.time()
    retire = steward("lane", "retire", lane, cwd=lab.root)
    assert start.wait(timeout=30) == 0 and start.stdout.read().strip() == lane
    assert retire.returncode == 0, retire.stderr
    (dispatch_id,) = json.loads(state.read_text())["dispatches"]
    stops = [flag(call["argv"], "--dispatch") for call in orca_calls(lab) if "worker-stop" in call["argv"]]
    assert stops == [dispatch_id] and not worker_running(lab)
    assert lab.status(lane) == "retired"
    if began >= answered(lab, dispatch_id):
        pytest.skip("under this load the retire started after worker-start answered")
