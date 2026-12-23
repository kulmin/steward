"""`steward heavy -- <command>`: one line of heavy commands for the whole host, with real processes."""

import json
import os
import re
import signal
import subprocess

import pytest
from helpers import CHECKOUT, soon, steward
from rootfixtures import initialised
from systemfixtures import set_memory

from steward import config, events, heavy, process


@pytest.fixture
def start(project):
    """Starts `steward heavy` as a process of its own, and returns once it is in the line, or has ended."""
    started = []

    def start(*command, root=project):
        before = len(line(root))
        argv = [CHECKOUT / "bin" / "steward", "heavy", "--", *map(str, command)]
        pipes = {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "text": True}
        started.append(subprocess.Popen(argv, cwd=root, **pipes))
        soon(lambda: len(line(root)) > before or started[-1].poll() is not None, "ticket of its own")
        return started[-1]

    yield start
    for each in started:
        if each.poll() is None:
            each.terminate()
        each.communicate()


def line(root):
    """The runs in the host's line, in its order, each whether its command runs."""
    return ["pid" in ticket.data for ticket in heavy.tickets(root, os.environ) if ticket.held]


def limits(root, **values):
    toml = root / "project.toml"
    lines = "".join(f"{key} = {json.dumps(value)}\n" for key, value in values.items())
    toml.write_text(re.sub(r"(?m)^\[heavy\]\n(?:.+\n)*", f"[heavy]\n{lines}", toml.read_text()))


def test_two_projects_share_one_line_in_the_order_their_runs_asked(project, tmp_path, made, start):
    other = initialised(tmp_path / "other", made)
    for root in (project, other):
        limits(root, places=2)
    log = tmp_path / "log"
    script = f'echo "$0" >> "{log}"; until [ -e "{tmp_path}/$0" ]; do sleep 0.05; done'
    runs = {
        name: start("sh", "-c", script, name, root=root)
        for name, root in {"a": project, "b": other, "c": other, "d": project, "e": other}.items()
    }
    soon(lambda: line(project) == [True, True, False, False, False], "two of five runs")

    # `steward now` shows the line of the whole host in either project
    shown = steward("now", cwd=other).stdout.partition("Heavy runs\n")[2].partition("Exited before done\n")[0]
    at = r"since \d{4}-\d\d-\d\d \d\d:\d\d:\d\d"
    expected = [("runs", project, "a"), ("runs", other, "b"), ("waits", other, "c")]
    expected += [("waits", project, "d"), ("waits", other, "e")]
    for (state, root, name), said in zip(expected, shown.splitlines(), strict=True):
        assert re.fullmatch(rf"  {state}  {at}  {re.escape(str(root))}  -: sh -c .* {name}", said), said

    ran = "ab"
    for ends, begins in (("b", "c"), ("a", "d"), ("d", "e")):
        (tmp_path / ends).touch()
        ran += begins
        soon(lambda ran=ran: log.read_text().split() == list(ran), f"run of {begins} once {ends} ended")
        assert sum(line(project)) == 2
    for name in "ce":
        (tmp_path / name).touch()
    said = {name: (run.communicate()[1], run.returncode) for name, run in runs.items()}
    assert said["a"] == ("", 0)  # it never waited, so steward adds nothing
    assert said["c"][1] == 0
    assert "waits, so far 0s: 2 of 2 places for heavy runs on this host in use, 0 ahead" in said["c"][0]
    assert not list(heavy.directory(project).iterdir()) and not list(heavy.directory(other).iterdir())


def test_a_run_waits_while_the_host_has_less_memory_available_than_the_floor(start):
    set_memory(8191)
    run = start("echo", "ran")
    said = "waits, so far 0s: the host has 8191 MiB of memory available, below the floor of 8192 MiB"
    assert run.stderr.readline().startswith(f"steward heavy: {said}")
    assert run.poll() is None
    set_memory(8192)
    assert (run.communicate()[0], run.returncode) == ("ran\n", 0)


def test_a_killed_run_frees_its_place_and_what_it_left_is_ended_before_the_next_runs(project, start):
    limits(project, places=1)
    # An argument that is not UTF-8, as a file's name may be, keeps no ticket from being read
    killed = start("sh", "-c", "echo $$; exec sleep 300", "\udcff")
    left = int(killed.stdout.readline())
    soon(lambda: line(project) == [True], "command on record")
    killed.kill()
    killed.wait()
    assert line(project) == [] and process.start_time(left)
    after = start("ps", "-o", "stat=", "-p", left)
    assert after.communicate()[0].strip()[:1] in ("", "Z")  # what the next command itself found of it


def test_a_process_that_has_a_killed_runs_number_since_is_never_signalled(project):
    # Its ticket names a process by a start time that is not the one now of that number
    with subprocess.Popen(["sleep", "300"], start_new_session=True) as bystander:
        ticket = heavy.directory(project) / f"{events.ulid(0)}.json"
        ticket.parent.mkdir()
        ticket.write_text(json.dumps({"began": "-", "pid": bystander.pid, "started": "1"}))
        ran = steward("heavy", "--", "true", cwd=project)
        assert (ran.returncode, ticket.exists(), bystander.poll()) == (0, False, None)
        bystander.kill()


@pytest.mark.parametrize(("number", "code"), [(signal.SIGTERM, -signal.SIGTERM), (signal.SIGINT, 130)])
def test_a_signal_that_ends_steward_ends_the_commands_whole_group(start, number, code):
    run = start("sh", "-c", "sleep 300 & echo $!; wait")
    child = int(run.stdout.readline())
    run.send_signal(number)
    assert run.wait(timeout=20) == code
    soon(lambda: process.start_time(child) is None, "end of the command's own child")


def test_the_command_keeps_its_streams_and_its_exit_code(project):
    ran = steward("heavy", "--", "sh", "-c", "cat; echo no >&2; exit 7", cwd=project, stdin="a\nb")
    assert (ran.returncode, ran.stdout, ran.stderr) == (7, "a\nb", "no\n")


def test_past_the_time_limit_the_exit_code_is_no_failed_tests_and_the_text_says_so(project):
    limits(project, time_limit="1s")
    ran = steward("heavy", "--", "sleep", "300", cwd=project)
    assert (ran.returncode, ran.stdout) == (124, "")
    said = "ended the command, as it still ran after its time limit of 1s"
    assert ran.stderr.startswith(f"steward heavy: {said}")


def test_a_heavy_run_within_another_takes_no_second_place(project):
    limits(project, places=1)
    inner = [CHECKOUT / "bin" / "steward", "heavy", "--", "echo", "ran"]
    assert steward("heavy", "--", *inner, cwd=project).stdout == "ran\n"


@pytest.mark.parametrize(("cpus", "most"), [(4, 1), (16, 2), (18, 3)])
def test_a_host_has_a_place_for_every_6_of_its_cpus_unless_the_project_sets_them(
    project, monkeypatch, cpus, most
):
    monkeypatch.setattr(os, "cpu_count", lambda: cpus)
    assert heavy.places(config.load(project)) == most
    limits(project, places=5)
    assert heavy.places(config.load(project)) == 5
