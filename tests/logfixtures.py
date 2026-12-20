"""A root's log as tests write and read it: a lane's event (`report`), a peer host's lines (`forge`), an
expectation (`expect`), an owner request (`owner_request`, `NEED`, `REMINDER`), the clocks they are written at
(`T0`, `LATER`), the lines of a kind (`logged`), dispatch ids masked (`masked`), and the blob store made a
link (`planted`)."""

import json
import os
import re
import time

from helpers import steward

from steward import events, lanes
from steward.clock import Hlc

T0 = "2026-10-16T10:00:00Z"
LATER = {"STEWARD_CLOCK": "2026-10-16T11:00:00Z"}  # an hour on: past every stall and unpushed threshold


def masked(line):
    return re.sub(r"\bd_\w+", "d_*", line)


def report(root, lane, kind, data, clock=T0):
    lanes.append(root, lane, kind, data, {**os.environ, "STEWARD_CLOCK": clock}, by=lanes.actor(lane))


def logged(root, kind):
    lines = steward("log", "--json", "--kind", kind, cwd=root).stdout.splitlines()
    return [json.loads(line) for line in lines]


def expect(root, *args, clock=T0):
    result = steward("expect", "add", *args, cwd=root, env={"STEWARD_CLOCK": clock})
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


NEED = (
    "--need",
    "the archive bucket's key",
    "--why",
    "the nightly backup",
    "--step",
    "`steward secret set k`",
)
REMINDER = "the archive bucket's key: `steward secret set k`"


def owner_request(root, *check):
    result = steward("owner", "request", *NEED, *check, cwd=root, env={"STEWARD_CLOCK": T0})
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def forge(root, kind, *forged):
    """`kind` lines of lane_1 a peer host's log holds after every line this host wrote, as a lane may write
    them: each `(ts, data)`, at a clock a minute past this host's, within the day it may run ahead."""
    lines, hlc = [], str(Hlc(int(time.time() * 1000) + 60_000, 0))
    for ts, data in forged:
        line = {"v": 1, "id": events.ulid(0), "ts": ts, "hlc": hlc, "host": "peer-0001"}
        line |= {"epoch": 0, "actor": "lane:lane_1", "kind": kind, "subject": "lane:lane_1"}
        lines.append(json.dumps({**line, "data": data}) + "\n")
    (peer := root / "state" / "log" / "peer-0001").mkdir(exist_ok=True)
    with (peer / "2026-10-16.jsonl").open("a") as log:
        log.write("".join(lines))


def planted(root):
    """The blob store, made a link as a lane may make it, which steward refuses to use (#274)."""
    store = root / "state" / "blobs"
    store.rename(store.with_name("elsewhere"))
    store.symlink_to("elsewhere")
    return store
