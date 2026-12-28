"""`steward view`: the server on an ephemeral port in a thread, requests through `http.client`: who it
answers, that it never writes, its error page, the policy every page is served under, and the command.
What each page shows, and when it reloads, is in `test_viewpages.py`."""

import base64
import contextlib
import hashlib
import html
import http.client
import os
import re
import select
import signal
import sqlite3
import subprocess
import threading

import pytest
from helpers import CHECKOUT
from wording import GITHUB_TOKEN, WITHHELD

from steward import blobs, cache, lanes, safefiles
from steward.view import Viewer

T0 = "2026-10-17T00:30:00Z"  # 08:30 in Asia/Singapore
PAGES = ("/", "/lanes", "/reports", "/log", "/monitors")


@pytest.fixture
def serve(project):
    """Start a viewer on the project as its logs are now; every viewer started is stopped after the test."""
    started = []

    def start():
        viewer = Viewer(project, os.environ, 0)
        threading.Thread(target=viewer.serve_forever, args=(0.05,), daemon=True).start()
        started.append(viewer)
        return viewer

    yield start
    for viewer in started:
        viewer.shutdown()
        viewer.server_close()


def fetch(viewer, path, method="GET", host=None):
    connection = http.client.HTTPConnection(*viewer.server_address, timeout=10)
    try:
        connection.request(method, path, headers={"Host": host} if host else {})
        response = connection.getresponse()
        return response.status, dict(response.getheaders()), response.read().decode()
    finally:
        connection.close()


def at(ts):
    return {**os.environ, "STEWARD_CLOCK": ts}


def lane(root, ident, kind, data):
    lanes.append(root, ident, kind, data, at(T0), by="root")


def started(root, ident, spec="Deliver #8.", rules=()):
    rules = [{"name": name, "blob": blobs.put(root, text.encode())} for name, text in rules]
    data = {"lane": ident, "kind": "author", "backend": "plain", "branch": "s8-viewer"}
    lane(root, ident, "lane.started", {**data, "spec": blobs.put(root, spec.encode()), "rules": rules})


def test_the_viewer_listens_on_127_0_0_1_and_answers_only_get(serve):
    viewer = serve()
    assert viewer.server_address[0] == "127.0.0.1"
    for method in ("POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS", "BREW"):
        status, headers, _ = fetch(viewer, "/", method)
        assert (status, headers.get("Allow")) == (405, "GET"), method
    assert fetch(viewer, "/")[0] == 200
    # A name rebound to 127.0.0.1 is no way in from a web page either.
    assert fetch(viewer, "/", host="attacker.example")[0] == 403


def test_a_write_through_the_viewers_connection_fails(serve):
    with contextlib.closing(serve().connect()) as connection, pytest.raises(sqlite3.OperationalError):
        connection.execute("DELETE FROM events")


def test_a_cache_error_on_the_error_page_withholds_a_secret(serve, monkeypatch):
    # The error may name a synced host's log directory, whose name another host chose (#169).
    viewer = serve()

    def unreadable():
        raise OSError(f"cannot read local/logs/{GITHUB_TOKEN}/events.jsonl")

    monkeypatch.setattr(viewer, "connect", unreadable)
    status, _, body = fetch(viewer, "/")
    assert status == 500 and GITHUB_TOKEN not in body
    assert f"<p>The cache could not be read: {WITHHELD}withheld</p>" in body


def test_a_cache_sqlite_reads_as_no_database_shows_its_remedy(project, serve):
    # The viewer's read-only connection showed SQLite's words alone, with no path and no remedy (#253).
    viewer = serve()
    cache.path(project).write_text("the owner's notes\n")
    status, _, body = fetch(viewer, "/")
    assert status == 500
    said = f"{cache.path(project)} is no database SQLite can read (file is not a database)"
    assert html.escape(said) in body and html.escape(safefiles.CACHE_REMEDY) in body


@pytest.fixture(params=["empty", "1000 events"])
def fixture(request, project):
    if request.param == "1000 events":
        started(project, "lane_big")
        for number in range(998):
            lane(project, "lane_big", "lane.heartbeat", {"phase": f"step {number}"})
        lane(project, "lane_big", "lane.done", {"outcome": "succeeded", "body": "PR #9 at abc"})
    return request.param


def test_every_page_renders_on_an_empty_project_and_on_1000_events(fixture, serve):
    viewer = serve()
    pages = (*PAGES, "/lanes/lane_big") if fixture == "1000 events" else PAGES
    for path in pages:
        status, headers, body = fetch(viewer, path)
        assert status == 200, (path, body)
        assert headers["Content-Type"] == "text/html; charset=utf-8"
        # The policy admits the inline style and script the page serves, by the hash of each body as sent.
        for directive, tag in (("style-src", "style"), ("script-src", "script")):
            served = re.search(rf"<{tag}>(.*?)</{tag}>", body, re.DOTALL)[1]
            digest = base64.b64encode(hashlib.sha256(served.encode()).digest()).decode()
            assert f"{directive} 'sha256-{digest}'" in headers["Content-Security-Policy"], (path, tag)
    log = fetch(viewer, "/log")[2]
    if fixture == "empty":
        assert "0 events" in log
    else:
        assert "1000 events" in log and log.count("lane.heartbeat") == 998
        assert "PR #9 at abc" in fetch(viewer, "/lanes/lane_big")[2]


def test_steward_view_prints_its_url_and_serves_until_interrupted(project):
    process = subprocess.Popen(
        [CHECKOUT / "bin" / "steward", "view", "--port", "0"], cwd=project, stdout=subprocess.PIPE, text=True
    )
    try:
        assert select.select([process.stdout], [], [], 20)[0], "no URL printed"
        url = process.stdout.readline().strip()
        host, port = re.fullmatch(r"http://(127\.0\.0\.1):(\d+)/", url).groups()
        connection = http.client.HTTPConnection(host, int(port), timeout=10)
        connection.request("GET", "/")
        response = connection.getresponse()
        assert response.status == 200 and "<h1>Now</h1>" in response.read().decode()
        connection.close()
        process.send_signal(signal.SIGINT)
        assert process.wait(timeout=10) == 0
    finally:
        process.kill()
        process.wait()
