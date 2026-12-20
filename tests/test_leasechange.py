"""`steward lease take|release` against a local bare origin (`lanefixtures`), never GitHub: the ref's
compare-and-swap, a steal, and each change's event, logged once whether its push errs or a read logs it
first (`leasechange`)."""

import argparse
import json
import os
import re
import subprocess

import leasefixtures
import pytest
from helpers import CHECKOUT, steward
from lanefixtures import git, hold
from leasefixtures import OTHER, SINCE, commit, host, logged_leases, machine, sync
from systemfixtures import limited, write_script

from steward import gitrun, lease, leasecmd, owngit

# The fixture of the lease's tests
lab = leasefixtures.lab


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
    done = limited("call", "steward.park.vouching", "lease", "take", cwd=lab.root)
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
    assert leasecmd.run(action) == 0, capsys.readouterr().err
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
    assert leasecmd.run(action) == 0, capsys.readouterr().err
    assert re.fullmatch(f"held by {host(lab.root)} since {SINCE} \\(epoch 1\\), here\n", *shown)
    assert logged_leases(lab.root) == [("lease.taken", host(lab.root), 1)]
