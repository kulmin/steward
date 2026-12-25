import hashlib
import os
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace

import doctorfixtures
import pytest
from lanefixtures import git

from steward import (
    dispatch,
    doctor,
    doctorlanes,
    environment,
    filesystem,
    lanelock,
    lanerecord,
    lanes,
    orcatree,
    process,
)
from steward.orcabackend import OrcaBackend
from steward.plainspawn import _identified

# Doctor's own project root, in place of conftest's
project = doctorfixtures.project


def test_doctor_warns_of_each_agents_temporary_directory_a_retire_left_never_of_lost_work(
    project, tmp_path, monkeypatch
):
    # Doctor names, with the retire that removes it, the agent's temporary directory a retire left: Claude
    # Code's own for a lane retired before #427, whose record names none, and that of a lane stopped once a
    # retire removed its worktree (`removing`), where no work was lost (#427). Never a Codex lane's: it keeps
    # none. A live lane an older steward started, with no folder of its own on record, is named with what it
    # uses, on either backend (#842); never one whose start has not launched its agent yet (`launched`). And a
    # retired lane's session's scratchpad, which its transcript still names (#589), never a live lane's, nor
    # a lane with nothing left there, under a link too; and once, why steward could not look them up.
    top = Path(os.environ["CLAUDE_CODE_TMPDIR"], f"claude-{os.getuid()}")
    tmp = project / "local" / "lanes" / "lane_01S.tmp"
    claude = {
        lane: top / re.sub("[^a-zA-Z0-9]", "-", os.path.realpath(tmp_path / "worktrees" / lane))
        for lane in ("lane_01R", "lane_01L", "lane_01C", "lane_01S", "lane_01M", "lane_01U")
    }
    for lane, agent, more in (
        ("lane_01R", "claude", {"retired": True}),
        ("lane_01L", "claude", {}),
        ("lane_01C", "codex", {"retired": True}),
        ("lane_01S", "claude", {"tmp": [str(tmp)], "removing": "0" * 40}),
        ("lane_01M", "claude", {"tmp": [str(claude["lane_01M"])], "tmp_own": False}),
        ("lane_01U", "claude", {"launched": False}),
    ):
        tree = tmp_path / "worktrees" / lane
        record = {"backend": "plain", "kind": "author", "agent": agent, "worktree": str(tree), **more}
        lanerecord.write_record(project, lane, record)
        claude[lane].mkdir(parents=True)
    (linked := tmp_path / top.name).symlink_to(top)
    record = {"backend": "orca", "kind": "author", "agent": "claude", "worktree": str(tmp_path / "gone")}
    lanerecord.write_record(project, "lane_01K", {**record, "tmp": [str(linked / "-gone")], "retired": True})
    scratchpads = {}
    for lane, session in (
        ("lane_01R", f"{0:08}-0000-4000-8000-{1:012}"),
        ("lane_01M", f"{0:08}-0000-4000-8000-{2:012}"),
    ):
        transcript = environment.claude_dir(os.environ) / "projects" / claude[lane].name / f"{session}.jsonl"
        transcript.parent.mkdir(parents=True)
        transcript.touch()
        number = int.from_bytes(hashlib.sha256(session.encode()).digest()[:8], "big")
        scratchpads[lane] = top / "s" / str(number)[-12:]
        scratchpads[lane].mkdir(parents=True)
    (tmp_path / "worktrees" / "lane_01M").mkdir(parents=True)
    tmp.mkdir()
    report = doctor.diagnose(str(project), dict(os.environ), project)
    left = claude["lane_01R"]
    warned = [check["detail"] for check in report["checks"] if check["name"] == "lane.tmp"]
    then = "is still there: make it deletable, then run `steward lane retire {}`, which removes it"
    assert warned == [
        "lane_01L's agent has no folder of its own, as an older steward started it: it uses its default",
        "lane_01M's agent has no folder of its own, as an older steward started it: it uses its default, "
        f"{claude['lane_01M']}, which its retire deletes",
        *(
            f"lane_01R is retired, but its agent's temporary directory {each} {then.format('lane_01R')}"
            for each in (scratchpads["lane_01R"], left)
        ),
        f"lane_01S is stopped, its worktree removed, but its agent's temporary directory {tmp} "
        + then.format("lane_01S"),
    ]
    missing = [check["detail"] for check in report["checks"] if check["name"] == "lane.worktree"]
    assert [detail.split("'")[0] for detail in missing] == ["lane_01L"], missing
    left.rmdir()
    os.chmod(unread := environment.claude_dir(os.environ) / "projects" / left.name, 0)
    try:
        report = doctor.diagnose(str(project), dict(os.environ), project)
    finally:
        os.chmod(unread, 0o700)
    (warned,) = [check["detail"] for check in report["checks"] if "lane_01R" in check["detail"]]
    assert warned.startswith("lane_01R is retired, but steward could not tell which scratchpads")
    assert warned.endswith(f"It could not look up: {unread}")


def test_doctor_names_what_a_retired_lane_left_outside_the_root_by_the_lane_id_in_its_name(
    project, tmp_path, monkeypatch
):
    # #842: a finished lane's folder in ~/.cache or the temporary directory, whatever else its name holds and
    # in whatever case, with its size, in part when that takes long, and the step. Never one with the id of
    # any other lane, one a process works in, any while the processes cannot be listed, nor through a link.
    # One it cannot look at, as a dead network mount, hides no other.
    over, stopped, unknown = (f"lane_{digit * 26}" for digit in "012")
    for lane, more in ((over, {"retired": True}), (stopped, {})):
        lanerecord.write_record(project, lane, {"backend": "orca", "kind": "author", **more})
    cache, temporary = Path(os.environ["HOME"], ".cache"), tmp_path / "temporary"
    monkeypatch.setenv("TMPDIR", str(temporary))
    named = [cache / over, temporary / f"app-{over.lower()}-db"]
    busy = temporary / f"{over}-busy"
    for folder in (*named, busy, cache / stopped, cache / unknown, cache / f"{over}-{stopped}", cache / "go"):
        folder.mkdir(parents=True)
        (folder / "dump").write_bytes(b"x" * 5000)
    (cache / f"{over}-link").symlink_to(cache / "go")
    dead, scan = SimpleNamespace(name=over, is_dir=lambda **_: os.stat(tmp_path / "gone")), os.scandir
    monkeypatch.setattr(os, "scandir", lambda at: [dead, *scan(at)] if at == str(cache) else scan(at))

    def warned():
        checks = doctor.diagnose(str(project), dict(os.environ), project)["checks"]
        return [check["detail"] for check in checks if check["name"] == "lane.folder"]

    with subprocess.Popen(["sleep", "300"], cwd=busy) as working:
        try:
            for seconds, most in ((60, ""), (0, "at least ")):
                monkeypatch.setattr(doctorlanes, "MEASURED", seconds)
                said = warned()
                assert len(said) == len(named), said
                for folder, line in zip(named, said, strict=True):
                    takes = f"{over}, retired, takes {most}{filesystem.disk_use(folder)}, "
                    assert line.startswith(f"a folder in {folder.parent} with the id of {takes}")
                    assert re.search("remove it: check that .*, unmount whatever is mounted ", line)
                    assert line.endswith(f". The folder: {folder.name}")
            monkeypatch.setattr(process, "resident", lambda tops: os.listdir(tmp_path / "gone"))
            assert warned() == []
        finally:
            working.kill()


def test_doctor_warns_of_each_folder_in_local_worktrees_no_live_lane_holds_with_what_it_takes(
    project, tmp_path, monkeypatch
):
    # The owner, #687: one project's local/ held 112 GB of finished lanes' folders. Doctor names each folder
    # of a lane no longer live, with what it holds on disk (no file's length past its blocks, nothing through
    # a link, an entry it cannot look at as 0) and the step that frees it: a settled or stopped lane's, which
    # its retire removes, a tree Orca moved aside to delete too, when one lane's record alone has it; or any
    # other, a retired lane's too, as its retire left nothing there, whose name a lane may have chosen, and
    # whose work steward cannot tell, so no step removes it before that work is known saved: neither an
    # uncommitted file nor a detached commit no remote has, which `git status` there does not show. A lane the
    # log still calls running, which a reboot or a kill ended (no lock, supervisor or process), is named with
    # its retire too (#694). Never a running lane whose record an older steward wrote, one starting while
    # doctor lists the folders (its record written, then its tree), and never through a link.
    worktrees = dispatch.worktrees_dir(project)
    uuid = f"{'0' * 8}-{'0' * 4}-{'0' * 4}-{'0' * 4}-{'0' * 12}"
    trash, restored = f".orca-trash-{uuid}", f"lane_01E-orca-restored-{uuid}"
    shared_trash = f".orca-trash-{uuid.replace('0', '1')}"
    for lane in (
        "lane_01A",
        "lane_01D",
        "lane_01S",
        "lane_01R",
        "lane_01C",
        "lane_01X",
        "lane_01G",
        "lane_01O",
        trash,
        shared_trash,
        restored,
    ):
        (worktrees / lane).mkdir(parents=True)
        (worktrees / lane / "pytest-basetemp").write_bytes(os.urandom(3 << 20))
        if lane in ("lane_01X", "lane_01G", trash, shared_trash, restored):
            continue
        record = {"backend": "plain"} if lane != "lane_01O" else {"agent": "claude", "argv": ["claude"]}
        tree = {"worktree": str(worktrees / lane)} if lane != "lane_01C" else {}
        lanerecord.write_record(project, lane, record | tree)
        lanes.append(project, lane, "lane.started", {"lane": lane, "backend": "plain"}, os.environ, by="root")
    moved = {"backend": "orca", "worktree": str(worktrees / "lane_01T")}
    lanerecord.write_record(project, "lane_01T", moved | {"identity": orcatree._identity(worktrees / trash)})
    # A filesystem may give a gone tree's freed inode to another lane's folder: that one stays its own lane's
    reused = {"backend": "orca", "identity": orcatree._identity(worktrees / "lane_01S")}
    lanerecord.write_record(project, "lane_01B", reused | {"worktree": str(worktrees / "lane_01B")})
    # and to two gone trees: the one Orca's moved-aside name says keeps it
    shared = {"backend": "orca", "identity": orcatree._identity(worktrees / restored)}
    for lane in ("lane_01E", "lane_01F"):
        lanerecord.write_record(project, lane, shared | {"worktree": str(worktrees / lane)})
    # and to two gone trees Orca moved to its trash, whose name says neither: it stays no lane's
    held_twice = {"backend": "orca", "identity": orcatree._identity(worktrees / shared_trash)}
    for lane in ("lane_01V", "lane_01W"):
        lanerecord.write_record(project, lane, held_twice | {"worktree": str(worktrees / lane)})
    orca_lanes = ("lane_01T", "lane_01B", "lane_01E", "lane_01F", "lane_01V", "lane_01W")
    for lane in orca_lanes:
        lanes.append(project, lane, "lane.started", {"lane": lane, "backend": "orca"}, os.environ, by="root")
    detached = worktrees / "lane_01G"
    git("init", "-q", cwd=detached)
    git("add", "pytest-basetemp", cwd=detached)
    git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "unsaved", cwd=detached)
    git("checkout", "-q", "--detach", cwd=detached)
    work = git("rev-parse", "HEAD", cwd=detached)
    assert not git("status", "--short", cwd=detached)
    settled = {"outcome": "succeeded", "body": "ok"}
    beat = {"phase": "x"}
    lanes.append(project, "lane_01A", "lane.heartbeat", beat, os.environ, by=lanes.actor("lane_01A"))
    lanes.append(project, "lane_01D", "lane.done", settled, os.environ, by=lanes.actor("lane_01D"))
    for lane in ("lane_01S", *orca_lanes):
        lanes.append(project, lane, "lane.stopped", {"reason": "kept"}, os.environ, by="root")
    for lane in ("lane_01R", "lane_01C"):
        lanerecord.update_record(project, lane, retired=True)
        lanes.append(project, lane, "lane.retired", {}, os.environ, by="root")
    (tmp_path / "elsewhere").mkdir()
    (worktrees / "lane_01L").symlink_to(tmp_path / "elsewhere")
    (tmp_path / "elsewhere" / "big").write_bytes(os.urandom(3 << 20))
    (worktrees / "lane_01X" / "linked").symlink_to(tmp_path / "elsewhere" / "big")
    with (worktrees / "lane_01X" / "sparse").open("wb") as sparse:
        sparse.truncate(1 << 30)
    closed = worktrees / "lane_01X" / "closed"
    closed.mkdir()
    (closed / "file").write_bytes(b"x")
    closed.chmod(0o600)
    (worktrees / "lane_01Y").mkdir()

    class Starting:  # `doctorlanes.os`, where a lane's start lands just before the scan lists the folders
        def __getattr__(self, name):
            return getattr(os, name)

        def scandir(self, *where):
            monkeypatch.setattr(doctorlanes, "os", os)
            lanerecord.write_record(
                project, "lane_01N", {"backend": "plain", "worktree": str(worktrees / "lane_01N")}
            )
            (worktrees / "lane_01N").mkdir()
            return os.scandir(*where)

    scan = doctorlanes.unlive_folders

    def starting(*args):
        monkeypatch.setattr(doctorlanes, "os", Starting())
        return scan(*args)

    monkeypatch.setattr(doctorlanes, "unlive_folders", starting)
    try:
        report = doctor.diagnose(str(project), dict(os.environ), project)
    finally:
        closed.chmod(0o755)
    warned = [
        (check["status"], check["detail"]) for check in report["checks"] if check["name"] == "lane.folder"
    ]
    settled = (
        "{lane} is {status}, and its worktree {folder} takes 3.0 MiB; run `steward lane retire {lane}`, "
        "which removes it once its work is pushed, or says why not"
    )
    unrecorded = (
        f"a folder in {worktrees} that {{named}} on this host takes {{size}}; steward cannot "
        "tell whether it holds work, so remove it only once its commits and changes are known to be saved, "
        "checked from its source repository and never by git inside the folder: check that no directory "
        "above the folder named below, from / down, is a link, unmount whatever is mounted at or in each, "
        "or the deletion empties that too, then make the directories in each readable, writable and "
        "searchable by you (u+rwx) and delete it with all it holds, a link alone, never what it points to. "
        "The folder: {lane}"
    )
    ended = "running by the log, but nothing of it runs (no lock, supervisor or process)"
    nobody, twice = "no launch record names", "the launch records of lane_01V, lane_01W all name"
    assert warned == [
        ("WARN", settled.format(lane="lane_01T", status="stopped", folder=worktrees / trash)),
        ("WARN", unrecorded.format(named=twice, size="3.0 MiB", lane=shared_trash)),
        ("WARN", settled.format(lane="lane_01A", status=ended, folder=worktrees / "lane_01A")),
        ("WARN", unrecorded.format(named=nobody, size="3.0 MiB", lane="lane_01C")),
        ("WARN", settled.format(lane="lane_01D", status="done", folder=worktrees / "lane_01D")),
        ("WARN", settled.format(lane="lane_01E", status="stopped", folder=worktrees / restored)),
        ("WARN", unrecorded.format(named=nobody, size=filesystem.disk_use(detached), lane="lane_01G")),
        ("WARN", unrecorded.format(named=nobody, size="3.0 MiB", lane="lane_01R")),
        ("WARN", settled.format(lane="lane_01S", status="stopped", folder=worktrees / "lane_01S")),
        ("WARN", unrecorded.format(named=nobody, size="3.0 MiB", lane="lane_01X")),
        ("WARN", unrecorded.format(named=nobody, size="0 bytes", lane="lane_01Y")),
    ]
    assert git("rev-parse", "HEAD", cwd=detached) == work
    assert (worktrees / "lane_01X" / "pytest-basetemp").stat().st_size == 3 << 20


@pytest.mark.skipif(os.geteuid() == 0, reason="root deletes in a read-only directory")
@pytest.mark.parametrize("first", ["retired before #702", "found its tree gone", "left its git directory"])
def test_a_tree_orca_moved_aside_with_a_gone_trees_identity_is_taken_back_by_its_lanes_retire(
    project, monkeypatch, first
):
    # A filesystem gave the freed inode of the first lane's gone tree to the second's, which Orca moves aside
    # to delete as `.orca-trash-<uuid>`, a name of no lane, and leaves what it cannot delete; both lanes stay
    # unretired. Before #702 the first lane's record kept that identity, and the second's retire saw its own
    # tree at its path with it just before Orca moved it; now a retire that finds its tree gone drops it, so
    # also a later retire that never saw the tree, as an earlier one's Orca removal moved it, even one that
    # left its git directory. Either way that retire takes the tree back and names what is left, and doctor
    # gives that lane's step (#702).
    worktrees = dispatch.worktrees_dir(project)
    tree, trash = worktrees / "lane_01B", worktrees / ".orca-trash-0f5a3c1e-8d2b-4e6f-9a7c-1b3d5e7f9a0c"
    gitdir = project / "lane_01A.git"
    for folder in (tree, gitdir) if first == "left its git directory" else (tree,):
        (folder / "ro").mkdir(parents=True)
        (folder / "ro" / "f").touch()
        (folder / "ro").chmod(0o555)
    launch = {"backend": "orca", "identity": orcatree._identity(tree)}
    for lane in ("lane_01A", "lane_01B"):
        lanerecord.write_record(project, lane, launch | {"worktree": str(worktrees / lane)})
        lanes.append(project, lane, "lane.started", {"lane": lane, "backend": "orca"}, os.environ, by="root")
        lanes.append(project, lane, "lane.stopped", {"reason": "kept"}, os.environ, by="root")
    backend, remove = OrcaBackend(project, {}), orcatree.remove_worktree
    step = (
        "lane_01B is stopped, and its worktree {0} takes {1}; run `steward lane retire lane_01B`, which "
        "removes it once its work is pushed, or says why not"
    )
    try:
        if first != "retired before #702":
            if first == "left its git directory":
                lanerecord.update_record(project, "lane_01A", gitdir=str(gitdir))
            removed = [
                "".join(leftover)
                for leftover in backend.remove("lane_01A", project, lanerecord.owned(project, "lane_01A"))
            ]
            kept = [leftover for leftover in removed if "its git directory could not be deleted" in leftover]
            assert removed == kept and len(kept) == (first == "left its git directory"), removed
            tree.rename(trash)
            (said,) = doctorlanes.unlive_folders(project)
            assert "".join(said) == step.format(trash, filesystem.disk_use(trash))
        else:  # Orca moves it aside once, as steward's deletion first looks at its path

            def aside(launch):
                monkeypatch.setattr(orcatree, "remove_worktree", remove)
                tree.rename(trash)
                return remove(launch)

            monkeypatch.setattr(orcatree, "remove_worktree", aside)
        (left,) = backend.remove("lane_01B", project, lanerecord.owned(project, "lane_01B"))
        assert "steward could not delete all of it" in "".join(left), left
        assert (tree / "ro" / "f").exists() and not trash.exists()
        (said,) = doctorlanes.unlive_folders(project)
        assert "".join(said) == step.format(tree, filesystem.disk_use(tree))
    finally:
        for folder in (tree, trash, gitdir):
            if (folder / "ro").exists():
                (folder / "ro").chmod(0o755)


def test_doctor_never_names_a_folder_a_process_works_in_or_whose_lanes_lock_is_held(project, monkeypatch):
    # #687: whatever the log or a record says, a folder something still runs in is never named for removal:
    # an older steward's settled lane whose agent still works there, a folder no record names with a process
    # in it, a retired lane's with one, a stopped lane's whose resume holds its lock, and any while steward
    # cannot list the processes. Nor, #694, a lane the log calls running while its lock is held or its
    # supervisor runs, which is named once neither is. A project with no lane folder yet, as `init` leaves
    # it, gets no line; one whose folder of lane folders steward cannot read gets that said, and no lane's
    # worktree called missing.
    def folder_lines():
        report = doctor.diagnose(str(project), dict(os.environ), project)
        return [
            check["detail"] for check in report["checks"] if check["name"] in ("lane.folder", "lane.worktree")
        ]

    worktrees = dispatch.worktrees_dir(project)
    assert not worktrees.exists()
    assert folder_lines() == []
    for lane in ("lane_01P", "lane_01Q", "lane_01R", "lane_01U", "lane_01A", "lane_01V"):
        (worktrees / lane).mkdir(parents=True)
    older = {"agent": "claude", "argv": ["claude"], "worktree": str(worktrees / "lane_01P")}
    lanerecord.write_record(project, "lane_01P", older)
    for lane in ("lane_01R", "lane_01U", "lane_01A", "lane_01V"):
        lanerecord.write_record(project, lane, {"backend": "plain", "worktree": str(worktrees / lane)})
    for lane in ("lane_01P", "lane_01R", "lane_01U", "lane_01A", "lane_01V"):
        lanes.append(project, lane, "lane.started", {"lane": lane, "backend": "plain"}, os.environ, by="root")
    for lane in ("lane_01A", "lane_01V"):
        lanes.append(project, lane, "lane.heartbeat", {"phase": "x"}, os.environ, by=lanes.actor(lane))
    settled = {"outcome": "succeeded", "body": "ok"}
    lanes.append(project, "lane_01P", "lane.done", settled, os.environ, by=lanes.actor("lane_01P"))
    lanerecord.update_record(project, "lane_01R", retired=True)
    lanes.append(project, "lane_01R", "lane.retired", {}, os.environ, by="root")
    lanes.append(project, "lane_01U", "lane.stopped", {"reason": "kept"}, os.environ, by="root")
    supervisor = subprocess.Popen(["sleep", "60"])
    workers = [
        subprocess.Popen(["sleep", "60"], cwd=worktrees / lane)
        for lane in ("lane_01P", "lane_01Q", "lane_01R")
    ]
    try:
        lanerecord.update_record(project, "lane_01V", supervisor=_identified(supervisor.pid))
        with lanelock.locked(project, "lane_01U"), lanelock.locked(project, "lane_01A"):
            assert folder_lines() == []
        for worker in workers:
            worker.kill()
            worker.wait()
        assert [line.split()[0] for line in folder_lines() if "by the log" in line] == ["lane_01A"]
    finally:
        for worker in (*workers, supervisor):
            worker.kill()
            worker.wait()
    assert len(folder_lines()) == 6

    def unlisted(top):
        raise doctorlanes.process.Unlisted("ps failed")

    with monkeypatch.context() as patched:
        patched.setattr(doctorlanes.process, "inside", unlisted)
        assert folder_lines() == []
    if os.geteuid() != 0:  # root lists a mode-000 directory
        worktrees.chmod(0)
        try:
            (unread,) = folder_lines()
        finally:
            worktrees.chmod(0o755)
        assert "Permission denied" in unread


def test_doctor_fails_on_a_lane_whose_worktree_is_gone_until_it_is_retired(project, tmp_path):
    # The owner, #59: a lost worktree surfaces in doctor, never first in the lane's escalation.
    def checks(name):
        report = doctor.diagnose(str(project), dict(os.environ), project)
        return report["ok"], [
            (check["status"], check["detail"]) for check in report["checks"] if check["name"] == name
        ]

    kept, gone = tmp_path / "kept", tmp_path / "gone"
    kept.mkdir()
    for lane, worktree in (("lane_01K", kept), ("lane_01G", gone)):
        lanerecord.write_record(
            project, lane, {"backend": "plain", "kind": "author", "worktree": str(worktree)}
        )
    # A plain start records its worktree before `git worktree add` makes it, and has launched no agent yet.
    record = {"backend": "plain", "kind": "author", "worktree": str(tmp_path / "starting"), "launched": False}
    lanerecord.write_record(project, "lane_01S", record)
    ok, found = checks("lane.worktree")
    assert not ok and found == [
        (
            "FAIL",
            f"lane_01G's worktree {gone} is missing, and with it any work no remote has; once that is "
            "accounted for, run `steward lane retire lane_01G`",
        )
    ]
    lanerecord.update_record(project, "lane_01G", retired=True)
    assert checks("lane.worktree") == (True, [])

    assert checks("local")[1] == [
        (
            "OK",
            f"{project / 'local'}: lane worktrees, logs, locks and launch records, watcher state, the cache",
        )
    ]
    (tmp_path / ".stfolder").mkdir()  # a Syncthing folder above the root that does not exclude its local/
    assert checks("local")[1] == [
        ("WARN", f"a Syncthing folder may sync {project / 'local'}; exclude it in that folder's .stignore")
    ]
