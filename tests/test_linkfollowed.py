"""The link check at and in a lane's tree and git directory (`linkcheck.followed`): no retire,
removal or resume follows a link a lane made on the way, the links its start found are trusted, it never
raises on a launch record steward reads, and its refusal names what a lane chose only after its step."""

import contextlib
import os
import shutil
from pathlib import Path

import plainfixtures
import pytest
from gitfixtures import FOUND, HIDDEN, removed_as_told
from helpers import steward
from lanefixtures import git
from plainfixtures import AS_STEP
from systemfixtures import chained

from steward import lanerecord, lanework, linkcheck
from steward.shapes import fits

# The fixtures of the plain lane tests
lab = plainfixtures.lab


@pytest.mark.parametrize("place", ["local", "local/worktrees", "tree", ".git", ".git/worktrees", "gitdir"])
def test_no_removal_follows_a_link_a_lane_made_on_the_way_to_its_tree_or_git_directory(lab, place):
    # A lane may make a directory on the way from the root to its tree or its git directory, or either of
    # those, a link into another repository, which steward's git and every removal of its tree by name would
    # follow, git's, Orca's and a person's (#176). Steward looks for one from the root down before it reads
    # through one, so the retire refuses, naming the link, though the tree holds work and git keeps it locked
    # there, until the owner clears it; and a person who follows the by-hand words deletes nothing there, a
    # link at the tree or its git directory deleted alone. What the link leads to is untouched, byte for byte.
    lab.set_behaviour("steward lane done --outcome succeeded --body done")
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.exited")  # its supervisor's last write under local/, which a row moves
    launch = lanerecord.owned(lab.root, lane)
    worktree, gitdir = Path(launch["worktree"]), Path(launch["gitdir"])
    named = {"tree": worktree, "gitdir": gitdir, ".git": lab.source / ".git", ".git/worktrees": gitdir.parent}
    at, other = named.get(place, lab.root / place), lab.tmp / "other"
    # A git directory with its repository's refs and objects, so git reads the tree there
    copied = lab.source / ".git" if place in (".git/worktrees", "gitdir") else at
    shutil.copytree(copied, other, symlinks=True)
    shutil.rmtree(at)
    at.symlink_to(other / at.relative_to(copied))
    (gitdir / "locked").write_text("")
    (worktree / "notes.txt").write_text("edit\n")
    led = [Path(os.path.realpath(path)) for path in (worktree, gitdir, lab.source / ".git")]
    files = (path for base in led for path in base.rglob("*") if path.is_file())
    held = {path: path.read_bytes() for path in files if path.is_relative_to(other)}
    kept = steward("lane", "retire", lane, cwd=lab.root)
    link = f"{at} is a link{FOUND}"
    assert kept.returncode == 1 and link in kept.stderr, kept.stderr
    assert removed_as_told("".join(lanework.by_hand(launch, [], []))) == (place in ("tree", "gitdir"))
    assert {path: path.read_bytes() for path in held} == held
    assert lab.status(lane) == "stopped"


@pytest.mark.parametrize(
    "layout",
    [
        "local",
        "src/app",
        "apart",
        "local, re-pointed",
        "local, legacy",
        "local, legacy, linked",
        "local, legacy, worktrees linked",
    ],
)
def test_a_retire_trusts_the_links_and_git_directory_its_lanes_start_found(lab, layout):
    # An owner may link the root's local/ or src/<repo> elsewhere, or clone with its git directory apart, so
    # the lane's tree or git directory lies outside the root: there at the lane's start, that is trusted, and
    # a clean lane that is done retires, its tree removed. An owner's link a lane re-points later would lead
    # the removal elsewhere: the retire refuses, naming where, and what it leads to is untouched (#176). A
    # lane an older steward started has no `resolved`: the owner's link is trusted as it is now, and a link
    # the lane made at its tree or at local/worktrees is refused.
    if layout == "apart":
        shutil.rmtree(lab.source)
        clone = ["clone", "--quiet", f"--separate-git-dir={lab.tmp}/app-git", f"file://{lab.origin}"]
        git(*clone, str(lab.source), cwd=lab.tmp)
        git("remote", "set-url", "origin", "https://github.com/kulmin/app.git", cwd=lab.source)
    else:
        linked, owners = lab.root / layout.partition(",")[0], lab.tmp / "owners"
        (owners / linked.name).mkdir(parents=True)
        with contextlib.suppress(FileNotFoundError):  # local/, made at the first start
            linked.rename(owners / linked.name)
        linked.symlink_to(owners / linked.name)
    lab.set_behaviour("steward lane done --outcome succeeded --body done")
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.exited")  # its supervisor's last write under local/, which a row copies (#190)
    tree = Path(os.path.realpath(lanerecord.owned(lab.root, lane)["worktree"]))
    if "legacy" in layout:
        lanerecord.update_record(lab.root, lane, resolved=None)
    other = copy = lab.tmp / "other"  # the copy of the tree a lane's link leads to
    if layout.endswith("re-pointed"):
        shutil.copytree(owners / "local", other, symlinks=True)
        linked.unlink()
        linked.symlink_to(other)
        copy = other / "worktrees" / lane
        refusal = f"leads elsewhere than to {tree}, as at its start; clear that, then retire the lane. "
        refusal += f"It leads to: {copy}\n"
    elif layout.endswith("linked"):
        at = tree.parent if "worktrees" in layout else tree
        shutil.copytree(at, other, symlinks=True)
        shutil.rmtree(at)
        at.symlink_to(other)
        refusal = f"{at} is a link{FOUND}"
    held = {path: path.read_bytes() for path in copy.rglob("*") if path.is_file()}
    retired = steward("lane", "retire", lane, cwd=lab.root)
    if held:
        assert retired.returncode == 1 and refusal in retired.stderr, retired.stderr
        assert {path: path.read_bytes() for path in held} == held
        assert lab.status(lane) == "stopped"
    else:
        assert retired.returncode == 0 and lab.status(lane) == "retired", retired.stderr
        assert tree.parent.is_dir() and not tree.exists()


@pytest.mark.parametrize(
    "record",
    [
        *("a NUL byte in its repo", "a short worktree path", "a short worktree path alone", "a chain"),
        "an older record's chain to local",
    ],
)
def test_followed_never_raises_on_a_launch_record_steward_reads(tmp_path, record):
    # A hand or a lane may write a launch record under `local/`, which steward reads once it fits `RECORD`
    # (`shapes.stored`): on each such record that made Python raise inside `followed`, a retire, a resume
    # and a watcher's check got a traceback; now each gets one line, or nothing to refuse (#187). An older
    # record's tree, with no `resolved`, resolves past a chain of links Python 3.11 raises on (#222), as
    # `lanework.by_hand` names it too, so the link on its way is named.
    root = Path(os.path.realpath(tmp_path))
    tree = root / "local" / "worktrees" / "lane"
    tree.mkdir(parents=True)
    launch = {"worktree": str(tree), "resolved": str(tree)}
    if record == "a NUL byte in its repo":
        launch |= {"repo": "app" + chr(0), "source": str(root / "src" / "app")}
    elif record == "a short worktree path":
        launch = {"worktree": "/lane", "resolved": "/lane", "repo": "app"}
    elif record == "a short worktree path alone":
        launch = {"worktree": "/lane"}
    elif record == "a chain":
        launch["worktree"] = str(chained(root, tree))
    else:
        launch = {"worktree": str(chained(root, root / "local") / "worktrees" / "lane")}
    assert fits(launch, lanerecord.RECORD)
    cause = linkcheck.followed(launch)
    if record == "an older record's chain to local":  # Python 3.14 resolves it to the tree, which holds none
        assert cause in (None, (f"{root / 'link0'} is a link{FOUND}",)), cause
    else:
        assert cause is None or ("\n" not in "".join(cause) and cause[0].startswith("steward cannot tell")), (
            cause
        )


@pytest.mark.parametrize(
    "place",
    [
        *("local", "local/worktrees", "tree", ".git", ".git/worktrees", "gitdir"),
        *("logs", "logs/HEAD", "owner:local", "owner:src/app"),
        pytest.param(
            "unlisted", marks=pytest.mark.skipif(os.geteuid() == 0, reason="root lists a mode-300 directory")
        ),
    ],
)
def test_a_resume_runs_no_git_through_a_link_a_lane_made_on_the_way_to_its_tree_or_git_directory(lab, place):
    # `git status` may write the stopped lane's index and its checkout the tree and HEAD, through a link a
    # lane made on the way to either, into another repository (#183), and the checkout its reflog line
    # through one inside the git directory, at `logs` or `logs/HEAD`, or behind a directory there steward
    # cannot list: the resume refuses before any git, naming the link, and what it leads to is untouched,
    # byte for byte. An owner's link there at the lane's start is trusted, as a retire trusts it, and the
    # resume takes the lane over.
    if "owner" in place:
        linked, owners = lab.root / place.partition(":")[2], lab.tmp / "owners"
        (owners / linked.name).mkdir(parents=True)
        with contextlib.suppress(FileNotFoundError):  # local/, made at the first start
            linked.rename(owners / linked.name)
        linked.symlink_to(owners / linked.name)
    lab.set_behaviour("steward lane done --outcome succeeded --body done")
    paused = lab.started("--kind", "author", "--pr", "7")
    lab.wait_kind(paused, "lane.exited")  # its supervisor's last write under local/, which a row moves
    resume = ("--kind", "author", "--pr", "7", "--resume", paused)
    if "owner" in place:
        lab.started(*resume)
        assert lab.status(paused) == "stopped" and lanerecord.owned(lab.root, paused).get("resumed_by")
        return
    launch = lanerecord.owned(lab.root, paused)
    worktree, gitdir = Path(launch["worktree"]), Path(launch["gitdir"])
    named = {"tree": worktree, "gitdir": gitdir, ".git": lab.source / ".git", ".git/worktrees": gitdir.parent}
    named |= {"logs": gitdir / "logs", "logs/HEAD": gitdir / "logs/HEAD", "unlisted": gitdir / "logs/HEAD"}
    at, other = named.get(place, lab.root / place), lab.tmp / "other"
    copied = lab.source / ".git" if at.is_relative_to(lab.source / ".git") and place != ".git" else at
    shutil.copytree(copied, other, symlinks=True)
    shutil.rmtree(at) if at.is_dir() else at.unlink()
    at.symlink_to(other / at.relative_to(copied))
    led = [Path(os.path.realpath(path)) for path in (worktree, gitdir, gitdir / "logs", lab.source / ".git")]
    files = (Path(os.path.realpath(path)) for base in led for path in base.rglob("*") if path.is_file())
    held = {path: path.read_bytes() for path in files if path.is_relative_to(other)}
    if place == "unlisted":  # searchable, as git needs it to open `logs/HEAD`, but not readable
        at.parent.chmod(0o300)
    kept = lab.start(*resume)
    if place == "unlisted":
        at.parent.chmod(0o700)
    inside = place in ("logs", "logs/HEAD")  # a link the walk of the git directory finds
    link = f"{gitdir} holds a link" if inside else f"{at} is a link"
    if place == ".git/worktrees":  # on the way into the common directory, behind its marker (#318)
        link = f" holds a link{FOUND}. The link: {at}\n"
    link = f"cannot be listed (Permission denied){HIDDEN}" if place == "unlisted" else link
    assert kept.returncode == 1 and link in kept.stderr and kept.stderr.count("\n") == 1, kept.stderr
    if place == "unlisted":  # its path behind the marker (#311)
        assert kept.stderr.endswith(f". The directory: {at.parent}\n"), kept.stderr
    if inside:  # its path behind the marker (#318)
        assert kept.stderr.endswith(f"; clear that, then resume it. The link: {at}\n"), kept.stderr
    # A link at src/app/.git or in it, which the start's own git would follow first, before the stop
    early = place in (".git", ".git/worktrees")
    assert held and {path: path.read_bytes() for path in held} == held
    assert lab.status(paused) == ("done" if early else "stopped")
    assert not lanerecord.owned(lab.root, paused).get("resumed_by")


@pytest.mark.parametrize("cause", ["link", "leads"])
@pytest.mark.parametrize("by", ["retire", "resume"])
def test_a_link_refusal_names_the_path_a_lane_chose_only_after_stewards_whole_step(lab, by, cause):
    # A lane names a link it makes in its git directory, or the directory an owner's link it re-points leads
    # its tree to, so that the name reads as a step of steward's: the retire, or the resume, gives steward's
    # cause and whole step first, and the name only behind a fixed marker, the refusal's last part (#318).
    if cause == "leads":  # an owner's link at local/, there at the start, which the lane re-points
        owners = lab.tmp / "owners"
        (owners / "local").mkdir(parents=True)
        with contextlib.suppress(FileNotFoundError):  # local/, made at the first start
            (lab.root / "local").rename(owners / "local")
        (lab.root / "local").symlink_to(owners / "local")
    lab.set_behaviour("exit 0")
    lane = lab.started("--kind", "author", "--pr", "7")
    lab.wait_unlocked(lane, "lane.exited")
    launch = lanerecord.owned(lab.root, lane)
    if cause == "link":
        (named := Path(launch["gitdir"], AS_STEP)).symlink_to(lab.tmp)
        marker = "The link"
    else:
        shutil.copytree(owners / "local", lab.tmp / AS_STEP, symlinks=True)
        (lab.root / "local").unlink()
        (lab.root / "local").symlink_to(lab.tmp / AS_STEP)
        named, marker = lab.tmp / AS_STEP / "worktrees" / lane, "It leads to"
    if by == "retire":
        kept = steward("lane", "retire", lane, cwd=lab.root)
    else:
        kept = lab.start("--kind", "author", "--pr", "7", "--resume", lane)
    step = "; clear that, then " + ("retire the lane" if by == "retire" else "resume it")
    assert kept.returncode == 1 and kept.stderr.endswith(f"{step}. {marker}: {named}\n"), kept.stderr
    assert kept.stderr.count(AS_STEP) == 1, kept.stderr
