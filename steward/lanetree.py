"""A lane's worktree: its checkout (`add_worktree`), the git directories a commit or push in it writes
(`git_dirs`), and its removal, which follows no link (`remove_worktree`), with what a removal took
(`removable`, `torn`) and left (`left`, `whole`, `counts_as_worktrees`) and the words that remove that by
hand (`removal`)."""

from __future__ import annotations

import contextlib
import os
from collections.abc import Iterable
from pathlib import Path

from steward import dispatch, filesystem, gitrun, lanerecord, linkcheck, owngit, safefiles, samefile
from steward.refusals import Marked, Refusal, Refused, Written


def _at(source: Path, target: dispatch.Target) -> tuple[list[str], str]:
    """The options and start point that check `target` out. A branch that is absent is made with `-b`, which
    git refuses once it exists, so a branch that appeared since the check is never reset. One that exists is
    fast-forwarded by compare-and-swap from the tip that was checked, so a commit that landed on it since
    makes the start refuse instead of being reset away."""
    if target.branch is None:
        return ["--detach"], target.sha
    branch = Written(target.branch)
    if target.local is None:
        return ["-b", branch], target.sha
    ref = ("refs/heads/", branch)
    owngit.source_git(source, "update-ref", ref, target.sha, target.local, writes=[ref])
    # A branch name, which checkout and worktree add read as refs/heads/<branch> before a tag or any ref of
    # that short name; refs/heads/<branch> itself would detach.
    return [], branch


def add_worktree(source: Path, path: Path, target: dispatch.Target) -> None:
    """The lane's checkout: `git worktree add` at `path`, and its checkout, against steward's own common
    directory (`owngit.source_git`), so the only filter that runs is one the owner's config defines, as
    git-lfs, which leaves each file it tracks as its pointer (`GIT_LFS_SKIP_SMUDGE` in `gitrun.git`), so it
    asks no host, whatever a committed `.lfsconfig` names: a lane that needs the content fetches it itself,
    with its own git (`git lfs pull` in the repo's `setup`, which the lane runs). The checkout, which writes
    the whole tree, is a call of its own, bounded by `gitrun.CHECKOUT_WAIT`, so a large one runs to its end,
    while what reads every tree's registration, which a lane may make a FIFO, refuses within
    `gitrun.GIT_WAIT`. Saved work (`Target.saved`) is then laid over the HEAD it was saved on, detached there
    where the branch is elsewhere, as uncommitted changes. A git cut off by its bound leaves its registration
    (`worktree add` killed mid-way, locked), which holds the branch: that one is this start's, made by none
    other, and it goes, at its real path, never through a link swapped in meanwhile (`filesystem.delete`), so
    only the tree is left to the start's refusal."""
    options, start = _at(source, target)
    own = owngit.own_common(source)
    if cause := linkcheck.planted(source):  # before the first write through steward's links
        raise Refusal(*cause)
    common = (own / "worktrees").readlink().parent  # where `linkcheck.planted` holds steward's links to lead
    (common / "worktrees").mkdir(exist_ok=True)  # git deletes it once no tree is left
    # git names it by the tree, while no other has that name; a real path, as `linkcheck.planted` just checked
    registration = common / "worktrees" / path.name
    made = not os.path.lexists(registration)
    # The branch, and its reflog, which `-b` appends to (`linkcheck.planted`)
    writes = [("refs/heads/", Written(target.branch))] if target.branch else []
    try:
        add = ("worktree", "add", "--quiet", "--no-checkout", *options, str(path), start)
        # for `laneremove.completed`
        owngit.source_git(source, *add, writes=writes, registrations=True, env={"LC_ALL": "C"})
        # As `worktree add` checks a tree out, in the tree, whose `.git` git just wrote, fetching from origin
        # what a partial clone lacks (#144).
        how = {"cwd": path, "env": {"GIT_COMMON_DIR": str(own)}, "remote": target.url}
        steps = [("reset", "--hard", "--no-recurse-submodules", "--quiet")]
        if saved := target.saved:  # its commit goes into no ref and no reflog, which a retire would count
            head = gitrun.git("rev-parse", f"{saved}^1", **how)
            steps += [("checkout", "--quiet", "--detach", head)] if head != target.sha else []
            steps += [("read-tree", "--reset", "-u", saved), ("reset", "--quiet", "-N")]
        for step in steps:
            gitrun.git(*step, wait=gitrun.CHECKOUT_WAIT, **how)
    except Refused:
        if made:
            filesystem.delete(registration)
        raise
    if target.branch:
        # `git push` from the lane updates origin's branch of the same name, whatever pushDefault says: in
        # the repository's own config, which the lane's git reads.
        config, branch = Written(str(common / "config")), Written(target.branch)
        for key, value in (
            ("remote", "origin"),
            ("pushRemote", "origin"),
            ("merge", ("refs/heads/", branch)),
        ):
            gitrun.git("config", "--file", config, ("branch.", branch, f".{key}"), value, cwd=Path("/"))


def recorded(gitdir: Path) -> Path | None:
    """The `.git` of the tree git records in its registration `gitdir`, relative to that or not, or None."""
    with contextlib.suppress(OSError):
        if named := os.fsdecode(safefiles.contents(gitdir / "gitdir").strip()):
            return gitdir / named
    return None


def remove_worktree(launch: dict) -> list[tuple[str, ...]]:
    """Remove a lane's worktree, never its branch, and no other tree's registration: no repository-wide
    prune, which deletes the git directory of every tree whose directory is gone, another lane's or the
    owner's, with the commits only its HEAD holds (#118). Steward deletes the tree and then the launch
    record's git directory, which is the tree's registration, itself (`filesystem.delete`), at their real
    paths (`dispatch.resolved`), never git, which deletes by name, and deletes nothing through a link nor
    anything that was not in the two (#214). The git directory stays while git records it at another tree that
    is there, as a prune judges it, never by a path git reads from a file the lane may write; a locked tree,
    which git keeps, never comes here (`laneremove.remove`). Returns what of the two is still there, one cause
    at a time, a link that keeps it first (`linkcheck.linked`), with the remedy that clears it; a link a
    process the lane left swaps in meanwhile may go unnamed. Never raises."""
    tree, *rest = paths = dispatch.resolved(launch)
    path, gitdir = Path(launch["worktree"]), rest[0] if rest else None
    there, at = None, linkcheck.linked(paths)
    if at is None:
        filesystem.delete(tree / ".git")  # first, so one killed from here on left no whole link
        filesystem.delete(tree)
        link = recorded(gitdir) if gitdir else None  # this tree's, if its top could not be deleted
        # Not `Path.exists`, which raises on Python 3.11 on a path too long or that cannot be searched
        if link and os.path.exists(link) and not samefile.same(link.parent, tree):
            there = link.parent
        # None, or empty, is prunable too, and so is a git directory that is no directory, a file a lane left
        # there, but not once a link swapped in at the tree hid its `.git` from `exists`, which reads through
        # one: the look keeps the pair on the tree's side
        if gitdir is not None and there is None and (at := linkcheck.linked(paths)) is None:
            filesystem.delete(gitdir)
        at = at or linkcheck.linked(paths)
    if at:
        link = f"{at} is a link{linkcheck.FOUND}"
        return [(f"the worktree {path}: ", link, "; clear that, then retire the lane")]
    deletable = "make what is left deletable"
    if os.path.lexists(tree):
        return [left(path, gitdir, "steward could not delete all of it", remedy=deletable)]
    if there is not None:
        # the path read from the `gitdir` a lane writes: behind its marker, after the step (#318)
        elsewhere = Marked(("git records it at another tree that is there",))
        return [left(path, gitdir, *elsewhere.marked("The directory", Written(str(there))))]
    if gitdir is not None and os.path.lexists(gitdir):
        return [left(path, gitdir, "its git directory could not be deleted", remedy=deletable)]
    return []


def removable(source: Path, launch: dict) -> list[Path]:
    """What of the lane's tree and git directory only a removal takes, as it is there now, while steward
    counts that directory as a worktree's: its git link, git's own files and the files git tracks. A removal
    deletes in the order its filesystem lists, and may stop at the first it cannot delete, so any of them may
    be the only one gone (#841)."""
    gitdir = Path(launch["gitdir"]) if launch.get("gitdir") else None
    if not counts_as_worktrees(gitdir):
        return []
    tree, tracked = dispatch.resolved(launch)[0], ""
    with contextlib.suppress(Refused):  # then the others tell
        tracked = owngit.lane_git(source, launch, "ls-files", "-z", errors="surrogateescape")
    own = [tree / ".git", *(gitdir / name for name in ("HEAD", "gitdir", "commondir", "index"))]
    return [path for path in (*own, *(tree / name for name in tracked.split("\0"))) if os.path.lexists(path)]


def torn(root: Path, lane: str, before: list[Path]) -> bool:
    """Whether a removal of the lane's tree took any of what was there `before` it (`removable`), which the
    launch record holds from then on (`torn`): what is left may have its git link whole and lack a tracked
    file, no change of the lane's, so no later retire checks it for work (#841)."""
    if gone := not all(map(os.path.lexists, before)):
        lanerecord.update_record(root, lane, torn=True)
    return gone


def left(worktree: Path, gitdir: Path | None, *cause: str, remedy: str = "clear that") -> tuple[str, ...]:
    """A worktree a removal left, as its refusal's parts name it (`Marked`): whether its git link is whole, or
    its directory is gone but git still lists it, or its link is gone (or none on record); `cause`; and
    `remedy`, what clears that cause, whatever the link's state; and last, what `cause` holds behind its
    markers, such as what git said (#320)."""
    if whole(worktree, gitdir):
        state = "its git link whole"
    elif counts_as_worktrees(gitdir) and not worktree.is_dir():
        state = "its directory gone, git still lists it"
    else:
        state = "its git link gone" if gitdir is not None else "no git directory on record"
    return Marked((f"the worktree {worktree}, {state}: ", *cause)).then(f"; {remedy}, then retire the lane")


def whole(worktree: Path, gitdir: Path | None) -> bool:
    """Whether a lane's tree has its git link: the launch record's git directory, and its `.git`."""
    return counts_as_worktrees(gitdir) and os.path.exists(worktree / ".git")


def counts_as_worktrees(gitdir: Path | None) -> bool:
    """Whether steward counts the launch record's git directory `gitdir` as still a worktree's, one to detach,
    remove through Orca and check for work. Steward's own rule, not git's: only while it holds both its HEAD,
    without which git cannot read it, so there is no branch to detach and no work to check, and its `gitdir`,
    without which git neither lists it nor keeps it. What a removal that a directory it could not delete
    stopped left of one, steward's, which deletes all else, or the git Orca's runs, which deletes what comes
    before it, either of the two gone, steward counts as leftovers its deletion alone removes, a retire only
    once the launch record holds that removal's receipt (#275)."""
    return gitdir is not None and all(os.path.lexists(gitdir / name) for name in ("HEAD", "gitdir"))


def git_dirs(gitdir: Path) -> list[Path]:
    """The git directories a commit or push in the worktree of `gitdir` writes, and no more: the repo's
    objects, refs and reflogs (and its `reftable`, which holds both in a reftable-format repo), its LFS store
    (which `git lfs pull` writes, in a lane's setup too), and the worktree's own git directory `gitdir` (which
    Codex's sandbox otherwise keeps read-only as the target of the cwd's `.git` pointer). The repo's `config`
    and `hooks` stay read-only to a Codex lane, so it cannot plant anything that later runs outside its
    sandbox, in the owner's checkout or another lane."""
    common = gitdir.parent.parent
    shared = [common / name for name in ("objects", "refs", "logs", "lfs")]
    for directory in shared:
        directory.mkdir(exist_ok=True)
    reftable = [common / "reftable"] if (common / "reftable").is_dir() else []
    return [*shared, *reftable, gitdir]


def removal(paths: Iterable[object]) -> str:
    """The words, never a command, that remove `paths` and all they hold, whichever of them is still there:
    once no directory above them is a link, the check `linkcheck.followed` makes, their own directories made
    readable, writable and searchable, which a deletion alone cannot always remove, and a link among them, a
    path itself too, deleted alone. No command: every one that deletes follows a link on the path it is given.
    The paths are the launch record's real ones (`dispatch.resolved`), never a lane's, or words that point at
    one a lane named, which goes behind a marker (`Marked`). A retire's refusal to remove a tree and doctor's
    step for a lane's leftover folder both say this, so the owner meets one wording (#687)."""
    return (
        f"check that no directory above {', '.join(map(str, paths))}, from / down, is a link, then make the "
        "directories in each readable, writable and searchable by you (u+rwx) and delete it with all it "
        "holds, a link alone, never what it points to"
    )
