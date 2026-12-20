"""A `.stignore` as Syncthing reads it (stignore(5)): which of its lines decides a path, and whether it
provably ignores it (`decides`), the one rule for every such answer; the step that clears a line steward
cannot prove (`ignore_step`); whether a folder on this disk may sync a path, read from its `.stfolder` marker
and its `.stignore` (`synced`); and a path written as the one pattern that matches it (`literal`), and read
back (`paths`)."""

from __future__ import annotations

import itertools
import re
import stat
import sys
import unicodedata
from collections.abc import Iterable
from pathlib import Path, PurePosixPath

from steward import filesystem, safefiles

WILDCARDS = frozenset("*?[]{}\\")
# What Syncthing trims off a line, by Go's `TrimSpace`: what `str.strip` does but U+001C to U+001F
SPACES = "".join(char for char in map(chr, range(0x3001)) if char.isspace() and not "\x1c" <= char <= "\x1f")
GO_LOWER = {0x130: "i"}  # where Go's `unicode.ToLower` lowers a character other than `str.lower` does alone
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


def literal(path: PurePosixPath) -> str:
    """`path` as an anchored `.stignore` pattern that matches it alone: `/` before each of its names, each
    character Syncthing reads as a pattern's (`WILDCARDS`) escaped by a backslash, as it reads one on every
    platform but Windows; the folder's own top, with no name, as nothing, so a project there has `/local`,
    never `/./local`, which matches nothing. A name with a line break the scan refuses first
    (`syncplan.scan`)."""
    anchored = "".join(f"/{name}" for name in path.parts)
    return "".join(f"\\{char}" if char in WILDCARDS else char for char in anchored)


def paths(lines: Iterable[str]) -> list[PurePosixPath]:
    """The path under ~/Projects each of `lines`, of steward's block, excludes; none of any other pattern."""
    anchored = (each for line in lines if line[:1] == "/" and (each := _names(line)) is not None)
    return [PurePosixPath(*names) for each in anchored if None not in (names := [*map(_unescaped, each)])]


def held(path: Path) -> bytes:
    """What the `.stignore` at `path` holds: nothing where none is. Anything there but a file refuses, and so
    does any other look that fails."""
    if (other := filesystem.other(path, stat.S_IFREG)) is not None:
        raise other
    try:
        return safefiles.contents(path)
    except OSError as error:
        filesystem.unlooked(error)
        return b""


def lines_of(text: bytes) -> list[str]:
    """The lines of a `.stignore`, split as Syncthing does: at each line feed, never at a U+2028 in a name."""
    return text.decode(errors="surrogateescape").split("\n")


def names_in(line: str, at: tuple[str, ...]) -> PurePosixPath | None:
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


def synced(
    path: Path,
    below: bool = False,
    step: str = "exclude it in that folder's .stignore",
    keeps_out: bool = True,
) -> str:
    """The step that clears the first Syncthing folder holding `path` that may sync it, or with `below` all
    below it (`ignore_step`, with `step` and `keeps_out`); "" where each provably ignores it, so a doubtful
    path is treated as one that may already have a `project.toml` on its way. A folder's root holds a
    `.stfolder` marker."""
    for folder in (path, *path.parents):
        if (folder / ".stfolder").exists() and (
            found := ignore_step(folder, path.relative_to(folder).parts, below, step, keeps_out)
        ):
            return found
    return ""


def ignore_step(folder: Path, parts: tuple[str, ...], below: bool, step: str, keeps_out: bool = True) -> str:
    """The step that makes the `.stignore` of `folder` provably ignore `parts` (`decides`), "" where it does:
    `step`, the caller's exclusion, as for one it cannot read, but where `#include`, `#escape=` (`DIRECTIVES`)
    and `!` lines keep it unproven, the step that clears each of those lines, then `step` where no other line
    decides it, or first where a `!` line is among them, so the exclusion it adds stands above that line once
    it is moved. A `!` line that brings `parts` back is the owner's choice to sync it: its step is `step`
    alone where `step` does not keep `parts` out (not `keeps_out`, as init's wait for the first sync)."""
    path = folder / ".stignore"
    try:
        # Through a link, as Syncthing reads it; one under `local/` a lane may have made, so never blocking
        lines = lines_of(safefiles.contents(path, follow=True))
    except OSError:
        return step
    steps, reincluded = [], False
    while (decided := decides(lines, parts, below=below)) and not decided[1]:
        at, line = decided[0], lines[decided[0]]
        if escaping(line):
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


def proven(lines: list[str], parts: tuple[str, ...], below: bool) -> bool:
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
    so it counts as synced, an `#escape=` wherever it stands (`first_escape`). None where no line decides it:
    synced. The one rule for whether a `.stignore` lets a path sync."""
    escape = first_escape(lines)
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


def first_escape(lines: list[str]) -> int | None:
    """The index of the first `#escape=` line of `lines`, a `.stignore`'s, if any: Syncthing reads each line
    by the escape character it sets, and refuses the whole file where it stands below a pattern."""
    return next((at for at, line in enumerate(lines) if escaping(line)), None)


def escaping(line: str) -> bool:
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
