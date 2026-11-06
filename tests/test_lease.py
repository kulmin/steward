"""`steward lease show|take|release` against a local bare origin (`lanefixtures`), never GitHub: the ref's
compare-and-swap, the events and the `lease` table they project, fencing, and the holder-only checks."""

import json
import os
import re
import shutil
import subprocess

import pytest
from helpers import CHECKOUT, steward, write_script
from lanefixtures import build, git, hold

from steward import config, doctor, lease
from steward.project import register

OTHER = "other-0000"
SINCE = r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d"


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
    assert parents == first and body[-1].startswith("released_at: ")
    release = git("rev-parse", lease.REF, cwd=lab.origin)
    again = steward("lease", "take", cwd=lab.root)
    assert re.fullmatch(f"took the lease: held by {here} since {SINCE} \\(epoch 2\\)\n", again.stdout)
    assert commit(lab.origin)[0] == release

    logged = steward("log", "--kind", "lease", "--json", cwd=lab.root).stdout.splitlines()
    kinds = [(event["kind"], event["epoch"], event["data"]["epoch"]) for event in map(json.loads, logged)]
    assert kinds == [("lease.taken", 1, 1), ("lease.released", 1, 1), ("lease.taken", 2, 2)]
    (line,) = steward("now", cwd=lab.root).stdout.split("Lease\n")[1].splitlines()[:1]
    assert re.fullmatch(f"  held by {here} since {SINCE} \\(epoch 2\\)", line)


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

    pins = steward("log", "--kind", "pin", "--json", cwd=lab.root).stdout.splitlines()
    epochs = {event["data"]["text"]: event["epoch"] for event in map(json.loads, pins)}
    assert epochs == {"before": 1, "stale": 1, "after": 2}
    shown = steward("now", cwd=lab.root).stdout
    lease_lines = shown.split("Lease\n")[1].split("Live lanes\n")[0].splitlines()
    assert re.fullmatch(f"  held by {OTHER} since {SINCE} \\(epoch 2\\)", lease_lines[0])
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
    "watch github": ("watch", "github"),
    "watch inbox": ("watch", "inbox"),
    "lease take": ("lease", "take"),
    "lease release": ("lease", "release"),
}


@pytest.mark.parametrize("command", HOLDER_ONLY)
def test_a_holder_only_command_refuses_with_the_lease_line_where_origin_says_another_holds_it(lab, command):
    assert steward("lease", "take", cwd=lab.root).returncode == 0
    hold(lab.origin, OTHER, epoch=2)  # moved on origin alone: the check reads origin, never the log
    refused = steward(*HOLDER_ONLY[command], cwd=lab.root, stdin="Do the thing.", timeout=20)
    assert refused.returncode == 1
    held = f"steward {command}: LEASE: held by {OTHER} since {SINCE} \\(epoch 2\\)\n"
    assert re.fullmatch(held, refused.stderr)
    assert steward("now", cwd=lab.root).returncode == 0  # a read-only command works everywhere


@pytest.mark.parametrize("state", ["missing", "elsewhere", "here", "no arbiter"])
def test_doctor_says_whether_this_host_holds_the_lease(lab, state, monkeypatch):
    if state == "elsewhere":
        hold(lab.origin, OTHER)
    if state == "here":
        hold(lab.origin, host(lab.root))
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
