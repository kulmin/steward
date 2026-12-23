"""Reading the event log (DESIGN §3): every host's day files (`host_dirs`, `log_files`), each complete
line in them (`complete_lines`), the lines the cache takes (`accepted`, by each kind's `SHAPES`), and the
highest clock and lease epoch they hold (`latest`), which every append starts from (`events.append`)."""

from __future__ import annotations

import errno
import os
import re
from collections.abc import Iterator, Mapping
from pathlib import Path

from steward import clock, safefiles, shapes
from steward.clock import Hlc

MAX_EPOCH = 2**63 - 1  # the highest lease epoch an event carries, as SQLite stores it
# ASCII digits alone, as in `clock.HLC_PATTERN`: another script's name sorts after every day's, as newest
LOG_FILE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\.jsonl")
# An id a log line holds, which a lane may forge (#289): an event's own or one an event names (an Orca
# message, an expectation, a delivery, a pin). Every one steward makes (a ULID, alone or after `exp_`, `d_` or
# `pin_`) and Orca's message ids (`msg_` and 12 hex digits) have this shape; the bound keeps BATCH of them
# and an error cut to ERROR_BYTES within one line (`plainsupervise.unstarted`), so none moves to a blob.
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,30}")
CHUNK = 8192
# bytes: the longest line a reader takes from a day file (`complete_lines`, `_last_hlc`); a longer one is
# malformed, and its blocks are dropped as they are read. Far above any line steward writes, which
# `events._fit` keeps to MAX_LINE, so a host with a raised MAX_LINE still reads; small enough that holding one
# costs nothing.
MAX_READ = 2**20


def log_dir(root: Path) -> Path:
    return root / "state" / "log"


def accepted(line: bytes | None, physical: int) -> dict | None:
    """The event a log line holds, or None when it is invalid: no JSON object; an id, clock, host, kind, actor
    or subject that is no text; an id of a shape steward never makes (`ID`); no clock, or one more than
    clock.AHEAD past `physical`, this host's wall clock in milliseconds; or data its kind's readers cannot
    take (`SHAPES`). The cache takes only these, and the clock counts only these (`latest`), so no line a lane
    writes stops a reader or every write (#452)."""
    event = shapes.parsed(line)
    if not isinstance(event, dict) or not all(
        isinstance(event.get(key), str) for key in ("id", "hlc", "host", "kind", "actor", "subject")
    ):
        return None
    hlc = Hlc.parse(event["hlc"])
    if hlc is None or hlc.wall > physical + clock.AHEAD:
        return None
    shape = SHAPES.get(event["kind"])
    valid = ID.fullmatch(event["id"]) and (shape is None or shapes.fits(event.get("data"), shape))
    return event if valid else None


# Each kind's data fields that a reader uses as it finds them (`shapes.fits`), from a cache row or a
# projection's event, rather than as text alone (`lanes.as_text`, `log`): a line whose data has another shape
# is invalid (`accepted`). A kind not here, a newer steward's too, may hold any data.
SHAPES = {
    "lane.started": {"backend": str, "agent": str},  # names of a newer steward's too, so text alone
    "lane.supervisor": {"pid": int, "pid_start": str, "tmux": str},
    "lane.session": {"session": str},
    "lane.dispatched": dict.fromkeys(("task", "dispatch", "run", "terminal"), str),  # Orca's argv
    "lane.resumed": {"delivered": [str]},
    "lane.exited": {"delivered": [str]},
    "lane.read": {"ids": [str]},
    "lane.unpushed": {"head": str},
    "lane.saved": {"saved": str, "text": str},
    "lane.undelivered": {"messages": [str]},
    "github.head": {"head": str},
    "github.review": {"review": str},
    "github.issue": {"repo": str, "issue": int},
    "github.issues": {"repo": str, "since": str, "held": [int], "cursor": str},
    "run.started": {"run": str, "backend": str},
    "run.ended": {"run": str, "host": str, "epoch": int},
}


def line_number(root: Path, path: Path, offset: int) -> int:
    """The number of the line of the day file `path` that starts at byte `offset`."""
    return 1 + sum(end <= offset for _, end in complete_lines(root, path, 0))


def latest(
    root: Path, environ: Mapping[str, str], *, bounded: bool = True
) -> tuple[Hlc | None, int, tuple[Path, int] | None]:
    """The highest clock and the highest lease epoch in the logs of every host, of the lines the cache takes
    (`accepted`), or with `bounded` false of those it would take but for a clock past this host's wall clock
    (`doctor`), and the file and byte offset of the line that holds that clock. Each host's clock and epoch
    only rise and its day files follow its clock, but for a lease change logged at its commit's clock (`at`),
    which goes into the newest one: so the highest are on the last valid lines of the host's newest file that
    has one (`_last_hlc`)."""
    # No clock runs past the largest, so no line is too far ahead of it
    physical = clock.millis(clock.now(environ)) if bounded else clock.MAX_WALL
    best, epoch, where = None, 0, None
    for host in host_dirs(root):
        for name in reversed(day_names(host)):
            found = _last_hlc(root, host / name, physical)
            if found is not None:
                if best is None or found[0] > best:
                    best, where = found[0], (host / name, found[2])
                epoch = max(epoch, found[1])
                break
    return best, epoch, where


def _last_hlc(root: Path, path: Path, physical: int) -> tuple[Hlc, int, int] | None:
    """The highest clock and epoch (0 for none steward writes) of the file's last valid line (`accepted`) and
    of the lease events after it, within its last 2 * MAX_READ bytes, which hold a whole line of any length a
    reader takes: so no file's size, sparse or not, slows an append; and the byte offset of the line with that
    clock. Only a lease event comes after a higher clock, logged at its commit's own (`at`)."""
    with safefiles.opened(path, top=root) as file:
        size = file.seek(0, os.SEEK_END)
        start = file.seek(max(0, size - 2 * MAX_READ))
        lines = file.read(size - start).split(b"\n")
    # The first piece, cut, is no line. The last follows the last newline, and counts once it is whole: a
    # dead writer's event that lacks only its newline is ended in place (`events.append`), and so read.
    best, epoch, where, begin = None, 0, 0, size + 1
    for line in reversed(lines):
        begin -= len(line) + 1  # where the line starts
        event = accepted(line, physical) if begin > start or not start else None
        if event is None:
            continue
        found, own = Hlc.parse(event["hlc"]), event.get("epoch")
        epoch = max(epoch, own if type(own) is int and 0 <= own <= MAX_EPOCH else 0)
        if best is None or found > best:
            best, where = found, begin
        if not event["kind"].startswith("lease."):
            break
    return (best, epoch, where) if best else None


def host_dirs(root: Path) -> list[Path]:
    """Every host's log directory: directories alone, never a link a hand or a lane made there
    (`day_names`)."""
    directory = log_dir(root)
    if not directory.is_dir():
        return []
    with os.scandir(directory) as entries:
        return sorted(
            directory / entry.name
            for entry in entries
            if entry.is_dir(follow_symlinks=False) and not entry.name.startswith(".")
        )


def day_names(host: Path) -> list[str]:
    """The names of a host directory's day files, oldest first: regular files alone, as `safefiles.opened`
    reads, never a link, a FIFO or a device a hand or a lane made there."""
    with os.scandir(host) as entries:
        return sorted(
            entry.name
            for entry in entries
            if LOG_FILE.fullmatch(entry.name) and entry.is_file(follow_symlinks=False)
        )


def log_files(root: Path) -> list[Path]:
    """Every day file of every host, in a stable order."""
    return [host / name for host in host_dirs(root) for name in day_names(host)]


def complete_lines(
    root: Path, path: Path, offset: int, *, last: bool = False
) -> Iterator[tuple[bytes | None, int]]:
    """Each complete line from byte `offset` on, with the offset just past it: read in blocks, and None for a
    line past MAX_READ, which no writer of steward's makes, passing its holes unread. A last line without a
    newline is withheld (a write in progress), unless it is past MAX_READ already: then it is one such None
    ending at the end of the file, since no writer of steward's completes it, and its host's next append ends
    it there (`events.append`), so a reader resumes on a line boundary; with `last`, it is yielded too, as an
    event there that lacks only its newline is whole (`_last_hlc`). Read to the end: the cache projects in
    clock order, so a bounded read would leave lines another host's later ones pass."""
    # Unbuffered, so the file's position is the descriptor's, which the skip below moves.
    with os.fdopen(safefiles.regular(path, os.O_RDONLY | os.O_NOFOLLOW, top=root), "rb", buffering=0) as file:
        file.seek(offset)
        parts, length, end = [], 0, offset  # the line being read: its blocks, its length and where it starts
        while block := file.read(CHUNK):
            *ended, rest = block.split(b"\n")
            for piece in ended:
                length += len(piece)
                end += length + 1
                yield (b"".join([*parts, piece]) if length <= MAX_READ else None), end
                parts, length = [], 0
            length += len(rest)
            if length <= MAX_READ:
                parts.append(rest)
                continue
            parts.clear()
            # A line being skipped: a hole in a sparse file holds no newline.
            here = file.tell()
            try:
                there = file.seek(here, os.SEEK_DATA)
            except OSError as error:  # ENXIO: a hole to the end; else a file system that reports no holes
                there = file.seek(0, os.SEEK_END) if error.errno == errno.ENXIO else here
            length += there - here
        if length > MAX_READ:
            yield None, end + length
        elif last and length:
            yield b"".join(parts), end + length
