"""What a lane or another host forges in the log: shown inert, and never taken for an id of steward's."""

import json
import re

import pytest
from helpers import LATER, T0, logged, report, steward

from steward import cache, events

# As a lane may write them: a CSI that clears the screen, an OSC 8 link, a carriage return, a C1 CSI, a bidi
# override and a zero-width space.
HOSTILE = "a\x1b[2J\x1b]8;;https://x.test\x1b\\b\x1b]8;;\x1b\\\rc\x9b31md\u202ee\u200bf"
INERT = r"a\x1b[2J\x1b]8;;https://x.test\x1b\b\x1b]8;;\x1b\ c\x9b31md\u202ee\u200bf"
# Every control but a line break, the bidi and zero-width marks among them.
CONTROLS = r"[\x00-\x09\x0b-\x1f\x7f-\x9f\u061c\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]"


@pytest.mark.parametrize(
    "surface",
    [
        ("now",),
        ("lane", "show", "lane_1"),
        ("lane", "list"),
        ("log",),
        ("expect", "list"),
        ("inbox", "drain"),
        (),
    ],
    ids=lambda surface: " ".join(surface) or "watch",
)
def test_text_a_lane_writes_shows_inert_on_every_terminal_surface_and_raw_in_the_log(
    project, watching, surface
):
    started = {"lane": "lane_1", "kind": "author", "backend": "plain", "branch": HOSTILE}
    report(project, "lane_1", "lane.started", started)
    report(project, "lane_1", "lane.heartbeat", {"phase": HOSTILE})
    report(project, "lane_1", "lane.ask", {"question": HOSTILE, "options": []})
    report(project, "lane_1", "note", {"text": HOSTILE})
    report(
        project, "lane_1", "expect.added", {"id": "exp_1", "what": HOSTILE, "due_at": "2026-10-16T10:01:00Z"}
    )
    if surface:
        result = steward(*surface, cwd=project)
        assert result.returncode == 0, result.stderr
        shown = result.stdout
    else:  # every watcher prints its lines through the one routine
        watcher = watching("expectations", project, LATER)
        assert watcher.line() == "START expectations -"
        shown = watcher.line()
    assert not re.search(CONTROLS, shown), shown
    assert INERT in re.sub(r"\n +", " ", shown), shown  # a drain keeps a text's lines, each indented
    assert logged(project, "lane.heartbeat")[0]["data"]["phase"] == HOSTILE


# An id a forged line may hold: an OSC that sets the terminal's title, a tab and a bidi override.
FORGED, FORGED_INERT = "x\x1b]0;pwned\x07\t\u202e", r"x\x1b]0;pwned\x07\t\u202e"


@pytest.mark.parametrize(
    "surface, expected",
    [
        (
            ("log",),
            [f"steward: skipped an invalid line in {{}}/otherhost-{FORGED_INERT}/2026-10-16.jsonl, line 1 "],
        ),
        (
            (),
            [f"steward: skipped an invalid line in {{}}/otherhost-{FORGED_INERT}/2026-10-16.jsonl, line 1 "],
        ),
    ],
    ids=["log", "watch"],
)
def test_ids_a_synced_log_forges_show_inert_on_stderr_and_the_watcher_start_line(
    project, watching, surface, expected
):
    other = project / "state" / "log" / f"otherhost-{FORGED}"
    other.mkdir()

    def line(order, actor, kind, subject, data):
        forged = {"v": 1, "id": events.ulid(order), "ts": T0, "hlc": "1789999999999-0000", "host": other.name}
        return forged | {"epoch": 0, "actor": actor, "kind": kind, "subject": subject, "data": data}

    lane = f"lane:lane_{FORGED}"
    lines = [
        line(0, lane, "lane.started", lane, {"lane": f"lane_{FORGED}"}),
        line(2, "monitor:inbox", "monitor.started", "monitor:inbox", {}),
    ]
    (other / "2026-10-16.jsonl").write_text("".join(f"{json.dumps(line)}\n" for line in ["torn", *lines]))
    if surface:
        errors = steward(*surface, cwd=project, timeout=20).stderr
    else:  # the lanes watcher warns of the torn line as it refreshes, and starts from a cursor a forged
        # line set
        monitor = {"last_event": f"ev_{FORGED}", "cursor": None}
        directory = cache.monitors_dir(project)
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "lanes.json").write_text(json.dumps(monitor))
        watcher = watching("lanes", project, LATER)
        assert watcher.line() == f"START lanes ev_{FORGED_INERT}"
        watcher.quiet()
        watcher.stop()
        errors = watcher.process.stderr.read().decode()
    assert not re.search(CONTROLS, errors), errors
    for line in expected:
        assert line.format(project / "state" / "log") in errors, errors


@pytest.mark.parametrize("kind", ["pin.added", "inbox.delivery"])
def test_a_pin_or_a_delivery_a_lane_forged_under_a_long_id_is_none(project, kind):
    # A lane may forge a pin or a delivery under an id longer than a line, which `unpin` names in its subject
    # and an ack lists, so the coordinator's command failed on it (#289). An id steward never makes is none.
    ident = "X" * 5000
    forged = {"v": 1, "id": events.ulid(0), "ts": T0, "hlc": "1789999999999-0000", "host": "peer-0001"}
    forged |= {"epoch": 0, "actor": "lane:lane_1", "kind": kind, "subject": "", "data": {"id": ident}}
    (peer := project / "state" / "log" / "peer-0001").mkdir()
    (peer / "2026-10-16.jsonl").write_text(json.dumps(forged) + "\n")
    if kind == "pin.added":
        refused = steward("unpin", ident, cwd=project)
        assert (refused.returncode, refused.stderr) == (1, f"steward unpin: no pin {ident}\n")
    else:
        drained = steward("inbox", "drain", cwd=project)
        assert (drained.returncode, drained.stdout) == (0, ""), drained.stderr
