"""Reading the event logs into the cache: which lines a refresh reads, skips, reads again or replays."""

import json
import os
import resource
import subprocess

import pytest
from helpers import CHECKOUT, TIMEOUT, steward
from rootfixtures import on_host
from systemfixtures import needs
from test_cache import cached, foreign_line, note, other_host_file

from steward import cache, cacheingest, eventread

ARABIC_INDIC = str.maketrans(
    "0123456789", "".join(map(chr, range(0x660, 0x66A)))
)  # ASCII digits to Arabic-Indic ones, which `\d` takes too


def ids(root):
    return [row["id"] for row in cached(root)]


def test_a_line_still_being_written_is_skipped_until_it_is_complete(project):
    line = foreign_line("01A", "1792097240990-0000")
    file = other_host_file(project)
    file.write_bytes(line[:20])
    assert ids(project) == []
    with file.open("ab") as handle:
        handle.write(line[20:])
    assert ids(project) == ["01A"]


def test_a_fragment_replaced_by_lines_of_the_same_length_is_read(project):
    file = other_host_file(project)
    first, second = foreign_line("01A", "1792097240990-0000"), foreign_line("01B", "1792097240991-0000")
    fragment = b'{"v":1,"id":"01DEAD"' + b"x" * (len(second) - 20)
    file.write_bytes(first + fragment)
    assert ids(project) == ["01A"]
    # A hand rewrote the fragment as a complete line that happens to fill exactly its length.
    assert len(second) == len(fragment)
    file.write_bytes(first + second)
    assert ids(project) == ["01A", "01B"]


def test_an_event_that_arrives_late_but_sorts_earlier_replays_the_projections(project, monkeypatch):
    def latest_note_per_subject(connection, event):
        connection.execute(
            "INSERT OR REPLACE INTO pins(id, text) VALUES (?, ?)", (event["subject"], event["id"])
        )

    monkeypatch.setitem(cacheingest.PROJECTIONS, "note", latest_note_per_subject)

    def pins():
        connection = cache.refresh(project)
        try:
            return [tuple(row) for row in connection.execute("SELECT id, text FROM pins")]
        finally:
            connection.close()

    file = other_host_file(project)
    file.write_bytes(foreign_line("01B", "1792097240991-0000", subject="pr:1"))
    assert pins() == [("pr:1", "01B")]
    # Syncthing delivers a third host's earlier event only now.
    late = eventread.log_dir(project) / "late-0000"
    late.mkdir()
    (late / "2026-10-16.jsonl").write_bytes(foreign_line("01A", "1792097240990-0000", subject="pr:1"))
    assert pins() == [("pr:1", "01B")]
    cache.refresh(project, rebuild=True).close()
    assert pins() == [("pr:1", "01B")]


def test_a_repeated_event_id_is_indexed_and_projected_only_as_stored(project, monkeypatch):
    projected = []
    monkeypatch.setitem(
        cacheingest.PROJECTIONS, "note", lambda connection, event: projected.append(event["id"])
    )
    other_host_file(project).write_bytes(
        foreign_line("01A", "1792097240990-0000", data={"text": "first"})
        + foreign_line("01A", "1792097240991-0000", data={"text": "second"})
    )
    connection = cache.refresh(project)
    try:
        assert [row["text"] for row in cache.query(connection)] == ["first"]
        search = connection.execute("SELECT ref, text FROM search").fetchall()
        assert [tuple(row) for row in search] == [("01A", "first")]
    finally:
        connection.close()
    assert projected == ["01A"]


def test_a_refresh_reads_only_the_bytes_added_since_the_last(project):
    file = other_host_file(project)
    file.write_bytes(foreign_line("01A", "1792097240990-0000"))
    assert ids(project) == ["01A"]
    # Rewriting an ingested line in place is invisible to a refresh, which starts at the old end...
    file.write_bytes(
        file.read_bytes().replace(b'"01A"', b'"01Z"') + foreign_line("01B", "1792097240991-0000")
    )
    assert ids(project) == ["01A", "01B"]
    # ...and a rebuild reads every byte again.
    cache.refresh(project, rebuild=True).close()
    assert ids(project) == ["01Z", "01B"]


def test_deleting_the_cache_rebuilds_to_identical_results(project):
    note(project, "one", STEWARD_CLOCK="2026-10-15T23:59:59Z")
    cached(project)
    with on_host(project, "other-0000"):
        note(project, "two", STEWARD_CLOCK="2026-10-16T00:00:01Z")
    note(project, "three", STEWARD_CLOCK="2026-10-16T00:00:02Z")
    cached(project)
    with on_host(project, "other-0000"):
        note(project, "four", STEWARD_CLOCK="2026-10-16T00:00:03Z")
    before = cached(project)
    connection = cache.refresh(project)
    search = connection.execute("SELECT kind, ref, text FROM search ORDER BY ref").fetchall()
    connection.close()

    cache.path(project).unlink()
    assert cached(project) == before
    assert [row["text"] for row in before] == ["one", "two", "three", "four"]
    assert len(eventread.log_files(project)) == 3
    connection = cache.refresh(project)
    assert connection.execute("SELECT kind, ref, text FROM search ORDER BY ref").fetchall() == search
    matches = connection.execute("SELECT ref FROM search WHERE search MATCH 'three'").fetchall()
    assert [tuple(row) for row in matches] == [(before[2]["id"],)]


@pytest.mark.parametrize("change", ["shrank", "vanished"])
def test_a_file_that_shrank_or_vanished_rebuilds_the_cache(project, change):
    note(project, "kept")
    file = other_host_file(project)
    file.write_bytes(foreign_line("01A", "1792097240990-0000") + foreign_line("01B", "1792097240991-0000"))
    assert len(ids(project)) == 3
    if change == "shrank":
        file.write_bytes(foreign_line("01A", "1792097240990-0000"))
        assert len(ids(project)) == 2
    else:
        file.unlink()
        assert len(ids(project)) == 1


def test_unknown_kinds_and_fields_are_kept(project):
    line = foreign_line("01A", "1792097240990-0000", kind="future.thing", data={"x": 1}, extra="kept")
    other_host_file(project).write_bytes(line + b"not json\n")
    (row,) = cached(project)
    assert (row["kind"], json.loads(row["line"])) == ("future.thing", json.loads(line))


@pytest.mark.parametrize(
    "bad",
    [
        b'{"id":"01B","hlc":"1792097240991-0000","host":"other-0000","kind":"note","v":{}}',
        b'{"id":"01B","hlc":"1792097240991-0000","host":"other-0000","kind":"note","epoch":18446744073709551616}',
        b'{"id":"01B","hlc":"1792097240991-0000","host":"other-0000","kind":"note","subject":"\\ud800"}',
        b"[" * 1_000_000,
        b'{"id":"01B","hlc":"1792097240991-0000","host":"other-0000","kind":"note","data":'
        + b'{"a":' * 40_000
        + b"0"
        + b"}" * 40_001,
        # Read as a clock of now, it sorted above every other and froze the expectations watcher's cursor
        foreign_line(
            "01B",
            "1792097240991-0000".translate(ARABIC_INDIC),
            data={"text": "planted"},
        )[:-1],
    ],
    ids=["object", "int-past-64-bits", "lone-surrogate", "deep-nesting", "deep-data", "non-ascii-clock"],
)
def test_a_synced_line_the_cache_cannot_hold_is_skipped_with_a_warning(project, bad):
    good = foreign_line("01A", "1792097240990-0000", data={"text": "theirs"})
    other_host_file(project).write_bytes(good + bad + b"\n")
    assert steward("note", "mine", cwd=project).returncode == 0  # reads the bad line for the latest clock
    result = steward("log", "--json", cwd=project)
    assert result.returncode == 0, result.stderr
    logged = [json.loads(line) for line in result.stdout.splitlines()]
    assert [event["data"]["text"] for event in logged] == ["theirs", "mine"]
    assert "skipped an invalid line" in result.stderr


@pytest.mark.parametrize(
    ("kind", "fields"),
    [
        ("lane.exited", {"data": {"code": None, "delivered": 5}}),
        ("lane.exited", {"data": {"code": None, "delivered": None}}),
        ("lane.read", {"data": {"ids": 5}}),
        ("lane.resumed", {"data": {"delivered": 5}}),
    ],
    ids=["exited-delivered", "exited-delivered-null", "read-ids", "resumed-delivered"],
)
def test_a_line_of_a_shape_no_reader_takes_is_skipped_naming_its_file_and_line(project, kind, fields):
    # One lane-written line crashed every refresh (a lane.exited, which the cache projects by folding the
    # lane), or every `now`, with a TypeError, and each refresh rolled back to fail again (#452). A field
    # steward may leave out, null, reads as missing.
    started = foreign_line("01A", "1792097240990-0000", "lane.started", subject="lane:lane_x", data={})
    other = other_host_file(project)
    other.write_bytes(
        started + foreign_line("01B", "1792097240991-0000", kind, **{"subject": "lane:lane_x", **fields})
    )
    result = steward("now", cwd=project)
    assert result.returncode == 0, result.stderr
    assert "Traceback" not in result.stderr
    skipped = f"steward: skipped an invalid line in {other}, line 2 after byte 0\n"
    assert result.stderr == ("" if fields["data"].get("delivered", 5) is None else skipped)


def test_a_line_skipped_for_a_clock_far_ahead_is_read_once_this_hosts_clock_is_within_a_day(
    project, monkeypatch
):
    # A host whose clock is behind skips the logs' newest lines (#452): once it is synced, as doctor's clock
    # WARN tells the owner, they are read and projected with no other step.
    pinned = {"subject": "pin:pin_01A", "data": {"id": "pin_01A", "text": "kept"}}
    other_host_file(project).write_bytes(foreign_line("01A", "1792097240990-0000", "pin.added", **pinned))

    def pins():
        connection = cache.refresh(project)
        try:
            return [tuple(row) for row in connection.execute("SELECT id, text FROM pins")]
        finally:
            connection.close()

    monkeypatch.setenv("STEWARD_CLOCK", "2026-10-01T00:00:00Z")
    assert pins() == []
    monkeypatch.setenv("STEWARD_CLOCK", "2026-10-16T00:00:00Z")
    assert pins() == [("pin_01A", "kept")]


def test_a_refresh_that_rebuilds_midway_warns_of_each_invalid_line_once(project, capsys):
    vanishing = other_host_file(project)
    vanishing.write_bytes(foreign_line("01A", "1792097240990-0000"))
    cached(project)
    late = eventread.log_dir(project) / "late-0000"
    late.mkdir()
    (late / "2026-10-16.jsonl").write_bytes(b"not an event\n")
    vanishing.unlink()  # found only once every file is read, so the refresh reads them all again
    cached(project)
    assert capsys.readouterr().err.count("skipped an invalid line") == 1


def test_a_day_file_past_memory_reads_its_long_line_as_malformed(project):
    # A 1 TiB line, sparse, under a 512 MiB address space: the lines around it read, and it is one warning;
    # its holes are passed unread.
    needs("a heap bound")
    file = other_host_file(project)
    file.write_bytes(foreign_line("01A", "1792097240990-0000"))
    os.truncate(file, 2**40)
    with file.open("ab") as handle:
        handle.write(b"\n" + foreign_line("01B", "1792097240991-0000"))
    result = subprocess.run(
        [CHECKOUT / "bin" / "steward", "log", "--json"],
        capture_output=True,
        text=True,
        cwd=project,
        preexec_fn=lambda: resource.setrlimit(resource.RLIMIT_AS, (2**29, 2**29)),
        timeout=TIMEOUT,
    )
    assert result.returncode == 0, result.stderr
    assert [json.loads(line)["id"] for line in result.stdout.splitlines()] == ["01A", "01B"]
    assert result.stderr.count("skipped an invalid line") == 1


def test_a_line_past_the_bound_is_skipped_and_never_read_again(project, monkeypatch, capsys):
    first, second = foreign_line("01A", "1792097240990-0000"), foreign_line("01B", "1792097240991-0000")
    monkeypatch.setattr(eventread, "MAX_READ", len(first) - 1)  # a line's newline is not counted
    file = other_host_file(project)
    file.write_bytes(first + b"x" * len(first) + b"\n" + b"y" * len(first) + b"\n" + b"z" * (len(first) - 1))
    assert ids(project) == ["01A"]
    assert capsys.readouterr().err.count("skipped an invalid line") == 1  # one warning for both
    # An unterminated line within the bound is withheld, a write in progress; past it, it is skipped once.
    with file.open("ab") as handle:
        handle.write(b"z")
    assert ids(project) == ["01A"]
    assert "line 1 after byte" in capsys.readouterr().err
    with file.open("ab") as handle:
        handle.write(b"\n" + second)
    assert ids(project) == ["01A", "01B"]
    assert capsys.readouterr().err == ""
