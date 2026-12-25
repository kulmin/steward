"""Doctor's checks of secrets: where steward finds the secret backend's tool (`secret`), and each stored text
that holds a secret-shaped string, and each file `secret get --to-file` left (`secret.scan`)."""

from __future__ import annotations

import contextlib
import functools
import hashlib
import json
import os
import re
import time
from pathlib import Path

from steward import dispatch, eventread, plainargv, safefiles, scrub, secretrequest, secrettool, shapes
from steward.config import Config
from steward.refusals import Marked, Written

# What the secret scan found in each file, in `local/`, which a file whose size, mtime and inode are unchanged
# reuses while the scrub's patterns and the way it is read are too: a rescan of every log and blob takes over
# a minute once they hold some 2 GB. The keys before `found`, the last, are the exact state of the file that
# it is the result for
SCANNED = "secret-scan.json"
NUMBER = range(-(2**95), 2**95)  # a file's time in ns, or its inode, may pass 64 bits
SCAN = {"path": Path, "size": int, "mtime": NUMBER, "inode": NUMBER, "scrub": str, "found": str}
# Seconds of a scan after which it keeps what it has found so far, so one that is cut off, by a signal or its
# caller's time limit, loses no more than that and the file it was reading (#839)
KEEP_EVERY = 2
# A JSON escape, which a day file, the log of a lane whose agent prints JSON (`plainargv.prints_json`) and a
# moved field's blob hold for the character it stands for
ESCAPE = re.compile(rb'\\(?:u[0-9A-Fa-f]{4}|["\\/bfnrt])')


def secret_tool(config: Config) -> tuple[str, ...]:
    """The backend `secrets.backend` names, and where steward finds its tool (`secrettool.located`): for
    keepassxc, the one `secret unlock` hands the agent. A missing tool fails only while
    `secrets.agent_prefix` lets an agent read anything."""
    named = f"{config.secret_backend} (secrets.backend): "
    keepassxc = config.secret_backend == "keepassxc"
    tool, key = ("keepassxc-cli", "keepassxc_cli") if keepassxc else ("secret-tool", "secret_tool")
    configured, command = getattr(config, key), "unlock" if keepassxc else "run"
    found = secrettool.located(tool, configured)
    if found:
        return "OK", named, f"{tool} at ", Written(found)
    if not config.agent_prefix:
        return "OK", f"{named}{tool} not found, unused while secrets.agent_prefix is empty"
    if configured:
        wrong = f"secrets.{key} names no executable {tool}, so `steward secret {command}` refuses; "
        return "FAIL", named, wrong, "correct that path: ", Written(configured)
    missing = (
        f"{tool} not found, so `steward secret {command}` refuses; secrets.{key} takes its absolute path"
    )
    return "FAIL", named + missing


def scan(root: Path, launches: dict[str, dict]) -> list[tuple[str, ...]]:
    """Each stored text that holds a secret-shaped string, by its path and the pattern alone, read as its
    writer's scrub read it (`_scanned`): each day file of the event log and each blob, which every write of
    steward's refuses one in (`scrub.check`), so it came from outside steward; and each lane's `<lane>.log`,
    its agent's output. And each file a `secret get --to-file` of this host made that is still there, by
    this host's record of them in `local/` alone (`secretrequest.left`), never a path a lane may write into
    the log (#451). A file is read again only once it, the scrub's patterns or the way it is read changed
    since the last scan (SCANNED), whose entries are untrusted: one without every key is dropped, and its file
    read again. A scan saves as it goes (KEEP_EVERY), so the next one goes on from where a cut one ended. An
    entry is for one exact state of a file, so a save adds the scan's own to those stored by then, another
    scan's too, and drops only those it started from that no file it has reached matches and none ahead of it
    can. A place that cannot be read is a WARN by its path."""
    local = safefiles.local_dir(root)

    def remembered() -> dict[tuple, str | None]:
        entries = shapes.stored(local / SCANNED, [SCAN], top=local) or []
        rows = ([entry[name] for name in SCAN] for entry in entries if entry.keys() >= SCAN.keys())
        return {tuple(state): shown for *state, shown in rows}

    memo, found, kept, saved = remembered(), [], {}, time.monotonic()

    def keep() -> None:
        others = {each: was for each, was in remembered().items() if each not in memo or each[0] in ahead}
        entries = [dict(zip(SCAN, (*each, was), strict=True)) for each, was in (others | kept).items()]
        with contextlib.suppress(OSError):  # a local/ this caller cannot write scans again next time
            safefiles.replace(local / SCANNED, json.dumps(entries), top=local)

    # As `eventread.log_files` lists them, each unreadable directory a WARN
    hosts = [
        host for host in _entries(eventread.log_dir(root), found, dirs=True) if not host.name.startswith(".")
    ]
    logs = [day for host in hosts for day in _entries(host, found) if eventread.LOG_FILE.fullmatch(day.name)]
    stored = [
        blob
        for fan_out in _entries(root / "state" / "blobs", found, dirs=True)
        for blob in _entries(fan_out, found)
    ]
    printed = [tee for tee in _entries(dispatch.worktrees_dir(root), found) if tee.name.endswith(".log")]
    views = [*scrub.PATTERNS, ("", scrub.CONTROL), ("", ESCAPE)]
    patterns = [(name, each.pattern, each.flags) for name, each in views]
    version = hashlib.sha256(repr(patterns).encode()).hexdigest()
    made, agents = "which no write of steward's makes", "which its lane's agent printed"
    # Whether each file's text is JSON (`_scanned`): a day file's is by construction, and a blob's (None) by
    # its first byte. A lane's log is read as text alone only when a readable launch record says that its
    # agent prints text, as without one it may be JSON
    text = {
        f"{lane}.log"
        for lane, launch in launches.items()
        if (agent := launch.get("agent")) and not plainargv.prints_json(agent, launch.get("argv") or [])
    }
    files = [
        *((day, made, True) for day in logs),
        *((blob, made, None) for blob in stored),
        *((tee, agents, tee.name not in text) for tee in printed),
    ]
    ahead = {str(path) for path, _, _ in files}  # those the scan has yet to reach
    for path, why, decoded in files:
        ahead.discard(str(path))
        try:
            status = os.lstat(path)  # before the read, so a write after it is read at the next scan
            # With how it is read, as a lane's log may be scanned before its launch record is there (#847)
            state = (str(path), status.st_size, status.st_mtime_ns, status.st_ino, f"{version} {decoded}")
            shown = memo[state] if state in memo else _scanned(safefiles.contents(path), decoded)
        except OSError as error:
            found.append(
                ("WARN", f"{path} cannot be scanned for secrets: {getattr(error, 'strerror', None) or error}")
            )
            continue
        kept[state] = shown
        if state not in memo and time.monotonic() - saved >= KEEP_EVERY:
            keep()
            saved = time.monotonic()
        if shown:
            rotate = "rotate that secret, and remove it there"
            found.append(("FAIL", f"{path} holds a secret-shaped string ({shown}), {why}: {rotate}"))
    keep()
    remove = "`steward secret get --to-file` wrote this file, still there: remove it once its command is done"
    found += [
        ("WARN", *Marked((remove,)).marked("The file", Written(file))) for file in secretrequest.left(root)
    ]
    scanned = f"{len(logs)} day files of the log, {len(stored)} blobs and {len(printed)} lane logs"
    return found or [("OK", f"no secret-shaped string in {scanned}, and no file `secret get --to-file` left")]


def _scanned(content: bytes, decoded: bool | None) -> str | None:
    """What the scan finds in a file's `content`: the first secret pattern that any view of it shows, through
    the write path's `scrub.found`: the text as stored, and in JSON text (`decoded`) the text with each JSON
    escape read as the character it stands for, as its writer's scrub read its strings. That view also reads
    a line cut short and every value of a duplicate key, and walks no parse, so no depth stops it. A blob
    (`decoded` None) is JSON text when its first byte past JSON whitespace opens an array or an object, as a
    moved field's that is no text does: every blob that parses as one, and a text that only starts like one,
    told without building a parse."""
    views = [content]
    if decoded or (decoded is None and re.match(rb"[ \t\n\r]*+[{[]", content)):
        views.append(scrub.replaced(ESCAPE, content, lambda each: _unescaped(each[0])))
    return next(filter(None, map(scrub.found, views)), None)


@functools.lru_cache(maxsize=1024)  # a text repeats a few escapes, and each parse costs more than the rest
def _unescaped(escape: bytes) -> bytes:
    """The character a JSON escape stands for. A lone surrogate's stands for no UTF-8 character, so its bytes
    stay its own."""
    return json.loads(b'"%s"' % escape).encode(errors="surrogatepass")


def _entries(directory: Path, unread: list[tuple[str, ...]], *, dirs: bool = False) -> list[Path]:
    """The directories, or the regular files, in `directory`, never through a link; none when it is none, and
    none with a WARN in `unread` when it cannot be read."""
    try:
        with os.scandir(directory) as entries:
            kept = [
                entry.path
                for entry in entries
                if (entry.is_dir if dirs else entry.is_file)(follow_symlinks=False)
            ]
    except (FileNotFoundError, NotADirectoryError):
        return []
    except OSError as error:
        unread.append(("WARN", f"{directory} cannot be scanned for secrets: {error.strerror or error}"))
        return []
    return sorted(map(Path, kept))
