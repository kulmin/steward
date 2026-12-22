"""A lane's supervisor's process group stopped (`process.stop_group`, through `plainspawn.end_supervisor`):
ended whole, through its leader or a member of the lane's, and a refusal with its step, never nothing left,
for a group `ps` cannot list, one that still holds a process after the signals, or one steward may not
signal; a size split, as `test_process.py` would be about 570 lines with it."""

import contextlib
import errno
import locale
import os
import shutil
import signal
import subprocess
import sys
import time

import plainfixtures
import pytest
from helpers import soon
from lanefixtures import WAIT
from systemfixtures import needs, write_script

from steward import cli, lanerecord, plainspawn, process, refusals

# The fixtures of the plain lane tests
lab = plainfixtures.lab


def test_a_group_whose_leader_is_in_its_exit_window_is_ended_whole():
    # A leader past the release of its memory, not yet a zombie, reads an empty command line while its start
    # time still matches: its group is still the recorded one's, so it is ended, a member that ignores
    # SIGTERM with it (#337). The leader blanks its own command line, as /proc shows it in that window.
    needs("/proc")  # through which the leader writes its command line
    blanked = """
import signal, subprocess, sys
signal.signal(signal.SIGTERM, signal.SIG_IGN)
member = subprocess.Popen(["sleep", "60"])  # SIGTERM stays ignored across its exec
signal.signal(signal.SIGTERM, signal.SIG_DFL)
fields = open("/proc/self/stat", "rb").read().rsplit(b")", 1)[1].split()
start, end = int(fields[45]), int(fields[46])  # fields 48 and 49: arg_start and arg_end
with open("/proc/self/mem", "r+b", buffering=0) as mem:
    mem.seek(start)
    mem.write(bytes(end - start))
print(member.pid, flush=True)
sys.stdin.read()
"""
    argv = [sys.executable, "-c", blanked, "lane", "supervise", "lane_x"]
    leader = subprocess.Popen(argv, start_new_session=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        member = int(leader.stdout.readline())
        started = process.start_time(leader.pid)
        assert process.command(leader.pid) == ""
        assert process.stop_group(leader.pid, started, grace=WAIT, runs=("lane supervise", "lane_x"))
        deadline = time.monotonic() + WAIT
        while process.start_time(member) is not None and time.monotonic() < deadline:
            time.sleep(0.05)
        assert process.start_time(member) is None, "the member that ignores SIGTERM still runs"
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(leader.pid, signal.SIGKILL)
        leader.stdin.close()
        leader.stdout.close()
        leader.wait()


def test_a_group_whose_leader_was_just_started_is_ended(monkeypatch):
    # Popen and tmux may answer before what they started shows its own command line: on a busy machine a
    # supervisor steward had just started was not signalled, and said to "may still run" (#814). This leader
    # shows another's until it runs the supervisor's, whose words the quotes keep out of it.
    monkeypatch.setattr(process, "EXEC_WAIT", WAIT)
    starting = "sleep 0.5; exec sh -c 'sleep 60; :' lane super''vise lane_x"
    leader = subprocess.Popen(["sh", "-c", starting], start_new_session=True)
    try:
        started = {"pid": leader.pid, "pid_start": process.start_time(leader.pid)}
        plainspawn.end_supervisor("lane_x", {"supervisor": started})
        assert leader.wait(WAIT) < 0
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(leader.pid, signal.SIGKILL)
        leader.wait()


@pytest.mark.parametrize("left", ["the lane's", "another group's", "no start on record"])
def test_a_group_whose_leader_is_gone_is_ended_only_through_a_member_of_the_lanes(left):
    # A group whose leader is gone is the recorded supervisor's only through a member steward marked, started
    # since the recorded start: an orphaned agent's is ended. One known only by its number, as a group whose
    # leader ended and whose number went to another group since, or a pid on record without its start time,
    # is never signalled, and steward refuses (#337).
    needs("/proc")  # through which steward identifies a leaderless group
    environ = {name: value for name, value in os.environ.items() if name != "STEWARD_LANE"}
    if left != "another group's":
        environ["STEWARD_LANE"] = "lane_x"
    leaving = ["sh", "-c", "sleep 60 & echo $!; read x"]
    group = subprocess.Popen(
        leaving, start_new_session=True, env=environ, stdin=subprocess.PIPE, stdout=subprocess.PIPE
    )
    try:
        member = int(group.stdout.readline())
        started = None if left == "no start on record" else process.start_time(group.pid)
        group.stdin.close()
        group.wait()
        record = {"supervisor": {"via": "background", "pid": group.pid, "pid_start": started}}
        if left == "the lane's":
            plainspawn.end_supervisor("lane_x", record)
            deadline = time.monotonic() + WAIT
            while process.start_time(member) is not None and time.monotonic() < deadline:
                time.sleep(0.05)
            assert process.start_time(member) is None, "the agent the supervisor left still runs"
        else:
            with pytest.raises(refusals.Refused) as refused:
                plainspawn.end_supervisor("lane_x", record)
            why = {
                "another group's": "neither that supervisor nor a process it started is found in it",
                "no start on record": "the supervisor's start time is not on record, so steward cannot tell "
                "whether a process in it is that supervisor or one it started",
            }[left]
            assert str(refused.value) == (
                f"steward cannot identify lane lane_x's supervisor's process group {group.pid}: {why}, so "
                "nothing of it is signalled; stop the lane's agent and whatever it left yourself, then "
                "retire or resume lane_x with `--agent-stopped`"
            )
            assert process.start_time(member) is not None, "steward signalled a group it did not identify"
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(group.pid, signal.SIGKILL)
        group.stdout.close()
        group.wait()


@pytest.mark.parametrize(
    ("ps", "leader", "platform"),
    [
        ("fails", "gone", "linux"),
        ("silent", "gone", "linux"),
        ("missing", "gone", "linux"),
        ("missing", "gone", "darwin"),
        ("unrunnable", "gone", "darwin"),
        ("fails", "live", "linux"),
        ("missing", "live", "linux"),
    ],
)
def test_a_group_ps_cannot_list_is_a_refusal_never_nothing_left(ps, leader, platform, monkeypatch, tmp_path):
    # A ps that exits non-zero, with a message or none, one that cannot run, or none on PATH, lists no
    # process: steward refuses, its step first and what it was told behind its marker, never "nothing left"
    # while the lane's orphaned agent runs, never "ended" while a live supervisor's group may still hold a
    # process after the signals, and never a traceback, on any system, whatever bytes ps writes (#339).
    needs("/proc")  # through which steward reads a start time, as the ps here is none
    environ = {**os.environ, "STEWARD_LANE": "lane_x"}
    leaving = ["sh", "-c", "sleep 60 & echo $!; read x", "lane supervise", "lane_x"]
    group = subprocess.Popen(
        leaving, start_new_session=True, env=environ, stdin=subprocess.PIPE, stdout=subprocess.PIPE
    )
    try:
        member = int(group.stdout.readline())
        record = {
            "supervisor": {"via": "background", "pid": group.pid, "pid_start": process.start_time(group.pid)}
        }
        if leader == "gone":
            group.stdin.close()
            group.wait()
        if ps != "missing":
            said = b"" if ps == "silent" else b"echo 'ps: ung\xfcltig' >&2\n"
            (tmp_path / "ps").write_bytes(b"#!/bin/sh\n" + said + b"exit 1\n")
            (tmp_path / "ps").chmod(0o644 if ps == "unrunnable" else 0o755)
        monkeypatch.setenv("PATH", str(tmp_path))
        monkeypatch.setattr(sys, "platform", platform)
        with pytest.raises(refusals.Refused) as refused:
            plainspawn.end_supervisor("lane_x", record)
        monkeypatch.undo()
        told = {
            "fails": b"ps: ung\xfcltig".decode(locale.getpreferredencoding(False), "replace"),
            "silent": "ps exited with status 1",
            "unrunnable": "[Errno 13] Permission denied: 'ps'",
            "missing": "[Errno 2] No such file or directory: 'ps'",
        }[ps]
        step = (
            f"steward cannot list the processes in lane lane_x's supervisor's process group {group.pid}, so "
            "cannot tell what is left; stop the lane's agent and whatever it left yourself, then retire or "
            f"resume lane_x with `--agent-stopped`. The system said: {told}"
        )
        assert str(refused.value) == step
        if leader == "gone":
            assert process.start_time(member) is not None, "steward signalled a group it could not list"
        else:
            assert group.wait(WAIT) < 0, "the supervisor still runs"
    finally:
        monkeypatch.undo()
        with contextlib.suppress(ProcessLookupError):
            os.killpg(group.pid, signal.SIGKILL)
        group.stdin.close()
        group.stdout.close()
        group.wait()


def test_a_group_left_holding_a_process_after_the_signals_is_a_refusal(monkeypatch):
    # kill(-group) succeeds once it signalled any process of the group, so a process of another user's in it
    # outlives the SIGKILL unseen: the group is not ended, and steward refuses, its step first (#337). Only
    # another user's process makes it, so killpg reaches the leader alone here.
    leading = [
        sys.executable,
        "-c",
        "import subprocess, sys; subprocess.Popen(['sleep', '60']); print(flush=True); sys.stdin.read()",
        "lane",
        "supervise",
        "lane_x",
    ]
    leader = subprocess.Popen(leading, start_new_session=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        leader.stdout.readline()
        record = {
            "supervisor": {
                "via": "background",
                "pid": leader.pid,
                "pid_start": process.start_time(leader.pid),
            }
        }
        killpg = os.killpg

        def leader_only(group: int, number: int) -> None:
            if group != leader.pid:
                killpg(group, number)
            elif leader.poll() is None:
                os.kill(leader.pid, number)

        monkeypatch.setattr(os, "killpg", leader_only)
        with pytest.raises(refusals.Refused) as refused:
            plainspawn.end_supervisor("lane_x", record)
        step = (
            f"lane lane_x's supervisor's process group {leader.pid} still holds processes after steward's "
            "SIGKILL; stop the lane's agent and whatever it left yourself, then retire or resume lane_x with "
            "`--agent-stopped`. The processes left: "
        )
        assert str(refused.value).startswith(step)
    finally:
        monkeypatch.undo()
        with contextlib.suppress(ProcessLookupError):
            os.killpg(leader.pid, signal.SIGKILL)
        leader.stdin.close()
        leader.stdout.close()
        leader.wait()


@pytest.mark.parametrize(
    ("platform", "ended"),
    [
        ("darwin", "before the SIGTERM"),
        ("darwin", "by the SIGTERM"),
        ("darwin", "by the SIGTERM, listed as exiting at first"),
        ("linux", "by the SIGTERM"),
    ],
)
def test_a_group_no_process_is_listed_in_is_ended_at_an_eperm_of_macos_never_of_linux(
    monkeypatch, fake_bin, tmp_path, platform, ended
):
    # macOS answers EPERM for a group whose every process has ended and is not reaped yet, or is exiting,
    # which its ps lists as `?E` until it is a zombie: read as another user's process, it refused the retire
    # of a lane that had just ended (#614). Linux takes a signal to such a group, so its EPERM is another
    # user's process, which ps does not list where /proc hides it (`hidepid=2`): never an end. Another user's
    # process takes root, so the answer is faked, and the platform from it on: until then steward identifies
    # the leader as it does on the host.
    sleeping = [sys.executable, "-c", "import time; time.sleep(60)", "lane", "supervise", "lane_x"]
    leader, killpg = subprocess.Popen(sleeping, start_new_session=True), os.killpg
    if ended.endswith("at first"):
        ps, looked = shutil.which("ps"), tmp_path / "looked"
        exiting = f"{ps} \"$@\" | sed -E 's/^( *[0-9]+ +{leader.pid} +)Z/\\1?E/'"
        write_script(
            fake_bin / "ps",
            f'case "$*" in *pgid=*) [ -e "{looked}" ] || {{ : > "{looked}"; {exiting}; exit; }};; esac\n'
            f'exec {ps} "$@"',
        )

    def eperm(group, number):
        if ended == "before the SIGTERM":
            killpg(group, signal.SIGKILL)
            soon(lambda: process.start_time(group) is None, "end of the leader")
        if process.start_time(group) is None:  # a zombie: the test has not reaped it
            monkeypatch.setattr(sys, "platform", platform)
            raise PermissionError(errno.EPERM, os.strerror(errno.EPERM))
        killpg(group, number)

    # Each read steward identifies the group by, in order, which pytest prints beside a failure: the Linux row
    # once found the group unidentified (#684), from a read no rerun showed again
    for name in ("start_time", "command", "_members"):
        read = getattr(process, name)
        monkeypatch.setattr(
            process, name, lambda *args, read=read: print(read.__name__, *args, said := read(*args)) or said
        )
    started = {"via": "background", "pid": leader.pid, "pid_start": process.start_time(leader.pid)}
    monkeypatch.setattr(os, "killpg", eperm)
    try:
        if platform == "linux":
            with pytest.raises(refusals.Refused, match="holds a process steward may not signal"):
                plainspawn.end_supervisor("lane_x", {"supervisor": started})
        else:
            plainspawn.end_supervisor("lane_x", {"supervisor": started})
        assert leader.wait(WAIT) < 0
    finally:
        leader.kill()
        leader.wait()


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_a_group_steward_may_not_signal_refuses_with_its_step_first(lab, monkeypatch, capsys, platform):
    # killpg refuses (EPERM) for a group whose every process another user owns, as a leftover a setuid
    # program made: the retire refuses, steward's step first and what the system said behind its marker,
    # never a traceback (#337), on macOS once the process is still there after the wait (#614). Only another
    # user's process makes it, so it is made at killpg, with the platform from then on.
    lab.set_behaviour("exit 0")
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.exited")
    sleeping = [sys.executable, "-c", "import time; time.sleep(60)", "lane", "supervise", lane]
    held = subprocess.Popen(sleeping, start_new_session=True)
    try:
        started = {"via": "background", "pid": held.pid, "pid_start": process.start_time(held.pid)}
        lanerecord.update_record(lab.root, lane, supervisor=started)
        killpg = os.killpg

        def refused(group: int, number: int) -> None:
            if group == held.pid:
                monkeypatch.setattr(sys, "platform", platform)
                raise PermissionError(errno.EPERM, os.strerror(errno.EPERM))
            killpg(group, number)

        monkeypatch.setattr(os, "killpg", refused)
        monkeypatch.chdir(lab.root)
        assert cli.main(["lane", "retire", lane]) == 1 and lab.status(lane) == "stopped"
        step = (
            f"lane {lane}'s supervisor's process group {held.pid} holds a process steward may not signal; "
            f"stop the lane's agent and whatever it left yourself, then retire or resume {lane} with "
            "`--agent-stopped`"
        )
        assert f"{step}. The system said: [Errno 1] Operation not permitted" in capsys.readouterr().err
    finally:
        held.kill()
        held.wait()
