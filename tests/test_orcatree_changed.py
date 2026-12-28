"""A retire of an Orca lane's tree changed under it (`orcatree`): a link a lane put in its git directory,
and a tree Orca moved aside to delete, put back only when it is the lane's own, against the fake `orca-ide`
(`fakeorca.py`)."""

import contextlib
import json
import os
import shutil
import subprocess
from pathlib import Path

import orcafixtures
import pytest
from faketools import FIXTURES, ORCA_FAKES
from helpers import steward
from lanefixtures import git
from systemfixtures import write_script

from steward import (
    dispatch,
    doctorlanes,
    filesystem,
    lanerecord,
    laneremove,
    lanes,
    orca,
    orcarepos,
    orcatree,
)
from steward.orcabackend import OrcaBackend

# The fixtures of the Orca lane tests
lab = orcafixtures.lab


@pytest.mark.parametrize("place", ["logs", "logs/HEAD"])
def test_an_orca_retire_runs_no_git_through_a_link_inside_the_lane_git_directory(lab, place):
    # Before `worktree rm`, the Orca removal detaches the tree from its branch, a checkout that appends its
    # reflog line to the git directory's `logs/HEAD`, through a link a sandboxed lane made there or at `logs`,
    # into another repository (#183). The retire refuses before any git, naming the link, and what it leads
    # to is untouched, byte for byte.
    lab.set_behaviour("steward lane done --outcome succeeded --body done")
    lane = lab.started("--kind", "author", "--branch", "steward/fix-it")
    lab.wait_kind(lane, "lane.done")
    gitdir = Path(lanerecord.owned(lab.root, lane)["gitdir"])
    at, other = gitdir / place, lab.tmp / "other"
    shutil.copytree(gitdir, other, symlinks=True)
    shutil.rmtree(at) if at.is_dir() else at.unlink()
    at.symlink_to(other / place)
    held = {path: path.read_bytes() for path in other.rglob("*") if path.is_file()}
    kept = steward("lane", "retire", lane, cwd=lab.root)
    # the walk of every tree's registration names their directory, the link behind its marker (#318)
    told = f"{gitdir.parent} holds a link, and steward deletes nothing through it"
    assert kept.returncode == 1 and told in kept.stderr, kept.stderr
    assert kept.stderr.endswith(f"; clear that, then retire the lane. The link: {at}\n"), kept.stderr
    assert held and {path: path.read_bytes() for path in held} == held
    assert lab.status(lane) == "stopped"


def test_a_link_swapped_in_while_orca_removes_the_tree_is_refused_in_words_true_once_orca_has(
    lab, monkeypatch
):
    # Orca removes the tree by name, as its own removal, so a process the lane left can swap the tree for a
    # link after the detach's check, and git's removal deletes through it (#269). Steward's own look once
    # Orca is done names the link and says only what steward does, deleting nothing through it, never that
    # what it leads to is kept (#277).
    lab.set_behaviour("exec sleep 60")
    launch = lanerecord.owned(lab.root, lane := lab.started("--kind", "author"))
    worktree, copy = Path(launch["worktree"]), lab.tmp / "copy"

    def swapped(environ, path):
        shutil.copytree(path, copy, symlinks=True)
        shutil.rmtree(path)
        path.symlink_to(copy)
        subprocess.run(
            ["git", "worktree", "remove", "--force", str(path)], cwd=lab.source, capture_output=True
        )

    monkeypatch.setattr(orcarepos, "remove_worktree", swapped)
    left = OrcaBackend(lab.root, dict(os.environ)).remove(lane, lab.source, launch)
    assert ["".join(each) for each in left] == [
        f"the worktree {worktree}: {worktree} is a link, and steward deletes nothing through it; clear that, "
        "then retire the lane"
    ]


@pytest.mark.skipif(os.geteuid() == 0, reason="root deletes in a read-only directory")
@pytest.mark.parametrize("record", ["gitdir", "no gitdir", "launched"])
def test_a_tree_left_without_its_git_link_touches_no_other_repo_and_retires_once_cleared(
    lab, monkeypatch, fake_bin, record
):
    # A build made a directory nothing may delete in, as a root-owned one does, so the refused start's
    # removal leaves the tree without its `.git` and its git directory. A retire runs no git there, which
    # would find the project root's repository, and once the owner clears the directory a retire removes it,
    # whether the launch record names the tree's git directory or, as a start cut off then had it, none.
    # A launched lane's retire found it clean and pushed, and its removal took the git directory but left
    # `.git` (the tree's own top level is read-only too, whatever order git deletes in): a later retire
    # checks it no more, as git no longer can. Each refusal names the tree, its git link gone (or none on
    # record), and that the owner makes what is left deletable, not that Orca keeps it (#66).
    made = "mkdir -p ro/d && touch ro/d/f && chmod 555 ro/d"
    on = git("symbolic-ref", "HEAD", cwd=lab.root)
    deletable = "make what is left deletable, then retire the lane"
    deleted = f"steward could not delete all of it; {deletable}"
    if record == "launched":
        lab.ignore("ro/")
        lab.set_behaviour(f"{made} && chmod 555 .; exec sleep 60")
        lane = lab.started("--kind", "author", "--branch", "steward/fix-it")
        launch = lanerecord.owned(lab.root, lane)
        worktree = Path(launch["worktree"])
        lab.wait(lambda: not os.access(worktree, os.W_OK), what="the lane's build", lane=lane)
        result = steward("lane", "retire", lane, cwd=lab.root)
        partial = f"worktree {worktree}, its git link gone: steward could not delete all of it"
        assert result.returncode == 1 and partial in result.stderr and deletable in result.stderr
        assert (worktree / ".git").exists() and not Path(launch["gitdir"]).exists()
    else:  # the build ran as Orca looked for the tree, which it never found, so git removes it
        error = FIXTURES / "orca" / "error.json"
        build = f"cd {dispatch.worktrees_dir(lab.root)}/lane_*/ && {made}"
        builds = f'case "$*" in *"worktree show"*) {build}; cat "{error}"; exit 1;; esac'
        write_script(fake_bin / "orca-ide", f"{builds}\n{ORCA_FAKES['stateful']}")
        monkeypatch.setenv("FAKE_ORCA_SCAN_DELAY", "60")
        result = lab.start("--kind", "author", "--branch", "steward/fix-it")
        lane = lab.events()[0]["subject"].removeprefix("lane:")
        worktree = dispatch.worktrees_dir(lab.root) / lane
        named = f"left for `steward lane retire {lane}`: the worktree {worktree}, its git link gone: "
        assert result.returncode == 1 and f"{named}{deleted}" in result.stderr
        if record == "no gitdir":
            lanerecord.update_record(lab.root, lane, gitdir=None)
    retired = steward("lane", "retire", lane, cwd=lab.root)
    link = "no git directory on record" if record == "no gitdir" else "its git link gone"
    named = f"could not remove the worktree {worktree}, {link}: {deleted}"
    assert retired.returncode == 1 and named in retired.stderr
    assert git("symbolic-ref", "HEAD", cwd=lab.root) == on

    for cleared in (worktree, worktree / "ro" / "d"):
        cleared.chmod(0o755)
    assert steward("lane", "retire", lane, cwd=lab.root).returncode == 0
    assert "lane.retired" in lab.kinds(lane) and not worktree.exists()
    assert not list(worktree.parent.glob(".orca-trash-*"))  # what Orca moved aside to delete (#574)
    assert git("branch", "--list", "steward/fix-it", cwd=lab.source) == "steward/fix-it"


@pytest.mark.skipif(os.geteuid() == 0, reason="root deletes in a read-only directory")
@pytest.mark.parametrize("move", ["moved back", "refused", "moved back, started before #574"])
def test_a_tree_orca_moved_aside_after_steward_stopped_waiting_is_named_until_retired(lab, monkeypatch, move):
    # A read-only build keeps git's removal from deleting the lane's top, so orca-ide 1.4.305 moves the tree
    # to `.orca-trash-<uuid>` and leaves there what it cannot delete, after steward stopped waiting for its
    # `worktree rm`; git's removal took the tree's git directory, so the next retire asks Orca nothing. That
    # retire finds the tree by the identity its start recorded, or a start before #574 its first retire did,
    # and moves it back, where it names what is left, or, when it cannot move it, names where it is; it never
    # retires with the tree left there (#574).
    lab.ignore("ro/")
    lab.set_behaviour("mkdir -p ro/d && touch ro/d/f && chmod 555 ro/d && chmod 555 .; exec sleep 60")
    removed = lab.tmp / "removed"
    monkeypatch.setenv("FAKE_ORCA_RM_GATE", str(removed))
    lane = lab.started("--kind", "author", "--branch", "steward/fix-it")
    launch = lanerecord.owned(lab.root, lane)
    worktree, state, call = Path(launch["worktree"]), lab.orca / "state.json", orca.call
    lab.wait(lambda: not os.access(worktree, os.W_OK), what="the lane's build", lane=lane)
    if move == "moved back, started before #574":
        launch = lanerecord.update_record(lab.root, lane, identity=None)

    def unanswered(environ, *args, **kwargs):
        if args[:2] != ("worktree", "rm"):
            return call(environ, *args, **kwargs)
        with contextlib.suppress(orca.Ended):  # once Orca's removal runs, which the gate holds
            call(environ, *args, until=lambda: json.loads(state.read_text())["removing"], every=0.05)
        raise orca.Unanswered("worktree rm did not answer within 120 s")

    with monkeypatch.context() as patched:
        patched.setattr(orca, "call", unanswered)
        head = git("rev-parse", "HEAD", cwd=worktree)
        (left,) = laneremove.remove(lab.root, lane, OrcaBackend(lab.root, dict(os.environ)), launch, head)
    assert "worktree rm did not answer within 120 s" in "".join(left)
    removed.touch()
    lab.wait(lambda: not json.loads(state.read_text())["removing"], what="Orca's removal")
    (trash,) = worktree.parent.glob(".orca-trash-*")
    assert not worktree.exists() and not Path(launch["gitdir"]).exists()
    assert (trash / "ro" / "d" / "f").exists()

    if move == "refused":
        worktree.parent.chmod(0o555)
        try:
            retired = steward("lane", "retire", lane, cwd=lab.root)
        finally:
            worktree.parent.chmod(0o755)
        named = "steward could not move back the tree Orca moved aside to delete (Permission denied)"
        assert retired.returncode == 1 and named in retired.stderr and f"It is at: {trash}" in retired.stderr
        assert trash.exists() and lab.status(lane) != "retired"
    retired = steward("lane", "retire", lane, cwd=lab.root)
    deleted = "its git link gone: steward could not delete all of it; make what is left deletable"
    assert retired.returncode == 1 and f"worktree {worktree}, {deleted}" in retired.stderr, retired.stderr
    assert (worktree / "ro" / "d" / "f").exists() and not list(worktree.parent.glob(".orca-trash-*"))


@pytest.mark.parametrize("move", ["aside as steward deletes", "back once steward found none"])
def test_a_retire_as_orca_still_removes_the_tree_ends_only_once_it_is_gone(tmp_path, monkeypatch, move):
    # A retire whose earlier `worktree rm` went unanswered runs while orca-ide 1.4.305 still removes the tree.
    # Git's removal took its git directory, so steward asks Orca nothing. Orca moves the tree to
    # `.orca-trash-<uuid>` as steward's deletion first looks at its path; or, as steward's deletion took the
    # `.git` in the tree Orca had just moved, Orca's look after its move fails and it moves the tree back to
    # its path once steward found nothing there or aside. Either way the retire deletes it all (#574).
    tree = tmp_path / "local" / "worktrees" / "lane_x"
    (tree / "src").mkdir(parents=True)
    (tree / ".git").write_text("gitdir: gone\n")
    trash = tree.with_name(".orca-trash-0f5a3c1e-8d2b-4e6f-9a7c-1b3d5e7f9a0c")
    gitdir, identity = tmp_path / "gone", orcatree._identity(tree)
    launch = {"worktree": str(tree), "resolved": str(tree), "gitdir": str(gitdir), "identity": identity}
    lanerecord.write_record(tmp_path, "lane_x", {"backend": "orca", **launch})
    remove, restored = orcatree.remove_worktree, orcatree.restored
    moves = ["aside", "back"] if move == "back once steward found none" else ["aside"]  # Orca's, in order

    def deleting(launch):
        if moves[:1] == ["aside"]:  # as steward's deletion first looks at the path
            moves.pop(0)
            tree.rename(trash)
            if moves:  # steward's deletion took the `.git` in the tree Orca had just moved
                (trash / ".git").unlink()
        return remove(launch)

    def looking(*args):
        if moves[:1] == ["back"]:  # Orca's look after its move failed
            moves.pop(0)
            trash.rename(tree)
        return restored(*args)

    monkeypatch.setattr(orcatree, "remove_worktree", deleting)
    monkeypatch.setattr(orcatree, "restored", looking)
    assert OrcaBackend(tmp_path, {}).remove("lane_x", tmp_path, launch) == []
    assert not moves and not list(tree.parent.iterdir())


@pytest.mark.parametrize("aside", ["another tree's", "its own, restored", "deleted as steward moves it"])
def test_a_retire_moves_back_only_the_lanes_own_tree_from_where_orca_moved_it(tmp_path, monkeypatch, aside):
    # orca-ide 1.4.305 names every tree it moves aside to delete alike, so `local/worktrees` may hold another
    # tree's `.orca-trash-<uuid>` (#574 found the files of one there). Steward moves back only the directory
    # its start recorded for the lane, under either of Orca's names, and takes one Orca's deletion finished
    # as steward moves it as gone.
    foreign, tree = tmp_path / ".orca-trash-0f5a3c1e-8d2b-4e6f-9a7c-1b3d5e7f9a0c", tmp_path / "lane_x"
    (foreign / "keep").mkdir(parents=True)
    tree.mkdir()
    launches = {"lane_x": {"worktree": str(tree), "identity": orcatree._identity(tree)}}
    if aside == "another tree's":
        tree.rmdir()
    else:
        tree.rename(tree.with_name("lane_x-orca-restored-3b8e1f2a-6c4d-4a9e-8f1b-2d3c4e5f6a7b"))
    with monkeypatch.context() as patched:
        if aside == "deleted as steward moves it":
            rename = os.rename
            patched.setattr(os, "rename", lambda found, to: (shutil.rmtree(found), rename(found, to)))
        assert orcatree.restored(tree, "lane_x", launches) is None
    assert (foreign / "keep").is_dir() and tree.exists() == (aside == "its own, restored")


@pytest.mark.parametrize("other", ["unretired", "retired"])
def test_a_retire_leaves_a_tree_orca_moved_aside_when_another_lanes_record_names_it_too(tmp_path, other):
    # A filesystem may give a gone tree's freed inode to another lane's tree, which Orca then moves aside to
    # `.orca-trash-<uuid>`, a name of no lane: so two lanes' records name it. A retire takes it only when no
    # other unretired lane's record does, as doctor counts it its lane's; else it leaves it there and says
    # why (#696). A retired lane's tree is gone, so its record names no tree.
    worktrees = tmp_path / "local" / "worktrees"
    tree, theirs = worktrees / "lane_01X", worktrees / "lane_01O"
    (theirs / "work").mkdir(parents=True)
    launch = {"backend": "orca", "worktree": str(tree), "identity": orcatree._identity(theirs)}
    lanerecord.write_record(tmp_path, "lane_01X", launch)
    retired = other == "retired"
    lanerecord.write_record(tmp_path, "lane_01O", {**launch, "worktree": str(theirs), "retired": retired})
    trash = theirs.rename(worktrees / ".orca-trash-0f5a3c1e-8d2b-4e6f-9a7c-1b3d5e7f9a0c")
    left = OrcaBackend(tmp_path, {}).remove("lane_01X", tmp_path, launch)
    if other == "retired":
        assert left == [] and not trash.exists() and not tree.exists()
    else:
        (refused,) = left
        assert "lane_01O" in "".join(refused) and f"It is at: {trash}" in "".join(refused), refused
        assert (trash / "work").is_dir() and not tree.exists()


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
