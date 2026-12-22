"""Doctor's line for each process a lane left at work in its deleted worktree (`doctorlanes`, #776)."""

import os
import shutil
import subprocess
import sys
import uuid

import doctorfixtures
import pytest
from helpers import soon
from systemfixtures import needs, write_script

from steward import dispatch, doctor, doctorlanes, process

# Doctor's own project root, in place of conftest's
project = doctorfixtures.project


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_doctor_names_each_process_in_a_deleted_lane_worktree_of_the_project_and_no_other(
    project, tmp_path, monkeypatch, fake_bin, platform
):
    # Named: in a lane's; below a tree Orca moved aside to delete; in a retired lane's made again, which only
    # Linux tells. Never: in a live lane's, or a directory deleted there; in another project's, or elsewhere.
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
        removing = {"worktree": str(top / "lane_01S"), "removing": True}
        launches = {again.name: {"retired": True}, "lane_01S": removing}
        found = ["".join(said) for said in doctorlanes.left_processes(project, launches)]
        removing["removing"] = False  # lost, not removed: `lane.worktree` names it
        assert len(doctorlanes.left_processes(project, launches)) == len(named) - 1
        if os.geteuid() != 0:  # root looks up all: a tree steward cannot look up may be there, so none in it
            top.chmod(0)
            try:
                assert doctorlanes.left_processes(project, launches) == []
            finally:
                top.chmod(0o755)
        lister = "ps" if platform == "linux" else "lsof"
        write_script(fake_bin / lister, "echo it failed >&2; exit 1")  # doctor still reports all else
        (untold,) = doctorlanes.left_processes(project, launches)
        assert "cannot tell" in untold[0] and untold[-1] == "it failed"
    finally:
        for child in running.values():
            child.kill()
            child.wait()
    assert len(found) == len(named), found
    for path, folder in named.items():
        (line,) = [line for line in found if line.startswith(f"process {running[path].pid}, running for ")]
        assert line.endswith(f". The program: sleep. The worktree: {os.path.realpath(folder)}"), line


def test_of_many_processes_doctor_names_the_largest_a_blank_name_too_and_counts_the_rest(
    project, monkeypatch, fake_bin
):
    gone = dispatch.worktrees_dir(project) / "lane_01S"
    monkeypatch.setattr(process, "cwds", lambda: dict.fromkeys(range(11, 20), str(gone)))
    rows = "".join(f"{pid} 01:02 {pid * 1024} {'' if pid == 18 else 'node'}\n" for pid in range(11, 19))
    write_script(fake_bin / "ps", f"cat <<'ROWS'\n{rows}ROWS")  # 19 ended meanwhile
    *named, more = ["".join(said) for said in doctorlanes.left_processes(project, {})]
    assert [line.split(",")[0] for line in named] == [f"process {pid}" for pid in (18, 17, 16, 15, 14)]
    assert "running for 01:02 with 18 MiB" in named[0] and ". The program: ?. " in named[0]
    assert more.startswith("3 more")
