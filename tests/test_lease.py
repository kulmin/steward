"""`steward lease show|take|release` against a local bare origin (`lanefixtures`), never GitHub: the ref's
compare-and-swap, the events and the `lease` table they project, fencing, and the holder-only checks."""

import argparse
import contextlib
import datetime
import http.client
import json
import os
import pathlib
import random
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import types
import zoneinfo

import pytest
from helpers import (
    CHECKOUT,
    TIMEOUT,
    declare,
    limited,
    on_host,
    signal_self,
    soon,
    steward,
    transitions,
    write_script,
)
from lanefixtures import Session, build, git, hold

from steward import (
    adopt,
    alarm,
    alarmcheck,
    arming,
    cache,
    checks,
    clock,
    config,
    doctor,
    environment,
    eventread,
    events,
    expect,
    githubwatch,
    gitrun,
    handoff,
    inbox,
    launch,
    lease,
    log,
    owngit,
    process,
    relay,
    renewal,
    watch,
    watchcmd,
)
from steward.clock import Hlc
from steward.project import register
from steward.view import Viewer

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


def test_a_take_shows_and_releases_the_lease_as_commits_on_origin_each_after_the_last(lab):
    here = host(lab.root)
    assert steward("lease", "show", cwd=lab.root).stdout == "no lease: take it with `steward lease take`\n"

    took = steward("lease", "take", "--reason", "first  machine", cwd=lab.root)
    assert re.fullmatch(f"took the lease: held by {here} since {SINCE} \\(epoch 1\\)\n", took.stdout)
    first = git("rev-parse", lease.REF, cwd=lab.origin)
    parents, body = commit(lab.origin)
    assert parents == ""
    assert body[0] == f"steward lease: epoch 1, held by {here}"
    assert body[2:5] == [f"host: {here}", "epoch: 1", "reason: first machine"]
    shown = steward("lease", "show", cwd=lab.root).stdout
    assert re.fullmatch(f"held by {here} since {SINCE} \\(epoch 1\\), here\n", shown)

    released = steward("lease", "release", cwd=lab.root)
    assert re.fullmatch(f"released the lease: released by {here} at {SINCE} \\(epoch 1\\)\n", released.stdout)
    parents, body = commit(lab.origin)
    assert parents == first and any(line.startswith("released_at: ") for line in body)
    release = git("rev-parse", lease.REF, cwd=lab.origin)
    again = steward("lease", "take", cwd=lab.root)
    assert re.fullmatch(f"took the lease: held by {here} since {SINCE} \\(epoch 2\\)\n", again.stdout)
    assert commit(lab.origin)[0] == release

    # Epochs only grow: with the ref gone from origin (deleted, or the arbiter moved to a new ops repo), the
    # next take is above every epoch the logs hold, so neither it nor what follows it is fenced
    git("update-ref", "-d", lease.REF, cwd=lab.origin)
    assert "(epoch 3)" in steward("lease", "take", cwd=lab.root).stdout
    assert steward("pin", "after", cwd=lab.root).returncode == 0

    logged = steward("log", "--kind", "lease", "--json", cwd=lab.root).stdout.splitlines()
    kinds = [(event["kind"], event["epoch"], event["data"]["epoch"]) for event in map(json.loads, logged)]
    assert kinds == [
        ("lease.taken", 1, 1),
        ("lease.released", 1, 1),
        ("lease.taken", 2, 2),
        ("lease.taken", 3, 3),
    ]
    shown = steward("now", cwd=lab.root).stdout
    assert re.fullmatch(
        f"Lease\n  held by {here} since {SINCE} \\(epoch 3\\)\n", shown.split("Live lanes")[0]
    )
    assert shown.split("Pins\n")[1].split()[1] == "after"


def test_at_the_open_file_limit_a_take_refuses_with_its_vouch_lock_s_own_words(lab):
    # What the vouch lock needs is loaded before the take's first step, so at a limit that leaves no
    # descriptor for the lock, the take refuses as the lock does, never on an import (#425)
    done = limited("call", "steward.lease.vouching", "lease", "take", cwd=lab.root)
    said = (
        "steward lease take: steward cannot take the lock of the record of the lanes it vouches for, so it"
        f" leaves it as it is. The system said: [Errno 24] Too many open files: '{lab.root}/local'\n"
    )
    assert (done.returncode, done.stdout, done.stderr) == (1, "", said)


def test_of_two_machines_taking_the_lease_at_once_exactly_one_wins_and_the_other_refuses(lab):
    other = machine(lab, OTHER)
    # Each push waits in origin until both are in, so both read a free lease before either lands.
    barrier = lab.tmp / "barrier"
    barrier.mkdir()
    write_script(
        lab.origin / "hooks" / "pre-receive",
        f'touch "{barrier}/$$"\nfor _ in $(seq 200); do [ "$(ls "{barrier}" | wc -l)" -ge 2 ] && exit 0; '
        "sleep 0.05; done",
    )
    takes = [
        subprocess.Popen(
            [CHECKOUT / "bin" / "steward", "lease", "take"],
            cwd=root,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for root in (lab.root, other)
    ]
    done = [(take.wait(timeout=60), *take.communicate()) for take in takes]
    assert len(os.listdir(barrier)) == 2
    (winner,) = [root for root, (code, _, _) in zip((lab.root, other), done, strict=True) if code == 0]
    ((code, _, said),) = [result for result in done if result[0] != 0]
    assert code == 1
    assert re.fullmatch(
        f"steward lease take: LEASE: held by {host(winner)} since {SINCE} \\(epoch 1\\)\n", said
    )
    assert f"host: {host(winner)}" in commit(lab.origin)[1]


def test_a_take_never_forces_over_a_lease_that_moved_after_it_read_it(lab):
    lab_host = host(lab.root)
    other = machine(lab, OTHER)
    assert steward("lease", "take", cwd=lab.root).returncode == 0
    first = git("rev-parse", lease.REF, cwd=lab.origin)
    # The lab's machine takes it again (epoch 2) the moment the other has read epoch 1: as origin packs that
    # commit for the other's fetch, before the other pushes its steal after epoch 1.
    second = hold(lab.origin, lab_host, epoch=2, parent=first)
    git("update-ref", lease.REF, first, cwd=lab.origin)
    hook = write_script(
        lab.tmp / "pack-hook",
        f'[ -e "{lab.tmp}/moved" ] || {{ touch "{lab.tmp}/moved"; '
        f'git --git-dir="{lab.origin}" update-ref {lease.REF} {second} {first}; }}\nexec "$@"',
    )
    git("config", "--global", "uploadpack.packObjectsHook", str(hook), cwd=lab.tmp)

    stolen = steward("lease", "take", "--steal", "--reason", "it looked dead", cwd=other)
    assert (lab.tmp / "moved").exists()
    assert stolen.returncode == 1
    held = f"steward lease take: LEASE: held by {lab_host} since {SINCE} \\(epoch 2\\)\n"
    assert re.fullmatch(held, stolen.stderr)
    assert git("rev-parse", lease.REF, cwd=lab.origin) == second


def test_a_steal_bumps_the_epoch_after_the_held_lease_and_needs_a_reason(lab):
    other = machine(lab, OTHER)
    assert steward("lease", "take", cwd=lab.root).returncode == 0
    first = git("rev-parse", lease.REF, cwd=lab.origin)

    bare = steward("lease", "take", "--steal", cwd=other)
    assert (bare.returncode, bare.stderr) == (
        2,
        "steward lease take: usage error: --steal needs --reason <why>\n",
    )
    stolen = steward("lease", "take", "--steal", "--reason", "the desktop died", cwd=other)
    assert re.fullmatch(f"took the lease: held by {OTHER} since {SINCE} \\(epoch 2\\)\n", stolen.stdout)
    parents, body = commit(lab.origin)
    assert parents == first and body[2:5] == [f"host: {OTHER}", "epoch: 2", "reason: the desktop died"]
    (event,) = map(json.loads, steward("log", "--kind", "lease", "--json", cwd=other).stdout.splitlines())
    assert (event["kind"], event["epoch"], event["data"]["reason"]) == ("lease.stolen", 2, "the desktop died")


def test_a_steal_sorts_after_the_lease_it_replaced_whatever_the_hosts_clocks_say(lab):
    other = machine(lab, OTHER)  # it has not seen the lab's log: its clock runs a second behind
    assert (
        steward("lease", "take", cwd=lab.root, env={"STEWARD_CLOCK": "2026-11-01T00:00:01Z"}).returncode == 0
    )
    stolen = steward(
        "lease",
        "take",
        "--steal",
        "--reason",
        "dead",
        cwd=other,
        env={"STEWARD_CLOCK": "2026-11-01T00:00:00Z"},
    )
    assert stolen.returncode == 0, stolen.stderr
    sync(lab.root, other)
    shown = steward("now", cwd=other).stdout.split("Live lanes")[0]
    assert re.fullmatch(f"Lease\n  held by {OTHER} since {SINCE} \\(epoch 2\\)\n", shown)
    logged = steward("log", "--kind", "lease", cwd=other).stdout
    assert "fenced" not in logged and len(logged.splitlines()) == 2


def logged_leases(root):
    return [
        (event["kind"], event["data"]["host"], event["epoch"])
        for event in map(
            json.loads, steward("log", "--kind", "lease", "--json", cwd=root).stdout.splitlines()
        )
    ]


def test_a_lease_change_whose_event_would_refuse_never_reaches_origin(lab):
    other = machine(lab, OTHER)
    assert steward("lease", "take", cwd=lab.root).returncode == 0
    first = git("rev-parse", lease.REF, cwd=lab.origin)
    stolen = steward("lease", "take", "--steal", "--reason", "x" * 5000, cwd=other)
    assert stolen.returncode == 1 and "over 4096" in stolen.stderr, stolen.stderr
    assert git("rev-parse", lease.REF, cwd=lab.origin) == first
    assert logged_leases(other) == []


@pytest.mark.parametrize("stacked", [False, True])
def test_a_take_whose_push_errors_once_origin_took_it_has_won_and_is_logged_once(
    lab, monkeypatch, capsys, stacked
):
    real = owngit.source_git

    def dropped(source, *args, **options):  # the connection drops once origin has updated the ref
        done = real(source, *args, **options)
        if args[0] == "push":
            if stacked:  # and another machine steals before the read-back
                hold(lab.origin, OTHER, epoch=2, parent=git("rev-parse", lease.REF, cwd=lab.origin))
            raise gitrun.Failed("git push failed")
        return done

    monkeypatch.setattr(owngit, "source_git", dropped)
    monkeypatch.chdir(lab.root)
    action = argparse.Namespace(action="take", steal=False, reason="", project=None)
    assert lease.run(action) == 0, capsys.readouterr().err
    assert capsys.readouterr().out.startswith("took the lease: held by ")
    assert logged_leases(lab.root) == [("lease.taken", host(lab.root), 1)]


def test_a_change_a_read_logged_while_its_push_was_in_flight_is_not_logged_again(lab, monkeypatch, capsys):
    # The push runs with the log's lock free: so another process's read of this host's, once origin took the
    # change and while its push is still in flight, logs it at once, and the push then logs it no more.
    real, shown = owngit.source_git, []

    def read_meanwhile(source, *args, **options):
        done = real(source, *args, **options)
        if args[0] == "push":
            shown.append(steward("lease", "show", cwd=lab.root).stdout)
        return done

    monkeypatch.setattr(owngit, "source_git", read_meanwhile)
    monkeypatch.chdir(lab.root)
    action = argparse.Namespace(action="take", steal=False, reason="", project=None)
    assert lease.run(action) == 0, capsys.readouterr().err
    assert re.fullmatch(f"held by {host(lab.root)} since {SINCE} \\(epoch 1\\), here\n", *shown)
    assert logged_leases(lab.root) == [("lease.taken", host(lab.root), 1)]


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
            lease.run(argparse.Namespace(action="take", steal=steal, reason=reason, project=None))


@pytest.mark.parametrize("reader", ["show", "take", "release", "hold"])
def test_a_change_that_landed_on_origin_but_was_never_logged_is_logged_once_at_the_next_read(
    lab, monkeypatch, reader
):
    here = host(lab.root)
    # The host's newest day file is a day before the change's clock, so its event goes into its clock's
    assert (
        steward("pin", "early", cwd=lab.root, env={"STEWARD_CLOCK": "2026-10-31T00:00:00Z"}).returncode == 0
    )
    crashed(lab, monkeypatch)
    assert commit(lab.origin)[1][0] == f"steward lease: epoch 1, held by {here}"
    assert logged_leases(lab.root) == []

    other = machine(lab, OTHER)  # only the host the change names logs it
    assert steward("lease", "show", cwd=other).returncode == 0
    assert logged_leases(other) == []

    if reader == "hold":  # each dispatch and merge check, and each leased watcher's start and tick
        assert lease.hold(lab.root, dict(os.environ)).host == here
    else:
        done = steward("lease", reader, cwd=lab.root)
        assert done.returncode == 0, done.stderr
    logged = logged_leases(lab.root)
    assert logged[0] == ("lease.taken", here, 1)
    assert logged[1:] == ([("lease.released", here, 1)] if reader == "release" else [])
    assert steward("lease", "show", cwd=lab.root).returncode == 0
    assert logged_leases(lab.root) == logged


def lab_log(root):
    """The lease and pin events the root's log holds, in log order: each kind, pin text and fenced mark."""
    rows = read(root, lambda connection: cache.query(connection, fenced=True))
    return [
        (row["kind"], json.loads(row["data"]).get("text"), row["fenced"])
        for row in rows
        if row["kind"].startswith(("lease.", "pin."))
    ]


def test_a_reconciled_steal_takes_its_commit_s_clock_so_the_old_holder_s_later_events_are_fenced_not_its_own(
    lab, monkeypatch
):
    other = machine(lab, OTHER)
    assert steward("lease", "take", cwd=other, env=at(1)).returncode == 0
    sync(other, lab.root)
    crashed(lab, monkeypatch, second=5, steal=True)
    assert steward("pin", "mid", cwd=lab.root, env=at(8)).returncode == 0  # before it read the lease again
    assert steward("pin", "stale", cwd=other, env=at(7)).returncode == 0  # it has not seen the steal
    sync(other, lab.root)

    assert steward("lease", "show", cwd=lab.root, env=at(9)).returncode == 0
    assert steward("pin", "late", cwd=lab.root, env=at(1)).returncode == 0  # its clock stepped back
    assert lab_log(lab.root) == [
        ("lease.taken", None, 0),
        ("lease.stolen", None, 0),
        ("pin.added", "stale", 1),
        ("pin.added", "mid", 0),  # written under the epoch before, by the host that took this one
        ("pin.added", "late", 0),
    ]
    assert pins(lab.root) == ["mid", "late"]
    (stolen,) = read(lab.root, lambda connection: cache.query(connection, kind="lease.stolen"))
    assert f"hlc: {stolen['hlc']}" in commit(lab.origin)[1] and stolen["epoch"] == 2


@pytest.mark.parametrize("window", ["push", "crash"])
@pytest.mark.parametrize("prior", ["released", "held"])
def test_this_host_s_event_after_its_change_took_its_clock_sorts_after_the_change_whatever_its_clock_says(
    lab, monkeypatch, prior, window
):
    # Another machine took the lease, and released it or holds it still; its log has not synced here. This
    # host's event, written while its own change's push is in flight, or after the push landed and its process
    # died, takes a clock below the change's own (a step back), and still sorts after it: so it is applied,
    # and nothing this host wrote is fenced.
    other = machine(lab, OTHER)
    assert steward("lease", "take", cwd=other, env=at(1)).returncode == 0
    if prior == "released":
        assert steward("lease", "release", cwd=other, env=at(2)).returncode == 0
    steal = prior == "held"

    def pin():
        assert steward("pin", "window", cwd=lab.root, env=at(4)).returncode == 0

    if window == "crash":
        crashed(lab, monkeypatch, second=5, steal=steal)
        pin()
    else:
        real = owngit.source_git

        def pin_meanwhile(source, *args, **options):
            if args[0] == "push":
                pin()
            return real(source, *args, **options)

        with monkeypatch.context() as patch:
            patch.setattr(owngit, "source_git", pin_meanwhile)
            patch.setenv("STEWARD_CLOCK", "2026-11-01T00:00:05Z")
            patch.chdir(lab.root)
            assert lease.run(argparse.Namespace(action="take", steal=steal, reason="dead", project=None)) == 0
    assert steward("lease", "show", cwd=lab.root, env=at(9)).returncode == 0  # logs a crashed change
    sync(other, lab.root)
    changes = ["lease.taken", "lease.stolen"] if steal else ["lease.taken", "lease.released", "lease.taken"]
    assert lab_log(lab.root) == [*((kind, None, 0) for kind in changes), ("pin.added", "window", 0)]
    assert pins(lab.root) == ["window"]
    assert "fenced" not in steward("now", cwd=lab.root).stdout


@pytest.mark.parametrize("seen", ["lost take", "lost steal", "release a steal beat", "read", "won stacked"])
def test_this_host_s_events_after_it_saw_another_host_s_higher_lease_on_origin_are_applied_before_any_sync(
    lab, monkeypatch, seen
):
    # This host sees another host's change on origin, by losing a race to it, by reading it back after its own
    # won push errored, or by a read, before that host's log syncs here. Its events from then on carry the
    # change's epoch and sort after it, so once the log syncs, none of them is fenced.
    other, third = machine(lab, OTHER), machine(lab, "third-0000")
    winner = third if seen == "lost steal" else other
    if seen not in ("read", "won stacked"):
        assert (
            steward(
                "lease", "take", cwd=lab.root if seen.startswith("release") else other, env=at(1)
            ).returncode
            == 0
        )
    if seen == "lost take":
        assert steward("lease", "release", cwd=other, env=at(2)).returncode == 0
    if seen == "read":
        assert steward("lease", "take", cwd=winner, env=at(5)).returncode == 0
        assert steward("lease", "show", cwd=lab.root, env=at(5)).returncode == 0
    else:
        real, raced = owngit.source_git, []
        stealing = () if seen == "lost take" else ("--steal", "--reason", "x")

        def race(source, *args, **options):  # the winner's change lands first, or right after this host's
            if args[0] != "push" or raced:
                return real(source, *args, **options)
            if seen == "won stacked":  # whose push then errors
                real(source, *args, **options)
            raced.append(steward("lease", "take", *stealing, cwd=winner, env=at(5)))
            if seen == "won stacked":
                raise gitrun.Failed("git push failed")
            return real(source, *args, **options)

        action = argparse.Namespace(
            action="release" if seen.startswith("release") else "take",
            steal=seen == "lost steal",
            reason="dead",
            project=None,
        )
        with monkeypatch.context() as patch:
            patch.setattr(owngit, "source_git", race)
            patch.setenv("STEWARD_CLOCK", "2026-11-01T00:00:05Z")
            patch.chdir(lab.root)
            assert lease.run(action) == (0 if seen == "won stacked" else 1)
        assert raced[0].returncode == 0, raced[0].stderr
    assert steward("pin", "after", cwd=lab.root, env=at(6)).returncode == 0
    assert steward("lease", "show", cwd=lab.root, env=at(7)).returncode == 0
    assert steward("pin", "later", cwd=lab.root, env=at(8)).returncode == 0
    for source in {other, winner}:
        sync(source, lab.root)
    assert pins(lab.root) == ["after", "later"]


def pins(root):
    """The texts of the pins the cache's `pins` table holds, in log order."""
    return read(root, lambda connection: [row[0] for row in connection.execute("SELECT text FROM pins")])


def test_a_change_reconciled_on_a_later_day_is_the_epoch_of_its_host_s_later_events_and_of_the_next_take(
    lab, monkeypatch
):
    crashed(lab, monkeypatch)  # on 2026-11-01
    nextday = {**os.environ, "STEWARD_CLOCK": "2026-11-02T00:00:00Z"}
    for command in (("pin", "before"), ("lease", "show"), ("pin", "after"), ("lease", "show")):
        assert steward(*command, cwd=lab.root, env=nextday).returncode == 0
    git("update-ref", "-d", lease.REF, cwd=lab.origin)  # the ref deleted on origin
    assert steward("lease", "take", cwd=lab.root, env=nextday).returncode == 0
    epochs = {
        event["data"]["text"]: event["epoch"]
        for event in map(
            json.loads, steward("log", "--kind", "pin", "--json", cwd=lab.root).stdout.splitlines()
        )
    }
    assert (epochs, pins(lab.root)) == ({"before": 0, "after": 1}, ["before", "after"])
    assert logged_leases(lab.root) == [("lease.taken", host(lab.root), 1), ("lease.taken", host(lab.root), 2)]


def test_a_change_another_host_replaced_before_it_was_logged_is_logged_once_and_its_host_s_events_apply(
    lab, monkeypatch
):
    here, other = host(lab.root), machine(lab, OTHER)
    assert steward("lease", "take", cwd=other, env=at(1)).returncode == 0
    assert steward("lease", "release", cwd=other, env=at(2)).returncode == 0  # neither has synced here
    crashed(lab, monkeypatch, second=5)  # it reads epoch 1 released on origin and pushes epoch 2
    assert steward("pin", "window", cwd=lab.root, env=at(6)).returncode == 0  # at origin's epoch it read, 1
    assert steward("lease", "take", "--steal", "--reason", "dead", cwd=other, env=at(7)).returncode == 0
    sync(other, lab.root)
    for _ in range(2):
        assert steward("lease", "show", cwd=lab.root, env=at(9)).returncode == 0
    assert logged_leases(lab.root) == [
        ("lease.taken", OTHER, 1),
        ("lease.released", OTHER, 1),
        ("lease.taken", here, 2),
        ("lease.stolen", OTHER, 3),
    ]
    assert pins(lab.root) == ["window"]


def test_after_a_reconcile_past_a_dead_writer_s_line_this_host_s_log_still_says_its_highest_epoch(
    lab, monkeypatch
):
    here, other = host(lab.root), machine(lab, OTHER)
    assert steward("lease", "take", cwd=other, env=at(1)).returncode == 0
    assert steward("lease", "release", cwd=other, env=at(2)).returncode == 0
    crashed(lab, monkeypatch, second=5)  # epoch 2, replaced by the steal before it is logged
    assert steward("lease", "take", "--steal", "--reason", "dead", cwd=other, env=at(7)).returncode == 0
    sync(other, lab.root)
    assert steward("pin", "mine", cwd=lab.root, env=at(8)).returncode == 0  # under epoch 3
    newest = max(day for day in eventread.log_files(lab.root) if day.parent.name == here)
    with newest.open("ab") as day:
        day.write(b'{"v":1')  # a writer that died
    assert steward("lease", "show", cwd=lab.root, env=at(9)).returncode == 0  # logs epoch 2 after the line

    third = machine(lab, "third-0000")  # it has synced this host's log, not the other host's yet
    shutil.rmtree(third / "state" / "log" / OTHER)
    assert steward("pin", "third", cwd=third, env=at(10)).returncode == 0
    sync(other, third)
    assert pins(third) == ["mine", "third"]


def test_a_logged_change_whose_line_lacks_only_its_newline_is_not_logged_again(lab):
    assert steward("lease", "take", cwd=lab.root).returncode == 0
    (day,) = [day for day in eventread.log_files(lab.root) if b"lease.taken" in day.read_bytes()]
    day.write_bytes(day.read_bytes().removesuffix(b"\n"))  # the write stopped one byte short
    assert steward("lease", "show", cwd=lab.root).returncode == 0
    assert day.read_bytes().count(b'"kind":"lease.taken"') == 1


def test_a_line_the_cache_skips_does_not_count_as_the_change_logged(lab, monkeypatch):
    # A lane can write the log (#452): a line with the change's clock and data in an envelope no steward
    # writes logs nothing, so the next read logs the change.
    here = host(lab.root)
    crashed(lab, monkeypatch)
    fields = dict(line.split(": ", 1) for line in commit(lab.origin)[1] if ": " in line)
    data = {"host": here, "epoch": 1, "reason": "dead", "taken_at": fields["taken_at"], "released_at": None}
    planted = {"v": 1, "id": "not an id", "ts": T0, "hlc": fields["hlc"], "host": here, "epoch": 1}
    planted |= {"actor": "root", "kind": "lease.taken", "subject": "lease:1", "data": data}
    day = eventread.log_dir(lab.root) / here / f"{Hlc.parse(fields['hlc']).date()}.jsonl"
    with day.open("a") as file:
        file.write(json.dumps(planted, separators=(",", ":")) + "\n")  # as steward writes, which it matches
    assert steward("lease", "show", cwd=lab.root).returncode == 0
    assert logged_leases(lab.root) == [("lease.taken", here, 1)]


def test_a_change_another_process_of_this_host_logged_first_is_not_logged_again(lab, monkeypatch):
    assert steward("lease", "take", cwd=lab.root).returncode == 0
    real, checked = lease._logged, []

    def stale(root, change):  # the first check read the log just before another process logged the take
        checked.append(change)
        return len(checked) > 1 and real(root, change)

    monkeypatch.setattr(lease, "_logged", stale)
    assert lease.hold(lab.root, dict(os.environ)).host == host(lab.root)
    assert logged_leases(lab.root) == [("lease.taken", host(lab.root), 1)]


def messages_read(lab, monkeypatch):
    """How many lease commits' messages one `lease show` reads."""
    real, read = owngit.source_git, []

    def counted(source, *args, **options):
        done = real(source, *args, **options)
        read.append(done.count("steward lease: epoch "))
        return done

    with monkeypatch.context() as patch:
        patch.setattr(owngit, "source_git", counted)
        patch.chdir(lab.root)
        assert lease.run(argparse.Namespace(action="show", project=None)) == 0
    return sum(read)


def test_a_steady_read_of_the_lease_reads_its_tip_alone_however_many_changes_came_before(lab, monkeypatch):
    assert steward("lease", "take", cwd=lab.root).returncode == 0
    first = messages_read(lab, monkeypatch)
    for action in ("release", "take") * 3:
        assert steward("lease", action, cwd=lab.root).returncode == 0
    # The ref's read and this host's newest change, the tip: after 1 change, and after 7
    assert (first, messages_read(lab, monkeypatch)) == (2, 2)


def stack(origin, changes):
    """`changes` (Leases) stacked on origin's lease ref by hand, oldest first, with no event."""
    tip = subprocess.run(["git", "rev-parse", "-q", "--verify", lease.REF], cwd=origin, capture_output=True)
    stream = b"".join(
        b"commit refs/steward/lease\ncommitter steward <steward@lab> 0 +0000\n"
        + b"data %d\n%s\n" % (len(message), message)
        + (b"from %s" % tip.stdout if n == 0 and tip.stdout else b"")
        for n, message in enumerate(change.message().encode() for change in changes)
    )
    subprocess.run(
        ["git", "fast-import", "--quiet"], cwd=origin, input=stream, check=True, capture_output=True
    )


def test_a_host_that_never_logged_a_change_reads_its_own_alone_however_many_other_hosts_made(
    lab, monkeypatch
):
    here, other = host(lab.root), machine(lab, OTHER)
    # The owner's config changes neither what the walk matches nor how a message reads
    with (pathlib.Path(os.environ["HOME"]) / ".gitconfig").open("a") as config_file:
        config_file.write("[grep]\n\tpatternType = fixed\n[i18n]\n\tcommitEncoding = latin1\n")
    assert steward("lease", "take", cwd=other, env=at(1)).returncode == 0
    assert steward("lease", "release", cwd=other, env=at(2)).returncode == 0
    crashed(lab, monkeypatch, second=5, reason="réunion")  # epoch 2, after the release: its log holds none
    # Each names this host only where no anchored line does: in a host id it begins, and a reason it ends
    near = [
        lease.Lease("", f"{here}-0", 2 + n, f"x host: {here}", T0, None, f"{1793491210000 + n}-0000")
        for n in range(1, 201)
    ]
    stack(lab.origin, near)
    # The ref's read, this host's change and its parent's; then the ref's read and this host's change
    assert [messages_read(lab, monkeypatch) for _ in range(2)] == [3, 2]
    assert logged_leases(lab.root) == [("lease.taken", here, 2)]
    shown = json.loads(steward("log", "--kind", "lease", "--json", cwd=lab.root).stdout)
    assert shown["data"]["reason"] == "réunion"


def test_every_change_of_this_host_s_its_log_lacks_is_logged_once_however_many(lab):
    here = host(lab.root)
    taken, released = (
        lease.Lease("", here, 1, "lab", T0, *end)
        for end in ((None, "1793491201000-0000"), (T0, "1793491202000-0000"))
    )
    stack(lab.origin, [taken, released])  # as if both pushes had stopped before their events
    for _ in range(2):
        assert steward("lease", "show", cwd=lab.root).returncode == 0
    assert logged_leases(lab.root) == [("lease.taken", here, 1), ("lease.released", here, 1)]


def test_events_carry_their_host_s_epoch_and_one_written_under_an_older_epoch_is_fenced(lab):
    lab_host = host(lab.root)
    other = machine(lab, OTHER)
    assert steward("lease", "take", cwd=lab.root).returncode == 0
    assert steward("pin", "before", cwd=lab.root).returncode == 0
    assert steward("lease", "take", "--steal", "--reason", "partitioned", cwd=other).returncode == 0
    # The lab's machine has not seen the steal yet: its pin is under epoch 1, after epoch 2 began.
    assert steward("pin", "stale", cwd=lab.root).returncode == 0
    sync(other, lab.root)
    assert steward("pin", "after", cwd=lab.root).returncode == 0
    # The old holder's next take exempts its own events after that take alone: `stale` stays fenced
    assert steward("lease", "release", cwd=other).returncode == 0
    sync(other, lab.root)
    assert steward("lease", "take", cwd=lab.root).returncode == 0

    pins = steward("log", "--kind", "pin", "--json", cwd=lab.root).stdout.splitlines()
    epochs = {event["data"]["text"]: event["epoch"] for event in map(json.loads, pins)}
    assert epochs == {"before": 1, "stale": 1, "after": 2}
    shown = steward("now", cwd=lab.root).stdout
    lease_lines = shown.split("Lease\n")[1].split("Live lanes\n")[0].splitlines()
    assert re.fullmatch(f"  held by {lab_host} since {SINCE} \\(epoch 3\\)", lease_lines[0])
    fenced = f"  fenced: {SINCE}  {lab_host}  pin.added  pin:pin_\\w+: epoch 1, written under epoch 2, "
    assert len(lease_lines) == 2 and re.fullmatch(fenced + "never applied", lease_lines[1])
    assert [line.split()[1] for line in shown.split("Pins\n")[1].splitlines()] == ["before", "after"]
    marked = [
        line for line in steward("log", "--kind", "pin", cwd=lab.root).stdout.splitlines() if "stale" in line
    ]
    assert len(marked) == 1 and "  pin.added (fenced)  " in marked[0]


HOLDER_ONLY = {
    "lane start": ("lane", "start", "--kind", "author", "--spec", "-"),
    "pr ready": ("pr", "ready", "7"),
    "pr merge": ("pr", "merge", "7", "--record", "-"),
    "watch github": ("watch", "github"),
    "watch inbox": ("watch", "inbox"),
    "lease take": ("lease", "take"),
    "lease release": ("lease", "release"),
    "secret set": ("secret", "set", "agents/app/api"),
}


@pytest.mark.parametrize("command", HOLDER_ONLY)
def test_a_holder_only_command_refuses_with_the_lease_line_where_origin_says_another_holds_it(lab, command):
    assert steward("lease", "take", cwd=lab.root).returncode == 0
    hold(lab.origin, OTHER, epoch=2)  # moved on origin alone: the check reads origin, never the log
    # An entry `secret set`'s own refusals pass. No agent runs, so a check after the agent's would refuse as
    # a locked vault, and one after stdin is read would move its offset
    if command == "secret set":
        toml = lab.root / "project.toml"
        toml.write_text(toml.read_text().replace('agent_prefix = ""', 'agent_prefix = "agents/app/"', 1))
    (lab.tmp / "stdin").write_text("Do the thing.")
    with (lab.tmp / "stdin").open("rb") as piped:
        argv = [CHECKOUT / "bin" / "steward", *HOLDER_ONLY[command]]
        refused = subprocess.run(argv, cwd=lab.root, stdin=piped, capture_output=True, text=True, timeout=20)
        offset = os.lseek(piped.fileno(), 0, os.SEEK_CUR)
    assert refused.returncode == 1
    held = f"steward {command}: LEASE: held by {OTHER} since {SINCE} \\(epoch 2\\)\n"
    assert re.fullmatch(held, refused.stderr)
    assert command != "secret set" or offset == 0, "stdin was read"
    assert steward("now", cwd=lab.root).returncode == 0  # a read-only command works everywhere


@pytest.mark.parametrize("last", ["none", "another's", "released", "unreadable"])
def test_an_adopted_session_takes_only_a_lease_no_machine_held_and_never_steals_one(lab, last):
    # #593: one another machine holds refuses the adoption; one a handoff released stays, as a plain take
    # would give up the lanes it parked, which `steward resume` takes over. An unreadable one refuses too.
    if last == "unreadable":
        lab.origin.rename(lab.tmp / "away")
    elif last != "none":
        hold(lab.origin, OTHER, epoch=2, released_at=T0 if last == "released" else None)
        before = commit(lab.origin)
    session = Session(lab.tmp / "agents", "claude", lab.root)
    try:
        code, said = session.steward("adopt")
        if last == "another's":
            assert code == 1 and re.fullmatch(
                "steward adopt: you are not the coordinator: "
                f"LEASE: held by {OTHER} since {SINCE} \\(epoch 2\\)\n",
                said,
            )
            assert arming.armed(lab.root) is None and commit(lab.origin) == before
            assert not [name for name in watch.instances(lab.root) if watch.running(lab.root, name)]
            return
        if last == "unreadable":
            assert code == 1 and said.startswith("steward adopt: ") and arming.armed(lab.root) is None, said
            return
        assert code == 0 and arming.armed(lab.root)["pid"] == session.process.pid, said
        if last == "none":
            assert f"host: {host(lab.root)}" in commit(lab.origin)[1]
        else:
            assert f"lease: released by {OTHER}" in said and "`steward resume`" in said
            assert "\nwatchers: none started: this machine does not hold the lease" in said, said
            assert commit(lab.origin) == before
    finally:
        session.end()


@pytest.mark.parametrize("step", ["lease", "write"])
def test_a_steward_root_started_during_an_adoption_is_the_root_and_the_log_says_so(
    lab, monkeypatch, capsys, step
):
    # #593: `steward root` waits for no lease step, and the adoption it overtakes then refuses, naming the
    # lease that stays this machine's, with no start logged, which a relay would start after. One that comes
    # as the adoption writes goes after it, so its record is never written over.
    append, take = events.append, adopt._lease
    root = threading.Thread(
        target=launch.run_root, args=[argparse.Namespace(project=str(lab.root), agent="claude", again=None)]
    )

    def leased(*args):
        found = take(*args)
        if step == "lease":
            root.start()
            root.join()
        return found

    def writing(folder, kind, **given):
        if step == "write" and given.get("data", {}).get("adopted"):
            root.start()
            root.join(1)  # in vain, as it waits for this write
        return append(folder, kind, **given)

    monkeypatch.setattr(adopt, "_lease", leased)
    monkeypatch.setattr(events, "append", writing)
    monkeypatch.setattr(launch, "_arm", lambda *_: [])
    monkeypatch.setattr(os, "execvpe", lambda *_: None)
    session = subprocess.Popen(["sleep", "60"], cwd=lab.root)
    monkeypatch.setattr(environment, "session", lambda: ("claude", "", [session.pid]))
    try:
        code = adopt.run(argparse.Namespace(project=str(lab.root)))
        root.join()
    finally:
        session.kill()
        session.wait()
    assert arming.armed(lab.root)["pid"] == os.getpid()
    starts = [
        event["data"].get("adopted", False) for event in lab.events() if event["kind"] == "root.started"
    ]
    said = capsys.readouterr().err
    if step == "write":
        assert (code, starts) == (0, [True, False]), said
        return
    assert (code, starts) == (1, [False]), said
    assert said.startswith("steward adopt: you are not the coordinator: another session coordinates "), said
    assert f"; lease: took the lease: held by {host(lab.root)} " in said, said


def test_a_session_on_record_stays_the_root_while_origin_is_away_and_arms_nothing_after_a_handoff(
    lab, monkeypatch
):
    # #593: the coordinator runs `steward adopt` at every start and compaction, so a network fault is a note
    # and never stands it down; and neither that nor its relay brings back what a handoff stopped here.
    names = watch.instances(lab.root)

    def running():
        return [name for name in names if watch.running(lab.root, name)]

    session = Session(lab.tmp / "agents", "claude", lab.root)
    try:
        assert session.steward("adopt")[0] == 0
        lab.origin.rename(lab.tmp / "away")
        code, said = session.steward("adopt")
        assert code == 0 and said.startswith("ready: ") and "\nwarning: the lease was not read: " in said, (
            said
        )
        (lab.tmp / "away").rename(lab.origin)

        handoff._stop_watchers(lab.root)
        assert steward("lease", "release", cwd=lab.root).returncode == 0
        code, said = session.steward("adopt")
        assert code == 0 and "\nwatchers: none started: this machine does not hold the lease" in said, said
        report = doctor.diagnose(str(lab.root), dict(os.environ), lab.root)
        details = {check["name"]: check["detail"] for check in report["checks"]}
        assert "this machine does not hold the lease" in details["watchers"]
        assert "take it with `steward resume` after a handoff" in details["lease"]
        with monkeypatch.context() as patched:
            patched.setattr(os, "fork", lambda: pytest.fail("the relay armed what the handoff stopped"))
            relay._rearm(lab.root, dict(os.environ))
        assert running() == []
        # A lease this host takes again ends a handoff too: the step adopt's own `lease:` line names
        events.append(lab.root, "handoff", actor="root", data={"to": "peer"}, environ=dict(os.environ))
        assert steward("lease", "take", cwd=lab.root).returncode == 0
        assert session.steward("adopt")[0] == 0 and running() == names
        # One another machine stole refuses even the session on record: one machine coordinates
        mine = git("rev-parse", lease.REF, cwd=lab.origin).strip()
        hold(lab.origin, OTHER, epoch=9, parent=mine)
        code, said = session.steward("adopt")
        assert code == 1 and "you are not the coordinator: LEASE: held by " + OTHER in said, said
        git("update-ref", lease.REF, mine, cwd=lab.origin)
        # One this host released keeps no watcher from its start once the project has no lease to take
        handoff._stop_watchers(lab.root)
        assert steward("lease", "release", cwd=lab.root).returncode == 0
        toml, slug = lab.root / "project.toml", 'slug = "kulmin/app"\n'
        toml.write_text(toml.read_text().replace(slug, f'{slug}role = "reference"\n'))
        assert lease.arbiter(config.load(lab.root)) is None
        code, said = session.steward("adopt")
        assert code == 0 and "none started" not in said and running() == names, said
    finally:
        session.end()


def test_a_leased_watcher_stops_with_the_lease_line_once_this_host_no_longer_holds_the_lease(
    lab, monkeypatch, capsys
):
    hold(lab.origin, host(lab.root))
    ticks = []

    def tick(*_):  # it ticks on the last answer until the read that follows finds the lease elsewhere
        ticks.append(None)
        if len(ticks) == 1:
            hold(lab.origin, OTHER, epoch=2)  # released here and taken there, or stolen

    monkeypatch.setitem(watch.WATCHERS, "leased", watch.Watcher("", {}, tick, interval=0.05, leased=True))
    monkeypatch.setattr(watch, "INTERVAL", 0)  # it reads the lease as often as it ticks
    monkeypatch.chdir(lab.root)
    action = argparse.Namespace(
        watcher="leased", group=None, project=None, interval=None, wake=None, parent=None
    )
    assert watchcmd.run(action) == 1
    said = capsys.readouterr().err
    assert re.fullmatch(f"steward watch leased: LEASE: held by {OTHER} since {SINCE} \\(epoch 2\\)\n", said)


def run_leased(lab, monkeypatch, watcher, stopper):
    """The exit code of `watcher`, run as the watcher `leased` a root armed until `stopper`, a timer started
    beside it, stops it with SIGTERM."""
    monkeypatch.setitem(watch.WATCHERS, "leased", watcher)
    return run_armed(lab.root, monkeypatch, "leased", None, stopper)


def run_armed(root, monkeypatch, name, group, stopper, interval=None, every=0):
    """The exit code of `steward watch <name> [<group>]` at `root`, run in this process as a root armed it,
    until `stopper`, a timer started beside it, stops it with SIGTERM. It reads the lease at most `every`
    seconds (`watch.INTERVAL`), by default as often as it ticks, so a test steps by its ticks."""
    monkeypatch.setattr(process, "cancelled", False)  # which the stop sets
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


def test_a_leased_watcher_a_root_armed_waits_for_the_lease_holding_its_lock_and_never_stops_for_it(
    lab, monkeypatch, capsys
):
    # `steward root` arms the watchers before the root takes the lease, and one that stopped comes back only
    # by a re-arm (#540). So one a root armed takes its lock first, which doctor reads as running, and skips
    # each tick while origin cannot be read or this host does not hold the lease, saying why once.
    reads, ticks, failed, skipped = [], [], [], []
    read = lease.hold

    def holding(*args):
        try:
            read(*args)
        except lease.Unheld:
            reads.append("unheld")
            raise
        except BaseException:
            reads.append("failed")
            raise
        reads.append("held")

    def tick(*_):  # it ticks on the last answer until the read that follows finds the lease elsewhere
        ticks.append(len(reads))
        if len(ticks) == 1:
            hold(lab.origin, OTHER, epoch=2)  # released here and taken there, or stolen

    def steps():
        try:
            for done, then in [
                (lambda: "failed" in reads, lambda: away.rename(lab.origin)),
                (lambda: "unheld" in reads, lambda: hold(lab.origin, host(lab.root))),
                # the second read since, begun once the first had found it elsewhere: no tick runs on
                (lambda: ticks and reads[ticks[0] :].count("unheld") > 1, lambda: skipped.append(len(ticks))),
            ]:
                deadline = time.monotonic() + 20
                while not done():
                    assert time.monotonic() < deadline, f"stuck after {reads}"
                    time.sleep(0.02)
                assert watch.running(lab.root, "leased")  # doctor's "not running" would send for the owner
                then()
            time.sleep(0.5)  # ten ticks' time, none of which runs without the lease
        except BaseException as error:
            failed.append(error)
        finally:
            signal_self(signal.SIGTERM)  # the root's end would do as well

    monkeypatch.setattr(lease, "hold", holding)
    away = lab.tmp / "away"
    lab.origin.rename(away)  # offline: the read fails
    watcher = watch.Watcher("", {}, tick, interval=0.05, leased=True)
    assert run_leased(lab, monkeypatch, watcher, threading.Timer(0, steps)) == 0
    assert not failed, failed
    assert [len(ticks)] == skipped
    said = capsys.readouterr().err.splitlines()
    said = [line.removeprefix("steward watch leased: skipped a tick: ") for line in said]
    assert len(said) == 3 and said[0].startswith("git ls-remote ") and "failed" in said[0], said
    assert said[1].startswith("LEASE: no machine holds it, as origin has no refs/steward/lease: take it")
    assert re.fullmatch(f"LEASE: held by {OTHER} since {SINCE} \\(epoch 2\\)", said[2])


def declare_check(root, script):
    """A check `c` of the group `prod` that runs `script` in `root` every second."""
    write_script(root / "c.sh", script)
    declare(root, ("c", "prod", "c.sh", 1, 60))


def test_only_the_lease_holder_runs_the_checks_so_a_host_that_cannot_reach_the_target_never_alerts(
    lab, monkeypatch
):
    # 2026-12-16 (#663): a host without the lease, whose ssh to the target failed, logged an ALERT every
    # minute, and the holder, whose check passed, cleared each one, its relay waking the coordinator for each
    # CLEAR. Only the holder runs the checks now; a runner a root armed elsewhere waits for the lease.
    monkeypatch.setattr(renewal, "KEPT", {})
    failing = "ssh exit 255: sign_and_send_pubkey: signing failed"
    declare_check(lab.root, f"echo run >> runs\nif [ -e unreachable ]; then echo '{failing}'; exit 1; fi")
    other = machine(lab, OTHER)
    (other / "unreachable").touch()
    hold(lab.origin, host(lab.root))
    unheld, read = [], lease.hold

    def counted(*args):
        try:
            return read(*args)
        except lease.Unheld:
            unheld.append(None)
            raise

    def stop():
        with contextlib.suppress(AssertionError):  # asserted below
            soon(lambda: len(unheld) > 3, "three skipped ticks")
        signal_self(signal.SIGTERM)

    monkeypatch.setattr(lease, "hold", counted)
    assert run_armed(other, monkeypatch, "checks", "prod", threading.Timer(0, stop), interval=0.2) == 0
    assert len(unheld) > 3
    assert not (other / "runs").exists()  # it never ran there
    sync(other, lab.root)
    monkeypatch.setattr(process, "cancelled", False)  # which the stop set

    def ran():  # the holder's runner, whose check passes
        checks._tick(lab.root, runs.environ, 0.2, runs)
        return (lab.root / "runs").exists() and not runs.started

    with contextlib.closing(checks.Runs(lab.root, "prod", dict(os.environ))) as runs:
        soon(ran, "the holder's run")
    assert transitions(lab.root) == []  # no ALERT from either host, so no CLEAR for the relay to print


def test_a_check_runner_that_loses_the_lease_ends_its_runs_unjudged_and_runs_again_once_it_holds_it(
    lab, monkeypatch
):
    # As `github` and `inbox` do, it skips each tick while another host holds the lease; and a run it had in
    # flight goes on there no longer, nor is it judged, as the holder's runner judges the target now.
    monkeypatch.setattr(renewal, "KEPT", {})
    declare_check(lab.root, "echo $$ >> runs\n[ $(wc -l < runs) -eq 1 ] && exec sleep 600\necho down; exit 1")
    hold(lab.origin, host(lab.root))
    runs, failed = lab.root / "runs", []

    def pids():
        return [int(line) for line in runs.read_text().split()] if runs.exists() else []

    def gone(pid):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        return False

    def steps():
        try:
            soon(pids, "the first run")
            hold(lab.origin, OTHER, epoch=2)  # stolen while it runs
            soon(lambda: gone(pids()[0]), "the end of the run in flight")
            assert len(pids()) == 1  # and none started meanwhile
            hold(lab.origin, host(lab.root), epoch=3)
            soon(lambda: transitions(lab.root), "the next run's verdict")
        except BaseException as error:
            failed.append(error)
        finally:
            signal_self(signal.SIGTERM)

    try:
        assert (
            run_armed(lab.root, monkeypatch, "checks", "prod", threading.Timer(0, steps), interval=0.2) == 0
        )
    finally:
        for pid in pids():
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
    assert not failed, failed
    assert transitions(lab.root) == [("check:c", "check.alert", "down")]  # the first run: never judged


def test_a_check_runner_started_by_hand_that_loses_the_lease_stops_with_nothing_judged(
    lab, monkeypatch, capsys
):
    # One started by hand stops with the LEASE line, as `github` and `inbox` do; a run that exited while
    # the lease was taken elsewhere, its outcome not yet written, is judged no more at its stop than at a
    # skipped tick, as the holder's runner judges the target now (#663). The read runs beside the ticks, so
    # the run exits once the tick that took none has rested, and the next tick waits on the read in flight.
    monkeypatch.setattr(renewal, "KEPT", {})
    monkeypatch.setattr(watch, "INTERVAL", 0)  # it reads the lease as often as it ticks
    declare_check(lab.root, "until [ -e go ]; do sleep 0.05; done\necho down; exit 1")
    hold(lab.origin, host(lab.root))
    seen, readers, read, rest = [], [], lease.hold, watch.rest
    waiting, taken = threading.Event(), threading.Event()

    class Seen(checks.Runs):
        def __init__(self, *args):
            super().__init__(*args)
            seen.append(self)

    def stolen(*args):
        if seen and seen[0].started and not taken.is_set():  # a read begun once the run started
            readers.append(threading.current_thread())
            waiting.set()
            taken.wait(TIMEOUT)
        return read(*args)

    def resting(*args):
        rest(*args)
        if waiting.is_set() and not taken.is_set():
            (lab.root / "go").touch()
            (run,) = seen[0].started.values()
            soon(lambda: checks._exited(run.child), "the run's exit")
            hold(lab.origin, OTHER, epoch=2)
            taken.set()
            readers[0].join()

    monkeypatch.setattr(checks, "Runs", Seen)
    monkeypatch.setattr(lease, "hold", stolen)
    monkeypatch.setattr(watch, "rest", resting)
    monkeypatch.chdir(lab.root)
    action = argparse.Namespace(
        watcher="checks", group="prod", project=None, interval=None, wake=None, parent=None
    )
    assert watchcmd.run(action) == 1
    said = capsys.readouterr().err
    assert re.fullmatch(f"steward watch checks: LEASE: held by {OTHER} since {SINCE} \\(epoch 2\\)\n", said)
    assert transitions(lab.root) == []  # not the ALERT of the run that exited


def test_a_check_runner_reads_the_lease_on_its_own_clock_so_a_hung_read_delays_no_check(lab, monkeypatch):
    # The runner ticks every second to start each check that is due and end each run past its timeout, while
    # a read of the lease asks GitHub: about a second, and a minute or more where https hangs (#663). So it
    # reads at most once per `watch.INTERVAL`, one read at a time, beside its ticks, which act on the last
    # answer: here it ticks every 0.2 s and reads at most once a second, and its second read hangs.
    monkeypatch.setattr(renewal, "KEPT", {})
    declare_check(lab.root, "echo run >> runs")
    hold(lab.origin, host(lab.root))
    began, ticks, failed, read, tick = [], [], [], lease.hold, watch.WATCHERS["checks"].tick
    hung = threading.Event()

    def hanging(*args):
        began.append(time.monotonic())
        if len(began) == 2:  # as an https ask on a locked keyring does
            hung.wait(TIMEOUT)
            raise process.Cancelled  # as its git call does once the stop came
        return read(*args)

    def counted(*args):
        ticks.append(len(began))
        tick(*args)

    def runs():
        return len((lab.root / "runs").read_text().split()) if (lab.root / "runs").exists() else 0

    def steps():
        try:
            soon(lambda: len(began) == 2, "the hung read")
            ran = runs()
            write_script(lab.root / "t.sh", "exec sleep 600")
            declare(lab.root, ("t", "prod", "t.sh", 600, 1))  # started now, past its timeout a second later
            soon(lambda: runs() >= ran + 2, "two more runs of c, a second apart")
            timed_out = [("check:t", "check.alert", "timed out after 1 s")]
            soon(lambda: transitions(lab.root) == timed_out, "t's timeout")
        except BaseException as error:
            failed.append(error)
        finally:
            signal_self(signal.SIGTERM)
            hung.set()

    monkeypatch.setattr(lease, "hold", hanging)
    monkeypatch.setitem(watch.WATCHERS, "checks", watch.WATCHERS["checks"]._replace(tick=counted))
    stopper = threading.Timer(0, steps)
    assert run_armed(lab.root, monkeypatch, "checks", "prod", stopper, interval=0.2, every=1) == 0
    assert not failed, failed
    assert len(began) == 2 and began[1] - began[0] > 0.9  # once a second at most, and never two at once
    assert ticks.count(2) > 1  # it ticks on through the hung read, and no tick reads


def test_a_leased_watcher_whose_root_ends_ends_its_lease_read_in_flight_at_once(lab, monkeypatch):
    # A root's end stops its watchers with no signal, so with no `process.cancel` (#540). Joined to its end,
    # a lease read whose git hangs kept the check runner's runs unpoliced, and its lock from the next root's
    # runner, for up to twice `GIT_WAIT`: it ends at once, as at a stop (#663).
    hold(lab.origin, host(lab.root))
    reads, ended, read = [], [], lease.hold

    def hanging(*args):  # the read as it starts finds the lease here, and the next one's git hangs
        reads.append(None)
        if len(reads) == 1:
            return read(*args)
        with process.group(["sleep", "60"]) as child:
            child.communicate()

    def steps():
        soon(lambda: len(reads) > 1, "the hung read")
        ended.append(time.monotonic())

    monkeypatch.setattr(lease, "hold", hanging)
    monkeypatch.setattr(process, "ends", lambda pid: lambda: bool(ended))
    watcher = watch.Watcher("", {}, lambda *_: None, interval=0.05, leased=True)
    monkeypatch.setitem(watch.WATCHERS, "leased", watcher)
    assert run_armed(lab.root, monkeypatch, "leased", None, threading.Timer(0, steps)) == 0
    assert time.monotonic() - ended[0] < 10  # not the 60 s of its git


@pytest.mark.parametrize("answers", ["https", "ssh", "ssh-as-https-hangs"])
def test_an_ssh_origin_s_lease_is_read_by_https_and_by_ssh_only_where_https_fails_or_hangs(
    lab, monkeypatch, answers
):
    # An ssh origin whose identities are absent gave no answer, and each watcher tick waited `GIT_WAIT` on it
    # (#548). So the read asks by https first, as a lane's push reaches GitHub, and by ssh only where https
    # fails, as on a host with no https credentials, or hangs, as a credential helper on a locked keyring
    # does (an ssh host that never answers stands in for it). The checkout lacks the lease commit: its fetch
    # too.
    hold(lab.origin, host(lab.root))
    git("config", "remote.origin.url", "git@github.com:kulmin/app.git", cwd=lab.source)
    serves = "sleep 60" if answers == "https" else f'exec git-upload-pack "{lab.origin}"'
    ssh = write_script(lab.tmp / "ssh", f'case "$1" in hang.invalid) exec sleep 60 ;; esac\n{serves}')
    for key, value in {"core.sshCommand": ssh, "ssh.variant": "simple"}.items():
        git("config", "--global", key, value, cwd=lab.tmp)
    https = {"ssh": lab.tmp / "nowhere", "ssh-as-https-hangs": "ssh://hang.invalid/kulmin/app.git"}
    if answers in https:
        git(
            "config",
            "--global",
            f"url.{https[answers]}.insteadOf",
            "https://github.com/kulmin/app.git",
            cwd=lab.tmp,
        )
    monkeypatch.setattr(gitrun, "GIT_WAIT", 3 if answers == "ssh-as-https-hangs" else 10)
    assert lease.hold(lab.root, dict(os.environ)).host == host(lab.root)


@pytest.mark.parametrize("renewed", [False, True])
def test_a_leased_watcher_whose_lease_read_fails_ticks_on_the_hold_it_last_read_and_says_why_once(
    lab, monkeypatch, capsys, renewed
):
    # A read that fails says why, once, and skips none of the watcher's own work while the last read found
    # the lease here (#548); one that never found it here skips its ticks (the armed watcher's test above).
    # One gone over to new code has the read of the code before, and nothing kept in another shape (#585).
    hold(lab.origin, host(lab.root))
    reads, ticks, read = [], [], lease.hold
    monkeypatch.setattr(renewal, "KEPT", {})
    if renewed:
        lab.origin.rename(lab.tmp / "away")
        (lab.tmp / "lock").write_text(repr({"nopull": ["a"], "watcher": {"since": time.monotonic()}}))
        monkeypatch.setenv(renewal.RENEWED, str(os.open(lab.tmp / "lock", os.O_RDWR)))

    def offline(*args):
        reads.append(None)
        if len(reads) == 2 and not renewed:
            lab.origin.rename(lab.tmp / "away")  # offline from here on: every read fails
        return read(*args)

    def tick(*_):
        ticks.append(len(reads))
        if len(reads) > 2:  # the third read begun, so two failed, and it ticks on
            signal_self(signal.SIGTERM)

    monkeypatch.setattr(lease, "hold", offline)
    watcher = watch.Watcher("", {}, tick, interval=0.05, leased=True)
    stuck = threading.Timer(20, signal_self, (signal.SIGTERM,))  # a watcher that skips its ticks
    assert run_leased(lab, monkeypatch, watcher, stuck) == 0
    assert ticks[-1] > 2
    said = capsys.readouterr().err.splitlines()
    assert len(said) == 1, said
    assert said[0].startswith("steward watch leased: ticks on the lease it last read: git ls-remote ")
    assert "failed" in said[0]


@pytest.mark.parametrize("held", [False, True], ids=["skipped", "failed"])
def test_a_leased_watcher_that_hastens_rests_its_interval_after_a_tick_it_skipped_or_that_failed(
    lab, monkeypatch, capsys, held
):
    # A watcher may start its next tick at once after one that left what waits in its stead (`hastens`, the
    # inbox's holder of its Run, #634), but not after a tick it skipped, as the lease is not held here, nor
    # after one that failed: each would read the lease from origin again at once, and fail again, without end.
    hold(lab.origin, host(lab.root) if held else OTHER)
    reads, ticks, read = [], [], lease.hold

    def counted(*args):
        reads.append(None)
        return read(*args)

    def tick(*_):
        ticks.append(None)
        raise ValueError("it fails")

    def stop():
        deadline = time.monotonic() + 20
        while not reads and time.monotonic() < deadline:
            time.sleep(0.02)
        time.sleep(0.5)  # many reads' time, back to back
        signal_self(signal.SIGTERM)

    monkeypatch.setattr(lease, "hold", counted)
    hastens = watch.Watcher("", {}, tick, interval=60, leased=True, hastens=lambda owned: True)
    assert run_leased(lab, monkeypatch, hastens, threading.Timer(0, stop)) == 0
    assert (len(reads), len(ticks)) == (1, int(held)), capsys.readouterr().err


def test_a_leased_watcher_whose_interval_outlasts_held_ticks_on_the_read_begun_with_the_tick_it_skipped(
    lab, monkeypatch
):
    # `--interval` may be longer than `HELD`. As each tick acts on the last answer (#663), the read begun with
    # a tick was an interval old by the next, so every tick after the first was skipped, however each read
    # went. A tick skipped beside a read in flight is tried again once that read has answered, and nothing it
    # started is unheld meanwhile: the check runner's runs would else never be judged.
    ticks, unheld = [], []

    def tick(*_):
        ticks.append(None)
        if len(ticks) == 2:
            signal_self(signal.SIGTERM)

    def read(*_):  # `_holds`: each read finds the lease here, after a while, as one from origin does
        asked = time.monotonic()
        time.sleep(0.05)
        return asked

    monkeypatch.setattr(watchcmd, "HELD", 0.2)
    monkeypatch.setattr(watchcmd, "_holds", read)
    watcher = watch.Watcher("", {}, tick, interval=0.3, leased=True, unheld=unheld.append)
    stuck = threading.Timer(5, signal_self, (signal.SIGTERM,))  # a watcher that skips its ticks
    assert run_leased(lab, monkeypatch, watcher, stuck) == 0
    assert (len(ticks), unheld) == (2, [])


def test_a_leased_watcher_that_never_found_the_lease_here_rests_its_interval_between_skipped_ticks(
    lab, monkeypatch
):
    # A root arms its watchers before it takes the lease (#540), so on a host that does not hold it each one
    # skips its ticks with no read in flight until its next read is due. It rests its interval after each,
    # as it waits for no read: spinning, it would load a host the owner runs other projects on (#663).
    loops = []
    monkeypatch.setattr(watchcmd, "_holds", lambda *_: None)
    watcher = watch.Watcher("", {}, lambda *_: None, interval=0.3, leased=True, unheld=loops.append)
    monkeypatch.setitem(watch.WATCHERS, "leased", watcher)
    stop = threading.Timer(1, signal_self, (signal.SIGTERM,))
    assert run_armed(lab.root, monkeypatch, "leased", None, stop, every=10) == 0  # no read due meanwhile
    assert 1 <= len(loops) < 10  # a rest of 0.3 s each makes 4; one that spins makes thousands


def test_a_leased_watcher_trusts_the_last_read_that_found_the_lease_here_for_held_after_it(
    lab, monkeypatch, capsys
):
    # One that lost the lease unseen while its reads fail (a steal, its own release) must not poll beside the
    # holder's for longer than `HELD` after the last read that found the lease here (#548, DESIGN §6.2), and
    # each such read renews it, so one that holds it ticks on through a stall however long it has run. The
    # watcher's clock moves only as each read takes `took`, so the row is the same on any host. A read a stop
    # cuts short found nothing, so the holder's runs it judges at its end are not unheld (#663).
    hold(lab.origin, host(lab.root))
    clock, read = {"now": 0.0, "took": 0.0}, lease.hold

    def timed(*args):
        try:
            if clock.pop("stop", False):
                raise process.Cancelled  # what each git call raises once a stop came (`process.cancel`)
            return read(*args)
        finally:
            clock["now"] += clock["took"]

    monkeypatch.setattr(lease, "hold", timed)
    monkeypatch.setattr(watchcmd, "time", types.SimpleNamespace(monotonic=lambda: clock["now"]))
    said: list[str] = []

    def holds(at, took, since):
        clock.update(now=at, took=took)
        return watchcmd._holds(lab.root, "leased", dict(os.environ), said, False, since)

    held = watchcmd.HELD
    assert holds(0, 1, None) == 0
    assert holds(held + 1, 1, 0) == held + 1  # a held read renews the trust
    clock["stop"] = True
    assert holds(held + 2, 1, held + 1) == held + 1  # a stop cut it short: still held
    lab.origin.rename(lab.tmp / "away")  # offline from here on: every read fails
    assert holds(2 * held - 1, 1, held + 1) == held + 1  # within it: ticks on
    assert holds(2 * held, 0.5, held + 1) == held + 1
    assert holds(2 * held + 0.5, 1, held + 1) is None  # begun within it, ended past it: skips
    assert holds(2 * held + 2, 1, None) is None
    lines = capsys.readouterr().err.splitlines()
    assert [line.split(": git ls-remote ")[0] for line in lines] == [
        "steward watch leased: ticks on the lease it last read",
        "steward watch leased: skipped a tick",
    ], lines


@pytest.mark.parametrize("every", [watch.INTERVAL, 0.6 * watchcmd.HELD, 2 * watchcmd.HELD])
def test_a_watcher_s_lease_reads_keep_their_invariants_over_random_sequences_of_answers(monkeypatch, every):
    # Each gate round of #663 found one more sequence of lease reads that broke `_Lease`'s timing. Over fixed
    # random sequences of answers (found here, found elsewhere, failed, hung, no thread to be had) and tick
    # times, with a fake clock and threads that answer once it reaches their end, each tick checks:
    # (a) while the last answer that found the lease here stands, a read is in flight, or begun, once it
    # lapses `HELD` after the read that gave it; (b) the answer is that one while it is within `HELD`, else
    # None, so a holder's tick runs and is never unheld while a read found the lease here within `HELD` and
    # none since found it elsewhere; and it is pending exactly while a read in flight may still renew it, so
    # a lease known lost is unheld at once; (c) no busy loop: a skipped tick waits on pending only while a
    # read is in flight, and reads begin at most twice per `HELD` or interval, whichever is shorter.
    held, now, answering = watchcmd.HELD, [0.0], []
    monkeypatch.setattr(watchcmd, "time", types.SimpleNamespace(monotonic=lambda: now[0]))

    class Thread:  # a read that starts at once, or finds no thread to be had, and answers at its end
        def __init__(self, target, name):
            self.target, self.alive = target, False

        def start(self):
            self.outcome = rng.choice(["here", "elsewhere", "failed", "nothread"])
            if self.outcome == "nothread":
                raise RuntimeError("can't start new thread")
            hung = rng.random() < 0.15
            self.began, self.alive = now[0], True
            self.end = now[0] + (rng.uniform(held / 2, 2 * held) if hung else rng.uniform(0.1, 30))
            begun.append(self)

        def is_alive(self):
            return self.alive

    monkeypatch.setattr(watchcmd, "threading", types.SimpleNamespace(Thread=Thread))

    def read(since):  # `_holds`, by the answer drawn for this read
        outcome, began = answering[0]
        if outcome == "here":
            return began
        if outcome == "failed":
            return since if since is not None and now[0] < since + held else None
        return None

    def answer(thread):  # and what the answers say: when the read that last found the lease here began
        nonlocal found
        now[0], answering[:] = thread.end, [(thread.outcome, thread.began)]
        thread.target()
        thread.alive = False
        if thread.outcome == "here":
            found = thread.began
        elif thread.outcome == "elsewhere" or (found is not None and now[0] >= found + held):
            found = None

    def where():
        return f"seed {seed}, at {now[0]}, found {found}, reads {[(r.began, r.outcome) for r in begun[-5:]]}"

    for seed in range(30):
        rng, begun, now[0] = random.Random(seed), [], 0.0
        answering[:] = [(rng.choice(["here", "elsewhere"]), 0.0)]
        leased = watchcmd._Lease(read, None, every)
        found = 0.0 if answering[0][0] == "here" else None
        for _ in range(300):
            reading = leased.reading()
            tick = now[0] + rng.choice([rng.uniform(0, every / 4), every, held / 3])
            if reading and rng.random() < 0.3:
                tick = leased.thread.end  # a skipped tick, resting until the read in flight answers
            if reading and leased.thread.end <= tick:
                answer(leased.thread)
            now[0] = tick
            since, pending = leased.renewed()
            lapsed = found is not None and now[0] >= found + held
            assert not lapsed or leased.reading() or leased.asked == now[0], f"(a) no read begun: {where()}"
            assert since == (None if found is None or lapsed else found), f"(b) answer {since}: {where()}"
            assert pending == (leased.reading() and found is not None), f"(b) pending {pending}: {where()}"
            assert leased.thread is None or leased.thread in begun, where()  # only one that started is joined
            if len(begun) >= 3:
                assert begun[-1].began - begun[-3].began >= min(every, held), f"(c) reads: {where()}"


def test_a_signal_that_lands_while_the_lease_read_starts_a_git_acts_on_the_main_thread(monkeypatch):
    # The lease read starts its gits on a thread of its own (#663). A stop or hangup that lands then must act
    # where `leave` alone can act, on the main thread: held for the read's thread, it raised there, and the
    # read took it for a failed read, so the watcher ran on.
    handled, raised = threading.Event(), []

    @contextlib.contextmanager
    def landing():  # the signal lands while the git's leader starts
        signal_self(signal.SIGINT)
        handled.wait(TIMEOUT)
        yield

    def read():
        try:
            with process.group(["true"], starting=landing):
                pass
        except BaseException as error:
            raised.append(error)

    monkeypatch.setattr(process, "_running", set())
    handler = signal.signal(signal.SIGINT, process.leave)
    reader = threading.Thread(target=read)
    try:
        with pytest.raises(KeyboardInterrupt):  # what `leave` makes of a SIGINT, at once
            reader.start()
            handled.wait(10)
    finally:
        handled.set()
        reader.join()
        signal.signal(signal.SIGINT, handler)
    assert not raised


@pytest.mark.parametrize("kind", ["blob", "tree", "tag"])
def test_a_lease_ref_at_anything_but_a_commit_refuses_as_no_lease_commit(lab, kind):
    made = hold(lab.origin, OTHER)  # a lease commit, which only the annotated tag points to
    (lab.tmp / "blob").write_text("host: other-0000\n")
    git("tag", "-a", "-m", "lease", "lease-tag", made, cwd=lab.origin)
    target = git(
        *{
            "blob": ("hash-object", "-w", lab.tmp / "blob"),
            "tree": ("write-tree",),
            "tag": ("rev-parse", "lease-tag"),
        }[kind],
        cwd=lab.origin,
    )
    git("update-ref", lease.REF, target, cwd=lab.origin)
    shown = steward("lease", "show", cwd=lab.root)
    unlike = f"LEASE: origin's {lease.REF} is at {target}, which is no lease commit steward wrote"
    assert (shown.returncode, shown.stderr) == (1, f"steward lease show: {unlike}\n")


@pytest.mark.parametrize("state", ["missing", "elsewhere", "here", "released", "bad host id", "no arbiter"])
def test_doctor_says_whether_this_host_holds_the_lease(lab, state, monkeypatch):
    if state == "elsewhere":
        hold(lab.origin, OTHER)
    if state in ("here", "bad host id"):
        hold(lab.origin, host(lab.root))
    if state == "released":
        hold(lab.origin, host(lab.root), released_at="2026-01-02T00:00:00.000Z")
    if state == "bad host id":
        (lab.root / "local" / "host-id").write_text("Bad Id\n")
    if state == "no arbiter":
        (lab.root / "project.toml").write_text(lab.skeleton)
    monkeypatch.chdir(lab.root)
    report = doctor.diagnose(None, dict(os.environ), lab.root)
    ((status, detail),) = [
        (check["status"], check["detail"]) for check in report["checks"] if check["name"] == "lease"
    ]
    expected = {
        "missing": ("FAIL", re.escape(f"LEASE: no machine holds it, as origin has no {lease.REF}: ") + ".*"),
        "elsewhere": ("FAIL", f"LEASE: held by {OTHER} since {SINCE} \\(epoch 1\\)"),
        "here": ("OK", f"held by {host(lab.root)} since {SINCE} \\(epoch 1\\), here"),
        "released": ("FAIL", f"LEASE: released by {host(lab.root)} at {SINCE} \\(epoch 1\\): .*"),
        "bad host id": ("WARN", "steward cannot read the lease: .*local/host-id: not a host id: 'Bad Id'"),
        "no arbiter": ("WARN", "no lease arbiter: no ops or primary repo, so no lease check refuses"),
    }[state]
    assert status == expected[0] and re.fullmatch(expected[1], detail), detail


@pytest.mark.parametrize(
    ("roles", "arbiter"), [(("primary", "ops"), "b"), (("reference", "primary"), "b"), (("reference",), None)]
)
def test_the_arbiter_is_the_ops_repo_else_the_primary_one(tmp_path, roles, arbiter):
    repos = "".join(
        f'[[repos]]\nname = "{name}"\nslug = "o/{name}"\nrole = "{role}"\n'
        for name, role in zip("ab", roles, strict=False)
    )
    (tmp_path / "project.toml").write_text(repos)
    found = lease.arbiter(config.load(tmp_path))
    assert (found and found.name) == arbiter


LANE = "lane_fenced"
SUBJECT = f"lane:{LANE}"


def at(second):
    return {**os.environ, "STEWARD_CLOCK": f"2026-11-01T00:00:{second:02d}Z"}


def read(root, query):
    connection = cache.refresh(root)
    try:
        return query(connection)
    finally:
        connection.close()


def met(root):
    expect.tick(root, at(9))
    return read(root, lambda connection: connection.execute("SELECT state FROM expectations").fetchone()[0])


def marked_in_the_viewer_log(root):
    viewer = Viewer(root, os.environ, 0)
    threading.Thread(target=viewer.serve_forever, args=(0.05,), daemon=True).start()
    connection = http.client.HTTPConnection(*viewer.server_address, timeout=10)
    try:
        connection.request("GET", "/log")
        return "pin.added (fenced)" in connection.getresponse().read().decode()
    finally:
        connection.close()
        viewer.shutdown()
        viewer.server_close()


def marked_in_lane_show(root):
    """Whether `lane show` marks the fenced event in its text, and each event's `fenced` in its `--json`."""
    text = steward("lane", "show", LANE, cwd=root).stdout
    shown = json.loads(steward("lane", "show", LANE, "--json", cwd=root).stdout)["events"]
    return "  lane.done (fenced)  " in text, [(event["kind"], event["fenced"]) for event in shown]


# Each reader of current state: what the lab's host logs before the fenced event and after it, the fenced
# event (its kind, actor and data), and what the reader gives with the fenced event left out.
FENCED_READERS = {
    "inbox entries": (
        [],
        ("lane.done", "root", {"outcome": "succeeded"}),
        [],
        lambda root: read(root, inbox._entries),
        [],
    ),
    "expectations met": (
        [("expect.added", {"id": "exp_1", "lane": LANE, "what": "done", "due_at": "2026-11-02T00:00:00Z"})],
        ("lane.done", "root", {"outcome": "succeeded"}),
        [],
        met,
        "open",
    ),
    "failing checks": (
        [],
        ("check.alert", "monitor:checks", {"text": "down"}),
        [],
        lambda root: read(root, checks.outstanding),
        {},
    ),
    "pr history": (
        [],
        ("github.head", "monitor:github", {"repo": "kulmin/app", "pr": 7, "head": "a" * 40}),
        [],
        lambda root: read(root, githubwatch._history),
        {},
    ),
    "lane exited": (
        [("lane.started", {"lane": LANE, "kind": "author", "backend": "plain", "branch": "x"})],
        ("lane.ask", "root", {"question": "go on?"}),
        [("lane.exited", {"code": 1})],
        lambda root: read(
            root, lambda connection: connection.execute("SELECT status FROM lanes").fetchone()[0]
        ),
        "exited",
    ),
    "events query": (
        [],
        ("pin.added", "root", {"text": "stale"}),
        [],
        lambda root: read(root, lambda connection: [row["kind"] for row in cache.query(connection)]),
        ["lease.taken"],
    ),
    "viewer log": ([], ("pin.added", "root", {"text": "stale"}), [], marked_in_the_viewer_log, True),
    "lane show": (
        [("lane.started", {"lane": LANE, "kind": "author", "backend": "plain", "branch": "x"})],
        ("lane.done", "root", {"outcome": "succeeded"}),
        [],
        marked_in_lane_show,
        (True, [("lane.started", False), ("lane.done", True)]),
    ),
}


@pytest.mark.parametrize("reader", FENCED_READERS)
def test_no_reader_of_current_state_applies_a_fenced_event_and_the_log_views_mark_it(project, reader):
    before, (kind, actor, data), after, reads, unfenced = FENCED_READERS[reader]
    taken = {"host": host(project), "epoch": 2, "reason": "lab", "taken_at": T0, "released_at": None}
    events.append(project, "lease.taken", actor="root", subject="lease:2", data=taken, environ=at(1), epoch=2)

    def logged(entries, second):
        for logged_kind, logged_data in entries:
            events.append(
                project, logged_kind, actor="root", subject=SUBJECT, data=logged_data, environ=at(second)
            )

    logged(before, 2)
    with on_host(project, OTHER):  # it had not seen epoch 2
        events.append(project, kind, actor=actor, subject=SUBJECT, data=data, environ=at(3), epoch=1)
    logged(after, 4)
    assert reads(project) == unfenced
    marked = read(
        project, lambda connection: [row["fenced"] for row in cache.query(connection, kind=kind, fenced=True)]
    )
    assert marked == [1]


# The runs of the alarm, of four 5 minutes apart, that notify in each state
ALARMS = {
    "beating": (),
    # Each run's lease read takes 20 seconds, and the watchers beat during it
    "slow reads": (),
    "stopped": (2, 3),
    # The second run's lease read takes 90 seconds, which moves neither clock's lead
    "stopped, one slow read": (2, 3),
    "stopped on darwin": (2, 3),
    "unacknowledged": (2, 3),
    # A Claude root's inbox watcher delivers each entry at once: a usage limit's state. Its inbox watcher was
    # re-armed after the first run, which leaves the others' start
    "delivered": (2, 3),
    "acknowledged": (),
    # The entry waited over DOWN at the first run, as across a suspend, and is acknowledged after the second
    "acknowledged late": (),
    # Restarted after the first run, which found it stopped; an entry logged before then waits over DOWN from
    # its log time at the last
    "recovered": (),
    # Stopped through two runs with an entry delivered before the stop and one logged meanwhile, then
    # restarted, its backlog not acknowledged yet
    "restarted": (),
    # The host slept 2 minutes between the first two runs; the entry is acknowledged after the third
    "slept": (),
    # Stopped, the clock set back 30 minutes between the first two runs, which leaves its last beat ahead
    "set back": (3,),
    # The lease is elsewhere at the second run and here again after it; the entry is acknowledged after the
    # third
    "returned": (),
    "elsewhere": (),
    "offline": (2, 3),  # origin cannot be read: the log's lease is this host's
    "offline, elsewhere": (),
}


@pytest.mark.parametrize("state", ALARMS)
def test_the_alarm_notifies_the_desktop_where_this_host_leases_a_project_whose_coordinator_looks_down(
    lab, state, monkeypatch, capsys
):
    # #545: a usage limit leaves the root's process, so its watchers, beating; only its inbox shows it idle.
    # Every limit counts from when a live root could first act: only runs that have found a root down in a
    # row across DOWN, awake and on an unset clock, notify, and an entry waits from its watchers' start
    here = host(lab.root)
    holder = OTHER if "elsewhere" in state else here
    hold(lab.origin, holder)
    taken = {"host": holder, "epoch": 1, "reason": "lab", "taken_at": T0, "released_at": None}
    events.append(
        lab.root,
        "lease.taken",
        actor="root",
        subject="lease:1",
        data=taken,
        environ=dict(os.environ),
        epoch=1,
    )
    if "offline" in state:
        lab.origin.rename(lab.tmp / "away")
    first = clock.now(os.environ) + datetime.timedelta(seconds=alarmcheck.DOWN + 60)
    minutes = {"set back": (0, -25, -20, -15)}.get(state, (0, 5, 10, 15))  # each run's wall clock
    runs = [first + datetime.timedelta(minutes=each) for each in minutes]
    awake = {"slept": (0, 3, 8, 13)}.get(state, (0, 5, 10, 15))  # each run's monotonic clock, in minutes
    reads = {"slow reads": (20, 20, 20, 20), "stopped, one slow read": (0, 90, 0, 0)}.get(state, (0,) * 4)
    real, base = time.monotonic, time.monotonic()
    inboxed = state in ("unacknowledged", "delivered", "acknowledged", "acknowledged late")
    inboxed = inboxed or state in ("restarted", "slept", "returned")
    # From which run, at what start, the watchers beat: a run before it finds the beat it left DOWN before
    started = {"recovered": (1, runs[0] + datetime.timedelta(minutes=1))}
    started["restarted"] = (2, runs[1] + datetime.timedelta(minutes=1))
    beats, start = started.get(
        state, (0 if inboxed or state in ("beating", "slow reads") else 4, first - datetime.timedelta(1))
    )

    def beat(name: str, at: datetime.datetime, since: datetime.datetime) -> None:
        cache.monitors_dir(lab.root).mkdir(parents=True, exist_ok=True)
        monitor = {"host": here, "pid": 1, "started_at": clock.iso(since), "last_beat": clock.iso(at)}
        (cache.monitors_dir(lab.root) / f"{name}.json").write_text(json.dumps(monitor))

    def acknowledge() -> None:
        (delivery,) = [
            row["subject"].removeprefix("delivery:")
            for row in read(lab.root, lambda connection: cache.query(connection, kind="inbox.delivery"))
        ]
        events.append(
            lab.root, "inbox.acked", actor="root", data={"deliveries": [delivery]}, environ=dict(os.environ)
        )

    stale = first - datetime.timedelta(seconds=alarmcheck.DOWN + 60)
    beat("lanes", stale, stale)
    if inboxed:  # logged now, so DOWN and a minute before the first run
        entry = events.append(
            lab.root, "inbox.message", actor="monitor:inbox", data={}, environ=dict(os.environ)
        )
    if inboxed and state != "unacknowledged":
        inbox.deliver(lab.root, os.environ, actor="root", pull=False)
    if state == "acknowledged":
        acknowledge()
    register(lab.tmp / "gone", os.environ)
    notified = lab.tmp / "notified"
    for name in ("notify-send", "osascript"):
        write_script(lab.bin / name, f'printf "%s\\0" "$(basename "$0")" "$@" >> "{notified}"')
    darwin = state.endswith("darwin")
    monkeypatch.setattr(sys, "platform", "darwin" if darwin else "linux")
    why = "no watcher has beaten for 10m"
    if inboxed:
        since = log.local(entry["ts"], zoneinfo.ZoneInfo(config.load(lab.root).timezone))
        why = f"an inbox entry has waited unacknowledged since {since}"
    body = f"{lab.root}: {why}; look at its terminal, or start it again there with `steward root`"
    elapsed, held = [0.0], lease.hold

    def hold_slowly(root: pathlib.Path, environ: dict[str, str], **options) -> lease.Lease | None:
        """Both clocks run on through each run's lease read, and beating watchers beat during it."""
        if root == lab.root:
            elapsed[0] += reads[index]
            environ["STEWARD_CLOCK"] = clock.iso(run + datetime.timedelta(seconds=reads[index]))
            if index >= beats:
                beat("lanes", clock.now(environ), start)
        return held(root, environ, **options)

    monkeypatch.setattr(lease, "hold", hold_slowly)
    monkeypatch.setattr(time, "monotonic", lambda: real() - base + elapsed[0])
    for index, run in enumerate(runs):
        if index >= beats:
            beat("lanes", run, start)
        if state == "delivered" and index:
            beat("inbox", run, first + datetime.timedelta(minutes=1))
        monkeypatch.setenv("STEWARD_CLOCK", clock.iso(run))
        elapsed[0] = awake[index] * 60
        assert alarmcheck.run(argparse.Namespace(project=None)) == 0
        out, err = capsys.readouterr()
        assert err.startswith(f"steward alarm: {lab.tmp / 'gone'}: ")  # a root moved away, named and passed
        assert out == (f"DOWN {body}\n" if index in ALARMS[state] else "")
        if (state, index) in (("acknowledged late", 1), ("slept", 2), ("returned", 2)):
            acknowledge()
        if state == "returned" and index < 2:
            hold(lab.origin, OTHER if index == 0 else here)
        if state in ("recovered", "restarted") and index == 0:  # logged before the restart
            monkeypatch.setenv("STEWARD_CLOCK", clock.iso(run + datetime.timedelta(seconds=1)))
            events.append(lab.root, "inbox.message", actor="monitor:inbox", data={}, environ=dict(os.environ))
    notify = list(alarm.NOTIFY) if darwin else ["notify-send", "--app-name=steward"]
    title = f"steward: {lab.root.name}'s coordinator looks down"
    calls = notified.read_text().split("\0")[:-1] if notified.exists() else []
    assert calls == [*notify, title, body] * len(ALARMS[state])
    if state == "stopped":  # #594: a notification that cannot show fails the timer's run
        write_script(lab.bin / "notify-send", "echo 'no service' >&2; exit 1")
        assert alarmcheck.run(argparse.Namespace(project=None)) == 1
        assert "steward alarm: notify-send: no service; it shows only in" in capsys.readouterr().err
