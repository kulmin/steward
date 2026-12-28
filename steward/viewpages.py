"""The pages of `steward view`: what each one shows, and the version it reloads on.

Each page reads the cache through the viewer's read-only connection and returns its body as `Html`, every
piece of text in it escaped. `render` is the page at a path, with its status, title and version; `view.py`
serves it in the document every page shares.
"""

from __future__ import annotations

import hashlib
import html
import json
import sqlite3
import urllib.parse
from collections.abc import Iterable
from typing import TYPE_CHECKING

from steward import (
    cache,
    cachesearch,
    clock,
    config,
    inboxack,
    lanemodel,
    lanes,
    log,
    now,
    report,
    shapes,
    watch,
)

if TYPE_CHECKING:  # which imports this module
    from steward.view import Viewer

LOG_ROWS = 1000  # the Log page shows at most this many of the matching events, the latest
LANE_GROUPS = {
    "Live": now.LIVE,
    "Exited": ("exited",),
    "Settled": inboxack.SETTLED,
    "Stopped": ("stopped",),
    "Parked": ("parked",),
    "Retired": ("retired",),
}
LOG_FILTERS = ("host", "actor", "kind", "subject", "since")
WATCHER_PAGES = ("/", "/monitors")  # the pages that show watcher state, so reload on a watcher's beat


class Html(str):
    """Markup already escaped: the one kind of text `escaped` passes through unchanged."""


class NotFound(Exception):
    pass


def escaped(value: object) -> str:
    return value if isinstance(value, Html) else html.escape(str(value))


def link(href: str, text: object) -> Html:
    return Html(f'<a href="{html.escape(href)}">{escaped(text)}</a>')


def _lane_link(lane: str) -> Html:
    return link("/lanes/" + urllib.parse.quote(lane, safe=""), lane)


def _report_link(ident: str) -> Html:
    return link("/reports/" + urllib.parse.quote(ident, safe=""), ident)


def _table(headers: Iterable[str], rows: Iterable[Iterable[object]]) -> Html:
    body = "".join("<tr>" + "".join(f"<td>{escaped(cell)}</td>" for cell in row) + "</tr>" for row in rows)
    if not body:
        return Html("<p class=muted>none</p>")
    head = "".join(f"<th>{escaped(header)}</th>" for header in headers)
    return Html(f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>")


def render(
    viewer: Viewer, connection: sqlite3.Connection, path: str, query: dict[str, str]
) -> tuple[int, str, Html, str]:
    """The page at `path`: its status, title, body and version, which changes whenever what it shows does.
    The version is the bytes of log ingested; every text the render read through `now.text`, as read,
    since a blob syncs apart from its event; on the Reports page, the sections waiting for their blob,
    which a refresh indexes without a byte of log (`report.arrived`); on the Now page, the checks
    project.toml declares, of which it lists those failing, and its Lane budget but the memory
    available, which changes on every look, with whether `lane start` refuses, and the lanes an ack left
    unretired; and, if it shows them, this host's watcher files, a group's runner's for each group
    project.toml declares, and whether each watcher runs (every watcher tick saves a new beat, so another
    page would reload on each; one that ended beats no more).
    All but the texts are read before the render, so a change during it reloads the page."""
    offsets = connection.execute("SELECT coalesce(sum(offset), 0) FROM files").fetchone()[0]
    root = viewer.root
    shown: list[object] = []
    if path == "/reports":
        shown.append(connection.execute("SELECT count(*) FROM unindexed").fetchone()[0])
    if path == "/":
        project = config.load(root)
        (*limits, _), refused = now.budget(project, connection, viewer.environ)
        shown += [[check.name for check in project.checks], limits, bool(refused)]
        shown.append(inboxack.unretired(root, connection))
    if path in WATCHER_PAGES:
        rows = {row["name"]: tuple(row) for row in connection.execute("SELECT * FROM monitors")}
        shown.append([(name, rows.get(name), watch.running(root, name)) for name in watch.instances(root)])
    texts: list[str] = []
    token = now.SHOWN.set(texts)
    status = 200
    try:
        title, body = _page(viewer, connection, path, query)
    except NotFound:
        status, title, body = 404, "Not found", Html(f"<p>No page {escaped(path)}.</p>")
    except log.UsageError as error:
        status, title, body = 400, "Bad filter", Html(f"<p>{escaped(error)}</p>")
    finally:
        now.SHOWN.reset(token)
    shown.append(texts)
    return status, title, body, f"{offsets}-{hashlib.sha256(json.dumps(shown).encode()).hexdigest()[:12]}"


def _page(
    viewer: Viewer, connection: sqlite3.Connection, path: str, query: dict[str, str]
) -> tuple[str, Html]:
    if path == "/":
        return "Now", _now(viewer, connection)
    if path == "/lanes":
        return "Lanes", _lanes(viewer, connection)
    if path.startswith("/lanes/"):
        lane = urllib.parse.unquote(path.removeprefix("/lanes/"))
        return lane, _lane(viewer, connection, lane)
    if path == "/reports":
        return "Reports", _reports(viewer, connection, query.get("q", "").strip())
    if path.startswith("/reports/"):
        ident = urllib.parse.unquote(path.removeprefix("/reports/"))
        return ident, _report(viewer, connection, ident)
    if path == "/log":
        return "Log", _log(viewer, connection, query)
    if path == "/monitors":
        return "Monitors", _monitors(viewer, connection)
    raise NotFound


def _now(viewer: Viewer, connection: sqlite3.Connection) -> Html:
    found = now.sections(viewer.root, connection, viewer.zone, viewer.environ)
    parts = []
    for title, lines in found.items():
        items = []
        for line in lines:
            first, gap, rest = line.partition(" ")
            lead = _lane_link(first) if first.startswith("lane_") else first
            items.append(f"<li>{escaped(lead)}{escaped(gap + rest)}</li>")
        parts.append(f"<h2>{escaped(title)}</h2><ul>{''.join(items) or '<li class=muted>none</li>'}</ul>")
    return Html("".join(parts))


def _lanes(viewer: Viewer, connection: sqlite3.Connection) -> Html:
    rows = connection.execute("SELECT * FROM lanes ORDER BY started_at DESC, id").fetchall()
    reports: dict[str, list[Html]] = {}
    for found in reversed(report.listed(connection)):
        reports.setdefault(found["lane"], []).append(_report_link(found["id"]))
    parts = []
    for title, statuses in LANE_GROUPS.items():
        table = _table(
            ("Lane", "Kind", "Status", "Where", "Started", "Done", "Reports"),
            (
                (
                    _lane_link(row["id"]),
                    row["kind"] or "-",
                    row["status"],
                    now.where(row),
                    viewer.local(row["started_at"]),
                    viewer.local(row["done_at"]),
                    Html(" ".join(reports.get(row["id"], ()))) or "-",
                )
                for row in rows
                if row["status"] in statuses
            ),
        )
        parts.append(f"<h2>{escaped(title)}</h2>{table}")
    return Html("".join(parts))


def _lane(viewer: Viewer, connection: sqlite3.Connection, lane: str) -> Html:
    row = connection.execute("SELECT * FROM lanes WHERE id = ?", (lane,)).fetchone()
    if row is None:
        raise NotFound
    local = viewer.local
    facts = _table(
        ("", ""),
        (
            ("Kind", row["kind"] or "-"),
            ("Status", row["status"] + (f", {row['outcome']}" if row["outcome"] else "")),
            ("Where", now.where(row)),
            ("Issue", f"#{row['issue']}" if row["issue"] else "-"),
            ("Backend and agent", f"{row['backend'] or '-'}, {row['agent'] or '-'}"),
            ("Model and effort", lanemodel.shown(row)),
            ("Started", local(row["started_at"])),
            ("Done", local(row["done_at"])),
            ("Retired", local(row["retired_at"])),
        ),
    )
    parts = [facts]
    if row["summary"]:
        parts.append(f"<h2>Report</h2><pre>{escaped(now.text(viewer.root, row['summary']))}</pre>")
    parts.append(f"<h2>Brief</h2><pre>{escaped(now.text(viewer.root, row['spec_blob']))}</pre>")
    listed = shapes.parsed(row["rules"])  # a synced lane.started's: foreign input
    rules = [rule for rule in listed if isinstance(rule, dict)] if isinstance(listed, list) else []
    parts.append("<h2>Rule snippets</h2>")
    for rule in rules:
        name = rule.get("name") or "-"
        parts.append(f"<h3>{escaped(name)}</h3><pre>{escaped(now.text(viewer.root, rule.get('blob')))}</pre>")
    if not rules:
        parts.append("<p class=muted>none</p>")
    parts.append("<h2>Events</h2>")
    parts.append(_events(viewer, cache.query(connection, subject=lanes.subject(lane), fenced=True)))
    return Html("".join(parts))


def _reports(viewer: Viewer, connection: sqlite3.Connection, terms: str) -> Html:
    rows = report.listed(connection)
    if not cachesearch.has_search(connection):
        form = Html("<p class=muted>Search needs SQLite's FTS5, which this SQLite lacks.</p>")
    else:
        form = Html(
            f'<form method="get" action="/reports"><label>search<input name="q" value="{escaped(terms)}">'
            "</label><button>Search</button></form>"
        )
        if terms:
            # A report holds every piece, each in its title or any section. Each whitespace piece of the
            # query, `searchable` as the indexed text is, NUL dropped and `"` doubled, is one phrase, so
            # FTS5's tokenizer alone splits it into words, and no text a viewer sends is FTS5 syntax. A
            # piece FTS5 finds no word in (`-`) asks for nothing: it is an empty phrase, which matches no
            # row, not even a temp FTS5 table's one row holding the query, tokenized as `search` is.
            query = cachesearch.searchable(terms.replace("\0", ""))
            connection.execute("CREATE VIRTUAL TABLE temp.query USING fts5(text)")
            connection.execute("INSERT INTO temp.query VALUES (?)", (query,))
            found = None
            for piece in dict.fromkeys(query.split()):
                phrase = '"' + piece.replace('"', '""') + '"'
                if not connection.execute(
                    "SELECT 1 FROM temp.query WHERE query MATCH ?", (phrase,)
                ).fetchone():
                    continue
                refs = {
                    ref
                    for (ref,) in connection.execute(
                        "SELECT ref FROM search WHERE text MATCH ? AND kind = 'report'", (phrase,)
                    )
                }
                found = refs if found is None else found & refs
            rows = [row for row in rows if row["id"] in (found or ())]
    table = _table(
        ("Report", "Kind", "Title", "Lane", "On", "Updated"),
        (
            (
                _report_link(row["id"]),
                row["kind"] or "-",
                row["title"] or "-",
                _lane_link(row["lane"]) if row["lane"] else "root",
                report.where(row),
                viewer.local(row["updated_at"]),
            )
            for row in rows
        ),
    )
    return Html(f"{form}{table}")


def _report(viewer: Viewer, connection: sqlite3.Connection, ident: str) -> Html:
    row = connection.execute("SELECT * FROM reports WHERE id = ?", (ident,)).fetchone()
    if row is None:
        raise NotFound
    facts = _table(
        ("", ""),
        (
            ("Kind", row["kind"] or "-"),
            ("Title", row["title"] or "-"),
            ("Lane", _lane_link(row["lane"]) if row["lane"] else "root"),
            ("On", report.where(row)),
            ("Opened", viewer.local(row["created_at"])),
            ("Updated", viewer.local(row["updated_at"])),
        ),
    )
    parts = [facts, "<h2>Sections</h2>"]
    for section in report.sections(row):
        parts.append(f"<pre>{escaped(now.text(viewer.root, section))}</pre>")
    if not report.sections(row):
        parts.append("<p class=muted>none</p>")
    attached = (
        (item["name"], item["mime"], item["bytes"], item["caption"] or "-")
        for item in report.attachments(connection, ident)
    )
    parts.append(f"<h2>Attachments</h2>{_table(('Name', 'Mime', 'Bytes', 'Caption'), attached)}")
    return Html("".join(parts))


def _log(viewer: Viewer, connection: sqlite3.Connection, query: dict[str, str]) -> Html:
    values = {name: query.get(name, "").strip() for name in LOG_FILTERS}
    inputs = "".join(
        f'<label>{name}<input name="{name}" value="{escaped(values[name])}"></label>' for name in LOG_FILTERS
    )
    form = f'<form method="get" action="/log">{inputs}<button>Filter</button></form>'
    filters = {name: values[name] or None for name in LOG_FILTERS}
    if filters["since"]:
        filters["since"] = log.parse_since(filters["since"], clock.now(viewer.environ), viewer.zone)
    rows = cache.query(connection, **filters, fenced=True)
    shown = rows[: -LOG_ROWS - 1 : -1]  # the latest first
    note = f"{len(rows)} events, newest first" + (
        f"; the latest {LOG_ROWS} shown" if len(rows) > LOG_ROWS else ""
    )
    hint = "since takes a duration back (90m, 2h, 1d) or a date or time in the project's time zone"
    return Html(f"{form}<p class=muted>{escaped(hint)}</p><p>{escaped(note)}</p>{_events(viewer, shown)}")


def _events(viewer: Viewer, rows: Iterable[sqlite3.Row]) -> Html:
    return _table(
        ("Time", "Host", "Actor", "Kind", "Subject", "Text"),
        (log.fields(row, viewer.zone) for row in rows),
    )


def _monitors(viewer: Viewer, connection: sqlite3.Connection) -> Html:
    local = viewer.local
    known = {row["name"]: dict(row) for row in connection.execute("SELECT * FROM monitors")}
    watchers = _table(
        ("Watcher", "State", "Host", "Pid", "Started", "Last beat", "Last event"),
        (
            (
                name,
                "running" if watch.running(viewer.root, name) else "stopped",
                row.get("host") or "-",
                row.get("pid") or "-",
                local(row.get("started_at")),
                local(row.get("last_beat")),
                row.get("last_event") or "-",
            )
            # Every one, as doctor names them: one that never ran here has no file (#174).
            for name in watch.instances(viewer.root)
            for row in [known.get(name, {})]
        ),
    )
    expectations = _table(
        ("Expectation", "State", "Lane", "What", "Due", "Met", "Closed because"),
        (
            (
                row["id"],
                row["state"],
                _lane_link(row["lane"]) if row["lane"] else "-",
                row["what"],
                local(row["due_at"]),
                local(row["met_at"]),
                row["closed_reason"] or "-",
            )
            for row in connection.execute("SELECT * FROM expectations ORDER BY due_at DESC, id")
        ),
    )
    return Html(f"<h2>Watchers</h2>{watchers}<h2>Expectations</h2>{expectations}")
