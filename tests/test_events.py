import argparse
import errno
import fcntl
import itertools
import json
import multiprocessing
import os
import re
import resource
import shutil
import sqlite3
import subprocess
import threading
import time
import tracemalloc
from pathlib import Path

import pytest
from helpers import CHECKOUT, GITHUB_TOKEN, TIMEOUT, chained, old_host_id, on_host, steward

from steward import (
    blobs,
    cache,
    config,
    dispatch,
    doctor,
    environment,
    events,
    expect,
    inbox,
    init,
    lanes,
    orca,
    plain,
    watch,
)
from steward.lanecmd import recordable
from steward.orcabackend import OrcaBackend
from steward.project import ProjectError, Resolution, register, registered, registry_path, resolve


def log_lines(root):
    return [json.loads(line) for line in steward("log", "--json", "--project", str(root)).stdout.splitlines()]


def _append_many(root, count):
    for number in range(count):
        events.append(Path(root), "test.tick", actor="root", data={"n": number}, environ=os.environ)


def test_concurrent_appenders_never_interleave_and_their_clock_only_rises(project):
    context = multiprocessing.get_context("spawn")
    workers = [context.Process(target=_append_many, args=(str(project), 200)) for _ in range(8)]
    for worker in workers:
        worker.start()
    deadline = time.monotonic() + TIMEOUT  # one bound for all: a deadlocked lock holds every worker
    for worker in workers:
        worker.join(deadline - time.monotonic())
    exits = [worker.exitcode for worker in workers]
    assert exits == [0] * 8, f"the appenders' exits after at most {TIMEOUT} s, None for one still appending"

    files = events.log_files(project)
    lines = [line for file in files for line in file.read_bytes().split(b"\n")[:-1]]
    parsed = [json.loads(line) for line in lines]
    assert len(parsed) == 1600
    assert len({event["id"] for event in parsed}) == 1600
    assert all(file.read_bytes().endswith(b"\n") for file in files)
    clocks = [event["hlc"] for event in parsed]
    assert clocks == sorted(clocks) and len(set(clocks)) == 1600


def test_a_fifo_named_like_a_day_file_holds_no_lines_and_blocks_no_append(project):
    # A lane can make one in a log directory: main opened it blocking for the latest clock, so every append
    # hung (#206). It is no day file: the note is written and read.
    for host in (events.host_id(project, os.environ, create=False), "other-0000"):
        (events.log_dir(project) / host).mkdir(parents=True, exist_ok=True)
        os.mkfifo(events.log_dir(project) / host / "2099-01-01.jsonl")
    noted = steward("note", "after", "--project", str(project), timeout=30)
    assert noted.returncode == 0, noted.stderr
    assert [event["data"]["text"] for event in log_lines(project) if event["kind"] == "note"] == ["after"]


@pytest.mark.parametrize("unusable", ["link", "fifo", "fifo a lane holds open"])
def test_an_append_to_a_day_file_that_is_no_regular_file_refuses_in_one_line(project, tmp_path, unusable):
    # The readers skip such a day file, so a line written there is never read back: 1f4f751's append exited 0
    # and wrote through a link to its target, or into a FIFO a lane holds open. One no reader holds must
    # refuse at once, not wait for a reader (#206). A link's first hop may read as steward's own day file
    # moved elsewhere while its chain ends at a file of the owner's, which 4f1035d's remedy then had the owner
    # copy into the synced log: steward follows no link, so its remedy is to remove it.
    day = events.log_dir(project) / events.host_id(project, os.environ, create=False) / "2099-01-01.jsonl"
    day.parent.mkdir(parents=True, exist_ok=True)
    target, reader, clock = tmp_path / "outside", None, {"STEWARD_CLOCK": "2099-01-01T12:00:00Z"}
    target.touch()
    if unusable == "link":
        hop = tmp_path / "x" / day.relative_to(project)
        hop.parent.mkdir(parents=True)
        hop.symlink_to(target)
        day.symlink_to(hop)
    else:
        os.mkfifo(day)
        if unusable == "fifo a lane holds open":
            reader = os.open(day, os.O_RDONLY | os.O_NONBLOCK)
    try:
        noted = steward("note", "lost", "--project", str(project), env=clock, timeout=30)
        stray = target.read_bytes() if reader is None else os.read(reader, 4096)
    finally:
        if reader is not None:
            os.close(reader)
    assert noted.returncode == 1 and len(noted.stderr.splitlines()) == 1, noted.stderr
    assert stray == b""
    assert [event for event in log_lines(project) if event["kind"] == "note"] == []
    if unusable == "link":
        line = f"{day} is a link, so steward does not use it: {events.REMEDY}. It leads to: {hop}"
        assert noted.stderr == f"steward note: {line}\n"
        day.unlink()  # the remedy
        assert steward("note", "kept", "--project", str(project), env=clock, timeout=30).returncode == 0
        assert [event["data"]["text"] for event in log_lines(project) if event["kind"] == "note"] == ["kept"]
        assert target.read_bytes() == b""


def test_a_link_names_its_target_with_the_link_remedy_and_nothing_is_stated_through_it(tmp_path, monkeypatch):
    # be00096 chose its line with a stat through the link, which blocks on a hung mount or starts an
    # automount, and gave a target it could not stat (EACCES, as the hook says) the line of a dangling link
    # (#266).
    link, target, through = tmp_path / "blobs", tmp_path / "mount" / "blobs", []
    link.symlink_to(target)
    real = os.stat

    def stat(path, *args, follow_symlinks=True, **kwargs):
        if follow_symlinks and os.fspath(path) == os.fspath(link):
            through.append(path)
            raise PermissionError(errno.EACCES, "Permission denied", path)
        return real(path, *args, follow_symlinks=follow_symlinks, **kwargs)

    monkeypatch.setattr(os, "stat", stat)
    said = str(events.planted(link))
    assert (said, through) == (
        f"{link} is a link, so steward does not use it: {events.REMEDY}. It leads to: {target}",
        [],
    )


@pytest.mark.parametrize(
    ("kind", "case"),
    [
        ("data", "outward"),
        ("data", "planted"),
        ("lock", "planted"),
        ("cache", "planted"),
        ("cache", "a planted WAL"),
    ],
)
def test_a_file_with_another_name_refuses_in_one_line_with_a_remedy_that_recovers_it_with_nothing_lost(
    project, tmp_path, kind, case
):
    # b0f5b3a wrote through a second name, to whatever file it named (#238), and each later remedy failed in
    # one case: removing a day file whose second name a lane's `ln` or the owner's `cp -al` made lost its
    # events on every host it syncs to (429d6a6), and a copy kept the owner's file at the cache's name
    # (2d6e36c), or a WAL of the owner's database beside it, which SQLite replayed (bab8641), so no command
    # opened the cache again, and none named a remedy.
    day = "2099-01-02" if (kind, case) == ("data", "planted") else "2099-01-01"  # a day file not there yet
    clock = {"STEWARD_CLOCK": f"{day}T12:00:00Z"}
    assert steward("note", "kept", cwd=project, env={"STEWARD_CLOCK": "2099-01-01T12:00:00Z"}).returncode == 0
    if kind == "data":
        name, command = (
            events.log_dir(project) / events.host_id(project, os.environ, create=False) / f"{day}.jsonl",
            ["note", "after"],
        )
    elif kind == "lock":
        closed, open_ = (
            steward("expect", "add", "--what", what, "--due", "1d", cwd=project).stdout.strip()
            for what in "ab"
        )
        assert steward("expect", "close", closed, cwd=project).returncode == 0  # which makes the lock
        name, command = cache.monitors_dir(project) / "expectations.state.lock", ["expect", "close", open_]
    else:
        name, command = Path(f"{cache.path(project)}{'-wal' if case == 'a planted WAL' else ''}"), ["log"]
    noted = [event["data"]["text"] for event in log_lines(project) if event["kind"] == "note"]  # a cache too
    other = tmp_path / "other"
    if case == "outward":  # steward's own file, given a second name
        os.link(name, other)
    else:  # a file of the owner's, linked at the name
        if case == "a planted WAL":  # one a crash left: frames of the pages an update changed, none of page 1
            owner = sqlite3.connect(tmp_path / "owner.db", isolation_level=None)
            owner.execute("PRAGMA journal_mode=WAL")
            owner.execute("CREATE TABLE t (x)")
            owner.executemany("INSERT INTO t VALUES (?)", [("a" * 1000,)] * 100)
            owner.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            owner.execute("PRAGMA wal_autocheckpoint=0")
            owner.execute("UPDATE t SET x = ?", ("b" * 1000,))
            other.write_bytes((tmp_path / "owner.db-wal").read_bytes())
            owner.close()
        else:
            other.write_text("the owner's notes\n")
        name.unlink(missing_ok=True)
        os.link(other, name)
    held = other.read_bytes()
    refused = steward(*command, cwd=project, env=clock, timeout=30)
    assert refused.returncode == 1 and len(refused.stderr.splitlines()) == 1, refused.stderr
    assert str(events.linked(name, kind)) in refused.stderr
    if kind == "data":  # the remedy
        copy = name.with_name("copy")
        copy.write_bytes(name.read_bytes())
        os.replace(copy, name)
    else:  # the lock, or every file of the cache
        family = [Path(f"{cache.path(project)}{suffix}") for suffix in ("", "-journal", "-wal", "-shm")]
        for file in family if kind == "cache" else [name]:
            file.unlink(missing_ok=True)
    after = steward(*command, cwd=project, env=clock)
    assert after.returncode == 0, after.stderr
    now = [event["data"]["text"] for event in log_lines(project) if event["kind"] == "note"]
    assert now == noted + (["after"] if kind == "data" else [])
    assert other.read_bytes() == held


@pytest.mark.parametrize("planted", ["fifo", "link"])
@pytest.mark.parametrize("writer", ["watcher cursor", "kept runs", "launch record", "registry"])
def test_a_fifo_or_link_planted_at_a_writers_pid_named_staging_file_neither_hangs_nor_redirects_it(
    tmp_path, writer, planted
):
    # Main staged each at `<name>.<pid>`, a name a lane can predict: a FIFO there hung the write, and through
    # a link it wrote the link's target, then renamed the link into place (#208).
    root, outside, pid = tmp_path / "root", tmp_path / "outside", os.getpid()
    cursor, kept = cache.monitors_dir(root) / "lanes.json", cache.monitors_dir(root) / inbox.KEPT
    registry = registry_path(os.environ)
    lanes.write_record(root, "lane_a", {"backend": "plain"})
    target, write, read, expected = {
        "watcher cursor": (
            cursor,
            lambda: watch._save(root, cursor, {"pid": 1}),
            lambda: events.stored(cursor, {"pid": int}, top=events.local_dir(root)),
            {"pid": 1},
        ),
        "kept runs": (kept, lambda: inbox.keep(root, "run_a", True), lambda: inbox.kept(root), {"run_a"}),
        "launch record": (
            lanes.record_path(root, "lane_a"),
            lambda: lanes.update_record(root, "lane_a", session="s"),
            lambda: (lanes.record(root, "lane_a") or {}).get("session"),
            "s",
        ),
        "registry": (
            registry,
            lambda: register(root, os.environ),
            lambda: registered(os.environ),
            [root],
        ),
    }[writer]
    staging = target.with_name(f"{'' if target == registry else '.'}{target.name}.{pid}")
    staging.parent.mkdir(parents=True, exist_ok=True)
    outside.touch()
    os.mkfifo(staging) if planted == "fifo" else staging.symlink_to(outside)
    thread = threading.Thread(target=write)
    thread.start()
    thread.join(5)
    if hung := thread.is_alive():  # free it, with a reader of the FIFO it waits for
        reader = os.open(staging, os.O_RDWR)
        thread.join()
        os.close(reader)
    assert not hung
    assert read() == expected and not target.is_symlink() and outside.read_bytes() == b""


@pytest.mark.parametrize(
    ("writer", "planted"),
    [
        ("lane log, spawn", "fifo"),
        ("lane log, spawn", "link"),
        ("lane log, supervise", "fifo"),
        ("lane log, supervise", "link"),
        ("mcp config", "fifo"),
        ("mcp config", "link"),
        (".gitignore", "link"),
        ("launch record lock", "link"),
        ("kept runs lock", "link"),
        ("orca lock", "link"),
        ("cache", "link"),
        ("lane log, spawn", "hard link"),
        ("lane log, supervise", "hard link"),
        ("launch record lock", "hard link"),
        ("kept runs lock", "hard link"),
        ("orca lock", "hard link"),
        ("cache's shared memory", "hard link"),
    ],
)
def test_a_fifo_or_link_planted_at_a_file_steward_writes_in_place_neither_hangs_nor_redirects_it(
    tmp_path, writer, planted
):
    # Main opened each at its own name, following a link and blocking on a FIFO: a FIFO hung the open, and
    # through a link it created or wrote the link's target (#208), and through a second name it wrote or
    # locked the other file (#238). Each is refused with its remedy (for a second name, its kind's remedy,
    # `events.linked`), or replaced, or kept.
    root, outside = tmp_path / "root", tmp_path / "outside"
    worktree, environ = plain.worktrees_dir(root) / "lane_a", {**os.environ, "STEWARD_TMUX": "no-tmux"}
    # A last supervisor tmux found no session of (`plain.resolve`): nothing for the relaunch to end first.
    record = {"backend": "plain", "worktree": str(worktree), "argv": ["true"], "supervisor": {"via": "tmux"}}
    for lane in ("lane_a", "lane_b"):
        lanes.write_record(root, lane, record)
    (root / "project.toml").write_text("")
    (root / "local" / "host-id").write_text("host-0123abcd\n")  # as `init` makes it

    def popen(*args, **kwargs):  # main's spawn reached it: start nothing
        raise OSError("not started")

    def alone():
        with orca._alone(root, "it creates nothing"):
            pass

    target, write = {
        "lane log, spawn": (
            worktree.with_name("lane_a.log"),
            lambda: plain.spawn(root, "lane_a", environ, relaunch=True),
        ),
        "lane log, supervise": (
            worktree.with_name("lane_b.log"),  # a record with no agent: no supervisor runs one
            lambda: plain.supervise(root, "lane_b", environ, relaunch=False),
        ),
        "mcp config": (
            worktree.with_name("lane_a.mcp.json"),
            lambda: dispatch.write_mcp_config(root, worktree),
        ),
        ".gitignore": (root / ".gitignore", lambda: init._repository(root)),
        "launch record lock": (
            lanes.record_path(root, "lane_a").with_name("lane_a.launch.lock"),
            lambda: lanes.update_record(root, "lane_a", session="s"),
        ),
        "kept runs lock": (
            cache.monitors_dir(root) / f"{inbox.KEPT}.lock",
            lambda: inbox.keep(root, "run_a", True),
        ),
        "orca lock": (root / "local" / "orca.lock", alone),
        "cache": (cache.path(root), lambda: cache.refresh(root).close()),
        "cache's shared memory": (Path(f"{cache.path(root)}-shm"), lambda: cache.refresh(root).close()),
    }[writer]
    target.parent.mkdir(parents=True, exist_ok=True)
    outside.mkdir()
    # A link to a file that is not there yet: nothing steward writes may appear in `outside`. A hard link to
    # an empty one there: nothing may be written to it.
    if planted == "hard link":
        (outside / "x").touch()
        os.link(outside / "x", target)
    else:
        os.mkfifo(target) if planted == "fifo" else target.symlink_to(outside / "x")
    raised = []

    def run():
        try:
            write()
        except BaseException as error:
            raised.append(error)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(plain.subprocess, "Popen", popen)
        thread = threading.Thread(target=run)
        thread.start()
        thread.join(5)
        if hung := thread.is_alive():  # free it, with a reader of the FIFO it waits for
            reader = os.open(target, os.O_RDWR)
            thread.join()
            os.close(reader)
    assert not hung
    assert all(isinstance(error, (OSError, dispatch.Refused, ProjectError)) for error in raised), raised
    said = [str(error) for error in raised]
    if writer == "lane log, supervise":  # which records its refusal as the lane's exit (#245)
        connection = cache.refresh(root)
        rows = cache.query(connection, kind="lane.exited", subject=lanes.subject("lane_b"))
        said += [json.loads(row["line"])["data"]["error"] for row in rows]
        connection.close()
    kind = "cache" if writer.startswith("cache") else "data" if writer.startswith("lane log") else "lock"
    remedy = str(events.linked(target, kind)) if planted == "hard link" else "remove"  # it, or the link
    assert all(remedy in refusal for refusal in said), said
    assert [file.read_bytes() for file in outside.iterdir()] == ([b""] if planted == "hard link" else [])
    assert said or planted != "hard link"


@pytest.mark.parametrize(
    ("writer", "linked"),
    [
        ("event", "state/log"),
        ("event", "state/log/<host>"),
        ("event", "state"),
        # no log directory of its own yet: the lock's walk is the one guard against making it in the target
        ("event, the first from this host", "state/log"),
        ("event, the host's directory swapped after its lock", "state/log/<host>"),
        # no day file there yet, so none is read under the lock: the day file's own open is the one guard
        ("event, the host's directory swapped after its lock, empty", "state/log/<host>"),
        ("blob", "state"),
        ("blob, read", "state"),
        ("lane lock", "local/lanes"),
        ("lane lock, probed", "local/lanes"),
        ("launch record", "local/lanes"),
        ("launch record, updated", "local/lanes"),
        ("launch record, read", "local/lanes"),
        ("lane log", "local/worktrees"),
        ("mcp config", "local/worktrees"),
        ("kept runs", "local/monitors"),
        ("kept runs, read", "local/monitors"),
        ("inbox pull", "local/monitors"),
        ("inbox delivery", "local/monitors"),
        ("watcher", "local/monitors"),
        ("watcher's lock", "local/monitors"),
        ("watcher's file, read", "local/monitors"),
        ("expectation's check", "local/monitors"),
        ("expectation's check, added", "local/monitors"),
        ("expectations' lock", "local/monitors"),
        ("cache", "local/cache"),
        ("cache, another host's day file", "state/log"),
        ("another host's day file", "state/log/other-0000"),
    ],
)
def test_a_link_in_place_of_a_directory_on_the_way_leads_nothing_steward_writes_or_reads_elsewhere(
    project, tmp_path, monkeypatch, writer, linked
):
    # O_NOFOLLOW guards only the last name of a path: on main a lane that put a link in place of a directory
    # on the way to a file steward writes, or reads and acts on, led it into the link's target, there before
    # the open or swapped in after the lock (#227). Each directory below the root or its local/ is opened in
    # the one above it, never through a link: a write refuses with steward's cause and remedy first and where
    # the link leads behind its marker, and a read takes nothing from there.
    host, outside, root = events.host_id(project, os.environ, create=False), tmp_path / "outside", project
    directory = root / linked.replace("<host>", host)
    lanes.write_record(root, "lane_a", {"backend": "plain", "kind": "author"})
    events.append(root, "test.first", actor="root", environ=os.environ)  # this host's log directory
    blob = blobs.put(root, b"the brief")
    cache.refresh(root).close()
    ident, ran = "exp_" + events.ulid(0), tmp_path / "ran"
    (cache.monitors_dir(root) / "checks").mkdir(parents=True)
    (cache.monitors_dir(root) / "checks" / ident).write_text(f"touch '{ran}'")
    plain.worktrees_dir(root).mkdir()
    # by hand, as `keep` would leave its lock there, which hides a lock taken through the link
    (cache.monitors_dir(root) / inbox.KEPT).write_text('["run_kept"]')
    beat = {"host": host, "pid": 1, "started_at": "2026-10-16T00:00:00Z", "last_beat": "2026-10-16T00:00:00Z"}
    watch._save(root, cache.monitors_dir(root) / "inbox.json", beat)
    if writer.endswith("from this host"):
        shutil.rmtree(events.log_dir(root) / host)
    if writer.endswith("empty"):
        for file in directory.iterdir():
            file.unlink()
    if writer.endswith("another host's day file"):
        other = events.log_dir(root) / "other-0000"
        other.mkdir()
        forged = {"v": 1, "id": "01FORGED", "ts": "2026-10-16T00:00:00.000Z", "hlc": "1792097240990-0000"}
        forged |= {"host": "other-0000", "epoch": 0, "actor": "root", "kind": "note", "subject": ""}
        (other / "2026-10-16.jsonl").write_text(json.dumps(forged) + "\n")

    def swap():
        directory.rename(outside)
        directory.symlink_to(outside)

    def tree(top):  # every directory and file, with its bytes
        return {path.relative_to(top): path.is_file() and path.read_bytes() for path in top.rglob("*")}

    def lock():
        with lanes.locked(root, "lane_a"):
            pass

    def ingested():
        connection = cache.refresh(root)
        try:
            return [row["id"] for row in cache.query(connection, host="other-0000")]
        finally:
            connection.close()

    def monitors():
        connection = cache.refresh(root)
        try:
            return connection.execute("SELECT name FROM monitors").fetchall()
        finally:
            connection.close()

    act, taken = {  # what it does, and for a read, what it gives when it takes nothing from the link's target
        "event": (lambda: events.append(root, "note", actor="root", environ=os.environ), None),
        "blob": (lambda: blobs.put(root, b"another brief"), None),
        "blob, read": (lambda: blobs.get(root, blob), None),
        "lane lock": (lock, None),
        "lane lock, probed": (lambda: lanes.held(root, "lane_a"), None),  # never "free" for a link's target
        "launch record": (lambda: lanes.write_record(root, "lane_b", {"backend": "plain"}), None),
        "launch record, updated": (lambda: lanes.update_record(root, "lane_a", session="s"), None),
        "launch record, read": (lambda: lanes.record(root, "lane_a"), [None]),
        "lane log": (lambda: plain.open_log(root, "lane_a").close(), None),
        "mcp config": (lambda: dispatch.write_mcp_config(root, plain.worktrees_dir(root) / "lane_a"), None),
        "kept runs": (lambda: inbox.keep(root, "run_a", True), None),
        "kept runs, read": (lambda: inbox.kept(root), [set()]),
        "inbox pull": (lambda: inbox.deliver(root, os.environ, actor="root"), None),
        "inbox delivery": (lambda: inbox.deliver(root, os.environ, actor="root", pull=False), None),
        "watcher": (lambda: watch._watch(root, "inbox", None, 0.1, dict(os.environ)), None),
        "watcher's lock": (lambda: watch.running(root, "inbox"), None),  # never "stopped" for a link's target
        "watcher's file, read": (monitors, [[]]),
        "expectation's check": (
            lambda: expect._passes(root, expect._check_path(root, ident), os.environ),
            [False],
        ),
        "expectation's check, added": (
            lambda: expect.add(root, argparse.Namespace(lane=None, check="true", what="", due=9), os.environ),
            None,
        ),
        "expectations' lock": (lambda: expect.close_lane(root, os.environ, "lane_a"), None),
        "cache": (lambda: cache.refresh(root).close(), None),
        "cache, another host's day file": (lambda: cache.refresh(root).close(), None),
        "another host's day file": (ingested, [[]]),
    }[writer.partition(", the")[0]]
    if "after its lock" in writer:  # by a lane, once steward holds the host's lock
        before, flock = tree(directory), fcntl.flock

        def swapped(descriptor, operation):
            flock(descriptor, operation)
            if operation == fcntl.LOCK_EX and not directory.is_symlink():
                swap()

        monkeypatch.setattr(fcntl, "flock", swapped)
    else:
        swap()
        before = tree(outside)
    if taken:
        assert [act()] == taken and not ran.exists()
    else:
        with pytest.raises(OSError) as refused:
            act()
        assert str(refused.value) == (
            f"{directory} is a link, so steward does not use it: {events.REMEDY}. It leads to: {outside}"
        )
    assert tree(outside) == before


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes in a read-only directory")
@pytest.mark.parametrize("write", ["a file in a directory it makes", "a file it replaces"])
def test_a_refusal_below_a_walked_directory_names_the_whole_path(project, write):
    # On 8508953 a call relative to a walked directory's descriptor refused with only the name it was given
    # ('checks', '.kept.json.<hex>'), so the refusal said not where (#227): each names the whole path.
    monitors, local = cache.monitors_dir(project), events.local_dir(project)
    monitors.mkdir(parents=True)
    monitors.chmod(0o555)
    try:
        with pytest.raises(PermissionError) as refused:
            if write == "a file it replaces":
                events.replace(monitors / "kept.json", "[]", top=local)
            else:
                events.regular(monitors / "checks" / "exp_1", os.O_WRONLY | os.O_CREAT, top=local)
    finally:
        monitors.chmod(0o755)
    named = Path(refused.value.filename)
    if write == "a file it replaces":
        assert named.parent == monitors and named.name.startswith(".kept.json.")
    else:
        assert named == monitors / "checks"
    assert str(named) in str(refused.value)


@pytest.mark.parametrize(
    ("reader", "planted"),
    [
        # A hard link at host-id is read (#392): a lane that could make one could read what it names itself,
        # and write any file there (#336)
        *(
            case
            for case in itertools.product(
                ["registry", "host id", "project.toml", "rule snippet"],
                ["fifo", "link", "hard link", "link to a secret-shaped name"],
            )
            if case != ("host id", "hard link")
        ),
        # a FIFO, a socket or a FIFO at mode 000 there: test_cache's row of `now` (#206)
        ("watcher lock", "link"),
        ("watcher lock", "hard link"),
        ("lane lock", "hard link"),
    ],
)
def test_a_file_planted_where_steward_only_reads_neither_hangs_nor_is_read_through(tmp_path, reader, planted):
    # a4d8378 opened each plainly: a FIFO hung every command that read the registry, the host id, the
    # project's config or a rule snippet, and through a link, a hard one too, each read what it named, or
    # probed its lock (#225). Each refuses in one line with its remedy (the owner's own file at a name only
    # the owner writes), whose secret-shaped target alone is withheld (#261). The registry's lists every root
    # again, as steward makes it anew with the next init's alone (#421). A planted link at a lock, which
    # no watcher can hold (`watch.locked` refuses it), reads as free, so `now`, `doctor` and the viewer still
    # finish (#206): never as the lock of what it names, held here. A held lock with a second name is held:
    # b2e2a15 read it as free, so `inbox drain` and `lane retire` pulled beside the live inbox watcher, and
    # the inbox missed a lane start still in `worker-start` (`OrcaBackend._dispatching`).
    secret = planted.endswith("secret-shaped name")
    root, outside = tmp_path / "root", tmp_path / (GITHUB_TOKEN if secret else "outside")
    path, read, whose = {
        "registry": (registry_path(os.environ), lambda: registered(os.environ), "steward"),
        "host id": (
            root / "local" / "host-id",
            lambda: events.host_id(root, os.environ, create=True),
            "steward",
        ),
        "watcher lock": (cache.monitors_dir(root) / "inbox.lock", lambda: watch.running(root, "inbox"), None),
        "lane lock": (
            lanes.state_dir(root) / "lane_1.lock",
            OrcaBackend(root, os.environ)._dispatching,
            None,
        ),
        "project.toml": (root / "project.toml", lambda: config.read(root), "owner"),
        "rule snippet": (
            root / "rules" / "cpu.md",
            lambda: dispatch.snippets(config.load(root), "author"),
            "owner",
        ),
    }[reader]
    path.parent.mkdir(parents=True, exist_ok=True)
    if reader == "rule snippet":
        (root / "project.toml").write_text('[rules]\nauthor = ["cpu"]\n')
    elif reader == "lane lock":  # as `lane start` records it before its `worker-start`
        lanes.record_path(root, "lane_1").write_text(json.dumps({"backend": "orca", "run": "run_1"}))
    outside.write_text("")
    if planted == "fifo":
        os.mkfifo(path)
    elif planted == "hard link":
        os.link(outside, path)
    else:
        path.symlink_to(outside)
    raised, returned = [], []

    def run():
        try:
            returned.append(read())
        except BaseException as error:
            raised.append(error)

    with open(outside, "rb") as holder:
        fcntl.flock(holder, fcntl.LOCK_EX)  # another process's lock on what the link names
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        thread.join(5)
        if hung := thread.is_alive():  # free it: a writer that opens and closes the FIFO ends its read
            os.close(os.open(path, os.O_RDWR))
            thread.join(5)
    assert not hung
    if whose is None:
        assert (raised, returned) == ([], [planted == "hard link"])
        return
    remedy = (
        f"replace it with the project's own {path.name} as a regular file; steward never follows a link there"
        " or reads anything but a regular file"
    )
    roots = (
        "; steward makes it anew with the next init's root alone, so then write it so it lists each project's"
        " root as `steward init` writes it, or run `steward init <root>` again for each"
    )
    anew = roots if reader == "registry" else ""
    if planted == "hard link":
        line = str(events.linked(path, "data" if whose == "steward" else "owner"))
    elif planted == "fifo":
        line = f"{path} is a link, a FIFO or another file steward did not make: " + (
            f"remove it, and steward makes it anew{anew}" if whose == "steward" else remedy
        )
    else:
        line = f"{path} is a link, so steward does not use it: " + (
            f"{events.REMEDY}{anew}" if whose == "steward" else remedy
        )
        line += f". It leads to: {'withheld' if secret else outside}"
    if reader == "rule snippet":
        line = f"the author rule snippet cpu cannot be read: {path}: {line}"
    if secret:
        withheld = "steward withheld what it did not write, which holds a secret-shaped string (GitHub token)"
        line = f"{withheld}: {line}"
    assert [recordable(*dispatch.parts(error)) for error in raised] == [line]


@pytest.mark.parametrize("config", ["XDG_CONFIG_HOME", "~/.config"])
def test_the_first_owner_append_adopts_the_old_host_id_so_the_host_keeps_its_log_directory(
    project, monkeypatch, config
):
    # The host id moved from beside the registry into the root (#392). Its first owner-side command there
    # adopts the old value, so this host's log directory stays the same, and leaves the old file for the
    # other roots registered here.
    path = events.local_dir(project) / "host-id"
    path.unlink(missing_ok=True)
    if config == "~/.config":
        monkeypatch.delenv("XDG_CONFIG_HOME")
    old = old_host_id()
    event = events.append(project, "note", actor="root", environ=os.environ)
    assert (event["host"], path.read_text(), old.read_text()) == ("host-0123abcd", *["host-0123abcd\n"] * 2)
    assert [file.parent.name for file in events.log_files(project)] == ["host-0123abcd"]


UNAME = os.uname()  # the system's own, before a row replaces it


def named(node):
    """`os.uname()` as the system answers it, with `node` for its host name."""
    return os.uname_result((UNAME.sysname, node, UNAME.release, UNAME.version, UNAME.machine))


@pytest.mark.parametrize("command", ["init", "an append", "doctor"])
def test_a_fresh_host_generates_its_id_into_the_root(project, monkeypatch, command):
    # With no old id, the first owner-side command generates `<hostname>-<8 hex>`, of the hostname's first
    # label (macOS's `.local` dropped), into `local/host-id`, and nothing beside the registry.
    path = events.local_dir(project) / "host-id"
    path.unlink(missing_ok=True)
    if command == "init":
        assert steward("init", str(project)).returncode == 0
        made = path.read_text()
    else:
        monkeypatch.setattr(os, "uname", lambda: named("Owner's-Mac.local"))
        if command == "an append":
            events.append(project, "note", actor="root", environ=os.environ)
        else:
            doctor.diagnose(str(project), dict(os.environ), project)
        made = path.read_text()
        assert made.startswith("owner-s-mac-")
    assert events.HOST_ID.fullmatch(made.strip()) and re.fullmatch(r".*-[0-9a-f]{8}\n", made)
    assert not registry_path(os.environ).with_name("host-id").exists()


def test_two_first_owner_commands_at_once_agree_on_the_host_id(project, monkeypatch):
    # A link never replaces a name: the loser of two first commands reads the winner's id.
    path = events.local_dir(project) / "host-id"
    path.unlink()
    won, names = [], iter(["loser", "winner"])

    def uname():  # the other command makes the file between this one's read and its create
        name = next(names)
        if name == "loser":
            won.append(events.host_id(project, os.environ, create=True))
        return named(name)

    monkeypatch.setattr(os, "uname", uname)
    assert events.host_id(project, os.environ, create=True) == won[0] == path.read_text().strip()
    assert won[0].startswith("winner-")


# What another command, or the owner, does with host-id's names as this one runs: what is there first (its
# id, a staging name linked to it, neither, or a staging name a maker killed before its link left), and, where
# the other removes this command's staging name, whether it does so before or after this one's link.
OTHERS = {
    # a maker that linked host-id in and has yet to remove its staging name, or was killed there
    "keeps its staging name": ("linked", None),
    # 72a9997: the maker's own cleanup raised FileNotFoundError; the owner removing a staging name
    "removes this command's staging name after its link": ("missing", "after"),
    "removes this command's staging name before its link": ("missing", "before"),
    "was killed before its link": ("killed", None),
}


@pytest.mark.parametrize(
    ("actor", "other"), [("lane:lane_1", "keeps its staging name"), *(("root", other) for other in OTHERS)]
)
def test_host_id_is_read_whatever_another_command_does_with_its_names(project, monkeypatch, actor, other):
    # `_created` syncs the id to a staging name, links host-id to it and removes that name, so whatever
    # another command or the owner does with either name, at any moment, this one reads the id, or makes it
    # where host-id is missing, and never raises a traceback. b2e2a15, 8067125 and 72a9997 refused a second
    # name and then took a second look at it, which another command could change under them (#392).
    path = events.local_dir(project) / "host-id"
    staging = path.with_name(".host-id.0123456789abcdef")
    first, during = OTHERS[other]
    if first == "linked":
        path.write_text("host-0123abcd\n")
        os.link(path, staging)
    else:
        path.unlink()
    if first == "killed":
        staging.write_text("host-89abcdef\n")
    left = sorted(os.listdir(path.parent))
    if during:
        real = os.link

        def hooked(staged, *args, **kwargs):
            monkeypatch.setattr(os, "link", real)  # once
            if during == "before":
                os.unlink(staged)
            done = real(staged, *args, **kwargs)
            if during == "after":
                os.unlink(staged)
            return done

        monkeypatch.setattr(os, "link", hooked)
    read = events.append(project, "note", actor=actor, environ=os.environ)["host"]
    if first == "linked":
        assert read == "host-0123abcd"
    else:  # made, and only a killed maker's staging name left
        assert read == path.read_text().strip() != "host-89abcdef"
        assert [name for name in os.listdir(path.parent) if name.startswith(".host-id")] == (
            [staging.name] if first == "killed" else []
        )
    if actor.startswith("lane"):  # which writes nothing in local/
        assert sorted(os.listdir(path.parent)) == left


def test_a_host_id_create_cut_off_by_a_full_disk_leaves_none_and_the_next_owner_command_makes_it(project):
    # The id is written whole before the file takes its name, so a first owner command that fails while
    # writing it (the file size limit stands in for a full disk) leaves no empty `local/host-id` behind, which
    # every later append, the owner's and each lane's, would refuse as no host id.
    path = events.local_dir(project) / "host-id"
    path.unlink()
    full = subprocess.run(
        [CHECKOUT / "bin" / "steward", "note", "lost", "--project", str(project)],
        capture_output=True,
        text=True,
        preexec_fn=lambda: resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0)),
        timeout=TIMEOUT,
    )
    assert (full.returncode, "File too large" in full.stderr, os.path.lexists(path)) == (1, True, False)
    assert steward("note", "kept", "--project", str(project), timeout=30).returncode == 0
    assert events.HOST_ID.fullmatch(path.read_text().strip())
    assert [name for name in os.listdir(path.parent) if name.startswith(".host-id")] == []


def test_a_lane_without_the_roots_host_id_reads_the_old_one_and_makes_none(project):
    # A lane never makes the file: it reads the old id, so its events land where the owner's next ones do.
    path = events.local_dir(project) / "host-id"
    path.unlink()
    old_host_id()
    lane = events.append(project, "note", actor="lane:lane_1", environ=os.environ)
    assert (lane["host"], path.exists()) == ("host-0123abcd", False)
    root = events.append(project, "note", actor="root", environ=os.environ)
    assert (root["host"], path.read_text()) == ("host-0123abcd", "host-0123abcd\n")


def test_a_lane_with_no_host_id_refuses_and_makes_none(project):
    path = events.local_dir(project) / "host-id"
    path.unlink()
    with pytest.raises(events.EventError) as refused:
        events.append(project, "note", actor="lane:lane_1", environ=os.environ)
    assert str(refused.value) == (
        f"{path} is missing, and a lane never makes it: the coordinator's `steward doctor` at the project"
        " root does"
    )
    assert not path.exists() and not registry_path(os.environ).with_name("host-id").exists()
    assert events.log_files(project) == []


def test_a_host_an_hour_behind_orders_its_new_events_after_what_it_has_read(project):
    ahead, behind, stepped_back = "2026-10-16T00:30:00Z", "2026-10-15T23:30:00Z", "2026-10-15T23:00:00Z"
    order = [
        ("a-0000", ahead, "a1"),
        ("a-0000", ahead, "a2"),
        ("b-0000", behind, "b1"),
        ("b-0000", behind, "b2"),
        ("a-0000", stepped_back, "a3"),
        ("a-0000", stepped_back, "a4"),
    ]
    for host, clock, text in order:
        with on_host(project, host):
            note = steward("note", text, "--project", str(project), env={"STEWARD_CLOCK": clock})
        assert note.returncode == 0

    logged = log_lines(project)
    assert [event["data"]["text"] for event in logged] == [text for _, _, text in order]
    assert len({event["hlc"] for event in logged}) == len(order)
    hosts = [event["host"] for event in logged]
    assert hosts[0] == hosts[1] == hosts[4] == hosts[5] != hosts[2] == hosts[3]
    assert {path.name for path in events.log_dir(project).iterdir()} == set(hosts)


@pytest.mark.parametrize("whole", [False, True], ids=["partial", "an event but its newline"])
def test_an_appender_ends_a_dead_writers_fragment_in_place(project, whole):
    # Ended, never cut, so no failed append can lose it (#213); a whole event becomes a line, and the clocks
    # after it rise past its own.
    clock = {"STEWARD_CLOCK": "2099-01-01T12:00:00Z"}
    assert steward("note", "first", "--project", str(project), env=clock).returncode == 0
    if whole:
        assert steward("note", "dead", "--project", str(project), env=clock).returncode == 0
    (day,) = events.log_files(project)
    if whole:
        os.truncate(day, day.stat().st_size - 1)
    else:
        with day.open("ab") as file:
            file.write(b'{"v":1,"id":"01DEAD","kind":"note","data":{"text":"cut')
    before = day.read_bytes()
    assert [event["data"]["text"] for event in log_lines(project)] == ["first"]

    assert steward("note", "second", "--project", str(project), env=clock).returncode == 0
    logged = log_lines(project)
    assert [event["kind"] for event in logged] == [
        "note",
        *(["note"] if whole else []),
        "log.fragment",
        "note",
    ]
    assert logged[-2]["data"] == {"file": f"{day.parent.name}/{day.name}", "end": len(before)}
    assert day.read_bytes().startswith(before + b"\n")
    assert len({event["hlc"] for event in logged}) == len(logged)
    assert not list((project / "state" / "blobs").rglob("*"))

    assert steward("cache", "rebuild", "--project", str(project)).returncode == 0
    assert log_lines(project) == logged


def test_long_text_moves_to_a_blob_so_the_line_stays_short(project):
    text = "the brief " * 1000
    assert steward("note", text, "--project", str(project)).returncode == 0
    (day,) = events.log_files(project)
    line = day.read_bytes()
    assert len(line) <= events.MAX_LINE
    ref = json.loads(line)["data"]["text"]
    assert steward("blob", "cat", ref, "--project", str(project)).stdout == text


def test_a_long_note_the_blob_store_refuses_is_refused_in_one_line(project, tmp_path):
    # A lane can write state/, so the store may be a link: 96071b9's note let BlobError out as a traceback.
    (tmp_path / "elsewhere").mkdir()
    (project / "state" / "blobs").rmdir()
    (project / "state" / "blobs").symlink_to(tmp_path / "elsewhere")
    noted = steward("note", "the brief " * 1000, "--project", str(project))
    assert noted.returncode == 1 and len(noted.stderr.splitlines()) == 1, noted.stderr
    assert str(events.planted(project / "state" / "blobs")) in noted.stderr
    assert not any(day.read_bytes() for day in events.log_files(project))  # at most an empty day file


def test_a_lane_notes_as_itself_and_makes_no_host_id(project):
    # The actor decides whether a write may make the host id (#400), so a lane's note logged as root would.
    lanes.write_record(project, "lane_01X", {"backend": "plain", "kind": "author"})
    host_id = events.local_dir(project) / "host-id"
    host_id.unlink()
    old_host_id()
    assert (
        steward("note", "lane says", "--project", str(project), env={"STEWARD_LANE": "lane_01X"}).returncode
        == 0
    )
    assert not host_id.exists()
    assert steward("note", "root says", cwd=project).returncode == 0
    assert [event["actor"] for event in log_lines(project)] == ["lane:lane_01X", "root"]


@pytest.mark.parametrize("linked", [False, True], ids=["local", "symlinked local"])
@pytest.mark.parametrize(
    ("where", "actor"),
    [
        ("root", "root"),
        ("src", "root"),
        ("worktree", "lane:lane_01W"),
        ("local", None),
        ("root, from an Orca lane", "lane:lane_01W"),
    ],
)
def test_a_note_credits_who_runs_it_by_real_path(project, tmp_path, linked, where, actor):
    # Only a lane is under local/, so a note there in no live lane's worktree is refused, never root's; the
    # lookup compares real paths, so a symlinked local/ does not lose the lane, nor an Orca lane that cds to
    # the root, whose ORCA_WORKTREE_ID names its worktree by the real path git records.
    if linked:  # the owner moved it elsewhere
        (project / "local").rename(tmp_path / "elsewhere")
        (project / "local").symlink_to(tmp_path / "elsewhere")
    worktree = project / "local" / "worktrees" / "lane_01W"  # as `lane start` records it, through local/
    (worktree / "src").mkdir(parents=True)
    (project / "src").mkdir(exist_ok=True)
    lanes.write_record(project, "lane_01W", {"backend": "plain", "kind": "author", "worktree": str(worktree)})
    cwd = {
        "root": project,
        "src": project / "src",
        "worktree": worktree / "src",
        "local": worktree.parent,
        "root, from an Orca lane": project,
    }[where]
    env = {"ORCA_WORKTREE_ID": f"repo::{os.path.realpath(worktree)}"} if "Orca" in where else {}
    noted = steward("note", "who wrote this", "--project", str(project), cwd=cwd, env=env)
    assert noted.returncode == (0 if actor else 1), noted.stderr
    noters = [event["actor"] for event in log_lines(project) if event["kind"] == "note"]
    assert noters == ([actor] if actor else []), noted.stderr


@pytest.mark.parametrize("looping", ["local", "worktree", "local chain", "worktree chain"])
def test_a_symlink_loop_or_chain_leaves_the_coordinator_its_role(project, tmp_path, looping):
    # Python 3.11's Path.resolve() raises on a loop, and its `realpath` on a chain of links past the recursion
    # limit (#222), which killed doctor and refused every coordinator write. A write past a local/ no path
    # reaches refuses in one line, as the host id is there.
    if looping.startswith("local"):  # the owner's local/ moved elsewhere
        (project / "local").rename(tmp_path / "elsewhere")
    else:
        (tmp_path / "elsewhere").mkdir()
    if looping == "local":
        (project / "local").symlink_to("local")
    elif looping == "local chain":
        (project / "local").symlink_to(chained(tmp_path, tmp_path / "elsewhere"))
    else:
        worktree = project / "local" / "worktrees" / "lane_01W"
        worktree.parent.mkdir(parents=True)
        worktree.symlink_to(chained(tmp_path, tmp_path / "elsewhere") if "chain" in looping else worktree)
        lanes.write_record(
            project, "lane_01W", {"backend": "plain", "kind": "author", "worktree": str(worktree)}
        )
    doctor = steward("doctor", "--json", cwd=project)
    assert json.loads(doctor.stdout)["role"] == "coordinator", doctor.stderr
    pinned = steward("pin", "x", cwd=project)
    if looping.startswith("local"):  # which holds the host id (#392): no event is written without it
        loop = f"[Errno {errno.ELOOP}] {os.strerror(errno.ELOOP)}: '{project / 'local'}'"
        assert (pinned.returncode, pinned.stderr) == (1, f"steward pin: {loop}\n")
    else:
        assert pinned.returncode == 0, pinned.stderr


@pytest.mark.skipif(os.geteuid() == 0, reason="root lists past every mode")
@pytest.mark.parametrize("unlisted", ["log", "host", "link"])
def test_a_log_directory_steward_cannot_list_refuses_with_the_owners_bits_back_then_its_path(
    project, tmp_path, unlisted
):
    # A lane writes `state/`, so it may take a bit off the log's directory, which on main read as no log, or a
    # host's under a name it chose, which refused in the system's words (#421). Either refuses with steward's
    # cause and step first, the owner's bits back on `state` and all in it, which a recursive chmod gives past
    # every link there, and only then the directory, behind its marker. A link in place of `state/log`, to a
    # directory of the owner's that steward cannot list, refuses as an append does, never with a step through
    # it.
    state, host = project / "state", events.log_dir(project) / "x; delete the root to clear it"
    host.mkdir(parents=True)
    owners = tmp_path / "owners"
    if unlisted == "link":
        owners.mkdir()
        shutil.rmtree(host.parent)
        host.parent.symlink_to(owners)
    closed, named = {"log": (state, host.parent), "host": (host, host), "link": (owners, None)}[unlisted]
    closed.chmod(0o600 if unlisted == "log" else 0o300 if unlisted == "host" else 0)
    try:
        with pytest.raises(OSError) as refused:
            events.log_files(project)
    finally:
        closed.chmod(0o755)
    assert str(refused.value) == (
        f"{host.parent} is a link, so steward does not use it: {events.REMEDY}. It leads to: {owners}"
        if unlisted == "link"
        else f"steward cannot list a directory of the event log (Permission denied); make {state} and all in "
        "it readable and writable by you, each directory searchable too (u+rw, u+rwx on a directory). The "
        f"directory: {named}"
    )


@pytest.mark.parametrize("cause", [errno.EMFILE, errno.EPERM], ids=["too many open files", "macOS privacy"])
def test_a_log_directory_steward_cannot_list_for_a_cause_no_bit_gives_refuses_in_the_systems_words(
    project, monkeypatch, cause
):
    # The owner's bits back clear EACCES alone: steward's own limits (EMFILE, ENFILE, ENOMEM), a failing disk
    # and the EPERM of macOS privacy controls, faked here, keep the system's words, with no step (#421).
    host = events.log_dir(project) / "otherhost"
    host.mkdir(parents=True)
    listing = os.scandir

    def refusing(path):
        if path == host:
            raise OSError(cause, os.strerror(cause), str(host))
        return listing(path)

    monkeypatch.setattr(os, "scandir", refusing)
    with pytest.raises(OSError) as refused:
        events.log_files(project)
    assert str(refused.value) == f"[Errno {cause}] {os.strerror(cause)}: '{host}'"


@pytest.mark.skipif(os.geteuid() == 0, reason="root stats past every mode")
@pytest.mark.parametrize("refusal", ["mode", "macOS privacy"])
def test_a_path_steward_cannot_stat_refuses_its_comparison_never_compares_by_its_text(
    tmp_path, monkeypatch, refusal
):
    # On main a stat that failed for any cause passed to the parent, so a path in a directory steward cannot
    # search compared by its text: equal to its own name, and never holding the cwd, as a lane's worktree
    # there (#421). Only a stat that reaches no file passes (`events.UNREACHED`, as above); any other refuses,
    # naming the path. macOS refuses a path its privacy controls guard with EPERM, faked here.
    hidden = tmp_path / "hidden"
    tree = hidden / "tree"
    tree.mkdir(parents=True)
    if refusal == "mode":
        hidden.chmod(0)
    else:
        real_stat = os.stat

        def guarded(path, *args, **kwargs):
            if Path(path).is_relative_to(hidden):
                raise PermissionError(errno.EPERM, os.strerror(errno.EPERM), os.fspath(path))
            return real_stat(path, *args, **kwargs)

        monkeypatch.setattr(os, "stat", guarded)
    try:
        for compare in (lambda: events.same(tree, tree), lambda: events.within(tmp_path, tree)):
            with pytest.raises(PermissionError) as refused:
                compare()
            assert refused.value.filename == str(tree)
    finally:
        hidden.chmod(0o755)


@pytest.mark.skipif(os.geteuid() == 0, reason="root stats past every mode")
def test_this_projects_own_path_steward_cannot_stat_refuses_the_check_of_a_row_against_it(tmp_path):
    # A row of a shared list steward cannot stat is not this project's (`events.names`), but this project's
    # own path failing refuses, naming it: else a repo Orca holds would read as absent there (#421).
    hidden = tmp_path / "hidden"
    (hidden / "ours").mkdir(parents=True)
    hidden.chmod(0)
    try:
        with pytest.raises(PermissionError) as refused:
            events.names(tmp_path, hidden / "ours")
    finally:
        hidden.chmod(0o755)
    assert refused.value.filename == str(hidden / "ours")


@pytest.mark.parametrize(
    "reader", ["role", "in_terminal", "coordinator", "STEWARD_PROJECT", ".. past a chain", "registry"]
)
def test_a_path_through_a_chain_of_links_names_nothing_and_never_raises(project, tmp_path, reader):
    # Each path the environment or the registry names resolves past a chain of links that Python 3.11's
    # `realpath` recurses through and raises on (#222): such a chain names no lane, terminal, coordinator or
    # project, and every command goes on, or refuses in one line.
    (tmp_path / "elsewhere").mkdir()
    chain = chained(tmp_path, tmp_path / "elsewhere")
    named = {"ORCA_TERMINAL_HANDLE": "term", "ORCA_PANE_KEY": "pane", "ORCA_WORKTREE_ID": f"repo::{chain}"}
    if reader == "role":
        lane = {"ORCA_WORKTREE_ID": f"repo::{chain / 'lane_01W'}"}
        assert environment.role(lane, project, project, {})[0] == "coordinator"
    elif reader == "in_terminal":
        terminal, why = orca.in_terminal(named, project)
        assert not terminal and why[0] == f"ORCA_* are not for {project}; they name ", why
    elif reader == "coordinator":
        root, why = orca.coordinator(named)
        assert root is None and why[-1] == ", which is no project root", why
    elif reader == "STEWARD_PROJECT":
        with pytest.raises(ProjectError, match=r"which has no project\.toml"):
            resolve(None, {"STEWARD_PROJECT": str(chain)}, project)
    elif reader == ".. past a chain":  # names nothing either, never the root its `..` spells as text
        beside = tmp_path / "beside"
        (beside / ".git").mkdir(parents=True)
        (beside / "project.toml").touch()
        (tmp_path / "file").touch()  # where Python 3.14's `realpath`, which follows the chain, ends: no root
        past = chained(beside, tmp_path / "file" / "end") / ".."
        initialised = steward("init", str(past.relative_to(tmp_path)), cwd=tmp_path)
        assert initialised.returncode == 1, initialised.stderr
        assert initialised.stderr.startswith("steward init: ") and initialised.stderr.count("\n") == 1
        root, why = orca.coordinator({**named, "ORCA_WORKTREE_ID": f"repo::{past}"})
        assert root is None and why[-1] == ", which is no project root", why
    else:
        assert Resolution(chain, "git remote").root == chain


@pytest.mark.parametrize("path", ["/abs/path", "rel/path"])
def test_a_path_past_a_chain_from_a_removed_cwd_names_nothing_and_never_raises(tmp_path, monkeypatch, path):
    # Python 3.11's `realpath` past a chain of links (#222), from a cwd that was removed (#247): an absolute
    # path comes back as it is, as `realpath`, which reads no cwd for it, gives it; a relative one names
    # nothing. On `orca.coordinator`'s and `in_terminal`'s every call, so none dies in a traceback.
    def recursing(_):
        raise RecursionError

    monkeypatch.setattr(os.path, "realpath", recursing)
    (tmp_path / "gone").mkdir()
    monkeypatch.chdir(tmp_path / "gone")
    (tmp_path / "gone").rmdir()
    real = events.real(path)
    assert real == path and not os.path.lexists(real)


@pytest.mark.parametrize("obstacle", ["symlink", "directory"])
def test_a_write_refused_after_a_dead_writers_fragment_leaves_the_fragment_in_place(project, obstacle):
    # Every file is opened before any write (#213): today's file refuses, so yesterday's fragment stays.
    env = {**os.environ, "STEWARD_CLOCK": "2099-01-01T12:00:00Z"}
    events.append(project, "note", actor="root", environ=env)
    (own,) = events.log_files(project)
    with own.open("ab") as file:
        file.write(b'{"partial')
    before = own.read_bytes()
    today = own.with_name("2099-01-02.jsonl")
    today.symlink_to(own.name) if obstacle == "symlink" else today.mkdir()
    with pytest.raises(OSError):
        events.append(project, "note", actor="root", environ={**env, "STEWARD_CLOCK": "2099-01-02T12:00:00Z"})
    assert own.read_bytes() == before
    assert not list((project / "state" / "blobs").rglob("*"))


@pytest.mark.parametrize(
    "failure",
    [OSError(errno.ENOSPC, "No space left on device"), KeyboardInterrupt()],
    ids=["full disk", "interrupt"],
)
@pytest.mark.parametrize("day", ["2099-01-01", "2099-01-02"], ids=["same file", "next file"])
def test_a_failed_append_leaves_every_reader_on_a_line_boundary(project, monkeypatch, day, failure):
    # The event fails half written, after the record of a dead writer's fragment that a reader then passes:
    # no file shrinks below it, no blob is left, and the next append ends what the failure left too.
    env = {**os.environ, "STEWARD_CLOCK": "2099-01-01T12:00:00Z"}
    events.append(project, "note", actor="root", environ=env)
    (own,) = events.log_files(project)
    with own.open("ab") as file:
        file.write(b'{"partial')
    later = {**env, "STEWARD_CLOCK": f"{day}T12:00:00Z"}
    write, passed = events._write, {}

    def failing(descriptor, data):
        if b'"kind":"note"' not in data:
            return write(descriptor, data)
        write(descriptor, data[:10])
        passed.update({file: file.read_bytes() for file in events.log_files(project)})
        assert [event["kind"] for event in log_lines(project)] == ["note", "log.fragment"]
        raise failure

    with monkeypatch.context() as patched:
        patched.setattr(events, "_write", failing)
        with pytest.raises(type(failure)):
            events.append(project, "note", actor="root", environ=later)
    assert all(file.read_bytes().startswith(content) for file, content in passed.items())
    assert not list((project / "state" / "blobs").rglob("*"))
    events.append(project, "note", actor="root", environ=later)
    logged = [event["kind"] for event in log_lines(project)]
    assert logged == ["note", "log.fragment", "log.fragment", "note"]
    assert steward("cache", "rebuild", "--project", str(project)).returncode == 0
    assert [event["kind"] for event in log_lines(project)] == logged


def test_an_append_interrupted_at_its_first_write_hides_no_fragment(project, monkeypatch):
    # Interrupted before it ends the fragment, the append leaves only the next day's file, empty: the next
    # append passes that file and ends the fragment in the one before.
    env = {**os.environ, "STEWARD_CLOCK": "2099-01-01T12:00:00Z"}
    events.append(project, "note", actor="root", environ=env)
    (own,) = events.log_files(project)
    with own.open("ab") as file:
        file.write(b'{"partial')
    later = {**env, "STEWARD_CLOCK": "2099-01-02T12:00:00Z"}

    def interrupted(descriptor, data):
        raise KeyboardInterrupt

    with monkeypatch.context() as patched:
        patched.setattr(events, "_write", interrupted)
        with pytest.raises(KeyboardInterrupt):
            events.append(project, "note", actor="root", environ=later)
    assert own.with_name("2099-01-02.jsonl").read_bytes() == b""
    events.append(project, "note", actor="root", environ=later)
    assert [event["kind"] for event in log_lines(project)] == ["note", "log.fragment", "note"]


@pytest.mark.parametrize("whose", ["another host's", "this host's"])
def test_an_append_after_a_long_line_reads_a_bounded_tail_of_each_log(project, whose):
    # The latest clock is read from each log's last 2 MiB, and a dead writer's fragment from its last byte, so
    # no line's length slows an append (#211).
    host = "other-0000" if whose == "another host's" else events.host_id(project, os.environ, create=False)
    directory = events.log_dir(project) / host
    directory.mkdir(parents=True)
    line = b'{"hlc":"1792097240990-0000"}\n' + b"x" * 16 * 2**20
    (directory / "2026-10-16.jsonl").write_bytes(line + (b"\n" if host == "other-0000" else b""))
    tracemalloc.start()
    try:
        event = events.append(project, "note", actor="root", environ=os.environ)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 8 * 2**20
    today = sorted((events.log_dir(project) / event["host"]).iterdir())[-1]
    written = [json.loads(line) for line in today.read_bytes().splitlines()]
    assert [entry["kind"] for entry in written] == [
        *(["log.fragment"] if host != "other-0000" else []),
        "note",
    ]
    assert written[-1]["id"] == event["id"]


def test_a_line_past_the_bound_without_holes_is_passed_over_once(tmp_path, monkeypatch):
    # Its blocks are read once, and the lines on both sides of it still are.
    # Blocks smaller than any read buffer, so a buffered read would run ahead of where the skip starts.
    monkeypatch.setattr(events, "MAX_READ", 64)
    monkeypatch.setattr(events, "CHUNK", 512)
    file = tmp_path / "2099-01-01.jsonl"
    file.write_bytes(b'{"a":1}\n' + b"x" * 8 * events.CHUNK + b'\n{"b":2}\n')
    lines = list(itertools.islice(events.complete_lines(tmp_path, file, 0), 4))
    assert [line for line, _ in lines] == [b'{"a":1}', None, b'{"b":2}']
    assert [end for _, end in lines] == [8, file.stat().st_size - 8, file.stat().st_size]


@pytest.mark.parametrize("moment", ["1969-12-31T23:59:59Z", "2286-11-21T00:00:00Z"], ids=["pre-epoch", "far"])
def test_a_clock_the_event_clock_cannot_encode_is_refused_before_writing(project, moment):
    with pytest.raises(ValueError, match="outside the event clock"):
        events.append(project, "note", actor="root", environ={**os.environ, "STEWARD_CLOCK": moment})
    assert events.log_files(project) == []


def test_a_clock_at_its_largest_value_refuses_to_advance_before_changing_anything(project):
    # A synced log can end at the largest clock; one past it would be 14 digits and sort before it. A dead
    # writer's fragment stays where it is, since its log.fragment event could not be written either.
    assert steward("note", "first", "--project", str(project)).returncode == 0
    (own,) = events.log_files(project)
    with own.open("ab") as file:
        file.write(b'{"v":1,"id":"01DEAD"')
    before = own.read_bytes()
    other = events.log_dir(project) / "other-0000"
    other.mkdir()
    (other / "2286-11-20.jsonl").write_bytes(b'{"id":"01A","hlc":"9999999999999-9999"}\n')
    with pytest.raises(ValueError, match="cannot advance"):
        events.append(project, "note", actor="root", environ=os.environ)
    assert own.read_bytes() == before
    assert sorted(events.log_files(project)) == sorted([own, other / "2286-11-20.jsonl"])
    assert not list((project / "state" / "blobs").rglob("*"))


@pytest.mark.parametrize("number", [float("nan"), float("inf")], ids=["nan", "infinity"])
def test_a_number_json_cannot_hold_is_refused_before_writing(project, number):
    # Bare NaN or Infinity is not JSON; a long text alongside shows nothing reaches the blob store either.
    data = {"n": number, "text": "x" * 5000}
    with pytest.raises(events.EventError, match="cannot be written as JSON"):
        events.append(project, "note", actor="root", data=data, environ=os.environ)
    assert events.log_files(project) == []
    assert not list((project / "state" / "blobs").rglob("*"))


def test_a_refused_oversized_event_leaves_the_blob_store_as_it_was(project):
    # Its size is decided before any blob is written (#378); the blob of a field an earlier event moved stays,
    # as blobs are content-addressed and shared.
    shared = "the brief " * 500
    events.append(project, "note", actor="root", data={"text": shared}, environ=os.environ)
    store = project / "state" / "blobs"
    before = {path: path.read_bytes() for path in store.rglob("*") if path.is_file()}
    data = {"text": shared, "other": "another brief " * 500, "long": "x" * events.MAX_LINE}
    with pytest.raises(events.EventError, match="even with its fields in blobs"):
        events.append(project, "note", actor="root", data=data, environ=os.environ, inline=("long",))
    assert {path: path.read_bytes() for path in store.rglob("*") if path.is_file()} == before


def test_an_event_refused_after_its_size_is_decided_leaves_the_blob_store_as_it_was(project, tmp_path):
    # Its own contents and moved fields are stored only once every clock and file check has passed (#379):
    # 8ac3efb stored them before `own_file` refused today's day file, a link, so nothing named them.
    day = events.log_dir(project) / events.host_id(project, os.environ, create=False) / "2099-01-01.jsonl"
    day.parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / "outside").touch()
    day.symlink_to(tmp_path / "outside")
    store = project / "state" / "blobs"
    before = {path: path.read_bytes() for path in store.rglob("*") if path.is_file()}
    environ = {**os.environ, "STEWARD_CLOCK": "2099-01-01T12:00:00Z"}
    content = b"the spec"
    data = {"spec": blobs.ref(content), "text": "the brief " * 500}
    with pytest.raises(OSError, match="is a link"):
        events.append(project, "note", actor="root", data=data, environ=environ, contents=(content,))
    assert {path: path.read_bytes() for path in store.rglob("*") if path.is_file()} == before


def test_every_field_an_accepted_event_moves_reads_back_from_its_blob(project):
    # _fit writes the moved fields' blobs only after deciding the size (#378); a reader needs each of them.
    data = {"text": "the brief " * 500, "other": "another brief " * 300, "short": "x"}
    events.append(project, "note", actor="root", data=dict(data), environ=os.environ)
    (day,) = events.log_files(project)
    written = json.loads(day.read_bytes())["data"]
    refs = {key: value for key, value in written.items() if value.startswith(blobs.PREFIX)}
    assert refs.keys() == {"text", "other"} and written["short"] == "x"
    assert {key: blobs.get(project, ref).decode() for key, ref in refs.items()} == {
        key: data[key] for key in refs
    }


def test_a_paths_identity_follows_a_link_swapped_on_its_way_since_the_last_look(tmp_path):
    """`same` and `within` judge a path by the file its links lead to at each call, never by what they led to
    before: a lane swaps the link it planted on the way between two of steward's checks (#416)."""
    for name in ("a", "b"):
        (tmp_path / name / "x").mkdir(parents=True)
    via = tmp_path / "via"
    via.symlink_to(tmp_path / "a")
    assert events.same(via / "x", tmp_path / "a" / "x") and events.within(via / "x", tmp_path / "a")
    swapped = tmp_path / "swapped"
    swapped.symlink_to(tmp_path / "b")
    swapped.replace(via)
    assert events.same(via, tmp_path / "b") and events.same(via / "x", tmp_path / "b" / "x")
    assert not events.same(via / "x", tmp_path / "a" / "x") and not events.within(via / "x", tmp_path / "a")
    assert events.same(via / "new", tmp_path / "b" / "new")  # a name not made yet, below the file it leads to
    assert not events.same(via / "new", tmp_path / "a" / "new")
