"""`steward watch relay`, a Claude root's one Monitor: where it resumes, the watchers' lines it prints, the
stopped watchers it arms, and when it stays on its code."""

import argparse
import json
import os
import signal
import subprocess

import pytest
from helpers import (
    ADOPT,
    CHECKOUT,
    LATER,
    REMINDER,
    expect,
    owner_request,
    soon,
    steward,
    unbound,
    write_script,
)

from steward import cache, events, toolwatch, watch, watchcmd
from steward import project as project_module
from steward import relay as relay_module
from steward.expect import tick as expectations_tick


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
    (cache.monitors_dir(project) / relay_module.RELAY).write_text(json.dumps(["0", "", ""]))  # an old relay's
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
        relay_module, "relay", lambda root, environ, interval, renewal: renewals.append(renewal) or 0
    )
    action = argparse.Namespace(
        watcher="relay", group=None, project=None, interval=None, wake=None, parent=None
    )
    assert watchcmd.run(action) == 0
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
    toolwatch._tick(project, {**os.environ, **LATER})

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
