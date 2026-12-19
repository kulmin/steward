"""Syncthing: what steward's own rules sync of a project (`excluded`, DESIGN §6.3), the `~/Projects/.stignore`
steward writes from them (`planned`) and the folder it shares (`share`), whether a folder syncs a path, read
from the `.stfolder` markers and the `.stignore` files, and its REST API (`rest`), the one way steward asks
Syncthing anything (DESIGN §6.6)."""

from __future__ import annotations

import contextlib
import ipaddress
import itertools
import json
import os
import re
import stat
import sys
import unicodedata
import urllib.parse
import xml.etree.ElementTree as ElementTree
from collections.abc import Collection, Iterable, Iterator, Mapping
from pathlib import Path, PurePosixPath

from steward import config, dispatch, events
from steward.config import ConfigError
from steward.dispatch import Marked, Refusal, Refused, Written
from steward.project import registered

WILDCARDS = frozenset("*?[]{}\\")
# What Syncthing trims off a line, by Go's `TrimSpace`: what `str.strip` does but U+001C to U+001F
SPACES = "".join(char for char in map(chr, range(0x3001)) if char.isspace() and not "\x1c" <= char <= "\x1f")
TIMEOUT = 5.0  # seconds a REST call may take, so a Syncthing that hangs never hangs steward
# The REST calls that walk the folder, a scan its files and the others its whole index (Syncthing v2 took 12 s
# to browse 66,000 entries on a host at load 22, #530), and the seconds one of them may take
WALKS = frozenset({"/rest/db/scan", "/rest/db/browse", "/rest/db/need", "/rest/db/completion"})
WALK_WAIT = 120.0
# A GUI that listens on every address is asked at its loopback one
UNSPECIFIED = {"0.0.0.0": "127.0.0.1", "::": "::1", "": "127.0.0.1"}
# §6.3's whole-tree exclusions, which `.stignore` writes first: each name at any depth (`(?d)**/<name>`), and
# each file that ends in a suffix (`**/*<suffix>`)
TREE = (
    "node_modules",
    "dist",
    ".turbo",
    ".angular",
    ".nx",
    "coverage",
    ".pnpm-store",
    "target",
    ".venv",
    "__pycache__",
)
SUFFIXES = (".db-wal", ".db-shm")
# The dot-name beside `src/<name>` that a repo's clone is made in, then renamed to it (`init.clone`), and
# the one at the root that its local repository is made in, then renamed to `.git` (`init._repository`)
STAGING, ROOT_STAGING = ".{}.clone", ".git.partial"
GO_LOWER = {0x130: "i"}  # where Go's `unicode.ToLower` lowers a character other than `str.lower` does alone
# The one name Syncthing gives a conflict copy of `<stem><ext>` (`conflictName`, v2.1.7): the date and time it
# made it, the 7 base32 characters of the device that wrote the other version, and Go's `filepath.Ext`, which
# is empty or one dot and no other; `[0-9]`, as Python's `\d` takes other scripts' digits too
CONFLICT = re.compile(r"(?s)(?P<stem>.*)\.sync-conflict-[0-9]{8}-[0-9]{6}-[A-Z2-7]{7}(?P<ext>(?:\.[^.]*)?)")
STOPS = frozenset({".git", "node_modules"})  # what the scan of ~/Projects never enters
# The areas of a root the next machine needs, which no line of ~/Projects/.stignore may exclude (`unsynced`)
SYNCED = ("project.toml", "rules", "state", "memory", "vault")
# The lines around steward's block in ~/Projects/.stignore (DESIGN §6.3); each line outside is the owner's
BEGIN = b"// steward: its block begins; steward writes it anew from each project.toml under ~/Projects"
END = b"// steward: its block ends; every line outside the block is the owner's, kept as it is"
OTHERS = "// 3. each other git checkout under ~/Projects, whole"  # the projects' own lines come before it
FOLDER = "steward-projects"  # the ID of the ~/Projects folder steward creates (`share`)
SHAPE = (KeyError, TypeError, AttributeError, ValueError)  # what an answer in another shape raises
PAUSED = "sync-paused"  # in `local/`: the folders `pause` paused for a move of the root, an ID per line
UNREAD = "Syncthing answers in a shape steward does not read"
# The lines that change how Syncthing reads the rest, which steward does not follow: a file read in, and the
# escape character for each line after it, steward's block too
ESCAPE = "#escape"  # its line sets the escape character
INCLUDE = "#include"  # its line reads another file's lines in its place
DIRECTIVES = (INCLUDE, ESCAPE)
# Why an `#escape=` line keeps steward from proving what a `.stignore` ignores, and the step that clears it
ESCAPED = "with the escape character it sets, and refuses the whole file where it stands below a pattern"
UNESCAPE = "take that line out and escape with a backslash"
# Why an `#include` line keeps steward from proving what follows it, and the step that clears it
INCLUDED = "as Syncthing reads the lines of the file it names in its place, and steward does not follow it"
INLINE = "put the lines of its file in place of that line"
# Why a `!` line keeps steward from proving what a line below it excludes, and the step that clears it
REINCLUDED = "as Syncthing's first matching line decides, and it may bring back what a line below it excludes"
NARROW = (
    "put it below every line that excludes {0}, or narrow it so it cannot reach there; either way, what it "
    "brings back under {0} stops syncing through this folder"
)


def excluded(path: PurePosixPath, repos: Collection[str]) -> bool:
    """Whether steward's own sync rules (DESIGN §6.3) keep `path`, relative to a project's root whose
    `[[repos]]` are named `repos`, out of Syncthing: a whole-tree exclusion (`TREE`, `SUFFIXES`), or the
    project's block, its `local`, each repo's clone under `src/` and the name it is made in (`STAGING`), the
    name the root's repository is made in (`ROOT_STAGING`), and every `.git`, the root's own included. The one
    definition of what steward syncs: `.stignore`'s generation writes it as lines, and handoff needs each file
    it leaves (§6.6 step 6). Each name is compared as Syncthing's matcher compares it (`folded`): steward's
    own are lowercase, so the path's and the repos' alone are folded."""
    parts = [folded(part) for part in path.parts]
    return (
        not {".git", *TREE}.isdisjoint(parts)
        or folded(path.name).endswith(SUFFIXES)
        or parts[:1] in (["local"], [ROOT_STAGING])
        or (len(parts) > 1 and parts[0] == "src" and parts[1] in {folded(name) for name in _clones(repos)})
    )


def needed(path: PurePosixPath, repos: Collection[str]) -> bool:
    """Whether the next machine needs `path`, relative to a project's root whose `[[repos]]` are named
    `repos`: what steward's own sync rules leave to Syncthing (`excluded`, at each level of it, as a pattern
    that matches a directory ignores all below it), but what steward never reads: a name that starts with a
    dot (a .DS_Store, steward's staging files; `init` writes the root's .gitignore anew) and Syncthing's own
    (`own`). The one definition of the needed set: handoff needs each such file of the root (§6.6 step 6),
    and resume each that Syncthing has yet to bring (step 2). `excluded` at each level is `excluded` of the
    whole path and each name's suffix, so a check costs the path's depth, not its square."""
    return not excluded(path, repos) and not any(
        part[0] == "." or own(part) or folded(part).endswith(SUFFIXES) for part in path.parts
    )


def copied(path: PurePosixPath, repos: Collection[str]) -> bool:
    """Whether `path`, relative to a project's root whose `[[repos]]` are named `repos`, is a conflict copy
    (`original`) that syncs (`excluded`): the one test of resume's refusal, over all that syncs of the root,
    and of doctor's, its FAIL over the log, whose copies no view reads (#496), and its WARN over memory."""
    return original(path.name) is not None and not excluded(path, repos)


def original(name: str) -> str | None:
    """The name of the file that `name` is Syncthing's conflict copy of, or None when it is no conflict copy
    (`CONFLICT`): the one test of a conflict copy, whatever else holds `.sync-conflict-` in its name."""
    match = CONFLICT.fullmatch(name)
    return match["stem"] + match["ext"] if match else None


def merge(copy: Path) -> Marked:
    """The step for a conflict copy (`copied`), in the words resume's refusal and doctor's FAIL share."""
    two = "a Syncthing conflict copy is there, as two machines wrote one file; merge it into that file"
    return Marked((f"{two}, then remove the copy",)).marked("The copy", Written(str(copy)))


def own(name: str) -> bool:
    """Whether `name` is one of Syncthing's own, which steward never takes for a project or a file the next
    machine needs: the folder's marker (`.stfolder`), its versions (`.stversions`, which keeps each old copy
    under its own names, a project.toml too), a conflict copy (`original`, which resume refuses until the
    owner merges it) and a file a pull writes before its rename (`.syncthing.<name>.tmp`). The one
    definition of Syncthing's names, which the needed set (`needed`) and resume's scan of ~/Projects read."""
    return (
        name in (".stfolder", ".stversions")
        or original(name) is not None
        or (name.startswith(".syncthing.") and name.endswith(".tmp"))
    )


def ignores(blocks: Mapping[PurePosixPath, Collection[str]], others: Collection[PurePosixPath]) -> str:
    """Steward's block of `~/Projects/.stignore`, as §6.3 generates it from `excluded`'s rules, which init
    writes between its marker lines (`stignore`): the whole-tree exclusions first,
    every `.git` among them, then each project's block (`blocks`: its path under ~/Projects and the names of
    its repos), its root's `.git` and the name it is made in, its listed clones under `src/`, each beside the
    name it is made in, and its `local`, then each other checkout under ~/Projects whole (`others`). It has no
    `!` include, so nothing comes back into what an exclusion drops. Each name is written literally, each
    character Syncthing reads as a pattern's escaped."""
    lines = [
        "// 1. whole-tree exclusions, all before any `!` line",
        *(f"(?d)**/{name}" for name in TREE),
        "**/.git",
        *(f"**/*{suffix}" for suffix in SUFFIXES),
        "// 2. each project's block",
    ]
    lines += map(_literal, blocked(blocks))
    lines += [OTHERS, *map(_literal, sorted(others))]
    return "\n".join(lines) + "\n"


def blocked(blocks: Mapping[PurePosixPath, Collection[str]]) -> list[PurePosixPath]:
    """What each project's block excludes (`blocks`: its path under ~/Projects and the names of its repos),
    project by project: its root's `.git` and the name it is made in, its listed clones under `src/`, each
    beside the name it is made in, and its `local`. A repo's name is config.NAME's, so no `/` among them."""
    return [
        path / name
        for path, repos in sorted(blocks.items())
        for name in (".git", ROOT_STAGING, *(f"src/{clone}" for clone in _clones(sorted(repos))), "local")
    ]


def _clones(repos: Collection[str]) -> list[str]:
    """The names under `src/` that `repos`' clones take: each repo's, then the one it is made in."""
    return [name for repo in repos for name in (repo, STAGING.format(repo))]


def _literal(path: PurePosixPath) -> str:
    """`path` as an anchored `.stignore` pattern that matches it alone: `/` before each of its names, each
    character Syncthing reads as a pattern's (`WILDCARDS`) escaped by a backslash, as it reads one on every
    platform but Windows; the folder's own top, with no name, as nothing, so a project there has `/local`,
    never `/./local`, which matches nothing. A name with a line break the scan refuses first (`scan`)."""
    anchored = "".join(f"/{name}" for name in path.parts)
    return "".join(f"\\{char}" if char in WILDCARDS else char for char in anchored)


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
    whole, nor a `.git` or a `node_modules` anywhere (`STOPS`), nor Syncthing's own (`own`), whose
    `.stversions` keeps old copies of projects, nor a path `out` of the sync already, such as the `local` of a
    project that is gone, with a lane's worktree. A directory steward cannot list refuses
    (`dispatch.unlooked`), and so does a project or a checkout with a line break in a name of its path under
    `projects`, an ancestor's too, as no `.stignore` line can hold one. With `faults` each is left out alone
    (`_left_out`), and a checkout is neither listed nor an end to the walk, so a project in one is found.
    `new`, a path under `projects` init is about to make a root, is one where the walk reaches it: there
    already, or, below the deepest directory on its way the walk enters, not there yet, with no name the walk
    would not enter. The walk enters `new`, so what is below it is found (`planned` refuses it)."""
    roots, others, deepest = [], [], projects

    def unlisted(error: OSError) -> None:
        with _left_out(faults, Path(error.filename)):
            dispatch.unlooked(error)

    for top, directories, files in dispatch.walk(projects, onerror=unlisted):
        at, root = Path(top), None
        with _left_out(faults, at):
            root = "project.toml" in files and dispatch.probe(stat.S_ISREG, at / "project.toml")
        if root is None:
            directories[:] = []
            continue
        if at != new and (root or (faults is None and ".git" in (*directories, *files) and at != projects)):
            (roots if root else others).append(at)
            directories[:] = []
            continue
        if at == new:
            roots.append(at)
        directories[:] = sorted(n for n in directories if n not in STOPS and not own(n))
        directories[:] = [n for n in directories if PurePosixPath(at.relative_to(projects), n) not in out]
        if new is not None and new.is_relative_to(at):
            deepest = at
    if new is not None and new not in roots:
        rest = new.relative_to(deepest).parts
        if not os.path.lexists(deepest / rest[0]) and not any(n in STOPS or own(n) for n in rest):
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


def stignore(
    path: Path, kept: bytes, own: list[PurePosixPath], others: Collection[PurePosixPath] = (), ours: str = ""
) -> bytes:
    """What `~/Projects/.stignore` (`path`), which holds `kept`, is with steward's block holding a line for
    each of the projects' `own` paths, put where it lacks one before the other checkouts' (`OTHERS`): the
    block there, or `ours` (`ignores`), with one for each of those (`others`), in its place, between its
    marker lines (`_marks`), every other line the owner's, kept byte for byte (DESIGN §6.3): a file without
    the markers keeps all it holds, after the block, so the block's exclusions come before any `!` line of the
    owner's, but for its `#escape=` line and those above it, as Syncthing refuses the whole file with one
    below a pattern. With `ours` it refuses for the first reason the whole file it will be does not provably
    ignore all the block excludes (`_unproven`)."""
    lines = _lines(kept)
    if (marks := _marks(path, lines)) is None:
        first = 0 if (escape := _escape(lines)) is None else escape + 1
        lines[first:first], marks = [BEGIN.decode(), END.decode()], (first, first + 1)
    inner = ours.removesuffix("\n").split("\n") if ours else lines[marks[0] + 1 : marks[1]]
    has = [line.strip(SPACES) for line in inner]
    at = has.index(OTHERS) if OTHERS in has else len(has)
    inner[at:at] = [line for line in map(_literal, own) if line not in has[:at]]
    lines[marks[0] + 1 : marks[1]] = inner
    grown = len(lines) - len(_lines(kept))
    for _, refusal in _unproven(path, lines, [*own, *others], grown=grown) if ours else ():
        raise refusal
    return "\n".join(lines).encode(errors="surrogateescape")


def _unproven(
    path: Path, lines: list[str], paths: Iterable, whole: bool = True, grown: int = 0
) -> Iterator[tuple]:
    """Each reason `lines`, those of the `.stignore` at `path`, do not provably ignore what steward's block in
    them excludes, as Syncthing's first match decides (`decides`): one probe of each of `paths`, all below it
    too, and, with `whole`, of each whole-tree name wherever it is, and of each whole-tree suffix as a class,
    which only a line that excludes every such name proves. Each line that may let a probe back in comes once,
    with the refusal that names it, as if those before it were moved already, by its number on disk where
    `lines` has `grown` lines more, all of them its block's; None with that of a checkout whose name no line
    can hold, as Syncthing reads each line without the spaces at its ends."""
    lines, (begin, end) = [*lines], _marks(path, lines)
    probes = [(str(path.parent / each), each.parts, False, False) for each in paths]
    if whole:
        probes += [(f"each {name} under {path.parent}", (name,), True, False) for name in (".git", *TREE)]
        probes += [(f"each *{tail} file under {path.parent}", (tail,), True, True) for tail in SUFFIXES]
    for what, *probe in probes:
        while not (decided := decides(lines, *probe) or (end, False))[1]:
            at = decided[0]
            line = lines[at].strip(SPACES)
            escaping = _escaping(line)
            if at >= end and not escaping:  # the block's own line is no match
                spaced = "as Syncthing reads each line without the spaces at its ends; rename it so no space"
                yield None, Refused(f"no line of {path} can exclude {what}, {spaced} ends its name")
                break
            where = "above" if at < begin else "in" if at < end else "below"
            how = "as Syncthing's first matching line decides; move that line below the block"
            if escaping:
                how = f"as Syncthing reads each line, steward's block too, {ESCAPED}; {UNESCAPE}"
            before = (
                f"{path} line {at + 1 - (grown if at > end else 0)}, {where} steward's block, may let {what} "
                f"back into the sync, {how}"
            )
            yield line, Refusal(*Marked((before,)).marked("The line", Written(line)))
            lines[at] = ""


def keeps(projects: Path, root: Path, repos: Collection[str], text: bytes) -> None:
    """Refused where `text`, what `projects/.stignore` holds, does not provably ignore each path that `root`,
    which lists `repos`, keeps on this machine (`blocked`), naming the line that may let it back in."""
    path, at = projects / ".stignore", PurePosixPath(*under(projects, root).relative_to(projects).parts)
    for _, refusal in _unproven(path, _lines(text), blocked({at: repos}), whole=False):
        raise refusal


def held(path: Path) -> bytes:
    """What the `.stignore` at `path` holds: nothing where none is. Anything there but a file refuses, and so
    does any other look that fails."""
    if (other := dispatch.other(path, stat.S_IFREG)) is not None:
        raise other
    try:
        return events.contents(path)
    except OSError as error:
        dispatch.unlooked(error)
        return b""


def _lines(text: bytes) -> list[str]:
    """The lines of a `.stignore`, split as Syncthing does: at each line feed, never at a U+2028 in a name."""
    return text.decode(errors="surrogateescape").split("\n")


def _marks(path: Path, lines: list[str]) -> tuple[int, int] | None:
    """Where `lines`, those of the `.stignore` at `path`, hold the two marker lines of steward's block, each a
    whole line, never one a comment quotes; None where neither. Any but one pair in order refuses, naming the
    repair of those lines alone, as a line between them may be all that keeps a file on this machine."""
    markers = [marker.decode() for marker in (BEGIN, END)]
    begins, ends = ([n for n, line in enumerate(lines) if line.strip(SPACES) == marker] for marker in markers)
    if not begins and not ends:
        return None
    if len(begins) == len(ends) == 1 and begins[0] < ends[0]:
        return begins[0], ends[0]
    raise Refused(
        f"{path} holds {len(begins)} begin and {len(ends)} end lines of steward's block, where it keeps "
        "one of each, in that order; repair those lines alone and keep every other: remove a stray one, or "
        f"put back a missing one, `{markers[0]}` before the block's first line, `{markers[1]}` after its last"
    )


def block(path: Path, text: bytes) -> list[str] | None:
    """The lines of steward's block in `text`, the `.stignore`'s at `path`; None where it holds none."""
    lines = _lines(text)
    marks = _marks(path, lines)
    return [line.strip(SPACES) for line in lines[marks[0] + 1 : marks[1]]] if marks else None


def current(path: Path, kept: bytes, text: bytes) -> bool:
    """Whether steward's block in `kept`, what the `.stignore` at `path` holds, does what the one in `text`
    does, as a person's init would write it (`planned`): it lacks no line of it, and one more is a project's
    (`_listed`) of a path gone from this disk, never a checkout's, which keeps out a new project there."""
    has, now = (set(block(path, each) or ()) for each in (kept, text))
    gone = {_literal(at) for at in _listed(path, kept) if not os.path.lexists(path.parent / at)}
    return now <= has <= now | gone


def dropped(path: Path, kept: bytes, text: bytes) -> Iterator[tuple[str, bool]]:
    """Each line of steward's block in `kept`, what the `.stignore` at `path` held, that the one in `text`
    lacks, and whether its path is still on this disk and syncs by `text`: never that of a checkout which
    became a project, as that is to sync."""
    now, lines, top = block(path, text), _lines(text), path.parent
    for line in block(path, kept) or ():
        if line and line not in now and not line.startswith("//"):
            here = [at for at in _paths([line]) if os.path.lexists(top / at)]
            code = [at for at in here if not os.path.lexists(top / at / "project.toml")]
            yield line, any(not _proven(lines, at.parts, below=True) for at in code)


def _listed(path: Path, text: bytes) -> list[PurePosixPath]:
    """The paths the block in `text`, the `.stignore`'s at `path`, excludes for projects (`blocked`): those
    above the other checkouts' (`OTHERS`)."""
    return _paths(itertools.takewhile(lambda line: line != OTHERS, block(path, text) or ()))


def _paths(lines: Iterable[str]) -> list[PurePosixPath]:
    """The path under ~/Projects each of `lines`, of steward's block, excludes; none of any other pattern."""
    anchored = (each for line in lines if line[:1] == "/" and (each := _names(line)) is not None)
    return [PurePosixPath(*names) for each in anchored if None not in (names := [*map(_unescaped, each)])]


def unlisted(root: Path, environ: Mapping[str, str]) -> set[PurePosixPath]:
    """The clones under the root's `src/` that steward's block excludes as the root's own, relative to the
    root, whatever its project.toml lists now: a delisted repo's does not sync, so the next machine needs none
    of it. Any other code there it needs, though a line of the block keeps it here (`current`), and a clone
    that a line above the block may let back into the sync, as the whole file is read (`decides`)."""
    top = projects(environ)
    if not events.within(root, top):
        return set()
    at, path = PurePosixPath(*under(top, root).relative_to(top).parts), top / ".stignore"
    text = held(path)
    clones = [each for each in _listed(path, text) if each.parent == at / "src"]
    return {each.relative_to(at) for each in clones if _proven(_lines(text), each.parts, below=True)}


def stranded(root: Path, repos: Collection[str], environ: Mapping[str, str]) -> None:
    """Refused, before `root`, which lists `repos`, moves on this machine (`handoff --here`), for each line of
    `~/Projects/.stignore`, the owner's too, that names a path in the root (`_names_in`) which is here and
    which steward's own rules would not exclude at the new path (`excluded`), as a delisted repo's clone: the
    line stays at the old path, so the files would sync."""
    top = projects(environ)
    if not events.within(root, top):
        return
    at, path, found = under(top, root).relative_to(top).parts, top / ".stignore", []
    for number, line in enumerate(_lines(held(path)), 1):
        line = line.strip(SPACES)
        named = _names_in(line, at)
        if named is None or excluded(named, repos):
            continue
        # Each name here in either Unicode form, as Syncthing matches both
        forms = [{name, unicodedata.normalize("NFD", name)} for name in named.parts]
        if any(os.path.lexists(root.joinpath(*names)) for names in itertools.product(*forms)):
            found.append(f"{number}: {line}")
    if found:
        stays = (
            f"lines of {path} keep files of {root} on this machine by its path, or may, as an `#include` or "
            "an `#escape=`, which steward does not follow, and no init writes them for the new one, so the "
            f"files would sync; for an `#include` line, {INLINE}, and for an `#escape=` line, {UNESCAPE}; "
            f"for any other line, move what it names there out of {top}, or list a repo taken off "
            "project.toml there again, and take out each such line of yours; it may keep other files under "
            f"{top} too, in other projects or in none, at any depth, so write lines for all of those first"
        )
        raise Refusal(*Marked((stays,)).marked("The lines", Written(", ".join(found))))


def _names_in(line: str, at: tuple[str, ...]) -> PurePosixPath | None:
    """The path below `at` that `line`, a `.stignore`'s, excludes by the names of `at` before it, up to its
    first wildcard, as steward does not tell what one matches: a wildcard for a name of `at` is taken to match
    it, and all of `at` is the path for a `(?i)` line, a `**` among those names, which spans any number of
    them, and an `#include` or `#escape=` (`DIRECTIVES`), which steward does not follow. None for a line that
    excludes nothing there by those names, as one that matches at any depth, with or without a `**/` first,
    and one with an empty name (`_names`), which no path has."""
    if line.startswith(DIRECTIVES):  # before its prefixes: with one, it is a pattern, as `decides` reads it
        return PurePosixPath()
    pattern, include, fold = _strip_prefixes(unicodedata.normalize("NFC", line))
    if include or _names(pattern) is None:
        return None
    floating = re.sub(r"^/?(\*\*/)+", "", pattern)
    if (each_name := _names(floating)) is None:
        return None
    names = ["**" if "**" in name else _unescaped(folded(name, fold)) for name in each_name]
    on_the_way = [folded(unicodedata.normalize("NFC", name), fold) for name in at]
    for first in range(1 if floating.startswith("/") else len(at)):  # one with no `/` first, at any depth
        above, below = names[: len(at) - first], names[len(at) - first :]
        if "**" in above:
            above, below = above[: above.index("**")], ["**"]
        if below and all(n in (None, each) for n, each in zip(above, on_the_way[first:], strict=False)):
            return PurePosixPath(*itertools.takewhile(lambda n: n not in (None, "**") and not fold, below))
    return None


def projects(environ: Mapping[str, str]) -> Path:
    """`~/Projects`, the Syncthing folder that holds every project (DESIGN §6.1)."""
    return Path(environ.get("HOME") or Path.home()) / "Projects"


def tool_root(projects: Path) -> Path | None:
    """The project root of the checkout steward runs from, `<root>/src/<repo>` (decision 22), wherever the
    home and the layout put it, never a path of its own (#646): one strictly below `projects` even with no
    project.toml yet, a second machine's waiting for the first sync (#471), or one elsewhere that holds its
    project.toml, where init would otherwise write one at a guess. None for every other checkout, a lane's
    tree among them, and for `projects` itself, which holds every project."""
    root = dispatch.CHECKOUT.parent.parent
    if dispatch.CHECKOUT.parent.name != "src" or events.same(root, projects):
        return None
    return root if events.within(root, projects) or (root / "project.toml").is_file() else None


def planned(projects: Path, root: Path, *, new: bool = False) -> tuple[list[Path], bytes, bytes]:
    """The project roots under `projects` (`scan`), and what `projects/.stignore` holds and is to hold, with
    steward's block from them anew (`stignore`), as a person's init writes it and doctor checks it. A path of
    a project's own that the block had stays while it is on this disk at that path, whatever a project.toml
    says now, so no delisted clone syncs there, nor the `local` of a project that is gone (`_stays`, #669); a
    root's move takes both from that path, so `handoff --here` refuses before it (`stranded`). Refused where
    `root` is not among them, as no block would exclude what steward makes there; where a project.toml does
    not load, naming its file and key, as its own commands would refuse it; where a project's `src`, `local`
    or listed `src/<repo>` is a link (`unlinked`), the tool's project too; where `new`'s root holds a project
    or a checkout, its `src/` too, as each later walk stops at the new root, so `.stignore` would lose their
    lines and what they exclude would sync; and where the block excludes a root, as one under a directory a
    whole-tree line names (a `target`, a `Target` too, as a macOS peer reads every line ignoring case), naming
    the move, so steward never writes a block that keeps a project it registers on this machine. Refused, too,
    where `root` is `projects` itself, which holds every project. With `new`, `root` is one init is about to
    write the skeleton project.toml in, a project that lists no repo, so each refusal comes before init writes
    anything in the folder."""
    if not events.within(root, projects):
        raise Refused(
            f"{root} is not under {projects}, the Syncthing folder steward sets up (DESIGN §6.1), so it "
            "syncs to no other machine; move the project there"
        )
    if events.same(root, projects):
        raise Refused(
            f"{root} is the Syncthing folder that holds every project, so it is none itself; make the "
            "project in a directory under it"
        )
    file, here = projects / ".stignore", under(projects, root)
    kept = held(file)
    stays = [at for at in _listed(file, kept) if _stays(projects, here, at)]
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
    ours = ignores(blocks, others)
    lines = ours.split("\n")  # the block alone, which has no include
    for found in roots:
        names = found.relative_to(projects).parts
        if (decided := decides(lines, names, fold=True)) is not None:  # the directory it names, on the way
            out = next(
                projects.joinpath(*names[:n])
                for n in range(1, len(names) + 1)
                if decides(lines, names[:n], fold=True)
            )
            excludes = Marked(
                (
                    f"steward's block of {projects / '.stignore'} excludes {out}, so the project {found} "
                    f"there would sync to no other machine; move the project out of {out}",
                )
            )
            raise Refusal(*excludes.marked("The line", Written(lines[decided[0]])))
    return roots, kept, stignore(file, kept, [*blocked(blocks), *stays], others, ours)


def _reached(projects: Path, root: Path, roots: list[Path]) -> None:
    """Refused where `root` is none of `roots`, which the scan found."""
    if not any(events.same(found, root) for found in roots):
        raise Refused(
            f"steward's scan of {projects} does not reach {root}, as it enters no project, checkout, .git "
            "or node_modules on its way, so no block of .stignore would exclude what steward makes "
            "there; move the project where the scan reaches it"
        )


def _stays(projects: Path, here: Path, at: PurePosixPath) -> bool:
    """Whether a person's init for the root `here` keeps the line of `at`, which the block had for a project:
    a path on this disk in a form of a project's own (`blocked`), and neither the root nor above it, nor in a
    project but as that one's own, as either would hide what syncs."""
    if not os.path.lexists(projects / at) or here.is_relative_to(projects / at):
        return False
    owners = {up for up in at.parents if at in blocked({up: [at.name]})}
    inside = {up for up in at.parents if dispatch.probe(stat.S_ISREG, projects / up / "project.toml")}
    return bool(owners) and inside <= owners


def added(projects: Path, root: Path, *, new: bool = False) -> tuple[dict[Path | str, Refused], bytes, bytes]:
    """What `projects/.stignore` holds, and is to hold after a write no person ran (#669): each line of a
    project's own (`blocked`) that steward's block lacks inserted, every byte kept, as a project.toml that is
    away, cut or of fewer repos says nothing of what is still on this disk; with `new`, `root` is one init
    waits for. First come the faults, with why, for the caller to tell: by its path, each place left out alone
    (a directory steward cannot list, a project.toml that does not load, a link, a name no line can hold,
    `root` where the scan does not reach it), and by its text, each line of the owner's that a person's init
    would refuse for (`_unproven`), which stops no insertion. A file with no block yet gets a whole one, the
    only such write to name other checkouts, so what hides one of those, or `root`, refuses."""
    path, faults = projects / ".stignore", {}
    kept = held(path)
    has = block(path, kept)
    out = _paths(has or ())
    left = None if has is None else faults  # a first block waits for each cause
    named = under(projects, root) if new else None
    roots, others = scan(projects, named, out, left)
    known = any(events.within(root, at) for at in (*faults, *map(projects.joinpath, out)))
    if events.within(root, projects) and not known and (has is None or (root / "project.toml").is_file()):
        with _left_out(left, root):
            _reached(projects, root, roots)
    blocks, others = _blocks(projects, roots, others, named, faults)
    text = stignore(path, kept, [], others, ignores({}, others)) if has is None else kept
    for at in sorted(blocks):
        with _left_out(faults, projects / at):
            unlinked(projects / at, blocks[at])
            text = stignore(path, text, blocked({at: blocks[at]}))
    lets_in = _unproven(path, _lines(text), _paths(block(path, text)))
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
    if (tool := tool_root(projects)) and events.within(tool, projects):
        blocks[PurePosixPath(*under(projects, tool).relative_to(projects).parts)] = {dispatch.CHECKOUT.name}
    for found in roots:
        with _left_out(faults, found):
            try:
                names = set() if found == named else {repo.name for repo in config.load(found).repos}
            except ConfigError as error:
                raise Refusal(
                    f"steward cannot read the repos of {found / 'project.toml'}: ", *dispatch.parts(error)
                ) from None
            blocks.setdefault(PurePosixPath(*found.relative_to(projects).parts), set()).update(names)
    listed = set(blocked(blocks))  # a clone a project lists has its line there, `steward`'s before it syncs
    paths = [PurePosixPath(*other.relative_to(projects).parts) for other in others]
    return blocks, [path for path in paths if path not in listed]


def under(projects: Path, path: Path) -> Path:
    """`path`, `projects` or below it, by its path under `projects`, as the walk names each directory."""
    real = Path(events.real(path))
    return projects / real.relative_to(next(up for up in (real, *real.parents) if events.same(up, projects)))


def unlinked(project: Path, repos: Collection[str]) -> None:
    """Refused where the project's `src`, its `local` or a `src/<repo>` of `repos` is a link, by lstat:
    steward's block of `.stignore` excludes each by its path (DESIGN §6.3), and Syncthing follows no link, so
    what the link leads to syncs by its own path, where it is in the folder, which no line excludes."""
    for path in (project / "src", project / "local", *(project / "src" / name for name in sorted(repos))):
        if dispatch.probe(stat.S_ISLNK, path, follow=False):
            raise Refused(
                f"{path} is a link, and steward's block of .stignore excludes it by that path alone, so what "
                "it leads to would sync by its own; replace the link with a directory, what it leads to "
                "moved there"
            )


def folded(name: str, fold: bool = False) -> str:
    """`name` as Syncthing's matcher compares a pattern and a path: lowercased for a `(?i)` pattern (`fold`)
    and for every pattern on macOS, where they are always case-insensitive (stignore(5)); else as it is, as on
    Linux. The one case rule of each comparison steward makes of whether Syncthing carries a path. Lowered as
    Go's `strings.ToLower` lowers it, each character alone, by its one-character mapping: so with no final
    sigma, which `str.lower` writes at a word's end, and U+0130 to `i` (`GO_LOWER`), the one character
    `str.lower` lowers to two."""
    if fold or sys.platform == "darwin":
        return "".join(char.lower() for char in name.translate(GO_LOWER))
    return name


class Unreachable(Refusal):
    """Syncthing cannot be asked: its config.xml is not found or not read, its GUI listens on no loopback
    address, or it does not answer as its REST API does."""


def _config_file(environ: Mapping[str, str]) -> Path | None:
    """Syncthing's own config.xml, found as Syncthing finds it by default (lib/locations,
    `darwinConfigDataDir` and `unixConfigDir`, at v2.1.7, d6d0181, as at v1.27.0 and main): on macOS in
    `~/Library/Application Support/Syncthing`; on Linux in `$XDG_CONFIG_HOME/syncthing` when that is set, then
    `~/.config/syncthing` (where an install before 1.27 keeps it), each only when it holds one, else in
    `$XDG_STATE_HOME/syncthing` when that is an absolute path, else in `~/.local/state/syncthing`. Each is
    cleaned as Go's `filepath.Join` cleans it, lexically (`os.path.normpath`), so a `..` drops the name before
    it whether that is there or a link, and looked at by lstat, as Syncthing does, so a link to nothing is the
    one found, and reading it refuses. Only one not there is passed by: one steward cannot look at refuses
    (`dispatch.unlooked`), so an older config.xml beyond it is never asked in its place (DESIGN §6.6)."""
    home = Path(environ.get("HOME") or Path.home())
    if sys.platform == "darwin":
        found = [home / "Library" / "Application Support" / "Syncthing"]
    else:
        config, state = environ.get("XDG_CONFIG_HOME"), Path(environ.get("XDG_STATE_HOME", ""))
        found = [Path(config, "syncthing")] if config else []
        state = state if state.is_absolute() else home / ".local" / "state"
        found += [home / ".config" / "syncthing", state / "syncthing"]
    for file in (Path(os.path.normpath(folder / "config.xml")) for folder in found):
        try:
            file.lstat()
        except OSError as error:
            dispatch.unlooked(error, Unreachable)
            continue
        return file
    return None


def rest(
    environ: Mapping[str, str],
    path: str,
    *,
    post: bool = False,
    patch: bool = False,
    body: object = None,
    **query: str,
) -> object:
    """What Syncthing's REST API answers to `path` with `query`, and `body` sent as JSON, as JSON (None for an
    empty answer). The API key is read from config.xml for this call alone and sent only to a loopback
    address, never printed, logged or put in argv; a GUI that listens on any other address refuses, naming
    it. Unreachable for whatever stops the call, within TIMEOUT, or WALK_WAIT for one of the WALKS."""
    import http.client  # here alone, as every command loads this module (`bin/steward`)
    import ssl

    timeout = WALK_WAIT if path in WALKS else TIMEOUT
    file = _config_file(environ)
    if file is None:
        raise Unreachable("Syncthing's config.xml is not found, so steward cannot ask Syncthing")
    try:
        gui = ElementTree.parse(file).getroot().find("gui")
        address, key = gui.findtext("address", "").strip(), gui.findtext("apikey", "").strip()
        tls = gui.get("tls") == "true"
    except (OSError, ElementTree.ParseError, AttributeError) as error:
        cannot = Marked((f"steward cannot read Syncthing's {file}",))
        raise Unreachable(*cannot.marked("The system said", Written(str(error)))) from None
    host, _, port = address.rpartition(":")
    host = UNSPECIFIED.get(host.strip("[]"), host.strip("[]"))
    try:
        loopback = host == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = False
    if not (loopback and port.isdigit() and key):
        refused = Marked(
            ("Syncthing's GUI address is no loopback address with an API key, so steward sends it no key",)
        )
        raise Unreachable(*refused.marked("Its address", Written(address)))
    if tls:  # Syncthing's own certificate, self-signed, on a loopback address
        connection = http.client.HTTPSConnection(
            host, int(port), timeout=timeout, context=ssl._create_unverified_context()
        )
    else:
        connection = http.client.HTTPConnection(host, int(port), timeout=timeout)
    verb = "POST" if post else "PATCH" if patch else "GET"
    called = f"{verb} {path}"
    try:
        target = f"{path}?{urllib.parse.urlencode(query)}" if query else path
        headers = {"X-API-Key": key} | ({} if body is None else {"Content-Type": "application/json"})
        data = None if body is None else json.dumps(body)
        connection.request(verb, target, body=data, headers=headers)
        answer = connection.getresponse()
        body = answer.read()
    except (OSError, http.client.HTTPException) as error:
        silent = Marked((f"Syncthing does not answer {called}",))
        raise Unreachable(*silent.marked("The system said", Written(str(error)))) from None
    finally:
        connection.close()
    if answer.status != 200:
        said = Written(body.decode(errors="replace").strip())
        raise Unreachable(
            *Marked((f"Syncthing answered {called} with HTTP {answer.status}",)).marked("It said", said)
        )
    try:
        return json.loads(body) if body.strip() else None
    except ValueError:
        raise Unreachable(f"Syncthing answered {called} with no JSON") from None
    except RecursionError:  # Python's reader recurses per level, the C one too on Python 3.11
        raise Unreachable(f"Syncthing answered {called} with JSON nested deeper than steward reads") from None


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
    (`indexed`), and `plan`, `planned`'s. It syncs correctly when no
    folder lies inside `projects`, as one there never reads `projects/.stignore`; none around it may sync
    it (`_ignore_step`), as that one sends what the block excludes to its own peers; `projects` is a folder of
    its own, which `init`, the caller's `steward init`, makes; no line of `.stignore` as steward writes it
    provably excludes the root or an area of it the next machine needs (`SYNCED`), as Syncthing's first
    matching line decides (`decides`). That line, named by its number in the file on disk, is the owner's, or
    steward's of a checkout that became the project, which `init` drops. Nor may a name on this disk differ
    only by case, as a macOS peer folds it (`folded`), from one the folder holds: each project here and each
    directory on its way, and each name at the top of its index, another device's too (#471). A
    case-insensitive disk holds the two as one entry, where Syncthing brings neither beside the other
    and reports a case conflict in its GUI alone. The one to rename is the name that is no project here."""
    roots, kept, text = plan
    found: list[tuple[str, ...]] = []
    then = f"then {init}, which makes {projects} a folder of its own"
    real = Path(events.real(projects))
    tops = [(Path(each["path"]).expanduser(), each) for each in folders if each.get("path")]
    for top, each in tops:
        if events.within(top, projects) and not events.same(top, projects):
            found.append(
                (
                    f"Syncthing folder {each['id']} at {top} lies inside {projects}, so it never reads "
                    f"{projects / '.stignore'}; remove it in Syncthing's GUI (steward changes no folder of "
                    f"yours, and its files stay on disk), {then}",
                )
            )
        elif up := next((up for up in real.parents if events.same(up, top)), None):
            parts = real.relative_to(up).parts
            add = f"add the line {_literal(PurePosixPath(*parts))} to {top / '.stignore'}"
            if step := _ignore_step(up, parts, True, add):
                found.append(
                    (
                        f"Syncthing folder {each['id']} at {top} may sync {projects}, and reads no "
                        f"{projects / '.stignore'}, so it would send what steward's block excludes; {step} "
                        f"(steward changes no folder of yours), {then}",
                    )
                )
    if not found and not any(events.same(top, projects) for top, _ in tops):
        found.append(
            (f"{projects} is no Syncthing folder, so none reads its .stignore; {init}, which makes it one",)
        )
    # Each line as Syncthing's first match reads it, the owner's below the block too
    path, lines = projects / ".stignore", _lines(text)
    at = next(each for each in roots if events.same(each, root)).relative_to(projects)
    for each in (at, *(at / area for area in SYNCED)):
        directory = each.name != "project.toml"  # whose files a line with a slash at its end keeps out
        if (decided := decides(lines, each.parts, below=directory)) is not None and decided[1]:
            line = lines[decided[0]]
            step = init if line in block(path, text) else "remove that line"
            excludes = Marked(
                (
                    f"{path} line {_lines(kept).index(line) + 1} excludes {projects / each} from the sync, "
                    f"so it stays on this machine; {step}",
                )
            )
            found.append(excludes.marked("The line", Written(line.strip(SPACES))))
            break
    here = [PurePosixPath(*each.relative_to(projects).parts) for each in roots]
    ours = {up for path in here for up in (path, *path.parents) if up.parts}  # each project, each on its way
    seen: set[PurePosixPath] = set()  # each name on this disk the check lists
    clashes: dict[frozenset[PurePosixPath], tuple[PurePosixPath, PurePosixPath]] = {}  # each pair once
    for known in sorted({*ours, *map(PurePosixPath, index)}):  # each parent one the scan walked
        for name in os.listdir(projects / known.parent):
            seen.add(disk := known.parent / name)
            if name != known.name and folded(name, True) == folded(known.name, True):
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
        if each.get("path") and events.same(Path(each["path"]).expanduser(), projects):
            if each.get("paused"):
                return []
            counts = rest(environ, "/rest/db/status", folder=each["id"])
            if counts["globalTotalItems"] == counts["localTotalItems"] and not counts["needTotalItems"]:
                names = os.listdir(projects)
                if len({folded(name, True) for name in names}) == len(names):
                    return []
            tree = rest(environ, "/rest/db/browse", folder=each["id"], levels="0")
            return [str(entry["name"]) for entry in tree]
    return []


def share(
    projects: Path, root: Path, plan: tuple[list[Path], bytes, bytes], environ: Mapping[str, str]
) -> tuple[str, ...]:
    """`projects` (~/Projects) as a Syncthing folder of its own (DESIGN §6.3), which init asks for once it has
    written steward's block of its `.stignore` (`plan`, `planned`'s), so nothing steward excludes is ever
    shared: a folder there already, matched by identity, is left as it is; else one is made through the REST
    API, labelled Projects, sending and receiving, with this device alone, for the owner to share with each
    machine they pair. Never another folder, and none while the root would not sync correctly with it there
    (`unsynced`), as another folder would then sync its files too: its first reason is the owner's step. Nor
    while a folder holds `FOLDER` already, as Syncthing replaces the folder a POST names by its ID. What it
    did, as a line's parts; where it made nothing, the steps the owner takes instead, as where Syncthing
    cannot be asked."""
    steps = (
        f"in Syncthing's GUI, add the folder {projects}, labelled Projects, of type Send & Receive (its "
        "Advanced tab), and share it with the other machine once the two are paired"
    )
    folder = {"id": FOLDER, "label": "Projects", "path": str(projects), "type": "sendreceive"}
    try:
        listed = rest(environ, "/rest/config/folders")
        tops = [(Path(each["path"]).expanduser(), each) for each in listed if each.get("path")]
        held = next((each for top, each in tops if events.same(top, projects)), None)
        # As if the folder steward makes were there, so it is made only where the root then syncs correctly
        try:
            index = indexed(environ, projects, listed)
        except (Unreachable, *SHAPE):  # doctor's `sync` line names this; the folder is there all the same
            index = []
        if reasons := unsynced(
            projects, root, plan, listed if held else [*listed, folder], index, "run `steward init` again"
        ):
            first, *marked = reasons[0]
            return (f"todo: {first}", *marked)
        if held:
            return (f"ok: {projects} is Syncthing folder {held['id']}",)
        if taken := next((top for top, each in tops if each["id"] == FOLDER), None):
            return (
                f"todo: Syncthing folder {FOLDER} is at {taken}, and Syncthing would replace it by a folder "
                f"of that ID, so steward makes none; {steps}",
            )
        me = rest(environ, "/rest/system/status")["myID"]
        rest(environ, "/rest/config/folders", post=True, body=folder | {"devices": [{"deviceID": me}]})
    except SHAPE:
        return (f"todo: {UNREAD}, so steward made no folder; {steps}",)
    except Unreachable as error:
        return (f"todo: {steps}; steward made none: ", *dispatch.parts(error))
    return (
        f"created: Syncthing folder {FOLDER} at {projects}, with this device alone; share it with the other "
        "machine once the two are paired",
    )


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
    if _config_file(environ) is None and not synced(root, below=True):
        return []
    local = events.local_dir(root)
    try:
        running = [str(each["id"]) for each in rest(environ, "/rest/config/folders") if not each["paused"]]
        if check:
            return []
        held = sorted({*paused(root), *running})
        events.replace(local / PAUSED, "\n".join(held), top=local)
        for folder in running:
            _paused(environ, folder, True)
    except SHAPE:
        raise Unreachable(UNREAD) from None
    except Unreachable as error:
        cannot = Marked(("steward cannot pause Syncthing, which would send the moved root's own files: ",))
        raise Refusal(*cannot.then(*dispatch.parts(error)).then("; start Syncthing, then hand off")) from None
    return held


def paused(root: Path) -> list[str]:
    """The folders `pause` paused for a move of `root` that `unpause` has not resumed."""
    local = events.local_dir(root)
    try:
        return events.contents(local / PAUSED, whose="steward", top=local).decode().splitlines()
    except FileNotFoundError:
        return []


def _moving(root: Path, environ: Mapping[str, str]) -> Path | None:
    """Another root whose move still holds folders paused (`paused`): of those registered and those on disk
    under ~/Projects, as a root moved, and not yet at its init, is registered at its old path alone."""
    others = (*registered(environ), *scan(projects(environ))[0])
    return next((at for at in others if not events.same(at, root) and paused(at)), None)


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
            for each in rest(environ, "/rest/config/folders")
            if str(each["id"]) in held and each["paused"]
        ]
        kept = {str(each["id"]): step for each in folders if (step := _exposes(each, root, environ))}
    except SHAPE:
        raise Unreachable(UNREAD) from None
    resumed = [str(each["id"]) for each in folders if str(each["id"]) not in kept]
    for folder in resumed:
        _paused(environ, folder, False)
    local = events.local_dir(root)
    if kept:
        events.replace(local / PAUSED, "\n".join(kept), top=local)
    else:
        (local / PAUSED).unlink()
    return resumed, kept


def _exposes(folder: dict, root: Path, environ: Mapping[str, str]) -> str:
    """The step that keeps the Syncthing `folder` (as its config lists it) from sending what steward excludes
    of `root`, "" where it would not: it holds the root, is not ~/Projects, the one folder whose `.stignore`
    init writes the root's block in, and does not provably ignore the root (`_ignore_step`)."""
    at, top = Path(events.real(root)), Path(folder["path"]).expanduser()
    up = next((up for up in (at, *at.parents) if events.same(up, top)), None)
    if up is None or events.same(top, projects(environ)):
        return ""
    return _ignore_step(up, at.relative_to(up).parts, True, "add a line excluding the root to its .stignore")


def _paused(environ: Mapping[str, str], folder: str, on: bool) -> None:
    """Set the folder's pause, the one field changed, so no other edit of its config is overwritten."""
    rest(
        environ,
        f"/rest/config/folders/{urllib.parse.quote(folder, safe='')}",
        patch=True,
        body={"paused": on},
    )


def synced(
    path: Path,
    below: bool = False,
    step: str = "exclude it in that folder's .stignore",
    keeps_out: bool = True,
) -> str:
    """The step that clears the first Syncthing folder holding `path` that may sync it, or with `below` all
    below it (`_ignore_step`, with `step` and `keeps_out`); "" where each provably ignores it, so a doubtful
    path is treated as one that may already have a `project.toml` on its way. A folder's root holds a
    `.stfolder` marker."""
    for folder in (path, *path.parents):
        if (folder / ".stfolder").exists() and (
            found := _ignore_step(folder, path.relative_to(folder).parts, below, step, keeps_out)
        ):
            return found
    return ""


def _ignore_step(folder: Path, parts: tuple[str, ...], below: bool, step: str, keeps_out: bool = True) -> str:
    """The step that makes the `.stignore` of `folder` provably ignore `parts` (`decides`), "" where it does:
    `step`, the caller's exclusion, as for one it cannot read, but where `#include`, `#escape=` (`DIRECTIVES`)
    and `!` lines keep it unproven, the step that clears each of those lines, then `step` where no other line
    decides it, or first where a `!` line is among them, so the exclusion it adds stands above that line once
    it is moved. A `!` line that brings `parts` back is the owner's choice to sync it: its step is `step`
    alone where `step` does not keep `parts` out (not `keeps_out`, as init's wait for the first sync)."""
    path = folder / ".stignore"
    try:
        # Through a link, as Syncthing reads it; one under `local/` a lane may have made, so never blocking
        lines = _lines(events.contents(path, follow=True))
    except OSError:
        return step
    steps, reincluded = [], False
    while (decided := decides(lines, parts, below=below)) and not decided[1]:
        at, line = decided[0], lines[decided[0]]
        if _escaping(line):
            name, why, clears = "an `#escape=`", f"as Syncthing reads each line {ESCAPED}", UNESCAPE
        elif line.strip(SPACES).startswith(INCLUDE):
            name, why, clears = f"an `{INCLUDE}`", INCLUDED, INLINE
        elif keeps_out:  # the one other line `decides` leaves unproven
            name, why, clears = "a `!`", REINCLUDED, NARROW.format(folder.joinpath(*parts))
            reincluded = True
        else:
            return step
        unproven = f"{path} line {at + 1} is {name} line, so steward cannot prove what that file ignores"
        steps.append(f"{unproven}, {why}; {clears}")
        lines[at] = ""
    if not decided:
        steps = [step, *steps] if reincluded else [*steps, step]
    return "; ".join(steps)


def _proven(lines: list[str], parts: tuple[str, ...], below: bool) -> bool:
    """Whether the line of `lines`, a `.stignore`'s, that decides `parts` provably ignores it (`decides`)."""
    return (decides(lines, parts, below=below) or (0, False))[1]


def decides(
    lines: list[str],
    parts: tuple[str, ...],
    anywhere: bool = False,
    suffix: bool = False,
    fold: bool = False,
    below: bool = False,
) -> tuple[int, bool] | None:
    """The line of `lines`, a `.stignore`'s, that decides `parts`, a path relative to its folder, and all
    below it (with `anywhere`, each path that holds `parts` at any depth; with `suffix` too, each that holds
    a name ending in its one name, a class no one name of it stands for; with `fold`, each line as `(?i)`,
    as a macOS peer reads it; with `below`, all below `parts` alone, whether or not `parts` itself syncs), by
    its index, as Syncthing's first matching pattern decides a path, and whether it provably ignores it: an
    exclusion that matches it or an ancestor whatever the path (`_excludes`) does; an include that could reach
    it, or an `#include` or `#escape=` (`DIRECTIVES`), which this reader does not follow, makes it unprovable,
    so it counts as synced, an `#escape=` wherever it stands (`_escape`). None where no line decides it:
    synced. The one rule for whether a `.stignore` lets a path sync."""
    escape = _escape(lines)
    for at, line in enumerate(lines):
        line = line.strip(SPACES)
        if not line or line.startswith("//"):
            continue
        if line.startswith(DIRECTIVES):
            return at, False
        pattern, include, case = _strip_prefixes(line)
        if include:
            if anywhere or _may_reach(pattern, parts, fold or case):
                return at, False
        elif _excludes(pattern, parts, fold or case, anywhere, suffix, below):
            return (at, True) if escape is None else (escape, False)
    return None


def _escape(lines: list[str]) -> int | None:
    """The index of the first `#escape=` line of `lines`, a `.stignore`'s, if any: Syncthing reads each line
    by the escape character it sets, and refuses the whole file where it stands below a pattern."""
    return next((at for at, line in enumerate(lines) if _escaping(line)), None)


def _escaping(line: str) -> bool:
    """Whether `line`, a `.stignore`'s, is an `#escape=` line, as Syncthing tells one: wherever it stands."""
    return line.strip(SPACES).startswith(ESCAPE)


def _strip_prefixes(pattern: str) -> tuple[str, bool, bool]:
    """The pattern bare of its `!`, `(?i)` and `(?d)` prefixes, which Syncthing takes once each, any order."""
    seen: set[str] = set()
    while prefix := next((p for p in ("!", "(?i)", "(?d)") if p not in seen and pattern.startswith(p)), ""):
        seen.add(prefix)
        pattern = pattern.removeprefix(prefix)
    return pattern, "!" in seen, "(?i)" in seen


def _excludes(
    pattern: str, parts: tuple[str, ...], fold: bool, anywhere: bool, suffix: bool, below: bool
) -> bool:
    """Whether the exclusion `pattern` matches `parts` or an ancestor of it (with `anywhere`, wherever
    `parts` are): as a literal anchored by `/` (never `anywhere`), else, as Syncthing matches an unanchored
    pattern at every depth, with or without its `**/`, as one literal name among them (never for a `suffix`
    class, of which it names one member), or `*` and a literal suffix of one, as steward's whole-tree lines
    are. An anchored one with a slash at its end matches what is below the path it names, never that path, so
    `parts` only with `below`, and none with an empty name (`_names`). A literal's escaped characters are
    themselves (`_unescaped`); any other wildcard is never proven."""
    names = tuple(folded(part, fold) for part in parts)
    pattern = folded(pattern, fold)
    if pattern.startswith("/"):
        if (each_name := _names(pattern)) is None:
            return False
        literal = tuple(map(_unescaped, each_name))
        if pattern.endswith("/") and not below:
            names = names[:-1]  # it matches `parts` only by an ancestor
        return not anywhere and None not in literal and names[: len(literal)] == literal
    name = pattern.removeprefix("**/")
    if (whole := _unescaped(name)) is not None:
        return not suffix and whole in names
    tail = _unescaped(name.removeprefix("*")) if name.startswith("*") else None
    return tail is not None and any(part.endswith(tail) for part in names)


def _unescaped(name: str) -> str | None:
    """`name`, one name of a pattern, each character a backslash escapes as itself, as Syncthing reads it on
    every platform but Windows; None for a name that holds a wildcard (`WILDCARDS`) or a `/`."""
    chars, literal = iter(name), []
    for char in chars:
        if char == "\\":
            if (char := next(chars, None)) is None:  # one at the end escapes nothing
                return None
        elif char in WILDCARDS or char == "/":
            return None
        literal.append(char)
    return "".join(literal)


def _names(pattern: str) -> list[str] | None:
    """The names of `pattern`, past one `/` at either end; None where one is empty, as of a second slash at an
    end, which matches nothing, as no path has an empty name. Only up to the first with a wildcard but a whole
    `**`: past it a `/` may be inside one, as in `{x//,y}`, which matches `y` too."""
    names = pattern.removeprefix("/").removesuffix("/").split("/")
    told = itertools.takewhile(lambda name: name == "**" or _unescaped(name) is not None, names)
    return None if "" in told else names


def _may_reach(pattern: str, parts: tuple[str, ...], fold: bool) -> bool:
    """Whether an include could re-include `parts`, an ancestor of it, or something below it: `/` alone, the
    whole folder, reaches each, one with an empty name (`_names`) none, as no path has one, and names compare
    in one Unicode form, as Syncthing matches them."""
    if not pattern.startswith("/") or not pattern.strip("/"):
        return True
    pattern, *names = (folded(unicodedata.normalize("NFC", each), fold) for each in (pattern, *parts))
    if (each_name := _names(pattern)) is None:
        return False
    literal = []
    for name in each_name:
        if (name := _unescaped(name)) is None:
            break
        literal.append(name)
    shorter = min(len(literal), len(names))
    return literal[:shorter] == names[:shorter]
