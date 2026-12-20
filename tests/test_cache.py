import contextlib
import datetime
import io
import json
import os
import re
import resource
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from helpers import CHECKOUT, GITHUB_TOKEN, TIMEOUT, WITHHELD, fed_after, needs, on_host, steward

from steward import cache, clock, eventread, events, lanecmd, lanes, refusals, safefiles
from steward.clock import Hlc


def note(root, text, **env):
    return events.append(root, "note", actor="root", data={"text": text}, environ={**os.environ, **env})


ARABIC_INDIC = str.maketrans(
    "0123456789", "".join(map(chr, range(0x660, 0x66A)))
)  # ASCII digits to Arabic-Indic ones, which `\d` takes too


def foreign_line(id, hlc, kind="note", **fields):
    """A complete line as another host (or a newer steward) wrote it."""
    event = {"v": 1, "id": id, "ts": "2026-10-16T00:00:00.000Z", "hlc": hlc, "host": "other-0000"}
    return (
        json.dumps({**event, "epoch": 0, "actor": "root", "kind": kind, "subject": "", **fields}) + "\n"
    ).encode()


def other_host_file(root):
    directory = eventread.log_dir(root) / "other-0000"
    directory.mkdir(exist_ok=True)
    return directory / "2026-10-16.jsonl"


def cached(root):
    connection = cache.refresh(root)
    try:
        return [dict(row) for row in cache.query(connection)]
    finally:
        connection.close()


def ids(root):
    return [row["id"] for row in cached(root)]


@pytest.mark.parametrize(
    "garbled",
    [
        b"\xff{}",
        b'{"backend":"plain","host":"\xed\xa0\x80"}',
        '{"backend":"plain"}'.encode("utf-16"),
        b'{"backend":"plain","host":[1],"kind":[1]}',
        b'{"backend":"plain","host":{},"kind":{}}',
        b'{"backend":"plain","pid":9223372036854775808,"supervisor":{"pid":9223372036854775808}}',
        b'{"backend":"plain","host":"\\ud800","kind":"\\ud800"}',
        b'{"backend":"plain","host":"\\udcff","worktree":"/x/\\udcff"}',
        b'{"backend":"plain","host":"\\ud800","worktree":"/x\\u0000"}',
        b'{"backend":"plain","host":"\\ud800","supervisor":{"pid":2147483648}}',
    ],
    # What main's strict UTF-8 read refused, never a crash (#200); then what SQLite or UTF-8 cannot take
    # (#202, #203), which main bound into the monitors row and returned in the launch record, where no
    # writer puts a path that is not UTF-8 in place of a worktree's, a NUL in a path, which every path call
    # refuses, or a pid that `os.killpg` cannot take.
    ids=[
        "not utf-8",
        "surrogate",
        "utf-16",
        "list",
        "object",
        "too large",
        "escaped surrogate",
        "escaped path",
        "nul",
        "pid",
    ],
)
def test_a_local_file_steward_cannot_use_reads_as_one_steward_did_not_write(project, garbled):
    # A lane can write under `local/`: its launch record reads as none, a watcher file gives no row.
    lanes.record_path(project, "lane_1").parent.mkdir(parents=True, exist_ok=True)
    lanes.record_path(project, "lane_1").write_bytes(garbled)
    cache.monitors_dir(project).mkdir(parents=True, exist_ok=True)
    (cache.monitors_dir(project) / "inbox.json").write_bytes(garbled)
    assert lanes.record(project, "lane_1") is None
    connection = cache.refresh(project)
    try:
        assert connection.execute("SELECT * FROM monitors").fetchall() == []
    finally:
        connection.close()


def bound(path):
    """Make a socket at `path`, which may be longer than a socket's address holds."""
    with contextlib.chdir(path.parent), socket.socket(socket.AF_UNIX) as made:
        made.bind(path.name)


@pytest.mark.parametrize("unusable", ["fifo", "link to /dev/zero", "socket", "fifo at mode 000"])
def test_a_local_file_that_is_not_a_regular_file_reads_as_none_and_the_command_finishes(project, unusable):
    # A lane can make one under `local/`: main read a FIFO blocking, so every refresh and command hung, and a
    # link to `/dev/zero` without end (#206); a socket or a FIFO at mode 000 at the lock raised (#225). The
    # launch record reads as none, the watcher file gives no row, and the lock holds no watcher.
    monitors = cache.monitors_dir(project)
    make = {
        "fifo": os.mkfifo,
        "fifo at mode 000": lambda path: os.mkfifo(path, 0),
        "socket": bound,
    }.get(unusable, lambda path: path.symlink_to("/dev/zero"))
    for path in (lanes.record_path(project, "lane_1"), monitors / "x.json", monitors / "inbox.lock"):
        path.parent.mkdir(parents=True, exist_ok=True)
        make(path)
    shown = steward("now", cwd=project, timeout=30)
    assert shown.returncode == 0, shown.stderr
    assert lanes.record(project, "lane_1") is None
    connection = cache.refresh(project)
    try:
        assert connection.execute("SELECT * FROM monitors").fetchall() == []
    finally:
        connection.close()


@pytest.mark.parametrize("reader", ["a command's refresh", "the viewer's connection"])
def test_a_fifo_a_lane_planted_at_the_caches_journal_blocks_no_refresh_nor_the_viewer(project, reader):
    # Once the cache exists, SQLite opens a journal it finds beside it without O_NONBLOCK: on main a FIFO
    # there blocked every refresh, so every command and the watcher, and each page of the viewer (#208).
    cache.refresh(project).close()
    journal = cache.path(project).with_name("steward.db-journal")
    os.mkfifo(journal)
    began = time.monotonic()
    with fed_after(journal, 10):
        if reader == "a command's refresh":
            shown = steward("now", cwd=project, timeout=60)
            assert shown.returncode == 1 and len(shown.stderr.splitlines()) == 1, shown.stderr
            assert "remove it, and steward makes it anew" in shown.stderr
        else:
            with pytest.raises(OSError, match="remove it, and steward makes it anew"):
                cache.connect(project, readonly=True).execute("SELECT 1 FROM files")
    assert time.monotonic() - began < 10


def test_a_wal_index_its_last_connection_removes_as_the_cache_opens_is_no_second_name(project, monkeypatch):
    # The last connection to close unlinks the WAL and its index, and an lstat that found the index's name
    # just before reads its link count after, 0: on main that was "another name too", now and then in a
    # local run, where one steward process closed the cache as another opened it (#280). The hook closes it
    # there.
    cache.refresh(project).close()
    last = cache.connect(project)
    last.execute("SELECT 1 FROM files").fetchall()  # which makes the WAL's index
    shm, lstat = f"{cache.path(project)}-shm", os.lstat

    def closed_meanwhile(name, **kwargs):
        if name != os.path.basename(shm):  # as `connect` reads it, in the directory it opened
            return lstat(name, **kwargs)
        descriptor = os.open(name, os.O_RDONLY, dir_fd=kwargs["dir_fd"])
        try:
            last.close()
            return os.fstat(descriptor)
        finally:
            os.close(descriptor)

    monkeypatch.setattr(os, "lstat", closed_meanwhile)
    with contextlib.closing(cache.connect(project)) as connection:
        assert not os.path.lexists(shm)  # SQLite removed it, as its last connection closed
        connection.execute("SELECT 1 FROM files").fetchall()  # which makes it anew


def test_a_local_file_over_the_bound_reads_as_one_steward_did_not_write(project, monkeypatch):
    # No file under `local/` is read past the bound, so none exhausts memory (#206).
    text = '{"backend": "plain", "host": "h"}'
    for path in (lanes.record_path(project, "lane_1"), cache.monitors_dir(project) / "x.json"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    monkeypatch.setattr(safefiles, "MAX_FILE", len(text))
    assert lanes.record(project, "lane_1") == json.loads(text)
    monkeypatch.setattr(safefiles, "MAX_FILE", len(text) - 1)
    assert lanes.record(project, "lane_1") is None
    connection = cache.refresh(project)
    try:
        assert connection.execute("SELECT * FROM monitors").fetchall() == []
    finally:
        connection.close()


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

    monkeypatch.setitem(cache.PROJECTIONS, "note", latest_note_per_subject)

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
    monkeypatch.setitem(cache.PROJECTIONS, "note", lambda connection, event: projected.append(event["id"]))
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


@pytest.mark.parametrize(
    "state", ["not a database", "cut short", "a copied WAL of another database", "a zeroed page"]
)
def test_a_cache_sqlite_reads_as_no_database_refuses_in_one_line_with_a_remedy_that_recovers_it(
    project, tmp_path, state
):
    # On d4b996e every command that refreshes the cache, `cache rebuild` too, raised SQLite's DatabaseError
    # with no path and no remedy, so none ran until the owner worked out that the cache is disposable (#253).
    note(project, "one")
    note(project, "two")
    if state == "a zeroed page":  # rows on many pages of `events`
        for number in range(40):
            note(project, f"{number:0>500}")
    shown = steward("log", cwd=project).stdout  # which leaves the cache whole, its WAL checkpointed
    database = cache.path(project)
    if state == "not a database":  # a lane's copy of any other file
        database.write_text("the owner's notes\n")
    elif state == "cut short":
        os.truncate(database, database.stat().st_size // 2)
    elif state == "a copied WAL of another database":
        # One a crash left: frames of the pages an update changed, none of page 1, so SQLite replays them.
        with contextlib.closing(sqlite3.connect(tmp_path / "other.db", isolation_level=None)) as other:
            other.execute("PRAGMA journal_mode=WAL")
            other.execute("CREATE TABLE t (x)")
            other.executemany("INSERT INTO t VALUES (?)", [("a" * 1000,)] * 100)
            other.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            other.execute("PRAGMA wal_autocheckpoint=0")
            other.execute("UPDATE t SET x = ?", ("b" * 1000,))
            Path(f"{database}-wal").write_bytes((tmp_path / "other.db-wal").read_bytes())
    else:  # the last rows' page, which `steward log` meets past its query's first step, as it fetches them
        with contextlib.closing(sqlite3.connect(database)) as reader:
            (top,) = reader.execute("SELECT rootpage FROM sqlite_master WHERE name = 'events'").fetchone()
            (size,) = reader.execute("PRAGMA page_size").fetchone()
        with database.open("r+b") as file:
            file.seek((top - 1) * size)
            header = file.read(12)
            assert header[0] == 5  # an interior page, whose right-most child holds the last rows
            file.seek((int.from_bytes(header[8:], "big") - 1) * size)
            file.write(bytes(size))
    for command in (["log"], ["cache", "rebuild"]):
        refused = steward(*command, cwd=project, timeout=30)
        assert refused.returncode == 1 and len(refused.stderr.splitlines()) == 1, refused.stderr
        assert f"{database} is no database SQLite can read (" in refused.stderr
        assert safefiles.CACHE_REMEDY in refused.stderr
    for suffix in ("", "-journal", "-wal", "-shm"):  # the remedy
        Path(f"{database}{suffix}").unlink(missing_ok=True)
    after = steward("log", cwd=project)
    assert (after.returncode, after.stdout) == (0, shown), after.stderr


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


@pytest.mark.parametrize("version", [0, cache.SCHEMA_VERSION])
@pytest.mark.parametrize(
    "foreign",
    [
        "DROP TABLE events",
        "CREATE TRIGGER sqlitet BEFORE INSERT ON events BEGIN SELECT RAISE(ABORT, 'no'); END",
        "CREATE UNIQUE INDEX sqlitei ON events(kind)",
        "CREATE TABLE sqlitet(x)",
    ],
)
def test_a_cache_from_another_schema_version_or_with_another_schema_is_rebuilt(project, version, foreign):
    # At steward's own version, another app's database (a lane's copy) raised `no such table`, what its
    # trigger raised on steward's next write, or dropped the new note on its unique index (#253); one named
    # `sqlite` and a character passed a `NOT LIKE 'sqlite_%'` the schema check had, and the clear kept such a
    # table.
    note(project, "kept")
    cached(project)
    with sqlite3.connect(cache.path(project)) as connection:
        connection.execute(foreign)
        connection.execute(f"PRAGMA user_version = {version}")
    note(project, "new")
    assert [row["text"] for row in cached(project)] == ["kept", "new"]


def test_a_cache_an_older_steward_refreshed_after_a_park_shows_the_lane_parked(project):
    # A steward before schema 9 ingested a lane.parked and left the lane retired, as a machine still on it
    # refreshes when Syncthing brings the park; an event ingested once is never projected again, so only the
    # rebuild that a new version starts makes `steward now` and resume's step 8 list the lane (#396)
    for kind in ("lane.started", "lane.retired", "lane.parked"):
        lanes.append(project, "lane_parked", kind, {"lane": "lane_parked"}, os.environ, by="root")
    cached(project)
    with contextlib.closing(sqlite3.connect(cache.path(project))) as connection, connection:
        connection.execute("UPDATE lanes SET status = 'retired'")
        connection.execute("PRAGMA user_version = 8")
    with contextlib.closing(cache.refresh(project)) as connection:
        assert [tuple(row) for row in connection.execute("SELECT id, status FROM lanes")] == [
            ("lane_parked", "parked")
        ]


@pytest.mark.parametrize(
    "foreign",
    [
        "DROP TABLE files; CREATE VIEW files AS SELECT 1",
        'CREATE TABLE "a""b"(x)',
        "PRAGMA writable_schema = ON; INSERT INTO sqlite_master VALUES"
        " ('table', 'v', 'v', 0, 'CREATE VIRTUAL TABLE v USING lacking(x)')",
        "CREATE VIEW v AS SELECT 1",
    ],
    ids=["a view named like a table", "a name with a quote", "a module this SQLite lacks", "a view"],
)
def test_a_cache_steward_cannot_clear_refuses_with_a_remedy_that_recovers_it(project, foreign):
    # A view named like steward's table, a name `_reset` cannot quote and a virtual table of a module this
    # SQLite lacks each stopped refresh and rebuild with SQLite's words alone; a view `_reset` keeps would be
    # cleared again on every refresh (#253).
    note(project, "kept")
    cached(project)
    with contextlib.closing(sqlite3.connect(cache.path(project))) as connection:
        connection.executescript(foreign)
    for rebuild in (False, True):
        with pytest.raises(cache.Unusable) as caught:
            cache.refresh(project, rebuild=rebuild)
        said = str(caught.value)
        assert said.startswith(f"{cache.path(project)} holds a database steward cannot clear (")
        assert said.endswith(safefiles.CACHE_REMEDY)
    for suffix in ("", "-journal", "-wal", "-shm"):  # the remedy
        Path(f"{cache.path(project)}{suffix}").unlink(missing_ok=True)
    assert [row["text"] for row in cached(project)] == ["kept"]


def test_unknown_kinds_and_fields_are_kept(project):
    line = foreign_line("01A", "1792097240990-0000", kind="future.thing", data={"x": 1}, extra="kept")
    other_host_file(project).write_bytes(line + b"not json\n")
    (row,) = cached(project)
    assert (row["kind"], json.loads(row["line"])) == ("future.thing", json.loads(line))


def test_a_synced_time_past_year_9999_prints_as_written(project):
    line = foreign_line("01A", "1792097240990-0000", data={"text": "theirs"})
    other_host_file(project).write_bytes(
        line.replace(b"2026-10-16T00:00:00.000Z", b"9999-12-31T23:59:59-23:59")
    )
    result = steward("log", cwd=project)
    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == ["9999-12-31T23:59:59-23:59", "other-0000", "root", "note", "-", "theirs"]


@pytest.mark.parametrize(
    ("filters", "expected"),
    [
        ([], ["a", "b", "c", "d"]),
        (["--kind", "note"], ["a", "b", "d"]),
        (["--kind", "lane"], ["c"]),
        (["--subject", "pr:1"], ["b"]),
        (["--actor", "lane:lane_1"], ["d"]),
        (["--host", "other-0000"], ["c"]),
        (["--since", "90m"], ["c", "d"]),
        (["--since", "2026-10-16T11:00:00+00:00"], ["c", "d"]),
        (["--since", "2026-10-16T19:00"], ["c", "d"]),
    ],
    ids=[
        "none",
        "kind",
        "kind-prefix",
        "subject",
        "actor",
        "host",
        "since-duration",
        "since-time",
        "since-local",
    ],
)
def test_log_filters(project, filters, expected):
    # A time without an offset is the owner's: 19:00 in Makassar (UTC+8) is 11:00 UTC.
    toml = project / "project.toml"
    toml.write_text(re.sub(r'(?m)^timezone = ".*"$', 'timezone = "Asia/Makassar"', toml.read_text()))

    def append(text, clock, **fields):
        events.append(project, environ={**os.environ, "STEWARD_CLOCK": clock}, **fields, data={"text": text})

    append("a", "2026-10-16T09:00:00Z", kind="note", actor="root")
    append("b", "2026-10-16T10:00:00Z", kind="note", actor="root", subject="pr:1")
    eleven = datetime.datetime(2026, 10, 16, 11, tzinfo=datetime.UTC)
    line = foreign_line("01C", str(Hlc(clock.millis(eleven), 0)), kind="lane.started", data={"text": "c"})
    other_host_file(project).write_bytes(
        line.replace(b"2026-10-16T00:00:00.000Z", b"2026-10-16T11:00:00.000Z")
    )
    append("d", "2026-10-16T11:30:00Z", kind="note", actor="lane:lane_1")

    now = {"STEWARD_CLOCK": "2026-10-16T12:00:00Z"}
    result = steward("log", "--json", *filters, cwd=project, env=now)
    assert result.returncode == 0, result.stderr
    assert [json.loads(line)["data"]["text"] for line in result.stdout.splitlines()] == expected
    assert steward("log", *filters, cwd=project, env=now).stdout.count("\n") == len(expected)


def test_log_json_escapes_every_control_and_character_past_ascii(project):
    # A lane's note holding a bidi mark, a C1 or a DEL, and a synced line with a CR between its tokens, each
    # reached the terminal raw (#492): every byte printed is printable ASCII, and each line is the event.
    text = "ok \u202eevil\x9b31m red\x7f \u200bend \U0001f600"
    foreign = foreign_line("01A", "1792097240990-0000", data={"text": "theirs"}).replace(b", ", b",\r")
    other_host_file(project).write_bytes(foreign[:-1] + b"\r\n")
    assert steward("note", "--subject", "pr:1", text, cwd=project).returncode == 0
    result = steward("log", "--json", cwd=project, text=False)
    assert result.returncode == 0, result.stderr
    assert re.fullmatch(rb"[ -~\n]*", result.stdout)
    theirs, mine = map(json.loads, result.stdout.splitlines())
    assert (theirs, mine["data"]["text"]) == (json.loads(foreign), text)


@pytest.mark.parametrize(
    "since",
    ["9999-12-31T23:59:59-23:59", "0001-01-01T00:00:00+23:59", "999999999999999999d", "yesterday"],
    ids=["iso-past-9999", "iso-before-1", "duration-overflow", "malformed"],
)
def test_a_bad_since_is_a_usage_error(project, since):
    result = steward("log", "--since", since, cwd=project)
    assert (result.returncode, result.stdout) == (2, "")
    assert result.stderr.startswith("steward log: --since") and "Traceback" not in result.stderr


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


@pytest.mark.parametrize("command", [["log"], ["cache", "rebuild"]])
def test_a_refresh_that_runs_out_of_disk_reports_that_error(project, command):
    # A full disk fails the commit, and SQLite has then rolled back on its own; the file size limit
    # stands in for the full disk. Clearing a cache already past it fails before that, and was told to remove
    # the cache (#253).
    file = other_host_file(project)
    file.write_bytes(b"".join(foreign_line(f"01{n:04}", f"{1792097240990 + n}-0000") for n in range(500)))
    if command != ["log"]:
        cached(project)
    result = subprocess.run(
        [CHECKOUT / "bin" / "steward", *command],
        capture_output=True,
        text=True,
        cwd=project,
        preexec_fn=lambda: resource.setrlimit(resource.RLIMIT_FSIZE, (32 * 1024, 32 * 1024)),
        timeout=TIMEOUT,
    )
    # SQLite names what it was making before its own words from 3.5x on
    said = rf"steward {' '.join(command)}: (fts5: [^\n]+: )?disk I/O error\n"
    assert result.returncode == 1 and re.fullmatch(said, result.stderr), result.stderr


def test_a_switch_to_wal_mode_that_meets_a_lock_waits_for_it_up_to_the_bound(project, monkeypatch):
    # SQLite gives up on this lock at once, without its busy wait: a cache another process created, still in
    # rollback mode, and holds, as a concurrent first refresh does (#152). The bound is cut to 1 s at first.
    cache.path(project).parent.mkdir(parents=True)  # no command has made it yet
    with contextlib.closing(
        sqlite3.connect(cache.path(project), isolation_level=None, check_same_thread=False)
    ) as holder:
        holder.execute("BEGIN IMMEDIATE")
        with monkeypatch.context() as patched, pytest.raises(cache.Busy) as caught:
            patched.setattr(cache, "WAIT", 1.0)
            cache.refresh(project)
        prefix = "the cache was locked by another process; gave up after "
        said = re.fullmatch(re.escape(prefix) + r"(.+) s", str(caught.value))
        assert said and float(said[1]) >= 1.0
        # The bound restored, the lock released within it: the refresh waits, then runs.
        release = threading.Timer(0.1, holder.execute, ("COMMIT",))
        release.start()
        try:
            cache.refresh(project).close()
        finally:
            release.join()


def test_a_cache_column_that_is_not_utf8_refuses_with_the_remedy(project):
    # CPython raises this one itself, so it carries no SQLite code; random damage makes it in about a quarter
    # of cases (#253), and a foreign writer makes it too. Its words quote the column's text, whose secret
    # withheld the path and the remedy too.
    cached(project)
    with contextlib.closing(sqlite3.connect(cache.path(project))) as foreign, foreign:
        foreign.execute("INSERT INTO files VALUES (CAST(x'ff' || ? AS TEXT), 0, 0)", (GITHUB_TOKEN,))
    with pytest.raises(OSError, match=r"\(Could not decode to UTF-8 column 'path'") as caught:
        cached(project)
    said = lanecmd.recordable(*refusals.parts(caught.value))
    assert said == (
        f"{WITHHELD}{cache.path(project)} is no database SQLite can read (withheld), so steward does not use"
        f" it: while no steward process or lane runs, {safefiles.CACHE_REMEDY}"
    )


def test_a_refresh_whose_warning_cannot_be_printed_leaves_no_connection_open(project, monkeypatch):
    other_host_file(project).write_bytes(b"not an event\n")
    stderr = io.StringIO()
    stderr.close()
    monkeypatch.setattr(sys, "stderr", stderr)
    opened, connect = [], cache.connect
    monkeypatch.setattr(cache, "connect", lambda root: opened.append(connect(root)) or opened[-1])
    with pytest.raises(ValueError, match="closed file"):
        cache.refresh(project)
    with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
        opened[0].execute("SELECT 1")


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
