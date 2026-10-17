"""`steward view`: the server on an ephemeral port in a thread, requests through `http.client`."""

import contextlib
import http.client
import json
import os
import re
import select
import signal
import sqlite3
import subprocess
import threading

import pytest
from helpers import CHECKOUT

from steward import blobs, cache, events, lanes
from steward.view import Viewer

T0 = "2026-10-17T00:30:00Z"  # 08:30 in Asia/Makassar
PAGES = ("/", "/lanes", "/log", "/monitors")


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


def lane(root, ident, kind, data, clock=T0):
    lanes.append(root, ident, kind, data, {**os.environ, "STEWARD_CLOCK": clock}, by="root")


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


def test_brief_snippet_and_event_text_render_as_text(project, serve):
    started(
        project,
        "lane_x",
        spec="<script>alert('brief')</script>",
        rules=[("<i>r</i>", "<script>rule</script>")],
    )
    lane(project, "lane_x", "lane.ask", {"question": "<script>ask</script>", "options": []})
    events.append(
        project, "note", actor="root", data={"text": "<img src=x onerror=alert(1)>"}, environ=os.environ
    )
    viewer = serve()
    pages = {path: fetch(viewer, path)[2] for path in ("/", "/lanes/lane_x", "/log")}
    for path, body in pages.items():
        assert body.count("<script>") == 1, path  # the viewer's own
        assert "<img" not in body and "<i>" not in body, path
    assert "&lt;script&gt;alert(&#x27;brief&#x27;)&lt;/script&gt;" in pages["/lanes/lane_x"]
    assert "&lt;i&gt;r&lt;/i&gt;" in pages["/lanes/lane_x"]
    assert "&lt;script&gt;rule&lt;/script&gt;" in pages["/lanes/lane_x"]
    assert "&lt;script&gt;ask&lt;/script&gt;" in pages["/"]
    assert "&lt;img src=x onerror=alert(1)&gt;" in pages["/log"]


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
    log = fetch(viewer, "/log")[2]
    if fixture == "empty":
        assert "0 events" in log
    else:
        assert "1000 events" in log and log.count("lane.heartbeat") == 998
        assert "PR #9 at abc" in fetch(viewer, "/lanes/lane_big")[2]


def test_times_are_shown_in_the_projects_time_zone(project, serve):
    toml = project / "project.toml"
    toml.write_text(re.sub(r'(?m)^timezone = ".*"$', 'timezone = "Asia/Makassar"', toml.read_text()))
    started(project, "lane_tz")
    viewer = serve()
    for path in ("/log", "/lanes"):
        body = fetch(viewer, path)[2]
        assert "2026-10-17 08:30:00" in body and "00:30:00" not in body, path


def version(viewer):
    status, _, body = fetch(viewer, "/api/version")
    assert status == 200
    return json.loads(body)["version"]


def test_api_version_changes_once_a_new_event_is_ingested(project, serve):
    viewer = serve()
    before = version(viewer)
    assert f'data-version="{before}"' in fetch(viewer, "/")[2]  # what a page compares the next poll with
    events.append(project, "note", actor="root", data={"text": "new"}, environ=os.environ)
    cache.refresh(project, os.environ).close()
    assert version(viewer) != before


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
