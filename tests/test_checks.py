import contextlib
import errno
import io
import itertools
import json
import os
import re
import resource
import select
import signal
import subprocess
import sys
import threading
import time
import types
from contextlib import closing

import pytest
from helpers import ADOPT, CHECKOUT, TIMEOUT, declare, soon, steward, transitions, write_script

from steward import cache, checks, children, eventread, events, gitrun, process, renewal, watch, watchcmd
from steward.log import CUT, ERROR_BYTES

WAITID = getattr(os, "waitid", None)  # Linux's; macOS's Python has none


def ticks(root, runs, until, what):
    """Tick the runner in this process, as `steward watch checks` would, until `until()` holds after one."""

    def ticked():
        checks._tick(root, runs.environ, 0.05, runs)
        return until()

    soon(ticked, what)


def exited(child):
    """Wait until the runner's own look sees `child`, a run's leader, exited, which leaves it unreaped."""
    soon(lambda: checks._exited(child), "exit of the run's leader")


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


@pytest.fixture(autouse=True)
def own_process(monkeypatch):
    """Each test's runner keeps nothing of another's, as each has a process of its own."""
    monkeypatch.setattr(renewal, "KEPT", {})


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


def test_a_check_alerts_once_as_it_fails_and_clears_once_as_it_recovers_across_a_restart(project, watching):
    # It reads stdin to its end: one inherited from the watcher, a pipe this test holds open, would hang it.
    flip = "echo run >> runs\ncat >/dev/null\n"
    flip += "if [ -e down ]; then printf '\\n  down: db unreachable\\nmore\\n'; exit 3; fi\n"
    # It could not tell (#663): its own ssh timed out, which says nothing of the target's health
    flip += "if [ -e unreachable ]; then echo 'cannot check: TimeoutExpired'; exit 2; fi"
    write_script(project / "flip.sh", flip)
    write_script(project / "other.sh", "echo other is down; exit 1")
    declare(project, ("flip", "g", "flip.sh", 1, 5), ("other", "h", "other.sh", 1, 5))
    (project / "down").touch()

    def watchers():
        report = json.loads(steward("doctor", "--json", cwd=project).stdout)
        return next(check["detail"] for check in report["checks"] if check["name"] == "watchers")

    def failing(section="Failing checks"):
        section = steward("now", cwd=project).stdout.split(f"{section}\n")[1].splitlines()
        shown = itertools.takewhile(lambda line: line.startswith("  "), section)
        return [
            re.fullmatch(r"  (\S+)  since .+?: (.*)", line).groups() for line in shown if line != "  none"
        ]

    def runs():
        return len((project / "runs").read_text().splitlines())

    def quiet(watcher):
        """The watcher prints nothing for flip's runs from now on: once the third of them has started, the
        tick that judged the first has printed (a tick judges, starts what is due, then prints), as has every
        tick since the other group's line. Ordered by runs, never timed (#561)."""
        ran = runs()
        soon(lambda: runs() >= ran + 3, "three more runs of flip")
        watcher.quiet(0)

    names = "checks g, checks h, expectations, github, inbox, lanes, restart, sync, tool"
    assert watchers() == f"not running: {names}; {ADOPT}"
    first = watching("checks g", project, interval=0.2, stdin=subprocess.PIPE)
    other = watching("checks h", project, interval=0.2)
    assert first.line() == "START checks g -"
    assert first.line() == "ALERT flip down: db unreachable"
    assert other.line() == "START checks h -"
    assert other.line() == "ALERT other other is down"
    assert "checks g, checks h" not in watchers()
    quiet(first)  # each further failure alerts no more, and the other group's line is not this runner's
    first.stop()
    first.process.stdin.close()
    assert failing() == [("flip", "down: db unreachable"), ("other", "other is down")]  # no runner for g

    again = watching("checks g", project, interval=0.2)
    assert re.fullmatch(r"START checks g [0-9A-Z]{26}", again.line())
    quiet(again)  # it reads what it last said from its events: still failing, so nothing to say
    (project / "unreachable").touch()  # failing, then unable to check: told apart
    (project / "down").unlink()
    assert again.line() == "UNCHECKED flip cannot check: TimeoutExpired"
    assert failing() == [("other", "other is down")]
    assert failing("Unchecked checks") == [("flip", "cannot check: TimeoutExpired")]
    quiet(again)  # each further run unable to check says no more
    (project / "unreachable").unlink()
    assert again.line() == "CLEAR flip"
    assert failing("Unchecked checks") == []
    again.stop()
    other.stop()
    said = transitions(project)
    assert [row for row in said if row[0] == "check:flip"] == [
        ("check:flip", "check.alert", "down: db unreachable"),
        ("check:flip", "check.unable", "cannot check: TimeoutExpired"),
        ("check:flip", "check.clear", None),
    ]
    assert [row for row in said if row[0] == "check:other"] == [
        ("check:other", "check.alert", "other is down")
    ]
    toml = (project / "project.toml").read_text()
    (project / "project.toml").write_text(toml[: toml.index('\n[[checks]]\nname = "other"')])
    assert failing() == []  # no runner clears a check the owner no longer declares


def test_a_runner_takes_one_declared_group_and_only_a_group_watcher_takes_one(project):
    declare(project, ("api", "g", "api.sh", 60, 5))
    empty = steward("watch", "checks", "nope", cwd=project)
    assert (empty.returncode, empty.stdout) == (1, "")
    assert "project.toml declares no check in the group nope" in empty.stderr
    assert not (cache.monitors_dir(project) / "checks nope.lock").exists()
    assert steward("watch", "checks", cwd=project).returncode == 2
    assert steward("watch", "inbox", "g", cwd=project).returncode == 2


def test_a_runner_prints_its_groups_line_past_one_nested_deeper_than_sqlite_reads(project):
    # A lane on this host may append a line under MAX_LINE that SQLite's JSON functions refuse as too deep:
    # chosen by them, every tick of the group raised there and its cursor never moved past it.
    environ = dict(os.environ)
    data = {"check": "api", "group": "g", "text": "down"}
    real = events.append(
        project, "check.alert", actor="monitor:checks", subject="check:api", data=data, environ=environ
    )
    forged = {**real, "id": events.ulid(0), "hlc": "1000000000000-0000", "subject": "check:x"}
    del forged["data"]  # written as text, as a decoder may refuse to read it as deep as SQLite refuses
    deep = '"data": {"check": "x", "group": "h", "deep": ' + "[" * 1100 + "]" * 1100 + "}"
    with next((eventread.log_dir(project) / real["host"]).glob("*.jsonl")).open("a") as log:
        log.write(json.dumps(forged)[:-1] + ", " + deep + "}\n")
    monitor = {"host": real["host"], "cursor": None}
    file = cache.monitors_dir(project) / "checks g.json"
    with contextlib.redirect_stdout(io.StringIO()) as printed:
        watchcmd._emit(project, watch.WATCHERS["checks"], "monitor:checks", "g", monitor, file, lambda: False)
    assert printed.getvalue() == "ALERT api down\n"


def test_a_runners_cursor_passes_another_groups_lines_so_a_tick_reads_only_new_ones(project):
    # Left before another group's line, a healthy group's every tick read all the others' lines again (#397)
    environ = dict(os.environ)

    def alert(check, group):
        data = {"check": check, "group": group, "text": "down"}
        subject = f"check:{check}"
        return events.append(
            project, "check.alert", actor="monitor:checks", subject=subject, data=data, environ=environ
        )

    own, other = alert("api", "g"), alert("x", "h")
    monitor = {"host": own["host"], "cursor": None, "last_event": None}
    file = cache.monitors_dir(project) / "checks g.json"
    with contextlib.redirect_stdout(io.StringIO()) as printed:
        watchcmd._emit(project, watch.WATCHERS["checks"], "monitor:checks", "g", monitor, file, lambda: False)
    assert printed.getvalue() == "ALERT api down\n"
    assert monitor["cursor"] == [other["hlc"], other["host"], other["id"]]
    assert monitor["last_event"] == own["id"]  # START names the last line it printed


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


def test_a_check_that_cannot_start_is_unable_to_check_with_its_reason_and_never_ends_the_runner(
    project, watching
):
    write_script(project / "down.sh", "echo down; exit 1")
    declare(project, ("down", "g", "down.sh", 60, 5), ("unopened", "h", "down.sh", 60, 5))
    # a runner whose own hard limit on a file's size is 1 MiB, as under systemd's LimitFSIZE
    limited = "import os, resource, sys\nresource.setrlimit(resource.RLIMIT_FSIZE, (2**20, 2**20))\n"
    limited += "os.execv(sys.argv[1], sys.argv[1:])"
    runner = watching(
        "checks g", project, launcher=(sys.executable, "-c", limited, str(CHECKOUT / "bin" / "steward"))
    )
    assert runner.line() == "START checks g -"
    assert runner.line() == "ALERT down down"
    runner.stop()
    # a runner out of file descriptors: one left, which project.toml's read takes and gives back
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    taken = [os.open(os.devnull, os.O_RDONLY)]
    resource.setrlimit(resource.RLIMIT_NOFILE, (taken[0] + 16, hard))
    try:
        with contextlib.suppress(OSError):
            while True:
                taken.append(os.open(os.devnull, os.O_RDONLY))
        os.close(taken.pop())
        runs = checks.Runs(project, "h", dict(os.environ))
        checks._tick(project, dict(os.environ), 0.05, runs)
    finally:
        for fd in taken:
            os.close(fd)
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
    with closing(runs):
        checks._tick(project, dict(os.environ), 0.05, runs)  # which writes it
    assert transitions(project) == [
        ("check:down", "check.alert", "down"),
        ("check:unopened", "check.unable", "cannot run: [Errno 24] Too many open files"),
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


def test_a_check_is_judged_by_its_own_exit_while_the_runner_waits_on_the_cache(project):
    write_script(project / "down.sh", "echo down; exit 1")
    # past any pipe's buffer, once the runner waits
    write_script(project / "verbose.sh", "sleep 0.5\nhead -c 300000 /dev/zero\ntouch said")
    declare(project, ("down", "g", "down.sh", 60, 5), ("verbose", "g", "verbose.sh", 60, 2))
    cache.refresh(project).close()
    hold = "import sqlite3, sys, time\nc = sqlite3.connect(sys.argv[1], isolation_level=None)\n"
    hold += "c.execute('BEGIN IMMEDIATE')\nprint('held', flush=True)\ntime.sleep(3)"
    with closing(checks.Runs(project, "g", dict(os.environ))) as runs:
        checks._tick(project, dict(os.environ), 0.05, runs)
        exited(runs.started["down"].child)
        holder = subprocess.Popen(
            [sys.executable, "-c", hold, str(cache.path(project))], stdout=subprocess.PIPE, text=True
        )
        try:
            assert holder.stdout.readline() == "held\n"  # another process's lock on the cache, for 3 s
            began = time.monotonic()
            checks._tick(project, dict(os.environ), 0.05, runs)  # judges down, waiting on that lock
            assert time.monotonic() - began > 2
            checks._tick(project, dict(os.environ), 0.05, runs)
        finally:
            holder.terminate()
            holder.wait()
    assert transitions(project) == [("check:down", "check.alert", "down")]  # verbose exited 0, past its 2 s
    assert (project / "said").exists()


def test_a_summary_shows_no_secret_fits_one_event_and_a_check_that_cannot_run_is_unable_to_check(project):
    token = "ghp_" + "a1B2" * 9
    write_script(project / "leak.sh", f"echo 'login failed for {token}'; exit 1")
    write_script(project / "long.sh", "printf '%03000d\\n' 0; exit 1")
    write_script(project / "cut.sh", f"printf '%04061d {token}\\n' 0; exit 1")  # the 4 KB bound cuts it
    declare(project, ("leak", "g", "leak.sh", 60, 5), ("long", "g", "long.sh", 60, 5))
    write_script(
        project / "split.sh", "printf -- '-----BEGIN RSA PRIVATE\\nKEY-----\\n'; exit 1"
    )  # a line's cut
    declare(project, ("missing", "g", "missing.sh", 60, 5), ("cut", "g", "cut.sh", 60, 5))
    declare(project, ("split", "g", "split.sh", 60, 5))
    # lines that end in a carriage return alone, past the bound
    progress = "while [ $i -lt 600 ]; do printf 'progress %d\\r' $i; i=$((i+1)); done"
    write_script(project / "cr.sh", f"printf 'error: db down\\r'\ni=0\n{progress}\nexit 1")
    declare(project, ("cr", "g", "cr.sh", 60, 5))
    # a first line that ends at the 4 KB bound exactly, its line break the bound's last byte
    write_script(
        project / "edge.sh",
        "printf '%04000d' 0 | tr 0 '\\n'\nprintf '%095d\\n' 0 | tr 0 y\necho more\nexit 1",
    )
    declare(project, ("edge", "g", "edge.sh", 60, 5))
    with closing(checks.Runs(project, "g", dict(os.environ))) as runs:
        ticks(project, runs, lambda: not runs.started, "every run's end")
    said = {subject: text for subject, _, text in transitions(project)}
    kinds = {subject: kind for subject, kind, _ in transitions(project)}
    assert said.keys() == {
        "check:leak",
        "check:long",
        "check:missing",
        "check:cut",
        "check:split",
        "check:cr",
        "check:edge",
    }
    assert said["check:cr"] == "error: db down"
    assert said["check:edge"] == "y" * 95
    assert token[:8] not in said["check:leak"] and "withheld" in said["check:leak"]
    assert said["check:cut"] == "exited with status 1"
    assert "PRIVATE" not in said["check:split"] and "withheld" in said["check:split"]
    assert len(said["check:long"].encode()) <= ERROR_BYTES and CUT in said["check:long"]
    assert said["check:missing"].startswith("cannot run: ") and "missing.sh" in said["check:missing"]
    assert kinds.pop("check:missing") == "check.unable" and set(kinds.values()) == {"check.alert"}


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


def test_an_outcome_a_busy_cache_holds_back_is_written_once_at_the_next_tick_or_at_the_stop(
    project, monkeypatch, capsys
):
    write_script(project / "down.sh", "if [ -e up ]; then exit 0; fi\necho down; exit 1")
    declare(project, ("down", "g", "down.sh", 60, 5))
    refresh, busy = cache.refresh, []

    def refreshing(*args, **options):
        if busy:
            raise busy.pop()
        return refresh(*args, **options)

    def held_back(runs, times):
        runs.due.clear()  # each runner's process starts with none
        checks._tick(project, dict(os.environ), 0.05, runs)
        exited(runs.started["down"].child)
        busy[:] = [cache.Busy("the cache was locked by another process")] * times
        with pytest.raises(cache.Busy):
            checks._tick(project, dict(os.environ), 0.05, runs)

    monkeypatch.setattr(cache, "refresh", refreshing)
    with closing(checks.Runs(project, "g", dict(os.environ))) as runs:
        held_back(runs, 1)
        checks._tick(project, dict(os.environ), 0.05, runs)
        checks._tick(project, dict(os.environ), 0.05, runs)
    assert transitions(project) == [("check:down", "check.alert", "down")]
    (project / "up").touch()
    with closing(checks.Runs(project, "g", dict(os.environ))) as runs:
        held_back(runs, 1)  # and the runner stops: its close writes it
    assert transitions(project)[1:] == [("check:down", "check.clear", None)]
    (project / "up").unlink()
    capsys.readouterr()
    with closing(checks.Runs(project, "g", dict(os.environ))) as runs:
        held_back(runs, 2)  # busy at the stop too: said, and lost
    assert "steward watch checks g: down: " in capsys.readouterr().err
    assert len(transitions(project)) == 2
