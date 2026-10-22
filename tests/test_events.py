import json
import multiprocessing
import os
from pathlib import Path

import pytest
from helpers import steward

from steward import blobs, events, lanes


def host_env(home, name, **extra):
    """The environment of another machine: its own config directory, so its own host id."""
    return {**os.environ, "XDG_CONFIG_HOME": str(home / f"{name}-config"), **extra}


def log_lines(root):
    return [json.loads(line) for line in steward("log", "--json", "--project", str(root)).stdout.splitlines()]


def _append_many(root, count):
    for number in range(count):
        events.append(Path(root), "test.tick", actor="root", data={"n": number}, environ=os.environ)


def test_concurrent_appenders_never_interleave_and_their_clock_only_rises(project):
    context = multiprocessing.get_context("spawn")
    workers = [context.Process(target=_append_many, args=(str(project), 200)) for _ in range(8)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()
    assert [worker.exitcode for worker in workers] == [0] * 8

    files = events.log_files(project)
    lines = [line for file in files for line in file.read_bytes().split(b"\n")[:-1]]
    parsed = [json.loads(line) for line in lines]
    assert len(parsed) == 1600
    assert len({event["id"] for event in parsed}) == 1600
    assert all(file.read_bytes().endswith(b"\n") for file in files)
    clocks = [event["hlc"] for event in parsed]
    assert clocks == sorted(clocks) and len(set(clocks)) == 1600


def test_a_fifo_named_like_a_day_file_holds_no_lines_and_blocks_no_append(project):
    # A lane can make one in a log directory: main opened it blocking for the latest clock, so every append
    # hung (#206). It is no day file: the note is written and read.
    for host in (events.host_id(os.environ), "other-0000"):
        (events.log_dir(project) / host).mkdir(parents=True, exist_ok=True)
        os.mkfifo(events.log_dir(project) / host / "2099-01-01.jsonl")
    noted = steward("note", "after", "--project", str(project), timeout=30)
    assert noted.returncode == 0, noted.stderr
    assert [event["data"]["text"] for event in log_lines(project) if event["kind"] == "note"] == ["after"]


@pytest.mark.parametrize("unusable", ["link", "fifo", "fifo a lane holds open"])
def test_an_append_to_a_day_file_that_is_no_regular_file_refuses_in_one_line(project, tmp_path, unusable):
    # The readers skip such a day file, so a line written there is never read back: 1f4f751's append exited 0
    # and wrote through a link to its target, or into a FIFO a lane holds open. One no reader holds must
    # refuse at once, not wait for a reader (#206).
    day = events.log_dir(project) / events.host_id(os.environ) / "2099-01-01.jsonl"
    day.parent.mkdir(parents=True, exist_ok=True)
    target, reader, clock = tmp_path / "outside", None, {"STEWARD_CLOCK": "2099-01-01T12:00:00Z"}
    target.touch()
    if unusable == "link":
        day.symlink_to(target)
    else:
        os.mkfifo(day)
        if unusable == "fifo a lane holds open":
            reader = os.open(day, os.O_RDONLY | os.O_NONBLOCK)
    try:
        noted = steward("note", "lost", "--project", str(project), env=clock, timeout=30)
        stray = target.read_bytes() if reader is None else os.read(reader, 4096)
    finally:
        if reader is not None:
            os.close(reader)
    assert noted.returncode == 1 and len(noted.stderr.splitlines()) == 1, noted.stderr
    assert stray == b""
    assert [event for event in log_lines(project) if event["kind"] == "note"] == []


def test_a_host_an_hour_behind_orders_its_new_events_after_what_it_has_read(project, isolated_env):
    ahead = host_env(isolated_env, "a", STEWARD_CLOCK="2026-10-16T00:30:00Z")
    behind = host_env(isolated_env, "b", STEWARD_CLOCK="2026-10-15T23:30:00Z")
    stepped_back = {**ahead, "STEWARD_CLOCK": "2026-10-15T23:00:00Z"}
    order = [
        (ahead, "a1"),
        (ahead, "a2"),
        (behind, "b1"),
        (behind, "b2"),
        (stepped_back, "a3"),
        (stepped_back, "a4"),
    ]
    for env, text in order:
        assert steward("note", text, "--project", str(project), env=env).returncode == 0

    logged = log_lines(project)
    assert [event["data"]["text"] for event in logged] == [text for _, text in order]
    assert len({event["hlc"] for event in logged}) == len(order)
    hosts = [event["host"] for event in logged]
    assert hosts[0] == hosts[1] == hosts[4] == hosts[5] != hosts[2] == hosts[3]
    assert {path.name for path in events.log_dir(project).iterdir()} == set(hosts)


def test_an_appender_moves_a_dead_writers_fragment_to_a_blob(project):
    assert steward("note", "first", "--project", str(project)).returncode == 0
    (day,) = events.log_files(project)
    fragment = (
        b'{"v":1,"id":"01DEAD","kind":"note","data":{"text":"cut \\ud83d\\ude00'  # as an ASCII writer escapes
    )
    with day.open("ab") as file:
        file.write(fragment)
    assert [event["data"]["text"] for event in log_lines(project)] == ["first"]

    assert steward("note", "second", "--project", str(project)).returncode == 0
    logged = log_lines(project)
    assert [event["kind"] for event in logged] == ["note", "log.fragment", "note"]
    repair = logged[1]["data"]
    assert (repair["file"], repair["bytes"]) == (f"{day.parent.name}/{day.name}", len(fragment))
    assert blobs.get(project, repair["blob"]) == fragment
    assert all(json.loads(line) for line in day.read_bytes().splitlines())

    assert steward("cache", "rebuild", "--project", str(project)).returncode == 0
    assert log_lines(project) == logged


def test_long_text_moves_to_a_blob_so_the_line_stays_short(project):
    text = "the brief " * 1000
    assert steward("note", text, "--project", str(project)).returncode == 0
    (day,) = events.log_files(project)
    line = day.read_bytes()
    assert len(line) <= events.MAX_LINE
    ref = json.loads(line)["data"]["text"]
    assert steward("blob", "cat", ref, "--project", str(project)).stdout == text


def test_a_lane_notes_as_itself(project):
    lanes.write_record(project, "lane_01X", {"backend": "plain", "kind": "author"})
    assert (
        steward("note", "lane says", "--project", str(project), env={"STEWARD_LANE": "lane_01X"}).returncode
        == 0
    )
    assert steward("note", "root says", cwd=project).returncode == 0
    assert [event["actor"] for event in log_lines(project)] == ["lane:lane_01X", "root"]


@pytest.mark.parametrize("linked", [False, True], ids=["local", "symlinked local"])
@pytest.mark.parametrize(
    ("where", "actor"),
    [
        ("root", "root"),
        ("src", "root"),
        ("worktree", "lane:lane_01W"),
        ("local", None),
        ("root, from an Orca lane", "lane:lane_01W"),
    ],
)
def test_a_note_credits_who_runs_it_by_real_path(project, tmp_path, linked, where, actor):
    # Only a lane is under local/, so a note there in no live lane's worktree is refused, never root's; the
    # lookup compares real paths, so a symlinked local/ does not lose the lane, nor an Orca lane that cds to
    # the root, whose ORCA_WORKTREE_ID names its worktree by the real path git records.
    if linked:
        (tmp_path / "elsewhere").mkdir()
        (project / "local").symlink_to(tmp_path / "elsewhere")
    worktree = project / "local" / "worktrees" / "lane_01W"  # as `lane start` records it, through local/
    (worktree / "src").mkdir(parents=True)
    (project / "src").mkdir(exist_ok=True)
    lanes.write_record(project, "lane_01W", {"backend": "plain", "kind": "author", "worktree": str(worktree)})
    cwd = {
        "root": project,
        "src": project / "src",
        "worktree": worktree / "src",
        "local": worktree.parent,
        "root, from an Orca lane": project,
    }[where]
    env = {"ORCA_WORKTREE_ID": f"repo::{os.path.realpath(worktree)}"} if "Orca" in where else {}
    noted = steward("note", "who wrote this", "--project", str(project), cwd=cwd, env=env)
    assert noted.returncode == (0 if actor else 1), noted.stderr
    noters = [event["actor"] for event in log_lines(project) if event["kind"] == "note"]
    assert noters == ([actor] if actor else []), noted.stderr


@pytest.mark.parametrize("looping", ["local", "worktree"])
def test_a_symlink_loop_leaves_the_coordinator_its_role(project, looping):
    # Python 3.11's Path.resolve() raises on a loop, which killed doctor and refused every coordinator write.
    if looping == "local":
        (project / "local").symlink_to("local")
    else:
        worktree = project / "local" / "worktrees" / "lane_01W"
        worktree.parent.mkdir(parents=True)
        worktree.symlink_to(worktree)
        lanes.write_record(
            project, "lane_01W", {"backend": "plain", "kind": "author", "worktree": str(worktree)}
        )
    doctor = steward("doctor", "--json", cwd=project)
    assert json.loads(doctor.stdout)["role"] == "coordinator", doctor.stderr
    pinned = steward("pin", "x", cwd=project)
    assert pinned.returncode == 0, pinned.stderr


@pytest.mark.parametrize("escaped", ["a\\nghp_", "\\u0067hp_"], ids=["newline", "unicode"])
def test_a_fragment_hiding_a_token_behind_a_json_escape_is_refused(project, escaped):
    # Decoded, `\n` puts a newline before the token, and `\u0067` is its first letter; the raw text shows
    # neither token, so only scrubbing the decoded strings sees them.
    assert steward("note", "first", "--project", str(project)).returncode == 0
    (day,) = events.log_files(project)
    fragment = ('{"v":1,"id":"01DEAD","kind":"note","data":{"text":"' + escaped + "A" * 36).encode()
    with day.open("ab") as file:
        file.write(fragment)

    assert steward("note", "second", "--project", str(project)).returncode == 0
    repair = log_lines(project)[1]["data"]
    assert "blob" not in repair
    assert repair["refused"].endswith("(GitHub token)")
    assert not list((project / "state" / "blobs").rglob("*"))


@pytest.mark.parametrize("moment", ["1969-12-31T23:59:59Z", "2286-11-21T00:00:00Z"], ids=["pre-epoch", "far"])
def test_a_clock_the_event_clock_cannot_encode_is_refused_before_writing(project, moment):
    with pytest.raises(ValueError, match="outside the event clock"):
        events.append(project, "note", actor="root", environ={**os.environ, "STEWARD_CLOCK": moment})
    assert events.log_files(project) == []


def test_a_clock_at_its_largest_value_refuses_to_advance_before_changing_anything(project):
    # A synced log can end at the largest clock; one past it would be 14 digits and sort before it. A dead
    # writer's fragment stays where it is, since its log.fragment event could not be written either.
    assert steward("note", "first", "--project", str(project)).returncode == 0
    (own,) = events.log_files(project)
    with own.open("ab") as file:
        file.write(b'{"v":1,"id":"01DEAD"')
    before = own.read_bytes()
    other = events.log_dir(project) / "other-0000"
    other.mkdir()
    (other / "2286-11-20.jsonl").write_bytes(b'{"id":"01A","hlc":"9999999999999-9999"}\n')
    with pytest.raises(ValueError, match="cannot advance"):
        events.append(project, "note", actor="root", environ=os.environ)
    assert own.read_bytes() == before
    assert sorted(events.log_files(project)) == sorted([own, other / "2286-11-20.jsonl"])
    assert not list((project / "state" / "blobs").rglob("*"))


@pytest.mark.parametrize("number", [float("nan"), float("inf")], ids=["nan", "infinity"])
def test_a_number_json_cannot_hold_is_refused_before_writing(project, number):
    # Bare NaN or Infinity is not JSON; a long text alongside shows nothing reaches the blob store either.
    data = {"n": number, "text": "x" * 5000}
    with pytest.raises(events.EventError, match="cannot be written as JSON"):
        events.append(project, "note", actor="root", data=data, environ=os.environ)
    assert events.log_files(project) == []
    assert not list((project / "state" / "blobs").rglob("*"))
