"""A check's run as the runner keeps it (`checks.Runs`): its start, interval and timeout, the kill of its
group, its output read to its end, and how the runner hears of its exit, by Linux's `waitid` or macOS's
kqueue, or not at all."""

import contextlib
import errno
import os
import resource
import select
import signal
import sys
import threading
import time
import types
from contextlib import closing

import checkfixtures
import pytest
from checkfixtures import declare, exited, ticks, transitions
from helpers import TIMEOUT, soon
from systemfixtures import write_script

from steward import checks, children, gitrun, process

# Each test's runner keeps nothing of another's (`checkfixtures.own_process`)
own_process = checkfixtures.own_process


WAITID = getattr(os, "waitid", None)  # Linux's; macOS's Python has none


class Kqueue:
    """`select.kqueue` as the runner uses it on macOS, for a system without one, from Linux's `waitid`: it
    takes a descriptor, as a kqueue does, says NOTE_EXIT for a watched process once it has exited, and
    refuses with ESRCH to watch one that already has, as XNU refuses a zombie."""

    def __init__(self):
        self.fd, self.watched = os.open(os.devnull, os.O_RDONLY), []

    def close(self):
        os.close(self.fd)

    def control(self, changes, most, timeout=None):
        def gone(pid):
            return WAITID(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None

        for change in changes or ():
            if gone(change.ident):
                raise ProcessLookupError(errno.ESRCH, os.strerror(errno.ESRCH))
            self.watched.append(change.ident)
        return [pid for pid in self.watched if gone(pid)][:most]


@pytest.fixture(params=["waitid", "kqueue"])
def tell(request, monkeypatch):
    """How the runner hears of a leader's exit: Linux's `waitid`, or macOS's kqueue, the real one where
    there is one, else `Kqueue`."""
    if request.param == "waitid" and WAITID is None:
        pytest.skip("no os.waitid here, as on macOS")
    if request.param == "kqueue":
        monkeypatch.delattr(os, "waitid", raising=False)
        if not hasattr(select, "kqueue"):
            monkeypatch.setattr(select, "kqueue", Kqueue, raising=False)
            monkeypatch.setattr(
                select, "kevent", lambda ident, *_: types.SimpleNamespace(ident=ident), raising=False
            )
            for name in ("KQ_FILTER_PROC", "KQ_EV_ADD", "KQ_NOTE_EXIT"):
                monkeypatch.setattr(select, name, 0, raising=False)


def test_a_hung_check_delays_no_other_its_interval_spaces_its_starts_and_its_timeout_kills_its_group(
    project, monkeypatch
):
    # each child outlives soon's bound, so only the runner's kill of its group ends it in time
    write_script(project / "hung.sh", f"sleep {3 * TIMEOUT} &\necho $! > child.pid\nwait")
    write_script(project / "fast.sh", "pwd >> fast.runs")
    write_script(project / "left.sh", f"sleep {3 * TIMEOUT} &\necho $! > left.pid\necho gone; exit 1")
    declare(project, ("hung", "g", "hung.sh", 60, 5), ("fast", "g", "fast.sh", 1, 5))
    declare(project, ("left", "g", "left.sh", 60, 5))
    # the runner's clock, which only the row moves: each start and timeout comes at the tick it sets (#561)
    now = 1000.0
    monkeypatch.setattr(checks, "time", types.SimpleNamespace(monotonic=lambda: now))
    pids = []

    def read(name):
        path = project / name
        return path.read_text() if path.exists() else ""

    def gone(pid):  # killed, then reaped
        return process.start_time(pid) is None

    try:
        with closing(checks.Runs(project, "g", dict(os.environ))) as runs:
            written = ("child.pid", "left.pid")
            ended = ("fast", "left")
            ticks(
                project,
                runs,
                lambda: (
                    all(read(name).endswith("\n") for name in written) and not runs.started.keys() & ended
                ),
                "both pids and the ends of fast and left",
            )
            pids = [int(read(name)) for name in written]
            assert transitions(project) == [("check:left", "check.alert", "gone")]
            soon(lambda: gone(pids[1]), "end of what the exited check left holding its output")
            now = 1000.99
            checks._tick(project, runs.environ, 0.05, runs)
            assert "fast" not in runs.started  # not before its interval has passed since its start
            now = 1001.0
            ticks(project, runs, lambda: len(read("fast.runs").splitlines()) == 2, "fast's second run")
            assert "hung" in runs.started  # fast ran again while the hung one runs
            assert read("fast.runs").splitlines() == [str(project)] * 2  # in the root
            now = 1004.99
            checks._tick(project, runs.environ, 0.05, runs)
            assert "hung" in runs.started  # not before its timeout
            now = 1005.0
            ticks(project, runs, lambda: "hung" not in runs.started, "hung's timeout")
        assert transitions(project)[1:] == [("check:hung", "check.alert", "timed out after 5 s")]
        soon(lambda: gone(pids[0]), "end of the hung check's child at its timeout")
    finally:
        for pid in pids:
            if not gone(pid):
                with contextlib.suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGKILL)


def test_nothing_the_runner_adds_changes_what_a_check_may_do_and_its_output_is_read_to_its_end(project):
    # 5 MB into a file of its own, as a check's database or log grows, then exit 0: ok
    write_script(
        project / "big.sh", "set -e\nhead -c 5000000 /dev/zero > big.bin\ntest $(wc -c < big.bin) = 5000000"
    )
    write_script(
        project / "reopen.sh", "echo db down\necho extra > /dev/stdout\nexit 1"
    )  # reopens its output
    write_script(
        project / "flood.sh", "echo flood summary\nhead -c 3000000 /dev/zero\nexit 1"
    )  # past any pipe's
    declare(project, ("big", "g", "big.sh", 60, 5), ("reopen", "g", "reopen.sh", 60, 5))
    declare(project, ("flood", "g", "flood.sh", 60, 5))
    # a daemon of its own session, which keeps the output open for 10 s after the check exits
    hold = 'import os, time; os.setsid(); open("held.pid", "w").write(str(os.getpid())); time.sleep(10)'
    write_script(
        project / "held.sh",
        f"{sys.executable} -c '{hold}' &\nwhile [ ! -s held.pid ]; do sleep 0.1; done\nexit 1",
    )
    declare(project, ("held", "g", "held.sh", 60, 5))
    threads = threading.active_count()
    try:
        with closing(checks.Runs(project, "g", dict(os.environ))) as runs:
            began = time.monotonic()
            ticks(project, runs, lambda: not runs.started, "every run's end")  # each ran to its end
            assert time.monotonic() - began < 4, "a tick waited for what holds a run's output"
        assert threading.active_count() == threads  # each reader ended with its run
    finally:
        with contextlib.suppress(OSError, ValueError):
            os.kill(int((project / "held.pid").read_text()), signal.SIGKILL)
    assert sorted(transitions(project)) == [
        ("check:flood", "check.alert", "flood summary"),
        ("check:held", "check.alert", "exited with status 1"),
        ("check:reopen", "check.alert", "db down"),
    ]


def test_a_check_started_beside_a_git_s_start_never_keeps_the_git_s_heap_bound(project):
    # The runner reads the lease beside its ticks, and each git of that read starts within its heap bound, set
    # on steward's own process for that start (`gitrun.bounded`): a check started then would keep it for its
    # whole run, and one that needs more memory fail (#663). So each start waits for the bound's restore.
    write_script(project / "limit.sh", "ulimit -d > limit")
    declare(project, ("limit", "g", "limit.sh", 60, 5))
    entered, started = threading.Event(), threading.Event()

    def git_start():
        with gitrun.bounded():
            entered.set()
            started.wait(0.5)  # a git's start, which ends once the check has started, or half a second on

    beside = threading.Thread(target=git_start)
    beside.start()
    entered.wait(TIMEOUT)
    with closing(checks.Runs(project, "g", dict(os.environ))) as runs:
        checks._tick(project, runs.environ, 0.05, runs)  # starts the run
        started.set()
        ticks(project, runs, lambda: not runs.started, "the run's end")
    beside.join()
    own = resource.getrlimit(resource.RLIMIT_DATA)[0]
    assert (project / "limit").read_text().split() == [
        "unlimited" if own == resource.RLIM_INFINITY else str(own // 1024)
    ]


def test_a_run_whose_exit_the_runner_cannot_tell_out_of_descriptors_runs_on_to_its_own_verdict(project, tell):
    write_script(project / "slow.sh", "sleep 1\necho slow is down; exit 1")
    declare(project, ("slow", "g", "slow.sh", 60, 30))
    with closing(checks.Runs(project, "g", dict(os.environ))) as runs:
        checks._tick(project, runs.environ, 0.05, runs)
        # out of file descriptors, none left
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        taken = [os.open(os.devnull, os.O_RDONLY)]
        resource.setrlimit(resource.RLIMIT_NOFILE, (taken[0] + 16, hard))
        try:
            with contextlib.suppress(OSError):
                while True:
                    taken.append(os.open(os.devnull, os.O_RDONLY))
            told = checks._exited(runs.started["slow"].child)
        finally:
            for fd in taken:
                os.close(fd)
            resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
        assert told is False  # it still runs: not killed, not judged
        ticks(project, runs, lambda: not runs.started, "slow's end")
    assert transitions(project) == [("check:slow", "check.alert", "slow is down")]


def test_a_runner_that_can_tell_no_exit_still_times_runs_out_and_judges_each_at_its_end(project, monkeypatch):
    write_script(project / "quick.sh", "echo quick is down; exit 1")
    write_script(project / "hung.sh", "sleep 30")
    write_script(project / "ok.sh", "exit 0")
    declare(project, ("quick", "g", "quick.sh", 60, 30), ("hung", "g", "hung.sh", 60, 1))
    declare(project, ("ok", "g", "ok.sh", 60, 1))

    def failing():
        raise OSError(errno.EMFILE, os.strerror(errno.EMFILE))

    with monkeypatch.context() as mac:  # a Mac on which the kernel's exit notice never answers
        mac.delattr(os, "waitid", raising=False)
        mac.setattr(select, "kqueue", failing, raising=False)
        with closing(checks.Runs(project, "g", dict(os.environ))) as runs:
            ticks(
                project, runs, lambda: not {"hung", "ok"} & runs.started.keys(), "the timeouts of hung and ok"
            )
            assert list(runs.started) == ["quick"]  # exited, but never told: not killed, not judged
    assert transitions(project) == [  # ok, killed at its timeout, is judged by its own exit 0
        ("check:hung", "check.alert", "timed out after 1 s"),
        ("check:quick", "check.alert", "quick is down"),  # by its status, at the runner's end
    ]


def test_a_runs_group_is_signalled_only_while_its_leader_is_unreaped(project, monkeypatch, tell):
    write_script(project / "done.sh", "exit 0")
    write_script(project / "hung.sh", "sleep 30")
    write_script(project / "slow.sh", "sleep 30")
    declare(project, ("done", "g", "done.sh", 60, 5), ("hung", "g", "hung.sh", 60, 1))
    declare(project, ("slow", "g", "slow.sh", 60, 30))
    killpg, signalled, leaders = os.killpg, {}, {}

    def spied(pgid, number):  # whether its leader, steward's child, is unreaped: so its number is its group's
        leader = leaders.get(pgid)  # Popen records each reap it makes
        signalled[pgid] = signalled.get(pgid, True) and leader is not None and leader.returncode is None
        killpg(pgid, number)

    with monkeypatch.context() as spying, closing(checks.Runs(project, "g", dict(os.environ))) as runs:
        spying.setattr(os, "killpg", spied)
        checks._tick(project, runs.environ, 0.05, runs)
        leaders.update((run.child.pid, run.child) for run in runs.started.values())
        ticks(project, runs, lambda: not {"done", "hung"} & runs.started.keys(), "the ends of done and hung")
    assert signalled == dict.fromkeys(leaders, True)  # each run's end: exited, timed out, in flight
    assert transitions(project) == [("check:hung", "check.alert", "timed out after 1 s")]


@pytest.mark.parametrize("stop", ["in-a-tick", "between-ticks", "none"])
def test_the_runners_end_judges_each_run_that_ended_on_its_own_and_none_it_killed(project, monkeypatch, stop):
    write_script(project / "slow.sh", "sleep 30")
    write_script(project / "quick.sh", "echo quick is down; exit 1")
    write_script(project / "oom.sh", "kill -9 $$")  # its own SIGKILL, as the OOM killer's
    declare(project, ("slow", "g", "slow.sh", 60, 30), ("quick", "g", "quick.sh", 60, 30))
    declare(project, ("oom", "g", "oom.sh", 60, 30))
    monkeypatch.setattr(children, "cancelled", False)  # which `cancel` sets for good
    with closing(checks.Runs(project, "g", dict(os.environ))) as runs:
        checks._tick(project, dict(os.environ), 0.05, runs)
        quick, slow, oom = (runs.started[name].child for name in ("quick", "slow", "oom"))
        exited(quick)  # on its own
        exited(oom)
        if stop != "none":  # else the watcher ends without one, as when its reader is gone
            children.cancel()  # a stop's, as the runner's SIGTERM handler calls it
            exited(slow)  # killed
        if stop == "in-a-tick":
            checks._tick(project, dict(os.environ), 0.05, runs)
    said = [("check:quick", "check.alert", "quick is down")]
    if stop == "none":  # after a stop, its kill and a run's own SIGKILL are one status: not judged
        said.append(("check:oom", "check.alert", "exited with status -9"))
    assert transitions(project) == said
