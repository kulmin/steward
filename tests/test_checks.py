import contextlib
import itertools
import json
import os
import re
import signal
import subprocess
import time
import tracemalloc
from contextlib import closing

import pytest
from helpers import steward, write_script

from steward import cache, checks, process
from steward.plain import CUT, ERROR_BYTES


def declare(root, *entries):
    """Append a `[[checks]]` entry to project.toml for each (name, group, script, interval, timeout)."""
    with (root / "project.toml").open("a") as file:
        for name, group, script, interval, timeout in entries:
            file.write(
                f'\n[[checks]]\nname = "{name}"\ngroup = "{group}"\ncommand = ["./{script}"]\n'
                f"interval = {interval}\ntimeout = {timeout}\n"
            )


def transitions(root):
    with closing(cache.refresh(root)) as connection:
        rows = connection.execute(
            "SELECT subject, kind, text FROM events WHERE kind LIKE 'check.%' ORDER BY hlc, host, id"
        )
        return [tuple(row) for row in rows]


def ticks(root, runs, seconds):
    """Tick the runner in this process for `seconds`, as `steward watch checks` would; the most memory that
    `tracemalloc` saw held between two ticks, while it traces."""
    deadline, held = time.monotonic() + seconds, 0
    while time.monotonic() < deadline:
        checks._tick(root, dict(os.environ), 0.05, runs)
        held = max(held, tracemalloc.get_traced_memory()[0])
        time.sleep(0.05)
    return held


def test_a_check_alerts_once_as_it_fails_and_clears_once_as_it_recovers_across_a_restart(project, watching):
    # It reads stdin to its end: one inherited from the watcher, a pipe this test holds open, would hang it.
    flip = "echo run >> runs\ncat >/dev/null\n"
    flip += "if [ -e down ]; then printf '\\n  down: db unreachable\\nmore\\n'; exit 3; fi"
    write_script(project / "flip.sh", flip)
    write_script(project / "other.sh", "echo other is down; exit 1")
    declare(project, ("flip", "g", "flip.sh", 1, 5), ("other", "h", "other.sh", 1, 5))
    (project / "down").touch()

    def watchers():
        report = json.loads(steward("doctor", "--json", cwd=project).stdout)
        return next(check["detail"] for check in report["checks"] if check["name"] == "watchers")

    def failing():
        section = steward("now", cwd=project).stdout.split("Failing checks\n")[1].splitlines()
        shown = itertools.takewhile(lambda line: line.startswith("  "), section)
        return [
            re.fullmatch(r"  (\S+)  since .+?: (.*)", line).groups() for line in shown if line != "  none"
        ]

    def runs():
        return len((project / "runs").read_text().splitlines())

    assert watchers() == (
        "not running: checks g, checks h, expectations, github, inbox, lanes; "
        "arm each as a Monitor (`steward watch <name>`)"
    )
    first = watching("checks g", project, interval=0.2, stdin=subprocess.PIPE)
    other = watching("checks h", project, interval=0.2)
    assert first.line() == "START checks g -"
    assert first.line() == "ALERT flip down: db unreachable"
    assert other.line() == "START checks h -"
    assert other.line() == "ALERT other other is down"
    assert "checks g, checks h" not in watchers()
    ran = runs()
    first.quiet(2.5)  # each further failure alerts no more, and the other group's line is not this runner's
    assert runs() >= ran + 2
    first.stop()
    first.process.stdin.close()
    assert failing() == [("flip", "down: db unreachable"), ("other", "other is down")]  # no runner for g

    again = watching("checks g", project, interval=0.2)
    assert re.fullmatch(r"START checks g [0-9A-Z]{26}", again.line())
    ran = runs()
    again.quiet(2.5)  # it reads what it last said from its events: still failing, so nothing to say
    assert runs() >= ran + 2
    (project / "down").unlink()
    assert again.line() == "CLEAR flip"
    assert failing() == [("other", "other is down")]
    again.stop()
    other.stop()
    said = transitions(project)
    assert [row for row in said if row[0] == "check:flip"] == [
        ("check:flip", "check.alert", "down: db unreachable"),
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


def test_a_hung_check_delays_no_other_and_its_timeout_kills_its_whole_group(project):
    write_script(project / "hung.sh", "sleep 60 &\necho $! > child.pid\nwait")
    write_script(project / "fast.sh", "pwd >> fast.runs")
    write_script(project / "left.sh", "sleep 60 &\necho $! > left.pid\necho gone; exit 1")
    declare(project, ("hung", "g", "hung.sh", 60, 3), ("fast", "g", "fast.sh", 1, 5))
    declare(project, ("left", "g", "left.sh", 60, 5))
    pids = []

    def gone(pid):  # killed, then reaped
        deadline = time.monotonic() + 5
        while process.start_time(pid) is not None and time.monotonic() < deadline:
            time.sleep(0.05)
        return process.start_time(pid) is None

    try:
        with closing(checks.Runs(project, "g")) as runs:
            ticks(project, runs, 0.5)
            pids = [int((project / f"{name}.pid").read_text()) for name in ("child", "left")]
            ticks(project, runs, 2.0)
            assert len((project / "fast.runs").read_text().splitlines()) >= 2  # while the hung one runs
            assert transitions(project) == [("check:left", "check.alert", "gone")]
            assert gone(pids[1]), "what the exited check left holding its output outlived it"
            ticks(project, runs, 1.2)
        started = (project / "fast.runs").read_text().splitlines()
        assert 3 <= len(started) <= 5 and set(started) == {str(project)}  # every second, in the root
        assert transitions(project)[1:] == [("check:hung", "check.alert", "timed out after 3 s")]
        assert gone(pids[0]), "the hung check's child outlived its timeout"
    finally:
        for pid in pids:
            if process.start_time(pid) is not None:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGKILL)


def test_a_check_that_floods_its_output_holds_only_its_summary_in_memory_and_is_judged_by_its_exit(project):
    write_script(project / "flood.sh", "echo flood summary\nexec yes 0123456789abcdef0123456789abcdef")
    write_script(project / "verbose.sh", "head -c 3000000 /dev/zero | tr '\\0' x\necho\ntouch said")
    declare(project, ("flood", "g", "flood.sh", 60, 2), ("verbose", "g", "verbose.sh", 60, 2))
    tracemalloc.start()
    try:
        with closing(checks.Runs(project, "g")) as runs:
            held = ticks(project, runs, 3.0)  # a tick reads all it can, which it drops at once
    finally:
        tracemalloc.stop()
    assert (project / "said").exists()  # all 3 MB, read well within its timeout
    assert transitions(project) == [("check:flood", "check.alert", "timed out after 2 s: flood summary")]
    assert held < 2**20, f"{held} bytes held for a check whose output floods"


def test_a_summary_shows_no_secret_fits_one_event_and_a_check_that_cannot_run_alerts(project):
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
    with closing(checks.Runs(project, "g")) as runs:
        ticks(project, runs, 1.5)
    said = {subject: text for subject, _, text in transitions(project)}
    assert said.keys() == {"check:leak", "check:long", "check:missing", "check:cut", "check:split"}
    assert token[:8] not in said["check:leak"] and "withheld" in said["check:leak"]
    assert said["check:cut"] == "exited with status 1"
    assert "PRIVATE" not in said["check:split"] and "withheld" in said["check:split"]
    assert len(said["check:long"].encode()) <= ERROR_BYTES and CUT in said["check:long"]
    assert said["check:missing"].startswith("cannot run: ") and "missing.sh" in said["check:missing"]


def test_a_run_a_stop_kills_is_never_judged(project, monkeypatch):
    write_script(project / "slow.sh", "sleep 30")
    declare(project, ("slow", "g", "slow.sh", 60, 30))
    monkeypatch.setattr(process, "cancelled", False)  # which `cancel` sets for good
    with closing(checks.Runs(project, "g")) as runs:
        ticks(project, runs, 0.2)
        pid = runs.started["slow"].child.pid
        process.cancel()  # a stop's, as the runner's SIGTERM handler calls it
        os.waitid(os.P_PID, pid, os.WEXITED | os.WNOWAIT)  # killed, not yet reaped
        with pytest.raises(process.Cancelled):
            checks._tick(project, dict(os.environ), 0.05, runs)
    assert transitions(project) == []


def test_an_outcome_a_busy_cache_holds_back_is_written_once_at_the_next_tick(project, monkeypatch):
    write_script(project / "down.sh", "echo down; exit 1")
    declare(project, ("down", "g", "down.sh", 60, 5))
    refresh, busy = cache.refresh, [cache.Busy("the cache was locked by another process")]

    def refreshing(*args, **options):
        if busy:
            raise busy.pop()
        return refresh(*args, **options)

    with closing(checks.Runs(project, "g")) as runs:
        checks._tick(project, dict(os.environ), 0.05, runs)
        runs.started["down"].child.wait()
        monkeypatch.setattr(cache, "refresh", refreshing)
        with pytest.raises(cache.Busy):
            checks._tick(project, dict(os.environ), 0.05, runs)
        checks._tick(project, dict(os.environ), 0.05, runs)
        checks._tick(project, dict(os.environ), 0.05, runs)
    assert transitions(project) == [("check:down", "check.alert", "down")]
