"""Which file a path names, never by its text: its real path past any chain of links (`real`), its
identity (`identity`), and by that whether two paths name one file (`same`) or one lies below another
(`within`)."""

from __future__ import annotations

import contextlib
import os
from pathlib import Path


def real(path: Path | str) -> str:
    """The real path of `path` (`os.path.realpath`), or `path` joined onto the cwd past a chain of links
    longer than the recursion limit, which Python 3.11's `realpath` recurses through, one level per link
    (#222): the kernel follows at most 40 links, so no lookup reaches through such a path, no physical path
    lies under it and it equals no real path. Its `..` stay, so a `..` past the chain names nothing either,
    never the chain's own directory. Under a cwd with no name, as a removed one, `path` as it is (#247): an
    absolute one needs no cwd, as `realpath` reads none for it, and a relative one still runs through the
    chain, so it names nothing for the same reason. The removed directory is not that reason: a `..` from
    it still reaches its old parent. For every path a record, the environment or a flag names, none of which
    holds a NUL; a symlink loop resolves, as `realpath` resolves it."""
    try:
        return os.path.realpath(path)
    except RecursionError:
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
    at, key = Path(real(path)), identity(top)
    return any(identity(up) == key for up in (at, *at.parents))


def identity(path: Path | str) -> tuple[tuple[int, int], tuple[str, ...]]:
    """The device and inode of the deepest of `path`'s real path (`real`) and its parents that steward can
    stat, and the names below it, as text: a path compared before it is made or after it is gone is the same
    as another only where the names that do not exist yet, or no longer do, are the same text below one
    directory. So it never equals a path that exists, and an unreadable one compares no looser than its
    text did. A path that resolves now is its file's own, as the kernel follows its links at this call, with
    no names below: what its real path's stat gives, without the walk of every name `realpath` makes in
    Python, which every `safefiles.planted` check runs (#416)."""
    with contextlib.suppress(OSError):
        stat = os.stat(path)
        return (stat.st_dev, stat.st_ino), ()
    at = Path(real(path))
    for up in (at, *at.parents):
        try:
            stat = os.stat(up)
        except OSError:
            continue
        return (stat.st_dev, stat.st_ino), at.parts[len(up.parts) :]
    return (0, 0), at.parts
