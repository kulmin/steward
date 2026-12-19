"""A watcher's own run, whatever it watches: one of each name at a time, its start, stop and file, the lines
it prints once each, and the relay that prints them for a Claude root. Watchers run as subprocesses, read line
by line with timeouts, with short ticks and the injected clock."""

import argparse
import contextlib
import io
import json
import os
import re
import select
import signal
import sqlite3
import subprocess
import sys
import time

import pytest
from helpers import (
    ADOPT,
    CHECKOUT,
    LATER,
    REMINDER,
    expect,
    logged,
    masked,
    on_host,
    owner_request,
    planted,
    report,
    signal_self,
    soon,
    steward,
    unbound,
    write_script,
)
from lanefixtures import Session

from steward import adopt, cache, environment, events, inbox, lanes, process, resume, watch
from steward import project as project_module
from steward.expect import tick as expectations_tick


@pytest.mark.parametrize("name", ["inbox", "github"])
def test_one_watcher_of_each_name_per_project(project, watching, name):
    # A drain's probe for a watcher holds the watcher's lock for an instant: a starting watcher waits it out.
    # The first is started with its stdin closed, whose number, 0, a file it opens then takes; by Python
    # itself, as an `env` may open another in its place
    closed = ("sh", "-c", 'exec "$0" "$@" <&-', sys.executable, CHECKOUT / "bin" / "steward")
    with watch.locked(
        cache.monitors_dir(project) / f"{name}.lock", top=events.local_dir(project), cause="held"
    ):
        first = watching(name, project, launcher=closed)
        time.sleep(0.8)  # past its start, within its retries (watch.PROBED)
    assert first.line() == f"START {name} -"
    second = watching(name, project)
    lines, errors = second.rest()
    assert (second.process.returncode, lines) == (1, []) and f"another `steward watch {name}` runs" in errors
    first.stop()


def test_a_watcher_a_root_arms_waits_for_the_lock_an_ending_one_still_holds_while_its_root_runs(
    project, watching
):
    # A re-arm never refuses for a watcher that is ending (#540): one whose root ended finishes its tick
    # first, and the inbox's pull may wait for minutes. A watcher a root arms waits for the lock as long, but
    # no longer than its root runs: one behind a lock held for good would outlive it.
    with watch.locked(
        cache.monitors_dir(project) / "lanes.lock", top=events.local_dir(project), cause="held"
    ):
        armed = watching(f"lanes --parent {os.getpid()}", project)
        root = subprocess.Popen(["sleep", "60"])
        orphaned = watching(f"lanes --parent {root.pid}", project)
        time.sleep(watch.PROBED + 1)
        assert armed.process.poll() is None and orphaned.process.poll() is None
        root.terminate()
        root.wait()
        assert orphaned.rest()[0] == [] and orphaned.process.returncode == 0  # never started
    assert armed.line() == "START lanes -"


def test_a_stop_mid_tick_prints_no_line_and_leaves_it_for_the_next_reader(project, monkeypatch, capsys):
    # Claude Code ends a Monitor by posting its expiry notice, then a SIGTERM, which may land mid-tick: a line
    # printed after it reaches no one. So neither the relay nor a watcher prints one once stopped, and each
    # leaves its cursor before it, for the next to print (#540).
    expect(project, "--what", "late", "--due", "1m")
    environ = {**os.environ, **LATER}
    expectations_tick(project, environ)
    cursor = cache.monitors_dir(project) / watch.RELAY
    cursor.write_text(json.dumps(["0", "", ""]))  # before every line
    refresh, refreshes = cache.refresh, []

    def stopping(root):
        refreshes.append(None)
        if len(refreshes) == 2:  # the tick's, after the relay's start read its own
            signal_self(signal.SIGTERM)
        return refresh(root)

    monkeypatch.setattr(cache, "refresh", stopping)
    monkeypatch.setattr(process, "cancelled", False)  # which the stop sets
    handlers = {number: signal.getsignal(number) for number in (signal.SIGTERM, signal.SIGINT)}
    try:
        assert watch.relay(project, environ, 0.05) == 0
    finally:
        for number, handler in handlers.items():
            signal.signal(number, handler)
    assert len(refreshes) == 2 and json.loads(cursor.read_text()) == ["0", "", ""]
    monitor = {"host": events.host_id(project, environ, create=False), "cursor": None}
    file = cache.monitors_dir(project) / "expectations.json"
    stopped = lambda: True  # noqa: E731
    watch._emit(project, watch.WATCHERS["expectations"], "monitor:expectations", None, monitor, file, stopped)
    assert capsys.readouterr().out == "" and monitor["cursor"] is None


def test_a_relay_starts_after_the_lines_a_codex_root_got_and_before_those_a_claude_root_s_relay_left(
    project, watching
):
    # A relay resumes at its cursor (#540), but a Codex root's watchers gave each line since its start as an
    # inbox entry (C5), which it drained: printed again, each would wake a Claude root for nothing to do. A
    # Claude root's relay may have left lines unprinted, which the next prints.
    environ = {**os.environ, **LATER}
    lines = []
    for agent, what in [("codex", "got"), ("claude", "left"), ("claude", "new")]:
        events.append(project, "root.started", actor="root", data={"agent": agent}, environ=environ)
        ident = expect(project, "--what", what, "--due", "1m")
        expectations_tick(project, environ)
        lines.append(f'OVERDUE {ident} "{what}" was due 2026-10-16T10:01:00.000Z')
    (cache.monitors_dir(project) / watch.RELAY).write_text(json.dumps(["0", "", ""]))  # an old relay's
    relay = watching("relay", project)
    assert [relay.line(), relay.line()] == lines[1:]
    relay.quiet()


def test_a_relay_whose_cwd_was_removed_stays_on_its_code(project, tmp_path, monkeypatch):
    # A start reads the cwd anew and refuses one that is gone (`cli._refusal`), so the relay goes over to new
    # code only while its cwd is there, never by the cwd its own start read (`working_dir`): it would die on
    # the next tool update, and the root lose its Monitor (#621).
    gone = tmp_path / "gone"
    gone.mkdir()
    monkeypatch.chdir(gone)
    monkeypatch.setattr(project_module, "CWD", gone)  # as `cli.main` read it
    monkeypatch.setenv("STEWARD_PROJECT", str(project))
    gone.rmdir()
    renewals = []
    monkeypatch.setattr(
        watch, "relay", lambda root, environ, interval, renewal: renewals.append(renewal) or 0
    )
    action = argparse.Namespace(
        watcher="relay", group=None, project=None, interval=None, wake=None, parent=None
    )
    assert watch.run(action) == 0
    with pytest.raises(FileNotFoundError):
        renewals[0].ready()


def test_a_claude_root_s_watchers_run_detached_and_its_one_relay_prints_their_lines_and_arms_stopped_ones(
    project, watching, fake_bin, tmp_path
):
    # A Claude Monitor ends at 30 minutes (#540): `steward root` arms the watchers of a Claude root as its
    # own children in sessions of their own, as for a Codex root, so they outlive the root's Monitor and end
    # with the root. Its one Monitor runs the relay, which prints each of their lines, OWNER too, never a
    # START, and takes no watcher's lock, so a re-arm is one call that wakes the root for nothing and never
    # refuses, and resumes after the last line it printed. A relay arms each watcher that stopped as it
    # starts, so the root brings one back itself. Doctor's watchers line names the watchers and the relay.
    quit_flag = tmp_path / "quit"
    write_script(fake_bin / "claude", f'while [ ! -e "{quit_flag}" ]; do sleep 0.05; done')
    names = watch.instances(project)
    reminded = owner_request(project)  # at T0, an hour before the root's clock: its first tick reminds
    # The suite's checkout is no repo of a project, which `watch tool` says once: here, before any relay
    resume._tick(project, {**os.environ, **LATER})

    def running():
        return [name for name in watch.instances(project) if watch.running(project, name)]

    def doctor():
        report = json.loads(steward("doctor", "--json", cwd=project).stdout)
        (line,) = (check for check in report["checks"] if check["name"] == "watchers")
        return line["status"], line["detail"]

    first = watching("relay", project)
    soon(lambda: watch.relaying(project), "the relay's lock")
    assert running() == []  # it takes no watcher's lock
    root = subprocess.Popen(
        [CHECKOUT / "bin" / "steward", "root"],
        cwd=project,
        env={**os.environ, **LATER},
        stderr=subprocess.PIPE,
    )
    try:
        soon(lambda: running() == names, "the root's watchers")
        assert doctor() == ("OK", f"{', '.join(names)} run detached; the relay runs")
        assert first.line() == f"OWNER {reminded} {REMINDER}"  # no START
        late = expect(project, "--what", "the gate", "--due", "30m")
        assert first.line() == f'OVERDUE {late} "the gate" was due 2026-10-16T10:30:00.000Z'
        first.stop()  # the Monitor ends, between ticks: the watchers run on
        assert running() == names
        assert doctor() == ("WARN", "no relay runs; arm it as your one Monitor (`steward watch relay`)")
        later = expect(project, "--what", "the merge", "--due", "20m")
        second, third = watching("relay", project), watching("relay", project)  # neither refuses
        merge = f'OVERDUE {later} "the merge" was due 2026-10-16T10:20:00.000Z'
        assert second.line() == third.line() == merge
        second.quiet()

        # A watcher that crashed, and a group of checks added since, run once the relay is armed again.
        crashed = json.loads((cache.monitors_dir(project) / "lanes.json").read_text())["pid"]
        os.kill(crashed, signal.SIGKILL)
        write_script(project / "ok.sh", "exit 0")
        with (project / "project.toml").open("a") as toml:
            toml.write('\n[[checks]]\nname = "ok"\ngroup = "g"\ncommand = ["./ok.sh"]\ninterval = 60\n')
        soon(lambda: "lanes" not in running(), "the crash")
        rearm = "the relay arms each as it starts: stop its Monitor and arm it again (`steward watch relay`)"
        assert doctor() == ("WARN", f"not running: checks g, lanes; {rearm}")
        second.stop()
        third.stop()
        arm = "no relay runs; arm it as your one Monitor (`steward watch relay`), which arms each"
        assert doctor() == ("WARN", f"not running: checks g, lanes; {arm}")
        fourth = watching("relay", project)
        soon(lambda: running() == ["checks g", *names], "the re-armed watchers")
        assert doctor() == ("OK", f"{', '.join(['checks g', *names])} run detached; the relay runs")
        fourth.quiet()
    finally:
        quit_flag.touch()
        assert root.wait(timeout=20) == 0, root.stderr.read().decode()
    unbound(root.pid)
    # Once that root ended, as for a root session `steward root` did not start (`claude --resume`), no relay
    # arms them: only `steward adopt` in the session to coordinate, or a start by `steward root`, does.
    assert doctor() == ("WARN", f"not running: {', '.join(['checks g', *names])}; {ADOPT}")


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode-000 file")
def test_a_watcher_whose_lock_cannot_be_read_keeps_no_root_and_no_other_watcher_from_starting(
    project, watching, tmp_path, monkeypatch, capsys
):
    # #593: each stands alone, whether `steward root`, the relay or `steward adopt` starts them.
    directory = cache.monitors_dir(project)
    directory.mkdir()
    (directory / "lanes.lock").touch(0)
    names = [name for name in watch.instances(project) if name != "lanes"]

    def others():
        return all(watch.running(project, name) for name in names)

    launcher = [CHECKOUT / "bin" / "steward", "root", "--agent", "claude"]
    session = Session(tmp_path / "agents", "claude", project, launcher=launcher)
    try:
        soon(others, "each watcher `steward root` starts but that one")
        soon(lambda: "cannot take the lock" in (directory / "lanes.log").read_text(), "its own reason")
        first = directory / f"{names[0]}.json"
        soon(first.exists, "its state")
        os.kill(json.loads(first.read_text())["pid"], signal.SIGKILL)
        soon(lambda: not others(), "the crash")
        relay = watching("relay", project)
        soon(others, "the re-armed watcher")
        relay.stop()
        monkeypatch.setattr(environment, "session", lambda: ("claude", "", [session.process.pid]))
        monkeypatch.setattr(adopt, "ARMED", 0.1)
        assert adopt.run(argparse.Namespace(project=str(project))) == 0
        said = capsys.readouterr().out
        assert re.search(
            r"\nwarning: not every watcher runs.*: not running 0\.1 s after their start: lanes;", said
        )
    finally:
        session.end()


@pytest.mark.parametrize(
    "number", [signal.SIGHUP, signal.SIGTERM, signal.SIGKILL], ids=["HUP", "TERM", "KILL"]
)
def test_a_watcher_however_it_ended_never_blocks_the_next_and_now_and_doctor_say_which_runs(
    project, watching, number
):
    # A SIGHUP's default action and a kill -9 end a watcher before it records its stop; the kernel releases
    # its lock all the same, which is all the next watcher, `steward now` and doctor read (#174). The first
    # runs as another host, whose unstopped record once refused this host's watcher for good.
    def watchers():
        report = json.loads(steward("doctor", "--json", cwd=project).stdout)
        (line,) = (check["detail"] for check in report["checks"] if check["name"] == "watchers")
        return line, re.findall(r"^  (\w+)  (\w+)  last beat", steward("now", cwd=project).stdout, re.M)

    names = ("expectations", "github", "inbox", "lanes", "restart", "sync", "tool")
    with on_host(project, "otherhost"):
        first = watching("inbox", project)
        assert first.line() == "START inbox -"
        first.process.send_signal(number)
        assert first.process.wait(timeout=20) == (0 if number == signal.SIGTERM else -number)
    assert watchers() == (
        f"not running: expectations, github, inbox, lanes, restart, sync, tool; {ADOPT}",
        [(name, "stopped") for name in names],
    )
    assert not (cache.monitors_dir(project) / "lanes.lock").exists()  # their probe only reads

    then = watching("inbox", project)
    assert then.line() == "START inbox -"
    assert watchers() == (
        f"not running: expectations, github, lanes, restart, sync, tool; {ADOPT}",
        [(name, "running" if name == "inbox" else "stopped") for name in names],
    )
    then.stop()
    ended = ["monitor.started", "monitor.stopped"] if number == signal.SIGTERM else ["monitor.started"]
    here = events.host_id(project, os.environ, create=False)
    kinds = [(event["host"] == here, event["kind"]) for event in logged(project, "monitor")]
    assert kinds == [*((False, kind) for kind in ended), (True, "monitor.started"), (True, "monitor.stopped")]


def test_a_watcher_started_under_nohup_runs_on_through_a_hangup(project, watching):
    watcher = watching("expectations", project, launcher=("nohup", CHECKOUT / "bin" / "steward"))
    assert watcher.line() == "START expectations -"
    watcher.process.send_signal(signal.SIGHUP)
    watcher.quiet(1.5)
    watcher.stop()


@pytest.mark.parametrize(
    ("earlier", "mode"),
    [
        pytest.param('{"last_event": "\\ud800"}', 0o600, id="surrogate"),
        pytest.param('{"cursor": [1]}', 0o600, id="cursor"),
        pytest.param('{"cursor": ["\\ud800", "", ""]}', 0o600, id="cursor-surrogate"),
        pytest.param(
            "{}", 0, id="unreadable", marks=pytest.mark.skipif(os.geteuid() == 0, reason="root reads it")
        ),
    ],
)
def test_a_watcher_file_steward_cannot_use_is_no_earlier_state(project, watching, earlier, mode):
    # A hand or a lane may write it: the watcher starts as with none, and every tick runs (#202, #203).
    cache.monitors_dir(project).mkdir(parents=True)
    (cache.monitors_dir(project) / "expectations.json").write_text(earlier)
    (cache.monitors_dir(project) / "expectations.json").chmod(mode)
    watcher = watching("expectations", project)
    assert watcher.line() == "START expectations -"
    watcher.quiet(0.5)
    watcher.stop()
    assert watcher.process.stderr.read() == b""


def test_a_watcher_killed_mid_tick_and_rearmed_loses_no_line_and_repeats_none_it_printed(project, watching):
    # The kill lands while a tick is held in a check, after an earlier tick printed an OVERDUE and once this
    # tick has written a MET it has not printed: `held` holds only once `unprinted`'s check has passed, and a
    # tick takes expectations in the order they were added (ids of the same second sort at random).
    met, passed, checking, go = (project / name for name in ("met", "passed", "checking", "go"))
    printed = expect(project, "--what", "printed", "--due", "1m")
    unprinted = expect(
        project, "--what", "unprinted", "--due", "1d", "--check", f"test -e {met} && touch {passed}"
    )
    held = f"if [ -e {passed} ]; then touch {checking}; while [ ! -e {go} ]; do sleep 0.05; done; fi; exit 1"
    expect(project, "--what", "held", "--due", "1d", "--check", held, clock="2026-10-16T10:00:01Z")
    watcher = watching("expectations", project, LATER)
    assert watcher.line() == "START expectations -"
    assert watcher.line() == f'OVERDUE {printed} "printed" was due 2026-10-16T10:01:00.000Z'
    met.touch()
    watcher.until(checking)
    watcher.process.kill()
    watcher.process.wait()
    go.touch()  # the held check, in its own session, outlives the watcher and holds its stderr
    assert watcher.rest()[0] == []

    rearmed = watching("expectations", project, LATER)
    assert rearmed.line().startswith("START expectations ")
    assert rearmed.line() == f'MET {unprinted} "unprinted": its check passed'
    rearmed.stop()  # once the tick under way has ended
    assert rearmed.rest()[0] == []


def test_a_line_whose_reader_was_gone_is_printed_by_the_rearmed_watcher(project, watching):
    checking, go = project / "checking", project / "go"
    lost = expect(project, "--what", "lost", "--due", "1m")
    held = f"touch {checking}; while [ ! -e {go} ]; do sleep 0.05; done; exit 1"
    expect(project, "--what", "held", "--due", "1d", "--check", held, clock="2026-10-16T10:00:01Z")
    watcher = watching("expectations", project, LATER)
    assert watcher.line() == "START expectations -"
    watcher.until(checking)  # the tick has written the OVERDUE and not yet printed it
    watcher.process.stdout.close()
    go.touch()
    assert watcher.process.wait(timeout=20) == 0, watcher.process.stderr.read().decode()

    rearmed = watching("expectations", project, LATER)
    assert rearmed.line().startswith("START expectations ")
    assert rearmed.line() == f'OVERDUE {lost} "lost" was due 2026-10-16T10:01:00.000Z'


def test_a_reader_gone_mid_tick_leaves_only_the_unprinted_line_to_print_again(project, watching):
    expect(project, "--what", "printed", "--due", "1m")
    lost = expect(project, "--what", "lost", "--due", "1m", clock="2026-10-16T10:00:01Z")
    environ = {**os.environ, **LATER}
    expectations_tick(project, environ)  # one tick writes both OVERDUEs

    class Leaving(io.StringIO):
        def write(self, text):
            if "\n" in self.getvalue():  # the reader is gone after the first line
                raise BrokenPipeError
            return super().write(text)

    monitor = {"host": events.host_id(project, environ, create=False), "cursor": None}
    file = cache.monitors_dir(project) / "expectations.json"
    with contextlib.redirect_stdout(Leaving()), pytest.raises(BrokenPipeError):
        watch._emit(
            project,
            watch.WATCHERS["expectations"],
            "monitor:expectations",
            None,
            monitor,
            file,
            lambda: False,
        )

    rearmed = watching("expectations", project, LATER)
    assert rearmed.line().startswith("START expectations ")
    assert rearmed.line() == f'OVERDUE {lost} "lost" was due 2026-10-16T10:01:01.000Z'


def test_a_watcher_line_without_a_subject_is_skipped_with_a_warning(project, capsys):
    # A lane can write this host's log: one line of the watcher's own kind with a null subject killed the
    # watcher with an AttributeError, and again on every restart, as its cursor never passed it (#452).
    host = events.host_id(project, os.environ, create=False)
    line = {
        "v": 1,
        "id": "01NULL",
        "ts": "2026-10-16T00:00:00.000Z",
        "hlc": "1792097240990-0000",
        "host": host,
    }
    line |= {
        "epoch": 0,
        "actor": "monitor:expectations",
        "kind": "expect.overdue",
        "subject": None,
        "data": {},
    }
    day = events.log_dir(project) / host / "2026-10-16.jsonl"
    day.parent.mkdir(parents=True, exist_ok=True)
    day.write_text(json.dumps(line) + "\n")
    monitor, file = {"host": host, "cursor": None}, cache.monitors_dir(project) / "expectations.json"
    watch._emit(
        project, watch.WATCHERS["expectations"], "monitor:expectations", None, monitor, file, lambda: False
    )
    printed = capsys.readouterr()
    assert (printed.out, printed.err) == (
        "",
        f"steward: skipped an invalid line in {day}, line 1 after byte 0\n",
    )


def test_a_watcher_file_whose_cursor_id_holds_a_nul_resumes_from_it(project, watching):
    # The cache takes any id, one holding a NUL too, and the watcher copies the id it printed into its file.
    expect(project, "--what", "printed", "--due", "1m")
    lost = expect(project, "--what", "lost", "--due", "1m", clock="2026-10-16T10:00:01Z")
    expectations_tick(project, {**os.environ, **LATER})  # one tick writes both OVERDUEs
    listed = steward("log", "--json", "--kind", "expect.overdue", cwd=project).stdout.splitlines()
    printed = json.loads(listed[0])
    after = printed["id"] + "\0"  # sorts right after the printed one
    monitor = {"last_event": after, "cursor": [printed["hlc"], printed["host"], after]}
    (cache.monitors_dir(project) / "expectations.json").write_text(json.dumps(monitor))
    rearmed = watching("expectations", project, LATER)
    assert rearmed.line() == f"START expectations {printed['id']}\\x00"
    assert rearmed.line() == f'OVERDUE {lost} "lost" was due 2026-10-16T10:01:01.000Z'


def test_a_watcher_waits_for_a_busy_cache_and_past_the_bound_says_in_one_line_it_skipped_a_tick(
    project, watching
):
    # Another process's refresh holds the cache's write lock for a moment; one held past the bound is stuck,
    # and the watcher says so once instead of printing SQLite's error (#117). The bound is cut to 3 s here.
    launcher = (
        sys.executable,
        "-c",
        "import sys; from steward import cache, cli; cache.WAIT = 3; sys.exit(cli.main())",
    )
    cache.refresh(project).close()  # in WAL mode, as a project's cache is once any command has run
    watcher = watching("lanes", project, env={"PYTHONPATH": str(CHECKOUT)}, launcher=launcher)
    assert watcher.line().startswith("START lanes ")
    with contextlib.closing(sqlite3.connect(cache.path(project), isolation_level=None)) as holder:
        holder.execute("BEGIN IMMEDIATE")
        time.sleep(1)  # several ticks' worth, within the bound: the next tick waits here
        holder.execute("COMMIT")
        watcher.quiet()
        holder.execute("BEGIN IMMEDIATE")  # now past the bound
        assert select.select([watcher.process.stderr], [], [], 40)[0]
        line = os.read(watcher.process.stderr.fileno(), 4096).decode()
        holder.execute("COMMIT")  # within the bound of the tick already waiting, which then runs
    prefix = "steward watch lanes: skipped a tick: the cache was locked by another process; gave up after "
    said = re.fullmatch(re.escape(prefix) + r"(.+) s\n", line)
    assert said and float(said[1]) >= 3  # SQLite gives up once its waits add up to the bound
    watcher.quiet()
    watcher.stop()  # it ran on: a stop ends it with 0
    assert watcher.rest() == ([], "")


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode-000 file")
def test_a_watcher_that_cannot_read_a_log_file_says_so_once_a_tick_and_runs_on(project, watching):
    # A synced day file this user cannot read fails the tick's refresh and then the print's, alike; the next
    # tick, with the file readable again, delivers. The file is made after START, whose event would fail on it
    # too (the next test). Each tick is held at a lock, never timed: a tick of `watch inbox` takes the pull
    # lock, then the deliver lock, which it holds through its refresh and so the cache's write lock.
    cache.refresh(project).close()  # the cache whose write lock the test holds
    monitors = cache.monitors_dir(project)
    directory = events.log_dir(project) / "other-0000"
    directory.mkdir()
    unreadable = directory / "2026-10-16.jsonl"

    # The first tick waits.
    with watch.locked(monitors / "inbox.pull.lock", top=events.local_dir(project), cause="held"):
        watcher = watching("inbox", project)
        assert watcher.line() == "START inbox -"
        unreadable.touch(mode=0o000)
        holder = sqlite3.connect(cache.path(project), isolation_level=None)
        holder.execute("BEGIN IMMEDIATE")
    try:
        deadline = time.monotonic() + 20
        while not watch.running(project, "inbox.deliver"):  # then here, past the pull lock
            assert time.monotonic() < deadline, "the first tick never took the deliver lock"
            time.sleep(0.01)
        # The next tick waits.
        with watch.locked(monitors / "inbox.pull.lock", top=events.local_dir(project), cause="held"):
            holder.execute("COMMIT")
            assert select.select([watcher.process.stderr], [], [], 20)[0]  # the first tick ended
            said = os.read(watcher.process.stderr.fileno(), 4096).decode()
            unreadable.chmod(0o644)  # before the report, whose event reads every host's newest file
            report(project, "lane_1", "lane.ask", {"question": "Which way?"})
    finally:
        unreadable.chmod(0o644)
        holder.close()
    assert masked(watcher.line()) == "DELIVERY d_* 1 question"  # it ran on: the next tick delivered
    watcher.stop()
    said += watcher.rest()[1]
    assert said == f"steward watch inbox: [Errno 13] Permission denied: '{unreadable}'\n"


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode-000 file")
def test_a_watcher_that_cannot_read_a_log_file_says_so_at_start_and_stop_too_and_runs_on(project, watching):
    # Start-up and stop each append an event, which reads every host's newest file; each says so in one
    # line, as the tick between them does. The next tick is an hour away, so the first is the only one.
    directory = events.log_dir(project) / "other-0000"
    directory.mkdir()
    unreadable = directory / "2026-10-16.jsonl"
    unreadable.touch(mode=0o000)
    try:
        watcher = watching("lanes", project, interval=3600)
        assert watcher.line().startswith("START lanes ")  # it runs on
        said = b""
        while said.count(b"\n") < 2:  # start-up's line and the tick's
            assert select.select([watcher.process.stderr], [], [], 20)[0], said
            chunk = os.read(watcher.process.stderr.fileno(), 4096)
            assert chunk, f"the watcher exited ({watcher.process.wait(timeout=20)}) after: {said}"
            said += chunk
        watcher.stop()  # between ticks: it exits 0
    finally:
        unreadable.chmod(0o644)
    said += watcher.rest()[1].encode()
    assert said.decode() == f"steward watch lanes: [Errno 13] Permission denied: '{unreadable}'\n" * 3


def test_a_long_cursor_a_lane_wrote_in_a_watchers_file_with_the_blob_store_planted_stops_no_start_or_stop(
    project, watching
):
    # The start and stop name the last event the watcher printed, as its file holds it, which a lane may
    # write: a cursor a few KB long moved to a blob, which raised (#291). Only an id steward makes is named.
    store = planted(project)
    cache.monitors_dir(project).mkdir(parents=True)
    (cache.monitors_dir(project) / "lanes.json").write_text(json.dumps({"last_event": "e" * 5000}))
    watcher = watching("lanes", project)
    assert watcher.line() == f"START lanes {'e' * 5000}"
    watcher.stop()
    assert watcher.process.stderr.read() == b""
    started, stopped = logged(project, "monitor")
    assert (started["data"]["cursor"], stopped["data"]["cursor"]) == (None, None)
    assert not any(store.iterdir())


@pytest.mark.parametrize("surface", ["tick", "inbox pull"])
def test_a_refusal_a_watcher_meets_is_one_line(project, monkeypatch, capsys, surface):
    # A Monitor takes each line for one of steward's: what git or Orca said over several lines is one (#151).
    said = "check exited 1: first\nsecond"

    def refuse(*args, **kwargs):
        raise (watch.Refused if surface == "tick" else inbox.orca.Unanswered)(said)

    if surface == "tick":
        watch._attempt("lanes", refuse)
        prefix = "steward watch lanes"
    else:
        lanes.write_record(project, "lane_x", {"backend": "orca", "run": "run_a"})
        monkeypatch.setattr(inbox.orca, "check", refuse)
        inbox._tick(project, dict(os.environ), 0.0)
        prefix = "steward: the Orca inbox"
    assert capsys.readouterr().err == f"{prefix}: check exited 1: first second\n"
