"""A watcher that meets a file of its own, a log or a cache it cannot use: it runs on, and says so in one
line."""

import contextlib
import json
import os
import re
import select
import sqlite3
import sys
import time

import pytest
from helpers import CHECKOUT, steward
from logfixtures import LATER, expect, logged, masked, planted, report

from steward import (
    cache,
    eventread,
    events,
    expectwatch,
    inbox,
    inboxwatch,
    lanerecord,
    locks,
    safefiles,
    watch,
    watchcmd,
)


@pytest.mark.parametrize(
    ("earlier", "mode"),
    [
        pytest.param('{"last_event": "\\ud800"}', 0o600, id="surrogate"),
        pytest.param('{"cursor": [1]}', 0o600, id="cursor"),
        pytest.param('{"cursor": ["\\ud800", "", ""]}', 0o600, id="cursor-surrogate"),
        pytest.param(
            "{}", 0, id="unreadable", marks=pytest.mark.skipif(os.geteuid() == 0, reason="root reads it")
        ),
    ],
)
def test_a_watcher_file_steward_cannot_use_is_no_earlier_state(project, watching, earlier, mode):
    # A hand or a lane may write it: the watcher starts as with none, and every tick runs (#202, #203).
    cache.monitors_dir(project).mkdir(parents=True)
    (cache.monitors_dir(project) / "expectations.json").write_text(earlier)
    (cache.monitors_dir(project) / "expectations.json").chmod(mode)
    watcher = watching("expectations", project)
    assert watcher.line() == "START expectations -"
    watcher.quiet(0.5)
    watcher.stop()
    assert watcher.process.stderr.read() == b""


def test_a_watcher_line_without_a_subject_is_skipped_with_a_warning(project, capsys):
    # A lane can write this host's log: one line of the watcher's own kind with a null subject killed the
    # watcher with an AttributeError, and again on every restart, as its cursor never passed it (#452).
    host = events.host_id(project, os.environ, create=False)
    line = {
        "v": 1,
        "id": "01NULL",
        "ts": "2026-10-16T00:00:00.000Z",
        "hlc": "1792097240990-0000",
        "host": host,
    }
    line |= {
        "epoch": 0,
        "actor": "monitor:expectations",
        "kind": "expect.overdue",
        "subject": None,
        "data": {},
    }
    day = eventread.log_dir(project) / host / "2026-10-16.jsonl"
    day.parent.mkdir(parents=True, exist_ok=True)
    day.write_text(json.dumps(line) + "\n")
    monitor, file = {"host": host, "cursor": None}, cache.monitors_dir(project) / "expectations.json"
    watchcmd._emit(
        project, watch.WATCHERS["expectations"], "monitor:expectations", None, monitor, file, lambda: False
    )
    printed = capsys.readouterr()
    assert (printed.out, printed.err) == (
        "",
        f"steward: skipped an invalid line in {day}, line 1 after byte 0\n",
    )


def test_a_watcher_file_whose_cursor_id_holds_a_nul_resumes_from_it(project, watching):
    # The cache takes any id, one holding a NUL too, and the watcher copies the id it printed into its file.
    expect(project, "--what", "printed", "--due", "1m")
    lost = expect(project, "--what", "lost", "--due", "1m", clock="2026-10-16T10:00:01Z")
    expectwatch.tick(project, {**os.environ, **LATER})  # one tick writes both OVERDUEs
    listed = steward("log", "--json", "--kind", "expect.overdue", cwd=project).stdout.splitlines()
    printed = json.loads(listed[0])
    after = printed["id"] + "\0"  # sorts right after the printed one
    monitor = {"last_event": after, "cursor": [printed["hlc"], printed["host"], after]}
    (cache.monitors_dir(project) / "expectations.json").write_text(json.dumps(monitor))
    rearmed = watching("expectations", project, LATER)
    assert rearmed.line() == f"START expectations {printed['id']}\\x00"
    assert rearmed.line() == f'OVERDUE {lost} "lost" was due 2026-10-16T10:01:01.000Z'


def test_a_watcher_waits_for_a_busy_cache_and_past_the_bound_says_in_one_line_it_skipped_a_tick(
    project, watching
):
    # Another process's refresh holds the cache's write lock for a moment; one held past the bound is stuck,
    # and the watcher says so once instead of printing SQLite's error (#117). The bound is cut to 3 s here.
    launcher = (
        sys.executable,
        "-c",
        "import sys; from steward import cache, cli; cache.WAIT = 3; sys.exit(cli.main())",
    )
    cache.refresh(project).close()  # in WAL mode, as a project's cache is once any command has run
    watcher = watching("lanes", project, env={"PYTHONPATH": str(CHECKOUT)}, launcher=launcher)
    assert watcher.line().startswith("START lanes ")
    with contextlib.closing(sqlite3.connect(cache.path(project), isolation_level=None)) as holder:
        holder.execute("BEGIN IMMEDIATE")
        time.sleep(1)  # several ticks' worth, within the bound: the next tick waits here
        holder.execute("COMMIT")
        watcher.quiet()
        holder.execute("BEGIN IMMEDIATE")  # now past the bound
        assert select.select([watcher.process.stderr], [], [], 40)[0]
        line = os.read(watcher.process.stderr.fileno(), 4096).decode()
        holder.execute("COMMIT")  # within the bound of the tick already waiting, which then runs
    prefix = "steward watch lanes: skipped a tick: the cache was locked by another process; gave up after "
    said = re.fullmatch(re.escape(prefix) + r"(.+) s\n", line)
    assert said and float(said[1]) >= 3  # SQLite gives up once its waits add up to the bound
    watcher.quiet()
    watcher.stop()  # it ran on: a stop ends it with 0
    assert watcher.rest() == ([], "")


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode-000 file")
def test_a_watcher_that_cannot_read_a_log_file_says_so_once_a_tick_and_runs_on(project, watching):
    # A synced day file this user cannot read fails the tick's refresh and then the print's, alike; the next
    # tick, with the file readable again, delivers. The file is made after START, whose event would fail on it
    # too (the next test). Each tick is held at a lock, never timed: a tick of `watch inbox` takes the pull
    # lock, then the deliver lock, which it holds through its refresh and so the cache's write lock.
    cache.refresh(project).close()  # the cache whose write lock the test holds
    monitors = cache.monitors_dir(project)
    directory = eventread.log_dir(project) / "other-0000"
    directory.mkdir()
    unreadable = directory / "2026-10-16.jsonl"

    # The first tick waits.
    with locks.locked(monitors / "inbox.pull.lock", top=safefiles.local_dir(project), cause="held"):
        watcher = watching("inbox", project)
        assert watcher.line() == "START inbox -"
        unreadable.touch(mode=0o000)
        holder = sqlite3.connect(cache.path(project), isolation_level=None)
        holder.execute("BEGIN IMMEDIATE")
    try:
        deadline = time.monotonic() + 20
        while not watch.running(project, "inbox.deliver"):  # then here, past the pull lock
            assert time.monotonic() < deadline, "the first tick never took the deliver lock"
            time.sleep(0.01)
        # The next tick waits.
        with locks.locked(monitors / "inbox.pull.lock", top=safefiles.local_dir(project), cause="held"):
            holder.execute("COMMIT")
            assert select.select([watcher.process.stderr], [], [], 20)[0]  # the first tick ended
            said = os.read(watcher.process.stderr.fileno(), 4096).decode()
            unreadable.chmod(0o644)  # before the report, whose event reads every host's newest file
            report(project, "lane_1", "lane.ask", {"question": "Which way?"})
    finally:
        unreadable.chmod(0o644)
        holder.close()
    assert masked(watcher.line()) == "DELIVERY d_* 1 question"  # it ran on: the next tick delivered
    watcher.stop()
    said += watcher.rest()[1]
    assert said == f"steward watch inbox: [Errno 13] Permission denied: '{unreadable}'\n"


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode-000 file")
def test_a_watcher_that_cannot_read_a_log_file_says_so_at_start_and_stop_too_and_runs_on(project, watching):
    # Start-up and stop each append an event, which reads every host's newest file; each says so in one
    # line, as the tick between them does. The next tick is an hour away, so the first is the only one.
    directory = eventread.log_dir(project) / "other-0000"
    directory.mkdir()
    unreadable = directory / "2026-10-16.jsonl"
    unreadable.touch(mode=0o000)
    try:
        watcher = watching("lanes", project, interval=3600)
        assert watcher.line().startswith("START lanes ")  # it runs on
        said = b""
        while said.count(b"\n") < 2:  # start-up's line and the tick's
            assert select.select([watcher.process.stderr], [], [], 20)[0], said
            chunk = os.read(watcher.process.stderr.fileno(), 4096)
            assert chunk, f"the watcher exited ({watcher.process.wait(timeout=20)}) after: {said}"
            said += chunk
        watcher.stop()  # between ticks: it exits 0
    finally:
        unreadable.chmod(0o644)
    said += watcher.rest()[1].encode()
    assert said.decode() == f"steward watch lanes: [Errno 13] Permission denied: '{unreadable}'\n" * 3


def test_a_long_cursor_a_lane_wrote_in_a_watchers_file_with_the_blob_store_planted_stops_no_start_or_stop(
    project, watching
):
    # The start and stop name the last event the watcher printed, as its file holds it, which a lane may
    # write: a cursor a few KB long moved to a blob, which raised (#291). Only an id steward makes is named.
    store = planted(project)
    cache.monitors_dir(project).mkdir(parents=True)
    (cache.monitors_dir(project) / "lanes.json").write_text(json.dumps({"last_event": "e" * 5000}))
    watcher = watching("lanes", project)
    assert watcher.line() == f"START lanes {'e' * 5000}"
    watcher.stop()
    assert watcher.process.stderr.read() == b""
    started, stopped = logged(project, "monitor")
    assert (started["data"]["cursor"], stopped["data"]["cursor"]) == (None, None)
    assert not any(store.iterdir())


@pytest.mark.parametrize("surface", ["tick", "inbox pull"])
def test_a_refusal_a_watcher_meets_is_one_line(project, monkeypatch, capsys, surface):
    # A Monitor takes each line for one of steward's: what git or Orca said over several lines is one (#151).
    said = "check exited 1: first\nsecond"

    def refuse(*args, **kwargs):
        raise (watchcmd.Refused if surface == "tick" else inbox.orca.Unanswered)(said)

    if surface == "tick":
        watch.attempt("lanes", refuse)
        prefix = "steward watch lanes"
    else:
        lanerecord.write_record(project, "lane_x", {"backend": "orca", "run": "run_a"})
        monkeypatch.setattr(inbox.orcamessages, "check", refuse)
        inboxwatch._tick(project, dict(os.environ), 0.0)
        prefix = "steward: the Orca inbox"
    assert capsys.readouterr().err == f"{prefix}: check exited 1: first second\n"
