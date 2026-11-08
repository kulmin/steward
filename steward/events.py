"""The event log (DESIGN §3): append-only JSONL at `state/log/<host-id>/<YYYY-MM-DD>.jsonl`, the truth.

Only the host named by a directory ever writes it, so Syncthing never sees two writers. Processes on one host
append under `flock` on the host's directory. Readers take complete lines only: a last line without a
newline is a write still in progress, or the fragment of a writer that died, which the next appender ends.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import os
import re
import secrets
import socket
import stat
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import BinaryIO, Literal

from steward import blobs, clock, scrub
from steward.clock import Hlc
from steward.project import registry_path

VERSION = 1
MAX_LINE = 4096  # bytes, newline included
MAX_EPOCH = 2**63 - 1  # the highest lease epoch an event carries, as SQLite stores it
LOG_FILE = re.compile(r"\d{4}-\d{2}-\d{2}\.jsonl")
HOST_ID = re.compile(r"[a-z0-9][a-z0-9-]*")
KIND = re.compile(r"[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)*")
CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
# An id a log line holds, which a lane may forge (#289): an event's own or one an event names (an Orca
# message, an expectation, a delivery, a pin). Every one steward makes (a ULID, alone or after `exp_`, `d_` or
# `pin_`) and Orca's message ids (`msg_` and 12 hex digits) have this shape; the bound keeps BATCH of them
# and an error cut to ERROR_BYTES within one line (`plain.unstarted`), so none moves to a blob.
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,30}")
CHUNK = 8192
# bytes: the longest line a reader takes from a day file (`complete_lines`, `_last_hlc`); a longer one is
# malformed, and its blocks are dropped as they are read. Far above any line steward writes, which `_fit`
# keeps to MAX_LINE, so a host with a raised MAX_LINE still reads; small enough that holding one costs
# nothing.
MAX_READ = 2**20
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
# What a look answers for a path that reaches no file or directory of steward's: none there, a name below a
# file, or a link loop or chain past the kernel's 40, as no lookup reaches through one (#222). Each is a
# definite answer, and one a lane can make (of its own worktree, in `local/`), so a reader takes it as nothing
# there and no lane stops a coordinator's command with it; any other failure (EACCES, EIO) refuses, as a file
# may be there that steward cannot look at (#421).
UNREACHED = (errno.ENOENT, errno.ENOTDIR, errno.ELOOP)


class EventError(Exception):
    """An event cannot be written: a bad kind or host id, or a line too long even with its fields in blobs."""


class Linked(OSError):
    """A regular file with another name too where steward makes its own or reads the owner's (`linked`)."""


def log_dir(root: Path) -> Path:
    return root / "state" / "log"


def local_dir(root: Path) -> Path:
    """`<root>/local`, machine-local: the top each walk to a file of steward's there starts from (`beneath`),
    as the owner may link it elsewhere (DESIGN)."""
    return root / "local"


def host_id(root: Path, environ: Mapping[str, str], *, create: bool) -> str:
    """This host's id, the name of its log directory, in `<root>/local/host-id` (DESIGN §3). Where that is
    missing, an owner-side command (`create`) makes it, with the id the host had beside the registry, which
    it leaves there for the other roots, else a new `<hostname>-<8 hex>`; a lane makes nothing, reads that
    old id, and refuses without one. Of two first runs racing, the loser reads the winner's id (`_created`).
    Each read decides alone, whatever another command does with the file's names before or after it."""
    local = local_dir(root)
    path, old = local / "host-id", registry_path(environ).with_name("host-id")
    while True:
        try:
            text = first_line(path, top=local)
        except FileNotFoundError:
            try:
                text, path = first_line(old), old
            except FileNotFoundError:
                if not create:
                    raise EventError(
                        f"{path} is missing, and a lane never makes it: the coordinator's `steward doctor`"
                        " at the project root does"
                    ) from None
                name = socket.gethostname().partition(".")[0].lower()
                text = f"{re.sub(r'[^a-z0-9]+', '-', name).strip('-') or 'host'}-{secrets.token_hex(4)}"
            if create and HOST_ID.fullmatch(text) and not _created(local, text):
                path = local / "host-id"
                continue  # another command made it first
        break
    if not HOST_ID.fullmatch(text):
        raise EventError(f"{path}: not a host id: {text!r}")
    return text


def first_line(path: Path, *, top: Path | None = None) -> str:
    """The first line of a host-id file (`regular`, below `top`), whatever its link count: `_created` syncs
    the id to its file before the file takes this name, so every name of it reads the id whole. A lane that
    could give it another name could read what that name holds itself, and write any file here (#336)."""
    descriptor = regular(path, os.O_RDONLY, whose="steward", top=top)
    with os.fdopen(descriptor, "rb") as file:  # every append reads it, so not `contents`
        return file.read(MAX_LINE).decode(errors="replace").strip()  # not UTF-8: no host id


def _created(local: Path, text: str) -> bool:
    """Whether `local/host-id` was made here, holding `text`: false when another command made it first, or
    when the owner removed this staging name before its link; the caller reads again either way. `text` is
    written and synced to a new name first, then linked in, as a link never replaces a name, so no reader
    finds the file empty or partial, and a create that fails before the link leaves no host-id (#392). One
    cut off before its unlink leaves that name, which nothing reads and the owner may remove at any time."""
    path, staging = local / "host-id", local / f".host-id.{secrets.token_hex(8)}"
    descriptor = regular(staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL, whose="steward", top=local)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            file.write(f"{text}\n")
            file.flush()
            os.fsync(file.fileno())
        os.link(staging, path)
    except (FileExistsError, FileNotFoundError):
        return False
    finally:
        staging.unlink(missing_ok=True)
    return True


def ulid(moment_ms: int) -> str:
    """A ULID: 48 bits of milliseconds and 80 random bits, in Crockford base 32."""
    value = (moment_ms << 80) | int.from_bytes(os.urandom(10), "big")
    return "".join(CROCKFORD[(value >> shift) & 31] for shift in range(125, -1, -5))


def append(
    root: Path,
    kind: str,
    *,
    actor: str,
    subject: str = "",
    data: dict | None = None,
    environ: Mapping[str, str],
    inline: tuple[str, ...] = (),
    contents: tuple[bytes, ...] = (),
    epoch: int | None = None,
    after: Hlc | None = None,
    at: Hlc | None = None,
    before: Callable[[dict], None] | None = None,
    reserve: int | None = None,
) -> dict:
    """Append one event to this host's log and return it as written, with the lease epoch current on this
    host: the highest the logs here hold (`latest`), or `epoch`, a lease event's own, which the cache fences
    an event under an older one by (DESIGN §6.2). Its clock is above every one in the logs and `after`, a
    clock the caller saw elsewhere (the lease commit before a lease event's), unless it takes `at` as its own:
    a lease change's that origin holds already, whose commit records its clock (`lease.current`), so it sorts
    where its push would have written it, written into the host's newest day file (its clock's, when newer),
    so `latest` reads its epoch. `before` is called with the event as it will be written, under the
    lock, once every check has passed and before anything is written: one that raises writes nothing (a lease
    change's, which checks it is not logged yet). With `reserve`, a lease change's before its push, the event
    passes every check and takes its clock, but is not written: in its place, a `log.reserved` event at that
    clock is, at the epoch the logs hold or `reserve`, the one of the lease on origin the change follows, when
    higher. So every later event of this host's is above the change once it is logged at that clock (`at`),
    whether its push is in flight or its process died, and the floor sorts after the lease it follows and
    before the change after it, whose clock is above it: so neither fences it. A read that finds another
    host's lease on origin above the epoch here takes the same floor, at that lease's epoch and after its
    commit's clock (`lease._seen`), so this host's later events are under it. The lock is held for local
    work alone, never across a network call, so a writer bound by a deadline (the secret agent's) waits on
    it only that long.

    Refuses (SecretError) when any field holds a secret-shaped string, and (EventError) when one holds NaN or
    an infinity, before anything is written. Fields of `data` that would take the line past MAX_LINE move to
    blobs, largest first, as `blob:<sha>` of a text's text or any other value's JSON, except the `inline`
    ones, which readers use as they are: so no field's size, from any source, stalls a write. `contents` are
    the blobs the caller's own fields name (`blobs.ref`), stored as moved fields are, just before the line.
    An actor of an owner-side command makes the host id where it is missing; a lane's never does.
    """
    if not KIND.fullmatch(kind):
        raise EventError(f"not an event kind: {kind!r}")
    host = host_id(root, environ, create=not actor.startswith("lane:"))
    wall = clock.now(environ)
    event = {
        "v": VERSION,
        "id": ulid(clock.millis(wall)),
        "ts": clock.iso(wall),
        "hlc": str(Hlc(0, 0)),  # the real value has the same width; it is set under the lock
        "host": host,
        "epoch": MAX_EPOCH,  # as wide as any: the real value is set under the lock
        "actor": actor,
        "kind": kind,
        "subject": subject,
        "data": dict(data or {}),
    }
    scrub.check("\n".join(strings(event)))
    moved = _fit(event, inline)

    directory = log_dir(root) / host
    lock = beneath(root, directory, make=True)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        physical = clock.millis(clock.now(environ))  # read under the lock: waiting for it took time
        hlc, known = latest(root)
        event["epoch"] = known if epoch is None else epoch
        own = _newest(directory)
        end = _tail(root, own) if own is not None else None
        # Every clock and every file first, so a clock that cannot advance or a file that cannot be written
        # refuses before any write changes anything.
        hlc = max(filter(None, (hlc, after)), default=None)
        clocks = [hlc.tick(physical) if hlc else Hlc(physical, 0)]
        if end is not None:
            clocks.append(clocks[0].tick(physical))
        files = [directory / f"{hlc.date()}.jsonl" for hlc in clocks]
        if at is not None:  # into the newest file, so `latest` reads its epoch, or its clock's when newer
            clocks[-1], files[-1] = at, max(filter(None, (own, directory / f"{at.date()}.jsonl")))
        descriptors = {}
        try:
            for file in {*files, *([own] if end is not None else [])}:
                # Refused for a link or anything else `_days` skips, so no line lands where none is read, and
                # for a file with another name, so none lands under that name too (`own_file`)
                descriptors[file] = own_file(file, "data", top=root)
            pending, writes = [], []
            if end is not None:
                name = f"{own.parent.name}/{own.name}"
                # At the highest epoch known here, never a reconciled lease change's older one: so the host's
                # newest file, which `latest` reads, never says an epoch below one its log already wrote
                pending.append(
                    {
                        **event,
                        "epoch": max(known, event["epoch"]),
                        "id": ulid(clock.millis(wall)),
                        "kind": "log.fragment",
                        "subject": f"log:{name}",
                        "data": {"file": name, "end": end},
                    }
                )
                writes.append((descriptors[own], b"\n"))
            pending.append(event)
            for entry, hlc in zip(pending, clocks, strict=True):
                entry["hlc"] = str(hlc)
            if reserve is not None:
                floor = {"epoch": max(known, reserve), "id": ulid(clock.millis(wall)), "kind": "log.reserved"}
                pending[-1] = {**event, **floor, "data": {}}
            writes += [
                (descriptors[file], _encode(entry)) for file, entry in zip(files, pending, strict=True)
            ]
            if before is not None:
                before(event)
            # After every clock and file check, so no refusal leaves a blob that nothing names (#379)
            for content in contents:
                blobs.put(root, content)
            for key, text in moved.items():
                try:
                    blobs.put(root, text)
                except blobs.BlobError as error:  # a lane can write state/: refused like any field
                    raise EventError(f"the {kind} event's {key} cannot move to a blob: {error}") from None
            # Appends alone, none undone: a write that fails, by any exception, leaves at most a line
            # without its newline, a fragment the next append ends in place in turn. So no file shrinks
            # below what a reader has passed, and no fragment goes to a blob no line may come to name (#213).
            for descriptor, data in writes:
                _write(descriptor, data)
        finally:
            for descriptor in descriptors.values():
                os.close(descriptor)
    finally:
        os.close(lock)
    return event


def strings(value: object) -> Iterator[str]:
    """Every key and string in `value`, raw, for the scrubber. The JSON text would hide a token: a newline
    there is `\\n`, and its letter right before the token defeats the patterns' left guard. Joining the
    strings with newlines is safe, since no pattern matches across a newline or is guarded against one."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield str(key)
            yield from strings(item)
    elif isinstance(value, list | tuple):
        for item in value:
            yield from strings(item)


def parsed(text: str | bytes | None) -> object:
    """The JSON value `text` holds, or None when it holds none steward reads: no text, bytes that are not
    UTF-8 (for which `json.loads` would guess an encoding and pass surrogates), not JSON, or nested deeper
    than the decoder reads (a RecursionError, which is no ValueError). For all text from outside."""
    try:
        return json.loads(text.decode() if isinstance(text, bytes) else text)
    except (TypeError, ValueError, RecursionError):
        return None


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
    """Whether `one` and `other` name one file, by its identity (`_identity`), never by their text: a
    filesystem that folds case opens one directory under names that differ in case, a casefold ext4's getcwd
    names it in the case its first lookup used, which a later lookup may change, and macOS's APFS opens a
    name given in NFC for one stored in NFD; git and Orca each name it as they found it (#228)."""
    return _identity(one) == _identity(other)


def names(row: Path | str, path: Path | str) -> bool:
    """Whether `row`, a path of a list that holds other projects' paths too (Orca's repos and worktrees, the
    registry's roots, so the places of theirs `dispatch.lane_written` checks), names `path`, this project's
    (`same`). A row steward cannot stat (a directory on its way at mode 000, a dead mount) does not: no
    process of the owner's reaches a file by that name, and a lane makes one with what it writes (its tree's
    `gitdir` file rewritten to a path below a directory it closes, which git and so Orca then list; a link at
    a grant's name in that tree's git directory), so it never stops this project's command (#421). `path`'s
    own stat failing refuses, as `same`'s."""
    key = _identity(path)
    try:
        return _identity(row) == key
    except OSError:
        return False


def within(path: Path | str, top: Path | str) -> bool:
    """Whether `path` is `top` or below it, by identity (`same`), past every link on the way to `path`."""
    at, key = Path(real(path)), _identity(top)
    return any(_identity(up) == key for up in (at, *at.parents))


def exists(path: Path | str, *, follow: bool = True) -> os.stat_result | None:
    """The stat of the file `path` leads to (with `follow` false, of the name itself, as `os.lstat`), where
    `os.path.exists` (`os.path.lexists`) tells there is one, but None only where a stat reaches no file
    (UNREACHED), or the path holds a NUL, as no file's does: any other error raises, naming the path and its
    cause, never read as nothing there (#421). Every look of doctor's at whether a file is there takes this
    one, never pathlib's predicates, which Python 3.11 lets raise and 3.14 reads as nothing there."""
    try:
        return os.stat(path, follow_symlinks=follow)
    except ValueError:
        return None
    except OSError as error:
        if error.errno not in UNREACHED:
            raise
        return None


def _identity(path: Path | str) -> tuple[tuple[int, int], tuple[str, ...]]:
    """The device and inode of the deepest of `path`'s real path (`real`) and its parents that steward can
    stat, and the names below it, as text: a path compared before it is made or after it is gone is the same
    as another only where the names that do not exist yet, or no longer do, are the same text below one
    directory. So it never equals a path that exists. A path that resolves now is its file's own, as the
    kernel follows its links at this call, with no names below: what its real path's stat gives, without the
    walk of every name `realpath` makes in Python, which every `planted` check runs (#416). Only a stat that
    reaches no file (UNREACHED) passes to the parent; any other refuses."""
    try:
        stat = os.stat(path)
        return (stat.st_dev, stat.st_ino), ()
    except OSError as error:
        if error.errno not in UNREACHED:
            raise
    at = Path(real(path))
    for up in (at, *at.parents):
        try:
            stat = os.stat(up)
        except OSError as error:
            if error.errno not in UNREACHED:
                raise
            continue
        return (stat.st_dev, stat.st_ino), at.parts[len(up.parts) :]
    return (0, 0), at.parts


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
    first when `flags` create the file."""
    parent = beneath(top, path.parent, make=bool(flags & os.O_CREAT)) if top else None
    name = path.name if top else path
    try:
        with named(path):
            descriptor = os.open(
                name, flags | os.O_NONBLOCK | (os.O_NOFOLLOW if whose else 0), mode, dir_fd=parent
            )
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
    from steward.dispatch import Marked, Planted, Written  # which imports this module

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
    - data, a day file of the event log or a lane's log, or a file of steward's it reads (`_opened`), the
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


def _opened(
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
    """The bytes of the file at `path` (`_opened`), refused (OSError) too when it holds over MAX_FILE."""
    with _opened(path, follow=follow, whose=whose, top=top) as file:
        content = file.read(MAX_FILE + 1)
    if len(content) > MAX_FILE:
        raise OSError(errno.EFBIG, f"over {MAX_FILE} bytes", str(path))
    return content


def stored(path: Path, shape: object, *, top: Path) -> object:
    """What a file steward writes under `local/` holds, or None when it holds nothing steward can use: no
    file of steward's is there (UNREACHED; a link or another file in place of a directory on the way,
    `planted`; anything but a regular file at its name; one past MAX_FILE), it holds no JSON (`parsed`), or a
    value not of `shape` (`fits`). A hand or a lane may write there, so a value reaches SQLite, a log line or
    argv only once it fits. A read that fails for any other cause (`contents`, below `top`: EACCES, EIO)
    refuses, naming the path, as the file may hold what its caller looks for (#421)."""
    try:
        found = parsed(contents(path, top=top))
    except OSError as error:
        if error.errno not in (*UNREACHED, None, errno.EFBIG):  # `planted` names no errno
            try:
                ours = stat.S_ISREG(os.lstat(path).st_mode)
            except OSError:  # the read's own error stands
                ours = True
            if ours:
                raise
        return None
    return found if fits(found, shape) else None


def replace(path: Path, text: str | bytes, *, top: Path) -> None:
    """Make `text`, as UTF-8 or its bytes, the whole of the file at `path`, by a staging file beside it and a
    rename, both in its directory as reached from `top` (`beneath`), made first. The staging file is new, at a
    name no lane can predict (O_EXCL, O_NOFOLLOW), so no FIFO or link a lane plants beside `path` hangs the
    write or sends it elsewhere (#208)."""
    directory = beneath(top, path.parent, make=True)
    staging = f".{path.name}.{secrets.token_hex(8)}"
    try:
        with named(path.with_name(staging), path):
            descriptor = os.open(
                staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory
            )
            try:
                with os.fdopen(descriptor, "wb") as file:
                    file.write(text.encode() if isinstance(text, str) else text)
                os.replace(staging, path.name, src_dir_fd=directory, dst_dir_fd=directory)
            except BaseException:
                os.unlink(staging, dir_fd=directory)
                raise
    finally:
        os.close(directory)


# A shape (`fits`): an item of an argv, a str as `Path` is that may also hold a NUL: project.toml can escape
# one into an agent's argument, and `plain.spawn` refuses it before `Popen` meets it.
ARGUMENT = object()


def fits(value: object, shape: object) -> bool:
    """Whether `value` is of `shape`: a type, exactly (a bool is no int), that SQLite can store (`bindable`);
    a range, an int in it; `Path`, a str for a path, which `os.fsencode` takes, so also one that is not UTF-8
    as steward keeps it (surrogate escapes), and which holds no NUL, as no path a writer gives does; ARGUMENT,
    such a str that may hold a NUL; a set of shapes, each of which it is; a dict of the shapes of the keys an
    object may hold, each also None; a list of one shape, every item's; or a tuple of the shapes of a list of
    that length. Any other str may hold a NUL, as an id from the cache or Orca may: a sink that cannot take
    one refuses it there (`orca.call`)."""
    if isinstance(shape, dict):
        return isinstance(value, dict) and all(
            value.get(key) is None or fits(value[key], each) for key, each in shape.items()
        )
    if isinstance(shape, set):
        return all(fits(value, each) for each in shape)
    if isinstance(shape, list):
        return isinstance(value, list) and all(fits(item, shape[0]) for item in value)
    if isinstance(shape, tuple):
        return isinstance(value, list) and len(value) == len(shape) and all(map(fits, value, shape))
    if isinstance(shape, range):
        return type(value) is int and value in shape
    if shape is Path or shape is ARGUMENT:
        if type(value) is not str or (shape is Path and "\0" in value):  # every path call refuses a NUL
            return False
        try:
            os.fsencode(value)
        except UnicodeEncodeError:  # a surrogate that escapes no byte
            return False
        return True
    return type(value) is shape and bindable(value)


def bindable(value: object) -> bool:
    """Whether SQLite can store `value`: not an object or array, an int past 64 bits or a lone surrogate."""
    if isinstance(value, int):
        return -(2**63) <= value < 2**63
    if isinstance(value, str):
        try:
            value.encode()
        except UnicodeEncodeError:
            return False
        return True
    return value is None or isinstance(value, float)


def _encode(event: dict) -> bytes:
    try:
        text = json.dumps(event, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    except ValueError as error:  # NaN or an infinity, which JSON has no form for
        raise EventError(f"the {event['kind']} event cannot be written as JSON: {error}") from None
    return text.encode() + b"\n"


def _fit(event: dict, inline: tuple[str, ...]) -> dict[str, bytes]:
    """Moves `event`'s largest fields to blob references until its line fits, and returns each moved field's
    blob, which `append` stores."""
    data = event["data"]
    size = len(_encode(event))  # first: NaN or an infinity refuses before any blob is written
    texts = {
        key: value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        for key, value in data.items()
        if key not in inline
    }
    moved = {}
    for key in sorted(texts, key=lambda k: -len(texts[k])):
        if size <= MAX_LINE:
            break
        moved[key] = texts[key].encode()
        data[key] = blobs.ref(moved[key])  # not yet written
        size = len(_encode(event))
    if size > MAX_LINE:  # before any blob is written, so a refused event leaves none behind (#378)
        raise EventError(
            f"the {event['kind']} event is {size} bytes, over {MAX_LINE} even with its fields in blobs"
        )
    return moved


def _write(descriptor: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(descriptor, view) :]


def _tail(root: Path, path: Path) -> int | None:
    """Where the file's unterminated last line ends, whose writer died, since the host's lock is held, or None
    when the file ends in a newline. Only the last byte is read, so no line's length slows an append; the
    line is ended in place, never cut (`append`)."""
    with _opened(path, top=root) as file:
        end = file.seek(-1, os.SEEK_END) + 1
        return None if file.read(1) == b"\n" else end


def _newest(directory: Path) -> Path | None:
    """The host's newest day file that holds anything: an empty one, as a refused append may leave, is passed,
    so it hides no fragment in the file before it."""
    for name in reversed(_days(directory)):
        if (directory / name).lstat().st_size:
            return directory / name
    return None


def latest(root: Path) -> tuple[Hlc | None, int]:
    """The highest clock and the highest lease epoch in the logs of every host. Each host's clock and epoch
    only rise and its day files follow its clock, but for a lease change logged at its commit's clock (`at`),
    which goes into the newest one: so the highest are on the last whole lines of the host's newest file that
    has a clock (`_last_hlc`)."""
    best, epoch = None, 0
    for host in host_dirs(root):
        for name in reversed(_days(host)):
            found = _last_hlc(root, host / name)
            if found is not None:
                best = max(best, found[0]) if best else found[0]
                epoch = max(epoch, found[1])
                break
    return best, epoch


def _last_hlc(root: Path, path: Path) -> tuple[Hlc, int] | None:
    """The highest clock and epoch (0 for none steward writes) of the file's last whole line that has a
    clock and of the lease events after it, within its last 2 * MAX_READ bytes, which hold a whole line of
    any length a reader takes: so no file's size, sparse or not, slows an append. Only a lease event comes
    after a higher clock, logged at its commit's own (`at`)."""
    with _opened(path, top=root) as file:
        size = file.seek(0, os.SEEK_END)
        start = file.seek(max(0, size - 2 * MAX_READ))
        lines = file.read(size - start).split(b"\n")
    # The first piece, cut, is no line. The last follows the last newline, and counts once it is whole: a
    # dead writer's event that lacks only its newline is ended in place (`append`), and so read.
    best = None
    for line in reversed(lines[1 if start else 0 :]):
        event = parsed(line)
        found = Hlc.parse(event.get("hlc")) if isinstance(event, dict) else None
        if found is not None:
            epoch = event.get("epoch")
            epoch = epoch if type(epoch) is int and 0 <= epoch <= MAX_EPOCH else 0
            best = (max(best[0], found), max(best[1], epoch)) if best else (found, epoch)
            if not str(event.get("kind")).startswith("lease."):
                break
    return best


def host_dirs(root: Path) -> list[Path]:
    """Every host's log directory: directories alone, never a link a hand or a lane made there (`_days`); none
    when the log has no directory. Its way is walked as an append walks it (`beneath`), so a link or another
    file in place of `state` or `state/log` refuses as there (`planted`), never followed to what it names, and
    a directory steward cannot list refuses (`_unlisted`, #421)."""
    directory = log_dir(root)
    try:
        descriptor = beneath(root, directory)
    except FileNotFoundError:
        return []
    except OSError as error:
        raise _unlisted(error, directory.parent) from None
    try:
        with os.scandir(descriptor) as entries:
            return sorted(
                directory / entry.name
                for entry in entries
                if entry.is_dir(follow_symlinks=False) and not entry.name.startswith(".")
            )
    finally:
        os.close(descriptor)


def _days(host: Path) -> list[str]:
    """The names of a host directory's day files, oldest first: regular files alone, as `_opened` reads, never
    a link, a FIFO or a device a hand or a lane made there."""
    try:
        entries = os.scandir(host)
    except OSError as error:
        raise _unlisted(error, host.parent.parent) from None
    with entries:
        return sorted(
            entry.name
            for entry in entries
            if LOG_FILE.fullmatch(entry.name) and entry.is_file(follow_symlinks=False)
        )


def _unlisted(error: OSError, state: Path) -> OSError:
    """How a listing of the log's directory or a host's, below `state`, refuses for `error`. For EACCES, a bit
    a lane took off what it writes there: steward's cause, then the owner's bits back on `state` and all in it
    (`Denied`), which a recursive chmod gives past every link a lane put in it, never through one, and only
    then the directory, whose name a lane may have chosen, behind its marker (`Marked`, #421). Any other
    cause (EMFILE, EIO, macOS privacy's EPERM, a link `planted`) as it is: no bit of the owner's clears it."""
    if error.errno != errno.EACCES:
        return error
    from steward.dispatch import Denied, Unlisted  # which imports this module

    cause = f"steward cannot list a directory of the event log ({error.strerror})"
    return Unlisted(*Denied((cause,), str(state), "The directory", error.filename))


def log_files(root: Path) -> list[Path]:
    """Every day file of every host, in a stable order."""
    return [host / name for host in host_dirs(root) for name in _days(host)]


def complete_lines(
    root: Path, path: Path, offset: int, *, last: bool = False
) -> Iterator[tuple[bytes | None, int]]:
    """Each complete line from byte `offset` on, with the offset just past it: read in blocks, and None for a
    line past MAX_READ, which no writer of steward's makes, passing its holes unread. A last line without a
    newline is withheld (a write in progress), unless it is past MAX_READ already: then it is one such None
    ending at the end of the file, since no writer of steward's completes it, and its host's next append ends
    it there (`append`), so a reader resumes on a line boundary; with `last`, it is yielded too, as an event
    there that lacks only its newline is whole (`_last_hlc`). Read to the end: the cache projects in clock
    order, so a bounded read would leave lines another host's later ones pass."""
    # Unbuffered, so the file's position is the descriptor's, which the skip below moves.
    with os.fdopen(regular(path, os.O_RDONLY | os.O_NOFOLLOW, top=root), "rb", buffering=0) as file:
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
