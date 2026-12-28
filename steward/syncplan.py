"""Steward's block of `~/Projects/.stignore` planned from the projects under `~/Projects` (`scan`): anew,
as a person's init writes it (`planned`), or with only the lines it lacks, as a write no person ran
(`added`, #669); its one writer (`write`, `keep_out`); and `steward watch sync`, which adds what the block
lacks while a root coordinates here."""

from __future__ import annotations

import contextlib
import functools
import os
import stat
from collections.abc import Callable, Collection, Iterator, Mapping
from pathlib import Path, PurePosixPath
from typing import TypeVar

from steward import (
    config,
    dispatch,
    events,
    filesystem,
    ignorefile,
    locks,
    log,
    refusals,
    repositories,
    safefiles,
    samefile,
    syncblock,
    syncrules,
    watch,
)
from steward.config import ConfigError
from steward.project import registry_path
from steward.refusals import Marked, Refusal, Refused, Written

STOPS = frozenset({".git", "node_modules"})  # what the scan of ~/Projects never enters
T = TypeVar("T")


@contextlib.contextmanager
def _left_out(faults: dict[Path, Refused] | None, place: Path) -> Iterator[None]:
    """Where a write no person ran collects `faults`, a refusal raised in here leaves `place` alone out of it,
    and is kept by it; without `faults` it refuses the whole, as a person's init does."""
    try:
        yield
    except Refused as fault:
        if faults is None:
            raise
        faults.setdefault(place, fault)


def scan(
    projects: Path,
    new: Path | None = None,
    out: Collection[PurePosixPath] = (),
    faults: dict[Path, Refused] | None = None,
) -> tuple[list[Path], list[Path]]:
    """The project roots under `projects` (each directory that holds a project.toml) and the other git
    checkouts there (each that holds a `.git` and no project.toml), at any depth, under a `src/` too, by one
    walk, bounded: it enters neither, since a project's root holds its own (§5) and a checkout is excluded
    whole, nor a `.git` or a `node_modules` anywhere (`STOPS`), nor Syncthing's own (`syncrules.own`), whose
    `.stversions` keeps old copies of projects, nor a path `out` of the sync already, such as the `local` of a
    project that is gone, with a lane's worktree. A directory steward cannot list refuses
    (`filesystem.unlooked`), and so does a project or a checkout with a line break in a name of its path under
    `projects`, an ancestor's too, as no `.stignore` line can hold one. With `faults` each is left out alone
    (`_left_out`), and a checkout is neither listed nor an end to the walk, so a project in one is found.
    `new`, a path under `projects` init is about to make a root, is one where the walk reaches it: there
    already, or, below the deepest directory on its way the walk enters, not there yet, with no name the walk
    would not enter. The walk enters `new`, so what is below it is found (`planned` refuses it)."""
    roots, others, deepest = [], [], projects

    def unlisted(error: OSError) -> None:
        with _left_out(faults, Path(error.filename)):
            filesystem.unlooked(error)

    for top, directories, files in filesystem.walk(projects, onerror=unlisted):
        at, root = Path(top), None
        with _left_out(faults, at):
            root = "project.toml" in files and filesystem.probe(stat.S_ISREG, at / "project.toml")
        if root is None:
            directories[:] = []
            continue
        if at != new and (root or (faults is None and ".git" in (*directories, *files) and at != projects)):
            (roots if root else others).append(at)
            directories[:] = []
            continue
        if at == new:
            roots.append(at)
        directories[:] = sorted(n for n in directories if n not in STOPS and not syncrules.own(n))
        directories[:] = [n for n in directories if PurePosixPath(at.relative_to(projects), n) not in out]
        if new is not None and new.is_relative_to(at):
            deepest = at
    if new is not None and new not in roots:
        rest = new.relative_to(deepest).parts
        if not os.path.lexists(deepest / rest[0]) and not any(n in STOPS or syncrules.own(n) for n in rest):
            roots.append(new)

    def fits(at: Path) -> bool:  # each name of its path under ~/Projects is in its .stignore line
        names = at.relative_to(projects).parts
        with _left_out(faults, at):
            if broken := next((n for n, name in enumerate(names, 1) if any(c in name for c in "\r\n")), None):
                named = projects.joinpath(*names[:broken])
                raise Refused(
                    f"{named} holds a line break in its name, which no .stignore line can hold; rename it"
                )
            return True
        return False

    return [*filter(fits, roots)], [*filter(fits, others)]


def tool_root(projects: Path) -> Path | None:
    """The project root of the checkout steward runs from, `<root>/src/<repo>` (decision 22), wherever the
    home and the layout put it, never a path of its own (#646): one strictly below `projects` even with no
    project.toml yet, a second machine's waiting for the first sync (#471), or one elsewhere that holds its
    project.toml, where init would otherwise write one at a guess. None for every other checkout, a lane's
    tree among them, and for `projects` itself, which holds every project."""
    root = dispatch.CHECKOUT.parent.parent
    if dispatch.CHECKOUT.parent.name != "src" or samefile.same(root, projects):
        return None
    return root if samefile.within(root, projects) or (root / "project.toml").is_file() else None


def planned(projects: Path, root: Path, *, new: bool = False) -> tuple[list[Path], bytes, bytes]:
    """The project roots under `projects` (`scan`), and what `projects/.stignore` holds and is to hold, with
    steward's block from them anew (`syncblock.stignore`), as a person's init writes it and doctor checks it.
    A path of a project's own that the block had stays while it is on this disk at that path, spelled as the
    disk spells it now (`syncblock.on_disk`), whatever a project.toml says now, so no delisted clone syncs
    there, nor the `local` of a project that is gone (`_stays`, #669); a root's move takes both from that
    path, so `handoff --here` refuses before it (`move.stranded`). Refused where `root` is not among them, as
    no block would exclude what steward makes there; where a project.toml does not load, naming its file and
    key, as its own commands would refuse it;
    where a project's `src`, `local` or listed `src/<repo>` is a link (`unlinked`), the tool's project too;
    where `new`'s root holds a project or a checkout, its `src/` too, as each later walk stops at the new
    root, so `.stignore` would lose their lines and what they exclude would sync; and where the block excludes
    a root, as one under a directory a whole-tree line names (a `target`, a `Target` too, as a macOS peer
    reads every line ignoring case), naming the move, so steward never writes a block that keeps a project it
    registers on this machine. Refused, too, where `root` is `projects` itself, which holds every project.
    With `new`, `root` is one init is about to write the skeleton project.toml in, a project that lists no
    repo, so each refusal comes before init writes anything in the folder."""
    if not samefile.within(root, projects):
        raise Refused(
            f"{root} is not under {projects}, the Syncthing folder steward sets up (DESIGN §6.1), so it "
            "syncs to no other machine; move the project there"
        )
    if samefile.same(root, projects):
        raise Refused(
            f"{root} is the Syncthing folder that holds every project, so it is none itself; make the "
            "project in a directory under it"
        )
    file, here = projects / ".stignore", syncrules.under(projects, root)
    kept = ignorefile.held(file)
    had = dict.fromkeys(syncblock.on_disk(projects, at) for at in syncblock.listed(file, kept))
    stays = [at for at in had if at and _stays(projects, here, at)]
    named = here if new else None
    roots, others = scan(projects, named, stays)
    _reached(projects, root, roots)
    blocks, others = _blocks(projects, roots, others, named)
    for at, names in blocks.items():  # each path the block excludes is the one steward writes to
        unlinked(projects / at, names)
    if named is not None:
        new_root = PurePosixPath(*named.relative_to(projects).parts)
        listing = (
            f"for a project on no other machine yet, have each checkout that must not sync at {named / 'src'}"
            f"/<name>, write {named / 'project.toml'} with a `[[repos]]` entry for each, then run `steward "
            "init` there without `--new`; else move the checkout out"
        )
        for what, paths, step in (
            ("project", sorted(blocks), "make the new project elsewhere"),
            ("git checkout", others, listing),
        ):
            if inside := next((path for path in paths if new_root in path.parents), None):
                raise Refused(
                    f"{named} holds the {what} {projects / inside}, and steward's scan of {projects} stops "
                    "at a project, so with one around it .stignore would lose its lines and what they "
                    f"exclude would sync; {step}"
                )
    ours = syncblock.ignores(blocks, others)
    lines = ours.split("\n")  # the block alone, which has no include
    for found in roots:
        names = found.relative_to(projects).parts
        # the directory it names, on the way
        if (decided := ignorefile.decides(lines, names, fold=True)) is not None:
            out = next(
                projects.joinpath(*names[:n])
                for n in range(1, len(names) + 1)
                if ignorefile.decides(lines, names[:n], fold=True)
            )
            excludes = Marked(
                (
                    f"steward's block of {projects / '.stignore'} excludes {out}, so the project {found} "
                    f"there would sync to no other machine; move the project out of {out}",
                )
            )
            raise Refusal(*excludes.marked("The line", Written(lines[decided[0]])))
    return roots, kept, syncblock.stignore(file, kept, [*syncrules.blocked(blocks), *stays], others, ours)


def _reached(projects: Path, root: Path, roots: list[Path]) -> None:
    """Refused where `root` is none of `roots`, which the scan found."""
    if not any(samefile.same(found, root) for found in roots):
        raise Refused(
            f"steward's scan of {projects} does not reach {root}, as it enters no project, checkout, .git "
            "or node_modules on its way, so no block of .stignore would exclude what steward makes "
            "there; move the project where the scan reaches it"
        )


def _stays(projects: Path, here: Path, at: PurePosixPath) -> bool:
    """Whether a person's init for the root `here` keeps the line of `at`, a path on this
    disk that the block had for a project: one in a form of a project's own (`syncrules.blocked`), and neither
    the root nor above it, nor in a project but as that one's own, as either would hide what syncs."""
    if here.is_relative_to(projects / at):
        return False
    # Steward's own names too may be on the disk in another case (`Local`), which a Mac opens as steward's
    form = filesystem.folded(str(at))
    owners = {
        up
        for up in at.parents
        if form in {filesystem.folded(str(own)) for own in syncrules.blocked({up: [at.name]})}
    }
    inside = {up for up in at.parents if filesystem.probe(stat.S_ISREG, projects / up / "project.toml")}
    return bool(owners) and inside <= owners


def added(projects: Path, root: Path, *, new: bool = False) -> tuple[dict[Path | str, Refused], bytes, bytes]:
    """What `projects/.stignore` holds, and is to hold after a write no person ran (#669): each line of a
    project's own (`syncrules.blocked`) that steward's block lacks inserted, every byte kept, as a
    project.toml that is away, cut or of fewer repos says nothing of what is still on this disk; with `new`,
    `root` is one init waits for. First come the faults, with why, for the caller to tell: by its path, each
    place left out alone (a directory steward cannot list, a project.toml that does not load, a link, a name
    no line can hold, `root` where the scan does not reach it), and by its text, each line of the owner's that
    a person's init would refuse for (`syncblock.unproven`), which stops no insertion. A file with no block
    yet gets a whole one, the only such write to name other checkouts, so what hides one of those, or `root`,
    refuses."""
    path, faults = projects / ".stignore", {}
    kept = ignorefile.held(path)
    has = syncblock.block(path, kept)
    out = ignorefile.paths(has or ())
    left = None if has is None else faults  # a first block waits for each cause
    named = syncrules.under(projects, root) if new else None
    roots, others = scan(projects, named, out, left)
    known = any(samefile.within(root, at) for at in (*faults, *map(projects.joinpath, out)))
    if samefile.within(root, projects) and not known and (has is None or (root / "project.toml").is_file()):
        with _left_out(left, root):
            _reached(projects, root, roots)
    blocks, others = _blocks(projects, roots, others, named, faults)
    text = syncblock.stignore(path, kept, [], others, syncblock.ignores({}, others)) if has is None else kept
    for at in sorted(blocks):
        with _left_out(faults, projects / at):
            unlinked(projects / at, blocks[at])
            text = syncblock.stignore(path, text, syncrules.blocked({at: blocks[at]}))
    lets_in = syncblock.unproven(
        path, ignorefile.lines_of(text), ignorefile.paths(syncblock.block(path, text))
    )
    return faults | {line: why for line, why in lets_in if line}, kept, text


def _blocks(
    projects: Path,
    roots: list[Path],
    others: list[Path],
    named: Path | None = None,
    faults: dict[Path, Refused] | None = None,
) -> tuple[dict[PurePosixPath, set[str]], list[PurePosixPath]]:
    """The names of each project's repos, by its path under `projects`: each of `roots`' as its project.toml
    lists them, none for `named`, which has none yet, and that of the checkout steward runs from, in whose
    root a project.toml may be yet to come; and the path there of each of `others` but a clone one of them
    lists. A project.toml that does not load refuses, or leaves its project out (`_left_out`)."""
    blocks: dict[PurePosixPath, set[str]] = {}
    # The tool's clone syncs by no folder, its root's project.toml there or not (#471); no root outside it
    if (tool := tool_root(projects)) and samefile.within(tool, projects):
        blocks[PurePosixPath(*syncrules.under(projects, tool).relative_to(projects).parts)] = {
            dispatch.CHECKOUT.name
        }
    for found in roots:
        with _left_out(faults, found):
            try:
                names = set() if found == named else {repo.name for repo in config.load(found).repos}
            except ConfigError as error:
                raise Refusal(
                    f"steward cannot read the repos of {found / 'project.toml'}: ", *refusals.parts(error)
                ) from None
            blocks.setdefault(PurePosixPath(*found.relative_to(projects).parts), set()).update(names)
    # a clone a project lists has its line there, `steward`'s before it syncs
    listed = set(syncrules.blocked(blocks))
    paths = [PurePosixPath(*other.relative_to(projects).parts) for other in others]
    return blocks, [path for path in paths if path not in listed]


def unlinked(project: Path, repos: Collection[str]) -> None:
    """Refused where the project's `src`, its `local` or a `src/<repo>` of `repos` is a link, by lstat:
    steward's block of `.stignore` excludes each by its path (DESIGN §6.3), and Syncthing follows no link, so
    what the link leads to syncs by its own path, where it is in the folder, which no line excludes."""
    for path in (project / "src", project / "local", *(project / "src" / name for name in sorted(repos))):
        if filesystem.probe(stat.S_ISLNK, path, follow=False):
            raise Refused(
                f"{path} is a link, and steward's block of .stignore excludes it by that path alone, so what "
                "it leads to would sync by its own; replace the link with a directory, what it leads to "
                "moved there"
            )


def write(projects: Path, environ: Mapping[str, str], plan: Callable[[], tuple[T, bytes, bytes]]) -> tuple:
    """Write `projects/.stignore` by `plan` (`added`, or a person's init's `planned`), which ends in
    what it holds and is to hold, where the two differ, and return the plan written. Its one writer, under
    this host's lock from the plan to the write, so none puts back a block another has brought up to date
    since (#669). No lock of steward's binds an editor or Syncthing's GUI, so the file is read again right
    before the write, and planned anew where it was saved meanwhile. Taken inside init's lock
    (`repositories.locked`), never around it."""
    registry, path = registry_path(environ), projects / ".stignore"
    cause = f"steward cannot take the lock of its block of {path}, so it does not write it"
    with locks.locked(registry.with_name("stignore.lock"), top=registry.parent, cause=cause):
        found, kept, text = plan()
        while kept != text and ignorefile.held(path) != kept:
            found, kept, text = plan()
        if kept != text:
            repositories.written(
                path, stat.S_IFREG, functools.partial(safefiles.replace, path, text, top=projects)
            )
    return found, kept, text


def keep_out(root: Path, project: config.Config, environ: Mapping[str, str]) -> None:
    """Add to steward's block of `~/Projects/.stignore` what it lacks (`added`), as `steward watch
    sync` does, so a root that synced in a moment ago, or a repo listed since, sends nothing it keeps here
    (#669); refused, with the file unchanged, for a fault of the root or a folder above it, or of a first
    block, as any other's is `watch sync`'s to tell, and where the whole file as planned does not provably
    ignore what the root, which lists `project`'s repos, keeps here (`syncblock.keeps`), naming the line. A
    root elsewhere syncs by no block."""
    projects = syncrules.projects(environ)

    def plan() -> tuple[dict[Path | str, Refused], bytes, bytes]:
        """`added`'s plan, refused before `write` writes it."""
        faults, kept, text = added(projects, root)
        for place, fault in faults.items():
            if isinstance(place, Path) and samefile.within(root, place):
                raise fault
        syncblock.keeps(projects, root, [repo.name for repo in project.repos], text)
        return faults, kept, text

    if samefile.within(root, projects):
        write(projects, environ, plan)


# `steward watch sync`: what steward's block lacks, again and again, while a root coordinates here (#669).


def _tick(root: Path, environ: dict[str, str], *_) -> None:
    """Add to steward's block of this machine's `~/Projects/.stignore` what the projects there need and it
    lacks (`added`), and say in the log why that cannot be, for all, for a place it left out or for
    an owner's line: each cause (`sync.stuck`) that did not stand at the last tick (`watch.told`), and each
    of that tick's that this one does not find (`sync.cleared`), so one that comes back is said again whatever
    else stands, and one that another fault hid is said once more when it is seen again. For a root elsewhere,
    only where the file holds steward's marker lines, as no one set up the sync there otherwise."""
    projects, told = syncrules.projects(environ), watch.told(root, environ, "sync")
    path, causes = projects / ".stignore", {}
    faults, kept, text = {}, b"", b""
    try:
        if samefile.within(root, projects) or syncblock.block(path, ignorefile.held(path)) is not None:
            faults, kept, text = write(projects, environ, functools.partial(added, projects, root))
    except watch.ERRORS as error:
        faults = {path: error}
    for place, error in faults.items():
        lead = f"steward cannot keep all out of the sync that its block of {path} should; clear the cause: "
        why = Marked((lead, *refusals.parts(error)))
        # An owner's line is told by itself, as its number moves with the lines above it
        cause = log.fitted(*([refusals.Written(place)] if isinstance(place, str) else why.split()[0]))
        causes.setdefault(cause, log.fitted(*why))
    for cause in told - causes.keys():
        _say(root, environ, "sync.cleared", cause=cause)
    for cause, why in causes.items():
        if cause not in told:
            _say(root, environ, "sync.stuck", cause=cause, text=why)
    if kept != text and not faults:
        _say(root, environ, "sync.written", text=f"steward's block of {path} is up to date")


def _say(root: Path, environ: dict[str, str], kind: str, **data: str) -> None:
    """Log `kind` of steward's block, as the watcher."""
    who = {"actor": "monitor:sync", "subject": "sync:.stignore"}
    events.append(root, kind, **who, data=data, environ=environ, inline=("cause",))


watch.WATCHERS["sync"] = watch.Watcher(
    "SYNC once when steward's block of this machine's ~/Projects/.stignore cannot keep out all it should, "
    "with the cause; else it adds the lines of each project that appears there or lists a new repo",
    {"sync.stuck": "SYNC"},
    _tick,
    interval=60.0,
)
