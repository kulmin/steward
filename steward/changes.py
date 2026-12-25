"""A lane tree's uncommitted changes (`changed`), read from what a lane cannot forge, in a common directory of
the check's own (`scratch_common`); and the submodules checked out in the tree as the checks take them
(`Submodule`, `reached`)."""

from __future__ import annotations

import contextlib
import functools
import os
import re
import shutil
import stat
import tempfile
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import NamedTuple

from steward import (
    dispatch,
    filesystem,
    gitrun,
    laneaction,
    linkcheck,
    noask,
    owngit,
    safefiles,
    samefile,
    shapes,
)
from steward.refusals import Marked, Refusal

# A tree's uncommitted changes but what its index stages (`changed`), read without a submodule's git, which
# reads what a lane wrote (a checked-out submodule is checked apart, `submodules.checked_out`), against an
# index of HEAD's tree: what differs from HEAD or is new, whatever `status.showUntrackedFiles` says, and each
# ignored file or directory a pattern matches, listed apart (`!!`), for `changed` to ask what rule ignores it.
# It reads the same whatever ignore setting a lane writes in `.gitmodules` or its git config, which steward's
# git never reads (`owngit.own_common`); the ignore files a lane can write, `changed` counts past.
CHANGES = (
    "status",
    "--porcelain",
    "-z",
    "--untracked-files=normal",
    "--ignored=matching",
    "--ignore-submodules=all",
)
# The lock Claude Code writes at its session's project root, a lane's tree, while it runs scheduled tasks
# (2.1.322 and 2.1.346: `.claude/scheduled_tasks.lock`), which holds none of the lane's work while it holds
# Claude's record alone (`_claude_lock`, `changed`, #508, #570)
CLAUDE_LOCK = ".claude/scheduled_tasks.lock"


class Unseen(Refusal):
    """Part of a lane's tree steward's git cannot see (`changed`): refused alone, with the step that clears
    it, never counted as work a check could not make, whose step deletes the tree with what it hides."""


class Submodule(NamedTuple):
    """A submodule checked out in a lane's tree, which steward checks (`submodules.checked_out`): its path in
    the tree, as the index names it, which a lane chose; a launch record of its own for `lane_git`, its
    directory in the tree and its git directory in the tree's; and the GitHub repo its URL in HEAD's
    `.gitmodules` names, or None."""

    path: str
    launch: dict
    slug: str | None


@contextlib.contextmanager
def scratch_common(source: Path, store: Path | None = None) -> Iterator[Path]:
    """A common directory of a check's own, in a scratch directory outside every lane's sandbox, reached with
    no link on the way (`safefiles.beneath`; what follows goes by path after the walk, DESIGN §2), which holds
    the check's own index too and goes with it: steward's config (`own_common`), all else git reads there
    linked to `store`, steward's own common directory by default, or a submodule's git directory, whose
    objects a store of the scratch's own borrows instead (`objects/info/alternates`, by a fixed path through a
    link of steward's, so no name a lane chose is written there), which holds what a check fetches
    (`lanework.submodule_work`); and an `info/attributes` that unsets `ident`, the one conversion by which git
    takes other text for HEAD's (`$Id: … $` for `$Id$`), so no attribute the tree or HEAD sets hides an edit
    there."""
    own = owngit.own_common(source)
    os.close(safefiles.beneath(safefiles.local_dir(source.parent.parent), own.parent))
    with tempfile.TemporaryDirectory(prefix=".index.", dir=own.parent) as scratch:
        common = Path(scratch, "common")
        (common / "info").mkdir(parents=True)
        for name in ("config", *linkcheck.LINKED.split()):
            if name == "objects" and store is not None:
                (common / "borrowed").symlink_to(store / name)
                (common / name / "info").mkdir(parents=True)
                (common / name / "info" / "alternates").write_text("../borrowed\n")  # from `objects`
            else:
                (common / name).symlink_to((own if name == "config" or store is None else store) / name)
        (common / "info" / "attributes").write_text("* -ident\n")
        yield common


def changed(
    source: Path, launch: dict, url: str | None, subs: Iterable[Submodule] = (), sub: Submodule | None = None
) -> list[tuple[str, ...]]:
    """The uncommitted changes in a lane's tree, each as a refusal's parts in steward's words, none when there
    are none, decided from what a lane cannot forge, HEAD's tree, the files themselves and the rules the owner
    trusts, so whatever git cannot answer, or answers in a form steward does not read, counts (#121): what git
    lists (`CHANGES`), each file hashed against HEAD, `ident` unset, never by what the lane's index says of it
    (its stat data, its skip-worktree and assume-unchanged flags), and what that index stages: its entries, a
    gitlink's commit too, against HEAD's tree, never through its extensions (a cache-tree); ignored files that
    no rule keeps out, as the rule that decides each says (`check-ignore`): only one in a `.gitignore` of
    HEAD's the tree holds byte for byte, or in the owner's own excludes file, where git finds it, outside what
    a lane writes, that ignores the file (no `!` rule) keeps it out, so one in a `.gitignore` HEAD lacks, in
    the repository's `info/exclude` (which steward's own git directory links to, `linkcheck.LINKED`) or in an
    excludes file a lane can write counts; and entries named `.git`, which git never looks into, a directory
    in place of the tree's git link too, unless such a rule ignores them, found by a walk that counts what it
    could not read.
    Refused (`Unseen`) while git cannot see all of the tree, whatever the reason, before any other check can
    answer, so a staged change never answers first and sends the owner to a step that deletes what git cannot
    see (#310). Run once `submodules.checked_out` found every directory and file of the tree readable by the
    owner (`bitcheck.unreadable`), of which git only warns, listing nothing in a directory it cannot open. So
    here whatever `git status` warns of (`quiet`), such as a path past PATH_MAX, a chain deeper than its open
    files reach, a ref named HEAD or an excludes file it cannot read: quoted whole, in git's words, with no
    path steward reads out of them, which a name a lane chose can make say anything, after a step that only
    says to clear it, whole, behind a fixed marker, so none of it can read as steward's step. A gone tree
    hides nothing, so only what its index stages is read, of which a warning is no refusal. A check git cannot
    make refuses as git does. Its `read-tree`, and a `status` before the quiet one while HEAD's tree lacks a
    blob, fetch what a partial clone lacks of HEAD's trees and of the blobs `status` reads from origin at
    `url` (`origin_url`), as no git of steward's without one can (#144), before any other git reads them; the
    rest have no transport, so what a lazy fetch says (a renamed repository's redirect) never reads as a
    warning of git's own, and a blob of HEAD's that could not be fetched refuses, as git's failure or, on a
    git whose failed lazy fetch does not stop it (2.32), as an uncommitted change, never as clean.
    Given `sub`, the changes in that checked-out submodule of the tree instead, by its own git directory and
    HEAD, read as the tree's are and named as the tree's, with no guard; else the tree's own, each of `subs`
    checked apart, so the `.git` file git writes at its top is none of the tree's entries named .git."""
    worktree = launch["worktree"]  # what steward names, never a submodule's path, which a lane chose
    checked = sub.launch if sub else launch
    inside = checked["worktree"]
    with scratch_common(source, Path(sub.launch["gitdir"]) if sub else None) as common:
        scratch = common.parent
        # Each git with its paths read as the names they are.
        lane = functools.partial(owngit.lane_git, source, checked, errors="surrogateescape", common=common)
        head, listed, gone = os.path.join(scratch, "index"), "", not Path(inside).is_dir()
        # All of HEAD's trees, which `ls-tree` reads too. A revision ends with `--`, so a top-level entry
        # named HEAD (`head` where names fold) never makes git refuse it as ambiguous.
        lane("read-tree", "HEAD", "--", index=head, remote=url)
        tree = lane("ls-tree", "-r", "-z", "HEAD").split("\0")
        # The files at the tree's top that are never the lane's, while HEAD tracks nothing at their path,
        # where its directory goes or below it, out of what git lists, each with what it holds as theirs: the
        # guard a Codex Orca start before #514 wrote, steward's, its record's bytes, and Claude's lock
        # (`CLAUDE_LOCK`), Claude's record (`_claude_lock`). Anything else at their path counts (`_foreign`).
        # Once HEAD tracks one (the lane rebased onto a main that does, which replaced the guard), it is the
        # repo's, counted as any.
        paths = [entry.partition("\t")[2] for entry in tree]

        def free(name: str) -> bool:
            return not any(
                path == name or name.startswith(f"{path}/") or path.startswith(f"{name}/") for path in paths
            )

        kept: list[tuple[str, Callable[[bytes], bool]]] = []
        if launch.get("guard") and not sub and free(name := noask.NO_ASK_FILES[launch["agent"]]):
            kept.append((name, launch["guard"].encode().__eq__))
        if not sub and free(CLAUDE_LOCK):
            kept.append((CLAUDE_LOCK, _claude_lock))
        spec = ("--", ".", *(f":(top,exclude){name}" for name, _ in kept)) if kept else ()
        if not gone:
            # What the quiet `status` reads of HEAD's blobs (a symlink's, a CRLF file's, a `.gitattributes`
            # the tree lacks), when the clone lacks one, which this `rev-list` lists (`?oid`) from the trees
            # alone, with no transport: fetched by a `status` of its own over the tracked files, decided by
            # exit status alone, on a copy of the index, whose stat data it writes, so the quiet one still
            # hashes every file (#121); a full clone hashes them once, as before #144
            lacks = lane(
                "rev-list", "--objects", "--no-object-names", "--no-walk", "--missing=print", "HEAD", "--"
            )
            if "?" in lacks:
                shutil.copyfile(head, fetching := f"{head}.fetching")
                tracked = ("status", "--porcelain", "-z", "--untracked-files=no", "--ignored=no")
                lane(*tracked, "--ignore-submodules=all", index=fetching, remote=url)
            try:
                listed = lane(*CHANGES, *spec, index=head, quiet=True)
            except gitrun.Warned as warned:
                cause = (
                    f"git cannot see all of the worktree {worktree}, so it may hide work there; clear what "
                    "git says (make a part it cannot read readable by you, or move what you need out of a "
                    "part too deep for it, unmount whatever is mounted there and delete that by hand), then "
                    "retire or resume the lane again"
                )
                raise Unseen(*Marked((cause,)).marked("Git said", warned.args[-1])) from None
        entries = [entry for entry in listed.split("\0") if entry]
        ignored = [entry[3:] for entry in entries if entry.startswith("!! ")]
        changed = {entry[3:] for entry in entries if not entry.startswith("!! ")}
        # What the lane's index stages: its entries (`mode oid stage TAB path`) as they are, never what its
        # extensions say of them (a cache-tree, by which git takes a directory's entries as HEAD's), against
        # HEAD's (`mode type oid TAB path`).
        staged = {entry for entry in lane("ls-files", "--stage", "-z").split("\0") if entry}
        held = {re.sub(r"\A(\d+) \w+ (\w+)\t", r"\1 \2 0\t", entry, count=1) for entry in tree if entry}
        found = [("uncommitted changes",)] if changed or staged != held else []
        if gone:
            return found
        if not found and any(_foreign(Path(worktree), *each) for each in kept):
            found.append(("uncommitted changes",))
        # A submodule's own gitlink paths, whose files no `status` lists (`--ignore-submodules=all`): clear
        # only as empty directories, as the tree's are (`submodules.checked_out`)
        gitlinks = (entry.partition("\t")[2] for entry in tree if entry.startswith("160000 "))
        if sub and (nested := {path for path in gitlinks if reached(inside, path) is not False}):
            unclear = Marked(("gitlink paths that are not empty directories",))
            found.append(unclear.marked("The gitlink paths", laneaction.shown(nested)))
        # The paths of entries named .git below the top, whether a .git directory is at it, and whether the
        # walk read all of the tree, which steward's own limits can cut short.
        dotted, top, unread = [], False, False
        links = {f"{each.path}/.git" for each in subs}
        for at, _, listing, error, _ in filesystem.directories(inside, None, linkcheck.DEEPEST):
            unread = unread or error is not None
            for entry in listing:
                if entry.name.lower() == ".git":
                    path = os.path.relpath(os.path.join(at(), entry.name), inside)
                    if path == ".git":
                        top = top or entry.is_dir(follow_symlinks=False)
                    elif path not in links:
                        dotted.append(path)
        if top:
            found.append(("a .git directory in place of the tree's git link",))
        if unread:
            found.append(("what steward could not read of the tree, where an entry named .git may be",))
        if not (asked := [*ignored, *dotted]):
            return found
        # The rules that may keep a file out: a .gitignore file of HEAD's that the tree holds byte for byte,
        # as git reads its rules, never as a checkout converts it (`--no-filters`), and the owner's own
        # excludes file, named as git names it (`--path`, else built as git builds it, a doubled slash kept),
        # at an absolute path outside every lane's tree and the shared git directory, which a lane writes (git
        # reads a relative one from the tree's top).
        rules = {
            match[2]: match[1]
            for entry in tree
            if (match := re.fullmatch(r"100(?:644|755) blob (\w+)\t((?:.*/)?\.gitignore)", entry, re.DOTALL))
            and match[2] not in changed
        }
        hashed = lane("hash-object", "--no-filters", "--", *rules).split() if rules else []
        # Of the owner's global or system config, as the tree's git reads it (`owngit.settings`), never
        # the repository's config, which a lane may write
        owners = owngit.settings(
            source.parent.parent, Path(inside), r"^core\.excludesfile$", kind="path", run=lane
        )
        configured = (owners[-1][1] or "") if owners else ""
        xdg, home = os.environ.get("XDG_CONFIG_HOME"), os.environ.get("HOME")
        if configured:
            excludes = configured
        elif xdg:
            excludes = f"{xdg}/git/ignore"
        else:
            excludes = "" if home is None else f"{home}/.config/git/ignore"
        written = (dispatch.worktrees_dir(source.parent.parent), Path(launch["gitdir"]).parent.parent)
        if not os.path.isabs(excludes) or any(samefile.within(excludes, at) for at in written):
            excludes = ""
        compared = zip(rules.items(), hashed, strict=False)
        trusted = {path for (path, oid), raw in compared if raw == oid} | ({excludes} - {""})
        # The rule that decides each, as `source NUL line NUL pattern NUL path NUL`, every path given as
        # `./<path>`, so git reads none as pathspec magic, and echoed so: empty when no rule matches (`-n`), a
        # `!` pattern when its rule takes the path back in. None is matched against the index (`--no-index`),
        # where git reads it as a glob, so `[id].log` passes for a tracked `i.log`; none is in HEAD's anyway,
        # an ignored one being untracked and git indexing no entry named .git. A path counts unless a trusted
        # rule ignores it, so one with no record, or a record steward does not read, counts too; a git that
        # fails refuses (1 says only that no rule matched).
        paths = "\0".join(f"./{path}" for path in asked)
        said = lane("check-ignore", "-v", "-n", "-z", "--no-index", "--stdin", stdin=paths, ok=(0, 1))
    records = said.split("\0")
    kept = {
        path
        for rule, pattern, path in zip(records[::4], records[2::4], records[3::4], strict=False)
        if rule in trusted and pattern[:1] not in ("", "!")
    }
    if hidden := sum(f"./{path}" not in kept for path in ignored):
        found.append(
            (f"{hidden} ignored files that no tracked .gitignore nor the owner's excludes file ignores",)
        )
    if hidden := sum(f"./{path}" not in kept for path in dotted):
        found.append((f"{hidden} entries named .git below the tree's top",))
    return found


def _foreign(worktree: Path, name: str, theirs: Callable[[bytes], bool]) -> bool:
    """Whether the file `name` in a lane's tree, steward's or Claude's, holds what `theirs` refuses, or
    cannot be read as a regular file below the tree (a link or a directory there or on the way counts); gone,
    it holds nothing."""
    try:
        return not theirs(safefiles.contents(worktree / name, whose="steward", top=worktree))
    except FileNotFoundError:
        return False
    except OSError:
        return True


def _claude_lock(text: bytes) -> bool:
    """Whether `text` is the record Claude writes in its lock (`CLAUDE_LOCK`) and no more: a JSON object of
    its session id, pid, process start (optional) and acquisition time, as 2.1.322 writes it, and the hash of
    the machine it runs on (optional), which 2.1.346 adds as 64 hex digits, each of its type, in at most 512
    bytes (2.1.322 writes about 120, 2.1.346 about 200), so no text of the lane's hides there."""
    record = shapes.parsed(text)
    shape = {"sessionId": str, "pid": int, "procStart": str, "machineHash": str, "acquiredAt": int}
    return (
        len(text) <= 512
        and isinstance(record, dict)
        and {"sessionId", "pid", "acquiredAt"} <= record.keys() <= shape.keys()
        and shapes.fits(record, shape)
    )


def reached(top: str | Path, path: str) -> bool | None:
    """Whether the gitlink path `path` is a directory inside the tree at `top` that holds a `.git` file, as a
    checked-out submodule's (True), or nothing (False, clear); None when it is neither. Reached one component
    at a time, each opened in the one before, none of them a symlink, which is never followed."""
    if ".." in path.split("/"):  # out of the tree, never looked up
        return None
    fd = None
    try:
        fd = os.open(top, os.O_RDONLY | os.O_DIRECTORY)
        for name in path.split("/"):  # an empty name, as in an absolute path, is never found
            fd, parent = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd), fd
            os.close(parent)
        with os.scandir(fd) as entries:
            if next(entries, None) is None:
                return False
        return stat.S_ISREG(os.stat(".git", dir_fd=fd, follow_symlinks=False).st_mode) or None
    except OSError:
        return None
    finally:
        if fd is not None:
            os.close(fd)
