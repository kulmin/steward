"""Every lock steward takes (`locked`), and whether a process holds one now (`held`). A lock or a file below
`local/` that the system refuses takes one form (`refused`): steward's cause first, then the step that clears
it, then the system's words."""

from __future__ import annotations

import contextlib
import fcntl
import os
import stat
import time
from collections.abc import Callable, Iterator
from pathlib import Path

from steward import safefiles
from steward.refusals import Denied, Marked, Refusal, Written, restorable


@contextlib.contextmanager
def locked(
    path: Path,
    *,
    top: Path,
    cause: str,
    timeout: float | None = None,
    shared: bool = False,
    until: Callable[[], bool] = lambda: False,
) -> Iterator[int]:
    """Hold an exclusive lock on `path`, below `top` (`safefiles.own_file`), or a `shared` one, and yield its
    descriptor, never 0 (`flocked`); with a `timeout`, yields 0 when another still holds it after that many
    seconds, or once `until`. Every lock steward takes is taken here, and a lock the system refuses takes the
    one form (`refused`), so every command and watcher that prints it gives steward's `cause` first; a planted
    or linked file's refusal, steward's own, stays the OSError it is."""
    try:
        descriptor = safefiles.own_file(path, "lock", top=top)
    except OSError as error:
        if error.errno is None:
            raise
        raise Refusal(*refused(cause, top, error)) from None
    with flocked(descriptor, timeout=timeout, shared=shared, until=until) as held:
        yield held


@contextlib.contextmanager
def flocked(
    descriptor: int,
    *,
    timeout: float | None = None,
    shared: bool = False,
    until: Callable[[], bool] = lambda: False,
) -> Iterator[int]:
    """`locked`, on the open file or directory `descriptor`, which it closes as the block is left."""
    try:
        if not descriptor:  # stdin is closed, so the file took its number, which would read as not held
            descriptor = os.dup(0)
            os.close(0)
        deadline = time.monotonic() + (timeout or 0)
        while True:
            try:
                mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
                fcntl.flock(descriptor, mode | (0 if timeout is None else fcntl.LOCK_NB))
                break
            except BlockingIOError:
                if time.monotonic() >= deadline or until():
                    yield 0
                    return
                time.sleep(0.02)
        yield descriptor
    finally:
        os.close(descriptor)


def refused(cause: str, top: Path, error: OSError) -> tuple[str, ...]:
    """Why a lock or a file below `top`, the root's `local/` or the registry's directory (`locked`, `held`),
    refused for `error`, in the one form (`Marked`): steward's `cause`, then, when the owner's bits back clear
    it (`restorable`), them as its step (`Denied`), and only then the system's words behind their marker.
    Any other errno, macOS privacy's EPERM too, gets no step, as no bit of the owner's clears it (#440).
    The step names `top`, or, when the system lets steward reach no `top` (one it could not make, or one in a
    directory it cannot search), the nearest directory above it that it can reach, whose bits refused, so
    the step recovers. It names that directory only when the owner owns it: one they do not (`/` for a
    config home below a missing `HOME`) no bits of theirs restore, so the step only asks them to check the
    path's permissions. Each caller passes a refusal of steward's own, which names no errno, as it is."""
    if not restorable(error):
        return Marked((cause,)).marked("The system said", Written(str(error)))
    reached = next(directory for directory in (top, *top.parents) if os.path.exists(directory))
    if os.stat(reached).st_uid != os.geteuid():
        step = "; check the permissions on the path the system names and on each directory above it"
        return Marked((cause, step)).marked("The system said", Written(str(error)))
    return Denied((cause,), str(reached)).marked("The system said", Written(str(error)))


def held(path: Path, *, top: Path, cause: str, exclusive: bool = False) -> bool:
    """Whether a process holds the lock on `path` now (`locked`), which the kernel releases however that
    process ends, a kill -9 too; probed `exclusive`ly, a lock held shared (the relay's) counts too. The probe
    only reads, so it writes nothing, even in a lane that may not write there; it holds the lock for an
    instant, so a starting watcher retries it for `watch.PROBED` seconds before it refuses. Only a regular
    file is probed: a link, a FIFO, a socket or any other file a lane planted there is held by no watcher, as
    `locked` refuses each (`safefiles.own_file`), so it reads as free, never probed through to another file's
    lock (#225), and `now`, `doctor` and the viewer finish (#206). A regular file is probed whatever other
    names it has: its lock is the same under each, and a name added after a watcher took it (a lane's `ln`,
    the owner's `cp -al`) leaves it held, so no pull runs beside it. Its directory is reached from `top`, so a
    link in place of one on the way refuses (`safefiles.beneath`). A probe the system refuses takes `locked`'s
    form (`refused`), steward's `cause` first."""
    try:
        directory = safefiles.beneath(top, path.parent)
        try:
            with safefiles.named(path):
                found = os.lstat(path.name, dir_fd=directory)
        finally:
            os.close(directory)
        if not stat.S_ISREG(found.st_mode):
            return False
        descriptor = safefiles.regular(path, os.O_RDONLY | os.O_NOFOLLOW, top=top)
    except FileNotFoundError:  # nothing ever took it
        return False
    except OSError as error:
        if error.errno is None:
            raise
        raise Refusal(*refused(cause, top, error)) from None
    try:
        fcntl.flock(descriptor, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        return False
    except BlockingIOError:
        return True
    finally:
        os.close(descriptor)
