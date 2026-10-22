"""Whether a Syncthing folder syncs a path, read from the `.stfolder` markers and the `.stignore` files."""

from __future__ import annotations

from pathlib import Path

from steward import events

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
        # Through a link, as Syncthing reads it; one under `local/` a lane may have made, so never blocking
        lines = events.contents(folder / ".stignore", follow=True).decode().splitlines()
    except (OSError, UnicodeDecodeError):
        return False
    excluded = False
    for line in lines:
        line = line.strip()
        if not line or line.startswith("//"):
            continue
        if line.startswith("#include"):
            return False
        pattern, include, fold = _strip_prefixes(line)
        if include:
            if _may_reach(pattern, parts):
                return False
        elif _excludes(pattern, parts, fold):
            excluded = True
    return excluded


def _strip_prefixes(pattern: str) -> tuple[str, bool, bool]:
    """The pattern bare of its `!`, `(?i)` and `(?d)` prefixes, which Syncthing takes once each, any order."""
    seen: set[str] = set()
    while prefix := next((p for p in ("!", "(?i)", "(?d)") if p not in seen and pattern.startswith(p)), ""):
        seen.add(prefix)
        pattern = pattern.removeprefix(prefix)
    return pattern, "!" in seen, "(?i)" in seen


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
