"""Steward's looks at the filesystem, none through a link a lane may make: a look that decides only from a
definite answer (`probe`, `unlooked`, `other`), a name as a filesystem that folds case and normalization
opens it (`folded`, `listed`, `spelled`), the walk of a directory tree by a stack, however deep
(`directories`, `walk`), what is mounted in it (`mounted`), what it takes on disk (`disk_use`), and the
deletion of all of it (`delete`)."""

from __future__ import annotations

import contextlib
import errno
import os
import re
import stat
import sys
import time
import unicodedata
from collections.abc import Callable, Iterator
from pathlib import Path

from steward import process
from steward.refusals import Marked, Refusal, Refused, Written, restorable

OWN_LIMITS = (errno.EMFILE, errno.ENFILE, errno.ENOMEM)  # steward's, which stop its reading, never a lane's
MOUNTED = "something is mounted there, which steward never deletes in: unmount it first"
MOUNTINFO, MOUNT = "/proc/self/mountinfo", "/sbin/mount"  # which list Linux's mounts and a Mac's
MEASURED = 5.0  # seconds `disk_use` counts at most
SIZE_UNITS = ("bytes", "KiB", "MiB", "GiB", "TiB")  # `disk_use`, each 1024 of the one before


def folded(name: str) -> str:
    """`name` as a case- and normalization-insensitive filesystem compares it (Linux casefold: NFD and full
    case folding), segment by segment, since no segment's fold crosses a `/`: two ref names that fold alike
    are one file there."""
    return unicodedata.normalize("NFD", unicodedata.normalize("NFD", name).casefold())


def listed(directory: Path, name: str) -> str | None:
    """The entry of `directory`'s listing that is the file `name` opens there, None where it opens nothing
    steward can stat, as git cannot open it either: the one lookup of an entry by its name, which a
    filesystem that folds case and normalization opens under another (#228). A sibling gone or unstattable
    mid-listing is skipped; refused, never a raw OSError, where the listing cannot be read or no entry is
    `name`'s file, as when it went meanwhile."""
    try:
        found = os.lstat(directory / name)
    except (OSError, ValueError):  # ValueError: no path holds the name, as one with a NUL
        return None
    said: tuple[str, ...] = ()
    try:
        entries = os.listdir(directory)
    except OSError as error:
        said = (Written(str(error)),)
    else:
        if name in entries:
            return name
        for each in entries:
            with contextlib.suppress(OSError):  # gone, or never there for steward
                if os.path.samestat(os.lstat(directory / each), found):
                    return each
    refusal = Marked(("steward cannot tell which entry of a directory is the file a name opens there",))
    refusal = refusal.marked("The directory", Written(str(directory))).marked("The name", Written(name))
    raise Refusal(*refusal.marked("The system said", *said))


def spelled(top: Path, names: tuple[str, ...]) -> Path:
    """The path of `names` below `top`, each as the listing of the directory above it holds it (`listed`),
    down to the deepest that exists and can be listed, the rest as given."""
    for index, name in enumerate(names):
        try:
            entry = listed(top, name)
        except Refused:
            entry = None
        if entry is None:
            return top.joinpath(*names[index:])
        top /= entry
    return top


def delete(path: Path, *, restore: bool = False) -> tuple[str, OSError] | None:
    """Delete what is at the real path `path`, a directory and all in it, as far as it can, or a file a lane
    left in its place, a FIFO too (#275), never a link it finds there, nor through one, on its way from /
    neither: `shutil.rmtree(path, ignore_errors=True)`, without its recursion (`directories`), however deep,
    so it deletes nothing that was not in `path`, whatever link is swapped in meanwhile (#214); a link swapped
    in at `path` between its look and its unlink, which no call of Linux's refuses, it deletes, the link
    alone, never what it leads to. It opens no directory above `path` to read (`O_PATH`, from / down), save
    on macOS, which has no `O_PATH` and opens `path`'s parent to read, by a path no link may lead along
    (`O_NOFOLLOW_ANY`, macOS 11 or later). It deletes nothing where something is mounted at `path` or in it,
    or steward cannot tell (`mounted`). With `restore`, each directory in it gets the owner's bits back first
    (`directories`). Never raises; whatever is left, the caller names: it returns the first thing it
    could not delete, by its path, and why, a link at `path` as ELOOP, else None."""
    if held := mounted(path):
        return held
    parent, failed = None, None
    try:
        if hasattr(os, "O_PATH"):
            flags = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW
            parent = os.open("/", flags)
            for name in path.parent.parts[1:]:
                parent, above = os.open(name, flags, dir_fd=parent), parent
                os.close(above)
        else:
            parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW_ANY)
    except OSError as error:
        if parent is not None:
            os.close(parent)
        return None if isinstance(error, FileNotFoundError) else (str(path.parent), error)

    # The first error that leaves something there, never one of a name gone meanwhile, nor a directory's
    # open that found none: the top's is the stat's below to judge, any other's the unlink's of its name
    try:
        for named, fd, entries, error, _ in directories(path.name, dir_fd=parent, restore=restore):
            if failed is None and error and not isinstance(error, (FileNotFoundError, NotADirectoryError)):
                failed = str(path.parent / named()), error
            for entry in entries if fd is not None else ():  # never by name from where steward runs
                try:
                    (os.rmdir if entry.is_dir(follow_symlinks=False) else os.unlink)(entry.name, dir_fd=fd)
                except FileNotFoundError:
                    pass
                except OSError as error:
                    failed = failed or (str(path.parent / named() / entry.name), error)
        mode = os.stat(path.name, dir_fd=parent, follow_symlinks=False).st_mode
        if stat.S_ISDIR(mode):
            os.rmdir(path.name, dir_fd=parent)
        elif stat.S_ISLNK(mode):
            failed = failed or (str(path), OSError(errno.ELOOP, os.strerror(errno.ELOOP)))
        else:
            os.unlink(path.name, dir_fd=parent)
    except FileNotFoundError:
        pass
    except OSError as error:
        failed = failed or (str(path), error)
    finally:
        os.close(parent)
    return failed


def mounted(path: Path) -> tuple[str, OSError] | None:
    """What keeps the real path `path` from being deleted, by steward or by Orca, as that would delete what a
    mount there holds (#842): the first mount at or below it, by the system's own list, which has a bind mount
    too, but no btrfs subvolume, a folder with a device of its own; or `path` when steward cannot read that,
    never taken for none (DESIGN §6.6); and why, as `delete` returns it; else None."""
    try:
        if sys.platform == "darwin":  # `<what> on <where> (<options>)`, unescaped, so from each ` on /`
            found = re.findall(rb"(?= on (/.*?)(?: \([^()]*\))?$)", process.answer([MOUNT]), re.MULTILINE)
        else:  # `<where>` is the fifth field, a blank, a line break and `\` in it as `\<octal>`
            rows = [line.split(b" ")[4] for line in Path(MOUNTINFO).read_bytes().split(b"\n") if line]
            found = [re.sub(rb"\\([0-7]{3})", lambda code: bytes([int(code[1], 8)]), row) for row in rows]
    except OSError as error:
        why = f"steward cannot tell what is mounted there: {error.strerror or error}"
        return str(path), OSError(error.errno or errno.EIO, why)
    for at in map(os.fsdecode, found):
        if f"{folded(at)}/".startswith(f"{folded(str(path))}/"):
            return at, OSError(errno.EBUSY, MOUNTED)
    return None


class Bounded(OSError):
    """The walk's bound crossed (`directories`), as what lies past it, which stops the walk."""


class Deep(Bounded):
    """The walk's bound on depth crossed (`directories`), which no path git makes reaches
    (`linkcheck.DEEPEST`)."""


class Unclimbed(OSError):
    """The walk's own ESTALE (`directories`), naming the directory it could not climb back out of, so no
    filesystem's ESTALE, which names what the call was given (a bare name, a descriptor), passes for it."""


KINDS = {stat.S_IFDIR: "a directory", stat.S_IFREG: "a file", stat.S_IFLNK: "a link"}


def probe(kind: Callable[[int], bool], path: Path, *, follow: bool = True) -> bool:
    """Whether `path`, past a link only when it may `follow` one, is there and of `kind` (`stat.S_ISDIR`,
    `stat.S_ISREG`). One steward cannot look at refuses (`unlooked`), never read as absent."""
    try:
        return kind(os.stat(path, follow_symlinks=follow).st_mode)
    except OSError as error:
        unlooked(error)
        return False


def unlooked(error: OSError, refusal: Callable[[str], Exception] = Refused) -> None:
    """Refuses a look that failed (`error`), as `refusal`, naming its path and cause, unless nothing is
    there: every probe of steward's (`probe`, `handoffchecks.names_in` and `handoffsync`'s walk of
    `_carried`, the scan of ~/Projects, Syncthing's `config.xml`) decides from a definite answer (DESIGN
    §6.6). Its step makes the path readable only where the owner's bits clear the error (`restorable`); any
    other, a file where a directory is looked through (ENOTDIR), a loop of links (ELOOP), macOS privacy's
    EPERM, is to clear."""
    if not isinstance(error, FileNotFoundError):
        step = "make it readable by you" if restorable(error) else "clear that"
        cause = f"steward cannot look at {error.filename} ({error.strerror}), so it cannot tell what is there"
        raise refusal(f"{cause}; {step}")


def other(path: Path, kind: int) -> Refused | None:
    """The refusal of what is at `path` where steward writes a `kind` (`KINDS`) and a look (lstat) shows
    something else, which steward writes nothing over: moving it away loses nothing. None when the look shows
    nothing there or that kind; one steward cannot make refuses (`unlooked`)."""
    try:
        found = stat.S_IFMT(os.lstat(path).st_mode)
    except OSError as error:
        unlooked(error)
        return None
    if found == kind:
        return None
    there = KINDS.get(found, "a FIFO, a socket or a device")
    return Refused(f"{path} is {there}, not {KINDS[kind]}, so steward writes nothing over it; move it away")


def walk(
    top: str | Path, onerror: Callable[[OSError], object] | None = None
) -> Iterator[tuple[str, list[str], list[str]]]:
    """`os.walk(top, onerror=onerror)`, top down, entering no link, but by a stack, as `os.walk` recurses per
    level on Python 3.11 (`directories`): so a chain of directories as deep as any is walked whole, and its
    caller prunes what it enters by the list of directories it is given, as with `os.walk`."""
    stack = [os.fspath(top)]
    while stack:
        at = stack.pop()
        try:
            with os.scandir(at) as listing:
                entries = list(listing)
        except OSError as error:
            if onerror is not None:
                onerror(error)
            continue
        names, files, entered = [], [], set()
        for entry in entries:
            try:
                is_dir, link = entry.is_dir(), entry.is_symlink()
            except OSError:  # as `os.walk`: one that cannot be looked at is no directory
                is_dir, link = False, False
            (names if is_dir else files).append(entry.name)
            if is_dir and not link:
                entered.add(entry.name)
        yield at, names, files
        stack.extend(os.path.join(at, name) for name in reversed(names) if name in entered)


def disk_use(top: Path, *, seconds: float | None = None, trifle: int = 0) -> str:
    """What the directory `top` and all in it take on disk, readably (`3.1 GiB`), looking through no link
    (`directories`), as one may lead to a mount that died: what a retire keeps of a lane's folder and doctor
    finds left (#687). What cannot be read counts as 0. Past `seconds` (MEASURED) it counts no further, and
    says `at least`; what may lead to a mount, slow and on another disk, it does not count (#842). Empty where
    `top` is no directory, and for less than `trifle` bytes."""
    if os.path.islink(top) or not os.path.isdir(top):
        return ""
    if mounted(Path(os.path.realpath(top))):
        return "an unknown size, as something may be mounted there"
    total, most, until = 0, "", time.monotonic() + (seconds or MEASURED)
    for _, fd, entries, *_ in directories(os.fspath(top)):
        for entry in (None, *(entries if fd is not None else ())):  # None: an empty directory takes time too
            if entry:
                with contextlib.suppress(OSError):
                    total += os.stat(entry.name, dir_fd=fd, follow_symlinks=False).st_blocks * 512
            if time.monotonic() > until:
                most = "at least "
                break
        if most:
            break
    if total < trifle and not most:
        return ""
    power = min(len(SIZE_UNITS) - 1, (total.bit_length() - 1) // 10) if total else 0
    return most + (f"{total} bytes" if power == 0 else f"{total / 1024**power:.1f} {SIZE_UNITS[power]}")


def directories(
    top: str,
    most: int | None = None,
    deepest: int | None = None,
    dir_fd: int | None = None,
    *,
    restore: bool = False,
) -> Iterator[
    tuple[
        Callable[[], str], int | None, list[os.DirEntry[str]], OSError | None, tuple[str, int | None] | None
    ]
]:
    """Each directory at and below `top`, never through a link, bottom up, so each comes after all below it:
    what gives its path, until the next is asked for, at a cost that grows with its length, so a caller asks
    only for those it names; a descriptor open on it until then, or None when it cannot be opened; its
    entries, each one's type read already, so asking it again never raises, while any other look goes by its
    name through that descriptor, as the one it was read under may be closed; why it could not be opened, or
    read to its end (listed in part, or an entry that cannot be read); and, when it could not be opened, its
    name and a descriptor on the directory it is in, open until the next is asked for (for `top`, `dir_fd`,
    which `top` is relative to when given, else None, as its name is its path), so it can be looked up again
    without its path (#197), else None. A stack, not
    recursion, as `os.walk`, `os.fwalk` and `shutil.rmtree` recurse per level on Python 3.11, past its
    recursion limit in a chain of directories as deep as a lane may make one (#183, #196); a name per level,
    not its path, so memory grows with the depth, not its square; and two descriptors held at a time (four
    while the next opens and is listed), not one per level, which the open-file limit cuts off (a soft limit
    of 1024 is common). Each directory is opened in the one above it, which stays open until one below opens
    in turn, so climbing out of one steward can list but not search (mode 644), which has none below it to
    open, needs no lookup in it; above that, a directory is opened again through the `..` of the one it came
    up from, only while it is still the directory it came from, which a lane may move meanwhile; else what is
    left above comes with no descriptor, its entries as they were read, the rest of it unwalked, and why:
    steward's limit, or that the one it came from changed while it was read (`Unclimbed`, naming it). Never
    raises. Past its bounds when given, more than `most` entries in all or a path longer than `deepest` below
    `top`, it reads no further: what is left comes with its descriptor and its entries as they were read, the
    first of it (where the bound was crossed) its error `Bounded`, the rest of it unwalked. With `restore`,
    each directory gets the owner's bits back before it is read: one it opens, through its descriptor; one
    the owner cannot open, by its name in the one above, once a look that follows no link finds a directory
    there (a link a lane swaps in between the two gets the owner's bits added to what it leads to)."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    read, bounded = 0, None

    def opened(name: str, dir_fd: int | None, length: int) -> tuple[int | None, list]:
        """A descriptor on `name` in `dir_fd`, and its frame: its name, what it is (its device and inode, all
        `up` compares), its entries, why they stop short or it cannot be opened, the directories among them,
        to go down into, and its path's length below `top`."""
        nonlocal read, bounded
        entries: list[os.DirEntry[str]] = []
        itself, error = None, None
        try:
            try:
                fd = os.open(name, flags, dir_fd=dir_fd)
            except PermissionError:
                if not restore or not stat.S_ISDIR(
                    mode := os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mode
                ):
                    raise
                os.chmod(name, stat.S_IMODE(mode) | stat.S_IRWXU, dir_fd=dir_fd)
                fd = os.open(name, flags, dir_fd=dir_fd)
        except OSError as failed:
            return None, [name, itself, entries, failed, iter(()), length]
        try:
            itself = (st := os.fstat(fd)).st_dev, st.st_ino
            if restore and st.st_mode & stat.S_IRWXU != stat.S_IRWXU:
                os.fchmod(fd, stat.S_IMODE(st.st_mode) | stat.S_IRWXU)
            with os.scandir(fd) as listing:
                for entry in listing:
                    read += 1
                    if most is not None and read > most:
                        bounded = Bounded(f"more than {most:,} entries")
                        raise bounded
                    entry.is_dir(follow_symlinks=False)
                    entries.append(entry)
        except OSError as failed:
            error = failed
        return fd, [
            name,
            itself,
            entries,
            error,
            iter([e.name for e in entries if e.is_dir(follow_symlinks=False)]),
            length,
        ]

    def path() -> str:
        """The path of the directory atop the stack."""
        return os.path.join(top, *(frame[0] for frame in stack[1:]))

    def up(fd: int, frame: list) -> int | None:
        """A descriptor on the directory above the one atop the stack, open on `fd`, through its `..`, while
        that is `frame`'s; else None, and `frame` and those above it say why."""
        lost: OSError | None = None
        try:
            above = os.open("..", flags, dir_fd=fd)
        except OSError as failed:
            lost = failed if failed.errno in OWN_LIMITS else None
        else:
            with contextlib.suppress(OSError):
                if ((st := os.fstat(above)).st_dev, st.st_ino) == frame[1]:
                    return above
            os.close(above)
        lost = lost or Unclimbed(errno.ESTALE, "changed while it was read", path())
        for each in stack:
            each[3] = each[3] or lost
        return None

    fd, frame = opened(top, dir_fd, 0)
    stack, above = [frame], None  # `above`: one on the directory above `fd`'s, until one below `fd`'s opens
    if fd is None:
        yield path, None, frame[2], frame[3], (top, dir_fd)
        return
    try:
        while stack:
            _, _, entries, error, below, length = stack[-1]
            if fd is not None and not bounded and (name := next(below, None)) is not None:
                if deepest is not None and length + 1 + len(name) > deepest:
                    stack[-1][3] = bounded = Deep(f"a path more than {deepest:,} characters below it")
                    continue
                child, frame = opened(name, fd, length + 1 + len(name))
                stack.append(frame)
                if child is None:
                    yield path, None, frame[2], frame[3], (name, fd)
                    stack.pop()
                    continue
                if above is not None:  # `fd`'s is searchable, as `child` opened in it: its `..` leads up
                    os.close(above)
                above, fd = fd, child
                continue
            yield path, fd, entries, error, None
            if fd is not None:
                done, fd, above = fd, above, None
                if fd is None and len(stack) > 1:
                    fd = up(done, stack[-2])
                os.close(done)
            stack.pop()
    finally:  # a caller that stopped early
        for each in (fd, above):
            if each is not None:
                os.close(each)
