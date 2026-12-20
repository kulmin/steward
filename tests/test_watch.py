"""A watcher's own run, whatever it watches: one of each name at a time, its start and stop, and the lines it
prints once each. Watchers run as subprocesses, read line by line with timeouts, with short ticks and the
injected clock."""

import argparse
import contextlib
import io
import json
import os
import re
import signal
import subprocess
import sys
import time

import pytest
from helpers import ADOPT, CHECKOUT, LATER, expect, logged, on_host, signal_self, soon, steward
from lanefixtures import Session

from steward import adopt, cache, children, environment, events, locks, relay, safefiles, watch, watchcmd
from steward.expectwatch import tick as expectations_tick


@pytest.mark.parametrize("name", ["inbox", "github"])
def test_one_watcher_of_each_name_per_project(project, watching, name):
    # A drain's probe for a watcher holds the watcher's lock for an instant: a starting watcher waits it out.
    # The first is started with its stdin closed, whose number, 0, a file it opens then takes; by Python
    # itself, as an `env` may open another in its place
    closed = ("sh", "-c", 'exec "$0" "$@" <&-', sys.executable, CHECKOUT / "bin" / "steward")
    with locks.locked(
        cache.monitors_dir(project) / f"{name}.lock", top=safefiles.local_dir(project), cause="held"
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
    with locks.locked(
        cache.monitors_dir(project) / "lanes.lock", top=safefiles.local_dir(project), cause="held"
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
    cursor = cache.monitors_dir(project) / relay.RELAY
    cursor.write_text(json.dumps(["0", "", ""]))  # before every line
    refresh, refreshes = cache.refresh, []

    def stopping(root):
        refreshes.append(None)
        if len(refreshes) == 2:  # the tick's, after the relay's start read its own
            signal_self(signal.SIGTERM)
        return refresh(root)

    monkeypatch.setattr(cache, "refresh", stopping)
    monkeypatch.setattr(children, "cancelled", False)  # which the stop sets
    handlers = {number: signal.getsignal(number) for number in (signal.SIGTERM, signal.SIGINT)}
    try:
        assert relay.relay(project, environ, 0.05) == 0
    finally:
        for number, handler in handlers.items():
            signal.signal(number, handler)
    assert len(refreshes) == 2 and json.loads(cursor.read_text()) == ["0", "", ""]
    monitor = {"host": events.host_id(project, environ, create=False), "cursor": None}
    file = cache.monitors_dir(project) / "expectations.json"
    stopped = lambda: True  # noqa: E731
    watchcmd._emit(
        project, watch.WATCHERS["expectations"], "monitor:expectations", None, monitor, file, stopped
    )
    assert capsys.readouterr().out == "" and monitor["cursor"] is None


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
        watchcmd._emit(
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
