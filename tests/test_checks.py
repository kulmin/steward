"""What a check runner (`steward watch checks`, `checks`) says and records: an alert, a clear or unable to
check, once each, by group, a check's summary, and an outcome a busy cache holds back."""

import contextlib
import io
import itertools
import json
import os
import re
import resource
import subprocess
import sys
import time
from contextlib import closing

import checkfixtures
import pytest
from checkfixtures import declare, exited, ticks, transitions
from helpers import CHECKOUT, soon, steward
from systemfixtures import write_script
from wording import ADOPT

from steward import cache, checks, children, eventread, events, watch, watchcmd
from steward.log import CUT, ERROR_BYTES

# Each test's runner keeps nothing of another's (`checkfixtures.own_process`)
own_process = checkfixtures.own_process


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


def test_a_check_that_cannot_start_is_unable_to_check_with_its_reason_and_never_ends_the_runner(
    project, watching, monkeypatch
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
    # a runner out of file descriptors as it starts the run: descriptor 0 alone is allowed then, so one the
    # test process closes meanwhile makes no room (#792)
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    group = children.group

    def full(*args, **kwargs):
        resource.setrlimit(resource.RLIMIT_NOFILE, (1, hard))
        return group(*args, **kwargs)

    runs = checks.Runs(project, "h", dict(os.environ))
    try:
        with monkeypatch.context() as patched:  # the first tick's runs alone, so the limit stays restored
            patched.setattr(children, "group", full)
            checks._tick(project, dict(os.environ), 0.05, runs)
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
    with closing(runs):
        checks._tick(project, dict(os.environ), 0.05, runs)  # which writes it
    assert transitions(project) == [
        ("check:down", "check.alert", "down"),
        ("check:unopened", "check.unable", "cannot run: [Errno 24] Too many open files: '/dev/null'"),
    ]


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
    write_script(project / "leak.sh", f"printf '%s' 'login failed:\\n{token}'; exit 1")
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
