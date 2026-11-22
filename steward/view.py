"""`steward view`: the read-only viewer v1 (DESIGN §4, decision 7) on Python's `http.server`.

It listens on 127.0.0.1 only, answers GET alone, and reads the cache through a `mode=ro` connection, so no
page can write. Pages are rendered on the server with one inline stylesheet and show what `steward now` and
`steward log` compute, every piece of text HTML-escaped and every time in the project's time zone. A page
reloads itself when its `/api/version` changes: the bytes of log the cache has ingested, every text its
render reads through `now.text`, and, for the pages that show them, the report sections still waiting for
their blob, the checks project.toml declares and its watchers' state.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import html
import http.server
import json
import os
import sqlite3
import sys
import urllib.parse
import zoneinfo
from collections.abc import Iterable, Mapping
from pathlib import Path

from steward import cache, clock, config, events, lanes, log, now, report, watch
from steward.dispatch import parts
from steward.project import resolve

HOST = "127.0.0.1"
PORT = 8765
LOG_ROWS = 1000  # the Log page shows at most this many of the matching events, the latest
NAV = (("/", "Now"), ("/lanes", "Lanes"), ("/reports", "Reports"), ("/log", "Log"), ("/monitors", "Monitors"))
LANE_GROUPS = {
    "Live": now.LIVE,
    "Exited": ("exited",),
    "Settled": ("done", "failed"),
    "Stopped": ("stopped",),
    "Parked": ("parked",),
    "Retired": ("retired",),
}
LOG_FILTERS = ("host", "actor", "kind", "subject", "since")
WATCHER_PAGES = ("/", "/monitors")  # the pages that show watcher state, so reload on a watcher's beat

STYLE = """
:root { color-scheme: light dark; --fg: #1d1d1f; --bg: #fbfbfa; --muted: #6b6b70; --line: #e2e2e0;
  --accent: #2f5fb3; --panel: #f1f1ee; }
@media (prefers-color-scheme: dark) { :root { --fg: #e6e6e3; --bg: #18181a; --muted: #9a9aa0;
  --line: #333336; --accent: #8ab0f0; --panel: #222225; } }
body { margin: 0; font: 15px/1.45 system-ui, sans-serif; color: var(--fg); background: var(--bg); }
nav { display: flex; gap: 1.25rem; padding: 0.75rem 1rem; border-bottom: 1px solid var(--line); }
nav strong { margin-right: auto; }
main { padding: 0 1rem 2rem; max-width: 80rem; }
a { color: var(--accent); }
h1 { font-size: 1.4rem; } h2 { font-size: 1.1rem; margin-top: 1.75rem; }
table { border-collapse: collapse; width: 100%; }
th, td { text-align: left; vertical-align: top; padding: 0.3rem 0.6rem 0.3rem 0;
  border-bottom: 1px solid var(--line); overflow-wrap: anywhere; }
th { color: var(--muted); font-weight: 600; }
pre { background: var(--panel); padding: 0.75rem; white-space: pre-wrap; overflow-wrap: anywhere; }
.muted { color: var(--muted); }
form { display: flex; flex-wrap: wrap; gap: 0.5rem; align-items: end; }
label { display: flex; flex-direction: column; font-size: 0.85rem; color: var(--muted); }
""".strip()
SCRIPT = """
const seen = document.documentElement.dataset.version;
setInterval(async () => {
  try {
    const page = encodeURIComponent(location.pathname);
    const response = await fetch("/api/version?page=" + page, {cache: "no-store"});
    if ((await response.json()).version !== seen) location.reload();
  } catch (error) {}
}, 5000);
""".strip()


def _source(text: str) -> str:
    return "'sha256-" + base64.b64encode(hashlib.sha256(text.encode()).digest()).decode() + "'"


# Escaping is what keeps a lane's text inert; this policy also refuses any script or style but these two.
POLICY = (
    f"default-src 'none'; style-src {_source(STYLE)}; script-src {_source(SCRIPT)}; connect-src 'self'; "
    "form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
)


class Html(str):
    """Markup already escaped: the one kind of text `_html` passes through unchanged."""


class NotFound(Exception):
    pass


def _html(value: object) -> str:
    return value if isinstance(value, Html) else html.escape(str(value))


def _link(href: str, text: object) -> Html:
    return Html(f'<a href="{html.escape(href)}">{_html(text)}</a>')


def _lane_link(lane: str) -> Html:
    return _link("/lanes/" + urllib.parse.quote(lane, safe=""), lane)


def _report_link(ident: str) -> Html:
    return _link("/reports/" + urllib.parse.quote(ident, safe=""), ident)


def _table(headers: Iterable[str], rows: Iterable[Iterable[object]]) -> Html:
    body = "".join("<tr>" + "".join(f"<td>{_html(cell)}</td>" for cell in row) + "</tr>" for row in rows)
    if not body:
        return Html("<p class=muted>none</p>")
    head = "".join(f"<th>{_html(header)}</th>" for header in headers)
    return Html(f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>")


class Viewer(http.server.ThreadingHTTPServer):
    """The viewer of one project: its pages read the cache, never the logs, and never write."""

    def __init__(self, root: Path, environ: Mapping[str, str], port: int):
        self.root, self.environ = root, environ
        self.zone = zoneinfo.ZoneInfo(config.load(root).timezone)
        cache.refresh(root).close()  # so the cache exists; commands and watchers keep it current
        super().__init__((HOST, port), Handler)
        port = self.server_address[1]
        # A page only for a request that names this server: a DNS-rebound name never reaches one.
        self.hosts = {f"{HOST}:{port}", f"localhost:{port}"}

    def connect(self) -> sqlite3.Connection:
        """The viewer's one way into the cache: read-only by construction."""
        return cache.connect(self.root, readonly=True)

    def local(self, ts: object) -> str:
        return log.local(ts, self.zone) if ts else "-"


class Handler(http.server.BaseHTTPRequestHandler):
    server: Viewer

    def __getattr__(self, name: str):
        # `http.server` looks up `do_<METHOD>`, so this answers every method but GET, whatever its name.
        if name.startswith("do_"):
            return self._not_allowed
        raise AttributeError(name)

    def _not_allowed(self) -> None:
        self.close_connection = True  # a request body was never read
        self._send(405, "text/plain", b"steward view answers GET only\n", {"Allow": "GET"})

    def do_GET(self) -> None:
        if self.headers.get("Host") not in self.server.hosts:
            self._send(403, "text/plain", b"steward view answers requests for 127.0.0.1 only\n")
            return
        url = urllib.parse.urlsplit(self.path)
        query = {key: values[-1] for key, values in urllib.parse.parse_qs(url.query).items()}
        try:
            with contextlib.closing(self.server.connect()) as connection:
                if url.path == "/api/version":
                    *_, version = self._render(connection, query.get("page", ""), {})
                    self._send(200, "application/json", json.dumps({"version": version}).encode())
                    return
                status, title, body, version = self._render(connection, url.path, query)
        except (*log.ERRORS, ValueError) as error:
            status, title, version = 500, "Error", "-"
            body = Html(f"<p>The cache could not be read: {_html(log.recordable(*parts(error)))}</p>")
        self._send(
            status, "text/html", self._document(title, body, version), {"Content-Security-Policy": POLICY}
        )

    def _render(
        self, connection: sqlite3.Connection, path: str, query: dict[str, str]
    ) -> tuple[int, str, Html, str]:
        """The page at `path`: its status, title, body and version, which changes whenever what it shows does.
        The version is the bytes of log ingested; every text the render read through `now.text`, as read,
        since a blob syncs apart from its event; on the Reports page, the sections waiting for their blob,
        which a refresh indexes without a byte of log (`report.arrived`); on the Now page, the checks
        project.toml declares, of which it lists those failing, and its Lane budget's slots in use, floor and
        whether `lane start` refuses, never the memory available, which changes on every look; and, if it
        shows them, this host's watcher files, a group's runner's for each group project.toml declares, and
        whether each watcher runs (every watcher tick saves a new beat, so another page would reload on each;
        one that ended beats no more).
        All but the texts are read before the render, so a change during it reloads the page."""
        offsets = connection.execute("SELECT coalesce(sum(offset), 0) FROM files").fetchone()[0]
        root = self.server.root
        shown: list[object] = []
        if path == "/reports":
            shown.append(connection.execute("SELECT count(*) FROM unindexed").fetchone()[0])
        if path == "/":
            project = config.load(root)
            (slots, *_), refused = now.budget(project, connection)
            shown.append(
                [[check.name for check in project.checks], slots, project.min_available_mb, bool(refused)]
            )
        if path in WATCHER_PAGES:
            rows = {row["name"]: tuple(row) for row in connection.execute("SELECT * FROM monitors")}
            shown.append(
                [(name, rows.get(name), watch.running(root, name)) for name in watch.instances(root)]
            )
        texts: list[str] = []
        token = now.SHOWN.set(texts)
        status = 200
        try:
            title, body = self._page(connection, path, query)
        except NotFound:
            status, title, body = 404, "Not found", Html(f"<p>No page {_html(path)}.</p>")
        except log.UsageError as error:
            status, title, body = 400, "Bad filter", Html(f"<p>{_html(error)}</p>")
        finally:
            now.SHOWN.reset(token)
        shown.append(texts)
        return status, title, body, f"{offsets}-{hashlib.sha256(json.dumps(shown).encode()).hexdigest()[:12]}"

    def _page(self, connection: sqlite3.Connection, path: str, query: dict[str, str]) -> tuple[str, Html]:
        if path == "/":
            return "Now", self._now(connection)
        if path == "/lanes":
            return "Lanes", self._lanes(connection)
        if path.startswith("/lanes/"):
            lane = urllib.parse.unquote(path.removeprefix("/lanes/"))
            return lane, self._lane(connection, lane)
        if path == "/reports":
            return "Reports", self._reports(connection, query.get("q", "").strip())
        if path.startswith("/reports/"):
            ident = urllib.parse.unquote(path.removeprefix("/reports/"))
            return ident, self._report(connection, ident)
        if path == "/log":
            return "Log", self._log(connection, query)
        if path == "/monitors":
            return "Monitors", self._monitors(connection)
        raise NotFound

    def _now(self, connection: sqlite3.Connection) -> Html:
        found = now.sections(self.server.root, connection, self.server.zone, self.server.environ)
        parts = []
        for title, lines in found.items():
            items = []
            for line in lines:
                first, gap, rest = line.partition(" ")
                lead = _lane_link(first) if first.startswith("lane_") else first
                items.append(f"<li>{_html(lead)}{_html(gap + rest)}</li>")
            parts.append(f"<h2>{_html(title)}</h2><ul>{''.join(items) or '<li class=muted>none</li>'}</ul>")
        return Html("".join(parts))

    def _lanes(self, connection: sqlite3.Connection) -> Html:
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
                        self.server.local(row["started_at"]),
                        self.server.local(row["done_at"]),
                        Html(" ".join(reports.get(row["id"], ()))) or "-",
                    )
                    for row in rows
                    if row["status"] in statuses
                ),
            )
            parts.append(f"<h2>{_html(title)}</h2>{table}")
        return Html("".join(parts))

    def _lane(self, connection: sqlite3.Connection, lane: str) -> Html:
        row = connection.execute("SELECT * FROM lanes WHERE id = ?", (lane,)).fetchone()
        if row is None:
            raise NotFound
        local = self.server.local
        facts = _table(
            ("", ""),
            (
                ("Kind", row["kind"] or "-"),
                ("Status", row["status"] + (f", {row['outcome']}" if row["outcome"] else "")),
                ("Where", now.where(row)),
                ("Issue", f"#{row['issue']}" if row["issue"] else "-"),
                ("Backend and agent", f"{row['backend'] or '-'}, {row['agent'] or '-'} {row['model'] or ''}"),
                ("Started", local(row["started_at"])),
                ("Done", local(row["done_at"])),
                ("Retired", local(row["retired_at"])),
            ),
        )
        parts = [facts]
        if row["summary"]:
            parts.append(f"<h2>Report</h2><pre>{_html(now.text(self.server.root, row['summary']))}</pre>")
        parts.append(f"<h2>Brief</h2><pre>{_html(now.text(self.server.root, row['spec_blob']))}</pre>")
        listed = events.parsed(row["rules"])  # a synced lane.started's: foreign input
        rules = [rule for rule in listed if isinstance(rule, dict)] if isinstance(listed, list) else []
        parts.append("<h2>Rule snippets</h2>")
        for rule in rules:
            name = rule.get("name") or "-"
            parts.append(
                f"<h3>{_html(name)}</h3><pre>{_html(now.text(self.server.root, rule.get('blob')))}</pre>"
            )
        if not rules:
            parts.append("<p class=muted>none</p>")
        parts.append("<h2>Events</h2>")
        parts.append(self._events(cache.query(connection, subject=lanes.subject(lane), fenced=True)))
        return Html("".join(parts))

    def _reports(self, connection: sqlite3.Connection, terms: str) -> Html:
        rows = report.listed(connection)
        if not cache.has_search(connection):
            form = Html("<p class=muted>Search needs SQLite's FTS5, which this SQLite lacks.</p>")
        else:
            form = Html(
                f'<form method="get" action="/reports"><label>search<input name="q" value="{_html(terms)}">'
                "</label><button>Search</button></form>"
            )
            if terms:
                # A report holds every piece, each in its title or any section. Each whitespace piece of the
                # query, `searchable` as the indexed text is, NUL dropped and `"` doubled, is one phrase, so
                # FTS5's tokenizer alone splits it into words, and no text a viewer sends is FTS5 syntax. A
                # piece FTS5 finds no word in (`-`) asks for nothing: it is an empty phrase, which matches no
                # row, not even a temp FTS5 table's one row holding the query, tokenized as `search` is.
                query = cache.searchable(terms.replace("\0", ""))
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
                    self.server.local(row["updated_at"]),
                )
                for row in rows
            ),
        )
        return Html(f"{form}{table}")

    def _report(self, connection: sqlite3.Connection, ident: str) -> Html:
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
                ("Opened", self.server.local(row["created_at"])),
                ("Updated", self.server.local(row["updated_at"])),
            ),
        )
        parts = [facts, "<h2>Sections</h2>"]
        for section in report.sections(row):
            parts.append(f"<pre>{_html(now.text(self.server.root, section))}</pre>")
        if not report.sections(row):
            parts.append("<p class=muted>none</p>")
        attached = (
            (item["name"], item["mime"], item["bytes"], item["caption"] or "-")
            for item in report.attachments(connection, ident)
        )
        parts.append(f"<h2>Attachments</h2>{_table(('Name', 'Mime', 'Bytes', 'Caption'), attached)}")
        return Html("".join(parts))

    def _log(self, connection: sqlite3.Connection, query: dict[str, str]) -> Html:
        values = {name: query.get(name, "").strip() for name in LOG_FILTERS}
        inputs = "".join(
            f'<label>{name}<input name="{name}" value="{_html(values[name])}"></label>'
            for name in LOG_FILTERS
        )
        form = f'<form method="get" action="/log">{inputs}<button>Filter</button></form>'
        filters = {name: values[name] or None for name in LOG_FILTERS}
        if filters["since"]:
            filters["since"] = log.parse_since(
                filters["since"], clock.now(self.server.environ), self.server.zone
            )
        rows = cache.query(connection, **filters, fenced=True)
        shown = rows[: -LOG_ROWS - 1 : -1]  # the latest first
        note = f"{len(rows)} events, newest first" + (
            f"; the latest {LOG_ROWS} shown" if len(rows) > LOG_ROWS else ""
        )
        hint = "since takes a duration back (90m, 2h, 1d) or a date or time in the project's time zone"
        return Html(f"{form}<p class=muted>{_html(hint)}</p><p>{_html(note)}</p>{self._events(shown)}")

    def _events(self, rows: Iterable[sqlite3.Row]) -> Html:
        return _table(
            ("Time", "Host", "Actor", "Kind", "Subject", "Text"),
            (log.fields(row, self.server.zone) for row in rows),
        )

    def _monitors(self, connection: sqlite3.Connection) -> Html:
        local = self.server.local
        known = {row["name"]: dict(row) for row in connection.execute("SELECT * FROM monitors")}
        watchers = _table(
            ("Watcher", "State", "Host", "Pid", "Started", "Last beat", "Last event"),
            (
                (
                    name,
                    "running" if watch.running(self.server.root, name) else "stopped",
                    row.get("host") or "-",
                    row.get("pid") or "-",
                    local(row.get("started_at")),
                    local(row.get("last_beat")),
                    row.get("last_event") or "-",
                )
                # Every one, as doctor names them: one that never ran here has no file (#174).
                for name in watch.instances(self.server.root)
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

    def _document(self, title: str, body: Html, version: str) -> bytes:
        nav = "".join(_link(href, name) for href, name in NAV)
        project = self.server.root.name
        return (
            f'<!doctype html><html lang="en" data-version="{_html(version)}"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            f"<title>{_html(title)} · {_html(project)}</title><style>{STYLE}</style></head>"
            f"<body><nav><strong>{_html(project)}</strong>{nav}</nav><main><h1>{_html(title)}</h1>{body}</main>"
            f"<script>{SCRIPT}</script></body></html>"
        ).encode()

    def _send(self, status: int, kind: str, body: bytes, headers: Mapping[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", f"{kind}; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
        pass  # a page polls /api/version every 5 s; errors are still logged


def configure(parser: argparse.ArgumentParser) -> None:
    parser.description = (
        "Serve the project's Now, Lanes, Reports, Log and Monitors pages on 127.0.0.1, read-only, and print "
        "the URL. The pages read the cache as steward's commands and watchers keep it, and reload when it "
        "changes. Times are shown in the project's time zone. Stop it with Ctrl-C."
    )
    parser.add_argument(
        "--port",
        type=int,
        default=PORT,
        metavar="<n>",
        help=f"the port to listen on (default {PORT}; 0 picks one)",
    )


def run(args: argparse.Namespace) -> int:
    environ = dict(os.environ)
    try:
        root = resolve(args.project, environ, Path.cwd()).root
        viewer = Viewer(root, environ, args.port)
    except (*log.ERRORS, ValueError, OverflowError) as error:  # OverflowError: a port beyond 0-65535
        print(log.inert(f"steward view: {log.recordable(*parts(error))}"), file=sys.stderr)
        return 1
    print(f"http://{HOST}:{viewer.server_address[1]}/", flush=True)
    with viewer, contextlib.suppress(KeyboardInterrupt):
        viewer.serve_forever()
    return 0
