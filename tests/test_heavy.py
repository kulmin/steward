"""`steward heavy -- <command>`: one line of heavy commands for the whole host, with real processes."""

import json
import os
import re
import signal
import subprocess
import sys
import time

import pytest
from helpers import CHECKOUT, PS, TIMEOUT, soon, steward
from rootfixtures import initialised
from systemfixtures import set_memory

from steward import config, events, heavy, lanerecord, process


@pytest.fixture
def start(project):
    """Starts `steward heavy` as a process of its own, and returns once it is in the line, or has ended."""
    started = []

    def start(*command, root=project, **environ):
        before = len(line(root))
        argv = [CHECKOUT / "bin" / "steward", "heavy", "--", *map(str, command)]
        pipes = {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "text": True}
        # A group of its own, as a shell gives a job: Ctrl-Z stops none whose session has no shell above it
        options = {"cwd": root, "env": {**os.environ, **environ}, "process_group": 0}
        started.append(subprocess.Popen(argv, **options, **pipes))
        soon(lambda: len(line(root)) > before or started[-1].poll() is not None, "ticket of its own")
        return started[-1]

    yield start
    for each in started:
        if each.poll() is None:
            each.terminate()
            each.send_signal(signal.SIGCONT)  # one that a stop signal did stop ends too
        each.communicate()


def line(root):
    """The runs in the host's line, in its order, each whether its command is on record."""
    return ["started" in ticket.data for ticket in heavy.tickets(root, os.environ) if ticket.held]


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
    # The later one of c, d and e starts, the earlier it asked: by when each looks at the line, c would go
    # before d
    asked = {"a": (1, project), "b": (2, other), "c": (5, other), "d": (4, project), "e": (3, other)}
    runs = {
        name: start("sh", "-c", script, name, root=root, STEWARD_CLOCK=f"2026-10-01T10:00:0{at}Z")
        for name, (at, root) in asked.items()
    }
    soon(lambda: line(project) == [True, True, False, False, False], "two of five runs")
    named = max(ticket.data["until"] for ticket in heavy.tickets(project, os.environ)[2:])
    soon(lambda: time.monotonic() > named, "end of the time the waiting ones named")
    assert all(ticket.counts for ticket in heavy.tickets(project, os.environ))

    # `steward now` shows the line of the whole host in either project
    shown = steward("now", cwd=other).stdout.partition("Heavy runs\n")[2].partition("Exited before done\n")[0]
    at = r"since \d{4}-\d\d-\d\d \d\d:\d\d:\d\d"
    expected = [("runs", project, "a"), ("runs", other, "b"), ("waits", other, "e")]
    expected += [("waits", project, "d"), ("waits", other, "c")]
    for (state, root, name), said in zip(expected, shown.splitlines(), strict=True):
        assert re.fullmatch(rf"  {state}  {at}  {re.escape(str(root))}  -: sh -c .* {name}", said), said

    ran = "ab"
    for ends, begins in (("b", "e"), ("a", "d"), ("d", "c")):
        (tmp_path / ends).touch()
        ran += begins
        soon(lambda ran=ran: log.read_text().split() == list(ran), f"run of {begins} once {ends} ended")
        soon(lambda: sum(line(project)) == 2, "two runs on record")
    for name in "ce":
        (tmp_path / name).touch()
    said = {name: (run.communicate()[1], run.returncode) for name, run in runs.items()}
    assert said["a"] == ("", 0)  # it never waited, so steward adds nothing
    waits = "steward heavy: waits: 2 of 2 places for heavy runs on this host in use, 0 ahead in the line\n"
    assert said["c"] == (waits, 0)  # said once, however long it waits
    assert not list(heavy.directory(project).iterdir()) and not list(heavy.directory(other).iterdir())


def test_a_run_waits_while_the_host_has_less_memory_available_than_the_one_floor_of_all(project, start):
    # Its own project's higher floor for lane starts, which would hold back every other project's, is not it
    toml = project / "project.toml"
    toml.write_text(re.sub(r"(?m)^# (min_available_mb = ).*", r"\g<1>60000", toml.read_text()))
    assert config.load(project).min_available_mb == 60000
    set_memory(8191)
    run = start("echo", "ran")
    low = "the host has 8191 MiB of memory available, below the floor of 8192 MiB for heavy runs"
    assert run.stderr.readline() == f"steward heavy: waits: {low}\n"
    assert run.poll() is None and f": {low}  {project}  -: echo ran\n" in steward("now", cwd=project).stdout
    set_memory(8192)
    assert (run.communicate()[0], run.returncode) == ("ran\n", 0)


MARKED = pytest.mark.skipif(sys.platform != "linux", reason="nothing tells a group without its leader there")


@pytest.mark.parametrize("leads", [True, pytest.param(False, marks=MARKED)], ids=["leads", "leader gone"])
def test_a_killed_run_frees_its_place_and_what_it_left_is_ended_before_the_next_runs(
    project, tmp_path, made, start, leads
):
    # The registry names the killed run's root by a link, left where its parent folder was before it moved
    (tmp_path / "old").mkdir()
    initialised(tmp_path / "old" / "other", made)
    (tmp_path / "old").rename(tmp_path / "new")
    (tmp_path / "old").symlink_to("new")
    local = tmp_path / "new" / "other" / "local"  # which its owner keeps on another disk
    local.rename(tmp_path / "disk")
    local.symlink_to(tmp_path / "disk")
    limits(project, places=1)
    # An argument that is not UTF-8, as a file's name may be, keeps no ticket from being read
    script = "sleep 60 & echo $! $$; wait"
    killed = start("sh", "-c", script, "\udcff", root=tmp_path / "new" / "other")
    left, leader = map(int, killed.stdout.readline().split())
    soon(lambda: line(project) == [True], "command on record")
    killed.kill()
    killed.wait()
    if not leads:
        os.kill(leader, signal.SIGKILL)
        soon(lambda: process.start_time(leader) is None, "end of the leader")
    assert line(project) == [] and process.start_time(left)
    after = start(PS, "-o", "stat=", "-p", left)
    found, said = after.communicate()
    assert found.strip()[:1] in ("", "Z") and not said  # what the next command itself found of it


def test_a_process_that_has_a_killed_runs_number_since_is_never_signalled(project):
    # Its ticket names a process by a start time that is not the one now of that number
    with subprocess.Popen(["sleep", "300"], start_new_session=True) as bystander:
        ticket = heavy.directory(project) / f"{events.ulid(0)}.json"
        ticket.parent.mkdir(parents=True)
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


@pytest.mark.parametrize(("end", "code"), [("exit 7", 7), ("kill -TERM $$", 143)])
def test_the_command_keeps_its_streams_and_its_exit_code_and_what_it_left_works_on(project, end, code):
    limits(project, time_limit=f"{10**400}d")  # as one writes for no limit, past what any system's wait takes
    script = f"(sleep 0.5; echo later) & cat; {end}"
    ran = steward("heavy", "--", "sh", "-c", script, cwd=project, stdin="a\nb")
    assert (ran.returncode, ran.stdout, ran.stderr) == (code, "a\nblater\n", "")


def test_runs_that_stand_still_hold_up_the_others_no_longer_than_their_tickets_say(project, start):
    limits(project, places=1, time_limit="2s")
    works = start("sleep", "300")
    soon(lambda: line(project) == [True], "command on record")
    waits = start("true")
    for run in (works, waits):  # the one counts to its time limit, the other for seconds after its last look
        run.send_signal(signal.SIGSTOP)
    assert start("true").wait(TIMEOUT) == 0
    assert steward("now", cwd=project).stdout.count("\n  stopped  since ") == 2
    for run in (works, waits):
        run.send_signal(signal.SIGCONT)
    assert (works.wait(TIMEOUT), waits.wait(TIMEOUT)) == (124, 0)


def test_a_run_slow_to_confirm_its_claim_does_not_run_beside_the_one_that_went_meanwhile(
    project, tmp_path, start
):
    limits(project, places=1)
    memory = tmp_path / "slow"  # each look at it takes until the test writes it, as a slow vm_stat's does
    os.mkfifo(memory)
    counts = (tmp_path / "meminfo").read_text()
    slow = start("true", STEWARD_MEMINFO=str(memory))
    memory.write_text(counts)
    soon(lambda: "began" in heavy.tickets(project, os.environ)[0].data, "claim")
    other = start("sh", "-c", f'until [ -e "{tmp_path}/ends" ]; do sleep 0.05; done')
    soon(lambda: line(project) == [False, True], "run of the other")
    with open(memory, "w") as second:
        (tmp_path / "meminfo").replace(memory)  # for its later looks, which take no time
        second.write(counts)
    waits = "steward heavy: waits: 1 of 1 places for heavy runs on this host in use, 0 ahead in the line\n"
    assert slow.stderr.readline() == waits
    set_memory(60000)
    (tmp_path / "ends").touch()
    assert (other.wait(TIMEOUT), slow.wait(TIMEOUT)) == (0, 0)


def test_two_runs_whose_claims_ran_out_while_they_looked_again_do_not_go_side_by_side(
    project, tmp_path, start
):
    limits(project, places=1)
    counts, runs = (tmp_path / "meminfo").read_text(), {}
    for memory in (tmp_path / "a", tmp_path / "b"):  # each look takes until the test writes, as above
        os.mkfifo(memory)
        alone = ("sh", "-c", 'mkdir "$0" && sleep 1 && rmdir "$0"', tmp_path / "alone")
        runs[memory] = start(*alone, STEWARD_MEMINFO=str(memory))
        memory.write_text(counts)
        soon(lambda: "began" in heavy.tickets(project, os.environ)[-1].data, "claim")
        soon(lambda: not heavy.tickets(project, os.environ)[-1].counts, "end of the claim")
    for memory in runs:
        with open(memory, "w") as second:
            memory.unlink()
            memory.write_text(counts)  # for its later looks, which take no time
            second.write(counts)
    assert [run.wait(TIMEOUT) for run in runs.values()] == [0, 0]


def test_a_pause_holds_back_every_run_that_has_not_started_and_a_resume_lets_them_go_in_their_order(
    project, tmp_path, made, start
):
    other, third = (initialised(tmp_path / name, made) for name in ("other", "third"))
    limits(project, places=2)
    limits(other, places=1)
    log, memory = tmp_path / "log", tmp_path / "slow"  # each look at it takes until the test writes, as above
    os.mkfifo(memory)
    counts = (tmp_path / "meminfo").read_text()
    says = ("sh", "-c", f'echo "$0" >> "{log}"')
    clocks = [{"STEWARD_CLOCK": f"2026-10-01T10:00:0{second}Z"} for second in range(6)]
    works = start("sh", "-c", f'until [ -e "{tmp_path}/ends" ]; do sleep 0.05; done; exit 7', **clocks[1])
    soon(lambda: line(project) == [True], "command on record")
    claimed = start(*says, "claimed", **clocks[2], STEWARD_MEMINFO=str(memory))
    memory.write_text(counts)
    soon(lambda: "began" in heavy.tickets(project, os.environ)[1].data, "claim")
    waited = start(*says, "waited", root=other, **clocks[4])
    assert waited.stderr.readline().startswith("steward heavy: waits: ")

    said = steward("heavy", "pause", cwd=third, env=clocks[5]).stdout
    paused = said.removesuffix("; 1 still running\n")
    since = r"since \d{4}-\d\d-\d\d \d\d:\d\d:05: `steward heavy resume` ends it"
    assert re.fullmatch(f"heavy runs on this host are paused {since}", paused), said
    asked = start(*says, "asked", root=other, **clocks[3])
    with open(memory, "w") as second:
        (tmp_path / "meminfo").replace(memory)  # for its later looks, which take no time
        second.write(counts)
    set_memory(60000)
    for run in (claimed, waited, asked):
        assert run.stderr.readline() == f"steward heavy: waits: {paused}\n"
    (tmp_path / "ends").touch()
    assert works.wait(TIMEOUT) == 7  # what runs goes on, to its own end
    ended = time.monotonic()
    soon(
        lambda: all(t.data["until"] > ended + heavy.STILL + 1 for t in heavy.tickets(project, os.environ)),
        "look of each at the free places",
    )
    assert line(project) == [False] * 3 and not log.exists()

    said = steward("heavy", "resume", cwd=project).stdout
    assert said == "heavy runs on this host are not paused; 0 still running\n"
    assert [run.wait(TIMEOUT) for run in (claimed, asked, waited)] == [0, 0, 0]
    assert log.read_text().split() == ["claimed", "asked", "waited"]


def test_a_pause_is_said_and_ended_in_any_project_however_often_and_whatever_a_hand_did_to_its_file(
    project, tmp_path, made, start
):
    other = initialised(tmp_path / "other", made)
    said = steward("heavy", "pause", cwd=project).stdout
    later = {"STEWARD_CLOCK": "2036-10-01T10:00:00Z"}
    assert (
        said and steward("heavy", "pause", "--project", ".", cwd=other, env=later).stdout == said
    )  # since the first
    paused = said.removesuffix("; 0 still running\n")
    assert f"Heavy runs\n  {paused}\n" in steward("now", cwd=other).stdout  # also while nothing waits
    file = heavy.directory(project) / heavy.PAUSE
    file.write_text('{"began": 1}')
    file.chmod(0)
    unknown = "heavy runs on this host are paused since an unknown time: `steward heavy resume` ends it"
    waits = start("true", root=other)
    assert waits.stderr.readline() == f"steward heavy: waits: {unknown}\n"
    for _ in range(2):  # the second without a pause
        ran = steward("heavy", "resume", cwd=other)
        assert (ran.returncode, ran.stdout.partition(";")[0]) == (0, "heavy runs on this host are not paused")
    assert waits.wait(TIMEOUT) == 0
    file.mkdir()  # which steward does not remove: it says what to do
    refused = steward("heavy", "resume", cwd=other)
    assert refused.returncode == 125 and f"{file} is a directory" in refused.stderr


@pytest.mark.parametrize(
    ("where", "env", "says"),
    [
        ("..", {}, "run it in a project's folder"),
        (".", {"STEWARD_LANE": "lane_1"}, "only its coordinator runs it"),
        (".", {"XDG_CONFIG_HOME": "/none"}, "is not registered on this host"),  # where the registry lies
    ],
    ids=["outside every project", "a lane", "a project not registered"],
)
def test_who_may_not_pause_is_told_so_and_pauses_nothing(project, where, env, says):
    lanerecord.write_record(project, "lane_1", {"backend": "plain", "kind": "author"})
    refused = steward("heavy", "pause", cwd=project / where, env=env)
    assert refused.returncode == 125 and says in refused.stderr
    assert steward("heavy", "--", "true", cwd=project, env=env).returncode == 0  # which a lane may run


def test_past_the_time_limit_the_exit_code_is_no_failed_tests_and_the_text_says_so(project, start):
    limits(project, places=1, time_limit="2s")
    late = start("sleep", "300")
    stops = [signal.SIGTSTP, signal.SIGTTIN, signal.SIGTTOU]
    script = "import signal, sys; print(*(int(signal.getsignal(int(number))) for number in sys.argv[1:]))"
    waiter = start(sys.executable, "-c", script, *map(int, stops))
    for number in stops:  # a terminal's stop signals never stop the time limit, and the command inherits none
        late.send_signal(number)
    said = "steward heavy: ended the command, still running after its time limit of 2s"
    assert late.communicate(timeout=TIMEOUT)[1].startswith(said) and late.returncode == 124
    usual = [str(int(signal.getsignal(number))) for number in stops]
    assert waiter.communicate(timeout=TIMEOUT)[0].split() == usual


def test_a_heavy_run_within_another_takes_no_second_place_and_ends_with_it(project, start):
    limits(project, places=1, time_limit="2s")
    script = 'echo $$ "$STEWARD_HEAVY"; exec sleep 300'
    ran = start(CHECKOUT / "bin" / "steward", "heavy", "--", "sh", "-c", script)
    inner, outer = ran.stdout.readline().split()
    ran.stderr.close()  # nobody reads what steward says: the exit code stays
    assert ran.wait(timeout=TIMEOUT) == 124 and process.start_time(int(inner)) is None
    start("sleep", "300", STEWARD_HEAVY=outer)  # as from a daemon the ended run left: it asks for a place
    assert len(line(project)) == 1


@pytest.mark.parametrize(
    ("wrong", "where"),
    [
        (["true"], "."),
        (["--no", "--", "true"], "."),
        (["--", "none-such"], "."),
        (["--", "true"], "local"),
        (["resume", "hunter2pw"], "."),
    ],
    ids=["no dashes", "unknown option", "no such command", "refused under local", "more than an action"],
)
def test_what_steward_could_not_run_exits_as_no_failed_test_does(project, wrong, where):
    ran = steward("heavy", *wrong, cwd=project / where)
    assert ran.returncode == 125 and "hunter2pw" not in ran.stderr  # which may be a secret


@pytest.mark.parametrize(("cpus", "most"), [(4, 1), (16, 2), (18, 3)])
def test_a_host_has_a_place_for_every_6_of_its_cpus_unless_the_project_sets_them(
    project, monkeypatch, cpus, most
):
    monkeypatch.setattr(os, "cpu_count", lambda: cpus)
    assert heavy.places(config.load(project)) == most
    limits(project, places=5)
    assert heavy.places(config.load(project)) == 5
