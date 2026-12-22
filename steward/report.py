"""`steward report write|append|attach|show|list`: a report a lane banks its evidence in as it goes (DESIGN
§2, §3). Opening it, each section and each attachment is one logged event, the section's and the attachment's
content a blob; the `reports` and `attachments` tables and the reports' rows of `search` are projected from
those events, so a rebuild gives the same rows. Every write goes through the write-path scrub
(`events.append` and `blobs.put`), so a secret-shaped title, section or attachment is refused before anything
is written."""

from __future__ import annotations

import argparse
import errno
import json
import mimetypes
import os
import sqlite3
import sys
import zoneinfo
from contextlib import closing
from pathlib import Path

from steward import (
    blobs,
    cache,
    cacheingest,
    cachesearch,
    cli,
    config,
    environment,
    events,
    lanerecord,
    lanes,
    log,
    now,
    safefiles,
)
from steward.project import resolve, working_dir
from steward.refusals import Refusal, Written, parts

KINDS = ("gate", "acceptance", "investigation", "design", "incident", "support", "release", "record")
MAX_ATTACHMENT = 16 * 2**20  # bytes: the most an attachment, or a section read from a file, may hold
# The type of a compressed file's bytes, by the encoding `mimetypes` names; any other encoding: octet-stream.
COMPRESSED = {
    "gzip": "application/gzip",
    "compress": "application/x-compress",
    "bzip2": "application/x-bzip2",
    "xz": "application/x-xz",
    "br": "application/x-brotli",
}


def configure(parser: argparse.ArgumentParser) -> None:
    from steward.cli import global_options

    actions = parser.add_subparsers(title="actions", dest="action", metavar="<action>", required=True)

    def action(name: str, help: str) -> argparse.ArgumentParser:
        return actions.add_parser(
            name, parents=[global_options()], help=help, description=help[0].upper() + help[1:]
        )

    write = action("write", "open a report and print its id; a lane's report is its lane's")
    write.add_argument("--kind", required=True, choices=KINDS)
    write.add_argument("--title", required=True, metavar="<t>")
    write.add_argument("--pr", type=int, metavar="<N>", help="the PR it reports on")
    write.add_argument("--issue", type=int, metavar="<N>", help="the issue it reports on")
    append = action("append", "add one section to a report, read from --file or stdin")
    append.add_argument("id", metavar="<id>", help="the report, as `write` printed it")
    append.add_argument("--file", metavar="<f>", help="the section, a regular file (default: stdin)")
    attach = action("attach", f"add a regular file of at most {MAX_ATTACHMENT} bytes to a report")
    attach.add_argument("id", metavar="<id>", help="the report, as `write` printed it")
    attach.add_argument("file", metavar="<file>")
    attach.add_argument("--caption", default="", metavar="<c>")
    show = action("show", "print a report's sections in order and list its attachments")
    show.add_argument("id", metavar="<id>")
    listed = action("list", "list the reports, the latest updated first")
    listed.add_argument("--lane", metavar="<L>", help="only this lane's")
    listed.add_argument("--kind", choices=KINDS, help="only this kind")


def run(args: argparse.Namespace) -> int:
    try:
        root = resolve(args.project, os.environ, working_dir()).root
        if args.action == "show":
            lines = _show(root, args.id, zoneinfo.ZoneInfo(config.load(root).timezone))
        elif args.action == "list":
            lines = _list(root, args.lane, args.kind, zoneinfo.ZoneInfo(config.load(root).timezone))
        else:
            lines = _write(root, args)
    except (*log.ERRORS, ValueError) as error:  # ValueError: a section that is not UTF-8
        print(log.inert(f"steward report {args.action}: {log.recordable(*parts(error))}"), file=sys.stderr)
        return 1
    for line in lines:
        print(log.inert(line))
    return 0


def _write(root: Path, args: argparse.Namespace) -> list[str]:
    """Log the event of `args.action` and return what it prints: a new report's id, else nothing. The
    coordinator writes as root, to any report; a lane appends to and attaches to only a report its own lane
    opened; any other caller is refused, as `gate record` refuses one."""
    role, lane, why = environment.role(os.environ, working_dir(), root, lanerecord.records(root))
    if not lane and role != "coordinator":
        raise Refusal(
            f"refused: only a lane or the coordinator writes a report, and the caller is {role} (", *why, ")"
        )
    actor = lanes.actor(lane)
    if args.action == "write":
        data = {"kind": args.kind, "title": args.title, "pr": args.pr, "issue": args.issue, "lane": lane}
        subject = lanes.subject(lane) if lane else ""
        return [_append(root, "report.opened", actor, subject, data)["id"]]
    with closing(cache.refresh(root)) as connection:
        found = _report(connection, args.id)
    if lane and found["lane"] != lane:
        raise Refusal(
            f"refused: {lane} adds only to a report its own lane opened, and ",
            Written(args.id),
            " is not one",
        )
    subject = f"report:{args.id}"
    if args.action == "append":
        # a blank section means nothing, an empty attachment (a log, an output) is a result
        file = None if args.file is None else Path(args.file)
        section = cli.filled(_read(file), "the file --file names")
        section.decode()  # a section is text, shown as text
        _append(
            root,
            "report.appended",
            actor,
            subject,
            {"report": args.id, "section": blobs.ref(section)},
            section,
        )
    else:
        content, name = _read(Path(args.file)), Path(args.file).name
        mime, encoding = mimetypes.MimeTypes().guess_type("./" + name)  # a name, never a URL (`data:`)
        if encoding:  # its bytes are the compression's, whatever type they hold (`run.tar.gz`)
            mime = COMPRESSED.get(encoding)
        data = {
            "report": args.id,
            "name": name,
            "mime": mime or "application/octet-stream",
            "bytes": len(content),
            "blob": blobs.ref(content),
            "caption": args.caption,
        }
        _append(root, "report.attached", actor, subject, data, content)
    return []


def _append(root: Path, kind: str, actor: str, subject: str, data: dict, *contents: bytes) -> dict:
    """Every field is read as it is, so none moves to a blob: an event past 4 KB (a title or caption that
    long) refuses instead."""
    return events.append(
        root,
        kind,
        actor=actor,
        subject=subject,
        data=data,
        environ=os.environ,
        inline=tuple(data),
        contents=contents,
    )


def _read(path: Path | None) -> bytes:
    """The bytes of the regular file at `path`, opened never through a link and never blocking, and checked on
    its descriptor (`safefiles.regular`), or of stdin when `path` is None; refused for a link, a FIFO, a
    device or a directory, and for more than MAX_ATTACHMENT bytes."""
    if path is None:
        content = cli.stdin("give --file a file", MAX_ATTACHMENT + 1)
        if len(content) > MAX_ATTACHMENT:
            raise Refusal(f"refused: stdin holds over the {MAX_ATTACHMENT} bytes a report may take")
        return content
    try:
        descriptor = safefiles.regular(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as error:
        if error.errno not in (errno.ELOOP, errno.EINVAL):  # a link, or fstat finds no regular file
            raise
        raise Refusal(
            "refused: ",
            Written(str(path)),
            " is not a regular file (a link, a FIFO, a device or a directory)",
        ) from None
    with os.fdopen(descriptor, "rb") as file:
        content = file.read(MAX_ATTACHMENT + 1)
    if len(content) > MAX_ATTACHMENT:
        raise Refusal(
            "refused: ", Written(str(path)), f" is over the {MAX_ATTACHMENT} bytes a report may take"
        )
    return content


def _report(connection: sqlite3.Connection, ident: str) -> sqlite3.Row:
    row = connection.execute("SELECT * FROM reports WHERE id = ?", (ident,)).fetchone()
    if row is None:
        raise Refusal("refused: no report ", Written(ident))
    return row


def sections(row: sqlite3.Row) -> list[str]:
    """The blob refs of a report's sections, in their order."""
    return json.loads(row["sections"])


def attachments(connection: sqlite3.Connection, ident: str) -> list[sqlite3.Row]:
    return connection.execute(
        "SELECT attachments.* FROM attachments JOIN events USING (id) WHERE report_id = ?"
        " ORDER BY hlc, host, id",
        (ident,),
    ).fetchall()


def where(row: sqlite3.Row) -> str:
    """What a report is on: its PR and issue, or `-`."""
    return ", ".join(f"{name} #{row[name.lower()]}" for name in ("PR", "Issue") if row[name.lower()]) or "-"


def _show(root: Path, ident: str, zone: zoneinfo.ZoneInfo) -> list[str]:
    with closing(cache.refresh(root)) as connection:
        row, attached = _report(connection, ident), attachments(connection, ident)
    lines = [
        f"{row['kind']}: {row['title']}",
        f"{row['lane'] or 'root'}, {where(row)}, opened {log.local(row['created_at'], zone)}",
    ]
    for number, section in enumerate(sections(row), 1):
        lines += ["", f"## Section {number}", *now.text(root, section).splitlines()]
    lines += ["", "## Attachments" if attached else "No attachments."]
    for item in attached:
        caption = f"  {item['caption']}" if item["caption"] else ""
        lines.append(f"{item['name']}  {item['mime']}  {item['bytes']} bytes  {item['blob']}{caption}")
    return lines


def _list(root: Path, lane: str | None, kind: str | None, zone: zoneinfo.ZoneInfo) -> list[str]:
    with closing(cache.refresh(root)) as connection:
        rows = listed(connection, lane, kind)
    return [
        f"{row['id']}  {row['kind']}  {row['lane'] or 'root'}  {log.local(row['updated_at'], zone)}"
        f"  {row['title']}"
        for row in rows
    ]


def listed(
    connection: sqlite3.Connection, lane: str | None = None, kind: str | None = None
) -> list[sqlite3.Row]:
    """The reports of `lane` and of `kind`, each when given, the latest updated first."""
    clauses = [f"{column} = ?" for column, value in (("lane", lane), ("kind", kind)) if value is not None]
    filters = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    values = [value for value in (lane, kind) if value is not None]
    return connection.execute(
        f"SELECT * FROM reports {filters} ORDER BY updated_at DESC, id DESC", values
    ).fetchall()


# The `reports` and `attachments` tables and the reports' rows of `search`, projected from the events (DESIGN
# §3): the title and each section one row, which the Reports page joins per report.
def _section(connection: sqlite3.Connection, ident: str, section: str) -> None:
    """Index report `ident`'s `section`, a blob ref; one whose blob is not here yet (it syncs apart from its
    event) waits in `unindexed` for the refresh that finds it (`arrived`)."""
    try:
        text = blobs.text_of(connection.root, section)
    except (blobs.BlobError, OSError):
        connection.execute("INSERT INTO unindexed VALUES (?, ?)", (ident, section))
    else:
        cachesearch.index(connection, [("report", ident, text)])


def arrived(connection: sqlite3.Connection) -> None:
    """Index each section in `unindexed` whose blob is here now, so the cache holds what a rebuild gives."""
    for rowid, ident, section in connection.execute("SELECT rowid, * FROM unindexed").fetchall():
        connection.execute("DELETE FROM unindexed WHERE rowid = ?", (rowid,))
        _section(connection, ident, section)


def _opened(connection: sqlite3.Connection, event: dict) -> None:
    data = event.get("data") if isinstance(event.get("data"), dict) else {}
    title = lanes.as_text(data.get("title"))
    connection.execute(
        "INSERT OR REPLACE INTO reports(id, kind, title, pr, issue, lane, sections, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,'[]',?,?)",
        (
            event["id"],
            lanes.as_text(data.get("kind")),
            title,
            lanes.as_int(data.get("pr")),
            lanes.as_int(data.get("issue")),
            lanes.as_text(data.get("lane")),
            *[lanes.as_text(event.get("ts"))] * 2,
        ),
    )
    cachesearch.index(connection, [("report", event["id"], title or "")])


def _appended(connection: sqlite3.Connection, event: dict) -> None:
    data = event.get("data") if isinstance(event.get("data"), dict) else {}
    ident, section = lanes.as_text(data.get("report")), lanes.as_text(data.get("section"))
    row = connection.execute("SELECT sections FROM reports WHERE id = ?", (ident,)).fetchone()
    if row is None or section is None:  # a synced line's: foreign input
        return
    connection.execute(
        "UPDATE reports SET sections = ?, updated_at = ? WHERE id = ?",
        (json.dumps([*json.loads(row["sections"]), section]), lanes.as_text(event.get("ts")), ident),
    )
    _section(connection, ident, section)


def _attached(connection: sqlite3.Connection, event: dict) -> None:
    data = event.get("data") if isinstance(event.get("data"), dict) else {}
    ident = lanes.as_text(data.get("report"))
    if not connection.execute(
        "UPDATE reports SET updated_at = ? WHERE id = ?", (lanes.as_text(event.get("ts")), ident)
    ).rowcount:
        return
    connection.execute(
        "INSERT OR REPLACE INTO attachments(id, report_id, name, mime, blob, bytes, caption)"
        " VALUES (?,?,?,?,?,?,?)",
        (
            event["id"],
            ident,
            *(lanes.as_text(data.get(key)) for key in ("name", "mime", "blob")),
            lanes.as_int(data.get("bytes")),
            lanes.as_text(data.get("caption")),
        ),
    )


cacheingest.PROJECTIONS.update(
    {"report.opened": _opened, "report.appended": _appended, "report.attached": _attached}
)
