"""`steward view`'s pages, fetched from the server `test_view.py` starts: what each one shows, every text
as text and every time in the project's time zone, the reports search, and when a page reloads."""

import contextlib
import itertools
import json
import os
import re
import unicodedata
import urllib.parse

import test_view
from helpers import steward
from rootfixtures import limit_lanes
from systemfixtures import set_memory
from test_view import PAGES, T0, at, fetch, lane, started

from steward import blobs, cache, events, inboxack, lanerecord, lanes, locks, now, safefiles
from steward.viewpages import LANE_GROUPS

# The fixture of the viewer's tests
serve = test_view.serve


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


def test_the_lanes_page_has_a_group_for_every_status_a_lane_can_be_in():
    grouped = {status for statuses in LANE_GROUPS.values() for status in statuses}
    assert {*now.LIVE, "exited", *lanes.TERMINAL} <= grouped


def test_times_are_shown_in_the_projects_time_zone(project, serve):
    toml = project / "project.toml"
    toml.write_text(re.sub(r'(?m)^timezone = ".*"$', 'timezone = "Asia/Singapore"', toml.read_text()))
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
    lanerecord.write_record(project, "lane_x", {"backend": "plain", "kind": "author"})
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
    names = ("expectations", "github", "inbox", "lanes", "restart", "sync", "tool")
    stopped = [(name, "stopped") for name in names]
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
    with locks.locked(watcher.with_suffix(".lock"), top=safefiles.local_dir(project), cause="held"):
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
    project, serve
):
    # Its version follows `[lanes]` and whether `lane start` refuses, with no byte of log, never the memory
    # available alone, which changes on every look (#543).
    viewer = serve()
    looks = []
    for change in (
        lambda: set_memory(20000),
        lambda: limit_lanes(project, max=4, min_available_mb=15000),
        lambda: set_memory(19000),  # less, still enough for a lane
        lambda: set_memory(10000),  # too little: `lane start` refuses
    ):
        change()
        looks.append(version(viewer, "/"))
    assert [after != before for before, after in itertools.pairwise(looks)] == [True, False, True]
    page = fetch(viewer, "/")[2]
    assert "10000 MiB of memory available" in page and "a floor of 15000 MiB" in page


def test_the_now_page_reloads_as_an_ack_ends_that_left_a_lane_unretired(project, serve):
    # The kernel frees its lock, which no byte of log tells (#825).
    set_memory(20000)
    started(project, "lane_a")
    lane(project, "lane_a", "lane.done", {"outcome": "succeeded", "body": "ok"})
    lanerecord.state_dir(project).mkdir(parents=True, exist_ok=True)
    lanerecord.write_record(project, "lane_a", {"backend": "plain", "kind": "author", "acked": True})
    viewer = serve()
    lock = cache.monitors_dir(project) / inboxack.LOCK
    with locks.locked(lock, top=safefiles.local_dir(project), cause="held", shared=True):
        running = version(viewer, "/")
        assert inboxack.STEP not in fetch(viewer, "/")[2]
    assert version(viewer, "/") != running and inboxack.STEP in fetch(viewer, "/")[2]


def test_a_poll_of_the_now_page_neither_writes_the_cache_nor_waits_for_a_writer(project, serve):
    # A viewer runs on through an update of steward, whose newer cache it would clear at each poll (#825).
    set_memory(20000)
    viewer = serve()
    with contextlib.closing(cache.connect(project)) as newer:
        newer.execute(f"PRAGMA user_version = {cache.SCHEMA_VERSION + 1}")
        newer.execute("BEGIN IMMEDIATE")
        assert version(viewer, "/") and fetch(viewer, "/")[0] == 200
        newer.execute("ROLLBACK")
        assert newer.execute("PRAGMA user_version").fetchone()[0] == cache.SCHEMA_VERSION + 1
