"""`steward log` (read the events, through the cache) and `steward note` (log a judgement worth keeping)."""

from __future__ import annotations

import argparse
import datetime
import os
import re
import sqlite3
import sys
import unicodedata
import zoneinfo
from collections.abc import Iterator
from pathlib import Path

from steward import cache, clock, config, environment, events, lanes, scrub
from steward.config import ConfigError
from steward.dispatch import escaped, parts
from steward.events import EventError
from steward.project import ProjectError, resolve
from steward.scrub import SecretError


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
    parser.add_argument("--json", action="store_true", help="print each event's log line verbatim (JSONL)")


def run(args: argparse.Namespace) -> int:
    try:
        root = resolve(args.project, os.environ, Path.cwd()).root
        zone = zoneinfo.ZoneInfo(config.load(root).timezone)
        since = parse_since(args.since, clock.now(os.environ), zone) if args.since else None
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
        from steward.lanecmd import recordable  # which imports this module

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


def unrecordable(text: str) -> str | None:
    """What in `text` no record can hold, or None: a secret-shaped string, or a surrogate that stands for no
    byte (Orca's JSON may hold one). The scrub reads the bytes, since an escape's last digit, right before a
    secret, would hide it from the patterns' left guard, and the text as a terminal prints it, since joining
    its lines (`shown`) can complete a key header and a line break's escape (`inert`) the `n` of an npm
    token. `lanecmd.recordable` withholds by it, and a cut of outside text reads it on the whole first, since
    a secret the cut splits keeps no prefix the patterns key on (`orca._said`)."""
    try:
        raw = os.fsencode(text)
    except UnicodeEncodeError:
        return "a surrogate that stands for no byte"
    printed = escaped(text)
    name = scrub.found(raw) or scrub.found(shown(printed)) or scrub.found(inert(printed))
    return name and f"a secret-shaped string ({name})"


def trimmed(text: str, start: bool, end: bool) -> str:
    """`text`, what a cut kept of an outside text whose whole `unrecordable` reads nothing in, giving up a
    character at each end the cut made (`start`, `end`) until it reads nothing in this too. A token shape
    the whole lacks can only start right at a cut or end right at one, since the scrub's guards read one
    character, so a cut never makes a harmless text read as a secret (#264, #276). It ends, since an empty
    text is recordable, and keeps a text no cut made as it is, since that text is the whole."""
    while unrecordable(text):
        text = text[start : len(text) - end]
    return text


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
        root = resolve(args.project, os.environ, Path.cwd()).root
        lane = environment.role(os.environ, Path.cwd(), root, lanes.records(root))[1]
        event = events.append(
            root,
            "note",
            actor=lanes.actor(lane),
            subject=args.subject,
            data={"text": " ".join(args.text)},
            environ=os.environ,
        )
    except (ProjectError, EventError, SecretError, ValueError, OSError) as error:
        from steward.lanecmd import recordable  # which imports this module

        print(inert(f"steward note: {recordable(*parts(error))}"), file=sys.stderr)
        return 1
    print(event["id"])
    return 0
