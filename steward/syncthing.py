"""Whether a Syncthing folder syncs a path, read from the `.stfolder` markers and the `.stignore` files."""

from __future__ import annotations

from pathlib import Path

WILDCARDS = frozenset("*?[]{}\\")


def synced(path: Path) -> bool:
    """True unless every Syncthing folder holding `path` provably ignores it.

    A folder's root holds a `.stfolder` marker. Proof is deliberately narrow: a literal `/a/b` line naming
    `path` or one of its ancestors, or a literal single-name line matching one of its components, and no `!`
    include that could reach back into it. Anything this reader cannot prove (wildcards, `#include`) counts
    as synced, so a doubtful path is treated as one that may already have a `project.toml` on its way.
    """
    for folder in (path, *path.parents):
        if (folder / ".stfolder").exists() and not _ignored(folder, path.relative_to(folder).parts):
            return True
    return False


def _ignored(folder: Path, parts: tuple[str, ...]) -> bool:
    try:
        lines = (folder / ".stignore").read_text().splitlines()
    except OSError:
        return False
    excluded = False
    for line in lines:
        line = line.strip()
        if not line or line.startswith("//"):
            continue
        if line.startswith("#include"):
            return False
        include = line.startswith("!")
        pattern, fold = _strip_prefixes(line.removeprefix("!"))
        if include:
            if _may_reach(pattern, parts):
                return False
        elif _excludes(pattern, parts, fold):
            excluded = True
    return excluded


def _strip_prefixes(pattern: str) -> tuple[str, bool]:
    fold = False
    while pattern.startswith(("(?d)", "(?i)")):
        fold = fold or pattern.startswith("(?i)")
        pattern = pattern[4:]
    return pattern, fold


def _excludes(pattern: str, parts: tuple[str, ...], fold: bool) -> bool:
    if WILDCARDS & set(pattern):
        return False
    if fold:
        pattern, parts = pattern.lower(), tuple(part.lower() for part in parts)
    if pattern.startswith("/"):
        names = tuple(pattern.strip("/").split("/"))
        return parts[: len(names)] == names
    return "/" not in pattern and pattern in parts


def _may_reach(pattern: str, parts: tuple[str, ...]) -> bool:
    """Whether an include could re-include `parts`, an ancestor of it, or something below it."""
    if not pattern.startswith("/"):
        return True
    literal = []
    for name in pattern.strip("/").split("/"):
        if WILDCARDS & set(name):
            break
        literal.append(name.lower())
    lowered = [part.lower() for part in parts]
    shorter = min(len(literal), len(lowered))
    return literal[:shorter] == lowered[:shorter]
