"""Steward's block of `~/Projects/.stignore` (DESIGN §6.3): its lines, from steward's rules (`ignores`),
the file with the block in its place between its marker lines (`stignore`), whether the whole file provably
ignores what the block excludes (`unproven`, `keeps`), and what the block holds, lacks and drops (`block`,
`current`, `dropped`, `unlisted`)."""

from __future__ import annotations

import itertools
import os
from collections.abc import Collection, Iterable, Iterator, Mapping
from pathlib import Path, PurePosixPath

from steward import filesystem, ignorefile, samefile, syncrules
from steward.refusals import Marked, Refusal, Refused, Written

# The lines around steward's block in ~/Projects/.stignore (DESIGN §6.3); each line outside is the owner's
BEGIN = b"// steward: its block begins; steward writes it anew from each project.toml under ~/Projects"
END = b"// steward: its block ends; every line outside the block is the owner's, kept as it is"
OTHERS = "// 3. each other git checkout under ~/Projects, whole"  # the projects' own lines come before it


def ignores(blocks: Mapping[PurePosixPath, Collection[str]], others: Collection[PurePosixPath]) -> str:
    """Steward's block of `~/Projects/.stignore`, as §6.3 generates it from `syncrules.excluded`'s rules,
    which init writes between its marker lines (`stignore`): the whole-tree exclusions first,
    every `.git` among them, then each project's block (`blocks`: its path under ~/Projects and the names of
    its repos), its root's `.git` and the name it is made in, its listed clones under `src/`, each beside the
    name it is made in, and its `local`, then each other checkout under ~/Projects whole (`others`). It has no
    `!` include, so nothing comes back into what an exclusion drops. Each name is written literally, each
    character Syncthing reads as a pattern's escaped."""
    lines = [
        "// 1. whole-tree exclusions, all before any `!` line",
        *(f"(?d)**/{name}" for name in syncrules.TREE),
        "**/.git",
        *(f"**/*{suffix}" for suffix in syncrules.SUFFIXES),
        "// 2. each project's block",
    ]
    lines += map(ignorefile.literal, syncrules.blocked(blocks))
    lines += [OTHERS, *map(ignorefile.literal, sorted(others))]
    return "\n".join(lines) + "\n"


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
    ignore all the block excludes (`unproven`)."""
    lines = ignorefile.lines_of(kept)
    if (marks := _marks(path, lines)) is None:
        first = 0 if (escape := ignorefile.first_escape(lines)) is None else escape + 1
        lines[first:first], marks = [BEGIN.decode(), END.decode()], (first, first + 1)
    inner = ours.removesuffix("\n").split("\n") if ours else lines[marks[0] + 1 : marks[1]]
    has = [line.strip(ignorefile.SPACES) for line in inner]
    at = has.index(OTHERS) if OTHERS in has else len(has)
    inner[at:at] = [line for line in map(ignorefile.literal, own) if line not in has[:at]]
    lines[marks[0] + 1 : marks[1]] = inner
    grown = len(lines) - len(ignorefile.lines_of(kept))
    for _, refusal in unproven(path, lines, [*own, *others], grown=grown) if ours else ():
        raise refusal
    return "\n".join(lines).encode(errors="surrogateescape")


def unproven(
    path: Path, lines: list[str], paths: Iterable, whole: bool = True, grown: int = 0
) -> Iterator[tuple]:
    """Each reason `lines`, those of the `.stignore` at `path`, do not provably ignore what steward's block in
    them excludes, as Syncthing's first match decides (`ignorefile.decides`): one probe of each of `paths`,
    all below it too, and, with `whole`, of each whole-tree name wherever it is, and of each whole-tree suffix
    as a class, which only a line that excludes every such name proves. Each line that may let a probe back in
    comes once, with the refusal that names it, as if those before it were moved already, by its number on
    disk where `lines` has `grown` lines more, all of them its block's; None with that of a checkout whose
    name no line can hold, as Syncthing reads each line without the spaces at its ends."""
    lines, (begin, end) = [*lines], _marks(path, lines)
    probes = [(str(path.parent / each), each.parts, False, False) for each in paths]
    if whole:
        probes += [
            (f"each {name} under {path.parent}", (name,), True, False) for name in (".git", *syncrules.TREE)
        ]
        probes += [
            (f"each *{tail} file under {path.parent}", (tail,), True, True) for tail in syncrules.SUFFIXES
        ]
    for what, *probe in probes:
        while not (decided := ignorefile.decides(lines, *probe) or (end, False))[1]:
            at = decided[0]
            line = lines[at].strip(ignorefile.SPACES)
            escaping = ignorefile.escaping(line)
            if at >= end and not escaping:  # the block's own line is no match
                spaced = "as Syncthing reads each line without the spaces at its ends; rename it so no space"
                yield None, Refused(f"no line of {path} can exclude {what}, {spaced} ends its name")
                break
            where = "above" if at < begin else "in" if at < end else "below"
            how = "as Syncthing's first matching line decides; move that line below the block"
            if escaping:
                how = (
                    f"as Syncthing reads each line, steward's block too, {ignorefile.ESCAPED}; "
                    f"{ignorefile.UNESCAPE}"
                )
            before = (
                f"{path} line {at + 1 - (grown if at > end else 0)}, {where} steward's block, may let {what} "
                f"back into the sync, {how}"
            )
            yield line, Refusal(*Marked((before,)).marked("The line", Written(line)))
            lines[at] = ""


def keeps(projects: Path, root: Path, repos: Collection[str], text: bytes) -> None:
    """Refused where `text`, what `projects/.stignore` holds, does not provably ignore each path that `root`,
    which lists `repos`, keeps on this machine (`syncrules.blocked`), naming the line that may let it back
    in."""
    path, at = (
        projects / ".stignore",
        PurePosixPath(*syncrules.under(projects, root).relative_to(projects).parts),
    )
    for _, refusal in unproven(path, ignorefile.lines_of(text), syncrules.blocked({at: repos}), whole=False):
        raise refusal


def _marks(path: Path, lines: list[str]) -> tuple[int, int] | None:
    """Where `lines`, those of the `.stignore` at `path`, hold the two marker lines of steward's block, each a
    whole line, never one a comment quotes; None where neither. Any but one pair in order refuses, naming the
    repair of those lines alone, as a line between them may be all that keeps a file on this machine."""
    markers = [marker.decode() for marker in (BEGIN, END)]
    begins, ends = (
        [n for n, line in enumerate(lines) if line.strip(ignorefile.SPACES) == marker] for marker in markers
    )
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
    lines = ignorefile.lines_of(text)
    marks = _marks(path, lines)
    return [line.strip(ignorefile.SPACES) for line in lines[marks[0] + 1 : marks[1]]] if marks else None


def current(path: Path, kept: bytes, text: bytes) -> bool:
    """Whether steward's block in `kept`, what the `.stignore` at `path` holds, does what the one in `text`
    does, as a person's init would write it (`syncplan.planned`): it lacks no line of it, and one more is a
    project's (`listed`) of a path gone from this disk, or one it has `respelled`, never a checkout's, which
    keeps out a new project there."""
    has, now = (set(block(path, each) or ()) for each in (kept, text))
    top = path.parent
    harmless = {
        ignorefile.literal(at)
        for at in listed(path, kept)
        if not os.path.lexists(top / at) or ignorefile.literal(respelled(top, at)) in now
    }
    return now <= has <= now | harmless


def dropped(path: Path, kept: bytes, text: bytes) -> Iterator[tuple[str, bool]]:
    """Each line of steward's block in `kept`, what the `.stignore` at `path` held, that the one in `text`
    lacks, and whether its path is still on this disk and syncs by `text`: never that of a checkout which
    became a project, as that is to sync."""
    now, lines, top = block(path, text), ignorefile.lines_of(text), path.parent
    for line in block(path, kept) or ():
        if line and line not in now and not line.startswith("//"):
            here = [respelled(top, at) for at in ignorefile.paths([line]) if os.path.lexists(top / at)]
            code = [at for at in here if not os.path.lexists(top / at / "project.toml")]
            yield line, any(not ignorefile.proven(lines, at.parts, below=True) for at in code)


def respelled(top: Path, at: PurePosixPath) -> PurePosixPath:
    """The path `at` under `top`, which a line of the block names, as init writes a project's now: the
    project's folder as the disk spells it, what is in it as given, as `syncrules.blocked` names it, and so
    any `src` right above its last name, a project's own folder of that name too. A disk that folds case, as
    on macOS, still opens a folder by the name it had before a rename in case only, so a line in that name
    never goes by itself (#894)."""
    project = at.parent.parent if at.parent.name == "src" else at.parent
    return PurePosixPath(filesystem.spelled(top, project.parts).relative_to(top), at.relative_to(project))


def listed(path: Path, text: bytes) -> list[PurePosixPath]:
    """The paths the block in `text`, the `.stignore`'s at `path`, excludes for projects
    (`syncrules.blocked`): those above the other checkouts' (`OTHERS`)."""
    return ignorefile.paths(itertools.takewhile(lambda line: line != OTHERS, block(path, text) or ()))


def unlisted(root: Path, environ: Mapping[str, str]) -> set[PurePosixPath]:
    """The clones under the root's `src/` that steward's block excludes as the root's own, relative to the
    root, whatever its project.toml lists now: a delisted repo's does not sync, so the next machine needs none
    of it. Any other code there it needs, though a line of the block keeps it here (`current`), and a clone
    that a line above the block may let back into the sync, as the whole file is read
    (`ignorefile.decides`)."""
    top = syncrules.projects(environ)
    if not samefile.within(root, top):
        return set()
    at, path = PurePosixPath(*syncrules.under(top, root).relative_to(top).parts), top / ".stignore"
    text = ignorefile.held(path)
    clones = [each for each in listed(path, text) if each.parent == at / "src"]
    return {
        each.relative_to(at)
        for each in clones
        if ignorefile.proven(ignorefile.lines_of(text), each.parts, below=True)
    }
