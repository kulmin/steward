"""The deletion of a tree and its walk (`filesystem.delete`, `filesystem.directories`): nothing deleted
through a link or on a disk mounted in it, a tree below a directory the user may only search, all of it
however deep, past a directory steward cannot search, and no climb out through a directory moved meanwhile."""

import contextlib
import errno
import os
import stat
import subprocess
from pathlib import Path

import pytest
from gitfixtures import HIDDEN
from systemfixtures import disk_at

from steward import filesystem, linkcheck


def test_a_trees_removal_deletes_nothing_through_a_link(tmp_path):
    # A lane's tree may hold a link out of it, or a process that outlived its stop may put one where the tree
    # was: the removal deletes that link alone, or nothing, never what it leads to (#176).
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "file").write_text("kept\n")
    tree = tmp_path / "tree"
    (tree / "sub").mkdir(parents=True)
    (tree / "sub" / "out").symlink_to(outside)
    assert filesystem.delete(tree) is None and not os.path.lexists(tree)
    for target in (outside, outside / "file"):  # a link at the top is named as one, for every caller
        tree.unlink(missing_ok=True)
        tree.symlink_to(target)
        path, error = filesystem.delete(tree)
        assert (path, error.errno) == (str(tree), errno.ELOOP)
        assert tree.is_symlink() and (outside / "file").read_text() == "kept\n"
    tree.unlink()
    tree.write_text("a file a lane left in its place\n")
    assert filesystem.delete(tree) is None and not os.path.lexists(tree)


@pytest.mark.parametrize("mode", [0o500, 0o000], ids=["500", "000"])
@pytest.mark.parametrize("at", ["disk", "."], ids=["in the tree", "at the tree"])
def test_a_trees_removal_enters_no_other_file_system_and_names_it_as_what_is_left(tmp_path, at, mode):
    # A lane may mount a remote or another disk in its folder or tree, or over it, and the mount may outlive
    # its agent: the removal deletes all beside it, and of the disk nothing, not even its mode (#842).
    tree = Path(os.path.realpath(tmp_path)) / "tree"
    disk = tree / at
    (disk / "sub").mkdir(parents=True)
    (disk / "sub" / "file").write_text("kept\n")
    beside = [] if at == "." else [tree / "a", tree / "z"]
    for each in beside:
        each.mkdir()
        (each / "file").write_text("x\n")
    disk.chmod(mode)
    try:
        with disk_at(disk):
            path, error = filesystem.delete(tree, restore=True)
        assert (path, error.strerror) == (str(disk), filesystem.MOUNTED)
        assert stat.S_IMODE(disk.stat().st_mode) == mode and not any(map(os.path.lexists, beside))
    finally:
        disk.chmod(0o700)
    assert (disk / "sub" / "file").read_text() == "kept\n"
    assert filesystem.delete(tree) is None and not os.path.lexists(tree)  # once it is unmounted


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any directory")
def test_a_trees_removal_deletes_it_below_a_directory_the_user_may_search_but_not_read(tmp_path):
    # The project may lie below a directory its user may search but not read, as a shared `/srv` or a `/home`
    # of mode 0711: the removal opens those above the tree's parent only to search, so it deletes the tree
    # there, as `git worktree remove` did.
    real = Path(os.path.realpath(tmp_path))
    tree = real / "shared" / "project" / "tree"
    (tree / "sub").mkdir(parents=True)
    (tree / "sub" / "file").write_text("x\n")
    (real / "shared").chmod(0o311)
    try:
        filesystem.delete(tree)
    finally:
        (real / "shared").chmod(0o700)
    assert not os.path.lexists(tree)


@pytest.mark.parametrize("shape", ["a deep branch beside shallow ones", "a 2,100-level chain"])
def test_a_trees_removal_deletes_all_of_it_however_deep(tmp_path, shape):
    # A lane may nest directories in its tree deeper than any bound of the link check (#197): the removal
    # deletes all of it, as `shutil.rmtree` does, the deep path and all beside it.
    tree = tmp_path / "tree"
    tree.mkdir()
    beside = shape == "a deep branch beside shallow ones"
    name, levels = ("a" * 10, 410) if beside else ("a", 2100)
    for sibling in "bcdefgh" if beside else "":
        (tree / sibling / "src").mkdir(parents=True)
        (tree / sibling / "src" / "f.py").write_text("x\n")
    fd = os.open(tree, os.O_RDONLY)
    try:
        for _ in range(levels):  # one level at a time: the path grows longer than any lookup by name takes
            os.mkdir(name, dir_fd=fd)
            fd, above = os.open(name, os.O_RDONLY, dir_fd=fd), fd
            os.close(above)
    finally:
        os.close(fd)
    try:
        filesystem.delete(tree)
        assert not os.path.lexists(tree)
    finally:  # `rm` walks as deep as a lane makes a chain
        subprocess.run(["rm", "-rf", str(tree)], check=True)


@pytest.mark.skipif(os.geteuid() == 0, reason="root searches and reads any directory")
@pytest.mark.parametrize("mode", [0o644, 0o000], ids=["644", "000"])
def test_a_directory_steward_cannot_search_stops_neither_the_link_check_nor_the_removal(tmp_path, mode):
    # A lane may take the search bit off a directory in its git directory or tree (`chmod -R 644`), or every
    # bit: git can no more look in it than steward, so the link check reads past it, finding no link, and the
    # removal deletes all around it, as `shutil.rmtree` did, and it too when empty, which that left at 000.
    real = Path(os.path.realpath(tmp_path))
    gitdir, tree = real / "gitdir", real / "tree"
    for each in ["gitdir/logs", "gitdir/refs/heads", "gitdir/x/sub", "tree/a/deep", "tree/x", "tree/z/deep"]:
        (real / each).mkdir(parents=True)
    for each in (gitdir / "x/f", tree / "a/f"):
        each.write_text("x\n")
    (gitdir / "x").chmod(mode)
    (tree / "x").chmod(mode)
    try:
        assert (
            linkcheck.followed({"worktree": str(real), "resolved": str(real), "gitdir": str(gitdir)}) is None
        )
        filesystem.delete(tree)
        assert not os.path.lexists(tree)
    finally:
        for each in (gitdir / "x", tree / "x"):
            with contextlib.suppress(FileNotFoundError):
                each.chmod(0o700)


@pytest.mark.parametrize("by", ["the removal", "the link check"])
def test_a_tree_walk_never_climbs_out_through_a_directory_moved_meanwhile(tmp_path, monkeypatch, by):
    # The walk holds few descriptors, so it climbs out of some directories through their `..` (here `a`'s); a
    # process that outlived the lane's stop may move the directory it is in out of the tree meanwhile: the
    # walk climbs only into the directory it came down from, so the removal deletes nothing by name from where
    # steward runs, and the link check names the directory that moved (#176).
    tree, outside = Path(os.path.realpath(tmp_path)) / "tree", tmp_path / "outside"
    (tree / "a" / "b").mkdir(parents=True)
    outside.mkdir()
    for each in (tree, outside):
        (each / "file").write_text("kept\n")
    monkeypatch.chdir(outside)
    walk = filesystem.directories

    def moving(top, *bound, **at):
        for step in walk(top, *bound, **at):
            yield step
            if Path(step[0]()).parts[-3:] == ("tree", "a", "b"):  # relative, from the removal's descriptor
                (tree / "a").rename(outside / "a")

    monkeypatch.setattr(filesystem, "directories", moving)
    if by == "the removal":
        filesystem.delete(tree)
        assert (outside / "file").read_text() == "kept\n" and (outside / "a").is_dir()
    else:
        assert linkcheck.followed({"worktree": str(tree), "resolved": str(tree), "gitdir": str(tree)}) == (
            str(tree),
            " holds a directory that changed as steward read it",
            HIDDEN,
            ". The directory: ",
            str(tree / "a"),
        )
