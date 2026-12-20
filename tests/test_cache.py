"""The cache: opening it, refusing one steward cannot use, its schema and its rebuild, and a refresh that
fails."""

import contextlib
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
from helpers import CHECKOUT, TIMEOUT, steward
from systemfixtures import fed_after
from wording import GITHUB_TOKEN, WITHHELD

from steward import cache, eventread, events, lanecmd, lanerecord, lanes, refusals, safefiles


def note(root, text, **env):
    return events.append(root, "note", actor="root", data={"text": text}, environ={**os.environ, **env})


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
    lanerecord.record_path(project, "lane_1").parent.mkdir(parents=True, exist_ok=True)
    lanerecord.record_path(project, "lane_1").write_bytes(garbled)
    cache.monitors_dir(project).mkdir(parents=True, exist_ok=True)
    (cache.monitors_dir(project) / "inbox.json").write_bytes(garbled)
    assert lanerecord.record(project, "lane_1") is None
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
    for path in (lanerecord.record_path(project, "lane_1"), monitors / "x.json", monitors / "inbox.lock"):
        path.parent.mkdir(parents=True, exist_ok=True)
        make(path)
    shown = steward("now", cwd=project, timeout=30)
    assert shown.returncode == 0, shown.stderr
    assert lanerecord.record(project, "lane_1") is None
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
    for path in (lanerecord.record_path(project, "lane_1"), cache.monitors_dir(project) / "x.json"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    monkeypatch.setattr(safefiles, "MAX_FILE", len(text))
    assert lanerecord.record(project, "lane_1") == json.loads(text)
    monkeypatch.setattr(safefiles, "MAX_FILE", len(text) - 1)
    assert lanerecord.record(project, "lane_1") is None
    connection = cache.refresh(project)
    try:
        assert connection.execute("SELECT * FROM monitors").fetchall() == []
    finally:
        connection.close()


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
