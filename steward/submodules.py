"""The submodules checked out in a lane's tree, which a retire or resume checks (`checked_out`), and the
GitHub repo each one's URL names (`_github`)."""

from __future__ import annotations

import contextlib
import os
import stat
from pathlib import Path

from steward import bitcheck, changes, dispatch, laneaction, lanetree, lanework, linkcheck, owngit, refusals
from steward.config import SLUG
from steward.project import GITHUB_REMOTE
from steward.refusals import Marked, Refusal, Refused


def checked_out(source: Path, lane: str, launch: dict, slug: str) -> list[changes.Submodule]:
    """The submodules checked out in a lane's tree, for `lanework.work` to check (`lanework.submodule_work`);
    and refused, as steward never checks it, all else a gitlink path or the tree's `modules` holds. Read as
    the index's paths, what the filesystem reports and HEAD's `.gitmodules`, never as git config or options,
    nor by comparing names, which no rule makes agree with every filesystem: a gitlink path is clear only as
    an empty directory the tree's filesystem reaches one component at a time, each opened in the one before,
    none of them a symlink, which is never followed; checked out only as such a directory that holds a `.git`
    file, as git's checkout writes one, of the one submodule HEAD's `.gitmodules` names at that path, by a
    name git takes (no empty, `.` or `..` part), whose git directory is that name in the tree's `modules`, as
    git puts a linked tree's; and `modules` (a deinit'd submodule's git directory too) holds nothing else than
    those and the directories on their way. Each submodule's GitHub repo is the one its URL there names,
    absolute, or relative to the tree's `slug` as git resolves it (`_github`). Nothing outside the tree is
    looked up, and what cannot be read counts as held. Paths stay the bytes they are, UTF-8 or not (surrogate
    escapes), and so does the refusal, at most ten of a kind, which `recordable` shows readably, withholding
    only what steward did not write (`Written`): the names, and what git said. A held gitlink path, a tree git
    cannot list, or a `modules` that holds more beside a submodule steward checks, goes to the owner, who
    removes the tree and its git directory (`lanework.by_hand`) once the refusal named the work that removal
    deletes (`lanework.work`); only a `modules` that holds no submodule steward checks gets a step of its own,
    its words naming only the launch record's paths, never a lane's, and the lane's own retire or resume then
    checks and removes the rest, through its backend. So does what git reads there and the owner cannot, in
    all of the tree (#310) or what its git directory holds (`bitcheck.unreadable`, as for the shared store,
    `bitcheck.unreadable_store`), `modules` too once a submodule there is checked, refused before any git
    reads it: its step, the chmod that gives the owner back their bits, keeps the lane, where the tree's
    removal would end one a resume takes over (#104).
    Each refusal takes the one form (`Marked`): steward's cause and whole step, what steward found wrong with
    `modules` too, first, and only then, behind a fixed marker, the names a lane chose and what git said, so
    none of it reads as a step of steward's, nor steward's finding as theirs (#311, #314). Whatever else
    refuses, a part of the tree git cannot see (`changes.Unseen`) too, the refusal names what `modules` holds,
    which that retire removes with the git directory. Each component costs one call, so nothing a lane writes
    costs more than time and memory linear in it. Once the tree's directory is gone, so is whatever was at its
    gitlink paths, and only `modules` is checked."""
    worktree, gitdir = Path(launch["worktree"]), Path(launch["gitdir"])
    held, named, modules, trouble = set(), set(), gitdir / "modules", None
    subs: list[changes.Submodule] = []
    try:
        if stat.S_ISDIR(os.lstat(modules).st_mode):  # a link there is never followed, only removed
            named = set(os.listdir(modules))  # git directories, by submodule name
        else:
            trouble = "is not a directory"
    except FileNotFoundError:
        pass
    except OSError as error:
        trouble = f"cannot be read ({error.strerror})"

    found = [(f"submodules' git directories in {modules} (", laneaction.shown(named), ")")] if named else []

    def there(refusal: Marked, marker: str) -> Marked:
        """`refusal` with what steward found wrong with `modules`, its own finding, before the first marker,
        and the names a lane chose that `found` holds behind `marker`."""
        return refusal.then(*((f". {modules} {trouble}",) if trouble else ())).marked(
            marker, *laneaction.joined(found)
        )

    def by_hand(cause: tuple[str, ...], *quoted: tuple[str, ...]) -> Marked:
        """`cause`, then the step that removes the tree, after the work its removal deletes (`lanework.work`),
        then `quoted` and what git said checking that work, behind `lanework.by_hand`'s marker; or, while git
        cannot see all of the tree, that refusal (`changes.Unseen`), naming what `found` names too."""
        try:
            _, work, said, _ = lanework.work(source, launch, slug, subs)
        except changes.Unseen as unseen:
            raise changes.Unseen(*there(Marked(unseen.args), "Also there")) from None
        clears = "; no step short of the tree's removal clears that; "
        return Marked((*cause, clears, *lanework.by_hand(launch, work, [*quoted, *said])))

    # What git reads that the owner cannot, before any git: all of the tree, git only warning of a directory
    # it cannot open and listing nothing in it (#310), then the git directory but `modules`, which no git of
    # steward's reads but a checked submodule's, below. The shared store's part the retire or resume refused
    # already. A git directory the owner cannot search says nothing of `modules`, which its walk then names.
    searchable = os.access(gitdir, os.X_OK)

    def denied(what: str, cause: refusals.Denied) -> Refusal:
        """The walk's refusal: `what`, then `cause` with its step, retrying once the bits are back."""
        refusal = cause.then(", then retire or resume the lane again")
        return Refusal(what, *(there(refusal, "Also there") if searchable else refusal))

    if worktree.is_dir() and (cause := bitcheck.unreadable(str(worktree), None)):
        raise denied(f"git cannot read all of the worktree {worktree}, so it may hide work there: ", cause)
    if cause := bitcheck.unreadable(str(gitdir), linkcheck.GIT_DIR_ENTRIES, str(modules)):
        raise denied(f"git cannot read lane {lane}'s worktree {worktree}: ", cause)
    try:
        listed = owngit.lane_git(source, launch, "ls-files", "--stage", "-z", errors="surrogateescape")
    except Refused as error:
        unlisted, quoted = lanework.could_not_check(
            f"steward cannot list lane {lane}'s worktree {worktree}", error
        )
        raise Refusal(*there(by_hand(unlisted, quoted), "Also there")) from None

    checked = []
    for entry in listed.split("\0") if worktree.exists() else ():
        info, _, path = entry.partition("\t")
        if not info.startswith("160000 ") or (state := changes.reached(worktree, path)) is False:
            continue
        if state:
            checked.append(path)
        else:
            held.add(path)
    # Each by the one name HEAD's `.gitmodules` gives its path, and that name's URL, each a key set once; a
    # `.gitmodules` git cannot read names none. Every key, as a pattern's `.` may match no byte of a name
    # that is not UTF-8.
    keys: dict[str, list[str]] = {}
    if checked:
        query = ("config", "--blob", "HEAD:.gitmodules", "-z", "--get-regexp", r"^submodule\.")
        with contextlib.suppress(Refused):
            declared = owngit.lane_git(source, launch, *query, ok=(0, 1), errors="surrogateescape")
            for each in declared.split("\0"):
                key, _, value = each.partition("\n")
                keys.setdefault(key, []).append(value)
    paths: dict[str, list[str]] = {}
    for key, values in keys.items():
        if key.endswith(".path") and len(values) == 1:
            paths.setdefault(values[0], []).append(key.removeprefix("submodule.").removesuffix(".path"))
    for path in checked:
        [name, *more] = paths.get(path) or [""]
        if (
            more
            or not all(part not in ("", ".", "..") for part in name.split("/"))
            or not _directory(modules / name)
        ):
            held.add(path)
            continue
        url = keys.get(f"submodule.{name}.url", [])
        tree = {"worktree": str(worktree / path), "resolved": str(dispatch.resolved(launch)[0] / path)}
        repo = _github(url[0], slug) if len(url) == 1 else None
        subs.append(changes.Submodule(path, {**tree, "gitdir": str(modules / name)}, repo))
    if subs and (cause := bitcheck.unreadable(str(modules), linkcheck.GIT_DIR_ENTRIES)):
        raise denied(
            f"git cannot read the submodules' git directories of lane {lane}'s worktree {worktree}: ", cause
        )
    gitdirs = {Path(sub.launch["gitdir"]) for sub in subs}

    def strays(at: Path) -> set[str]:
        """What `modules` holds at `at` that is neither a checked submodule's git directory nor a directory on
        the way to one, by its name below `modules`."""
        left = set()
        for entry in os.listdir(at):
            if (path := at / entry) in gitdirs:
                continue
            if any(each.is_relative_to(path) for each in gitdirs) and _directory(path):
                left |= strays(path)
            else:
                left.add(os.path.relpath(path, modules))
        return left

    if subs and named:
        try:
            named = strays(modules)
        except OSError as error:
            trouble = f"cannot be read ({error.strerror})"
        found[:] = (
            [(f"submodules' git directories in {modules} (", laneaction.shown(named), ")")] if named else []
        )
    if held:
        found.insert(
            0,
            (
                "gitlink paths that are neither submodules steward checks nor readable, empty directories (",
                laneaction.shown(held),
                ")",
            ),
        )
    if not (found or trouble):
        return subs
    holds = f"lane {lane}'s worktree {worktree} holds submodules that steward cannot check"
    if held or subs:
        raise Refusal(*there(by_hand((holds,)), "It holds"))
    removal = lanetree.removal([modules])
    step = f"inspect them and keep what you need; {removal}; then retire or resume the lane again"
    if named:
        raise Refusal(*there(Marked((f"{holds}; {step}",)), "It holds"))
    raise Refusal(
        f"lane {lane}'s worktree {worktree} holds {modules}, which {trouble}, and steward does not check "
        f"submodules; {step}"
    )


def _directory(path: Path) -> bool:
    """Whether `path` is a directory, never through a link at it; one steward cannot look at is none."""
    try:
        return stat.S_ISDIR(os.lstat(path).st_mode)
    except OSError:
        return False


def _github(url: str, slug: str) -> str | None:
    """The GitHub repo a submodule's URL `url` names, as `owner/name`: one GitHub's own URL names, or, for a
    URL relative to the superproject's (`./`, `../`), the one git resolves it to against GitHub's repo `slug`,
    each `../` dropping a part of it; None for any other."""
    if url.startswith(("./", "../")):
        base, rest = slug.split("/"), url
        while rest.startswith(("./", "../")):
            dots, _, rest = rest.partition("/")
            if dots == "..":
                if not base:
                    return None
                base.pop()
        named = "/".join([*base, rest]).removesuffix(".git")
    else:
        named = match[1] if (match := GITHUB_REMOTE.fullmatch(url)) else ""
    return named if SLUG.fullmatch(named) else None
