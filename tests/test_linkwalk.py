"""The link check's walk (`linkcheck.walked`): one line of refusal whatever its body raises, the
owner's bits for a bit alone, a git directory nested past the recursion limit or past the walk's bound,
and the path of a directory it cannot open or that a filesystem calls stale."""

import errno
import os
import subprocess
import sys
from pathlib import Path

import plainfixtures
import pytest
from gitfixtures import FOUND, HIDDEN, RESTORE
from helpers import steward
from plainfixtures import AS_STEP
from systemfixtures import needs

from steward import dispatch, lanerecord, linkcheck, refusals

# The fixtures of the plain lane tests
lab = plainfixtures.lab


class Injected(Exception):
    """Any exception a link check's body may raise, from any helper."""


@pytest.mark.parametrize("raised", [Injected, KeyboardInterrupt, SystemExit])
@pytest.mark.parametrize("check, helper", [("planted", "real_common"), ("followed", "resolved")])
def test_a_link_check_refuses_in_one_line_whatever_it_raises(tmp_path, monkeypatch, check, helper, raised):
    # `planted` and `followed`, before every git of steward's in a lane's repository and its tree, never
    # raise on any input and any Python (#187): whatever their body raises is their one line of refusal, the
    # exception's class and message as what steward did not write, so a start, retire, resume or watcher
    # names it and never dies in a traceback; Ctrl-C and an exit still stop steward.
    source = tmp_path / "src" / "app"
    (source / ".git").mkdir(parents=True)
    (tmp_path / "local" / "git" / "app").mkdir(parents=True)

    def fail(*_):
        raise raised("injected")

    monkeypatch.setattr(linkcheck if check == "planted" else dispatch, helper, fail)
    run = (
        (lambda: linkcheck.planted(source))
        if check == "planted"
        else (lambda: linkcheck.followed({"worktree": str(tmp_path / "local" / "worktrees" / "lane")}))
    )
    if raised is not Injected:
        with pytest.raises(raised):
            run()
        return
    said, marker, why = run()
    assert said == (
        f"steward cannot tell whether a link is in {source}'s git, so it touches nothing through one"
        if check == "planted"
        else "steward cannot tell whether the tree leads through a link, so it touches nothing through one"
    )
    assert marker == ". The error: " and why == "Injected: injected" and isinstance(why, refusals.Written)


@pytest.mark.parametrize("code", [errno.EACCES, errno.EPERM], ids=["permission", "macOS privacy"])
def test_a_directory_the_link_check_cannot_list_gives_the_owners_bits_for_a_bit_alone(
    tmp_path, monkeypatch, code
):
    # A directory in a git directory that steward can search but not list may hide a link
    # (`linkcheck.walked`): its refusal gives the owner's bits back as its step only when a permission bit
    # refused the listing. No bit of the owner's clears the EPERM of macOS privacy controls, faked here, so it
    # gets no step (#440).
    gitdir = tmp_path / "gitdir"
    (gitdir / "refs").mkdir(parents=True)
    opened = os.open

    def refused(name, flags, *args, **kwargs):
        if name == "refs":
            raise OSError(code, os.strerror(code), name)  # PermissionError for EACCES and EPERM
        return opened(name, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", refused)
    told = "".join(linkcheck.walked(str(gitdir)))
    cause = f"{gitdir} or a directory in it cannot be listed ({os.strerror(code)}){HIDDEN}"
    step = f"; make {gitdir}{RESTORE}" if code == errno.EACCES else ""
    assert told == f"{cause}{step}. The directory: {gitdir / 'refs'}"


def test_the_link_check_reads_a_git_directory_nested_past_the_recursion_limit(tmp_path):
    # A lane may nest directories in its git directory deeper than Python's recursion limit, which a walk
    # that recurses per level (`os.walk` on 3.11) raises on, out of every retire, resume and watch tick
    # (#183): the check reads to the bottom, finding no link there, then the one a lane put there.
    needs("paths past 1024 bytes")
    real = Path(os.path.realpath(tmp_path))
    worktree, gitdir = real / "local/worktrees/lane_deep", real / "gitdir"
    worktree.mkdir(parents=True)
    deepest = gitdir
    gitdir.mkdir()
    try:
        for _ in range(sys.getrecursionlimit() + 100):  # one level at a time: `makedirs` recurses too
            deepest /= "a"
            deepest.mkdir()
        launch = {"worktree": str(worktree), "resolved": str(worktree), "gitdir": str(gitdir)}
        assert linkcheck.followed(launch) is None
        (deepest / "HEAD").symlink_to(tmp_path)
        assert linkcheck.followed(launch) == (
            str(gitdir),
            f" holds a link{FOUND}",
            ". The link: ",
            str(deepest / "HEAD"),
        )
    finally:  # bottom up, as pytest's own cleanup recurses on 3.11
        (deepest / "HEAD").unlink(missing_ok=True)
        while deepest != gitdir:
            deepest.rmdir()
            deepest = deepest.parent


@pytest.mark.parametrize(("past", "by"), [("entries", "retire"), ("depth", "resume")])
def test_a_retire_or_resume_refuses_in_one_line_a_git_directory_past_the_walks_bound(lab, past, by):
    # A lane may fill its git directory with more entries, or a deeper chain, than any real one holds, which
    # the link check before every git of steward's there would read to its end, its memory growing with the
    # square of the depth (#197): it stops at its bound, and the retire or resume refuses in one line,
    # naming the bound, never a path of the lane's.
    lab.set_behaviour("steward lane done --outcome succeeded --body done")
    lane = lab.started("--kind", "author", "--pr", "7")
    lab.wait_kind(lane, "lane.exited")
    filled = Path(lanerecord.owned(lab.root, lane)["gitdir"]) / "filled"
    filled.mkdir()
    try:
        if past == "entries":
            for name in range(10_001):
                (filled / str(name)).touch()
        else:  # a path longer than any lookup by name takes, so made one level at a time
            fd = os.open(filled, os.O_RDONLY)
            for _ in range(2100):
                os.mkdir("a", dir_fd=fd)
                fd, above = os.open("a", os.O_RDONLY, dir_fd=fd), fd
                os.close(above)
            os.close(fd)
        if by == "retire":
            kept = steward("lane", "retire", lane, cwd=lab.root)
        else:
            kept = lab.start("--kind", "author", "--pr", "7", "--resume", lane)
    finally:  # `rm` walks as deep as a lane makes a chain
        subprocess.run(["rm", "-rf", str(filled)], check=True)
    bound = "more than 10,000 entries" if past == "entries" else "a path more than 4,096 characters below it"
    assert kept.returncode == 1 and kept.stderr.count("\n") == 1, kept.stderr
    # the retire's walk of every tree's registration names their directory, and the lane's behind its marker
    held, marked = (
        (filled.parent.parent, f". The directory: {filled.parent}\n")
        if by == "retire"
        else (filled.parent, "")
    )
    assert f"{held} holds {bound}, past which steward reads no further" in kept.stderr
    assert kept.stderr.endswith(marked), kept.stderr


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens any directory")
def test_the_link_check_resolves_no_path_per_directory_it_cannot_open(tmp_path, monkeypatch):
    # A lane may put thousands of directories nobody can open at the bottom of a deep chain in its git
    # directory, within both of the walk's bounds: the link check, before every git of steward's there and so
    # on every tick of the watcher, still finds the one among them git can search (mode 100), which may hide
    # a link (#183), and names it, but never looks one up by its path, nor joins it, a cost that grows with
    # the depth, which took seconds (#197). The git directory itself at mode 100 is named as well.
    real = Path(os.path.realpath(tmp_path))
    gitdir = real / "gitdir"
    levels, closed = 50, 50
    bottom = gitdir.joinpath(*["a"] * levels)
    bottom.mkdir(parents=True)
    for name in range(closed):
        (bottom / f"c{name}").mkdir(0o100 if name == closed // 2 else 0o000)
    launch = {"worktree": str(real), "resolved": str(real), "gitdir": str(gitdir)}
    join, names, below = os.path.join, [], []

    def by_name(call):
        def counted(path, *args, **kwargs):
            if kwargs.get("dir_fd") is None and str(path).startswith(f"{gitdir}{os.sep}"):
                below.append(path)
            return call(path, *args, **kwargs)

        return counted

    try:
        with monkeypatch.context() as patch:
            patch.setattr(os.path, "join", lambda *parts: names.append(len(parts)) or join(*parts))
            for name in ("access", "lstat", "open", "scandir", "stat"):
                patch.setattr(os, name, by_name(getattr(os, name)))
            cause = linkcheck.followed(launch)
    finally:
        for name in range(closed):
            (bottom / f"c{name}").chmod(0o700)
    assert cause and cause[-1] == str(bottom / f"c{closed // 2}") and "cannot be listed" in cause[1], cause
    assert below == [] and sum(names) < 2 * (levels + closed), (below[:3], sum(names))
    gitdir.chmod(0o100)
    try:
        cause = linkcheck.followed(launch)
    finally:
        gitdir.chmod(0o700)
    assert cause and cause[-1] == str(gitdir) and "cannot be listed" in cause[1], cause


@pytest.mark.parametrize("code", [errno.ESTALE, errno.EMFILE, errno.EACCES])
def test_the_link_check_names_the_path_of_a_directory_a_filesystem_calls_stale(tmp_path, monkeypatch, code):
    # A network filesystem (NFS, FUSE) may answer ESTALE as steward lists a directory removed on the server:
    # the link check names that directory's path, as for any it cannot read, never what the call was given;
    # steward's own limit (open files) stopping it is named as that, never as the lane's. A permission bit,
    # as a filesystem that reads an entry's type with `lstat` meets in a directory it cannot search, is
    # named with the owner's bits back as its remedy (#104).
    real = Path(os.path.realpath(tmp_path))
    (real / "gitdir" / AS_STEP).mkdir(parents=True)  # a name a lane chose, shown after steward's step (#311)
    sub, scandir = os.stat(real / "gitdir" / AS_STEP), os.scandir

    def stale(path):
        if isinstance(path, int) and os.path.samestat(os.fstat(path), sub):
            raise OSError(code, os.strerror(code), path)
        return scandir(path)

    monkeypatch.setattr(os, "scandir", stale)
    launch = {"worktree": str(real), "resolved": str(real), "gitdir": str(real / "gitdir")}
    at = str(real / "gitdir" / AS_STEP)
    gitdir = str(real / "gitdir")
    if code == errno.EMFILE:
        told = (gitdir, f" holds a directory steward could not read (Too many open files){HIDDEN}")
    elif code == errno.EACCES:
        cause = f" or a directory in it cannot be read (Permission denied){HIDDEN}"
        told = (gitdir, cause, "; make ", gitdir, RESTORE)
    else:
        told = (gitdir, f" or a directory in it cannot be read ({os.strerror(code)}){HIDDEN}")
    told += (". The directory: ", at)  # the name a lane chose, behind its marker (#318)
    assert linkcheck.followed(launch) == told
