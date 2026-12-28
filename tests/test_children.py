"""Each child steward waits on runs in a process group of its own (`children`), which ends with the call
however steward leaves it, by a signal, a stop or its time running out, and whose call returns all its leader
wrote, whatever a daemon or a detached child of its group still holds."""

import contextlib
import json
import os
import re
import selectors
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from helpers import CHECKOUT, steward
from lanefixtures import WAIT
from systemfixtures import signal_self, write_script

from steward import children, gitrun, orca, process, refusals, watch
from steward.project import ProjectError, remote_slug


@pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP], ids=["INT", "TERM", "HUP"])
@pytest.mark.parametrize("child", ["git", "checkout's git", "Orca call", "expectation check"])
def test_steward_ended_by_a_signal_leaves_nothing_of_a_process_group_it_started(
    project, fake_bin, tmp_path, child, number
):
    # However steward is ended (a Ctrl-C, a `kill`, its terminal closed), every group it started ends with
    # it: a git of steward's (doctor's), the git that finds the project of a checkout, an Orca CLI call
    # (doctor's probe) and a watcher's check, each holding a process of its group. A watcher stopped mid-check
    # records nothing of the check it cut short.
    started = tmp_path / "started"
    # Each leader waits for a member of its group, which holds the call's output
    hold = f"sleep 60 & echo $! > {started}.new && mv {started}.new {started}; wait"
    real, argv, cwd, env = shutil.which("git"), ["doctor"], project, {}
    if child == "git":
        write_script(fake_bin / "git", f'case " $* " in *" remote ") {hold};; esac\nexec {real} "$@"')
    elif child == "checkout's git":
        write_script(
            fake_bin / "git", f'case " $* " in *" remote.origin.url "*) {hold};; esac\nexec {real} "$@"'
        )
        argv, cwd = ["now"], tmp_path
    elif child == "Orca call":
        write_script(fake_bin / "orca-ide", hold)
        env = {"STEWARD_ORCA_TIMEOUT": "60"}
    else:
        check = write_script(tmp_path / "check", f"{hold}; exit 0")
        add = [
            "expect",
            "add",
            "--what",
            "x",
            "--due",
            "1m",
            "--check",
            str(check),
        ]  # due an hour before the watch
        added = steward(*add, cwd=project, env={"STEWARD_CLOCK": "2026-10-16T10:00:00Z"})
        assert added.returncode == 0, added.stderr
        argv, env = ["watch", "expectations", "--interval", "0.1"], {"STEWARD_CLOCK": "2026-10-16T11:00:00Z"}

    def defaults():  # a background run's shell ignores both, which steward would keep
        for ignored in (signal.SIGINT, signal.SIGHUP):
            signal.signal(ignored, signal.SIG_DFL)

    ended = subprocess.Popen(
        [CHECKOUT / "bin" / "steward", *argv],
        cwd=cwd,
        env={**os.environ, **env},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,  # so the group of a git of steward's own is never the test's
        preexec_fn=defaults,
    )
    group = None
    try:
        deadline = time.monotonic() + 30
        while not started.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        group = os.getpgid(int(started.read_text()))
        ended.send_signal(number)
        # it dies by the signal, as a parent's exit-status check expects; a watcher's stop ends it cleanly
        stopped = child == "expectation check" and number != signal.SIGHUP
        assert ended.wait(timeout=30) == (0 if stopped else -number)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                os.killpg(group, 0)
            except (ProcessLookupError, PermissionError):  # macOS: a group of zombies is EPERM
                break
            time.sleep(0.05)
        else:
            raise AssertionError(f"the {child} still runs, in process group {group}")
        if child == "expectation check":
            recorded = steward("log", "--json", "--kind", "expect", cwd=project).stdout.splitlines()
            assert [json.loads(line)["kind"] for line in recorded] == ["expect.added"]
    finally:
        ended.kill()
        ended.wait()
        if group is not None:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(group, signal.SIGKILL)


@pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM])
def test_a_signal_while_a_group_starts_ends_it_once_it_is_stewards(monkeypatch, number):
    # A Ctrl-C, a `kill` or a hangup may land after the fork, before Popen returns: the leader is not yet
    # steward's to end, so the signal waits until it is. No `finally` runs after a `kill`'s default action,
    # so the group must be ended before steward re-sends it: the stub reaps the leader then.
    popen, started, restored, sent = children.Leader, [], [], []

    def interrupted(*args, **kwargs):
        started.append(popen(*args, **kwargs))
        children.leave(number, None)  # as the handler runs, between two bytecodes
        return started[0]

    monkeypatch.setattr(children, "Leader", interrupted)
    monkeypatch.setattr(process, "REAP_WAIT", 30)  # steward's own reap, given time however slow the host
    monkeypatch.setattr(signal, "signal", lambda *call: restored.append(call))
    monkeypatch.setattr(os, "kill", lambda *call: sent.append((*call, started[0].wait(30))))
    interrupt = number == signal.SIGINT
    outcome = pytest.raises(KeyboardInterrupt) if interrupt else contextlib.nullcontext()
    with outcome, children.group(["sleep", "60"]):
        pass
    assert started[0].returncode == -signal.SIGKILL
    assert restored == ([] if interrupt else [(number, signal.SIG_DFL)])
    assert sent == ([] if interrupt else [(os.getpid(), number, -signal.SIGKILL)])


def test_a_signal_that_comes_as_its_handler_changes_says_nothing_and_a_child_still_inherits_an_ignored_one():
    # A second `kill` or hangup as steward takes the default action to die by the first, and a Ctrl-C as it
    # starts to ignore them: Python would say either with a traceback. The child after it starts as before,
    # with Ctrl-C ignored and nothing held back.
    child = (
        "import signal; "
        "print(signal.getsignal(2) == signal.SIG_IGN, signal.pthread_sigmask(signal.SIG_BLOCK, ()))"
    )
    script = f"""
import signal, subprocess, sys
from systemfixtures import strike_as_handlers_change
from steward import children
strike_as_handlers_change()
signal.signal(signal.SIGINT, signal.default_int_handler)
signal.signal(signal.SIGTERM, children.leave)
children.change_handler(signal.SIGINT, signal.SIG_IGN)
subprocess.run([sys.executable, "-c", {child!r}], check=True)
children.leave(signal.SIGTERM, None)
"""
    path = os.pathsep.join(map(str, (CHECKOUT, CHECKOUT / "tests")))
    ended = subprocess.run(
        [sys.executable, "-c", script],
        env={**os.environ, "PYTHONPATH": path},
        capture_output=True,
        text=True,
        timeout=WAIT,
    )
    assert (ended.returncode, ended.stdout, ended.stderr) == (-signal.SIGTERM, "True set()\n", "")


def test_a_stop_that_lands_while_the_call_reaps_kills_its_group_at_once(monkeypatch):
    # A watcher's stop runs in a signal handler, which may interrupt the call inside Popen's poll or wait,
    # holding the lock that only it releases once the handler returns: the stop kills the group without
    # waiting for that lock, and the call's own end reaps the leader.
    monkeypatch.setattr(process, "REAP_WAIT", 30)  # steward's own reap, given time however slow the host
    monkeypatch.setattr(children, "cancelled", False)
    with pytest.raises(children.Cancelled), children.group(["sleep", "60"]) as child:
        child._waitpid_lock.acquire()  # as the interrupted call holds it
        began = time.monotonic()
        children.cancel()
        took = time.monotonic() - began
        child._waitpid_lock.release()
    assert (took < 5, child.returncode) == (True, -signal.SIGKILL)


def exited(child):
    # Waits at most WAIT s for the leader to exit, leaving it unreaped: `start_time` reads a zombie as gone.
    deadline = time.monotonic() + WAIT
    while process.start_time(child.pid) is not None and time.monotonic() < deadline:
        time.sleep(0.01)
    assert process.start_time(child.pid) is None, f"the leader {child.pid} still runs after {WAIT} s"


def test_a_call_whose_leader_exited_returns_all_it_wrote_however_long_steward_is_stalled(monkeypatch):
    # Once the leader has exited, all it wrote waits in its pipe: the call returns every byte of it, though
    # steward is descheduled all the while it reads (a throttled cgroup, a loaded host, a Ctrl-Z and `fg`).
    # The leader writes what its pipe takes at once, up to 60000 bytes (more than one read takes, where the
    # pipe holds 64 KiB), says how many on stderr and exits, so it never waits for a reader.
    class Stalled(selectors.DefaultSelector):
        def select(self, timeout=None):
            time.sleep(0.1)
            return super().select(timeout)

    leader = (
        "import os, sys\n"
        "os.set_blocking(1, False)\n"
        "wrote = 0\n"
        "try:\n"
        "    while wrote < 60000:\n"
        "        wrote += os.write(1, bytes(60000 - wrote))\n"
        "except BlockingIOError:\n"
        "    pass\n"
        "print(wrote, file=sys.stderr)\n"
    )
    monkeypatch.setattr(selectors, "DefaultSelector", Stalled)
    pipes = {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE}
    with children.group([sys.executable, "-c", leader], **pipes) as child:
        exited(child)
        out, wrote = child.communicate(timeout=10)
    assert (out, child.returncode) == (bytes(int(wrote)), 0)


def test_a_call_whose_leader_answers_as_its_time_runs_out_returns_the_answer(monkeypatch, tmp_path):
    # The leader answers and exits while the call's last turn waits for its output, its time up from the start
    # (as Orca's last try may be): the call looks for the exit before it gives up, so it returns the answer.
    go = tmp_path / "go"

    class Answered(selectors.DefaultSelector):
        def select(self, timeout=None):
            if not go.exists():
                go.touch()
                exited(child)
            return super().select(timeout)

    monkeypatch.setattr(selectors, "DefaultSelector", Answered)
    script = f"while [ ! -e {go} ]; do sleep 0.01; done; echo answer"
    with children.group(["sh", "-c", script], stdout=subprocess.PIPE) as child:
        assert child.communicate(timeout=0) == (b"answer\n", None)


def test_a_signal_that_lands_as_the_call_reaps_its_leader_still_ends_its_group(monkeypatch, tmp_path):
    # A Ctrl-C, a `kill` or a hangup may land just after `communicate` reaps the leader, before it reads what
    # the leader left: the call has not finished, so its group ends with it, a member holding its output too.
    member, reap = tmp_path / "member", children.Leader.poll

    def interrupted(child):
        code = reap(child)
        if code is not None:
            children.leave(signal.SIGINT, None)  # as the handler runs, between two bytecodes
        return code

    monkeypatch.setattr(children.Leader, "poll", interrupted)
    monkeypatch.setattr(process, "REAP_WAIT", 30)  # steward's own reap, given time however slow the host
    script = f"sleep {2 * WAIT} & echo $! > {member}.new && mv {member}.new {member}; echo answer"
    try:
        leader = children.group(["sh", "-c", script], stdout=subprocess.PIPE)
        with pytest.raises(KeyboardInterrupt), leader as child:
            child.communicate(timeout=WAIT)
        pid, deadline = int(member.read_text()), time.monotonic() + WAIT
        while process.start_time(pid) is not None and time.monotonic() < deadline:
            time.sleep(0.05)
        assert process.start_time(pid) is None, f"the member {pid} still runs after {WAIT} s"
    finally:
        with contextlib.suppress(FileNotFoundError, ProcessLookupError):
            os.kill(int(member.read_text()), signal.SIGKILL)


@pytest.mark.parametrize("first", ["exit", "end"])
def test_a_call_that_finished_leaves_a_daemon_of_its_group_that_closed_its_output_alone(
    monkeypatch, tmp_path, first
):
    # git's credential cache, say: a member of the call's group that closed the call's output outlives the
    # call untouched, whether the call sees the leader's exit before the end of its output or (as a git that
    # closes its output and then exits) after it. The daemon closes that output before the leader answers;
    # ending first, the leader exits only once the call has read every end. A kill would end the daemon
    # within a second.
    daemon, read = tmp_path / "daemon", tmp_path / "read"

    class Ended(selectors.DefaultSelector):
        def close(self):  # the call has read all it reads of its output
            read.touch()
            super().close()

    monkeypatch.setattr(selectors, "DefaultSelector", Ended)
    script = (
        f"sh -c 'exec >/dev/null 2>&1; echo $$ > {daemon}; exec sleep {2 * WAIT}' & "
        f"while [ ! -s {daemon} ]; do sleep 0.01; done; echo answer"
    )
    if first == "end":
        script += f"; exec >&-; while [ ! -e {read} ]; do sleep 0.01; done"
    try:
        with children.group(["sh", "-c", script], stdout=subprocess.PIPE) as child:
            if first == "exit":
                exited(child)
            assert child.communicate(timeout=WAIT) == (b"answer\n", None)
        pid, deadline = int(daemon.read_text()), time.monotonic() + 1
        while process.start_time(pid) is not None and time.monotonic() < deadline:
            time.sleep(0.05)
        assert process.start_time(pid) is not None, "the daemon was killed"
    finally:
        with contextlib.suppress(FileNotFoundError, ProcessLookupError):
            os.kill(int(daemon.read_text()), signal.SIGKILL)


@pytest.mark.parametrize("ended", ["answered", "time up", "watcher stop"])
@pytest.mark.parametrize("call", ["git", "checkout's git", "Orca call"])
def test_a_call_ends_on_time_though_a_detached_child_holds_its_output_and_kills_its_group(
    monkeypatch, fake_bin, tmp_path, capsys, call, ended
):
    # The call's leader starts a member of its group and a process that left the group (a transport's
    # `setsid` child, say), both holding its output. Answered, the call returns its answer as soon as its
    # leader exits, though the detached child writes on every 10 ms; cut short (its time up, or a watcher's
    # stop), it ends then (#134). Either way it never waits for the detached child to let go, and kills the
    # member. Cut short by a watcher's stop, whatever the call meets then is no failure of the tick, which
    # says nothing of it. The fake writes its member long before the call's 2 s are up: the time up, and the
    # stop that waits for it, come later. Only the time up comes within the row's bound; both children
    # outlive the call's bound and the row's wait for the member's end, so only the kill ends the member
    # within it.
    member, escaped, lasting = tmp_path / "member", tmp_path / "escaped", f"sleep {2 * WAIT}"
    detached = "sh -c 'while :; do echo held >&2; sleep 0.01; done'" if ended == "answered" else lasting
    said, answer = {
        "git": ("answered", "answered"),
        "checkout's git": ("https://github.com/kulmin/app.git", "kulmin/app"),
        "Orca call": ('{"ok": true, "result": {"answered": true}}', {"answered": True}),
    }[call]
    write_script(
        fake_bin / ("orca-ide" if call == "Orca call" else "git"),
        f"setsid {detached} & echo $! > {escaped}\n{lasting} & echo $! > {member}.new\n"
        f"mv {member}.new {member}\n" + (f"echo '{said}'" if ended == "answered" else "wait"),
    )
    bound = 2 if ended == "time up" else WAIT
    monkeypatch.setattr(gitrun, "GIT_WAIT", bound)
    monkeypatch.setattr(children, "cancelled", False)
    calls = {
        "git": lambda: gitrun.git("status", cwd=tmp_path),
        "checkout's git": lambda: remote_slug(tmp_path),
        "Orca call": lambda: orca.call(dict(os.environ), "orchestration", "check", own=True, timeout=bound),
    }

    def stop():  # once the call is under way, a signal whose handler cancels, as the watcher's does
        deadline = time.monotonic() + 10
        while not member.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        signal_self(signal.SIGUSR1)

    stopping = threading.Thread(target=stop)
    began = time.monotonic()
    try:
        if ended == "answered":
            assert calls[call]() == answer
        elif ended == "time up":
            with pytest.raises((refusals.Refusal, ProjectError, orca.Unanswered), match="answer"):
                calls[call]()
        else:
            signal.signal(signal.SIGUSR1, lambda *_: children.cancel())
            stopping.start()
            watch.attempt("inbox", calls[call])
            assert capsys.readouterr().err == ""
        assert time.monotonic() - began < 10
        pid, deadline = int(member.read_text()), time.monotonic() + WAIT
        while process.start_time(pid) is not None and time.monotonic() < deadline:
            time.sleep(0.05)
        try:  # its state, group and pending signals: did the kill reach it
            status = Path(f"/proc/{pid}/status").read_text()
        except OSError:  # it ended since the wait's last look
            status = ""
        if process.start_time(pid) is not None:  # looked at after the read, so the status shown is a live one
            shown = re.findall(r"(?m)^(?:State|PPid|NSpgid|ShdPnd|SigPnd):.*$", status)
            raise AssertionError(f"the {call}'s member {pid} still runs after {WAIT} s: {shown}")
    finally:
        if stopping.is_alive():
            stopping.join()
        for held in (member, escaped):
            with contextlib.suppress(FileNotFoundError, ProcessLookupError):
                os.kill(int(held.read_text()), signal.SIGKILL)
