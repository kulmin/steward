"""A process's identity (`process`): a PID counts as a lane's only while its start time matches, so a reused
or forged PID is never signalled; off Linux, one start time whatever the caller's locale and zone, and a
relaunch or supervisor whose start time `ps` cannot tell kept on record."""

import contextlib
import os
import shutil
import signal
import subprocess
import sys
import time

import plainfixtures
import pytest
from helpers import steward
from systemfixtures import write_script

from steward import (
    cli,
    dispatch,
    lanelock,
    lanerecord,
    lanes,
    plainrelaunch,
    plainspawn,
    process,
    refusals,
    watch,
)

# The fixtures of the plain lane tests
lab = plainfixtures.lab


def test_a_recorded_pid_whose_start_time_differs_is_never_signalled(lab):
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.exited")
    stranger = subprocess.Popen(["sleep", "60"], start_new_session=True)
    try:
        forged = {"pid": stranger.pid, "pid_start": "1"}
        lanes.append(lab.root, lane, "lane.supervisor", forged, os.environ, by="root")
        assert steward("lane", "retire", lane, cwd=lab.root).returncode == 0
        assert stranger.poll() is None
    finally:
        stranger.kill()
        stranger.wait()


def test_a_supervisor_pid_a_lane_forged_is_never_signalled_by_the_relaunch_or_retire(lab):
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.exited")
    supervisor = next(event["data"] for event in lab.events(lane) if event["kind"] == "lane.supervisor")
    lab.wait(lambda: not process.alive(supervisor["pid"], supervisor["pid_start"]), what="the exit")
    owner = subprocess.Popen(["sleep", "60"], start_new_session=True)
    # A group whose leader is gone, as an orphaned agent's is: the relaunch ends such a group first.
    group = subprocess.Popen(
        ["sh", "-c", "sleep 60 & echo $!; read x"],
        start_new_session=True,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        orphan = int(group.stdout.readline())
        leader = {"pid": group.pid, "pid_start": process.start_time(group.pid)}
        group.stdin.close()
        group.wait()
        forged = [("lane.supervisor", leader), ("lane.message", {"text": "the nudge"})]
        for kind, data in forged:
            lanes.append(lab.root, lane, kind, data, os.environ, by=lanes.actor(lane))
        assert plainrelaunch.relaunch(lab.root, dict(os.environ), lanes.read(lab.root, lane))
        assert process.start_time(orphan) is not None  # relaunched, and the forged group left alone
        lab.wait_kind(lane, "lane.exited", 2)

        victim = {"pid": owner.pid, "pid_start": process.start_time(owner.pid)}
        lanes.append(lab.root, lane, "lane.supervisor", victim, os.environ, by=lanes.actor(lane))
        assert steward("lane", "retire", lane, cwd=lab.root).returncode == 0
        assert owner.poll() is None
        # Even a PID and start time that match are signalled only while they run a lane's supervisor.
        with pytest.raises(process.Unidentified):
            process.stop_group(owner.pid, victim["pid_start"], runs=("lane supervise", lane))
        assert owner.poll() is None
    finally:
        owner.kill()
        with contextlib.suppress(ProcessLookupError):
            os.kill(orphan, signal.SIGKILL)


def test_a_process_never_seems_to_have_started_before_it_did_where_macos_rounds_its_age_up(
    monkeypatch, fake_bin
):
    # macOS's ps gives 1 s for an age of 0.52 s: a Codex started after its config file was written read as
    # started before it, so `steward adopt` refused it (#614). Faked, with the start as that ps cuts it.
    started = time.time() - 0.52
    start = time.strftime("%a %b %d %H:%M:%S %Y", time.gmtime(started))
    write_script(
        fake_bin / "ps",
        f'case "$*/$LC_ALL/$TZ" in *lstart=*/C/UTC0) echo "{start}";; *etime=*) echo 00:01;;\n'
        "*) exit 2;; esac",
    )
    monkeypatch.setattr(sys, "platform", "darwin")
    assert started <= process.begun(os.getpid()) <= started + 1


# One process's start as macOS's ps writes it in each locale and zone, as measured there (#624).
STARTS = {
    ("", ""): "Tue Dec 15 04:33:39 2026",  # the owner's own, 8 h ahead of UTC
    ("C", "UTC0"): "Mon Dec 14 20:33:39 2026",
    ("de_DE.UTF-8", ""): "Di. 15 Dez. 04:33:39 2026",
    ("C", "America/New_York"): "Mon Dec 14 15:33:39 2026",
}


@pytest.fixture
def called_from(monkeypatch, fake_bin):
    """macOS's ps, faked, for a process that runs: its start follows the caller's locale and zone, which what
    this returns sets."""
    rows = "\n".join(f"'{where}/{zone}') echo '{said}';;" for (where, zone), said in STARTS.items())
    state = 'case "$*" in *stat=*) echo S; exit;; esac'
    write_script(fake_bin / "ps", f'{state}\ncase "$LC_ALL/$TZ" in\n{rows}\n*) exit 2;; esac')
    monkeypatch.setattr(sys, "platform", "darwin")

    def call(where, zone):
        monkeypatch.setenv("LC_ALL", where)
        monkeypatch.setenv("TZ", zone)

    return call


def test_off_linux_a_process_has_one_start_time_whatever_the_callers_locale_and_zone(called_from):
    # A live supervisor, root or vault's terminal read as another process once the Mac changed its zone, or
    # for a command run in another locale, as over SSH (#624).
    called_from("", "")
    started = process.start_time(os.getpid())
    for where in STARTS:
        called_from(*where)
        assert process.alive(os.getpid(), started), where


@pytest.mark.parametrize("where", STARTS)
def test_off_linux_a_process_on_record_from_before_624_still_runs_and_no_later_one_passes_for_it(
    called_from, where
):
    # A supervisor or root that runs through the update is on record as ps wrote its start in the caller's
    # locale and zone then, so from there it is neither taken for ended nor a later process for it (#624).
    called_from(*where)
    assert process.alive(os.getpid(), STARTS[where])
    assert not process.alive(os.getpid(), STARTS[where].replace(":39", ":38"))


def test_off_linux_a_process_that_ended_reads_as_gone(monkeypatch):
    # ps exits 1 for a pid that names no process, on procps and BSD alike: off Linux that is a supervisor
    # that ended, never a ps that failed, else every retire or resume of such a lane refuses (#339). Its start
    # is an error that `steward adopt` says in one line, for a session that ends as it is adopted (#624).
    ended = subprocess.Popen(["true"])
    ended.wait()
    monkeypatch.setattr(sys, "platform", "darwin")
    assert process.start_time(ended.pid) is None
    with pytest.raises(watch.ERRORS, match=f"process {ended.pid} has ended"):
        process.begun(ended.pid)


def test_a_ps_or_lsof_that_never_answers_is_a_failed_list_never_a_wait_without_end(monkeypatch, fake_bin):
    # Such a call held `steward watch lanes`, which then said nothing of any lane (#832).
    monkeypatch.setattr(process, "LIST_WAIT", 0.2, raising=False)
    monkeypatch.setattr(sys, "platform", "darwin")
    for tool, ask in (("ps", lambda: process.start_time(os.getpid())), ("lsof", process.cwds)):
        write_script(fake_bin / tool, "exec sleep 5")
        with pytest.raises(process.Unlisted, match=f"^{tool} gave no answer within 0.2 s$"):
            ask()


def test_off_linux_a_relaunch_whose_start_time_ps_cannot_tell_is_on_record_and_may_run(lab, monkeypatch):
    # Off Linux, spawn asks ps for the started supervisor's start time. A ps that fails then still leaves the
    # new supervisor on record, as one that may run, never DEAD, and a later retire refuses, as it cannot
    # identify its group: never ends the last supervisor's empty group, "nothing left", while the new one
    # writes, nor relaunches it beside a second one. Once ps says no process holds its pid, it has ended
    # (#339).
    lab.set_behaviour("exit 0")
    lane = lab.started("--kind", "author")
    lab.wait_unlocked(lane, "lane.exited")
    last = lanerecord.owned(lab.root, lane)["supervisor"]["pid"]
    lab.wait(lambda: process.start_time(last) is None, what="the last supervisor's end")
    lab.set_behaviour("sleep 60")
    lanes.append(lab.root, lane, "lane.message", {"text": "go on"}, os.environ, by="root")
    environ, stand_ins, started, popen = dict(os.environ), lab.tmp / "stand-ins", [], subprocess.Popen
    path = os.environ["PATH"]
    stand_ins.mkdir()
    # ps answers for the last supervisor, which has ended, and fails on the new one's state.
    write_script(
        stand_ins / "ps", f'[ "$2" = stat= ] && [ "$4" != {last} ] && exit 2\nexec {shutil.which("ps")} "$@"'
    )

    def spawned(argv, *args, **kwargs):
        child = popen(argv, *args, **kwargs)
        started.extend([child] if "supervise" in argv else [])
        return child

    try:
        with monkeypatch.context() as patched:
            patched.setattr(subprocess, "Popen", spawned)
            patched.setenv("PATH", f"{stand_ins}{os.pathsep}{os.environ['PATH']}")
            patched.setattr(sys, "platform", "darwin")
            with lanelock.locked(lab.root, lane):
                plainspawn.spawn(lab.root, lane, environ, relaunch=True)
            [supervisor], record = started, lanerecord.owned(lab.root, lane)
            on_record = {"pid": supervisor.pid, "pid_start": None, "unlisted": True, "via": "background"}
            assert record["supervisor"] == on_record
            with pytest.raises(refusals.Refused) as refused:
                plainspawn.end_supervisor(lane, record)
            assert str(refused.value) == (
                f"steward cannot identify lane {lane}'s supervisor's process group {supervisor.pid}: the "
                "supervisor's start time is not on record, so steward cannot tell whether a process in it is "
                "that supervisor or one it started, so nothing of it is signalled; stop the lane's agent and "
                f"whatever it left yourself, then retire or resume {lane} with `--agent-stopped`"
            )
            assert supervisor.poll() is None, "steward signalled a group it could not identify"
            patched.setenv("PATH", path)  # ps answers again
            assert plainspawn.running(record)
            os.killpg(supervisor.pid, signal.SIGKILL)
            supervisor.wait()
            assert not plainspawn.running(record)
    finally:
        for child in started:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(child.pid, signal.SIGKILL)
            child.wait()


@pytest.mark.parametrize("fails", ["exit 2", "echo 'ps: illegal option -- o' >&2; exit 1"])
def test_off_linux_a_tmux_supervisor_whose_start_time_ps_cannot_tell_is_on_record_and_may_run(
    project, monkeypatch, tmp_path, fails
):
    # As a spawn's (above), for the supervisor of a new-session that gave no answer, which `resolve` finds
    # through tmux: its pid on record, as one that may run (#339). ps fails with an error status, or with
    # status 1 and a message, as procps and BSD ps do for their errors: only an empty stderr is "no such
    # process". While ps fails, whether it runs is the system's error, never "ended".
    lane, stand_ins = "lane_x", tmp_path / "stand-ins"
    lanes.append(
        project,
        lane,
        "lane.started",
        {"lane": lane, "kind": "author", "backend": "plain"},
        os.environ,
        by="root",
    )
    sent = {"via": "tmux", "tmux": f"steward-{lane}", "sent": int(time.time())}
    worktree = str(dispatch.worktrees_dir(project) / lane)
    lanerecord.write_record(project, lane, {"backend": "plain", "worktree": worktree, "supervisor": sent})
    pane = subprocess.Popen(["sleep", "60"], start_new_session=True)
    try:
        stand_ins.mkdir()
        write_script(stand_ins / "tmux", f'echo "{sent["sent"]} {pane.pid} steward-{lane}"')
        write_script(stand_ins / "ps", f'[ "$2" = stat= ] && {{ {fails}; }}\nexec {shutil.which("ps")} "$@"')
        environ, path = {**os.environ, "STEWARD_TMUX": str(stand_ins / "tmux")}, os.environ["PATH"]
        with monkeypatch.context() as patched:
            patched.setenv("PATH", f"{stand_ins}{os.pathsep}{os.environ['PATH']}")
            patched.setattr(sys, "platform", "darwin")
            plainspawn.resolve(project, lane, environ)
            record = lanerecord.owned(project, lane)
            found = {
                "via": "tmux",
                "pid": pane.pid,
                "pid_start": None,
                "unlisted": True,
                "tmux": sent["tmux"],
            }
            assert record["supervisor"] == found
            with pytest.raises(process.Unlisted):
                plainspawn.running(record)
            patched.setenv("PATH", path)  # ps answers again
            assert plainspawn.running(record)
    finally:
        pane.kill()
        pane.wait()


@pytest.mark.parametrize("record", ["tmux session, no pid", "no supervisor"])
def test_a_supervisor_with_no_pid_on_record_is_never_taken_for_stopped(lab, monkeypatch, capsys, record):
    # A tmux supervisor whose new-session gave no answer and that then recorded its exit, or one a start cut
    # off never recorded, left no pid on record, so its group, and whatever its agent left in it, cannot be
    # found: a relaunch refuses, saying so, and so does a retire, until the owner stopped it (#337).
    lab.set_behaviour("exit 0")
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.exited")
    unknown = {"via": "tmux", "tmux": f"steward-{lane}", "sent": int(time.time())}
    lanerecord.update_record(lab.root, lane, supervisor=unknown if record == "tmux session, no pid" else None)
    monkeypatch.chdir(lab.root)
    assert cli.main(["lane", "send", lane, "--body", "go on"]) == 1
    said = f"steward cannot identify lane {lane}'s supervisor's process group, as no pid of it is on record"
    assert said in capsys.readouterr().err
    assert cli.main(["lane", "retire", lane]) == 1 and "--agent-stopped" in capsys.readouterr().err
    assert cli.main(["lane", "retire", lane, "--agent-stopped"]) == 0 and lab.status(lane) == "retired"
    assert [event["kind"] for event in lab.events(lane)].count("lane.supervisor") == 1  # nothing relaunched
