"""The bit check (#104): what git reads in a directory a lane writes and the owner cannot, since a lane may
take the owner's bits off what it writes (`unreadable`), in the shared store too (`unreadable_store`)."""

from __future__ import annotations

import os
from pathlib import Path

from steward import filesystem, linkcheck
from steward.refusals import Denied, Written, restorable


def unreadable(top: str, most: int | None, but: str = "") -> Denied | None:
    """What git reads in the directory `top` and the owner cannot, as a refusal's parts (`Denied`, with the
    owner's bits back on `top`), or None: `top` is one a lane writes and every git of steward's reads, a
    lane's tree or git directory (`submodules.checked_out`) or the shared store's refs, reftable or objects
    (`unreadable_store`), so a lane may take its bits off; a directory there, `top` too, not readable and
    searchable by them, or a file not readable, the first found; never the directory `but`, nor what lies in
    a directory that cannot be searched, which is named instead, so the walk (`filesystem.directories`, within
    `most` entries, unbounded when None) joins at most two paths, that and `but`. Run once `linkcheck.walked`
    found no link there, and through none; what is gone holds nothing to read, and so does what a git removes
    or renames as the walk reads it (`denied`). Never raises."""

    def denied(name: str, dir_fd: int | None, bits: int) -> bool:
        """Whether the owner lacks the permission `bits` (`os.R_OK`, `os.X_OK`) on `name` in `dir_fd`, never
        through a link. `os.access` says no of an entry that is gone too, so the entry's mode, read in one
        call, decides, or an error reading it that the owner's bits clear (`restorable`): an entry a live
        lane's git removes or renames meanwhile (a `.lock`, a `tmp_obj_`) is gone, never unreadable, and one
        it makes in its place has the owner's bits, as git's always do; any other error is git's to say."""
        if os.access(name, bits, dir_fd=dir_fd, follow_symlinks=False):
            return False
        try:
            mode = os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mode
        except OSError as error:  # gone, or no directory any more, holds nothing to read
            return restorable(error)
        return mode >> 6 & bits != bits  # the owner's bits

    for at, fd, entries, error, lookup in filesystem.directories(top, most, linkcheck.DEEPEST):
        if lookup:  # not opened: looked up by its name in the one above it, once that can be searched
            name, parent = lookup
            closed = (
                not isinstance(error, (FileNotFoundError, NotADirectoryError))
                and (parent is None or os.access(".", os.X_OK, dir_fd=parent))
                and denied(name, parent, os.R_OK | os.X_OK)
            )
        elif fd is None:
            continue
        # through its descriptor, so one removed meanwhile is still checked by its own bits, never as gone
        elif not (closed := not os.access(".", os.R_OK | os.X_OK, dir_fd=fd)):
            for entry in entries:
                if not entry.is_dir(follow_symlinks=False) and denied(entry.name, fd, os.R_OK):
                    path = os.path.join(at(), entry.name)
                    return Denied((top, " holds a file that is not readable by you"), top, "The file", path)
        if closed and (path := at()) != but:
            cause = (top, " or a directory in it is not readable and searchable by you")
            return Denied(cause, top, "The directory", path)
    return None


def unreadable_store(source: Path, names: tuple[str, ...] = linkcheck.STORE) -> Denied | None:
    """What of the shared store's directories `names` of the source checkout `source` git reads and the
    owner cannot (`unreadable`), with the owner's bits back on that directory as its step (`Denied`), or
    None. Run by a retire and a resume, once the lane's agent is stopped and before the first git that reads
    the store, the last moment the lane can change it; by a resume before its first git too, ahead of the
    stop, once `linkcheck.planted` found no link there (#104); and by a start only once one of its gits
    failed, with the reflogs too (`linkcheck.STARTED`, #313): a lane may take its bits off what it writes
    there (`lanetree.git_dirs`), which every git of steward's then fails on. A live lane's git writes there as
    it runs, and what it removes or renames meanwhile is gone, never unreadable, while what it makes has the
    owner's bits, so only a lane's chmod refuses. Never raises."""
    try:
        common = linkcheck.real_common(source)
    # No repository steward can find, or a `.git` Python raises on (a NUL, a chain of links Python 3.11's
    # `realpath` recurses through): its git, or `linkcheck.planted`, says so.
    except (OSError, ValueError, RecursionError):
        return None
    for name in names:
        if cause := unreadable(Written(os.path.join(common, name)), linkcheck.STORE_ENTRIES):
            return cause
    return None
