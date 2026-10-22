"""The event log (DESIGN §3): append-only JSONL at `state/log/<host-id>/<YYYY-MM-DD>.jsonl`, the truth.

Only the host named by a directory ever writes it, so Syncthing never sees two writers. Processes on one host
append under `flock` on the host's directory. Readers take complete lines only: a last line without a
newline is a write still in progress, or the fragment of a writer that died, which the next appender repairs.
"""

from __future__ import annotations

import errno
import fcntl
import json
import os
import re
import secrets
import socket
import stat
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import BinaryIO

from steward import blobs, clock, scrub
from steward.clock import Hlc
from steward.project import registry_path

VERSION = 1
MAX_LINE = 4096  # bytes, newline included
LOG_FILE = re.compile(r"\d{4}-\d{2}-\d{2}\.jsonl")
HOST_ID = re.compile(r"[a-z0-9][a-z0-9-]*")
KIND = re.compile(r"[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)*")
CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
CHUNK = 8192
# bytes: the most a file from outside steward's log may hold (`contents`). Far above any file steward writes:
# the largest, a launch record, holds an agent's argv, which execve caps at 6 MiB, grown by JSON's escapes at
# most sixfold; a check command is one argument, at most 128 KiB.
MAX_FILE = 64 * 2**20
JSON_ESCAPE = re.compile(r"\\(?:u([0-9A-Fa-f]{4})|(.))", re.DOTALL)
JSON_UNESCAPED = {'"': '"', "\\": "\\", "/": "/", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}


class EventError(Exception):
    """An event cannot be written: a bad kind or host id, or a line too long even with its fields in blobs."""


def log_dir(root: Path) -> Path:
    return root / "state" / "log"


def host_id(environ: Mapping[str, str]) -> str:
    """This machine's id, generated once into `~/.config/steward/host-id`: the name of its log directory."""
    path = registry_path(environ).with_name("host-id")
    try:
        text = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        text = _create_host_id(path)
    if not HOST_ID.fullmatch(text):
        raise EventError(f"{path}: not a host id: {text!r}")
    return text


def _create_host_id(path: Path) -> str:
    name = re.sub(r"[^a-z0-9]+", "-", socket.gethostname().partition(".")[0].lower()).strip("-") or "host"
    path.parent.mkdir(parents=True, exist_ok=True)
    staging = path.with_name(f".host-id.{secrets.token_hex(8)}")
    staging.write_text(f"{name}-{secrets.token_hex(4)}\n", encoding="utf-8")
    try:
        # A link never replaces an existing file, so of two first runs racing, one id wins for both.
        os.link(staging, path)
    except FileExistsError:
        pass
    finally:
        staging.unlink()
    return path.read_text(encoding="utf-8").strip()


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
) -> dict:
    """Append one event to this host's log and return it as written.

    Refuses (SecretError) when any field holds a secret-shaped string, and (EventError) when one holds NaN or
    an infinity, before anything is written. Fields of `data` that would take the line past MAX_LINE move to
    blobs, largest first, as `blob:<sha>` of a text's text or any other value's JSON, except the `inline`
    ones, which readers use as they are: so no field's size, from any source, stalls a write.
    """
    if not KIND.fullmatch(kind):
        raise EventError(f"not an event kind: {kind!r}")
    host = host_id(environ)
    wall = clock.now(environ)
    event = {
        "v": VERSION,
        "id": ulid(clock.millis(wall)),
        "ts": clock.iso(wall),
        "hlc": str(Hlc(0, 0)),  # the real value has the same width; it is set under the lock
        "host": host,
        "epoch": 0,  # no lease before phase 1b
        "actor": actor,
        "kind": kind,
        "subject": subject,
        "data": dict(data or {}),
    }
    scrub.check("\n".join(strings(event)))
    _fit(root, event, inline)

    directory = log_dir(root) / host
    directory.mkdir(parents=True, exist_ok=True)
    lock = os.open(directory, os.O_RDONLY)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        physical = clock.millis(clock.now(environ))  # read under the lock: waiting for it took time
        hlc = latest_hlc(root)
        own = _newest(directory)
        # Every clock first (a repaired fragment's too), so a clock that cannot advance refuses before the
        # repair or any write changes anything.
        clocks = [hlc.tick(physical) if hlc else Hlc(physical, 0)]
        if own is not None and _unterminated(own):
            clocks.append(clocks[0].tick(physical))
        pending = []
        if own is not None and (fragment := _repair(root, own)) is not None:
            pending.append(
                {
                    **event,
                    "id": ulid(clock.millis(wall)),
                    "kind": "log.fragment",
                    "subject": f"log:{fragment['file']}",
                    "data": fragment,
                }
            )
        pending.append(event)
        lines = []
        for entry, hlc in zip(pending, clocks, strict=False):
            entry["hlc"] = str(hlc)
            lines.append((directory / f"{hlc.date()}.jsonl", _encode(entry)))
        for file, line in lines:
            _write(file, line)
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


def _regular(path: Path, flags: int) -> int:
    """A descriptor of the file at `path`, one a hand or a lane may have made (under `local/` or a log
    directory, in a lane's tree or its git directory), opened with `flags`: refused (OSError) for anything but
    a regular file, so the open never blocks (a FIFO no writer or reader holds), no read runs without end
    (`/dev/zero`) and no write lands where no reader looks. The check is on the descriptor, opened
    non-blocking, so what is read or written is what was checked."""
    descriptor = os.open(path, flags | os.O_NONBLOCK, 0o644)
    if not stat.S_ISREG(os.fstat(descriptor).st_mode):
        os.close(descriptor)
        raise OSError(errno.EINVAL, "not a regular file", str(path))
    return descriptor


def _opened(path: Path, *, follow: bool = False) -> BinaryIO:
    """The file at `path` open for reading (`_regular`), refused too for a link unless it may `follow` one."""
    return os.fdopen(_regular(path, os.O_RDONLY | (0 if follow else os.O_NOFOLLOW)), "rb")


def contents(path: Path, *, follow: bool = False) -> bytes:
    """The bytes of the file at `path` (`_opened`), refused (OSError) too when it holds over MAX_FILE."""
    with _opened(path, follow=follow) as file:
        content = file.read(MAX_FILE + 1)
    if len(content) > MAX_FILE:
        raise OSError(errno.EFBIG, f"over {MAX_FILE} bytes", str(path))
    return content


def stored(path: Path, shape: object) -> object:
    """What a file steward writes under `local/` holds, or None when it holds nothing steward can use: the
    file cannot be read (`contents`), holds no JSON (`parsed`), or holds a value not of `shape` (`fits`). A
    hand or a lane may write there, so a value reaches SQLite, a log line or argv only once it fits."""
    try:
        found = parsed(contents(path))
    except OSError:
        return None
    return found if fits(found, shape) else None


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


def _fit(root: Path, event: dict, inline: tuple[str, ...] = ()) -> None:
    data = event["data"]
    size = len(_encode(event))  # first: NaN or an infinity refuses before any blob is written
    texts = {
        key: value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        for key, value in data.items()
        if key not in inline
    }
    for key in sorted(texts, key=lambda k: -len(texts[k])):
        if size <= MAX_LINE:
            return
        data[key] = blobs.put(root, texts[key].encode())
        size = len(_encode(event))
    if size > MAX_LINE:
        raise EventError(
            f"the {event['kind']} event is {size} bytes, over {MAX_LINE} even with its fields in blobs"
        )


def _write(path: Path, line: bytes) -> None:
    # Refused for a link or anything else `_days` skips (`_regular`), so no line lands where none is read
    descriptor = _regular(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW)
    try:
        view = memoryview(line)
        while view:
            view = view[os.write(descriptor, view) :]
    finally:
        os.close(descriptor)


def _repair(root: Path, path: Path) -> dict | None:
    """Move an unterminated last line (its writer died) to a blob and cut the file back to the last newline.

    Called with the host's lock held, so no live writer can be mid-line. Returns the `log.fragment` data.
    """
    with _opened(path) as file:
        size = file.seek(0, os.SEEK_END)
        end = _last_newline(file, size) + 1
        if end == size:
            return None
        file.seek(end)
        fragment = file.read(size - end)
    data = {"file": f"{path.parent.name}/{path.name}", "bytes": len(fragment)}
    try:
        scrub.check(_unescape(fragment.decode(errors="replace")))  # its raw strings, as `append` checks
        data["blob"] = blobs.put(root, fragment)
    except scrub.SecretError as error:
        data["refused"] = str(error)
    os.truncate(path, end)
    return data


def _unterminated(path: Path) -> bool:
    with _opened(path) as file:
        size = file.seek(0, os.SEEK_END)
        if size == 0:
            return False
        file.seek(size - 1)
        return file.read(1) != b"\n"


def _unescape(text: str) -> str:
    """`text` with every JSON escape decoded, in strings or not: a partial line need not parse. A surrogate
    escape becomes U+FFFD, which no token holds, as the character it was half of does not either."""

    def decode(match: re.Match[str]) -> str:
        if match[1] is None:
            return JSON_UNESCAPED.get(match[2], match[0])
        code = int(match[1], 16)
        return "\ufffd" if 0xD800 <= code <= 0xDFFF else chr(code)

    return JSON_ESCAPE.sub(decode, text)


def _newest(directory: Path) -> Path | None:
    names = _days(directory)
    return directory / names[-1] if names else None


def latest_hlc(root: Path) -> Hlc | None:
    """The highest clock in the logs of every host. Each host's clock only rises and its day files follow
    it, so the highest is the last complete line of the host's newest file that has one."""
    best = None
    for host in host_dirs(root):
        for name in reversed(_days(host)):
            found = _last_hlc(host / name)
            if found is not None:
                best = max(best, found) if best else found
                break
    return best


def _last_hlc(path: Path) -> Hlc | None:
    with _opened(path) as file:
        end = _last_newline(file, file.seek(0, os.SEEK_END))
        for line in _lines_backwards(file, end):
            try:
                found = Hlc.parse(json.loads(line).get("hlc"))
            except (ValueError, AttributeError, RecursionError):
                continue
            if found is not None:
                return found
    return None


def _last_newline(file: BinaryIO, size: int) -> int:
    """The offset of the file's last newline, or -1."""
    position = size
    while position > 0:
        start = max(0, position - CHUNK)
        file.seek(start)
        index = file.read(position - start).rfind(b"\n")
        if index >= 0:
            return start + index
        position = start
    return -1


def _lines_backwards(file: BinaryIO, end: int) -> Iterator[bytes]:
    """The lines before offset `end` (a newline, or -1 for none), last first."""
    pending, position = b"", max(end, 0)
    while position > 0:
        start = max(0, position - CHUNK)
        file.seek(start)
        pending = file.read(position - start) + pending
        position = start
        pending, *lines = pending.split(b"\n")
        yield from reversed(lines)
    if end >= 0:
        yield pending


def host_dirs(root: Path) -> list[Path]:
    directory = log_dir(root)
    if not directory.is_dir():
        return []
    return sorted(entry for entry in directory.iterdir() if entry.is_dir() and not entry.name.startswith("."))


def _days(host: Path) -> list[str]:
    """The names of a host directory's day files, oldest first: regular files alone, as `_opened` reads, never
    a link, a FIFO or a device a hand or a lane made there."""
    with os.scandir(host) as entries:
        return sorted(
            entry.name
            for entry in entries
            if LOG_FILE.fullmatch(entry.name) and entry.is_file(follow_symlinks=False)
        )


def log_files(root: Path) -> list[Path]:
    """Every day file of every host, in a stable order."""
    return [host / name for host in host_dirs(root) for name in _days(host)]


def complete_lines(path: Path, offset: int) -> tuple[list[bytes], int]:
    """The complete lines from byte `offset` on, and the offset just past the last of them. Read to the end:
    the cache projects in clock order, so a bounded read would leave lines another host's later ones pass."""
    with _opened(path) as file:
        file.seek(offset)
        data = file.read()
    cut = data.rfind(b"\n")
    if cut < 0:
        return [], offset
    return data[:cut].split(b"\n"), offset + cut + 1
