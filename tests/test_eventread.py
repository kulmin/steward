import itertools
import json
import os
import tracemalloc

import pytest
from helpers import steward
from test_cacheingest import ARABIC_INDIC
from test_events import log_lines

from steward import (
    eventread,
    events,
)


def test_a_fifo_named_like_a_day_file_holds_no_lines_and_blocks_no_append(project):
    # A lane can make one in a log directory: main opened it blocking for the latest clock, so every append
    # hung (#206). It is no day file: the note is written and read.
    for host in (events.host_id(project, os.environ, create=False), "other-0000"):
        (eventread.log_dir(project) / host).mkdir(parents=True, exist_ok=True)
        os.mkfifo(eventread.log_dir(project) / host / "2099-01-01.jsonl")
    noted = steward("note", "after", "--project", str(project), timeout=30)
    assert noted.returncode == 0, noted.stderr
    assert [event["data"]["text"] for event in log_lines(project) if event["kind"] == "note"] == ["after"]


def test_a_file_named_like_a_day_in_another_scripts_digits_is_no_day_file(project):
    # Its name sorts after every day file's, so it was its host's newest, the one `latest` reads the clock
    # from: a lane's file there hid that host's highest clock (#452). It holds no lines.
    planted = eventread.log_dir(project) / "other-0000" / f"{'2026-10-16'.translate(ARABIC_INDIC)}.jsonl"
    planted.parent.mkdir(parents=True)
    line = {"v": 1, "id": "01P", "ts": "2026-10-16T00:00:00.000Z", "hlc": "1792097240990-0000"}
    line |= {"host": "other-0000", "epoch": 0, "actor": "root", "kind": "note", "subject": ""}
    planted.write_text(json.dumps({**line, "data": {"text": "planted"}}) + "\n")
    noted = steward("note", "after", "--project", str(project))
    assert noted.returncode == 0, noted.stderr
    assert [event["data"]["text"] for event in log_lines(project) if event["kind"] == "note"] == ["after"]


@pytest.mark.parametrize("whose", ["another host's", "this host's"])
def test_an_append_after_a_long_line_reads_a_bounded_tail_of_each_log(project, whose):
    # The latest clock is read from each log's last 2 MiB, and a dead writer's fragment from its last byte, so
    # no line's length slows an append (#211).
    host = "other-0000" if whose == "another host's" else events.host_id(project, os.environ, create=False)
    directory = eventread.log_dir(project) / host
    directory.mkdir(parents=True)
    line = b'{"hlc":"1792097240990-0000"}\n' + b"x" * 16 * 2**20
    (directory / "2026-10-16.jsonl").write_bytes(line + (b"\n" if host == "other-0000" else b""))
    tracemalloc.start()
    try:
        event = events.append(project, "note", actor="root", environ=os.environ)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 8 * 2**20
    today = sorted((eventread.log_dir(project) / event["host"]).iterdir())[-1]
    written = [json.loads(line) for line in today.read_bytes().splitlines()]
    assert [entry["kind"] for entry in written] == [
        *(["log.fragment"] if host != "other-0000" else []),
        "note",
    ]
    assert written[-1]["id"] == event["id"]


def test_a_line_past_the_bound_without_holes_is_passed_over_once(tmp_path, monkeypatch):
    # Its blocks are read once, and the lines on both sides of it still are.
    # Blocks smaller than any read buffer, so a buffered read would run ahead of where the skip starts.
    monkeypatch.setattr(eventread, "MAX_READ", 64)
    monkeypatch.setattr(eventread, "CHUNK", 512)
    file = tmp_path / "2099-01-01.jsonl"
    file.write_bytes(b'{"a":1}\n' + b"x" * 8 * eventread.CHUNK + b'\n{"b":2}\n')
    lines = list(itertools.islice(eventread.complete_lines(tmp_path, file, 0), 4))
    assert [line for line, _ in lines] == [b'{"a":1}', None, b'{"b":2}']
    assert [end for _, end in lines] == [8, file.stat().st_size - 8, file.stat().st_size]


@pytest.mark.parametrize("line", ["bare", "event"])
def test_a_clock_far_ahead_of_this_hosts_stops_no_write(project, line):
    # One lane-written line at the largest clock refused every write of every host it synced to (#452): a
    # clock more than a day ahead is an invalid line, which the cache skips, naming it, and the clock passes.
    planted = eventread.log_dir(project) / "host-planted" / "2026-11-08.jsonl"
    planted.parent.mkdir(parents=True)
    far = {"hlc": "9999999999999-9999"}
    if line == "event":
        far |= {"v": 1, "id": "01FAR", "ts": "2026-11-08T00:00:00.000Z", "host": "host-planted", "epoch": 0}
        far |= {"actor": "root", "kind": "note", "subject": "", "data": {"text": "far"}}
    planted.write_text(json.dumps(far) + "\n")
    noted = steward("note", "after", "--project", str(project))
    assert noted.returncode == 0, noted.stderr
    logged = steward("log", "--json", "--project", str(project))
    notes = [json.loads(entry) for entry in logged.stdout.splitlines()]
    assert [entry["data"]["text"] for entry in notes if entry["kind"] == "note"] == ["after"]
    assert f"skipped an invalid line in {planted}, line 1 after byte 0" in logged.stderr
