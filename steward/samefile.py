"""Which file a path names, never by its text: its real path past any chain of links (`real`), its
identity (`identity`), and by that whether two paths name one file (`same`) or one lies below another
(`within`). A path any file names may be of any length, so each costs memory by its length alone and time by
no more of it than the system opens (#853)."""

from __future__ import annotations

import contextlib
import errno
import os
from collections.abc import Iterator
from pathlib import Path

# The longest path the system opens by name, in bytes with the NUL that ends it: Linux's 4,096, macOS's 1,024
PATH_MAX = os.pathconf("/", "PC_PATH_MAX")


def real(path: Path | str) -> str:
    """The real path of `path` (`os.path.realpath`), or `path` joined onto the cwd past a chain of links
    longer than the recursion limit, which Python 3.11's `realpath` recurses through, one level per link
    (#222): the kernel follows at most 40 links, so no lookup reaches through such a path, no physical path
    lies under it and it equals no real path. Its `..` stay, so a `..` past the chain names nothing either,
    never the chain's own directory. Under a cwd with no name, as a removed one, `path` as it is (#247): an
    absolute one needs no cwd, as `realpath` reads none for it, and a relative one still runs through the
    chain, so it names nothing for the same reason. The removed directory is not that reason: a `..` from
    it still reaches its old parent. So does a path longer than the system opens (`too_long`) come back,
    which `realpath` walks in time that grows with the square of its length (#853). For every path a record,
    the environment or a flag names, none of which holds a NUL; a symlink loop resolves, as `realpath`
    resolves it."""
    with contextlib.suppress(RecursionError):
        if not too_long(path):
            return os.path.realpath(path)
    try:
        return os.path.join(os.getcwd(), path)
    except OSError:
        return os.fspath(path)


def same(one: Path | str, other: Path | str) -> bool:
    """Whether `one` and `other` name one file, by its identity (`identity`), never by their text: a
    filesystem that folds case opens one directory under names that differ in case, a casefold ext4's getcwd
    names it in the case its first lookup used, which a later lookup may change, and macOS's APFS opens a
    name given in NFC for one stored in NFD; git and Orca each name it as they found it (#228)."""
    return identity(one) == identity(other)


def within(path: Path | str, top: Path | str) -> bool:
    """Whether `path` is `top` or below it, by identity (`same`), past every link on the way to `path`."""
    (found, parts), (key, below) = _walked(path), identity(top)
    return any(at == key and parts[depth : depth + len(below)] == below for at, depth in found)


def cwd_within(cwd: Path | str, top: Path | str) -> bool:
    """Whether `cwd`, a process's working directory as the system names it, is `top` or below it (`within`),
    at any depth: one that goes down step by step gets deeper than the system opens by name (`too_long`).
    That text is physical, with no link and no `..`, so its deepest directory the system opens holds it."""
    name = os.fsencode(cwd)
    return within(os.fsdecode(name[:PATH_MAX].rpartition(b"/")[0]) if too_long(name) else cwd, top)


def identity(path: Path | str) -> tuple[tuple[int, int], tuple[str, ...]]:
    """The device and inode of the deepest of `path`'s real path (`real`) and its parents that steward can
    stat, and the names below it, as text: a path compared before it is made or after it is gone is the same
    as another only where the names that do not exist yet, or no longer do, are the same text below one
    directory. So it never equals a path that exists, and an unreadable one compares no looser than its
    text did. One longer than the system opens (`too_long`) is below no directory: only its own text equals
    it. A path that resolves now is its file's own, as the kernel follows its links at this call, with
    no names below: what its real path's stat gives, without the walk of every name `realpath` makes in
    Python, which every `safefiles.planted` check runs (#416)."""
    with contextlib.suppress(OSError):
        stat = os.stat(path)
        return (stat.st_dev, stat.st_ino), ()
    found, parts = _walked(path)
    key, depth = found[-1]
    return key, parts[depth:]


def passed(path: Path) -> Iterator[tuple[str, str, tuple[tuple[int, int], tuple[str, ...]]]]:
    """Each directory the absolute `path` names, from / down, and `path` itself, up to the longest the system
    opens (`too_long`): its text, its real path (`real`) and its identity (`identity`); before one that is a
    link, each on the way to where it leads. In one walk, as each name is looked up once, below the real path
    of the one before: a caller that asks `identity` of each parent walks each from / (#862)."""
    named, at, key, below = "", "", (0, 0), ()
    for name in path.parts:
        named, step = os.path.join(named, name), os.path.join(at, name)
        if too_long(named):
            return
        if name == "..":
            at = os.path.dirname(at)
            key, below = (key, below[:-1]) if below else identity(at)
        elif os.path.islink(step) and (at := real(step)) != step:  # a loop's real path is a link still
            yield from passed(Path(at))
            key, below = identity(at)
        else:
            at = step
            try:
                stat = os.stat(at)
                key, below = (stat.st_dev, stat.st_ino), ()
            except OSError:
                below = (*below, name)
        yield named, at, (key, below)


def _walked(path: Path | str) -> tuple[list[tuple[tuple[int, int], int]], tuple[str, ...]]:
    """The device and inode of each directory on the way to `path`'s real path, and of that itself, which
    steward can stat, from / down, each with how many of the path's parts lead to it, after a (0, 0) that no
    file has; and those parts. In one walk, which ends where the system takes no longer path, as a short
    path's links may lead to a real one of any length."""
    if too_long(path):
        return [((0, 0), 0)], (os.fspath(path),)
    parts = Path(real(path)).parts
    found, up = [((0, 0), 0)], ""
    for depth, part in enumerate(parts, 1):
        up = os.path.join(up, part)
        try:
            stat = os.stat(up)
        except OSError as error:
            if error.errno == errno.ENAMETOOLONG:
                break
        else:
            found.append(((stat.st_dev, stat.st_ino), depth))
    return found, parts


def too_long(path: Path | str | bytes) -> bool:
    """Whether `path`, as given, is longer than the system opens by name (`PATH_MAX`), so it names nothing."""
    return len(os.fsencode(path)) >= PATH_MAX
