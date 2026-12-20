"""The event log (DESIGN §3): append-only JSONL at `state/log/<host-id>/<YYYY-MM-DD>.jsonl`, the truth.

Only the host named by a directory ever writes it, so Syncthing never sees two writers. Processes on one host
append under `flock` on the host's directory. Readers take complete lines only: a last line without a
newline is a write still in progress, or the fragment of a writer that died, which the next appender ends.

Reading the log is `eventread`'s; opening a file a lane can reach, `safefiles`'s; the shape of what steward
takes from outside, `shapes`'s; and which file a path names, `samefile`'s.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path

from steward import blobs, clock, eventread, safefiles, scrub
from steward.clock import Hlc
from steward.project import registry_path

VERSION = 1
MAX_LINE = 4096  # bytes, newline included
HOST_ID = re.compile(r"[a-z0-9][a-z0-9-]*")
KIND = re.compile(r"[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)*")
CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


class EventError(Exception):
    """An event cannot be written: a bad kind or host id, or a line too long even with its fields in blobs."""


def host_id(root: Path, environ: Mapping[str, str], *, create: bool) -> str:
    """This host's id, the name of its log directory, in `<root>/local/host-id` (DESIGN §3). Where that is
    missing, an owner-side command (`create`) makes it, with the id the host had beside the registry, which
    it leaves there for the other roots, else a new `<hostname>-<8 hex>`; a lane makes nothing, reads that
    old id, and refuses without one. Of two first runs racing, the loser reads the winner's id (`_created`).
    Each read decides alone, whatever another command does with the file's names before or after it."""
    local = safefiles.local_dir(root)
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
                name = os.uname().nodename.partition(".")[0].lower()
                text = f"{re.sub(r'[^a-z0-9]+', '-', name).strip('-') or 'host'}-{os.urandom(4).hex()}"
            if create and HOST_ID.fullmatch(text) and not _created(local, text):
                path = local / "host-id"
                continue  # another command made it first
        break
    if not HOST_ID.fullmatch(text):
        raise EventError(f"{path}: not a host id: {text!r}")
    return text


def first_line(path: Path, *, top: Path | None = None) -> str:
    """The first line of a host-id file (`safefiles.regular`, below `top`), whatever its link count:
    `_created` syncs the id to its file before the file takes this name, so every name of it reads the id
    whole. A lane that could give it another name could read what that name holds itself, and write any file
    here (#336)."""
    descriptor = safefiles.regular(path, os.O_RDONLY, whose="steward", top=top)
    with os.fdopen(descriptor, "rb") as file:  # every append reads it, so not `safefiles.contents`
        return file.read(MAX_LINE).decode(errors="replace").strip()  # not UTF-8: no host id


def _created(local: Path, text: str) -> bool:
    """Whether `local/host-id` was made here, holding `text`: false when another command made it first, or
    when the owner removed this staging name before its link; the caller reads again either way. `text` is
    written and synced to a new name first, then linked in, as a link never replaces a name, so no reader
    finds the file empty or partial, and a create that fails before the link leaves no host-id (#392). One
    cut off before its unlink leaves that name, which nothing reads and the owner may remove at any time."""
    path, staging = local / "host-id", local / f".host-id.{os.urandom(8).hex()}"
    descriptor = safefiles.regular(staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL, whose="steward", top=local)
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


def uuid4() -> str:
    """A version 4 UUID, as `uuid.uuid4` makes it, without importing `uuid`, which imports `platform`."""
    digits = os.urandom(16).hex()
    digits = f"{digits[:12]}4{digits[13:16]}{'89ab'[int(digits[16], 16) % 4]}{digits[17:]}"
    return f"{digits[:8]}-{digits[8:12]}-{digits[12:16]}-{digits[16:20]}-{digits[20:]}"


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
    host: the highest the logs here hold (`eventread.latest`), or `epoch`, a lease event's own, which the
    cache fences an event under an older one by (DESIGN §6.2). Its clock is above every one in the logs and
    `after`, a clock the caller saw elsewhere (the lease commit before a lease event's), unless it takes `at`
    as its own: a lease change's that origin holds already, whose commit records its clock (`lease.current`),
    so it sorts where its push would have written it, written into the host's newest day file (its clock's,
    when newer), so `eventread.latest` reads its epoch. `before` is called with the event as it will be
    written, under the lock, once every check has passed and before anything is written: one that raises
    writes nothing (a lease change's, which checks it is not logged yet). With `reserve`, a lease change's
    before its push, the event passes every check and takes its clock, but is not written: in its place, a
    `log.reserved` event at that clock is, at the epoch the logs hold or `reserve`, the one of the lease on
    origin the change follows, when higher. So every later event of this host's is above the change once it is
    logged at that clock (`at`), whether its push is in flight or its process died, and the floor sorts after
    the lease it follows and before the change after it, whose clock is above it: so neither fences it. A read
    that finds another host's lease on origin above the epoch here takes the same floor, at that lease's epoch
    and after its commit's clock (`lease._seen`), so this host's later events are under it. The lock is held
    for local work alone, never across a network call, so a writer bound by a deadline (the secret agent's)
    waits on it only that long.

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
        "epoch": eventread.MAX_EPOCH,  # as wide as any: the real value is set under the lock
        "actor": actor,
        "kind": kind,
        "subject": subject,
        "data": dict(data or {}),
    }
    scrub.check("\n".join(strings(event)))
    moved = _fit(event, inline)

    directory = eventread.log_dir(root) / host
    lock = safefiles.beneath(root, directory, make=True)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        physical = clock.millis(clock.now(environ))  # read under the lock: waiting for it took time
        hlc, known, where = eventread.latest(root, environ)
        event["epoch"] = known if epoch is None else epoch
        own = _newest(directory)
        end = _tail(root, own) if own is not None else None
        # Every clock and every file first, so a clock that cannot advance or a file that cannot be written
        # refuses before any write changes anything.
        if after is not None and (hlc is None or after > hlc):
            hlc, where = after, None
        try:
            clocks = [hlc.tick(physical) if hlc else Hlc(physical, 0)]
            if end is not None:
                clocks.append(clocks[0].tick(physical))
        except ValueError as error:  # only near 2286 now: no valid line runs past clock.AHEAD (#452)
            lease = "the lease change on origin that this event follows"
            source = f"line {eventread.line_number(root, *where)} of {where[0]}" if where else lease
            raise ValueError(f"{error}; it is the clock of {source}") from None
        files = [directory / f"{hlc.date()}.jsonl" for hlc in clocks]
        # into the newest file, so `eventread.latest` reads its epoch, or its clock's when newer
        if at is not None:
            clocks[-1], files[-1] = at, max(filter(None, (own, directory / f"{at.date()}.jsonl")))
        descriptors = {}
        try:
            for file in {*files, *([own] if end is not None else [])}:
                # Refused for a link or anything else `eventread.day_names` skips, so no line lands where none
                # is read, and for a file with another name, so none lands under that name too
                # (`safefiles.own_file`)
                descriptors[file] = safefiles.own_file(file, "data", top=root)
            pending, writes = [], []
            if end is not None:
                name = f"{own.parent.name}/{own.name}"
                # At the highest epoch known here, never a reconciled lease change's older one: so the host's
                # newest file, which `eventread.latest` reads, never says an epoch below one its log already
                # wrote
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
    with safefiles.opened(path, top=root) as file:
        end = file.seek(-1, os.SEEK_END) + 1
        return None if file.read(1) == b"\n" else end


def _newest(directory: Path) -> Path | None:
    """The host's newest day file that holds anything: an empty one, as a refused append may leave, is passed,
    so it hides no fragment in the file before it."""
    for name in reversed(eventread.day_names(directory)):
        if (directory / name).lstat().st_size:
            return directory / name
    return None
