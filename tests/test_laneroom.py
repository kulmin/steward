"""The room for one more lane on this host (`startchecks.room`, `now.memory`, `lanelive.on_host`): the
floor of available memory a start leaves free, a lane another project just started keeping its memory, the
lock of the host's starts, and which lanes are live on the host."""

import contextlib
import json
import os
import signal
import sys
from pathlib import Path

import plainfixtures
import pytest
from lanefixtures import CHOSEN
from rootfixtures import limit_lanes
from startfixtures import DEFAULT, ONE_STARTED
from systemfixtures import set_memory, write_script

from steward import cache, cli, lanelive, lanelock, lanerecord, lanes, locks, now, plain, process
from steward.project import register, registry_path

# The fixtures of the plain lane tests
lab = plainfixtures.lab


# macOS's vm_stat: 900000 pages free, inactive and speculative, of 16 KiB, are 14062 MiB available
VM_STAT = """Mach Virtual Memory Statistics: (page size of 16384 bytes)
Pages free:                              100000.
Pages active:                            500000.
Pages inactive:                          700000.
Pages speculative:                       100000.
Pages throttled:                              0.
Pages wired down:                        200000."""


@pytest.mark.parametrize(
    ("platform", "floor", "total", "available", "refused"),
    [
        ("linux", None, 16384, 4096, None),
        ("linux", None, 32768, 6143, DEFAULT.format(6144, 4096, 32768)),
        ("linux", None, 65536, 10239, DEFAULT.format(10240, 8192, 65536)),
        ("linux", 1000, 65536, 3048, None),
        (
            "linux",
            15000,
            32768,
            10000,
            "a lane starts with 17048 MiB of memory available: a floor of 15000 MiB ([lanes] "
            "min_available_mb), 2048 for the lane",
        ),
        ("linux", None, None, None, None),
        ("darwin", None, 131072, 14062, DEFAULT.format(18432, 16384, 131072)),
    ],
    ids=["16-GB", "32-GB", "64-GB", "own-lower", "own-higher", "unreadable", "macos"],
)
def test_lane_start_leaves_the_floor_of_available_memory_free_once_its_lane_has_grown(
    lab, monkeypatch, capsys, platform, floor, total, available, refused
):
    # With no `[lanes]` set, a start leaves an eighth of the host's own memory free, so a 16 GB host runs a
    # lane too, and a project's own floor wins, lower or higher (#595). It is held against what the host
    # counts as available, never as free, which leaves out the cache the kernel gives back (#543): Linux's
    # MemAvailable, or on macOS, which has no /proc, vm_stat's pages free, inactive and speculative; a host
    # whose memory cannot be read refuses every start. It needs no cache, so a start reads none. The memory
    # and the platform are faked, never the host's.
    meminfo = Path(os.environ["STEWARD_MEMINFO"])
    if available is None:
        meminfo.unlink()
    elif platform == "linux":
        set_memory(available, total)
    else:
        monkeypatch.delenv("STEWARD_MEMINFO")
        monkeypatch.setattr(now, "VM_STAT", str(write_script(lab.tmp / "vm", f"cat <<'EOF'\n{VM_STAT}\nEOF")))
    if floor:
        limit_lanes(lab.root, min_available_mb=floor)
    monkeypatch.chdir(lab.root)
    (lab.tmp / "spec.md").write_text("Do the thing.")

    def unread(root, **_):
        raise AssertionError("lane start read the cache")

    with monkeypatch.context() as start:  # only for the start, never the lab's own steps
        start.setattr(sys, "platform", platform)
        start.setattr(cache, "refresh", unread)
        if platform == "darwin":
            pages = {"SC_PHYS_PAGES": total * 2**20 // 2**14, "SC_PAGE_SIZE": 2**14}
            start.setattr(os, "sysconf", pages.__getitem__)
        code = cli.main(["lane", "start", *CHOSEN, "--kind", "author", "--spec", str(lab.tmp / "spec.md")])
    said = capsys.readouterr().err
    if refused:
        refused = f"the host has {available} MiB of memory available, and {refused}"
    elif available is None:
        refused = (
            f"the host's memory cannot be read ({meminfo}: No such file or directory), so the floor lane "
        )
        refused += "starts leave free cannot be checked"
    assert (code, said) == ((1, f"steward lane start: {refused}\n") if refused else (0, ""))
    assert bool(lanerecord.records(lab.root)) == (refused is None)


def test_a_lane_another_project_just_started_keeps_its_memory_until_it_ends_or_is_no_longer_young(lab):
    # One on the host that has just started counts for what it will need, which no reading shows yet, so a
    # start of another project does not pass on the same free memory (#595). It keeps none once its start was
    # killed, nor, however long it lives on, as one its coordinator left behind, past half an hour.
    set_memory(5000, total=16384)  # for one lane
    register(other := lab.tmp / "other", os.environ)
    (other / "local").mkdir(parents=True)
    clock_then = {"STEWARD_CLOCK": "2026-01-01T00:00:00Z"}
    old, young = lanes.new_id(clock_then), lanes.new_id(os.environ)
    for lane in (old, young):
        lanerecord.write_record(other, lane, {"backend": "plain", "kind": "author"})
    with lanelock.locked(other, old):  # as each one's start holds it
        with lanelock.locked(other, young):
            refused = lab.start("--kind", "author")
        said = f"steward lane start: the host has 5000 MiB of memory available, and {ONE_STARTED}\n"
        assert (refused.returncode, refused.stderr) == (1, said)
        lab.started("--kind", "author")


def test_a_start_refuses_once_another_held_the_lock_of_the_hosts_starts_too_long(lab, monkeypatch, capsys):
    # One paused or stuck in its count holds up the starts of every project on the host: each refuses in a
    # bounded time, in one line that names the process to end where the system tells which it is (#595).
    monkeypatch.setattr(lanelock, "LOCK_WAIT", 0.1)
    monkeypatch.chdir(lab.root)
    (lab.tmp / "spec.md").write_text("Do the thing.")
    with locks.flocked(os.open(registry_path(os.environ).parent, os.O_RDONLY)):
        code = cli.main(["lane", "start", *CHOSEN, "--kind", "author", "--spec", str(lab.tmp / "spec.md")])
    said = "steward lane start: another `steward lane start` still holds the lock of this host's lane starts "
    said += "after 0.1 s, so this one starts no lane: try again later"
    if sys.platform.startswith("linux"):
        said += f", or end process {os.getpid()}, which holds it, if it is stuck. Its command: "
    err = capsys.readouterr().err
    assert code == 1 and err.startswith(said) and err.count("\n") == 1, err
    assert lanerecord.records(lab.root) == {}


def test_each_project_on_the_host_counts_once_and_the_callers_own_always(tmp_path):
    # An earlier steward registered one root under several names, and the caller's own may not be registered,
    # as after a move, or the registry not be read: no lane counts twice, nor does one of the caller's go
    # uncounted, which would let its starts pass on the same memory (#595).
    own, other, link = (tmp_path / name for name in ("own", "other", "link"))
    for root in (own, other):
        (root / "local").mkdir(parents=True)
        lanerecord.write_record(root, "lane_a", {"backend": "plain", "kind": "author"})
    link.symlink_to(other)
    registry = registry_path(os.environ)
    registry.parent.mkdir(parents=True, exist_ok=True)
    registry.write_text("".join(f"[[projects]]\nroot = {json.dumps(str(root))}\n" for root in (other, link)))
    with lanelock.locked(own, "lane_a"), lanelock.locked(other, "lane_a"):  # as each one's start holds it
        assert lanelive.on_host(own, os.environ) == ([(own, "lane_a"), (other, "lane_a")], {}, None)
        registry.write_text("[[projects]\n")
        live, _, unread = lanelive.on_host(own, os.environ)
    assert live == [(own, "lane_a")] and str(registry) in unread


def test_a_lane_that_launches_its_agent_while_another_start_counts_is_live(tmp_path, monkeypatch):
    # Its start lets go of its lock only once its agent runs, here after the count listed the processes: a
    # count that read the lock last would find neither, and pass on the memory the lane will take (#595).
    (tmp_path / "local").mkdir()
    lanerecord.write_record(
        tmp_path, "lane_a", {"backend": "plain", "kind": "author", "worktree": str(tmp_path)}
    )
    with contextlib.ExitStack() as start:
        start.enter_context(lanelock.locked(tmp_path, "lane_a"))
        monkeypatch.setattr(process, "inside", lambda tree: start.close() or ([], []))
        assert lanelive.on_host(tmp_path, os.environ).live == [(tmp_path, "lane_a")]


def test_a_lane_is_live_on_the_host_from_its_record_until_nothing_runs_it(lab, monkeypatch, capsys):
    # What every project on the host reads of the others' lanes (#595): a lane that starts holds its
    # lock from before its record, so it counts while its checkout runs no process yet, and nothing it leaves
    # running keeps that lock, so one whose agent was killed, which the log shows running for good, does not.
    lab.set_behaviour("exec sleep 60")
    monkeypatch.chdir(lab.root)
    write, add, seen = lanerecord.write_record, plain.add_worktree, []

    def write_record(root, lane, record):
        write(root, lane, record)
        seen.append(lanelive.on_host(lab.root, os.environ).live)

    def add_worktree(*args):
        seen.append(lanelive.on_host(lab.root, os.environ).live)
        add(*args)

    monkeypatch.setattr(lanerecord, "write_record", write_record)
    monkeypatch.setattr(plain, "add_worktree", add_worktree)
    (lab.tmp / "spec.md").write_text("Do the thing.")
    assert cli.main(["lane", "start", *CHOSEN, "--kind", "author", "--spec", str(lab.tmp / "spec.md")]) == 0
    lane = capsys.readouterr().out.strip()
    lab.wait(lambda: lab.call(1), what="the agent", lane=lane)
    live = [(lab.root, lane)]
    assert [*seen, lanelive.on_host(lab.root, os.environ).live] == [live, live, live]
    lab.wait(lambda: not lanelock.held(lab.root, lane), what="the lane's lock, free while its agent runs")
    supervisor = lanerecord.owned(lab.root, lane)["supervisor"]
    os.killpg(supervisor["pid"], signal.SIGKILL)
    lab.wait(lambda: not process._members(supervisor["pid"]), what="the end of the lane's processes")
    assert lanelive.on_host(lab.root, os.environ).live == [] and lab.status(lane) in now.LIVE
    # What steward cannot read counts as live, and a root that moved away has no lane here
    lanerecord.record_path(lab.root, lane).write_text("{")
    register(lab.tmp / "gone", os.environ)
    assert lanelive.on_host(lab.root, os.environ).live == live
