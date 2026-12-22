"""Fencing: each event carries its host's lease epoch, one written under an older epoch than the lease
before it is fenced (`cache.FENCED`), no reader of current state applies it, and the log's views mark it."""

import http.client
import json
import os
import re
import threading

import leasefixtures
import pytest
from helpers import steward
from leasefixtures import OTHER, SINCE, T0, at, host, machine, read, sync
from rootfixtures import on_host

from steward import cache, checks, events, expectwatch, githubissues, githubwatch, inboxlog
from steward.view import Viewer

# The fixture of the lease's tests
lab = leasefixtures.lab


def test_events_carry_their_host_s_epoch_and_one_written_under_an_older_epoch_is_fenced(lab):
    lab_host = host(lab.root)
    other = machine(lab, OTHER)
    assert steward("lease", "take", cwd=lab.root).returncode == 0
    assert steward("pin", "before", cwd=lab.root).returncode == 0
    assert steward("lease", "take", "--steal", "--reason", "partitioned", cwd=other).returncode == 0
    # The lab's machine has not seen the steal yet: its pin is under epoch 1, after epoch 2 began.
    assert steward("pin", "stale", cwd=lab.root).returncode == 0
    sync(other, lab.root)
    assert steward("pin", "after", cwd=lab.root).returncode == 0
    # The old holder's next take exempts its own events after that take alone: `stale` stays fenced
    assert steward("lease", "release", cwd=other).returncode == 0
    sync(other, lab.root)
    assert steward("lease", "take", cwd=lab.root).returncode == 0

    pins = steward("log", "--kind", "pin", "--json", cwd=lab.root).stdout.splitlines()
    epochs = {event["data"]["text"]: event["epoch"] for event in map(json.loads, pins)}
    assert epochs == {"before": 1, "stale": 1, "after": 2}
    shown = steward("now", cwd=lab.root).stdout
    lease_lines = shown.split("Lease\n")[1].split("Live lanes\n")[0].splitlines()
    assert re.fullmatch(f"  held by {lab_host} since {SINCE} \\(epoch 3\\)", lease_lines[0])
    fenced = f"  fenced: {SINCE}  {lab_host}  pin.added  pin:pin_\\w+: epoch 1, written under epoch 2, "
    assert len(lease_lines) == 2 and re.fullmatch(fenced + "never applied", lease_lines[1])
    assert [line.split()[1] for line in shown.split("Pins\n")[1].splitlines()] == ["before", "after"]
    marked = [
        line for line in steward("log", "--kind", "pin", cwd=lab.root).stdout.splitlines() if "stale" in line
    ]
    assert len(marked) == 1 and "  pin.added (fenced)  " in marked[0]


LANE = "lane_fenced"
SUBJECT = f"lane:{LANE}"


def met(root):
    expectwatch.tick(root, at(9))
    return read(root, lambda connection: connection.execute("SELECT state FROM expectations").fetchone()[0])


def marked_in_the_viewer_log(root):
    viewer = Viewer(root, os.environ, 0)
    threading.Thread(target=viewer.serve_forever, args=(0.05,), daemon=True).start()
    connection = http.client.HTTPConnection(*viewer.server_address, timeout=10)
    try:
        connection.request("GET", "/log")
        return "pin.added (fenced)" in connection.getresponse().read().decode()
    finally:
        connection.close()
        viewer.shutdown()
        viewer.server_close()


def marked_in_lane_show(root):
    """Whether `lane show` marks the fenced event in its text, and each event's `fenced` in its `--json`."""
    text = steward("lane", "show", LANE, cwd=root).stdout
    shown = json.loads(steward("lane", "show", LANE, "--json", cwd=root).stdout)["events"]
    return "  lane.done (fenced)  " in text, [(event["kind"], event["fenced"]) for event in shown]


# Each reader of current state: what the lab's host logs before the fenced event and after it, the fenced
# event (its kind, actor and data), and what the reader gives with the fenced event left out.
FENCED_READERS = {
    "inbox entries": (
        [],
        ("lane.done", "root", {"outcome": "succeeded"}),
        [],
        lambda root: read(root, inboxlog._entries),
        [],
    ),
    "expectations met": (
        [("expect.added", {"id": "exp_1", "lane": LANE, "what": "done", "due_at": "2026-11-02T00:00:00Z"})],
        ("lane.done", "root", {"outcome": "succeeded"}),
        [],
        met,
        "open",
    ),
    "failing checks": (
        [],
        ("check.alert", "monitor:checks", {"text": "down"}),
        [],
        lambda root: read(root, checks.outstanding),
        {},
    ),
    "pr history": (
        [],
        ("github.head", "monitor:github", {"repo": "kulmin/app", "pr": 7, "head": "a" * 40}),
        [],
        lambda root: read(root, githubwatch._history),
        {},
    ),
    "issues announced": (
        [],
        ("github.issues", "monitor:github", {"repo": "app", "since": T0, "held": [3]}),
        [],
        lambda root: read(root, githubissues.recorded),
        ({}, set()),
    ),
    "lane exited": (
        [("lane.started", {"lane": LANE, "kind": "author", "backend": "plain", "branch": "x"})],
        ("lane.ask", "root", {"question": "go on?"}),
        [("lane.exited", {"code": 1})],
        lambda root: read(
            root, lambda connection: connection.execute("SELECT status FROM lanes").fetchone()[0]
        ),
        "exited",
    ),
    "events query": (
        [],
        ("pin.added", "root", {"text": "stale"}),
        [],
        lambda root: read(root, lambda connection: [row["kind"] for row in cache.query(connection)]),
        ["lease.taken"],
    ),
    "viewer log": ([], ("pin.added", "root", {"text": "stale"}), [], marked_in_the_viewer_log, True),
    "lane show": (
        [("lane.started", {"lane": LANE, "kind": "author", "backend": "plain", "branch": "x"})],
        ("lane.done", "root", {"outcome": "succeeded"}),
        [],
        marked_in_lane_show,
        (True, [("lane.started", False), ("lane.done", True)]),
    ),
}


@pytest.mark.parametrize("reader", FENCED_READERS)
def test_no_reader_of_current_state_applies_a_fenced_event_and_the_log_views_mark_it(project, reader):
    before, (kind, actor, data), after, reads, unfenced = FENCED_READERS[reader]
    taken = {"host": host(project), "epoch": 2, "reason": "lab", "taken_at": T0, "released_at": None}
    events.append(project, "lease.taken", actor="root", subject="lease:2", data=taken, environ=at(1), epoch=2)

    def logged(entries, second):
        for logged_kind, logged_data in entries:
            events.append(
                project, logged_kind, actor="root", subject=SUBJECT, data=logged_data, environ=at(second)
            )

    logged(before, 2)
    with on_host(project, OTHER):  # it had not seen epoch 2
        events.append(project, kind, actor=actor, subject=SUBJECT, data=data, environ=at(3), epoch=1)
    logged(after, 4)
    assert reads(project) == unfenced
    marked = read(
        project, lambda connection: [row["fenced"] for row in cache.query(connection, kind=kind, fenced=True)]
    )
    assert marked == [1]
