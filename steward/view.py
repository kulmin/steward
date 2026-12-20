"""`steward view`: the read-only viewer v1 (DESIGN §4, decision 7) on Python's `http.server`.

It listens on 127.0.0.1 only, answers GET alone, and reads the cache through a `mode=ro` connection, so no
page can write. Pages are rendered on the server with one inline stylesheet and show what `steward now` and
`steward log` compute, every piece of text HTML-escaped and every time in the project's time zone. A page
reloads itself when its `/api/version` changes: the bytes of log the cache has ingested, every text its
render reads through `now.text`, and, for the pages that show them, the report sections still waiting for
their blob, the checks project.toml declares and its watchers' state.

This module is the command, the server and the document every page is served in; the pages themselves,
and what each one's version follows, are in `viewpages.py`.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import http.server
import json
import os
import sqlite3
import sys
import urllib.parse
import zoneinfo
from collections.abc import Mapping
from pathlib import Path

from steward import cache, config, log
from steward.project import resolve, working_dir
from steward.refusals import parts
from steward.viewpages import Html, escaped, link, render

HOST = "127.0.0.1"
PORT = 8765
NAV = (("/", "Now"), ("/lanes", "Lanes"), ("/reports", "Reports"), ("/log", "Log"), ("/monitors", "Monitors"))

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
                    *_, version = render(self.server, connection, query.get("page", ""), {})
                    self._send(200, "application/json", json.dumps({"version": version}).encode())
                    return
                status, title, body, version = render(self.server, connection, url.path, query)
        except (*log.ERRORS, ValueError) as error:
            status, title, version = 500, "Error", "-"
            body = Html(f"<p>The cache could not be read: {escaped(log.recordable(*parts(error)))}</p>")
        self._send(
            status, "text/html", self._document(title, body, version), {"Content-Security-Policy": POLICY}
        )

    def _document(self, title: str, body: Html, version: str) -> bytes:
        nav = "".join(link(href, name) for href, name in NAV)
        project = self.server.root.name
        return (
            f'<!doctype html><html lang="en" data-version="{escaped(version)}"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            f"<title>{escaped(title)} · {escaped(project)}</title><style>{STYLE}</style></head>"
            f"<body><nav><strong>{escaped(project)}</strong>{nav}</nav><main><h1>{escaped(title)}</h1>{body}</main>"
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
        root = resolve(args.project, environ, working_dir()).root
        viewer = Viewer(root, environ, args.port)
    except (*log.ERRORS, ValueError, OverflowError) as error:  # OverflowError: a port beyond 0-65535
        print(log.inert(f"steward view: {log.recordable(*parts(error))}"), file=sys.stderr)
        return 1
    print(f"http://{HOST}:{viewer.server_address[1]}/", flush=True)
    with viewer, contextlib.suppress(KeyboardInterrupt):
        viewer.serve_forever()
    return 0
