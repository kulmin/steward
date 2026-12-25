"""`steward log` (read the events, through the cache) and `steward note` (log a judgement worth keeping)."""

from __future__ import annotations

import argparse
import datetime
import itertools
import json
import os
import re
import sqlite3
import sys
import unicodedata
import zoneinfo
from collections.abc import Iterator

from steward import blobs, cache, clock, config, environment, events, lanerecord, lanes, scrub
from steward.config import ConfigError
from steward.events import EventError
from steward.project import ProjectError, resolve, working_dir
from steward.refusals import Refused, Written, escaped, parts
from steward.scrub import SecretError

# What a command refuses with, each worded by `recordable`: here, which every command loads before its first
# step, so a refusal loads no lane command to catch it (#425).
ERRORS = (
    Refused,
    ProjectError,
    ConfigError,
    EventError,
    SecretError,
    blobs.BlobError,
    OSError,
    sqlite3.Error,
)

# Of an event's outside text as its line holds it (`fitted`), so the line, with a `lane.exited`'s BATCH
# delivered ids or a `lane.refused`'s refs and Orca dispatch id (a `lane.stopped` has no other field), fits
# MAX_LINE
ERROR_BYTES = 2000
CUT = "…"  # where `fitted` cut a part's middle out


class UsageError(ValueError):
    """An argument is malformed: exit 2, as argparse does for one."""


def configure(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--kind", help="only this kind, or kinds under it (lane matches lane.started)")
    parser.add_argument("--subject", help="only this subject, for example pr:12")
    parser.add_argument("--host", help="only events this host id wrote")
    parser.add_argument("--actor", help="only this actor: root, owner, lane:<id>, monitor:<name> or import")
    parser.add_argument(
        "--since",
        metavar="<when>",
        help="only events from then on: a duration back (90m, 2h, 1d) or an ISO "
        "date or time, read in the project's time zone when it has none",
    )
    parser.add_argument("--json", action="store_true", help="each event as ASCII-escaped JSON (JSONL)")


def run(args: argparse.Namespace) -> int:
    try:
        root = resolve(args.project, os.environ, working_dir()).root
        zone = zoneinfo.ZoneInfo(config.load(root).timezone)
        since = parse_since(args.since, clock.now(os.environ), zone) if args.since is not None else None
        connection = cache.refresh(root)
        rows = cache.query(
            connection,
            kind=args.kind,
            subject=args.subject,
            host=args.host,
            actor=args.actor,
            since=since,
            fenced=True,
        )
    except (ProjectError, ConfigError, ValueError, OSError, sqlite3.Error) as error:
        print(inert(f"steward log: {recordable(*parts(error))}"), file=sys.stderr)
        return 2 if isinstance(error, UsageError) else 1
    for row in rows:
        if args.json:
            print(row["line"])
        else:
            print(shown("  ".join(fields(row, zone))))
    return 0


def fields(row: sqlite3.Row, zone: zoneinfo.ZoneInfo) -> tuple[str, ...]:
    """An event as `steward log` and `steward view` show it: local time, host, actor, kind (marked when the
    event is fenced, `cache.FENCED`), subject, text."""
    summary = row["text"] or ("" if row["data"] == "{}" else row["data"])
    kind = f"{row['kind']} (fenced)" if row["fenced"] else row["kind"]
    values = (local(row["ts"], zone), row["host"], row["actor"], kind, row["subject"] or "-", summary)
    return tuple(map(str, values))


def shown(text: str) -> str:
    """Text as a terminal shows it, inert on one line. A lane writes text steward prints, so a line break in
    it (a `\\r` too) never adds or overwrites a line root takes for steward's, and no other control moves the
    cursor, recolours, links or reorders (`inert`); a tab shows as `\\t` too. The log keeps the raw text;
    every surface that prints for a terminal prints through this, or `inert` for a text's own lines."""
    return inert(" ".join(filter(None, map(str.strip, text.splitlines())))).replace("\t", "\\t")


def inert(line: str) -> str:
    """A line kept one line, with every control character (Unicode Cc and Cf) and line or paragraph separator
    (Zl and Zp, which `str.splitlines` and some readers break a line at, as at NEL, VT and FF) as the escape a
    reader sees: ESC, so every CSI and OSC 8 sequence, a C1, and a bidi or zero-width mark, which would make a
    text read as other than it is. All but a tab, which only moves to a tab stop: only an ESC sets one. A lone
    surrogate (Cs), which no stream encodes as the text it stands for, shows as the byte it escapes in a path
    that is not UTF-8 (`\\xff`, as `project.utf8` names it), or else as its own escape."""
    return "".join(
        (f"\\x{ord(char) - 0xDC00:02x}" if "\udc80" <= char <= "\udcff" else repr(char)[1:-1])
        if control(char)
        else char
        for char in line
    )


def say(line: str) -> None:
    """One line of handoff's or resume's on stdout, inert, flushed so it shows before the next step waits."""
    print(inert(line), flush=True)


def unrecordable(text: str) -> str | None:
    """What in `text` no record can hold, or None: a secret-shaped string, or a surrogate that stands for no
    byte (Orca's JSON may hold one). The scrub reads the bytes, since an escape's last digit, right before a
    secret, would hide it from the patterns' left guard, and the text as a terminal prints it, since joining
    its lines (`shown`) can complete a key header and a line break's escape (`inert`) the `n` of an npm
    token. And it reads the text with its JSON escapes read, whoever wrote it, as any agent or tool may print
    JSON, where the `n` of a `\\n` hides the token after it (#861). `recordable` withholds by it, and a cut of
    outside text reads it on the whole first, since a secret the cut splits keeps no prefix the patterns key
    on (`orca._said`)."""
    try:
        raw = os.fsencode(text)
    except UnicodeEncodeError:
        return "a surrogate that stands for no byte"
    printed = escaped(text)
    name = scrub.found(raw) or scrub.found(shown(printed)) or scrub.found(inert(printed))
    name = name or scrub.found(scrub.unescaped(raw))
    return name and f"a secret-shaped string ({name})"


def recordable(*parts: str) -> str:
    """The reason `parts` make, which may name a lane's paths and what git, Orca or the owner wrote, as the
    record lands and shows no secret: the one form of every refusal steward prints, and of a lane command's
    (`lanecmd.run`), which `lane start`, `lane retire` and `lane start --resume` record cut to fit
    (`fitted`), and of each text of a message read from Orca (`orcainbox.scrubbed`). Here, which
    every command loads before its first step, so a refusal at the open-file limit loads nothing to word
    itself (#425). A path's bytes that are not UTF-8 (surrogate escapes) show as backslash escapes. When
    it holds a secret-shaped string, or a surrogate that stands for no byte (Orca's JSON may hold one),
    which no record can (`unrecordable`), every part steward did not write (`Written`) is withheld, whole:
    what is left of a text once a secret is cut out can complete another. Steward's own parts stay in place,
    so the owner still reads the reason and the remedy the caller wrote. Only when those hold one too, a
    fixed reason that holds nothing of it, and so no caller's remedy."""
    return escaped("".join(withheld(*parts)))


def withheld(*parts: str) -> tuple[str, ...]:
    """The parts `recordable` shows, before its escape: `parts` as they are, or with each `Written` one
    withheld, or the fixed reason."""
    if not (what := unrecordable("".join(parts))):
        return parts
    kept = (
        f"steward withheld what it did not write, which holds {what}: ",
        *("withheld" if isinstance(part, Written) else part for part in parts),
    )
    if not unrecordable("".join(kept)):
        return kept
    return (f"steward withheld the reason, which holds {what}",)


def trimmed(text: str, start: bool, end: bool) -> str:
    """`text`, what a cut kept of an outside text whose whole `unrecordable` reads nothing in, giving up a
    character at each end the cut made (`start`, `end`) until it reads nothing in this too. A token shape
    the whole lacks can only start right at a cut or right after a JSON escape the cut split, or end right at
    a cut, since the scrub's guards read one character, so a cut never makes a harmless text read as a secret
    (#264, #276). It ends, since an empty text is recordable, and keeps a text no cut made as it is, since
    that text is the whole."""
    while unrecordable(text):
        text = text[start : len(text) - end]
    return text


def fitted(*parts: str) -> str:
    """The text `parts` make as an event records it (`log.recordable`), a `lane.exited`'s error and a
    `lane.refused`'s or `lane.stopped`'s reason: only what steward did not write (`Written`) withheld, should
    the whole hold a secret, so the path and the remedy still show (#264). Cut to ERROR_BYTES, so the event
    needs no blob, whose store a lane may have planted (#274), while the command prints it whole: each part
    longer than an even share of what the shorter parts leave keeps that share, its start and its end around
    CUT, so a lane's long or wide text and steward's own (a long project's path) both show their ends, and
    steward's cause and remedy, each shorter, show whole. Withheld before the cut, which could split a secret.
    A cut's joint never makes one either: a token shape the parts lack can only start right after a CUT or end
    right before it (the scrub's guards read one character), so each text between two CUTs gives up a
    character at its cut ends until the scrub reads none (`log.trimmed`). An unbounded part is cut outside the
    lane lock (`plainsupervise._run`)."""

    def fit(chars, room: int) -> int:  # how many of `chars`, from the first, fit `room` bytes
        return sum(1 for _ in itertools.takewhile(room.__ge__, itertools.accumulate(map(_size, chars))))

    parts = withheld(*parts)
    sizes = [_size(part) for part in parts]
    budget, long = ERROR_BYTES, len(parts)
    for size in sorted(sizes):  # the parts that fit an even share of what the shorter ones leave
        if size > budget // long:
            break
        budget, long = budget - size, long - 1
    room = budget // long - _size(CUT) if long else 0
    texts, text = [], ""  # the texts between the CUTs
    for part, size in zip(parts, sizes, strict=True):
        if long and size > budget // long:
            texts.append(text + part[: fit(part, room // 2)])
            text = part[len(part) - fit(reversed(part), room - room // 2) :]
        else:
            text += part
    texts.append(text)
    last = len(texts) - 1  # a CUT is before each text but the first, after each but the last
    return escaped(CUT.join(trimmed(text, index > 0, index < last) for index, text in enumerate(texts)))


def _size(text: str) -> int:
    """The bytes `text` takes in an event line, escaped (`log.recordable`), as JSON holds it."""
    return len(json.dumps(escaped(text), ensure_ascii=False).encode()) - 2


def control(char: str) -> bool:
    """Whether `char` makes a text read or break as other than it is: a control character (Unicode Cc and Cf,
    so a C0, a C1, and a bidi or zero-width mark), a lone surrogate (Cs), or a line or paragraph separator (Zl
    and Zp). A tab is not: it only moves to a tab stop."""
    return char != "\t" and unicodedata.category(char) in ("Cc", "Cf", "Cs", "Zl", "Zp")


def controls(text: str) -> Iterator[tuple[int, int, str]]:
    """Each `control` character of `text` but its line breaks (LF, or Windows' CRLF, never a lone CR), with
    its line and column from 1: what no tracked text file holds (CI's scan) and `lane start` refuses to give
    an agent."""
    for number, line in enumerate(re.split("\r?\n", text), 1):
        for column, char in enumerate(line, 1):
            if control(char):
                yield number, column, char


def parse_since(text: str, now: datetime.datetime, zone: zoneinfo.ZoneInfo) -> str:
    try:
        return clock.iso(now - datetime.timedelta(seconds=config.parse_duration(text)))
    except OverflowError:
        raise UsageError(f"--since {text} reaches back before year 1") from None
    except ValueError:
        pass
    try:
        moment = datetime.datetime.fromisoformat(text)
    except ValueError:
        raise UsageError(
            f"--since takes a duration (90m, 2h, 1d) or an ISO date or time, not {text!r}"
        ) from None
    try:
        return clock.iso(moment if moment.tzinfo else moment.replace(tzinfo=zone))
    except OverflowError:
        raise UsageError(f"--since {text} falls outside the years 1 to 9999 in UTC") from None


def local(ts: object, zone: zoneinfo.ZoneInfo) -> str:
    """A stored UTC time as the owner reads it: in the project's time zone, to the second."""
    try:
        return datetime.datetime.fromisoformat(str(ts)).astimezone(zone).strftime("%Y-%m-%d %H:%M:%S")
    except (ValueError, OverflowError):  # a synced line's ts is foreign input
        return str(ts)


def configure_note(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("text", nargs="+", help="the note; several words are joined with spaces")
    parser.add_argument("--subject", default="", help="what the note is about, for example pr:12 or issue:3")


def run_note(args: argparse.Namespace) -> int:
    try:
        root = resolve(args.project, os.environ, working_dir()).root
        lane = environment.role(os.environ, working_dir(), root, lanerecord.records(root))[1]
        event = events.append(
            root,
            "note",
            actor=lanes.actor(lane),
            subject=args.subject,
            data={"text": " ".join(args.text)},
            environ=os.environ,
        )
    except (ProjectError, EventError, SecretError, ValueError, OSError) as error:
        print(inert(f"steward note: {recordable(*parts(error))}"), file=sys.stderr)
        return 1
    print(event["id"])
    return 0
