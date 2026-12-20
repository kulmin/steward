import argparse
import errno
import fcntl
import json
import os
import shutil
from pathlib import Path

import pytest

from steward import (
    blobs,
    cache,
    config,
    dispatch,
    eventread,
    events,
    expect,
    expectwatch,
    inbox,
    lanelock,
    lanerecord,
    mcp,
    plainspawn,
    safefiles,
    watch,
    watchcmd,
)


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
    lanerecord.write_record(root, "lane_a", {"backend": "plain", "kind": "author"})
    events.append(root, "test.first", actor="root", environ=os.environ)  # this host's log directory
    blob = blobs.put(root, b"the brief")
    cache.refresh(root).close()
    ident, ran = "exp_" + events.ulid(0), tmp_path / "ran"
    (cache.monitors_dir(root) / "checks").mkdir(parents=True)
    (cache.monitors_dir(root) / "checks" / ident).write_text(f"touch '{ran}'")
    dispatch.worktrees_dir(root).mkdir()
    # by hand, as `keep` would leave its lock there, which hides a lock taken through the link
    (cache.monitors_dir(root) / inbox.KEPT).write_text('["run_kept"]')
    beat = {"host": host, "pid": 1, "started_at": "2026-10-16T00:00:00Z", "last_beat": "2026-10-16T00:00:00Z"}
    watchcmd._save(root, cache.monitors_dir(root) / "inbox.json", beat)
    if writer.endswith("from this host"):
        shutil.rmtree(eventread.log_dir(root) / host)
    if writer.endswith("empty"):
        for file in directory.iterdir():
            file.unlink()
    if writer.endswith("another host's day file"):
        other = eventread.log_dir(root) / "other-0000"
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
        with lanelock.locked(root, "lane_a"):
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
        "lane lock, probed": (
            lambda: lanelock.held(root, "lane_a"),
            None,
        ),  # never "free" for a link's target
        "launch record": (lambda: lanerecord.write_record(root, "lane_b", {"backend": "plain"}), None),
        "launch record, updated": (lambda: lanerecord.update_record(root, "lane_a", session="s"), None),
        "launch record, read": (lambda: lanerecord.record(root, "lane_a"), [None]),
        "lane log": (lambda: plainspawn.open_log(root, "lane_a").close(), None),
        "mcp config": (
            lambda: mcp.arguments(config.load(root), (), "claude", dispatch.worktrees_dir(root) / "lane_a"),
            None,
        ),
        "kept runs": (lambda: inbox.keep(root, "run_a", True), None),
        "kept runs, read": (lambda: inbox.kept(root), [set()]),
        "inbox pull": (lambda: inbox.deliver(root, os.environ, actor="root"), None),
        "inbox delivery": (lambda: inbox.deliver(root, os.environ, actor="root", pull=False), None),
        "watcher": (lambda: watchcmd._watch(root, "inbox", None, 0.1, dict(os.environ)), None),
        "watcher's lock": (lambda: watch.running(root, "inbox"), None),  # never "stopped" for a link's target
        "watcher's file, read": (monitors, [[]]),
        "expectation's check": (
            lambda: expectwatch._passes(root, expect.check_path(root, ident), os.environ),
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
            f"{directory} is a link, so steward does not use it: {safefiles.REMEDY}. It leads to: {outside}"
        )
    assert tree(outside) == before


@pytest.mark.parametrize("directory", ["there", "gone"])
def test_a_file_another_caller_creates_at_the_same_moment_opens_where_macos_answers_enoent(
    tmp_path, monkeypatch, directory
):
    # macOS answers ENOENT to the loser of two `openat(O_CREAT)` of one new name, and finds it the next time:
    # a lock or a day file that two commands first made at once refused one of them (#614)
    path, opened, creates = tmp_path / "local" / "init.lock", os.open, []

    def macos(name, flags, mode=0o777, *, dir_fd=None):
        if flags & os.O_CREAT:
            creates.append(name)
            if directory == "gone" or len(creates) == 1:
                raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), name)
        return opened(name, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", macos)
    if directory == "there":
        os.close(safefiles.own_file(path, "lock", top=tmp_path))
        assert path.is_file()
    else:  # never without end, and refused as before
        with pytest.raises(FileNotFoundError) as refused:
            safefiles.own_file(path, "lock", top=tmp_path)
        assert refused.value.filename == str(path) and len(creates) == safefiles.CREATES


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes in a read-only directory")
@pytest.mark.parametrize("write", ["a file in a directory it makes", "a file it replaces"])
def test_a_refusal_below_a_walked_directory_names_the_whole_path(project, write):
    # On 8508953 a call relative to a walked directory's descriptor refused with only the name it was given
    # ('checks', '.kept.json.<hex>'), so the refusal said not where (#227): each names the whole path.
    monitors, local = cache.monitors_dir(project), safefiles.local_dir(project)
    monitors.mkdir(parents=True)
    monitors.chmod(0o555)
    try:
        with pytest.raises(PermissionError) as refused:
            if write == "a file it replaces":
                safefiles.replace(monitors / "kept.json", "[]", top=local)
            else:
                safefiles.regular(monitors / "checks" / "exp_1", os.O_WRONLY | os.O_CREAT, top=local)
    finally:
        monitors.chmod(0o755)
    named = Path(refused.value.filename)
    if write == "a file it replaces":
        assert named.parent == monitors and named.name.startswith(".kept.json.")
    else:
        assert named == monitors / "checks"
    assert str(named) in str(refused.value)
