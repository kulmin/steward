"""`steward view`: the server on an ephemeral port in a thread, requests through `http.client`."""

import base64
import contextlib
import hashlib
import html
import http.client
import itertools
import json
import os
import re
import select
import signal
import sqlite3
import subprocess
import threading
import unicodedata
import urllib.parse

import pytest
from helpers import CHECKOUT, GITHUB_TOKEN, WITHHELD, limit_lanes, steward

from steward import blobs, cache, events, lanes, now, watch
from steward.view import LANE_GROUPS, Viewer

T0 = "2026-10-17T00:30:00Z"  # 08:30 in Asia/Makassar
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
    assert html.escape(said) in body and html.escape(events.CACHE_REMEDY) in body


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


def test_the_lanes_page_has_a_group_for_every_status_a_lane_can_be_in():
    grouped = {status for statuses in LANE_GROUPS.values() for status in statuses}
    assert {*now.LIVE, "exited", *lanes.TERMINAL} <= grouped


def test_times_are_shown_in_the_projects_time_zone(project, serve):
    toml = project / "project.toml"
    toml.write_text(re.sub(r'(?m)^timezone = ".*"$', 'timezone = "Asia/Makassar"', toml.read_text()))
    started(project, "lane_tz")
    for ts, text in (("2026-10-17T00:45:00Z", "early note"), ("2026-10-17T01:15:00Z", "late note")):
        events.append(project, "note", actor="root", data={"text": text}, environ=at(ts))
    lanes.append(
        project, "lane_tz", "lane.heartbeat", {"phase": "late"}, at("2026-10-17T01:15:00Z"), by="root"
    )
    viewer = serve()
    for path in ("/log", "/lanes"):
        body = fetch(viewer, path)[2]
        assert "2026-10-17 08:30:00" in body and "00:30:00" not in body, path
    # The Log filters: since is read in the project's time zone, 09:00 there being 01:00 UTC.
    body = fetch(viewer, "/log?kind=note&since=2026-10-17T09:00")[2]
    assert "1 events" in body and "late note" in body, body
    assert "early note" not in body and "lane.heartbeat" not in body


def written(root, *args, lane=None, stdin=None):
    """`steward report <args>` by `lane`, a live lane on this host, or by root; what it printed."""
    result = steward("report", *args, cwd=root, env={"STEWARD_LANE": lane} if lane else {}, stdin=stdin)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def test_reports_list_and_show_their_sections_as_text_with_attachments_and_lanes_link_them(
    project, serve, tmp_path
):
    started(project, "lane_x")
    lanes.write_record(project, "lane_x", {"backend": "plain", "kind": "author"})
    ident = written(
        project, "write", "--kind", "gate", "--title", "<b>verdict</b>", "--pr", "9", lane="lane_x"
    )
    for section in ("<script>first</script>", "second"):
        written(project, "append", ident, lane="lane_x", stdin=section)
    (tmp_path / "run<1>.txt").write_text("the log\n")
    written(project, "attach", ident, str(tmp_path / "run<1>.txt"), "--caption", "<i>red</i>", lane="lane_x")
    viewer = serve()
    href = f'<a href="/reports/{ident}">{ident}</a>'
    listed = fetch(viewer, "/reports")[2]
    assert href in listed and "&lt;b&gt;verdict&lt;/b&gt;" in listed and "PR #9" in listed
    assert href in fetch(viewer, "/lanes")[2]
    status, _, page = fetch(viewer, f"/reports/{ident}")
    assert status == 200 and page.count("<script>") == 1 and "<i>" not in page
    assert "<pre>&lt;script&gt;first&lt;/script&gt;</pre><pre>second</pre>" in page
    assert "<td>run&lt;1&gt;.txt</td><td>text/plain</td><td>8</td><td>&lt;i&gt;red&lt;/i&gt;</td>" in page
    assert fetch(viewer, "/reports/nothing")[0] == 404


def test_the_reports_page_finds_a_report_by_its_text(project, serve):
    flaky = written(project, "write", "--kind", "investigation", "--title", "Database latency")
    written(project, "append", flaky, stdin="Connection timeout detected.")
    written(project, "append", flaky, stdin="The flaky row is test_wait.")
    other = written(project, "write", "--kind", "record", "--title", "Unrelated")
    viewer = serve()
    for terms, found in (
        ("flaky", [flaky]),
        ("FLAKY test_wait", [flaky]),
        ("unrelated", [other]),
        ("Database timeout", [flaky]),  # the title and a section
        ("timeout flaky", [flaky]),  # two sections
        ("latency unrelated", []),  # one word in each of two reports
        ("report", []),  # every report's kind label in the index
        (flaky, []),  # its id, the index's ref
    ):
        body = fetch(viewer, f"/reports?q={terms.replace(' ', '+')}")[2]
        assert re.findall(r'<a href="/reports/(\w+)">', body) == found, terms


def test_the_reports_page_reads_any_query_as_words(project, serve):
    naive, private = "na" + chr(0xEF) + "ve", "a" + chr(0xE000) + "b"  # an NFC word, a private-use one
    # Words whose two forms unicode61 does not fold into one: a letter with two diacritics, syllables.
    viet, korea, seoul = (unicodedata.normalize("NFC", word) for word in ("Việt", "한국", "서울"))
    flaky = written(project, "write", "--kind", "investigation", "--title", "CI")
    written(project, "append", flaky, stdin=f"The flaky row is test_wait, a {naive} {private} {viet} plan.")
    nfd = written(project, "write", "--kind", "record", "--title", unicodedata.normalize("NFD", korea))
    written(project, "append", nfd, stdin=unicodedata.normalize("NFD", seoul))
    viewer = serve()
    # FTS5 syntax and control characters are never read as a query: what is left are FTS5's words.
    for terms, found in (
        ("%22AND+(", []),
        ("NEAR(flaky", []),
        ("flaky*", [flaky]),
        ("%00", []),
        ("a%00b", []),
        ("flaky+%00", [flaky]),
        ("flaky+-", [flaky]),  # a piece without a word
        (urllib.parse.quote(unicodedata.normalize("NFD", naive)), [flaky]),  # as pasted from macOS
        (urllib.parse.quote(unicodedata.normalize("NFD", viet)), [flaky]),  # an NFC report, an NFD query
        (urllib.parse.quote(korea), [nfd]),  # an NFD title, an NFC query
        (urllib.parse.quote(seoul), [nfd]),  # an NFD section, an NFC query
        (urllib.parse.quote(private), [flaky]),
    ):
        status, _, body = fetch(viewer, f"/reports?q={terms}")
        assert status == 200 and re.findall(r'<a href="/reports/(\w+)">', body) == found, terms


def test_without_fts5_the_reports_page_lists_every_report_and_offers_no_search(project, serve, monkeypatch):
    ident = written(project, "write", "--kind", "record", "--title", "Kept")
    written(project, "append", ident, stdin="a section")
    monkeypatch.setattr(cache, "SEARCH", "CREATE VIRTUAL TABLE search USING no_such_module(kind, ref, text)")
    viewer = serve()  # its refresh rebuilds the cache as a SQLite without FTS5 makes it
    status, _, body = fetch(viewer, "/reports?q=nothing")
    assert status == 200 and f'<a href="/reports/{ident}">' in body
    assert "Search needs SQLite's FTS5" in body and "<form" not in body


def version(viewer, page):
    status, _, body = fetch(viewer, f"/api/version?page={page}")
    assert status == 200
    return json.loads(body)["version"]


def test_api_version_changes_once_a_new_event_is_ingested_a_blob_lands_or_a_watcher_beats(project, serve):
    viewer = serve()
    # A watcher that never ran here has no file; the page names it stopped all the same, as doctor does.
    stopped = [(name, "stopped") for name in ("expectations", "github", "inbox", "lanes", "orca", "tool")]
    assert re.findall(r"<tr><td>(\w+)</td><td>(\w+)</td>", fetch(viewer, "/monitors")[2]) == stopped
    pages = ("/", "/monitors", "/log")
    before = {page: version(viewer, page) for page in pages}
    for page in pages:  # what a page compares the next poll with
        assert f'data-version="{before[page]}"' in fetch(viewer, page)[2]
    events.append(project, "note", actor="root", data={"text": "new"}, environ=os.environ)
    cache.refresh(project).close()
    assert all(version(viewer, page) != before[page] for page in pages)
    # A blob that syncs apart from its event, a lane's brief and a report's section here, changes the pages
    # that show it as it lands, and the Reports page once a refresh indexes the section, with no byte of log.
    late = "Synced late: the timeout."
    rule, summary, question = (f"Synced late: the {name}." for name in ("rule", "report", "question"))
    started(project, "lane_late", spec=late, rules=[("rule", rule)])
    done = {"outcome": "succeeded", "body": blobs.put(project, summary.encode())}
    lane(project, "lane_late", "lane.done", done)
    started(project, "lane_asks")
    lane(project, "lane_asks", "lane.ask", {"question": blobs.put(project, question.encode()), "options": []})
    ident = written(project, "write", "--kind", "record", "--title", "Late")
    written(project, "append", ident, stdin=late)
    for text in (late, rule, summary, question):
        blobs.path(project, blobs.ref(text.encode()).removeprefix(blobs.PREFIX)).unlink()
    cache.refresh(project).close()
    shown = ("/lanes/lane_late", f"/reports/{ident}", "/reports")
    missing = {page: version(viewer, page) for page in shown}
    blobs.put(project, late.encode())
    landed = {page: version(viewer, page) for page in shown}
    assert [landed[page] != missing[page] for page in shown] == [True, True, False]
    assert all(late in fetch(viewer, page)[2] for page in shown[:2])
    cache.refresh(project).close()
    assert version(viewer, "/reports") != landed["/reports"]
    # So does every other text a page reads, each landing on its own: a lane's rule snippet and report, and
    # an open question on the Now page.
    for page, text in (("/lanes/lane_late", rule), ("/lanes/lane_late", summary), ("/", question)):
        before = version(viewer, page)
        blobs.put(project, text.encode())
        assert version(viewer, page) != before and text in fetch(viewer, page)[2], text
    # A blob no page shows (an attachment that lands after its event) or a Syncthing temp file changes none.
    every = (*PAGES, *shown)
    settled = {page: version(viewer, page) for page in every}
    unshown = blobs.path(project, blobs.put(project, b"no page shows this").removeprefix(blobs.PREFIX))
    (unshown.parent / ".syncthing.partial.tmp").write_bytes(b"part")
    assert {page: version(viewer, page) for page in every} == settled
    # An odd entry in the synced store takes no page down, a page reading through it included, and a linked
    # store is never followed: the pages read the blob behind it as missing.
    fan = blobs.path(project, blobs.ref(late.encode()).removeprefix(blobs.PREFIX)).parent
    store = project / "state" / "blobs"
    fan.chmod(0)
    try:
        assert {fetch(viewer, page)[0] for page in every} == {200} and version(viewer, "/") == settled["/"]
    finally:
        fan.chmod(0o755)
    kept = store.rename(store.with_name("kept"))
    store.write_text("not a directory")
    assert {fetch(viewer, page)[0] for page in every} == {200}
    store.unlink()
    store.symlink_to(kept)
    assert {fetch(viewer, page)[0] for page in every} == {200}
    assert late not in fetch(viewer, "/lanes/lane_late")[2]
    assert version(viewer, "/lanes/lane_late") == missing["/lanes/lane_late"]
    store.unlink()
    kept.rename(store)
    # A watcher's beat changes the pages that show watchers without a byte of log, and only those.
    watcher = cache.monitors_dir(project) / "lanes.json"
    watcher.parent.mkdir(parents=True)
    versions = []
    for beat in ("2026-10-17T00:00:00Z", T0):
        watcher.write_text(json.dumps({"host": "h", "pid": 1, "last_beat": beat}))
        cache.refresh(project).close()
        versions.append({page: version(viewer, page) for page in pages})
    assert versions[0]["/"] != versions[1]["/"] and versions[0]["/monitors"] != versions[1]["/monitors"]
    assert versions[0]["/log"] == versions[1]["/log"]
    # So does a watcher's end, after which it beats no more: the pages say it no longer runs (#174).
    # As the watcher holds it.
    with watch.locked(watcher.with_suffix(".lock"), top=events.local_dir(project), cause="held"):
        running = {page: version(viewer, page) for page in pages}
        assert "<td>running</td>" in fetch(viewer, "/monitors")[2]
    assert running["/"] != versions[1]["/"] and running["/monitors"] != versions[1]["/monitors"]
    assert running["/log"] == versions[1]["/log"]
    # A check project.toml declares adds its group's runner to the pages that show watchers, the runner's
    # beat included, and the Now page lists it while it fails: each follows project.toml, with no byte of log.
    alert = {"check": "db", "group": "g", "text": "db down"}
    events.append(
        project, "check.alert", actor="monitor:checks", subject="check:db", data=alert, environ=os.environ
    )
    cache.refresh(project).close()
    toml = (project / "project.toml").read_text()
    entry = '\n[[checks]]\nname = "{}"\ngroup = "g"\ncommand = ["true"]\ninterval = 60\ntimeout = 5\n'
    looks = [{page: version(viewer, page) for page in pages}]
    (project / "project.toml").write_text(toml + entry.format("db") + entry.format("web"))
    looks.append({page: version(viewer, page) for page in pages})
    assert "<li>db  since " in fetch(viewer, "/")[2]
    (watcher.parent / "checks g.json").write_text(json.dumps({"host": "h", "pid": 1, "last_beat": T0}))
    cache.refresh(project).close()
    looks.append({page: version(viewer, page) for page in pages})
    (project / "project.toml").write_text(toml + entry.format("web"))
    looks.append({page: version(viewer, page) for page in pages})
    assert "<li>db  since " not in fetch(viewer, "/")[2]
    changed = [
        {page for page in pages if after[page] != before[page]} for before, after in itertools.pairwise(looks)
    ]
    assert changed == [{"/", "/monitors"}, {"/", "/monitors"}, {"/"}]


def test_the_now_page_reloads_for_its_lane_budget_but_not_for_each_change_of_the_memory_available(
    project, serve, tmp_path, monkeypatch
):
    # Its version follows `[lanes]` and whether `lane start` refuses, with no byte of log, never the memory
    # available alone, which changes on every look (#543). The memory is faked, never the host's.
    meminfo = tmp_path / "meminfo"
    monkeypatch.setattr(now, "MEMINFO", str(meminfo))
    viewer = serve()
    looks = []
    for change in (
        lambda: meminfo.write_text("MemAvailable:   20480000 kB\n"),
        lambda: limit_lanes(project, max=4, min_available_mb=15000),
        lambda: meminfo.write_text("MemAvailable:   19456000 kB\n"),  # less, still above the floor
        lambda: meminfo.write_text("MemAvailable:   10240000 kB\n"),  # below: `lane start` refuses
    ):
        change()
        looks.append(version(viewer, "/"))
    assert [after != before for before, after in itertools.pairwise(looks)] == [True, False, True]
    assert "10000 MiB of memory available, floor 15000 MiB" in fetch(viewer, "/")[2]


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
