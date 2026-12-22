"""What a lane left at work in its tree, detached from its agent (`laneprocesses`, #776): waited for, then
named by its retire, which keeps the tree, and named by doctor once its tree is gone; never ended."""

import os
import re
import shutil
import signal
import subprocess
import sys
import uuid
from pathlib import Path

import doctorfixtures
import pytest
from helpers import soon, steward
from orcafixtures import KEY, data_of
from systemfixtures import needs, write_script

from steward import dispatch, doctor, doctorlanes, laneprocesses, lanerecord, log, process


def test_the_ack_of_a_done_keeps_the_tree_a_process_of_the_lane_works_in_and_names_it(either_lab):
    # Two of a gate lane's node processes ran on for four days after its retire, a full core each, in its
    # deleted worktree: they were detached, so its agent's stop did not end them. Its arguments may hold a
    # secret, which neither shows, nor the log holds, nor withholds the PID.
    lab = either_lab
    file = lab.tmp / "pid"
    lab.set_behaviour(
        f"""
        : > {lab.tmp}/{KEY}
        setsid sh -c 'echo $$ > {file}; exec tail -f {lab.tmp}/{KEY}' </dev/null >/dev/null 2>&1 &
        while [ ! -s {file} ]; do sleep 0.05; done
        steward lane done --outcome succeeded --body done
        """
    )
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.done")
    worktree, pid = Path(lanerecord.owned(lab.root, lane)["worktree"]), int(file.read_text())
    try:
        delivery = steward("inbox", "drain", cwd=lab.root).stdout.split()[1]
        acked = steward("inbox", "drain", "--ack", delivery, cwd=lab.root)
        assert process.start_time(pid) and worktree.is_dir() and lab.status(lane) == "stopped", acked.stderr
    finally:
        os.kill(pid, signal.SIGKILL)
    why = f"processes still work in the worktree {worktree}, so it stays; for each, {laneprocesses.STEP}; "
    why += "leave the lane stopped until none is left, then retire it. The processes: "
    why += f"{pid} (tail), running for "
    (said,) = acked.stderr.splitlines()
    assert said.startswith(f"steward lane retire: stopped {lane}, not retired, its worktree kept (")
    assert re.search(re.escape(why) + r"[\d:-]+ with \d+ MiB$", said), said
    reason = data_of(lab, lane, "lane.stopped")["reason"]
    assert reason.startswith(why) and KEY not in reason
    again = steward("lane", "retire", lane, cwd=lab.root)
    assert again.returncode == 0 and not worktree.exists(), again.stderr


def test_a_retire_waits_for_a_process_that_ends_by_itself(plain):
    lab = plain
    lab.set_behaviour("steward lane done --outcome succeeded --body done")
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.done")
    child = subprocess.Popen(["sleep", "2"], cwd=lanerecord.owned(lab.root, lane)["worktree"])
    try:
        retired = steward("lane", "retire", lane, cwd=lab.root)
        assert retired.returncode == 0 and child.poll() == 0, retired.stderr
    finally:
        child.kill()
        child.wait()


def test_a_tree_stays_where_the_processes_cannot_be_listed(tmp_path, monkeypatch):
    def unlisted():
        raise process.Unlisted("lsof cannot run")

    monkeypatch.setattr(process, "cwds", unlisted)
    said = "".join(laneprocesses.left(tmp_path))
    assert "cannot tell whether a process still works in" in said and said.endswith(": lsof cannot run")


def test_a_process_with_a_blank_name_is_named_by_its_pid_age_and_memory(fake_bin):
    write_script(fake_bin / "ps", "echo '     12    01:02  4096  '")  # as procps prints one
    assert ["".join(said) for said in laneprocesses.named([12]).values()] == [
        "12 (?), running for 01:02 with 4 MiB"
    ]


def test_of_many_processes_the_log_keeps_the_step_and_the_largest(tmp_path, monkeypatch, fake_bin):
    pids = range(1000001, 1000101)
    monkeypatch.setattr(laneprocesses, "WAIT", 0)
    monkeypatch.setattr(process, "inside", lambda top: ([(pid, "sleep 9") for pid in pids], []))
    rows = "".join(f"{pid} 01:02 {(pid - 1000000) * 1024} sleep\n" for pid in pids)
    write_script(fake_bin / "ps", f"cat <<'ROWS'\n{rows}ROWS")
    said = log.fitted(*laneprocesses.left(tmp_path))
    assert laneprocesses.STEP in said and said.endswith(" and 90 more")
    assert re.findall(r"(\d+) \(sleep\)", said) == [str(pid) for pid in reversed(pids[-10:])]


# Doctor's own project root, in place of conftest's
project = doctorfixtures.project


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_doctor_names_each_process_in_a_deleted_lane_worktree_of_the_project_and_no_other(
    project, tmp_path, monkeypatch, fake_bin, platform
):
    # Named by their folder: a lane's, retired or not; one below a tree Orca moved aside to delete; and a
    # retired lane's whose folder was made again since, which only Linux tells. Never one in a live lane's
    # tree, in a directory deleted there too, in another project's deleted lane worktree, or elsewhere.
    if platform == "linux":
        needs("/proc")
    top, trash = dispatch.worktrees_dir(project), f".orca-trash-{uuid.UUID(int=0)}"
    named = {top / "lane_01S": top / "lane_01S", top / trash / "app": top / trash}
    again, live = top / "lane_01M", top / "lane_01L"
    others = [live / "build", dispatch.worktrees_dir(tmp_path / "other") / "lane_01S", tmp_path / "gone"]
    running = {}
    try:
        for path in (*named, again, live, *others):
            path.mkdir(parents=True)
            running[path] = subprocess.Popen(["sleep", "300"], cwd=path)
            soon(lambda pid=running[path].pid: process.command(pid) == "sleep 300", "command line")
        for path in (*named.values(), again, *others):
            shutil.rmtree(path)
        again.mkdir()
        if platform == "linux":
            named[again] = again
            checks = doctor.diagnose(str(project), dict(os.environ), project)["checks"]
            assert ("lane.process", "WARN") in {(check["name"], check["status"]) for check in checks}
        rows = "".join(f"p{child.pid}\nfcwd\nn{os.path.realpath(at)}\n" for at, child in running.items())
        write_script(fake_bin / "lsof", f"cat <<'ROWS'\n{rows}ROWS")
        monkeypatch.setattr(sys, "platform", platform)
        launches = {again.name: {"retired": True}, live.name: {}}
        found = ["".join(said) for said in doctorlanes.left_processes(project, launches)]
        write_script(fake_bin / "ps", "echo ps failed >&2; exit 1")  # doctor still reports all else
        (untold,) = doctorlanes.left_processes(project, launches)
        assert "cannot tell" in untold[0] and untold[-1] == "ps failed"
    finally:
        for child in running.values():
            child.kill()
            child.wait()
    assert len(found) == len(named), found
    for path, folder in named.items():
        what = f"a process still works in a lane's worktree that is deleted: {laneprocesses.STEP}. The "
        what += f"process: {running[path].pid} (sleep), running for "
        (line,) = [line for line in found if line.startswith(what)]
        assert line.endswith(f" MiB. The worktree: {os.path.realpath(folder)}"), line
