"""The cache (DESIGN §3): a disposable SQLite projection of the event logs at `<root>/local/cache/steward.db`.

It ingests each day file incrementally from the byte offset it reached, and it rebuilds from scratch when its
schema version or its schema is not the one steward makes, when a file shrank or vanished, when an event
arrives that sorts before one already projected, or on `steward cache rebuild`. It is never synced.
"""

from __future__ import annotations

import argparse
import contextlib
import functools
import json
import os
import sqlite3
import stat
import sys
import time
import unicodedata
import urllib.parse
from collections.abc import Callable, Iterable
from pathlib import Path

from steward import clock, eventread, locks, safefiles, shapes
from steward.project import ProjectError, resolve, working_dir
from steward.refusals import Parted, Written, parts

# 2: lanes and expectations projected, and caches from before #14 (repeated ids) rebuilt; 3: expectations met,
# overdue and closed, and pins projected; 4: lane.exited projected (the `exited` status); 5: gates projected;
# 6: the prs mirror; 7: reports and attachments projected; 8: the lease projected, fenced events skipped;
# 9: lane.parked (the `parked` status) and lane.redispatched projected, each only from root; 10: lines of a
# shape no reader takes, or a clock far ahead, skipped (`eventread.accepted`), the latter read again once
# near; 11: `line` the event re-encoded, every control and non-ASCII character escaped
SCHEMA_VERSION = 11

SCHEMA = """
CREATE TABLE files(path TEXT PRIMARY KEY, offset INTEGER NOT NULL, size INTEGER NOT NULL);
-- A line skipped for its clock alone, `wall` more than clock.AHEAD past this host's wall clock, at byte
-- `offset` of the day file `path`: each refresh reads it again once its clock is within that (`_ingest`).
CREATE TABLE ahead(path TEXT NOT NULL, offset INTEGER NOT NULL, wall INTEGER NOT NULL);
CREATE TABLE events(id TEXT PRIMARY KEY, v INTEGER, ts TEXT, hlc TEXT, host TEXT, epoch INTEGER, actor TEXT,
    kind TEXT, subject TEXT, text TEXT, data TEXT, line TEXT NOT NULL);
CREATE INDEX events_order ON events(hlc, host, id);
CREATE INDEX events_kind ON events(kind);
CREATE INDEX events_subject ON events(subject);
CREATE TABLE lanes(id TEXT PRIMARY KEY, dispatch_id TEXT, task_id TEXT, run_id TEXT, host TEXT, name TEXT,
    kind TEXT, repo_id TEXT, pr INTEGER, issue INTEGER, release TEXT, spec_blob TEXT, rules TEXT,
    base_ref TEXT, branch TEXT, worktree_path TEXT, terminal_handle TEXT, backend TEXT, agent TEXT,
    model TEXT, effort TEXT, session_id TEXT, pid INTEGER, pid_start TEXT, status TEXT, outcome TEXT,
    summary TEXT, report_id TEXT, started_at TEXT, done_at TEXT, retired_at TEXT, retire_receipt TEXT,
    redispatched_as TEXT);
CREATE TABLE expectations(id TEXT PRIMARY KEY, lane TEXT, what TEXT, check_cmd TEXT, created_at TEXT,
    due_at TEXT, msg_id TEXT, state TEXT, met_at TEXT, closed_reason TEXT);
-- Read from this host's monitor files on every refresh, never from the logs: a cursor is machine-local.
CREATE TABLE monitors(name TEXT PRIMARY KEY, host TEXT, pid INTEGER, started_at TEXT, last_beat TEXT,
    last_event TEXT, cursor TEXT);
CREATE TABLE pins(id TEXT PRIMARY KEY, text TEXT, until TEXT);
CREATE TABLE gates(id TEXT PRIMARY KEY, repo_id TEXT, pr INTEGER, head TEXT, scope TEXT, since_head TEXT,
    depth INTEGER, lane TEXT, model TEXT, verdict TEXT, body_blob TEXT, comment_url TEXT, report_id TEXT,
    round INTEGER, created_at TEXT);
-- `sections` holds the blob refs of a report's sections, in their order.
CREATE TABLE reports(id TEXT PRIMARY KEY, kind TEXT, title TEXT, repo_id TEXT, pr INTEGER, issue INTEGER,
    release TEXT, lane TEXT, sections TEXT, verdict TEXT, created_at TEXT, updated_at TEXT);
CREATE TABLE attachments(id TEXT PRIMARY KEY, report_id TEXT, name TEXT, mime TEXT, blob TEXT, bytes INTEGER,
    caption TEXT);
-- A report section whose blob was not here when its event was projected: each refresh indexes those whose
-- blob has arrived since (`report.arrived`).
CREATE TABLE unindexed(report_id TEXT, section TEXT);
-- A mirror `steward watch github` writes on every tick, never projected from the logs (DESIGN §3): a rebuild
-- empties it until the next tick. `checks` holds each check on the head as {name, source, state, started,
-- at}, `gate` the last gate verdict line on the head by the account the watcher polls as. `stale_at`, two of
-- the watcher's intervals after the snapshot (`updated_at`), is when its readers stop trusting it.
CREATE TABLE prs(repo_id TEXT, number INTEGER, title TEXT, state TEXT, head TEXT, checks TEXT, gate TEXT,
    updated_at TEXT, stale_at TEXT, PRIMARY KEY(repo_id, number));
-- One row per lease, from the event that took it (`event`), which places it in log order (`UNDER`).
CREATE TABLE lease(epoch INTEGER PRIMARY KEY, host TEXT, taken_at TEXT, released_at TEXT, reason TEXT,
    event TEXT);
"""
SEARCH = "CREATE VIRTUAL TABLE search USING fts5(kind, ref, text)"
# Seconds a connection waits for a lock another process holds on the cache. A refresh holds the write lock for
# a moment, waiting on neither the disk nor a reader of its stderr, so a lock held past this is stuck.
WAIT = 30.0
INSERT = "INSERT OR IGNORE INTO events VALUES (?,?,?,?,?,?,?,?,?,?,?,?)"
# The lease epoch an event of `events` was written under: the highest of the leases taken before it in log
# order, or 0 when its own host took that one, as it held the lease then. An event whose own epoch (0 for none
# steward writes) is below it is fenced (DESIGN §6.2): no projection applied it (`_ingest`), no reader of
# current state reads it (`query`, and `NOT FENCED` in each of their own statements), and `steward log`,
# `steward now` and the viewer mark it.
UNDER = (
    "coalesce((SELECT CASE lease.host WHEN events.host THEN 0 ELSE lease.epoch END FROM lease"
    " JOIN events AS taken ON taken.id = lease.event"
    " WHERE (taken.hlc, taken.host, taken.id) < (events.hlc, events.host, events.id)"
    " ORDER BY lease.epoch DESC LIMIT 1), 0)"
)
FENCED = f"coalesce(CASE typeof(events.epoch) WHEN 'integer' THEN events.epoch END, 0) < {UNDER}"
# What a watcher's file holds (`watchcmd._save`), each field also None: the `monitors` row read from it.
MONITOR = {
    "host": str,
    "pid": int,
    "started_at": str,
    "last_beat": str,
    "last_event": str,
    "cursor": (str, str, str),
}

# Event kind → the function that projects it into the tables above. Later slices register their kinds; every
# other kind, including one a newer steward wrote, stays in `events` only.
PROJECTIONS: dict[str, Callable[[sqlite3.Connection, dict], None]] = {}


class Busy(sqlite3.OperationalError):
    """Another process held a lock on the cache past WAIT, the bound this one waits for it."""


class Unusable(Parted, OSError):
    """The refusal of a cache steward cannot use (#253), with the one remedy, which only the owner can take:
    removing the database and the three files beside it is not atomic, and only the owner can make sure that
    no steward process or lane opens the cache while they go. What SQLite or CPython `said` of it is
    `Written`, so a secret-shaped text in it withholds that alone (`log.recordable`), never the path or
    the remedy."""

    def __init__(self, root: Path, problem: str, said: str):
        super().__init__()
        # Set here, as OSError's own init keeps only the first two of three or more arguments.
        self.args = (
            f"{path(root)} {problem} (",
            Written(said),
            f"), so steward does not use it: while no steward process or lane runs, {safefiles.CACHE_REMEDY}",
        )


class Unreachable(Parted, OSError):
    """The cache's directory, which the system refused steward (a bit a lane took off what it reaches under
    `local/`, #104), in the one form (`locks.refused`): steward's cause and step first, the system's words
    last. An OSError, as every refusal of the cache is, so each caller that catches one still does."""

    def __init__(self, *parts: str):
        super().__init__()
        self.args = parts  # set here, as OSError's own init keeps only the first two of three or more


class _Connection(sqlite3.Connection):
    """The cache open, whose statements run on `_Cursor`s."""

    root: Path

    def execute(self, *args) -> _Cursor:
        return self.cursor(_Cursor).execute(*args)

    def executemany(self, *args) -> _Cursor:
        return self.cursor(_Cursor).executemany(*args)


class _Cursor(sqlite3.Cursor):
    """A statement on the cache, each step of which refuses a cache SQLite reads as no database (#253): a file
    that is none, a cut one, one SQLite replayed a WAL of another database into, as a lane's copy makes, or
    one whose damage left text that is not UTF-8 (`Unusable`). SQLite reads a page only when a step needs it,
    so a refresh may pass and a later read meet it."""

    connection: _Connection

    def execute(self, *args) -> _Cursor:
        return self._step(super().execute, *args)

    def executemany(self, *args) -> _Cursor:
        return self._step(super().executemany, *args)

    def fetchone(self):
        return self._step(super().fetchone)

    def fetchall(self) -> list:
        return self._step(super().fetchall)

    def __next__(self):
        return self._step(super().__next__)

    def _step(self, step, *args):
        try:
            return step(*args)
        except sqlite3.DatabaseError as error:
            # CPython raises the decode error itself, with no SQLite code.
            undecodable = str(error).startswith("Could not decode to UTF-8 column")
            if _code(error) not in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB) and not undecodable:
                raise
            raise Unusable(self.connection.root, "is no database SQLite can read", str(error)) from None


def path(root: Path) -> Path:
    """In a directory of its own, the one under `local/` a Codex lane may write (`plainargv.launch_args`)."""
    return safefiles.local_dir(root) / "cache" / "steward.db"


def monitors_dir(root: Path) -> Path:
    """Machine-local watcher state, outside the disposable cache: `<root>/local/monitors/`."""
    return safefiles.local_dir(root) / "monitors"


def connect(root: Path, *, readonly: bool = False) -> sqlite3.Connection:
    """The one way into the cache, rows by name: it waits up to WAIT seconds for a lock another holds. Refused
    (OSError) when anything but a regular file is at the database's name or one SQLite opens beside it (its
    rollback journal, its WAL and the WAL's index), as a lane may plant there (#208): SQLite follows a link,
    and opens a journal it finds without O_NONBLOCK, so a FIFO hangs it. So is a file with another name at any
    of them, which SQLite writes through, with the cache's one remedy (`safefiles.linked`, #238), and so is a
    cache SQLite reads as no database, wherever a statement meets it (`_Cursor`), or that holds what steward
    cannot clear (`refresh`). Its directory is reached from `local/` (`safefiles.beneath`), made first unless
    `readonly`, so a link on the way refuses (#227); SQLite takes paths alone, so it then opens each file by
    its path (DESIGN §2). One the system refuses is Unreachable."""
    database, local = path(root), safefiles.local_dir(root)
    try:
        directory = safefiles.beneath(local, database.parent, make=not readonly)
        try:
            for name in (
                database.name,
                *(f"{database.name}-{suffix}" for suffix in ("journal", "wal", "shm")),
            ):
                with contextlib.suppress(FileNotFoundError), safefiles.named(database.with_name(name)):
                    found = os.lstat(name, dir_fd=directory)
                    if not stat.S_ISREG(found.st_mode):
                        raise safefiles.planted(database.with_name(name))
                    # SQLite removes the WAL and its index as its last connection closes, and a journal as a
                    # commit ends: an lstat that found the name just before reads the count after, 0, no name.
                    if found.st_nlink > 1:
                        raise safefiles.linked(database.with_name(name), "cache")
        finally:
            os.close(directory)
    except OSError as error:
        if error.errno is None:  # a link or a planted file: steward's own refusal, which names its own remedy
            raise
        raise Unreachable(*locks.refused("steward cannot reach its cache", local, error)) from None
    # `Path.as_uri` as 3.11 writes it: 3.14's imports urllib.request, with http.client, email and ssl.
    uri = "file://" + urllib.parse.quote_from_bytes(bytes(database)) + ("?mode=ro" if readonly else "")
    connection = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=WAIT, factory=_Connection)
    connection.root, connection.row_factory = root, sqlite3.Row
    return connection


def refresh(root: Path, *, rebuild: bool = False) -> sqlite3.Connection:
    """Bring the cache up to date with the logs and return it open; `rebuild` starts it from scratch. Busy
    when another process holds a lock it needs; Unusable when the cache holds a database steward cannot clear:
    another app's, as a lane's copy leaves, with a view named like one of steward's tables, a name `_reset`
    cannot quote, a virtual table of a module this SQLite lacks or the table SQLite keeps for AUTOINCREMENT,
    which steward does not chase one by one."""
    # The modules that register projections, imported here so that every refresh, whatever imported the
    # cache, projects every kind: an event ingested once is never projected later.
    from steward import expect, gate, lanes, leaselog, now, report  # noqa: F401
    from steward.log import recordable, shown  # which imports this module

    connection, warnings, started = connect(root), [], time.monotonic()
    try:
        # The switch to WAL mode reads the header and then writes it, and SQLite does not wait for a lock met
        # between the two (another process's first refresh of a new cache), so it is tried again up to WAIT.
        while True:
            try:
                connection.execute("PRAGMA journal_mode=WAL")
                break
            except sqlite3.OperationalError as error:
                if _code(error) != sqlite3.SQLITE_BUSY or time.monotonic() - started >= WAIT:
                    raise
                time.sleep(0.01)
        # A commit then waits for no disk flush with the write lock held: the cache is disposable, and WAL
        # keeps it whole through a crash, losing at most the last refreshes, which the next one redoes.
        connection.execute("PRAGMA synchronous=NORMAL")
        connection.execute("BEGIN IMMEDIATE")
        try:
            # Another app's database at steward's version, as a lane's copy leaves, may lack steward's tables
            # or add a trigger or an index steward's writes fail on (#253): only a schema identical to the one
            # `_reset` makes in memory with this SQLite, whatever its objects are named, is current.
            made = _made(SCHEMA, SEARCH)
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            current = version == SCHEMA_VERSION and _schema(connection) == made
            if rebuild or not current or not _ingest(connection, root, warnings):
                warnings.clear()  # the replay reads every line again, the skipped ones too
                try:
                    _reset(connection)
                    # What dropping every table leaves (a view, its triggers) each refresh would clear again.
                    why = ", ".join(
                        f"it keeps the {kind} {name}" for kind, name, *_ in _schema(connection) - made
                    )
                except sqlite3.Error as error:
                    # What a database steward did not make raises (a view named like its table, a name it
                    # cannot quote, a module this SQLite lacks); a full disk, an I/O error, any other code is
                    # the host's, and a cache SQLite cannot read refuses as such (`_Cursor`).
                    if _code(error) != sqlite3.SQLITE_ERROR:
                        raise
                    why = str(error)
                if why:
                    raise Unusable(root, "holds a database steward cannot clear", why)
                _ingest(connection, root, warnings)
            report.arrived(connection)
            _read_monitors(connection, root)
            connection.execute("COMMIT")
        except BaseException:
            # SQLite may have rolled back already (a full disk): the error to report is the first, also when
            # the rollback meets a cache SQLite reads as no database (`_Cursor`).
            with contextlib.suppress(sqlite3.Error, OSError):
                connection.execute("ROLLBACK")
            raise
        for warning in warnings:  # after the commit: a reader slow to take stderr never holds the write lock
            print(shown(recordable(*warning)), file=sys.stderr)
    except BaseException as error:  # a warning that cannot be printed too
        connection.close()
        if _code(error) == sqlite3.SQLITE_BUSY:
            waited = time.monotonic() - started
            raise Busy(f"the cache was locked by another process; gave up after {waited:.1f} s") from None
        raise
    return connection


def _code(error: BaseException) -> int:
    """The primary SQLite code of `error`; 0 for one CPython raises itself (a column that is not UTF-8)."""
    return getattr(error, "sqlite_errorcode", 0) & 0xFF


def _schema(connection: sqlite3.Connection) -> set[tuple[str, str, str, str | None]]:
    """Every row of the `sqlite_master` of the database open on `connection`, SQLite's own included, but where
    its pages are."""
    return set(map(tuple, connection.execute("SELECT type, name, tbl_name, sql FROM sqlite_master")))


def _reset(connection: sqlite3.Connection) -> None:
    def tables() -> list[tuple[str, str]]:
        return connection.execute("SELECT name, sql FROM sqlite_master WHERE type = 'table'").fetchall()

    # A virtual table first: dropping it drops its shadow tables, which cannot be dropped on their own.
    for name, sql in tables():
        if sql.upper().startswith("CREATE VIRTUAL TABLE"):
            connection.execute(f'DROP TABLE "{name}"')
    for name, _ in tables():
        connection.execute(f'DROP TABLE "{name}"')
    for statement in filter(str.strip, SCHEMA.split(";")):
        connection.execute(statement)
    # A SQLite build without FTS5 has no search table (`no such module`); nothing else changes.
    try:
        connection.execute(SEARCH)
    except sqlite3.OperationalError as error:
        if _code(error) != sqlite3.SQLITE_ERROR:
            raise
    connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


@functools.cache
def _made(schema: str, search: str) -> frozenset:
    """What `_schema` reads of the cache `_reset` makes from `schema` and `search`, `SCHEMA` and `SEARCH` as
    they are now: made once in a process, as every refresh compares with it (#591)."""
    with contextlib.closing(sqlite3.connect(":memory:")) as memory:
        _reset(memory)
        return frozenset(_schema(memory))


def _read_monitors(connection: sqlite3.Connection, root: Path) -> None:
    """The `monitors` table: one row per watcher file of this host (DESIGN §2)."""
    connection.execute("DELETE FROM monitors")
    for file in sorted(monitors_dir(root).glob("*.json")):
        monitor = shapes.stored(file, MONITOR, top=safefiles.local_dir(root))
        if monitor is not None:  # else removed since the listing, or written by hand: no row
            connection.execute(
                "INSERT OR REPLACE INTO monitors VALUES (?,?,?,?,?,?,?)",
                (
                    file.stem,
                    *(monitor.get(key) for key in ("host", "pid", "started_at", "last_beat", "last_event")),
                    json.dumps(monitor.get("cursor")),
                ),
            )


def has_search(connection: sqlite3.Connection) -> bool:
    return connection.execute("SELECT 1 FROM sqlite_master WHERE name = 'search'").fetchone() is not None


def searchable(text: str) -> str:
    """`text` in the one form `search` holds and is asked in, NFC, so text that is the same to a reader is the
    same to search: unicode61 alone folds only some NFD letters (a Latin one with one diacritic)."""
    return unicodedata.normalize("NFC", text)


def index(connection: sqlite3.Connection, rows: Iterable[tuple[str, str, str]]) -> None:
    """Add each (kind, ref, text) row to `search`, its text `searchable`; a SQLite without FTS5 has none."""
    if has_search(connection):
        connection.executemany(
            "INSERT INTO search(kind, ref, text) VALUES (?, ?, ?)",
            ((kind, ref, searchable(text)) for kind, ref, text in rows),
        )


def _ingest(connection: sqlite3.Connection, root: Path, warnings: list[tuple[str, ...]]) -> bool:
    """Read the bytes each file gained since the last refresh, adding a warning per line skipped, as a
    refusal's parts, and each line skipped for its clock alone once this host's clock is within clock.AHEAD
    of it, as one is after its NTP sync (`ahead`). False when a rebuild is needed instead."""
    known = {row["path"]: (row["offset"], row["size"]) for row in connection.execute("SELECT * FROM files")}
    log, physical = eventread.log_dir(root), clock.millis(clock.now(os.environ))
    seen, new = set(), []
    for file in eventread.log_files(root):
        name = file.relative_to(log).as_posix()
        seen.add(name)
        size = file.stat().st_size
        offset, recorded = known.get(name, (0, -1))
        if size < recorded:
            return False
        if size == recorded == offset:
            continue  # nothing unread; a withheld tail is read again, as a hand may rewrite it
        rows, end, first, skipped = [], offset, 0, 0
        for position, (line, after) in enumerate(eventread.complete_lines(root, file, offset), 1):
            end = after
            if line is not None and not line.strip():
                continue
            row = _row(line, physical)
            if row is None:
                if late := _row(line, clock.MAX_WALL):  # skipped for its clock alone
                    start, wall = after - len(line) - 1, clock.Hlc.parse(late[3]).wall
                    connection.execute("INSERT INTO ahead VALUES (?, ?, ?)", (name, start, wall))
                first, skipped = first or position, skipped + 1
                continue
            # A repeated id (synced input) is ignored, so it reaches neither search nor the projections.
            if connection.execute(INSERT, row).rowcount:
                rows.append(row)
        if skipped:  # one warning a file, however many invalid lines; its name is synced, foreign input
            more = f" and {skipped - 1} more" if skipped > 1 else ""
            where = f", line {first} after byte {offset}{more}"
            warnings.append(("steward: skipped an invalid line in ", Written(str(file)), where))
        index(connection, ((row[7], row[0], row[9]) for row in rows if row[9]))
        connection.execute("INSERT OR REPLACE INTO files VALUES (?, ?, ?)", (name, end, max(size, end)))
        new.extend(rows)
    if known.keys() - seen:
        return False
    bound = (physical + clock.AHEAD,)
    due = connection.execute("SELECT path, offset FROM ahead WHERE wall <= ?", bound).fetchall()
    for name, offset in due:
        line, _ = next(eventread.complete_lines(root, log / name, offset), (None, 0))
        row = _row(line, physical)
        if row is not None and connection.execute(INSERT, row).rowcount:
            index(connection, [(row[7], row[0], row[9])] if row[9] else [])
            new.append(row)
    connection.execute("DELETE FROM ahead WHERE wall <= ?", bound)
    projected = sorted(
        (row for row in new if row[7] in PROJECTIONS), key=lambda row: (row[3], row[4], row[0])
    )
    first = (projected[0][3], projected[0][4], projected[0][0]) if projected else None
    if first and first < _last_projected(connection, {row[0] for row in new}):
        return False  # a late event (another host's, just synced) lands before projected ones: replay all
    newest = "SELECT epoch, host FROM lease ORDER BY epoch DESC LIMIT 1"
    under = connection.execute(newest).fetchone() or (0, None)
    for row in projected:
        if (row[5] if isinstance(row[5], int) else 0) < under[0] and row[4] != under[1]:  # fenced (`FENCED`)
            continue
        PROJECTIONS[row[7]](connection, json.loads(row[11]))
        if row[7].startswith("lease."):
            under = connection.execute(newest).fetchone() or (0, None)
    return True


def _last_projected(connection: sqlite3.Connection, new: set[str]) -> tuple:
    """The (hlc, host, id) of the last event a projection already saw, or () when there is none."""
    kinds = list(PROJECTIONS)
    rows = connection.execute(
        f"SELECT hlc, host, id FROM events WHERE kind IN ({','.join('?' * len(kinds))})"
        " ORDER BY hlc DESC, host DESC, id DESC",
        kinds,
    )
    return next((tuple(row) for row in rows if row[2] not in new), ())


def _row(line: bytes | None, physical: int) -> tuple | None:
    """The `events` row for a log line, or None when it is not one (or None, a line past the bound): an
    invalid line (`eventread.accepted` at this host's wall clock, `physical`), or one SQLite cannot hold.
    Other hosts' lines are foreign input."""
    event = eventread.accepted(line, physical)
    if event is None:
        return None
    data = event.get("data")
    text = data.get("text") if isinstance(data, dict) else None
    try:
        stored = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        # What `log --json` prints: re-encoded here, where a line too deeply nested is skipped, since a
        # reader's stack may decode or encode it no more (#492)
        encoded = json.dumps(event, separators=(",", ":"))
    except RecursionError:  # dumps nests less deeply than loads
        return None
    row = (
        event["id"],
        event.get("v"),
        event.get("ts"),
        event["hlc"],
        event["host"],
        event.get("epoch"),
        event.get("actor"),
        event["kind"],
        event.get("subject"),
        text if isinstance(text, str) else None,
        stored,
        encoded,
    )
    return row if all(map(shapes.bindable, row)) else None


def query(
    connection: sqlite3.Connection,
    *,
    kind: str | None = None,
    subject: str | None = None,
    host: str | None = None,
    actor: str | None = None,
    since: str | None = None,
    fenced: bool = False,
) -> list[sqlite3.Row]:
    """Events matching every given filter, in log order: (hlc, host, id), each with `fenced` (`FENCED`);
    the fenced ones only with `fenced`, which shows them, as no reader of current state reads one. `kind`
    also matches `<kind>.*`."""
    clauses, values = [] if fenced else [f"NOT {FENCED}"], []
    if kind:
        clauses.append("(kind = ? OR substr(kind, 1, ?) = ?)")
        values += [kind, len(kind) + 1, kind + "."]
    for column, value in (("subject", subject), ("host", host), ("actor", actor)):
        if value:
            clauses.append(f"{column} = ?")
            values.append(value)
    if since:
        clauses.append("ts >= ?")
        values.append(since)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    return connection.execute(
        f"SELECT *, {FENCED} AS fenced FROM events {where} ORDER BY hlc, host, id", values
    ).fetchall()


def configure(parser: argparse.ArgumentParser) -> None:
    from steward.cli import global_options

    actions = parser.add_subparsers(title="actions", dest="action", metavar="<action>", required=True)
    actions.add_parser(
        "rebuild",
        parents=[global_options()],
        help="rebuild the cache from the event logs",
        description="Drop the cache and rebuild it from every event log. Every command refreshes it "
        "incrementally on its own, so this is only needed to start over.",
    )


def run(args: argparse.Namespace) -> int:
    from steward.log import inert, recordable

    started = time.perf_counter()
    try:
        root = resolve(args.project, os.environ, working_dir()).root
        connection = refresh(root, rebuild=True)
        count = connection.execute("SELECT count(*) FROM events").fetchone()[0]
        files = connection.execute("SELECT count(*) FROM files").fetchone()[0]
    except (ProjectError, OSError, sqlite3.Error) as error:
        print(inert(f"steward cache {args.action}: {recordable(*parts(error))}"), file=sys.stderr)
        return 1
    elapsed = time.perf_counter() - started
    print(inert(f"rebuilt {path(root)}: {count} events from {files} files in {elapsed:.2f}s"))
    return 0
