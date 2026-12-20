"""What the lease's tests share, and the tests of handoff and resume that take it: the lab, whose root and
local bare origin (`lanefixtures`) hold no lease yet, another machine's root beside it, and the helpers two
or more files use. Each test file binds the fixtures it takes."""

import argparse
import json
import os
import shutil
import signal

import pytest
from helpers import steward
from lanefixtures import build, git

from steward import cache, children, events, lease, leasecmd, watch, watchcmd
from steward.project import register

OTHER = "other-0000"
SINCE = r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d"
T0 = "2026-11-01T00:00:00.000Z"


@pytest.fixture
def lab(project, tmp_path, fake_bin, monkeypatch, made):
    """The lab's root and origin with no lease on origin yet."""
    lab = build(project, tmp_path, fake_bin, monkeypatch, made / "lab")
    git("update-ref", "-d", lease.REF, cwd=lab.origin)
    return lab


def host(root):
    return (root / "local" / "host-id").read_text().strip()


def machine(lab, name):
    """Another machine's root, `name`: what syncs of the lab's root, with its own `local/` and host id."""
    root = lab.tmp / name
    shutil.copytree(lab.root, root, symlinks=True)
    shutil.rmtree(root / "local")
    (root / "local").mkdir()
    (root / "local" / "host-id").write_text(f"{name}\n")
    register(root, os.environ)
    return root


def sync(source, target):
    """Syncthing's delivery of `source`'s own log to `target`."""
    name = host(source)
    shutil.copytree(source / "state" / "log" / name, target / "state" / "log" / name, dirs_exist_ok=True)


def commit(origin):
    """The lease commit on `origin`: its parents and its message's lines."""
    return git("log", "-1", "--format=%P", lease.REF, cwd=origin), git(
        "log", "-1", "--format=%B", lease.REF, cwd=origin
    ).splitlines()


def logged_leases(root):
    return [
        (event["kind"], event["data"]["host"], event["epoch"])
        for event in map(
            json.loads, steward("log", "--kind", "lease", "--json", cwd=root).stdout.splitlines()
        )
    ]


class Stopped(BaseException):
    """A signal or a crash: what no `except` of steward's catches."""


def crashed(lab, monkeypatch, second=0, steal=False, reason="dead"):
    """The lab's machine takes the lease (or steals it) at `second`, and its process stops once the push has
    landed, before the event is written."""
    real = events._write

    def stop(descriptor, data):
        if b'"kind":"lease.' in data:
            raise Stopped
        real(descriptor, data)

    with monkeypatch.context() as patch:
        patch.setattr(events, "_write", stop)
        patch.setenv("STEWARD_CLOCK", f"2026-11-01T00:00:{second:02d}Z")
        patch.chdir(lab.root)
        with pytest.raises(Stopped):
            leasecmd.run(argparse.Namespace(action="take", steal=steal, reason=reason, project=None))


def run_armed(root, monkeypatch, name, group, stopper, interval=None, every=0):
    """The exit code of `steward watch <name> [<group>]` at `root`, run in this process as a root armed it,
    until `stopper`, a timer started beside it, stops it with SIGTERM. It reads the lease at most `every`
    seconds (`watch.INTERVAL`), by default as often as it ticks, so a test steps by its ticks."""
    monkeypatch.setattr(children, "cancelled", False)  # which the stop sets
    monkeypatch.setattr(watch, "INTERVAL", every)
    monkeypatch.chdir(root)
    action = argparse.Namespace(
        watcher=name, group=group, project=None, interval=interval, wake=None, parent=os.getpid()
    )
    handlers = {number: signal.getsignal(number) for number in (signal.SIGTERM, signal.SIGINT)}
    stopper.start()
    try:
        return watchcmd.run(action)
    finally:
        stopper.cancel()
        stopper.join()
        for number, handler in handlers.items():
            signal.signal(number, handler)


def at(second):
    return {**os.environ, "STEWARD_CLOCK": f"2026-11-01T00:00:{second:02d}Z"}


def read(root, query):
    connection = cache.refresh(root)
    try:
        return query(connection)
    finally:
        connection.close()
