import errno
import json
import multiprocessing
import os
import time
from pathlib import Path

import pytest
from helpers import TIMEOUT, steward
from rootfixtures import on_host

from steward import (
    blobs,
    eventread,
    events,
    safefiles,
)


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
    deadline = time.monotonic() + TIMEOUT  # one bound for all: a deadlocked lock holds every worker
    for worker in workers:
        worker.join(deadline - time.monotonic())
    exits = [worker.exitcode for worker in workers]
    assert exits == [0] * 8, f"the appenders' exits after at most {TIMEOUT} s, None for one still appending"

    files = eventread.log_files(project)
    lines = [line for file in files for line in file.read_bytes().split(b"\n")[:-1]]
    parsed = [json.loads(line) for line in lines]
    assert len(parsed) == 1600
    assert len({event["id"] for event in parsed}) == 1600
    assert all(file.read_bytes().endswith(b"\n") for file in files)
    clocks = [event["hlc"] for event in parsed]
    assert clocks == sorted(clocks) and len(set(clocks)) == 1600


@pytest.mark.parametrize("unusable", ["link", "fifo", "fifo a lane holds open"])
def test_an_append_to_a_day_file_that_is_no_regular_file_refuses_in_one_line(
    project, tmp_path, monkeypatch, unusable
):
    # The readers skip such a day file, so a line written there is never read back: 1f4f751's append exited 0
    # and wrote through a link to its target, or into a FIFO a lane holds open. One no reader holds must
    # refuse at once, not wait for a reader (#206). A link's first hop may read as steward's own day file
    # moved elsewhere while its chain ends at a file of the owner's, which 4f1035d's remedy then had the owner
    # copy into the synced log: steward follows no link, so its remedy is to remove it.
    day = eventread.log_dir(project) / events.host_id(project, os.environ, create=False) / "2099-01-01.jsonl"
    day.parent.mkdir(parents=True, exist_ok=True)
    target, reader, clock = tmp_path / "outside", None, {"STEWARD_CLOCK": "2099-01-01T12:00:00Z"}
    monkeypatch.setenv("STEWARD_CLOCK", clock["STEWARD_CLOCK"])  # this process's cache reads at it too
    target.touch()
    if unusable == "link":
        hop = tmp_path / "x" / day.relative_to(project)
        hop.parent.mkdir(parents=True)
        hop.symlink_to(target)
        day.symlink_to(hop)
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
    if unusable == "link":
        line = f"{day} is a link, so steward does not use it: {safefiles.REMEDY}. It leads to: {hop}"
        assert noted.stderr == f"steward note: {line}\n"
        day.unlink()  # the remedy
        assert steward("note", "kept", "--project", str(project), env=clock, timeout=30).returncode == 0
        assert [event["data"]["text"] for event in log_lines(project) if event["kind"] == "note"] == ["kept"]
        assert target.read_bytes() == b""


def test_a_host_an_hour_behind_orders_its_new_events_after_what_it_has_read(project):
    ahead, behind, stepped_back = "2026-10-16T00:30:00Z", "2026-10-15T23:30:00Z", "2026-10-15T23:00:00Z"
    order = [
        ("a-0000", ahead, "a1"),
        ("a-0000", ahead, "a2"),
        ("b-0000", behind, "b1"),
        ("b-0000", behind, "b2"),
        ("a-0000", stepped_back, "a3"),
        ("a-0000", stepped_back, "a4"),
    ]
    for host, clock, text in order:
        with on_host(project, host):
            note = steward("note", text, "--project", str(project), env={"STEWARD_CLOCK": clock})
        assert note.returncode == 0

    logged = log_lines(project)
    assert [event["data"]["text"] for event in logged] == [text for _, _, text in order]
    assert len({event["hlc"] for event in logged}) == len(order)
    hosts = [event["host"] for event in logged]
    assert hosts[0] == hosts[1] == hosts[4] == hosts[5] != hosts[2] == hosts[3]
    assert {path.name for path in eventread.log_dir(project).iterdir()} == set(hosts)


@pytest.mark.parametrize("whole", [False, True], ids=["partial", "an event but its newline"])
def test_an_appender_ends_a_dead_writers_fragment_in_place(project, monkeypatch, whole):
    # Ended, never cut, so no failed append can lose it (#213); a whole event becomes a line, and the clocks
    # after it rise past its own.
    clock = {"STEWARD_CLOCK": "2099-01-01T12:00:00Z"}
    monkeypatch.setenv("STEWARD_CLOCK", clock["STEWARD_CLOCK"])  # this process's cache reads at it too
    assert steward("note", "first", "--project", str(project), env=clock).returncode == 0
    if whole:
        assert steward("note", "dead", "--project", str(project), env=clock).returncode == 0
    (day,) = eventread.log_files(project)
    if whole:
        os.truncate(day, day.stat().st_size - 1)
    else:
        with day.open("ab") as file:
            file.write(b'{"v":1,"id":"01DEAD","kind":"note","data":{"text":"cut')
    before = day.read_bytes()
    assert [event["data"]["text"] for event in log_lines(project)] == ["first"]

    assert steward("note", "second", "--project", str(project), env=clock).returncode == 0
    logged = log_lines(project)
    assert [event["kind"] for event in logged] == [
        "note",
        *(["note"] if whole else []),
        "log.fragment",
        "note",
    ]
    assert logged[-2]["data"] == {"file": f"{day.parent.name}/{day.name}", "end": len(before)}
    assert day.read_bytes().startswith(before + b"\n")
    assert len({event["hlc"] for event in logged}) == len(logged)
    assert not list((project / "state" / "blobs").rglob("*"))

    assert steward("cache", "rebuild", "--project", str(project)).returncode == 0
    assert log_lines(project) == logged


def test_long_text_moves_to_a_blob_so_the_line_stays_short(project):
    text = "the brief " * 1000
    assert steward("note", text, "--project", str(project)).returncode == 0
    (day,) = eventread.log_files(project)
    line = day.read_bytes()
    assert len(line) <= events.MAX_LINE
    ref = json.loads(line)["data"]["text"]
    assert steward("blob", "cat", ref, "--project", str(project)).stdout == text


def test_a_long_note_the_blob_store_refuses_is_refused_in_one_line(project, tmp_path):
    # A lane can write state/, so the store may be a link: 96071b9's note let BlobError out as a traceback.
    (tmp_path / "elsewhere").mkdir()
    (project / "state" / "blobs").rmdir()
    (project / "state" / "blobs").symlink_to(tmp_path / "elsewhere")
    noted = steward("note", "the brief " * 1000, "--project", str(project))
    assert noted.returncode == 1 and len(noted.stderr.splitlines()) == 1, noted.stderr
    assert str(safefiles.planted(project / "state" / "blobs")) in noted.stderr
    assert not any(day.read_bytes() for day in eventread.log_files(project))  # at most an empty day file


@pytest.mark.parametrize("obstacle", ["symlink", "directory"])
def test_a_write_refused_after_a_dead_writers_fragment_leaves_the_fragment_in_place(project, obstacle):
    # Every file is opened before any write (#213): today's file refuses, so yesterday's fragment stays.
    env = {**os.environ, "STEWARD_CLOCK": "2099-01-01T12:00:00Z"}
    events.append(project, "note", actor="root", environ=env)
    (own,) = eventread.log_files(project)
    with own.open("ab") as file:
        file.write(b'{"partial')
    before = own.read_bytes()
    today = own.with_name("2099-01-02.jsonl")
    today.symlink_to(own.name) if obstacle == "symlink" else today.mkdir()
    with pytest.raises(OSError):
        events.append(project, "note", actor="root", environ={**env, "STEWARD_CLOCK": "2099-01-02T12:00:00Z"})
    assert own.read_bytes() == before
    assert not list((project / "state" / "blobs").rglob("*"))


@pytest.mark.parametrize(
    "failure",
    [OSError(errno.ENOSPC, "No space left on device"), KeyboardInterrupt()],
    ids=["full disk", "interrupt"],
)
@pytest.mark.parametrize("day", ["2099-01-01", "2099-01-02"], ids=["same file", "next file"])
def test_a_failed_append_leaves_every_reader_on_a_line_boundary(project, monkeypatch, day, failure):
    # The event fails half written, after the record of a dead writer's fragment that a reader then passes:
    # no file shrinks below it, no blob is left, and the next append ends what the failure left too.
    env = {**os.environ, "STEWARD_CLOCK": "2099-01-01T12:00:00Z"}
    events.append(project, "note", actor="root", environ=env)
    (own,) = eventread.log_files(project)
    with own.open("ab") as file:
        file.write(b'{"partial')
    later = {**env, "STEWARD_CLOCK": f"{day}T12:00:00Z"}
    monkeypatch.setenv("STEWARD_CLOCK", later["STEWARD_CLOCK"])  # this process's cache reads at it too
    write, passed = events._write, {}

    def failing(descriptor, data):
        if b'"kind":"note"' not in data:
            return write(descriptor, data)
        write(descriptor, data[:10])
        passed.update({file: file.read_bytes() for file in eventread.log_files(project)})
        assert [event["kind"] for event in log_lines(project)] == ["note", "log.fragment"]
        raise failure

    with monkeypatch.context() as patched:
        patched.setattr(events, "_write", failing)
        with pytest.raises(type(failure)):
            events.append(project, "note", actor="root", environ=later)
    assert all(file.read_bytes().startswith(content) for file, content in passed.items())
    assert not list((project / "state" / "blobs").rglob("*"))
    events.append(project, "note", actor="root", environ=later)
    logged = [event["kind"] for event in log_lines(project)]
    assert logged == ["note", "log.fragment", "log.fragment", "note"]
    assert steward("cache", "rebuild", "--project", str(project)).returncode == 0
    assert [event["kind"] for event in log_lines(project)] == logged


def test_an_append_interrupted_at_its_first_write_hides_no_fragment(project, monkeypatch):
    # Interrupted before it ends the fragment, the append leaves only the next day's file, empty: the next
    # append passes that file and ends the fragment in the one before.
    env = {**os.environ, "STEWARD_CLOCK": "2099-01-01T12:00:00Z"}
    events.append(project, "note", actor="root", environ=env)
    (own,) = eventread.log_files(project)
    with own.open("ab") as file:
        file.write(b'{"partial')
    later = {**env, "STEWARD_CLOCK": "2099-01-02T12:00:00Z"}
    monkeypatch.setenv("STEWARD_CLOCK", later["STEWARD_CLOCK"])  # this process's cache reads at it too

    def interrupted(descriptor, data):
        raise KeyboardInterrupt

    with monkeypatch.context() as patched:
        patched.setattr(events, "_write", interrupted)
        with pytest.raises(KeyboardInterrupt):
            events.append(project, "note", actor="root", environ=later)
    assert own.with_name("2099-01-02.jsonl").read_bytes() == b""
    events.append(project, "note", actor="root", environ=later)
    assert [event["kind"] for event in log_lines(project)] == ["note", "log.fragment", "note"]


@pytest.mark.parametrize("moment", ["1969-12-31T23:59:59Z", "2286-11-21T00:00:00Z"], ids=["pre-epoch", "far"])
def test_a_clock_the_event_clock_cannot_encode_is_refused_before_writing(project, moment):
    with pytest.raises(ValueError, match="outside the event clock"):
        events.append(project, "note", actor="root", environ={**os.environ, "STEWARD_CLOCK": moment})
    assert eventread.log_files(project) == []


def test_a_clock_at_its_largest_value_refuses_to_advance_before_changing_anything(project):
    # A synced log can end at the largest clock, within a day of it; one past it would be 14 digits and sort
    # before it. A dead writer's fragment stays where it is, since its log.fragment event could not be written
    # either, and the refusal names the line that holds that clock (#452).
    assert steward("note", "first", "--project", str(project)).returncode == 0
    (own,) = eventread.log_files(project)
    with own.open("ab") as file:
        file.write(b'{"v":1,"id":"01DEAD"')
    before = own.read_bytes()
    other = eventread.log_dir(project) / "other-0000"
    other.mkdir()
    largest = {
        "id": "01A",
        "hlc": "9999999999999-9999",
        "host": "other-0000",
        "actor": "root",
        "kind": "note",
    }
    (other / "2286-11-20.jsonl").write_text('{"id":"01Z"}\n' + json.dumps({**largest, "subject": ""}) + "\n")
    late = {**os.environ, "STEWARD_CLOCK": "2286-11-20T00:00:00Z"}
    with pytest.raises(ValueError, match="cannot advance") as refused:
        events.append(project, "note", actor="root", environ=late)
    assert str(refused.value).endswith(f"; it is the clock of line 2 of {other / '2286-11-20.jsonl'}")
    assert own.read_bytes() == before
    assert sorted(eventread.log_files(project)) == sorted([own, other / "2286-11-20.jsonl"])
    assert not list((project / "state" / "blobs").rglob("*"))


@pytest.mark.parametrize("number", [float("nan"), float("inf")], ids=["nan", "infinity"])
def test_a_number_json_cannot_hold_is_refused_before_writing(project, number):
    # Bare NaN or Infinity is not JSON; a long text alongside shows nothing reaches the blob store either.
    data = {"n": number, "text": "x" * 5000}
    with pytest.raises(events.EventError, match="cannot be written as JSON"):
        events.append(project, "note", actor="root", data=data, environ=os.environ)
    assert eventread.log_files(project) == []
    assert not list((project / "state" / "blobs").rglob("*"))


def test_a_refused_oversized_event_leaves_the_blob_store_as_it_was(project):
    # Its size is decided before any blob is written (#378); the blob of a field an earlier event moved stays,
    # as blobs are content-addressed and shared.
    shared = "the brief " * 500
    events.append(project, "note", actor="root", data={"text": shared}, environ=os.environ)
    store = project / "state" / "blobs"
    before = {path: path.read_bytes() for path in store.rglob("*") if path.is_file()}
    data = {"text": shared, "other": "another brief " * 500, "long": "x" * events.MAX_LINE}
    with pytest.raises(events.EventError, match="even with its fields in blobs"):
        events.append(project, "note", actor="root", data=data, environ=os.environ, inline=("long",))
    assert {path: path.read_bytes() for path in store.rglob("*") if path.is_file()} == before


def test_an_event_refused_after_its_size_is_decided_leaves_the_blob_store_as_it_was(project, tmp_path):
    # Its own contents and moved fields are stored only once every clock and file check has passed (#379):
    # 8ac3efb stored them before `own_file` refused today's day file, a link, so nothing named them.
    day = eventread.log_dir(project) / events.host_id(project, os.environ, create=False) / "2099-01-01.jsonl"
    day.parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / "outside").touch()
    day.symlink_to(tmp_path / "outside")
    store = project / "state" / "blobs"
    before = {path: path.read_bytes() for path in store.rglob("*") if path.is_file()}
    environ = {**os.environ, "STEWARD_CLOCK": "2099-01-01T12:00:00Z"}
    content = b"the spec"
    data = {"spec": blobs.ref(content), "text": "the brief " * 500}
    with pytest.raises(OSError, match="is a link"):
        events.append(project, "note", actor="root", data=data, environ=environ, contents=(content,))
    assert {path: path.read_bytes() for path in store.rglob("*") if path.is_file()} == before


def test_every_field_an_accepted_event_moves_reads_back_from_its_blob(project):
    # _fit writes the moved fields' blobs only after deciding the size (#378); a reader needs each of them.
    data = {"text": "the brief " * 500, "other": "another brief " * 300, "short": "x"}
    events.append(project, "note", actor="root", data=dict(data), environ=os.environ)
    (day,) = eventread.log_files(project)
    written = json.loads(day.read_bytes())["data"]
    refs = {key: value for key, value in written.items() if value.startswith(blobs.PREFIX)}
    assert refs.keys() == {"text", "other"} and written["short"] == "x"
    assert {key: blobs.get(project, ref).decode() for key, ref in refs.items()} == {
        key: data[key] for key in refs
    }
