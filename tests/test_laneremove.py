"""A retire's removal of a lane's tree (`laneremove.remove`): nothing deleted through a link swapped in after
its check, another tree and the commit only it holds left, no registration left where git records the tree
elsewhere, a disk mounted in what it deletes left whole and named, a file in place of the tree or its git
directory removed, and what a lane made that Python 3.11 raises on, or a tree git keeps locked."""

import contextlib
import errno
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import plainfixtures
import pytest
from faketools import ORCA_FAKES
from gitfixtures import FOUND
from helpers import CHECKOUT, TIMEOUT, steward
from lanefixtures import git, kept
from plainfixtures import AS_STEP, worktree_of
from systemfixtures import needs, write_script

from steward import agenttmp, cli, doctorlanes, filesystem, lanerecord, laneremove, lanes, linkcheck

# The fixtures of the plain lane tests
lab = plainfixtures.lab


@pytest.mark.parametrize(
    ("place", "when"),
    [
        ("tree", "deleting"),
        ("local/worktrees", "deleting"),
        (".git/worktrees", "deleting"),
        (".git/worktrees", "checked"),
    ],
)
def test_a_removal_deletes_nothing_through_a_link_swapped_in_after_its_check(
    lab, monkeypatch, capsys, place, when
):
    # A process the lane left may swap the tree, or a directory above it or its git directory, for a link
    # once the retire's check (`followed`) found none: the removal looks for one before it deletes anything,
    # so both the tree and its git directory stay. One swapped in after that too: the removal, steward's
    # own, opens each directory in the one above it from / down, so it deletes nothing through the link,
    # where `git worktree remove` deleted what the link leads to, though on the git directory's side the
    # tree is gone. Either way the retire refuses in one line, naming the link and its remedy. What the link
    # leads to, a copy whose `.git` and `gitdir` still name each other, as git checks before it deletes, is
    # untouched, byte for byte (#214).
    lane = lab.worked("--kind", "author")
    launch = lanerecord.owned(lab.root, lane)
    tree, gitdir = Path(launch["worktree"]), Path(launch["gitdir"])
    at = {"tree": tree, "local/worktrees": tree.parent, ".git/worktrees": gitdir.parent}[place]
    other, check, delete, held = lab.tmp / "other", linkcheck.followed, filesystem.delete, {}

    def swap():
        shutil.copytree(at, other, symlinks=True)
        shutil.rmtree(at)
        at.symlink_to(other)
        held.update({path: path.read_bytes() for path in other.rglob("*") if path.is_file()})

    def checked(record, *args, **kwargs):
        cause = check(record, *args, **kwargs)
        if kwargs.get(
            "registrations"
        ):  # the retire's check, the last before the removal (`laneremove.remove`)
            swap()
        return cause

    def deleting(path):
        if not held:  # the removal's first deletion, once its own look found no link
            swap()
        delete(path)

    monkeypatch.setattr(
        *((linkcheck, "followed", checked) if when == "checked" else (filesystem, "delete", deleting))
    )
    monkeypatch.chdir(lab.root)
    code = cli.main(["lane", "retire", lane])
    assert held and {path: path.read_bytes() for path in other.rglob("*") if path.is_file()} == held
    assert gitdir.is_dir() and (tree / ".git").exists() == (place != ".git/worktrees" or when == "checked")
    (refused,) = capsys.readouterr().err.splitlines()
    assert f"{at} is a link{FOUND}; clear that, then retire the lane" in refused
    assert code == 1 and lab.status(lane) == "stopped"


def test_a_retire_deletes_nothing_on_a_disk_mounted_in_the_tree_or_the_lanes_folder_and_ends_once_it_is_gone(
    either_lab, monkeypatch, capsys
):
    # A mount a lane made in its tree or its own folder may outlive its agent. The retire deletes nothing of
    # the lane meanwhile, takes nothing on it for the lane's work, names it, and retires the lane once it is
    # unmounted. Orca, whose git would delete what is on it, is not asked to remove the tree (#842). So does a
    # network mount over the tree, its git directory or the folder whose program ended with the lane: every
    # look at it fails, on Python 3.11 raised by `Path.exists` and `Path.is_dir` too, as here on each Python.
    lab = either_lab
    lane = lab.worked("--kind", "author")
    worktree, own = Path(worktree_of(lab, lane)), agenttmp.own_tmp(lab.root, lane)
    gitdir = Path(lanerecord.owned(lab.root, lane)["gitdir"])
    monkeypatch.chdir(lab.root)

    def failing(look, dead):
        def looked(path, *args, **kwargs):
            if str(path) == str(dead) or str(path).startswith(f"{dead}/"):
                raise OSError(errno.ENOTCONN, os.strerror(errno.ENOTCONN), str(path))
            return look(path, *args, **kwargs)

        return looked

    for disk in (worktree / "disk", own / "disk", worktree, gitdir, own):
        held = str(disk), OSError(filesystem.MOUNTED)
        with monkeypatch.context() as patched:  # as a real mount needs root
            patched.setattr(
                filesystem, "mounted", lambda top, held=held: held[0].startswith(str(top)) and held
            )
            keeps = kept(lab.root, lane, tree=disk != worktree)
            if disk.exists():
                for looks, name in ((os, "stat"), (os, "lstat"), (Path, "exists"), (Path, "is_dir")):
                    patched.setattr(looks, name, failing(getattr(looks, name), disk))
                keeps = keeps.partition(", its folder ")[0] if disk == own else keeps
            else:
                disk.mkdir()
                (disk / "file").write_text("kept\n")
            assert cli.main(["lane", "retire", lane]) == 1
            why = (
                f"the worktree {worktree}: steward deletes nothing of the lane ({filesystem.MOUNTED}); clear "
                f"that, then retire the lane. The first entry left: {disk}"
            )
            assert capsys.readouterr().err.endswith(f"{keeps}: {why}\n")
            stopped = lanes.history(lab.root, lane)[-1]
            assert (stopped["kind"], lanes.event_data(stopped)["reason"]) == ("lane.stopped", why)
            # Nor does the removal alone, as a refused start makes it with no check of a retire's before
            launch, backend = lanerecord.owned(lab.root, lane), SimpleNamespace(environ=os.environ)
            (left,) = laneremove.remove(lab.root, lane, backend, launch, None)
            assert filesystem.MOUNTED in "".join(left)
        assert (worktree / ".git").exists() and gitdir.is_dir() and own.is_dir()
        if disk.name == "disk":
            shutil.rmtree(disk)
    assert cli.main(["lane", "retire", lane]) == 0
    assert lab.status(lane) == "retired" and not own.exists()


@pytest.mark.parametrize("whose", ["another lane's", "the owner's"])
def test_a_retire_leaves_another_tree_whose_directory_is_gone_and_the_commit_only_it_holds(either_lab, whose):
    # Another lane's directory, or that of a tree the owner added, is gone (deleted by hand, or a crash), and
    # its detached HEAD alone holds a commit. Retiring a lane removes only that lane's tree: git still lists
    # the other, its git directory and commit there, and the other lane's own retire refuses, naming it
    # (#118, #112). Were steward's removal to take the tree before Orca's, Orca's would prune the repo.
    lab = either_lab
    if whose == "the owner's":
        tree = lab.tmp / "owners"
        git("worktree", "add", "--quiet", "--detach", str(tree), cwd=lab.source)
        git("commit", "--quiet", "--allow-empty", "-m", "only here", cwd=tree)
    else:
        only = 'git checkout --quiet --detach && git commit --quiet --allow-empty -m "only here"'
        other = lab.worked("--kind", "author", did=only)
        tree = Path(worktree_of(lab, other))
    gitdir = Path(git("rev-parse", "--absolute-git-dir", cwd=tree))
    commit = git("rev-parse", "HEAD", cwd=tree)
    shutil.rmtree(tree)
    lane = lab.worked("--kind", "author")

    assert steward("lane", "retire", lane, cwd=lab.root).returncode == 0
    assert not os.path.exists(worktree_of(lab, lane))
    assert (gitdir / "HEAD").read_text().strip() == commit
    assert f"worktree {tree}\n" in git("worktree", "list", "--porcelain", cwd=lab.source)
    if whose == "another lane's":
        kept = steward("lane", "retire", other, cwd=lab.root)
        assert kept.returncode == 1 and f"1 commits not pushed, at HEAD {commit}" in kept.stderr, kept.stderr


@pytest.mark.parametrize(
    "where", ["moved, the copy gone", "nowhere, its record empty", "the owner's tree", "undeletable"]
)
def test_a_retired_tree_git_records_elsewhere_leaves_no_registration_or_is_named(either_lab, where):
    # The lane moved its tree (`git worktree move`) and the copy is gone since, or emptied where git records
    # it, which git counts as none, or rewrote it to the path of a tree the owner added: git no longer lists
    # it at the launch path. A retire that succeeds leaves no registration of the lane's git directory, and
    # one that git records at a tree that is there, another's, stays and is named, that tree untouched (#118),
    # as is one steward cannot delete. The path the lane wrote, which may read as a step, comes only after
    # steward's whole step, behind its marker (#318).
    lab = either_lab
    if where == "undeletable" and os.geteuid() == 0:
        pytest.skip("root deletes a file in a mode-500 directory")
    lane = lab.worked("--kind", "author")
    worktree, gitdir = Path(worktree_of(lab, lane)), Path(lanerecord.owned(lab.root, lane)["gitdir"])
    if where in ("moved, the copy gone", "undeletable"):
        elsewhere = lab.tmp / "moved"
        git("worktree", "move", str(worktree), str(elsewhere), cwd=lab.source)
        shutil.rmtree(elsewhere)
        if where == "undeletable":  # in its own refs, where an empty directory holds no work
            (gitdir / "refs" / "kept" / "empty").mkdir(parents=True)
            (gitdir / "refs" / "kept").chmod(0o500)
    elif where == "nowhere, its record empty":
        (gitdir / "gitdir").write_text("\n")
    else:
        elsewhere = lab.tmp / AS_STEP
        git("worktree", "add", "--quiet", "--detach", str(elsewhere), cwd=lab.source)
        (gitdir / "gitdir").write_text(f"{elsewhere}/.git\n")

    try:
        retired = steward("lane", "retire", lane, cwd=lab.root)
    finally:
        if where == "undeletable":
            (gitdir / "refs" / "kept").chmod(0o700)
    assert not worktree.exists()
    if where in ("moved, the copy gone", "nowhere, its record empty"):
        assert retired.returncode == 0 and not gitdir.exists(), retired.stderr  # the registration
    else:
        # One the removal left its HEAD and `gitdir` in steward counts as the tree's still, and git lists it
        gone, why = (
            ("its git link gone", "its git directory could not be deleted; make what is left deletable")
            if where == "undeletable"
            else (
                "its directory gone, git still lists it",
                "git records it at another tree that is there; clear that",
            )
        )
        gone = f"the worktree {worktree}, {gone}: "
        why += ", then retire the lane" + (
            "\n" if where == "undeletable" else f". The directory: {elsewhere}\n"
        )
        assert retired.returncode == 1 and gone + why in retired.stderr and gitdir.is_dir(), retired.stderr
        assert retired.stderr.count(AS_STEP) == (where == "the owner's tree"), retired.stderr
        # The retire found it clean and took it, so doctor names no work lost with it
        assert doctorlanes.missing_worktrees({lane: lanerecord.owned(lab.root, lane)}) == []
    if where == "the owner's tree":
        assert git("status", "--porcelain", cwd=elsewhere) == ""


@pytest.mark.skipif(os.geteuid() == 0, reason="root deletes in a read-only directory")
# On Orca, whose removal goes by what git still records, one row for each of what a first retire kept
@pytest.mark.parametrize(
    ("either_lab", "kept", "left"),
    [
        *(
            ("plain", "the tree", f"{what} at the {where}")
            for where in ("tree", "git directory")
            for what in ("a file", "a FIFO")
        ),
        ("plain", "the git directory", "a file at the tree"),
        *(
            (backend, *row)
            for backend in ("plain", "orca")
            for row in (("the git directory", "nothing"), ("both", "nothing"))
        ),
        ("orca", "the tree", "a file at the tree"),
        ("plain", "the tree and all its git directory", "nothing"),
    ],
    indirect=["either_lab"],
)
def test_a_file_left_in_place_of_a_trees_directory_or_its_git_directory_goes_with_its_retire(
    either_lab, kept, left
):
    # A retire that a read-only build directory stopped took the tree's git link, or, a build in the git
    # directory stopping it, of that git directory its HEAD or `gitdir`; meanwhile a process the lane left,
    # running as the user, may put a file or a FIFO at the tree's path or its git directory's. Once
    # the owner follows the remedy, the next retire deletes what is left, that file too, at the path the lane
    # owns: no permission change would make it deletable (#275). A link found there is never followed but
    # refused and named (#214). A read-only git directory keeps its HEAD, by which the next retire looks at
    # the tree: the tracked files the removal took, `.gitignore` too, are no change of the lane's (#864).
    lab = either_lab
    lab.ignore("cache/")
    # In the git directory, in its own refs, where empty directories hold no work.
    own, whole = '"$(git rev-parse --absolute-git-dir)"', kept.endswith("all its git directory")
    build = "cache" if kept.startswith("the tree") else f"{own}/refs/cache"
    top = " ." if kept == "both" else ""  # the tree's own top too, which keeps its `.git`
    if whole:
        build, top = "cache", f" && touch cache/module/out && chmod 555 cache/module {own}"
    lane = lab.worked("--kind", "author", did=f"mkdir -p {build}/module && chmod 555 {build}{top}")
    launch = lanerecord.owned(lab.root, lane)
    worktree, gitdir = Path(launch["worktree"]), Path(launch["gitdir"])
    readonly = [
        worktree / "cache" if kept.startswith("the tree") else gitdir / "refs" / "cache",
        *([worktree / "cache" / "module", gitdir] if whole else [worktree] if top else []),
    ]
    try:
        stopped = steward("lane", "retire", lane, cwd=lab.root)
        again = steward("lane", "retire", lane, cwd=lab.root)  # before the remedy, as an owner may
    finally:
        for directory in readonly:
            directory.chmod(0o755)  # the remedy
    for refused in (stopped, again):
        assert refused.returncode == 1 and "make what is left deletable" in refused.stderr, refused.stderr
    if left != "nothing":
        what, _, where = left.partition(" at the ")
        path = worktree if where == "tree" else gitdir
        if path.is_dir():
            shutil.rmtree(path)
        path.parent.mkdir(exist_ok=True)  # git deletes `worktrees` with the last tree's git directory
        if what == "a file":
            path.write_text("left\n")
        else:
            os.mkfifo(path)

    retired = steward("lane", "retire", lane, cwd=lab.root)
    assert retired.returncode == 0, retired.stderr
    assert not os.path.lexists(worktree) and not os.path.lexists(gitdir)


@pytest.mark.parametrize("now", ["naming another", "a link to its own"])
def test_a_retired_tree_whose_git_link_the_lane_redirected_is_no_longer_listed(either_lab, now):
    # Git refuses to remove a tree whose `.git` points elsewhere, and Orca one whose `.git` is a link too, at
    # every retry. Steward removes the tree and its registration itself, or has Orca do it once it put the
    # tree's own `.git` back (#841), so no list of git's (nor Orca's, which reads it) shows a retired lane's.
    lab = either_lab
    lane = lab.worked("--kind", "author")
    worktree = worktree_of(lab, lane)
    link = Path(worktree, ".git")
    gitdir = link.read_text().strip().removeprefix("gitdir: ")
    link.unlink()
    if now == "naming another":
        link.write_text("gitdir: /nowhere\n")
    else:
        link.symlink_to(gitdir)

    retired = steward("lane", "retire", lane, cwd=lab.root)
    assert retired.returncode == 0, retired.stderr
    assert not os.path.exists(worktree)
    assert worktree not in git("worktree", "list", "--porcelain", cwd=lab.source)


@pytest.mark.parametrize("what", ["a chain past the recursion limit", "a recorded path too long to look up"])
def test_a_retire_removes_what_a_lane_made_that_python_311_raises_on(lab, what):
    # On Python 3.11 `shutil.rmtree` recurses per level and `Path.exists` raises on a name too long, so a
    # chain of directories a lane made in its tree and its git directory, or the path it wrote where git
    # records its tree, made every retire die (#196): steward's removal, which git's refusal leaves it,
    # deletes both, under an open-file limit far below the chain's depth (#189 too, whose check reads it).
    if what == "a chain past the recursion limit":
        needs("paths past 1024 bytes")
    lane = lab.worked("--kind", "author")
    launch = lanerecord.owned(lab.root, lane)
    worktree, gitdir = Path(launch["worktree"]), Path(launch["gitdir"])
    Path(worktree, ".git").write_text("gitdir: /nowhere\n")
    deepest = {}
    try:
        if what == "a chain past the recursion limit":  # in its own refs: git sees none in the tree (#310)
            refs = gitdir / "refs"  # which an older git (2.43) does not make with the tree
            refs.mkdir(exist_ok=True)
            deepest[refs] = refs
            for _ in range(sys.getrecursionlimit() + 100):  # one level at a time: `makedirs` recurses too
                deepest[refs] /= "a"
                deepest[refs].mkdir()
        else:
            (gitdir / "gitdir").write_text("a" * 300 + "\n")

        few_files = ["sh", "-c", 'ulimit -n 256 && exec "$0" "$@"', CHECKOUT / "bin" / "steward"]
        retire = [*few_files, "lane", "retire", lane]
        retired = subprocess.run(retire, cwd=lab.root, capture_output=True, text=True, timeout=TIMEOUT)
        assert retired.returncode == 0 and not worktree.exists() and not gitdir.exists(), retired.stderr
    finally:  # bottom up, as pytest's own cleanup recurses on 3.11
        for top, at in deepest.items():
            while at != top:
                with contextlib.suppress(FileNotFoundError):
                    at.rmdir()
                at = at.parent


@pytest.mark.parametrize(
    ("either_lab", "directory"),
    [
        *((backend, directory) for backend in ("plain", "orca") for directory in ("there", "gone")),
        ("orca", "locked, a file gone, as Orca removes it"),
        ("orca", "locked, a file and its `.git` gone, as Orca refuses to"),
    ],
    indirect=["either_lab"],
)
def test_a_tree_git_keeps_locked_is_named_and_retires_once_unlocked(
    either_lab, monkeypatch, fake_bin, directory
):
    # Git refuses to remove a locked tree, as Orca does, and so does steward: the retire keeps all of it, the
    # lock, its git directory and HEAD, and names the lock, which once the owner lifts it, the retire removes.
    # So too when the lock comes, and a file goes, only once Orca was asked to remove the tree (#846). When
    # its `.git` went too as Orca refused, that file is the removal's, and Orca, asked again, drops it (#864).
    lab = either_lab
    lane = lab.worked("--kind", "author")
    launch = lanerecord.owned(lab.root, lane)
    worktree, gitdir = Path(launch["worktree"]), Path(launch["gitdir"])
    late, tracked = directory.startswith("locked"), worktree / "README"
    if late:
        git("checkout", "--quiet", "--detach", cwd=worktree)  # as the retire does before it asks Orca
        lost = "`.git`" in directory
        took = f"'{tracked}'" + (f" '{worktree / '.git'}'" if lost else "")
        locks = f"git -C '{lab.source}' worktree lock '{worktree}'; rm {took}"
        asked = f'case "$*" in *"worktree rm"*) {locks};; esac'
        write_script(fake_bin / "orca-ide", f"{asked}\n{ORCA_FAKES['stateful']}")
        if lost:
            with monkeypatch.context() as patched:
                patched.setenv("FAKE_ORCA_FAILS", "worktree rm")
                assert steward("lane", "retire", lane, cwd=lab.root).returncode == 1
    else:
        git("worktree", "lock", str(worktree), cwd=lab.source)
    head = (gitdir / "HEAD").read_text()
    if directory == "gone":
        shutil.rmtree(worktree)

    kept = steward("lane", "retire", lane, cwd=lab.root)
    locked = f"git keeps it locked ({gitdir / 'locked'}); clear that, then retire the lane\n"
    assert kept.returncode == 1 and locked in kept.stderr, kept.stderr
    assert (gitdir / "HEAD").read_text() == head and worktree.exists() == (directory != "gone")
    git("worktree", "unlock", str(worktree), cwd=lab.source)
    if late:
        if not lost:
            assert not tracked.exists()
            git("checkout", "--", tracked.name, cwd=worktree)  # missing, it counts as the lane's work
        write_script(fake_bin / "orca-ide", ORCA_FAKES["stateful"])
    retired = steward("lane", "retire", lane, cwd=lab.root)
    assert retired.returncode == 0 and not gitdir.exists() and not worktree.exists(), retired.stderr
    if late:
        assert str(worktree) not in json.loads((lab.orca / "state.json").read_text())["worktrees"]
