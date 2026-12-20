"""Whether a root syncs correctly through `~/Projects` (`unsynced`, DESIGN §6.3), the one predicate init,
doctor and resume decide by, and `~/Projects` made a Syncthing folder of its own (`share`)."""

from __future__ import annotations

import os
from collections.abc import Collection, Mapping
from pathlib import Path, PurePosixPath

from steward import ignorefile, refusals, samefile, syncblock, syncthing
from steward.refusals import Marked, Written

# The areas of a root the next machine needs, which no line of ~/Projects/.stignore may exclude (`unsynced`)
SYNCED = ("project.toml", "rules", "state", "memory", "vault")
FOLDER = "steward-projects"  # the ID of the ~/Projects folder steward creates (`share`)


def unsynced(
    projects: Path,
    root: Path,
    plan: tuple[list[Path], bytes, bytes],
    folders: list[dict],
    index: Collection[str],
    init: str,
) -> list[tuple[str, ...]]:
    """Why `root` does not sync correctly through `projects` (DESIGN §6.3), each reason as a line's parts with
    the fix that clears it; none when it does: the one predicate init (`share`), doctor and resume decide by,
    from `folders`, Syncthing's as its config lists them, `index`, the names at the top of the folder's index
    (`indexed`), and `plan`, `syncplan.planned`'s. It syncs correctly when no
    folder lies inside `projects`, as one there never reads `projects/.stignore`; none around it may sync
    it (`ignorefile.ignore_step`), as that one sends what the block excludes to its own peers; `projects` is a
    folder of its own, which `init`, the caller's `steward init`, makes; no line of `.stignore` as steward
    writes it provably excludes the root or an area of it the next machine needs (`SYNCED`), as Syncthing's
    first matching line decides (`ignorefile.decides`). That line, named by its number in the file on disk, is
    the owner's, or steward's of a checkout that became the project, which `init` drops. Nor may a name on
    this disk differ only by case, as a macOS peer folds it (`ignorefile.folded`), from one the folder holds:
    each project here and each directory on its way, and each name at the top of its index, another device's
    too (#471). A case-insensitive disk holds the two as one entry, where Syncthing brings neither beside the
    other and reports a case conflict in its GUI alone. The one to rename is the name that is no project
    here."""
    roots, kept, text = plan
    found: list[tuple[str, ...]] = []
    then = f"then {init}, which makes {projects} a folder of its own"
    real = Path(samefile.real(projects))
    tops = [(Path(each["path"]).expanduser(), each) for each in folders if each.get("path")]
    for top, each in tops:
        if samefile.within(top, projects) and not samefile.same(top, projects):
            found.append(
                (
                    f"Syncthing folder {each['id']} at {top} lies inside {projects}, so it never reads "
                    f"{projects / '.stignore'}; remove it in Syncthing's GUI (steward changes no folder of "
                    f"yours, and its files stay on disk), {then}",
                )
            )
        elif up := next((up for up in real.parents if samefile.same(up, top)), None):
            parts = real.relative_to(up).parts
            add = f"add the line {ignorefile.literal(PurePosixPath(*parts))} to {top / '.stignore'}"
            if step := ignorefile.ignore_step(up, parts, True, add):
                found.append(
                    (
                        f"Syncthing folder {each['id']} at {top} may sync {projects}, and reads no "
                        f"{projects / '.stignore'}, so it would send what steward's block excludes; {step} "
                        f"(steward changes no folder of yours), {then}",
                    )
                )
    if not found and not any(samefile.same(top, projects) for top, _ in tops):
        found.append(
            (f"{projects} is no Syncthing folder, so none reads its .stignore; {init}, which makes it one",)
        )
    # Each line as Syncthing's first match reads it, the owner's below the block too
    path, lines = projects / ".stignore", ignorefile.lines_of(text)
    at = next(each for each in roots if samefile.same(each, root)).relative_to(projects)
    for each in (at, *(at / area for area in SYNCED)):
        directory = each.name != "project.toml"  # whose files a line with a slash at its end keeps out
        if (decided := ignorefile.decides(lines, each.parts, below=directory)) is not None and decided[1]:
            line = lines[decided[0]]
            step = init if line in syncblock.block(path, text) else "remove that line"
            excludes = Marked(
                (
                    f"{path} line {ignorefile.lines_of(kept).index(line) + 1} excludes {projects / each} "
                    f"from the sync, so it stays on this machine; {step}",
                )
            )
            found.append(excludes.marked("The line", Written(line.strip(ignorefile.SPACES))))
            break
    here = [PurePosixPath(*each.relative_to(projects).parts) for each in roots]
    ours = {up for path in here for up in (path, *path.parents) if up.parts}  # each project, each on its way
    seen: set[PurePosixPath] = set()  # each name on this disk the check lists
    clashes: dict[frozenset[PurePosixPath], tuple[PurePosixPath, PurePosixPath]] = {}  # each pair once
    for known in sorted({*ours, *map(PurePosixPath, index)}):  # each parent one the scan walked
        for name in os.listdir(projects / known.parent):
            seen.add(disk := known.parent / name)
            if name != known.name and ignorefile.folded(name, True) == ignorefile.folded(known.name, True):
                clashes.setdefault(frozenset((disk, known)), (disk, known))
    for disk, known in sorted(clashes.values()):
        stray, kept = (known, disk) if disk in ours else (disk, known)  # the one that is no project here
        named = [
            f"{projects / each}{'' if each in seen else ', which another device has in the folder,'}"
            for each in (stray, kept)
        ]
        step = (
            f"rename or move {projects / stray} out of {projects}"
            if stray in seen
            else "on the device that has it, rename or move it out of the folder"
        )
        found.append(
            (
                f"{named[0]} differs from {named[1]} only by case, and a case-insensitive disk, as a Mac's, "
                "holds the two as one entry, where Syncthing brings neither beside the other and reports "
                f"a case conflict; {step}",
            )
        )
    return found


def indexed(environ: Mapping[str, str], projects: Path, folders: list[dict]) -> list[str]:
    """The names at the top of Syncthing's index of the folder at `projects` (`/rest/db/browse`), each
    device's that shares it, which `unsynced` compares by case with this disk's: none while no folder in
    `folders` is there, or while it is paused, as Syncthing then keeps no index of it. Nor while the index
    counts as many items as this device has, this device needs none (`/rest/db/status`) and no two names at
    the top of `projects` fold alike: each name the browse would list is then this device's, on this disk as
    its last scan found it, so none clashes with another here. Until a scan ends the index can hold a name
    this disk no longer has, as a resumed folder's holds the root's old one; the browse would list it. The
    counts cost Syncthing the same however large the folder, where a browse walks its whole index (#530)."""
    for each in folders:
        if each.get("path") and samefile.same(Path(each["path"]).expanduser(), projects):
            if each.get("paused"):
                return []
            counts = syncthing.rest(environ, "/rest/db/status", folder=each["id"])
            if counts["globalTotalItems"] == counts["localTotalItems"] and not counts["needTotalItems"]:
                names = os.listdir(projects)
                if len({ignorefile.folded(name, True) for name in names}) == len(names):
                    return []
            tree = syncthing.rest(environ, "/rest/db/browse", folder=each["id"], levels="0")
            return [str(entry["name"]) for entry in tree]
    return []


def share(
    projects: Path,
    root: Path,
    plan: tuple[list[Path], bytes, bytes],
    environ: Mapping[str, str],
    init: str,
) -> tuple[str, ...]:
    """`projects` (~/Projects) as a Syncthing folder of its own (DESIGN §6.3), which init asks for once it has
    written steward's block of its `.stignore` (`plan`, `syncplan.planned`'s), so nothing steward excludes is
    ever shared: a folder there already, matched by identity, is left as it is; else one is made through the
    REST API, labelled Projects, sending and receiving, with this device alone, for the owner to share with
    each machine they pair. Never another folder, and none while the root would not sync correctly with it
    there (`unsynced`, by `init`, the step that names the root), as another folder would then sync its files
    too: its first reason is the owner's step. Nor while a folder holds `FOLDER` already, as Syncthing
    replaces the folder a POST names by its ID. What it did, as a line's parts; where it made nothing, the
    steps the owner takes instead, as where Syncthing cannot be asked."""
    steps = (
        f"in Syncthing's GUI, add the folder {projects}, labelled Projects, of type Send & Receive (its "
        "Advanced tab), and share it with the other machine once the two are paired"
    )
    folder = {"id": FOLDER, "label": "Projects", "path": str(projects), "type": "sendreceive"}
    try:
        listed = syncthing.rest(environ, "/rest/config/folders")
        tops = [(Path(each["path"]).expanduser(), each) for each in listed if each.get("path")]
        held = next((each for top, each in tops if samefile.same(top, projects)), None)
        # As if the folder steward makes were there, so it is made only where the root then syncs correctly
        try:
            index = indexed(environ, projects, listed)
        except (syncthing.Unreachable, *syncthing.SHAPE):
            index = []  # doctor's `sync` line names this; the folder is there all the same
        if reasons := unsynced(projects, root, plan, listed if held else [*listed, folder], index, init):
            first, *marked = reasons[0]
            return (f"todo: {first}", *marked)
        if held:
            return (f"ok: {projects} is Syncthing folder {held['id']}",)
        if taken := next((top for top, each in tops if each["id"] == FOLDER), None):
            return (
                f"todo: Syncthing folder {FOLDER} is at {taken}, and Syncthing would replace it by a folder "
                f"of that ID, so steward makes none; {steps}",
            )
        me = syncthing.rest(environ, "/rest/system/status")["myID"]
        syncthing.rest(
            environ, "/rest/config/folders", post=True, body=folder | {"devices": [{"deviceID": me}]}
        )
    except syncthing.SHAPE:
        return (f"todo: {syncthing.UNREAD}, so steward made no folder; {steps}",)
    except syncthing.Unreachable as error:
        return (f"todo: {steps}; steward made none: ", *refusals.parts(error))
    return (
        f"created: Syncthing folder {FOLDER} at {projects}, with this device alone; share it with the other "
        "machine once the two are paired",
    )
