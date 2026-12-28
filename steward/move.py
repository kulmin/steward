"""A root's move on this machine, `handoff --here`, then `init` at the new path: the lines of
`~/Projects/.stignore` that would let the root's files sync once it moves (`stranded`), the Syncthing folders
paused for the move and resumed after it (`pause`, `unpause`, `resume_sync`), the record of the path it
moves from (`moving`), and what init moves or removes of what still leads there (`finish`)."""

from __future__ import annotations

import contextlib
import errno
import itertools
import os
import unicodedata
import urllib.parse
from collections.abc import Collection, Mapping
from pathlib import Path

from steward import (
    config,
    filesystem,
    ignorefile,
    log,
    memory,
    process,
    refusals,
    safefiles,
    samefile,
    syncplan,
    syncrules,
    syncthing,
)
from steward.project import ProjectError, registered, stored, unregister
from steward.refusals import Marked, Refusal, Refused, Written

PAUSED = "sync-paused"  # in `local/`: the folders `pause` paused for a move of the root, an ID per line
MOVED = "moved-from"  # in `local/`: the path the root was at as `handoff --here` handed it off to move


def stranded(root: Path, repos: Collection[str], environ: Mapping[str, str]) -> None:
    """Refused, before `root`, which lists `repos`, moves on this machine (`handoff --here`), for each line of
    `~/Projects/.stignore`, the owner's too, that names a path in the root (`ignorefile.names_in`) which is
    here and which steward's own rules would not exclude at the new path (`syncrules.excluded`), as a delisted
    repo's clone: the line stays at the old path, so the files would sync."""
    top = syncrules.projects(environ)
    if not samefile.within(root, top):
        return
    at, path, found = syncrules.under(top, root).relative_to(top).parts, top / ".stignore", []
    for number, line in enumerate(ignorefile.lines_of(ignorefile.held(path)), 1):
        line = line.strip(ignorefile.SPACES)
        named = ignorefile.names_in(line, at)
        if named is None or syncrules.excluded(named, repos):
            continue
        # Each name here in either Unicode form, as Syncthing matches both
        forms = [{name, unicodedata.normalize("NFD", name)} for name in named.parts]
        if any(os.path.lexists(root.joinpath(*names)) for names in itertools.product(*forms)):
            found.append(f"{number}: {line}")
    if found:
        stays = (
            f"lines of {path} keep files of {root} on this machine by its path, or may, as an `#include` or "
            "an `#escape=`, which steward does not follow, and no init writes them for the new one, so the "
            f"files would sync; for an `#include` line, {ignorefile.INLINE}, and for an `#escape=` line, "
            f"{ignorefile.UNESCAPE}; "
            f"for any other line, move what it names there out of {top}, or list a repo taken off "
            "project.toml there again, and take out each such line of yours; it may keep other files under "
            f"{top} too, in other projects or in none, at any depth, so write lines for all of those first"
        )
        raise Refusal(*Marked((stays,)).marked("The lines", Written(", ".join(found))))


def pause(root: Path, environ: Mapping[str, str], *, check: bool = False) -> list[str]:
    """Pause each Syncthing folder this machine runs before `root` moves (`handoff --here`), every one, as
    steward's `.stignore` lines name the old path alone and the new path may be in any folder: until
    `unpause`, no scan reads the moved root's machine-local files and no peer writes the old path again.
    Syncthing keeps a pause across a restart. Each is recorded before it is paused, so none is left paused
    with no record; one the owner paused is neither touched nor recorded, and a run again keeps the record.
    The folders recorded; none where Syncthing has no config here and no folder holds the root. Refused,
    with its step, where Syncthing cannot be asked, as it may scan once it runs, and while another root's
    move holds folders paused (`_moving`), as the init that ends it resumes them with this root still on its
    way. With `check`, each refusal and no pause, so handoff refuses before it changes anything."""
    if (other := _moving(root, environ)) is not None:
        raise Refused(
            f"{other} holds Syncthing paused for its own move, and one root moves at a time, as the init "
            "that ends that move resumes every folder it paused; finish it with `steward init` there, then "
            "hand off"
        )
    if syncthing.config_file(environ) is None and not ignorefile.synced(root, below=True):
        return []
    local = safefiles.local_dir(root)
    try:
        running = [
            str(each["id"]) for each in syncthing.rest(environ, "/rest/config/folders") if not each["paused"]
        ]
        if check:
            return []
        held = sorted({*paused(root), *running})
        safefiles.replace(local / PAUSED, "\n".join(held), top=local)
        for folder in running:
            _paused(environ, folder, True)
    except syncthing.SHAPE:
        raise syncthing.Unreachable(syncthing.UNREAD) from None
    except syncthing.Unreachable as error:
        cannot = Marked(("steward cannot pause Syncthing, which would send the moved root's own files: ",))
        raise Refusal(*cannot.then(*refusals.parts(error)).then("; start Syncthing, then hand off")) from None
    return held


def paused(root: Path) -> list[str]:
    """The folders `pause` paused for a move of `root` that `unpause` has not resumed; none for a path the
    registry names that is longer than the system opens (#853)."""
    local = safefiles.local_dir(root)
    try:
        return safefiles.contents(local / PAUSED, whose="steward", top=local).decode().splitlines()
    except OSError as error:
        if error.errno in (errno.ENOENT, errno.ENAMETOOLONG):
            return []
        raise


def _moving(root: Path, environ: Mapping[str, str]) -> Path | None:
    """Another root whose move still holds folders paused (`paused`): of those registered and those on disk
    under ~/Projects, as a root moved, and not yet at its init, is registered at its old path alone."""
    others = (*registered(environ), *syncplan.scan(syncrules.projects(environ))[0])
    return next((at for at in others if not samefile.same(at, root) and paused(at)), None)


def unpause(root: Path, environ: Mapping[str, str]) -> tuple[list[str], dict[str, str]]:
    """Resume each folder `pause` paused and is paused still, once `.stignore` names the root's path as it is
    now, but one that would send what steward excludes of the root (`_exposes`), which stays paused and
    recorded: those it resumed, and those it kept, each with the step that clears it. A folder removed since
    needs nothing."""
    held = paused(root)
    if not held:
        return [], {}
    try:
        folders = [
            each
            for each in syncthing.rest(environ, "/rest/config/folders")
            if str(each["id"]) in held and each["paused"]
        ]
        kept = {str(each["id"]): step for each in folders if (step := _exposes(each, root, environ))}
    except syncthing.SHAPE:
        raise syncthing.Unreachable(syncthing.UNREAD) from None
    resumed = [str(each["id"]) for each in folders if str(each["id"]) not in kept]
    for folder in resumed:
        _paused(environ, folder, False)
    local = safefiles.local_dir(root)
    if kept:
        safefiles.replace(local / PAUSED, "\n".join(kept), top=local)
    else:
        (local / PAUSED).unlink()
    return resumed, kept


def _exposes(folder: dict, root: Path, environ: Mapping[str, str]) -> str:
    """The step that keeps the Syncthing `folder` (as its config lists it) from sending what steward excludes
    of `root`, "" where it would not: it holds the root, is not ~/Projects, the one folder whose `.stignore`
    init writes the root's block in, and does not provably ignore the root (`ignorefile.ignore_step`)."""
    at, top = Path(samefile.real(root)), Path(folder["path"]).expanduser()
    up = next((up for up in (at, *at.parents) if samefile.same(up, top)), None)
    if up is None or samefile.same(top, syncrules.projects(environ)):
        return ""
    return ignorefile.ignore_step(
        up, at.relative_to(up).parts, True, "add a line excluding the root to its .stignore"
    )


def _paused(environ: Mapping[str, str], folder: str, on: bool) -> None:
    """Set the folder's pause, the one field changed, so no other edit of its config is overwritten."""
    syncthing.rest(
        environ,
        f"/rest/config/folders/{urllib.parse.quote(folder, safe='')}",
        patch=True,
        body={"paused": on},
    )


def moving(root: Path) -> None:
    """Record, in `local/`, the path the root is at as `handoff --here` hands it off to move, so that init
    and doctor at its new path find what still leads to this one (`moved_from`)."""
    local = safefiles.local_dir(root)
    safefiles.replace(local / MOVED, str(root), top=local)


def move_record(root: Path) -> Path | None:
    """The path the root was at as `handoff --here` handed it off to move (`moving`); None where none did."""
    local = safefiles.local_dir(root)
    try:
        return Path(safefiles.contents(local / MOVED, whose="steward", top=local).decode())
    except FileNotFoundError:
        return None


def under_way(root: Path) -> bool:
    """Whether the root is handed off to move and still where it was: init at its new path finds it moved, and
    one here abandons the move (`abandon`). By the name the listing holds (`stored`), as the record is, so a
    root is moved by a rename of case alone."""
    return move_record(root) == stored(root)


def abandon(root: Path) -> None:
    """Forget a move that is `under_way`, as init runs before the `mv`: so none is recorded that is not to
    come, whatever folder init keeps paused."""
    if under_way(root):
        (safefiles.local_dir(root) / MOVED).unlink()
        again = f"to move {root} later, run `steward handoff --here` again"
        print(log.inert(f"abandoned: the move it was handed off for; {again}"))


def moved_from(root: Path) -> Path | None:
    """The path the root moved from (`moving`), while nothing is there but the root itself under another
    name, as after a case-only rename where the filesystem folds case: None where it never moved, where the
    move never came (that path is the root's still), or where something else is at that path again, as then
    what leads there is no longer the root's."""
    if (old := move_record(root)) is None:
        return None
    return old if not os.path.lexists(old) or (old != root and samefile.same(old, root)) else None


def claude_dirs(
    old: Path, root: Path, project: config.Config, environ: Mapping[str, str]
) -> list[tuple[Path, Path]]:
    """Claude Code's project directory, the sessions and memory it keys by a path (`memory.claude_memory`), of
    the root and of each clone, at the path the root moved from and at the root's, by pairs: each still to
    move, so never one the new path reaches already, as both paths may share a key (`my_project` and
    `my-project`) or a filesystem that folds case open one directory by both."""
    paths = [Path(), *(Path("src", repo.name) for repo in project.repos)]
    pairs = (
        (memory.claude_memory(old / at, environ).parent, memory.claude_memory(root / at, environ).parent)
        for at in paths
    )
    return [(gone, new) for gone, new in pairs if os.path.lexists(gone) and not samefile.same(gone, new)]


def own_gits(root: Path, old: Path) -> list[Path]:
    """Steward's own git directories of the clones (`owngit.own_common`) whose links lead into `old`."""
    found = []
    for own in sorted((safefiles.local_dir(root) / "git").glob("*")):
        with contextlib.suppress(OSError):  # not one of steward's: `linkcheck.planted` names it
            if Path(os.readlink(own / "objects")).is_relative_to(old):
                found.append(own)
    return found


def finish(root: Path, old: Path, project: config.Config, environ: Mapping[str, str]) -> None:
    """What still leads to the path the root moved from (`moved_from`), moved to the root's path or removed,
    each step safe to make again: Claude Code's project directory of the root and of each clone, whole, by a
    rename (`claude_dirs`), refused where one is at the new path already, and while another process works
    in the root, as a Claude session started at the old path keeps writing to the old directory; the old
    path's registration; and steward's own git directories that lead into it (`own_gits`), which steward
    makes again at their first use. Orca's repos at the old path, which Orca's CLI cannot remove, are named
    once the root's are registered. Before any of it, each refusal `init._synced` would make of the new path,
    a move out of ~/Projects too, so a move that cannot finish changes nothing."""
    projects = syncrules.projects(environ)
    if samefile.within(old, projects) or samefile.within(root, projects):
        syncplan.planned(projects, root)
    pairs = claude_dirs(old, root, project, environ)
    for gone, new in pairs:
        if os.path.lexists(new):
            raise ProjectError(
                f"{root} moved from {old}, but Claude's project directory {new} is there already, so init"
                f" moves {gone} not into it: merge what you need of it there by hand and delete it, then init"
                " again"
            )
    try:
        running, launchers = process.inside(samefile.real(root)) if pairs else ([], [])
    except OSError as error:
        raise ProjectError(
            f"steward cannot tell whether a process works in {root}, as {error}, and a Claude session started"
            f" at {old} keeps writing to {pairs[0][0]}, which init moves: end each process there, make that"
            " list work (macOS needs lsof on the PATH), then init again"
        ) from None
    if running:
        named = " and ".join(f"process {pid} ({command})" for pid, command in running)
        above = ", ".join(f"{pid} ({command})" for pid, command in launchers) or "none"
        raise ProjectError(
            f"{named} {'works' if len(running) == 1 else 'work'} in {root}, and a Claude session started at"
            f" {old} keeps writing to {pairs[0][0]}, which init moves: end each, then init again (init left"
            f" out its own process {os.getpid()} and each shell directly above it; the processes it looked at"
            f" above it, its parent first: {above})"
        )
    for gone, new in pairs:
        os.rename(gone, new)
        print(log.inert(f"moved: {gone} to {new}"))
    link = memory.claude_memory(root, environ)
    if link.is_symlink() and not link.exists():  # init's link to the old path's memory/, relinked below
        link.unlink()
    if unregister(old, environ):
        print(log.inert(f"unregistered: {old}"))
    for own in own_gits(root, old):
        if failed := filesystem.delete(Path(samefile.real(own))):
            raise ProjectError(f"{own} leads into {old}, and init cannot delete {failed[0]}: {failed[1]}")
        print(log.inert(f"removed: {own}, which led into {old}; steward makes it again"))


def resume_sync(root: Path, environ: Mapping[str, str]) -> None:
    """Resume the Syncthing folders `handoff --here` paused for the move (`pause`), once `init._synced`
    has written the block, but one that would send what steward excludes of the root, which stays paused
    with the step that clears it. A Syncthing that cannot be asked keeps them paused and the record, for an
    init again that finds it answering: doctor's `moved` line names them. Then waits, WALK_WAIT at most, on a
    scan of each one resumed: until its scan ends Syncthing's index holds the root's old name, which resume
    and doctor would take for another device's (`syncshare.unsynced`); one that does not end has its step."""
    try:
        resumed, kept = unpause(root, environ)
        if resumed:
            print(log.inert(f"resumed: Syncthing folders {', '.join(resumed)}, paused for the move"))
        for folder, step in kept.items():
            holds = f"Syncthing folder {folder} stays paused: it holds {root} and reads no block of steward's"
            print(
                log.inert(
                    f"todo: {holds}, so it would send the root's own files; {step}, or move the root out of "
                    "it, then run `steward init`"
                )
            )
    except syncthing.Unreachable as error:
        said = (
            "todo: Syncthing folders stay paused for the move; start Syncthing, then run `steward init`: ",
        )
        print(log.inert(log.recordable(*said, *refusals.parts(error))))
        return
    for folder in resumed:
        try:
            syncthing.rest(environ, "/rest/db/scan", post=True, folder=folder)
        except syncthing.Unreachable as error:
            said = (
                f"todo: Syncthing did not finish scanning folder {folder}, so `steward resume` may refuse on "
                "the root's old name as another device's; once Syncthing's GUI shows that folder Up to Date, "
                "run `steward resume`: ",
            )
            print(log.inert(log.recordable(*said, *refusals.parts(error))))
