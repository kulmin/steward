"""A lane started here for the machine that holds the lease (`hostedstart`, DESIGN §6.2): once per id, only
under that machine's lease at the epoch it names, only with the whole brief, and read there from the log."""

import hashlib
import json
import os
import shutil
import subprocess

import plainfixtures
import pytest
from helpers import CHECKOUT, TIMEOUT, steward
from lanefixtures import git, hold
from leasefixtures import OTHER, Stopped, host, machine, sync
from startfixtures import DEFAULT, ONE_STARTED
from systemfixtures import set_memory, write_script

from steward import (
    cli,
    dispatch,
    gitfetch,
    hostedstart,
    lanerecord,
    lanes,
    lease,
    plain,
    plainspawn,
    plaintmux,
)
from steward.refusals import Refused

# The fixtures of the plain lane tests: its root is the machine without the lease, but where a test says
lab = plainfixtures.lab

LANE = "lane_01MADXG6D8P6JNV29DK597HDRA"
BRIEF = "Do the thing.\nThen the other.\n"
SHA = hashlib.sha256(BRIEF.encode()).hexdigest()


def argv(root, home=OTHER, epoch=3, lane=LANE):
    hosted = (lane, home, str(epoch), SHA, hostedstart.shared(root, "author"))
    return ("lane", "start", "--kind", "author", "--spec", "-", "--hosted", *hosted)


def start(root, *args, brief=BRIEF, **named):
    return steward(*argv(root, **named), *args, cwd=root, stdin=brief)


def start_in_process(lab, monkeypatch):
    monkeypatch.chdir(lab.root)
    (lab.tmp / "brief").write_text(BRIEF)
    return cli.main([str(lab.tmp / "brief") if each == "-" else each for each in argv(lab.root)])


@pytest.fixture
def held(lab):
    """The lab with the lease held by OTHER at epoch 3."""
    hold(lab.origin, OTHER, epoch=3)
    return lab


def nothing_started(lab):
    trees = dispatch.worktrees_dir(lab.root)
    branches = git("branch", "--list", "steward/*", cwd=lab.source)
    return not (lab.events(LANE) or lanerecord.records(lab.root) or trees.exists() or branches or lab.call(1))


def test_a_hosted_lane_runs_on_the_other_machine_without_orca_and_counts_at_its_home(lab):
    # Two roots of one project and one origin. The other machine's log holds nothing of the lease's, so its
    # lane's events count at home only as the start's read of origin raised its epoch first (DESIGN §6.2).
    git("update-ref", "-d", lease.REF, cwd=lab.origin)
    lab.configure(backend="orca")  # as home's project.toml, synced there, may say
    far = machine(lab, "far-0000")
    assert steward("lease", "take", cwd=lab.root).returncode == 0
    lab.set_behaviour(
        "steward lane heartbeat --phase testing\n"
        "steward lane ask --question 'Which one?' --wait 0\n"
        "steward lane done --outcome succeeded --body 'Did it.'\n"
    )
    started = start(far, home=host(lab.root), epoch=1)
    assert (started.returncode, started.stdout, started.stderr) == (0, f"{LANE}\n", "")
    log = far / "state" / "log" / "far-0000"

    def events():
        return [json.loads(line) for day in sorted(log.glob("*.jsonl")) for line in day.open()]

    lab.wait(lambda: "lane.exited" in [event["kind"] for event in events()], "the lane's end")
    assert events()[0]["kind"] == "log.reserved" and {event["epoch"] for event in events()} == {1}
    assert BRIEF in lab.call(1)["stdin"]
    plain = steward("lane", "start", "--kind", "author", "--spec", "-", cwd=far, stdin=BRIEF)
    assert plain.returncode == 1 and "LEASE: held by" in plain.stderr
    # At home, once its log is there: each event applied, so the lane shows as one of its own
    shutil.copytree(far / "state" / "blobs", lab.root / "state" / "blobs", dirs_exist_ok=True)
    sync(far, lab.root)
    shown = steward("lane", "show", LANE, cwd=lab.root).stdout
    assert "status: done" in shown and "(fenced)" not in shown
    assert {"lane.heartbeat", "lane.ask", "lane.done"} <= set(lab.kinds(LANE))


def test_a_repeat_says_already_here_and_leaves_the_live_lane_as_it_is(held):
    # Refused as a start is, a repeat logged the live lane failed. Its home repeats whatever became of the
    # lease or the memory here since, as it asks whether the start it sent arrived.
    held.set_behaviour(f"while [ ! -e {held.tmp}/end ]; do sleep 0.05; done\n")
    assert start(held.root).returncode == 0
    held.wait(lambda: held.call(1), "the agent")
    hold(held.origin, OTHER, epoch=4)
    set_memory(100)
    before = held.events()
    again = start(held.root)
    (held.tmp / "end").touch()
    assert (again.returncode, again.stdout) == (hostedstart.HERE, f"{LANE}\n")
    assert "already here" in again.stderr
    assert held.events()[: len(before)] == before and "lane.refused" not in held.kinds(LANE)
    assert held.status(LANE) != "failed" and held.call(2) is None


def test_three_starts_of_one_id_at_once_start_one_agent(held):
    pipes = dict.fromkeys(("stdin", "stdout", "stderr"), subprocess.PIPE)
    command = [CHECKOUT / "bin" / "steward", *argv(held.root)]
    starts = [subprocess.Popen(command, cwd=held.root, text=True, **pipes) for _ in range(3)]
    for each in starts:  # each has its whole brief before any is waited for
        each.stdin.write(BRIEF)
        each.stdin.close()
        each.stdin = None
    said = [each.communicate(timeout=TIMEOUT) for each in starts]
    assert sorted(each.returncode for each in starts) == [0, hostedstart.HERE, hostedstart.HERE], said
    assert sorted("already here" in err for _, err in said) == [False, True, True]
    held.wait_kind(LANE, "lane.exited")
    kinds = held.kinds(LANE)
    assert kinds.count("lane.started") == 1 and "lane.refused" not in kinds and held.call(2) is None


@pytest.mark.parametrize(
    ("named", "brief", "said"),
    [
        ({"home": "third-0000"}, BRIEF, "and this start is for third-0000 at epoch 3"),
        ({"epoch": 2}, BRIEF, f"LEASE: held by {OTHER} since"),
        ({"epoch": 4}, BRIEF, f"and this start is for {OTHER} at epoch 4"),
        ({}, BRIEF[:14], "the brief (--spec) is not whole: the 14 bytes that came"),
        ({"lane": LANE.lower()}, BRIEF, "--hosted: <lane> is not one steward writes"),
    ],
    ids=["wrong host", "older epoch", "newer epoch", "cut brief", "no lane id"],
)
def test_a_start_its_home_may_not_make_or_whose_brief_was_cut_starts_nothing(held, named, brief, said):
    refused = start(held.root, brief=brief, **named)
    assert refused.returncode == (2 if "lane" in named else 1) and said in refused.stderr
    assert nothing_started(held)


@pytest.mark.parametrize("lags", ["project.toml", "rules/touch-it-move-it.md", "a rule not there"])
def test_a_root_that_lags_starts_nothing_until_it_has_synced(held, lags):
    command = argv(held.root)
    path = held.root / ("rules/touch-it-move-it.md" if lags == "a rule not there" else lags)
    before = path.read_text()
    path.unlink() if lags == "a rule not there" else path.write_text(f"{before}\n# older\n")
    refused = steward(*command, cwd=held.root, stdin=BRIEF)
    assert refused.returncode == 1 and "the folder has not synced here yet" in refused.stderr
    assert nothing_started(held)
    path.write_text(before)
    assert steward(*command, cwd=held.root, stdin=BRIEF).returncode == 0


@pytest.mark.parametrize("lease_is", ["released", "gone", "none of the project's"])
def test_no_hosted_lane_starts_where_no_lease_says_who_its_home_is(held, lease_is):
    said = f"LEASE: released by {OTHER}"
    if lease_is == "released":
        hold(held.origin, OTHER, epoch=3, released_at="2026-01-02T00:00:00.000Z")
    elif lease_is == "gone":
        git("update-ref", "-d", lease.REF, cwd=held.origin)
        said = "LEASE: no machine holds it, and this start is for"
    else:  # no ops or primary repo, so no lease, and a plain start there needs none
        toml = held.root / "project.toml"
        toml.write_text(toml.read_text().replace('name = "app"', 'name = "app"\nrole = "reference"', 1))
        said = "LEASE: this project has none"
    refused = start(held.root)
    assert refused.returncode == 1 and said in refused.stderr
    assert nothing_started(held)


def test_a_lease_that_moves_during_the_start_starts_no_agent(held, monkeypatch, capsys):
    # A handoff at home cannot know of a start under way here, which the first read let through.
    resolve = gitfetch.resolve_target

    def moved(*args, **options):
        hold(held.origin, "third-0000", epoch=4)
        return resolve(*args, **options)

    monkeypatch.setattr(gitfetch, "resolve_target", moved)
    assert start_in_process(held, monkeypatch) == hostedstart.USED_UP
    assert "LEASE: held by third-0000" in capsys.readouterr().err
    assert held.kinds(LANE)[-2:] == ["lane.refused", "lane.retired"] and held.call(1) is None
    assert not (dispatch.worktrees_dir(held.root) / LANE).exists()


@pytest.mark.parametrize(
    ("module", "call", "error"),
    [
        (plain, "add_worktree", Refused("no worktree")),
        (plain, "add_worktree", ValueError("embedded null byte")),
        (plaintmux, "run_tmux", plaintmux.Unanswered("no answer")),
    ],
    ids=["no worktree", "no refusal", "tmux gave no answer"],
)
def test_a_start_refused_once_it_is_on_record_says_that_its_id_is_used_up(
    held, monkeypatch, capsys, module, call, error
):
    # Answered 1, home would send the same start again for good, and never know that an agent may run
    write_script(held.bin / "tmux-says", "")
    monkeypatch.setenv("STEWARD_TMUX", "tmux-says")

    def fails(*args, **options):
        raise error

    with monkeypatch.context() as patch:
        patch.setattr(module, call, fails)
        assert start_in_process(held, patch) == hostedstart.USED_UP
    assert "start its work under a new lane id" in capsys.readouterr().err
    assert start(held.root).returncode == hostedstart.USED_UP and held.call(1) is None


def test_a_hosted_start_is_refused_by_this_machine_s_memory_and_may_be_sent_again(held):
    set_memory(4095, total=16384)
    refused = start(held.root)
    assert refused.returncode == 1 and DEFAULT.format(4096, 2048, 16384) in refused.stderr
    assert nothing_started(held)
    set_memory(4096, total=16384)
    assert start(held.root).returncode == 0


@pytest.mark.parametrize(
    ("supervisor", "exited"),
    [({"tmux": "s", "relaunch": True}, False), ({"via": "tmux"}, False), ({"tmux": "s"}, True)],
    ids=["relaunch without an answer", "that relaunch resolved", "exited, its pid never recorded"],
)
def test_a_repeat_says_already_here_of_a_lane_that_ran_without_a_pid_on_record(held, supervisor, exited):
    # Told that its start ended before its agent, home would give the lane's work out twice.
    assert start(held.root).returncode == 0
    held.wait_kind(LANE, "lane.exited")
    lanerecord.update_record(held.root, LANE, supervisor=supervisor, exited=exited)
    before = held.events()
    again = start(held.root)
    assert (again.returncode, again.stdout) == (hostedstart.HERE, f"{LANE}\n")
    assert "already here" in again.stderr and held.events() == before and held.call(2) is None


@pytest.mark.parametrize(
    ("module", "call", "said"),
    [
        (plainspawn, "spawn", "ended here before its agent ran"),
        (plaintmux, "run_tmux", "ended here while tmux gave no answer, so its agent may have started"),
    ],
    ids=["before its supervisor", "tmux gave no answer"],
)
def test_a_start_cut_off_at_its_launch_never_reads_as_here_and_names_the_step_that_works(
    held, monkeypatch, module, call, said
):
    # A tmux whose server is older than the start and has no session of the lane's: no agent ever ran
    write_script(held.bin / "tmux-says", "echo 1 1 other")
    monkeypatch.setenv("STEWARD_TMUX", "tmux-says")

    def cut(*args, **options):
        raise Stopped

    with monkeypatch.context() as patch, pytest.raises(Stopped):
        patch.setattr(module, call, cut)
        start_in_process(held, patch)
    again = start(held.root)
    assert (again.returncode, again.stdout) == (hostedstart.USED_UP, "") and said in again.stderr
    retired = steward(*again.stderr.split("`")[1].split()[1:], cwd=held.root)
    assert retired.returncode == 0, retired.stderr
    last = start(held.root)
    assert (
        last.returncode == hostedstart.USED_UP
        and "starts once: start its work under a new lane id" in last.stderr
    )
    assert held.kinds(LANE).count("lane.started") == 1 and held.call(1) is None


def test_a_repeat_whose_launch_record_cannot_be_read_leaves_the_live_lane_as_it_is(held):
    # Taken for no record, it ran the whole start, whose refusal logged the live lane failed. An empty one is
    # also what a start killed as it wrote it leaves.
    held.set_behaviour(f"while [ ! -e {held.tmp}/end ]; do sleep 0.05; done\n")
    assert start(held.root).returncode == 0
    held.wait(lambda: held.call(1), "the agent")
    path, before = lanerecord.record_path(held.root, LANE), held.events()
    record = path.read_text()
    held.write_record(LANE, "")
    again = start(held.root)
    held.write_record(LANE, record)
    after = held.events()
    (held.tmp / "end").touch()
    assert (
        again.returncode == hostedstart.USED_UP
        and f"its launch record ({path}) cannot be read" in again.stderr
    )
    assert after == before and held.call(2) is None
    held.wait_kind(LANE, "lane.exited")


@pytest.mark.parametrize("where", ["another machine", "here, on Orca"])
def test_an_id_a_lane_has_already_starts_no_second_agent(held, where):
    # A second lane.started would replace that lane at home, its open asks with it.
    if where == "another machine":
        other = machine(held, OTHER)
        lanes.append(other, LANE, "lane.started", {"lane": LANE, "kind": "author"}, os.environ, by="root")
        sync(other, held.root)
    else:
        lanerecord.write_record(held.root, LANE, {"backend": "orca", "kind": "author", "launched": True})
    before = held.events()
    refused = start(held.root)
    assert (
        refused.returncode == hostedstart.USED_UP
        and "was started before, not by a hosted start here" in refused.stderr
    )
    assert held.events() == before and held.call(1) is None


def test_a_hosted_lane_keeps_its_memory_from_its_start_here_however_old_its_id_is(held):
    held.set_behaviour(f"while [ ! -e {held.tmp}/end ]; do sleep 0.05; done\n")
    set_memory(6000, total=16384)
    old = lanes.new_id({"STEWARD_CLOCK": "2026-01-01T00:00:00Z"})
    assert start(held.root, lane=old).returncode == 0
    refused = start(held.root)
    (held.tmp / "end").touch()
    assert refused.returncode == 1 and ONE_STARTED in refused.stderr
    held.wait_kind(old, "lane.exited")
