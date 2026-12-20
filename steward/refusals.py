"""A refusal's one form (#311, #314): steward's own words, its cause and whole step, first, and only then the
parts a lane chose or influenced, each behind a fixed marker (`Marked`), as the text steward did not write
(`Written`); the refusal a permission bit caused, with the owner's bits back as its step (`Denied`,
`restorable`); and an error as its parts (`Parted`, `parts`), a name in them shown as a refusal shows it
(`escaped`)."""

from __future__ import annotations

import errno
import os

# What clears a refusal of a path steward cannot read or search for a permission bit, which a lane may take
# off what it writes (`lanetree.git_dirs`), said after the directory it names (`Denied`): the owner's bits
# back, which keep the lane, where removing what it names would end one a resume takes over (#104).
RESTORE = (
    " and all in it readable and writable by you, each directory searchable too (u+rw, u+rwx on a directory)"
)


class Refused(Exception):
    """`lane start` (or another lane command) refuses; the message says why, a name in it as its bytes
    (surrogate escapes), which `log.recordable` scrubs before it escapes them to print or record."""


class Written(str):
    """Text in a refusal that steward did not write: what git, Orca or any other command said, and what was
    read from a lane's tree or git directory. The one part of a refusal `log.recordable` withholds."""


class Marker(str):
    """A fixed marker in a refusal's parts (`Marked`): steward's words, behind which come only parts a lane
    chose or influenced."""


class Marked(tuple):
    """A refusal's parts in the one form every refusal that names what a lane chose or influenced takes (#311,
    #314): steward's own words, its cause and whole step, first, and only then the parts a lane chose or
    influenced (`Written`: a path, what git said, with the words that list them), each behind a fixed marker
    (`Marker`, such as `. Git said: `), so none of them can read as a step of steward's, nor a finding of
    steward's as theirs. Its parts grow only two ways: steward's words go before its first marker (`then`),
    a lane's behind a marker of their own at the end (`marked`), in whichever order they are added, so no
    word of steward's but a marker ever follows a marker. Without a marker, steward's words end it."""

    def then(self, *own: str) -> Marked:
        """The parts with `own`, steward's words, after steward's others and before the first marker; what of
        `own` follows a marker of its own (a refusal's parts that `then` adds as a step) goes last."""
        mine, marked = self.split()
        words, theirs = Marked(own).split()
        return Marked((*mine, *words, *marked, *theirs))

    def split(self) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """Steward's words, the parts before the first marker, and the rest, from that marker on."""
        cut = next((at for at, part in enumerate(self) if isinstance(part, Marker)), len(self))
        return self[:cut], self[cut:]

    def marked(self, marker: str, *parts: str) -> Marked:
        """The parts with `parts`, a lane's, last, behind the marker `. <marker>: `; without any, the same."""
        return Marked((*self, Marker(f". {marker}: "), *parts)) if parts else self


class Denied(Marked):
    """The parts of a refusal a permission bit caused (#104), in the one form every such refusal takes
    (`Marked`): steward's cause, which names no path a lane chose, and its step, the owner's bits back on a
    directory steward names (`RESTORE`), then whatever step its caller adds (`then`), and only then, behind a
    fixed marker (`The directory: `, `The file: `), the path a lane's names chose, `Written` (#310, #311).
    Without such a path, the step ends it."""

    def __new__(cls, cause: tuple[str, ...], top: str, marker: str = "", path: str = "") -> Denied:
        own = Marked((*cause, "; make ", top, RESTORE))
        return super().__new__(cls, own.marked(marker, Written(path)) if marker else own)


def restorable(error: OSError) -> bool:
    """Whether the owner's bits back clear `error`, so a refusal gives them as its step (`Denied`): EACCES
    alone, which a permission bit raises. No bit of the owner's clears any other errno: steward's own limits
    (EMFILE, ENFILE, ENOMEM), a failing disk (EIO), or EPERM, which a sandbox, a file's flags or macOS
    privacy controls raise, so each keeps the system's words, with no such step (#440)."""
    return error.errno == errno.EACCES


class Parted(Exception):
    """An error as its parts: steward's own text (its literals and the launch record's paths), and the rest,
    `Written`."""

    def __str__(self) -> str:
        return "".join(self.args)


class Refusal(Refused, Parted):
    """A refusal as its parts."""


class Planted(Parted, OSError):
    """A file steward does not use at a name it makes its own (`safefiles.planted`), as its parts: an OSError,
    as is each refusal of a file steward opens."""

    def __init__(self, *parts: str):
        super().__init__()
        self.args = parts  # set here, as OSError's own init keeps only the first two of three or more


def parts(error: Exception) -> tuple[str, ...]:
    """`error`'s message as a refusal's parts: a `Parted` error's own (a `Refusal`, an `orca.OrcaError`), also
    when another error raised from it passes on its message alone (a `ConfigError` or `ProjectError` of
    `safefiles.planted`, #225); any other's whole, as `Written`, since nothing in it marks what steward
    wrote."""
    if isinstance(error.__cause__, Parted) and str(error) == str(error.__cause__):
        error = error.__cause__
    return error.args if isinstance(error, Parted) else (Written(str(error)),)


def escaped(name: str) -> str:
    """A name read with surrogate escapes, as a refusal shows it: UTF-8 as it is, any other byte as a
    backslash escape, so a name that is not UTF-8 is never shown as one that is."""
    return os.fsencode(name).decode(errors="backslashreplace")
