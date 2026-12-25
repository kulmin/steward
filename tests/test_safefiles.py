import contextlib
import errno
import fcntl
import itertools
import json
import os
import resource
import sqlite3
import threading
from pathlib import Path

import pytest
from helpers import steward
from test_events import log_lines
from wording import GITHUB_TOKEN

from steward import (
    cache,
    config,
    dispatch,
    eventread,
    events,
    inbox,
    lanebrief,
    lanerecord,
    lanes,
    mcp,
    orca,
    plainspawn,
    plainsupervise,
    refusals,
    repositories,
    safefiles,
    shapes,
    watch,
    watchcmd,
)
from steward.log import recordable
from steward.orcabackend import OrcaBackend
from steward.project import ProjectError, register, registered, registry_path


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
    said = str(safefiles.planted(link))
    assert (said, through) == (
        f"{link} is a link, so steward does not use it: {safefiles.REMEDY}. It leads to: {target}",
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
    project, tmp_path, monkeypatch, kind, case
):
    # b0f5b3a wrote through a second name, to whatever file it named (#238), and each later remedy failed in
    # one case: removing a day file whose second name a lane's `ln` or the owner's `cp -al` made lost its
    # events on every host it syncs to (429d6a6), and a copy kept the owner's file at the cache's name
    # (2d6e36c), or a WAL of the owner's database beside it, which SQLite replayed (bab8641), so no command
    # opened the cache again, and none named a remedy.
    day = "2099-01-02" if (kind, case) == ("data", "planted") else "2099-01-01"  # a day file not there yet
    clock = {"STEWARD_CLOCK": f"{day}T12:00:00Z"}
    monkeypatch.setenv("STEWARD_CLOCK", clock["STEWARD_CLOCK"])  # this process's cache reads at it too
    assert steward("note", "kept", cwd=project, env={"STEWARD_CLOCK": "2099-01-01T12:00:00Z"}).returncode == 0
    if kind == "data":
        name, command = (
            eventread.log_dir(project) / events.host_id(project, os.environ, create=False) / f"{day}.jsonl",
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
    assert str(safefiles.linked(name, kind)) in refused.stderr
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


@pytest.mark.parametrize(("call", "held"), [("open", "old"), ("replace", "new")])
def test_an_interrupt_right_after_a_step_of_a_replace_reaches_the_caller_and_leaves_no_staging_file(
    tmp_path, monkeypatch, call, held
):
    # Main's clean-up failed on a staging file already renamed, so a caller that suppresses OSError lost the
    # Ctrl-C, and one right after the open left the staging file behind (#848).
    path, step = tmp_path / "local" / "kept.json", getattr(os, call)
    path.parent.mkdir()
    path.write_text("old")

    def interrupted(name, *args, **options):
        done = step(name, *args, **options)
        if str(name).startswith(f".{path.name}."):
            raise KeyboardInterrupt
        return done

    monkeypatch.setattr(os, call, interrupted)
    with pytest.raises(KeyboardInterrupt), contextlib.suppress(OSError):
        safefiles.replace(path, "new", top=path.parent)
    assert {file.name: file.read_text() for file in path.parent.iterdir()} == {path.name: held}


def test_a_replace_on_a_disk_that_fills_up_part_of_the_way_fails_and_keeps_the_old_file(tmp_path):
    # The system takes the first 10 bytes and reports no error until the next write (the file size limit
    # stands in for a full disk), so a replace that wrote once would put those 10 in the old file's place.
    path = tmp_path / "local" / "kept.json"
    path.parent.mkdir()
    path.write_text("old")
    soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
    resource.setrlimit(resource.RLIMIT_FSIZE, (10, hard))
    try:
        with pytest.raises(OSError, match="File too large"):
            safefiles.replace(path, "n" * 100, top=path.parent)
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, (soft, hard))
    assert {file.name: file.read_text() for file in path.parent.iterdir()} == {path.name: "old"}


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
    lanerecord.write_record(root, "lane_a", {"backend": "plain"})
    target, write, read, expected = {
        "watcher cursor": (
            cursor,
            lambda: watchcmd._save(root, cursor, {"pid": 1}),
            lambda: shapes.stored(cursor, {"pid": int}, top=safefiles.local_dir(root)),
            {"pid": 1},
        ),
        "kept runs": (kept, lambda: inbox.keep(root, "run_a", True), lambda: inbox.kept(root), {"run_a"}),
        "launch record": (
            lanerecord.record_path(root, "lane_a"),
            lambda: lanerecord.update_record(root, "lane_a", session="s"),
            lambda: (lanerecord.record(root, "lane_a") or {}).get("session"),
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
    # `safefiles.linked`), or replaced, or kept.
    root, outside = tmp_path / "root", tmp_path / "outside"
    worktree, environ = dispatch.worktrees_dir(root) / "lane_a", {**os.environ, "STEWARD_TMUX": "no-tmux"}
    # A last supervisor tmux found no session of (`plainspawn.resolve`): nothing for the relaunch to end
    # first.
    record = {"backend": "plain", "worktree": str(worktree), "argv": ["true"], "supervisor": {"via": "tmux"}}
    for lane in ("lane_a", "lane_b"):
        lanerecord.write_record(root, lane, record)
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
            lambda: plainspawn.spawn(root, "lane_a", environ, relaunch=True),
        ),
        "lane log, supervise": (
            worktree.with_name("lane_b.log"),  # a record with no agent: no supervisor runs one
            lambda: plainsupervise.supervise(root, "lane_b", environ, relaunch=False),
        ),
        "mcp config": (
            worktree.with_name("lane_a.mcp.json"),
            lambda: mcp.arguments(config.load(root), (), "claude", worktree),
        ),
        ".gitignore": (root / ".gitignore", lambda: repositories.make_root(root)),
        "launch record lock": (
            lanerecord.record_path(root, "lane_a").with_name("lane_a.launch.lock"),
            lambda: lanerecord.update_record(root, "lane_a", session="s"),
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
        patch.setattr(plainspawn.subprocess, "Popen", popen)
        thread = threading.Thread(target=run)
        thread.start()
        thread.join(5)
        if hung := thread.is_alive():  # free it, with a reader of the FIFO it waits for
            reader = os.open(target, os.O_RDWR)
            thread.join()
            os.close(reader)
    assert not hung
    assert all(isinstance(error, (OSError, refusals.Refused, ProjectError)) for error in raised), raised
    said = [str(error) for error in raised]
    if writer == "lane log, supervise":  # which records its refusal as the lane's exit (#245)
        connection = cache.refresh(root)
        rows = cache.query(connection, kind="lane.exited", subject=lanes.subject("lane_b"))
        said += [json.loads(row["line"])["data"]["error"] for row in rows]
        connection.close()
    kind = "cache" if writer.startswith("cache") else "data" if writer.startswith("lane log") else "lock"
    remedy = str(safefiles.linked(target, kind)) if planted == "hard link" else "remove"  # it, or the link
    assert all(remedy in refusal for refusal in said), said
    assert [file.read_bytes() for file in outside.iterdir()] == ([b""] if planted == "hard link" else [])
    assert said or planted != "hard link"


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
    # the owner writes), whose secret-shaped target alone is withheld (#261). A planted link at a lock, which
    # no watcher can hold (`locks.locked` refuses it), reads as free, so `now`, `doctor` and the viewer still
    # finish (#206): never as the lock of what it names, held here. A held lock with a second name is held:
    # b2e2a15 read it as free, so `inbox drain` and `lane retire` pulled beside the live inbox watcher, and
    # the inbox missed a lane start still in `worker-start` (`orcainbox.OrcaInbox._dispatching`).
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
            lanerecord.state_dir(root) / "lane_1.lock",
            OrcaBackend(root, os.environ)._dispatching,
            None,
        ),
        "project.toml": (root / "project.toml", lambda: config.read(root), "owner"),
        "rule snippet": (
            root / "rules" / "cpu.md",
            lambda: lanebrief.snippets(config.load(root), "author"),
            "owner",
        ),
    }[reader]
    path.parent.mkdir(parents=True, exist_ok=True)
    if reader == "rule snippet":
        (root / "project.toml").write_text('[rules]\nauthor = ["cpu"]\n')
    elif reader == "lane lock":  # as `lane start` records it before its `worker-start`
        lanerecord.record_path(root, "lane_1").write_text(json.dumps({"backend": "orca", "run": "run_1"}))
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
    if planted == "hard link":
        line = str(safefiles.linked(path, "data" if whose == "steward" else "owner"))
    elif planted == "fifo":
        line = f"{path} is a link, a FIFO or another file steward did not make: " + (
            "remove it, and steward makes it anew" if whose == "steward" else remedy
        )
    else:
        line = f"{path} is a link, so steward does not use it: " + (
            safefiles.REMEDY if whose == "steward" else remedy
        )
        line += f". It leads to: {'withheld' if secret else outside}"
    if reader == "rule snippet":
        line = f"the author rule snippet cpu cannot be read: {path}: {line}"
    if secret:
        withheld = "steward withheld what it did not write, which holds a secret-shaped string (GitHub token)"
        line = f"{withheld}: {line}"
    assert [recordable(*refusals.parts(error)) for error in raised] == [line]
