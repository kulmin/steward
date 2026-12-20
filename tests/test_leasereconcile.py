"""A change of this host's that landed on origin but was never logged, logged once by the next read
(`lease.current`), at its own clock, and the epoch this host's later events carry; a size split of
`test_lease.py`."""

import argparse
import json
import os
import shutil

import leasefixtures
import pytest
from helpers import steward
from lanefixtures import git
from leasefixtures import OTHER, T0, at, commit, crashed, host, logged_leases, machine, read, sync

from steward import cache, eventread, gitrun, lease, leasecmd, owngit
from steward.clock import Hlc

# The fixture of the lease's tests
lab = leasefixtures.lab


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
            assert (
                leasecmd.run(argparse.Namespace(action="take", steal=steal, reason="dead", project=None)) == 0
            )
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
            assert leasecmd.run(action) == (0 if seen == "won stacked" else 1)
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
