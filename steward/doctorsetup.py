"""Doctor's checks of what `steward init` sets up at the root, each naming its fix: the root's git repository
(`root.repo`), its sync to the owner's other machines (`sync`), Claude's memory (`memory`), the root's guard
(`root.guard`), its `local/`, which never syncs (`local`), and what still leads to the path the root moved
from (`moved`)."""

from __future__ import annotations

import os
import re
from pathlib import Path, PurePosixPath

from steward import (
    events,
    handoffsync,
    ignorefile,
    laneaction,
    move,
    orca,
    orcarepos,
    refusals,
    safefiles,
    samefile,
    syncblock,
    syncplan,
    syncrules,
    syncshare,
    syncthing,
)
from steward.config import Config
from steward.init import ORCA_REMOVE, guard_root, init_step
from steward.memory import UNMERGED, claude_memory, memory_overrides
from steward.move import MOVED, claude_dirs, move_record, moved_from, own_gits
from steward.orca import said
from steward.project import ProjectError, registered
from steward.refusals import Marked, Written
from steward.repositories import made_by_steward, root_git


def root_repo(root: Path) -> tuple[str, ...]:
    """Whether the project root is the local git repository Orca hosts the coordinator in (decision 22): a
    repository of its own that `steward init` made, so it holds no code and has a commit for Orca to check
    out, with no remote and a `.git` no Syncthing folder syncs, since it stays on this machine (§6.3). A
    remote's remedy is words, never a command: git writes a config through a link, a `.git` file or a
    `commondir`, which a lane may have made (§6.5), and a name may hold what no printed command can."""
    init = init_step(root)
    if not (root / ".git").exists():  # none at all, or the working tree of a directory above
        return "WARN", f"not a git repository of its own, so Orca cannot host the coordinator here; {init}"
    if not made_by_steward(root):  # a code checkout's, none for Orca to check out, or one git cannot read
        return "WARN", f"no `steward init` commit git can read; move {root / '.git'} away, then {init}"
    remove = (
        f"a remote, but it stays local; remove that remote's section from the git config of {root} by "
        "hand, after checking that git does not reach its git directory or config through a link"
    )
    # By their bytes, as git said them (`Written`), shown escaped and behind their marker, after the remedy:
    # a name may hold U+00A0, or bytes that are not UTF-8.
    remotes = root_git(root, "remote", check=False, errors="surrogateescape").split("\n")
    problems: list[tuple[str, ...]] = [
        Marked((remove,)).marked("The remote", Written(remote)) for remote in filter(None, remotes)
    ]
    if step := ignorefile.synced(root / ".git"):
        problems.append((f"a Syncthing folder may sync {root / '.git'}; {step}",))
    if problems:
        return "WARN", *laneaction.joined(problems)
    return "OK", f"{root} is a local git repository: steward's commit, no remote, its .git unsynced"


def sync(root: Path, environ: dict[str, str]) -> list[tuple[str, ...]]:
    """Why the root syncs to no other machine, each reason as a line's parts; none when it does (DESIGN §6.3):
    `~/Projects/.stignore` must hold steward's block as init writes it now (`syncplan.planned`), but for a
    line of a path that is gone, or of one it has in the disk's spelling too (`syncblock.current`), the root
    must sync correctly through ~/Projects (`syncshare.unsynced`, the predicate init and resume decide by
    too), and then the Syncthing folder that holds it (`handoffsync.folder_of`, which also refuses one paused
    or sending nothing) must load that `.stignore`, in Syncthing's own words where it cannot, and be shared
    with another device (`handoffsync.peers_of`). Each fix is named; `steward init` writes the block and makes
    the folder."""
    projects, init = syncrules.projects(environ), init_step(root)
    found: list[tuple[str, ...]] = []
    try:
        path = projects / ".stignore"
        roots, kept, text = syncplan.planned(projects, root)
        if syncblock.current(path, kept, text):
            text = kept  # what the root syncs by, any such line too
        else:
            found.append((f"{path} lacks steward's block as steward writes it now; {init}",))
        folders = syncthing.rest(environ, "/rest/config/folders")
        index = syncshare.indexed(environ, projects, folders)
        reasons = syncshare.unsynced(projects, root, (roots, kept, text), folders, index, init)
        found += reasons
        if not reasons:  # so the folder that holds the root is ~/Projects
            folder = handoffsync.folder_of(root, environ)[1]
            # Read anew from disk, where the folder's own state says so only after its next scan
            if said := syncthing.rest(environ, "/rest/db/ignores", folder=folder["id"])["error"]:
                unloaded = Marked(
                    (
                        f"Syncthing cannot load {path}, so it stops folder {folder['id']} at its next scan "
                        "and syncs nothing of it; correct what Syncthing names",
                    )
                )
                found.append(unloaded.marked("Syncthing said", Written(said)))
            if not handoffsync.peers_of(environ, folder):
                found.append(
                    (
                        f"Syncthing folder {folder['id']} ({projects}) is shared with no other device, so it "
                        "syncs nowhere; pair the other machine and share the folder with it",
                    )
                )
    except syncthing.SHAPE:
        found.append((syncthing.UNREAD,))
    except refusals.Refused as error:
        found.append(refusals.parts(error))
    return found


def root_guard(root: Path) -> tuple[str, ...]:
    """Whether the root's own files keep a coordinator session there, of either agent, from asking the owner
    interactively, and let a Codex coordinate (`init.guard_root`, #448, #593): a root made before that lacks
    it until init or resume writes it."""
    if unguarded := [said for guarded, said in guard_root(root, write=False).values() if not guarded]:
        return "WARN", "; ".join(unguarded)
    return "OK", "no coordinator session at the root can ask the owner interactively"


def memory(root: Path, environ: dict[str, str], synced: bool, repos: set[str]) -> list[tuple[str, str]]:
    """Whether Claude's memory path for the root leads to the root's `memory/` (`memory.link_memory`), and
    whether that syncs (`sync`'s answer, `synced`), each of Claude's overrides that moves its memory away
    from that path, so it is not shared, each folder of a machine's own notes that init moved into `memory/`,
    and each Syncthing conflict copy there, by resume's test (`syncrules.copied`) of a root whose `[[repos]]`
    are named `repos` (§6.3)."""
    shared, link = root / "memory", claude_memory(root, environ)
    init, path = init_step(root), f"Claude's memory path {link}"
    overrides = [("WARN", warning) for warning in memory_overrides(root, environ)]
    unmerged = re.compile(UNMERGED.format(host=events.HOST_ID.pattern, day=r"\d{4}-\d{2}-\d{2}"))
    if samefile.same(link, shared) and shared.is_dir() and not synced:
        found = "WARN", f"{link} leads to {shared}, which syncs to no other machine, as the sync line says"
    elif samefile.same(link, shared) and shared.is_dir():
        found = "OK", f"{link} leads to {shared}"
    elif samefile.same(link, shared):  # a link to a memory/ that is gone compares equal by its parent
        found = "WARN", f"{path} leads to {shared}, which is no directory; {init}, which makes it"
    elif not os.path.lexists(link):
        found = "WARN", f"{path} is missing; {init}, which links it to {shared}"
    elif link.is_dir() and not link.is_symlink():
        found = "WARN", f"{path} is a directory of its own; {init}, which moves its notes into {shared}"
    else:
        found = "WARN", f"{path} does not lead to {shared}; move its notes there and remove it, then {init}"
    return [
        *([] if overrides and found[0] == "OK" else [found]),  # an override leaves the link unused
        *overrides,
        *(
            ("WARN", f"{folder} holds notes init moved aside: merge them into {shared}, then delete it")
            for folder in sorted(shared.glob("unmerged-*"))
            if unmerged.fullmatch(folder.name)
        ),
        *(
            ("WARN", f"{copy} is a Syncthing conflict copy: merge what it adds into its note, then delete it")
            for copy in sorted(shared.rglob("*"))
            if syncrules.copied(PurePosixPath(*copy.relative_to(root).parts), repos)
        ),
    ]


def local(root: Path) -> tuple[str, str]:
    """Where this host keeps the project's runtime data (DESIGN §5), which never syncs (§6.3)."""
    local = root / "local"
    if step := ignorefile.synced(local):
        return "WARN", f"a Syncthing folder may sync {local}; {step}"
    return "OK", f"{local}: lane worktrees, logs, locks and launch records, watcher state, the cache"


def moved(project: Config, environ: dict[str, str], reachable: bool) -> list[tuple[str, ...]]:
    """What still leads to the path the root moved from (`moved_from`), each with the step that clears it:
    the Syncthing folders paused for the move, which stay so until `steward init`, run only after the `mv`
    but to abandon the move, as it resumes them with the block on the old path; its registration, Claude's
    project directory of the root or of a clone there, and a git directory
    of steward's that leads into it, which `steward init` clears (`move.finish`); and each Orca repo there,
    which only the owner can remove. One that cannot be looked at is named, never read as nothing left."""
    root = project.root
    init = init_step(root)
    try:
        old, recorded, folders = moved_from(root), move_record(root), move.paused(root)
    except OSError as error:
        return [("FAIL", f"{safefiles.local_dir(root) / MOVED} cannot be read: ", *refusals.parts(error))]
    finish = init
    if recorded == root:  # not moved yet: an init now resumes them with the block on this path
        finish = f"do the `mv` first, then run `steward init` at the new path; only to abandon it, {init}"
    left = [f"Syncthing folders {', '.join(folders)} are paused for the move; {finish}"] if folders else []
    if old is None:
        return [("FAIL", detail) for detail in left]
    try:
        if any(samefile.real(at) == samefile.real(old) for at in registered(environ)):
            left.append(f"{old} is still registered; {init}")
    except ProjectError as error:
        unread = f"steward cannot tell whether {old} is still registered: "
        return [*(("FAIL", detail) for detail in left), ("FAIL", unread, *refusals.parts(error))]
    left += [
        f"Claude's project directory {gone} is still keyed by {old}; {init}, which moves it to {new}"
        for gone, new in claude_dirs(old, root, project, environ)
    ]
    left += [f"{own} leads into {old}; {init}, which removes it" for own in own_gits(root, old)]
    failing = [("FAIL", detail) for detail in left]
    unknown = f"so Orca may still have a repo of {old}"
    try:
        orca_left = orcarepos.repos_under(environ, old) if reachable else []
    except orca.OrcaError as error:
        return [*failing, ("WARN", *said(error).then(f"; {unknown}"))]
    if not reachable and orca.cli(environ):
        return [*failing, ("WARN", f"Orca does not answer, {unknown}; run this again once it does")]
    return [
        *failing,
        *(
            ("FAIL", f"Orca still has {path}, of {old}, where the root was; {ORCA_REMOVE}")
            for path in orca_left
        ),
    ] or [("OK", f"{root} moved from {old}; nothing here leads there")]
