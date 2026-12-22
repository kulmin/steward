"""What a lane left at work in its tree, detached from its agent (`laneprocesses`, #776): ended by its retire,
or named with the tree kept, and named by doctor once its tree is gone; never a process outside the tree, one
of another project's or another user's, nor a later one under a reused PID."""

import os
import shutil
import signal
import subprocess
import sys
from pathlib import Path

import doctorfixtures
import pytest
from helpers import soon, steward
from systemfixtures import needs, write_script

from steward import cli, dispatch, doctor, doctorlanes, laneprocesses, lanerecord, process

ENDED = "once `ps -o lstart=,command= -p <pid>` still shows it, run `kill <pid>`, then `kill -9 <pid>` if it "
ENDED += "runs on"


def leaving(lab):
    """Have the lab's agent leave a detached process in its tree and one in the lab's own directory, then
    settle; what gives both PIDs once the lane is done."""
    pids = [lab.tmp / "in-tree", lab.tmp / "outside"]
    left = "\n".join(
        f"(cd {at} && exec setsid sh -c 'echo $$ > {pid}; exec sleep 300' </dev/null >/dev/null 2>&1) &\n"
        f"while [ ! -s {pid} ]; do sleep 0.05; done"
        for at, pid in ((".", pids[0]), (lab.tmp, pids[1]))
    )
    lab.set_behaviour(f"{left}\nsteward lane done --outcome succeeded --body done")
    return lambda: [int(pid.read_text()) for pid in pids]


@pytest.mark.parametrize("tree", ["there", "deleted by hand"])
def test_a_retire_ends_what_its_lane_left_at_work_in_its_tree_and_nothing_outside_it(either_lab, tree):
    # Two of a gate lane's node processes ran on for four days after its retire, a full core each, in its
    # deleted worktree: they were detached, so its agent's stop did not end them.
    needs("/proc")  # through which steward tells a lane's own process
    lab = either_lab
    left = leaving(lab)
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.done")
    inside, outside = left()
    worktree = Path(lanerecord.owned(lab.root, lane)["worktree"])
    try:
        if tree == "deleted by hand":
            shutil.rmtree(worktree)
        retired = steward("lane", "retire", lane, cwd=lab.root)
        assert retired.returncode == 0 and lab.status(lane) == "retired", retired.stderr
        assert process.start_time(inside) is None and not worktree.exists()
        assert process.start_time(outside) is not None
    finally:
        for pid in (inside, outside):
            if process.start_time(pid):
                os.kill(pid, signal.SIGKILL)


def test_a_retire_keeps_the_tree_and_names_a_process_there_it_cannot_tell_is_its_lanes(
    either_lab, monkeypatch, capsys
):
    # The owner's shell, say: never signalled, nor its directory removed under it.
    lab = either_lab
    lab.set_behaviour("steward lane done --outcome succeeded --body done")
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.done")
    worktree = Path(lanerecord.owned(lab.root, lane)["worktree"])
    monkeypatch.setattr(laneprocesses, "GRACE", 0)
    monkeypatch.setattr(process, "REAP_WAIT", 0.2)
    monkeypatch.chdir(lab.root)
    owners = subprocess.Popen(["sleep", "300"], cwd=worktree)
    try:
        assert cli.main(["lane", "retire", lane]) == 1
        (refused,) = capsys.readouterr().err.splitlines()
        assert owners.poll() is None and worktree.is_dir() and lab.status(lane) == "stopped"
    finally:
        owners.kill()
        owners.wait()
    why = (
        f": processes still work in the worktree {worktree}, which steward could not end or cannot tell are "
    )
    assert (
        f"{why}the lane's, so it stays; end each: {ENDED}; then retire the lane. The processes: " in refused
    )
    assert f"{owners.pid}, running for " in refused and refused.endswith(" MiB: sleep 300"), refused
    assert cli.main(["lane", "retire", lane]) == 0 and not worktree.exists()


def test_a_process_that_ignores_sigterm_is_killed_and_a_reused_pid_is_never_signalled(tmp_path, monkeypatch):
    needs("/proc")
    monkeypatch.setattr(laneprocesses, "GRACE", 0.2)
    ignoring = "trap '' TERM; echo; while :; do sleep 0.1; done"
    environ = {**os.environ, "STEWARD_LANE": "lane_x"}
    child = subprocess.Popen(["sh", "-c", ignoring], cwd=tmp_path, env=environ, stdout=subprocess.PIPE)
    try:
        child.stdout.readline()
        process.signal_one(child.pid, "1", signal.SIGKILL)  # as one recorded with another start time
        with pytest.raises(subprocess.TimeoutExpired):
            child.wait(0.3)
        assert laneprocesses.end(tmp_path, "STEWARD_LANE=lane_x") is None
        assert child.wait() == -signal.SIGKILL
    finally:
        child.kill()
        child.wait()
        child.stdout.close()


# Doctor's own project root, in place of conftest's
project = doctorfixtures.project


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_doctor_names_each_process_in_a_deleted_lane_worktree_of_the_project_and_no_other(
    project, tmp_path, monkeypatch, fake_bin, platform
):
    # Named: a retired lane's, also where its folder was made again since, which only Linux tells; an
    # unretired one's, with its retire; and one below a tree Orca moved aside to delete. Never one in a live
    # lane's tree, in a directory deleted there too, in another project's deleted lane worktree, or in any
    # other deleted directory; nor another user's.
    if platform == "linux":
        needs("/proc")
    worktrees, others = dispatch.worktrees_dir(project), dispatch.worktrees_dir(tmp_path / "other")
    trash = f".orca-trash-{'0' * 8}-{'0' * 4}-{'0' * 4}-{'0' * 4}-{'0' * 12}"
    at = {
        "retired": worktrees / "lane_01R",
        "made again": worktrees / "lane_01M",
        "unretired": worktrees / "lane_01S",
        "moved aside": worktrees / trash / "app",
        "live": worktrees / "lane_01L",
        "deleted in a live tree": worktrees / "lane_01L" / "build",
        "another project's": others / "lane_01R",
        "elsewhere": tmp_path / "gone",
    }
    for path in at.values():
        path.mkdir(parents=True, exist_ok=True)
    for lane, more in (("R", {"retired": True}), ("M", {"retired": True}), ("S", {}), ("L", {})):
        record = {"backend": "plain", "worktree": str(worktrees / f"lane_01{lane}"), **more}
        lanerecord.write_record(project, f"lane_01{lane}", record)
    running = {name: subprocess.Popen(["sleep", "300"], cwd=path) for name, path in at.items()}
    try:
        for name, path in at.items():
            soon(lambda pid=running[name].pid: process.command(pid) == "sleep 300", "command line")
            if name != "live":
                shutil.rmtree(path.parent if name == "moved aside" else path)
        at["made again"].mkdir()
        rows = f"p{os.getpid()}\nfcwd\nn/\n"
        rows += "".join(
            f"p{running[name].pid}\nfcwd\nn{os.path.realpath(path)}\n" for name, path in at.items()
        )
        write_script(fake_bin / "lsof", f"cat <<'ROWS'\n{rows}ROWS")
        with monkeypatch.context() as patched:
            patched.setattr(sys, "platform", platform)
            launches = lanerecord.records(project)
            found = ["".join(said) for said in doctorlanes.left_processes(project, launches)]
            patched.setattr(os, "geteuid", lambda: os.getuid() + 1)  # each is another user's then
            assert doctorlanes.left_processes(project, launches) == []

            def unlisted(pid):
                raise process.Unlisted("ps failed")

            patched.setattr(process, "usage", unlisted)  # doctor still reports all else
            (untold,) = doctorlanes.left_processes(project, launches)
            assert "cannot tell" in untold[0] and untold[-1] == "ps failed"
        if platform == "linux":
            report = doctor.diagnose(str(project), dict(os.environ), project)
            warned = [check for check in report["checks"] if check["name"] == "lane.process"]
            assert len(warned) == len(found) and {check["status"] for check in warned} == {"WARN"}
    finally:
        for child in running.values():
            child.kill()
            child.wait()
    retire = "run `steward lane retire lane_01S`, which ends it or says why not"
    steps = {"retired": ENDED, "made again": ENDED, "unretired": retire, "moved aside": ENDED}
    if platform == "darwin":
        del steps["made again"]
    assert len(found) == len(steps), found
    for name, step in steps.items():
        folder = os.path.realpath(at[name].parent if name == "moved aside" else at[name])
        what = f"process {running[name].pid} still works in a lane's worktree that is deleted: {step}. "
        (line,) = [line for line in found if line.startswith(what)]
        assert f"The worktree: {folder}. The process: running for " in line, line
        assert line.endswith(" MiB: sleep 300"), line
