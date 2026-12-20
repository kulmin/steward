"""What git cannot see of a lane's tree (`changes.changed`): a directory git cannot read or open, and
anything git warns of, refuses a retire or resume before any deletion, in git's words after steward's
whole step, until the owner clears it."""

import os
import shlex
import shutil
import subprocess
from pathlib import Path

import plainfixtures
import pytest
from gitfixtures import denied
from helpers import CHECKOUT, TIMEOUT, steward
from lanefixtures import git
from plainfixtures import AS_STEP, worktree_of

# The fixtures of the plain lane tests
lab = plainfixtures.lab


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads and searches any directory")
@pytest.mark.parametrize("command", ["retire", "resume"])
@pytest.mark.parametrize("mode", ["000", "300", "600"])
def test_a_directory_git_cannot_read_refuses_before_any_deletion_until_git_sees_its_work(lab, command, mode):
    # git status only warns of a directory in the tree it cannot read, exits 0 and lists nothing in it, so a
    # retire took a tree whose untracked file a lane hid there as clean and deleted it (#310). The retire or
    # resume refuses first, its step whole before the directory it names, and once the owner gives the bits
    # back, sees the work.
    sub = shlex.quote(AS_STEP)
    hide = f"mkdir -p {sub}/d && echo precious > {sub}/d/f && chmod {mode} {sub}"
    lab.set_behaviour(f"{hide} && steward lane done --outcome succeeded --body done")
    lane = lab.started("--kind", "author", "--pr", "7")
    lab.wait_kind(lane, "lane.exited")
    worktree = Path(worktree_of(lab, lane))
    resume = ("lane", "start", "--spec", "-", "--kind", "author", "--pr", "7", "--resume", lane)
    retry = ("lane", "retire", lane) if command == "retire" else resume
    try:
        kept = steward(*retry, cwd=lab.root, stdin="Do the thing.")
    finally:
        (worktree / AS_STEP).chmod(0o700)  # the remedy
    cause = f"{worktree} or a directory in it is not readable and searchable by you"
    unseen = f"git cannot read all of the worktree {worktree}, so it may hide work there: " + denied(
        cause, worktree, ", then retire or resume the lane again", worktree / AS_STEP
    )
    assert kept.returncode == 1 and kept.stderr.count("\n") == 1, kept.stderr
    assert kept.stderr.endswith(unseen), kept.stderr
    assert (worktree / ".git").is_file() and lab.kinds(lane)[-1] == "lane.stopped"
    again = steward(*retry, cwd=lab.root, stdin="Do the thing.")
    work = " holds work; " if command == "retire" else "'s worktree has uncommitted changes"
    assert again.returncode == 1 and work in again.stderr, again.stderr
    assert (worktree / AS_STEP / "d" / "f").read_text() == "precious\n"


def unseen(refused, worktree):
    """What git says of a tree it cannot see all of, as a refusal quotes it, after its whole step naming no
    path, behind a fixed marker."""
    step = (
        f"git cannot see all of the worktree {worktree}, so it may hide work there; clear what git says "
        "(make a part it cannot read readable by you, or move what you need out of a part too deep for it "
        "and delete that by hand), then retire or resume the lane again. Git said: "
    )
    assert refused.returncode == 1 and refused.stderr.count("\n") == 1, refused.stderr
    assert step in refused.stderr and refused.stderr.endswith("\n"), refused.stderr
    return refused.stderr.partition(step)[2].removesuffix("\n")


@pytest.mark.parametrize("command", ["retire", "resume"])
@pytest.mark.parametrize(
    ("name", "depth", "files"),
    [("dddddddddd", 420, None), ("a", 300, 256)],
    ids=["a path past PATH_MAX", "a chain past the open-file limit"],
)
def test_a_directory_git_cannot_open_whatever_the_reason_refuses_first_until_the_owner_deletes_it(
    lab, command, name, depth, files
):
    # git status only warns of a directory it cannot open, exits 0 and lists nothing in it, for reasons no
    # chmod clears too: a relative path past PATH_MAX, or a chain deeper than its open files reach, under a
    # limit as low as macOS's default (#310). The retire or resume refuses before any deletion, in git's
    # words, even when a staged change would answer first, and once the owner moves the work out and deletes
    # the chain, it sees the work.
    lab.set_behaviour(
        "echo staged > staged && git add staged && steward lane done --outcome succeeded --body done"
    )
    lane = lab.started("--kind", "author", "--pr", "7")
    lab.wait_kind(lane, "lane.exited")
    worktree = Path(worktree_of(lab, lane))
    limit = f"ulimit -n {files} && " if files else ""
    resume = ("lane", "start", "--spec", "-", "--kind", "author", "--pr", "7", "--resume", lane)
    argv = ["sh", "-c", limit + 'exec "$0" "$@"', CHECKOUT / "bin" / "steward"]
    argv += ["lane", "retire", lane] if command == "retire" else resume
    run = {"cwd": lab.root, "capture_output": True, "text": True, "input": "Do the thing."}
    fd = os.open(worktree, os.O_RDONLY)
    try:
        for _ in range(depth):  # by descriptor, two at a time, so neither PATH_MAX nor the fds bound it
            os.mkdir(name, dir_fd=fd)
            fd, above = os.open(name, os.O_RDONLY, dir_fd=fd), fd
            os.close(above)
        precious = os.open("precious", os.O_WRONLY | os.O_CREAT, 0o644, dir_fd=fd)
        os.write(precious, b"precious\n")
        os.close(precious)
        kept = subprocess.run(argv, **run, timeout=TIMEOUT)
        assert f"'{name}/{name}/" in unseen(kept, worktree), kept.stderr  # git names the chain
        assert (worktree / ".git").is_file() and lab.kinds(lane)[-1] == "lane.stopped"
        os.rename("precious", lab.tmp / "precious", src_dir_fd=fd)  # the work moved out
        for _ in range(depth):  # and the chain deleted by hand, bottom up
            fd, below = os.open("..", os.O_RDONLY, dir_fd=fd), fd
            os.close(below)
            os.rmdir(name, dir_fd=fd)
    finally:
        os.close(fd)
    assert (lab.tmp / "precious").read_text() == "precious\n"
    again = subprocess.run(argv, **run, timeout=TIMEOUT)
    work = " holds work; " if command == "retire" else "'s worktree has uncommitted changes"
    assert again.returncode == 1 and work in again.stderr and worktree.is_dir(), again.stderr


@pytest.mark.parametrize(
    "planted",
    [
        "a ref named HEAD",
        "a relative excludes file",
        "a name with line breaks",
        "a name that reads as a step",
        "a gone tree",
    ],
)
def test_a_retire_quotes_what_git_warns_of_naming_nothing_to_delete_until_that_is_cleared(lab, planted):
    # git warns of what is no directory in the tree too, in words a name a lane chose can make say anything:
    # a ref named HEAD a lane wrote, an excludes file outside the tree the owner's config names by a relative
    # path, a path holding a CR or a NEL, or words that read as a step. The retire refuses with a whole step
    # that names no path to delete, then git's words, and passes once what git says is cleared. A gone tree
    # hides nothing, so a warning there refuses nothing (#310).
    lab.set_behaviour("steward lane done --outcome succeeded --body done")
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.exited")
    worktree = Path(worktree_of(lab, lane))
    config = lab.tmp / "config" / "git" / "config"
    config.parent.mkdir(parents=True)
    env = {"XDG_CONFIG_HOME": str(lab.tmp / "config")}
    broken = worktree / f"x{chr(13)}y{chr(0x85)}z"
    if planted == "a relative excludes file":
        (worktree.parent / "outside").mkdir()
        (worktree.parent / "outside" / "ignore").symlink_to("ignore")  # a link to itself
        config.write_text("[core]\n\texcludesFile = ../outside/ignore\n")
        said, cleared = "'../outside/ignore': Too many levels of symbolic links", config
    elif planted == "a name with line breaks":
        broken.mkdir()
        (broken / ".gitignore").symlink_to("nowhere")  # git opens no .gitignore through a link
        said, cleared = "'x?y\\x85z/.gitignore': Too many levels", broken / ".gitignore"  # the CR shown as ?
    elif planted == "a name that reads as a step":
        (worktree / AS_STEP).mkdir()
        (worktree / AS_STEP / ".gitignore").symlink_to("nowhere")
        said, cleared = f"'{AS_STEP}/.gitignore': Too many levels", worktree / AS_STEP / ".gitignore"
    else:
        git("update-ref", "refs/tags/HEAD", "HEAD", cwd=worktree)  # as any lane can, in the shared repo
        said, cleared = "warning: refname 'HEAD' is ambiguous.", None
    if planted == "a gone tree":
        shutil.rmtree(worktree)
    else:
        kept = steward("lane", "retire", lane, cwd=lab.root, env=env)
        assert said in unseen(kept, worktree), kept.stderr
        if cleared:
            cleared.unlink()
        else:
            git("update-ref", "-d", "refs/tags/HEAD", cwd=worktree)
    retired = steward("lane", "retire", lane, cwd=lab.root, env=env)
    assert retired.returncode == 0 and not worktree.exists(), retired.stderr
