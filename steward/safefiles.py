"""Each file steward opens where a hand or a lane can reach it (below the root or its `local/`, in a log
directory, in a lane's tree): never through a link a lane planted, never blocking on a FIFO, below a
directory reached without a link (`beneath`, `regular`, `own_file`, `contents`, `replace`), and the
refusal of what a lane planted there, with its remedy (`planted`, `linked`)."""

from __future__ import annotations

import contextlib
import errno
import os
import stat
from collections.abc import Iterator
from pathlib import Path
from typing import BinaryIO, Literal

from steward.refusals import Marked, Planted, Written

# bytes: the most a file from outside steward's log may hold (`contents`). Far above any file steward writes:
# the largest, a launch record, holds an agent's argv, which execve caps at 6 MiB, grown by JSON's escapes at
# most sixfold; a check command is one argument, at most 128 KiB.
MAX_FILE = 64 * 2**20
# The cache's remedy (`linked`, `cache._Cursor`): every file SQLite opens as the cache is removed together, as
# the cache is disposable and never synced, whereas SQLite parses what a copy keeps and replays a foreign WAL.
CACHE_REMEDY = (
    "remove steward.db, steward.db-journal, steward.db-wal and steward.db-shm beside it, and steward rebuilds"
    " the cache from the event log"
)
# The remedy of a link at any name steward makes its own (`planted`). Steward cannot tell from what a lane
# wrote whether a link leads to its own (a chain may end anywhere), so no remedy copies from what it names.
REMEDY = (
    "remove the link, not what it names, and steward makes the store, file or lock anew; steward never"
    " follows a link, so data the owner moved elsewhere on purpose must be moved back into place by hand"
)


class Linked(OSError):
    """A regular file with another name too where steward makes its own or reads the owner's (`linked`)."""


def local_dir(root: Path) -> Path:
    """`<root>/local`, machine-local: the top each walk to a file of steward's there starts from (`beneath`),
    as the owner may link it elsewhere (DESIGN)."""
    return root / "local"


def real(root: Path, path: Path) -> Path:
    """`path`, below `local_dir(root)`, by the real path of that alone, never through a lane's link (#842)."""
    return Path(os.path.realpath(local_dir(root)), path.relative_to(local_dir(root)))


def beneath(top: Path, directory: Path, *, make: bool = False) -> int:
    """A descriptor of `directory`, at or below `top`, a directory no lane can replace (the root, its
    `local/`, steward's config directory), each directory from `top` to it made first when `make`. `top` is
    opened as it resolves, an owner's link there trusted, and each name below it in the one opened before,
    never through a link, so no link a lane puts in place of a directory on the way, before the walk or after
    it, leads what steward does relative to the descriptor elsewhere (#227): `O_NOFOLLOW` alone guards only
    the last name. A link or anything but a directory on the way refuses (`planted`)."""
    if make:
        top.mkdir(parents=True, exist_ok=True)
    descriptor, at = os.open(top, os.O_RDONLY | os.O_DIRECTORY), top
    try:
        for name in directory.relative_to(top).parts:
            at = at / name
            if make:
                with contextlib.suppress(FileExistsError), named(at):
                    os.mkdir(name, dir_fd=descriptor)
            try:
                with named(at):
                    below = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor)
            except OSError as error:
                if error.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise planted(at) from None
                raise
            os.close(descriptor)
            descriptor = below
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


@contextlib.contextmanager
def named(path: Path, target: Path | None = None) -> Iterator[None]:
    """Each OSError of a file call within it named by `path` in full, and a rename's by `target` too, never by
    the bare name a call relative to a directory's descriptor was given (`beneath`), so a refusal says where
    (#227). A refusal of steward's own, which names no file of the call's, passes as it is."""
    try:
        yield
    except OSError as error:
        if error.filename is not None:
            error.filename = os.fspath(path)
        if error.filename2 is not None and target is not None:
            error.filename2 = os.fspath(target)
        raise


CREATES = 5  # the most opens of a file `regular` creates; on macOS the second one found it (#614)


def regular(
    path: Path,
    flags: int,
    mode: int = 0o644,
    *,
    whose: Literal["steward", "owner"] | None = None,
    top: Path | None = None,
) -> int:
    """A descriptor of the file at `path`, one a hand or a lane may have made (under `local/` or a log
    directory, in a lane's tree or its git directory), opened with `flags`: refused (OSError) for anything but
    a regular file, so the open never blocks (a FIFO no writer or reader holds), no read runs without end
    (`/dev/zero`) and no write lands where no reader looks. The check is on the descriptor, opened
    non-blocking, so what is read or written is what was checked. A name of `whose` making, steward's or the
    owner's, is opened never through a link, and a link, a FIFO or any other file there refuses with its
    remedy (`planted`). Below a `top`, it is opened in its directory as reached from there (`beneath`), made
    first when `flags` create the file. There macOS answers ENOENT to the loser of two callers, threads or
    processes, that create one name at once, though the directory is there (#614): so a create is tried up to
    CREATES times, and a directory that is gone answers the same each time."""
    parent = beneath(top, path.parent, make=bool(flags & os.O_CREAT)) if top else None
    name = path.name if top else path
    try:
        with named(path):
            for left in reversed(range(CREATES if flags & os.O_CREAT else 1)):
                try:
                    descriptor = os.open(
                        name, flags | os.O_NONBLOCK | (os.O_NOFOLLOW if whose else 0), mode, dir_fd=parent
                    )
                    break
                except FileNotFoundError:
                    if not left:
                        raise
    except OSError:  # ELOOP for a link, ENXIO for a FIFO no reader holds, EACCES for one at mode 000
        with contextlib.suppress(FileNotFoundError), named(path):
            if whose and not stat.S_ISREG(os.lstat(name, dir_fd=parent).st_mode):
                raise planted(path, whose) from None
        raise
    finally:
        if parent is not None:
            os.close(parent)
    if not stat.S_ISREG(os.fstat(descriptor).st_mode):
        os.close(descriptor)
        raise planted(path, whose) if whose else OSError(errno.EINVAL, "not a regular file", str(path))
    return descriptor


def own_file(path: Path, kind: Literal["data", "lock"], mode: int = 0o644, *, top: Path) -> int:
    """A descriptor of `path`, a file steward makes and opens again where a lane can reach it, of its `kind`
    (`linked`): a day file of the event log or a lane's log, open to append, or a lock, open to lock. It is
    opened never through a link and never blocking (`regular`, below `top`): a link, a FIFO or any other file
    a lane planted at its name or in place of a directory on the way refuses (`planted`), and a regular file
    with another name too refuses as well (`linked`). The cache's files `cache.connect` guards, as SQLite
    opens them."""
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT if kind == "data" else os.O_RDWR | os.O_CREAT
    descriptor = regular(path, flags, mode, whose="steward", top=top)
    if os.fstat(descriptor).st_nlink != 1:
        os.close(descriptor)
        raise linked(path, kind)
    return descriptor


def planted(path: Path | str, whose: Literal["steward", "owner"] = "steward") -> OSError:
    """The refusal of a link, a FIFO or any other file at `path` where steward makes its own, as a lane may
    plant one (#208), with its remedy: once it is removed, steward makes its own again. At a name only the
    owner writes (`project.toml`, a rule snippet), steward makes nothing anew, so the remedy there is the
    owner's own file in its place, a regular one (#225). A link names its target, as the lane wrote it,
    whether or not it resolves: the line is chosen by `readlink` alone, never a stat through the link, which
    may block on a hung mount or start an automount (#266). The target is the one part of the line that is
    `Written`, behind its marker after the remedy (`Marked`), so it never reads as a step of steward's, and a
    secret-shaped one withholds that alone (`log.recordable`), never the path or the remedy (`REMEDY`)."""
    remedy = (
        REMEDY
        if whose == "steward"
        else f"replace it with the project's own {Path(path).name} as a regular file; steward never follows a"
        " link there or reads anything but a regular file"
    )
    try:
        target = os.readlink(path)
    except OSError:  # no link, or no longer one
        if whose == "steward":
            remedy = "remove it, and steward makes it anew"
        return OSError(f"{path} is a link, a FIFO or another file steward did not make: {remedy}")
    refusal = Marked((str(path), f" is a link, so steward does not use it: {remedy}"))
    return Planted(*refusal.marked("It leads to", Written(target)))


def linked(path: Path | str, kind: Literal["cache", "data", "lock", "owner"]) -> Linked:
    """The refusal of a regular file with another name too at `path` where steward makes its own (#238), with
    the remedy of its `kind`, which recovers steward in both cases: a lane linked a file of the owner's there,
    through which steward would write it, or steward's own was given a second name elsewhere (a lane's `ln`,
    the owner's `cp -al` snapshot). Each waits until nothing runs that may write or lock the file, so nothing
    lands on the one this name then leaves:
    - the cache, its database and every file SQLite opens beside it (`cache.connect`): removed together
      (CACHE_REMEDY);
    - data, a day file of the event log or a lane's log, or a file of steward's it reads (`opened`), the
      registry: copied, so both names keep its contents, as removing steward's own would lose them (a day's
      events, on every host it syncs to; the projects registered);
    - a lock, which holds nothing: removed, so steward makes it anew;
    - a file only the owner writes (`project.toml`, a rule snippet): the project's own in its place (#225)."""
    remedy = {
        "cache": f"{CACHE_REMEDY}; the other name keeps its contents",
        "data": "copy it to a new file beside it and rename the copy over this name; both names keep its"
        " contents, and this one is steward's alone",
        "lock": "remove it, and steward makes it anew; the other name keeps its contents",
        "owner": f"replace it with the project's own {Path(path).name}, a file of this name alone; the other"
        " name keeps its contents",
    }[kind]
    return Linked(
        f"{path} has another name too, so steward does not use it: while no steward process or lane runs,"
        f" {remedy}"
    )


def opened(
    path: Path,
    *,
    follow: bool = False,
    whose: Literal["steward", "owner"] | None = None,
    top: Path | None = None,
) -> BinaryIO:
    """The file at `path` open for reading (`regular`, of `whose` making, below `top`), refused too for a link
    unless it may `follow` one. A name of `whose` making is read only as a file of that name alone: one with
    another name too refuses (`linked`), so no read goes through a hard link a lane planted there either
    (#225)."""
    descriptor = regular(path, os.O_RDONLY | (0 if follow else os.O_NOFOLLOW), whose=whose, top=top)
    if whose and os.fstat(descriptor).st_nlink != 1:
        os.close(descriptor)
        raise linked(path, "data" if whose == "steward" else "owner")
    return os.fdopen(descriptor, "rb")


def contents(
    path: Path,
    *,
    follow: bool = False,
    whose: Literal["steward", "owner"] | None = None,
    top: Path | None = None,
) -> bytes:
    """The bytes of the file at `path` (`opened`), refused (OSError) too when it holds over MAX_FILE."""
    with opened(path, follow=follow, whose=whose, top=top) as file:
        content = file.read(MAX_FILE + 1)
    if len(content) > MAX_FILE:
        raise OSError(errno.EFBIG, f"over {MAX_FILE} bytes", str(path))
    return content


def replace(path: Path, text: str | bytes, *, top: Path, aside: Path | None = None) -> None:
    """Make `text`, as UTF-8 or its bytes, the whole of the file at `path` (`write_and_rename`), by a staging
    file beside it, or in the directory `aside` on its filesystem, in its directory as reached from `top`
    (`beneath`), made first. No lane can predict the staging file's name, so no FIFO or link a lane plants
    beside `path` stops the write (#208)."""
    content = text.encode() if isinstance(text, str) else text
    directory = beneath(top, path.parent, make=True)
    staging = f".{path.name}.{os.urandom(8).hex()}"
    try:
        staged = beneath(aside.parent, aside) if aside else os.dup(directory)
        try:
            with named((aside or path.parent) / staging, path):
                write_and_rename(content, staging, path.name, src_dir_fd=staged, dst_dir_fd=directory)
        finally:
            os.close(staged)
    finally:
        os.close(directory)


def write_and_rename(
    content: bytes,
    staging: str | Path,
    path: str | Path,
    *,
    src_dir_fd: int | None = None,
    dst_dir_fd: int | None = None,
    mode: int | None = None,
) -> None:
    """Write `content` to `staging`, a new file (O_EXCL, O_NOFOLLOW), and rename it to `path`, each relative
    to its directory's descriptor as `os.replace` takes them. A file others read has a `mode`: it gets that,
    and is on the disk before it is renamed; any other is steward's user's alone. An interrupt reaches the
    caller as itself, never as the OSError of a clean-up, and leaves no staging file (#848)."""
    left = memoryview(content)
    try:
        descriptor = os.open(
            staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=src_dir_fd
        )
        # Unbuffered, as a buffer's flush at the close may fail in place of an interrupt
        with os.fdopen(descriptor, "wb", buffering=0) as file:
            while left:
                left = left[file.write(left) :]
            if mode is not None:
                os.fchmod(file.fileno(), mode)
                os.fsync(file.fileno())
        os.replace(staging, path, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
    except BaseException:
        # No `suppress`: a Ctrl-C in its own code would skip the unlink
        try:  # noqa: SIM105
            os.unlink(staging, dir_fd=src_dir_fd)
        except OSError:  # gone, as after the rename, or the lesser error
            pass
        raise
