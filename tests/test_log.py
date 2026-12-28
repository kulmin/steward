"""`steward log`'s filters, and what a lane or another host forges in the log: shown inert, and never taken
for an id of steward's; and an event's text cut to fit its line (`log.fitted`), withholding a secret before
the cut and making none at its joint."""

import datetime
import json
import os
import re

import pytest
from helpers import steward
from logfixtures import LATER, T0, logged, report
from test_cache import foreign_line, other_host_file
from wording import GITHUB_TOKEN, WITHHELD

from steward import cache, clock, events, log, refusals
from steward.clock import Hlc
from steward.safefiles import REMEDY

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
        line(2, "monitor:inbox", "inbox.message", "monitor:inbox", {}),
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


def test_a_synced_time_past_year_9999_prints_as_written(project):
    line = foreign_line("01A", "1792097240990-0000", data={"text": "theirs"})
    other_host_file(project).write_bytes(
        line.replace(b"2026-10-16T00:00:00.000Z", b"9999-12-31T23:59:59-23:59")
    )
    result = steward("log", cwd=project)
    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == ["9999-12-31T23:59:59-23:59", "other-0000", "root", "note", "-", "theirs"]


@pytest.mark.parametrize(
    ("filters", "expected"),
    [
        ([], ["a", "b", "c", "d"]),
        (["--kind", "note"], ["a", "b", "d"]),
        (["--kind", "lane"], ["c"]),
        (["--subject", "pr:1"], ["b"]),
        (["--actor", "lane:lane_1"], ["d"]),
        (["--host", "other-0000"], ["c"]),
        (["--since", "90m"], ["c", "d"]),
        (["--since", "2026-10-16T11:00:00+00:00"], ["c", "d"]),
        (["--since", "2026-10-16T19:00"], ["c", "d"]),
    ],
    ids=[
        "none",
        "kind",
        "kind-prefix",
        "subject",
        "actor",
        "host",
        "since-duration",
        "since-time",
        "since-local",
    ],
)
def test_log_filters(project, filters, expected):
    # A time without an offset is in the project's zone: 19:00 in Singapore (UTC+8) is 11:00 UTC.
    toml = project / "project.toml"
    toml.write_text(re.sub(r'(?m)^timezone = ".*"$', 'timezone = "Asia/Singapore"', toml.read_text()))

    def append(text, clock, **fields):
        events.append(project, environ={**os.environ, "STEWARD_CLOCK": clock}, **fields, data={"text": text})

    append("a", "2026-10-16T09:00:00Z", kind="note", actor="root")
    append("b", "2026-10-16T10:00:00Z", kind="note", actor="root", subject="pr:1")
    eleven = datetime.datetime(2026, 10, 16, 11, tzinfo=datetime.UTC)
    line = foreign_line("01C", str(Hlc(clock.millis(eleven), 0)), kind="lane.started", data={"text": "c"})
    other_host_file(project).write_bytes(
        line.replace(b"2026-10-16T00:00:00.000Z", b"2026-10-16T11:00:00.000Z")
    )
    append("d", "2026-10-16T11:30:00Z", kind="note", actor="lane:lane_1")

    now = {"STEWARD_CLOCK": "2026-10-16T12:00:00Z"}
    result = steward("log", "--json", *filters, cwd=project, env=now)
    assert result.returncode == 0, result.stderr
    assert [json.loads(line)["data"]["text"] for line in result.stdout.splitlines()] == expected
    assert steward("log", *filters, cwd=project, env=now).stdout.count("\n") == len(expected)


def test_log_json_escapes_every_control_and_character_past_ascii(project):
    # A lane's note holding a bidi mark, a C1 or a DEL, and a synced line with a CR between its tokens, each
    # reached the terminal raw (#492): every byte printed is printable ASCII, and each line is the event.
    text = "ok \u202eevil\x9b31m red\x7f \u200bend \U0001f600"
    foreign = foreign_line("01A", "1792097240990-0000", data={"text": "theirs"}).replace(b", ", b",\r")
    other_host_file(project).write_bytes(foreign[:-1] + b"\r\n")
    assert steward("note", "--subject", "pr:1", text, cwd=project).returncode == 0
    result = steward("log", "--json", cwd=project, text=False)
    assert result.returncode == 0, result.stderr
    assert re.fullmatch(rb"[ -~\n]*", result.stdout)
    theirs, mine = map(json.loads, result.stdout.splitlines())
    assert (theirs, mine["data"]["text"]) == (json.loads(foreign), text)


@pytest.mark.parametrize(
    "since",
    ["9999-12-31T23:59:59-23:59", "0001-01-01T00:00:00+23:59", "999999999999999999d", "yesterday"],
    ids=["iso-past-9999", "iso-before-1", "duration-overflow", "malformed"],
)
def test_a_bad_since_is_a_usage_error(project, since):
    result = steward("log", "--since", since, cwd=project)
    assert (result.returncode, result.stdout) == (2, "")
    assert result.stderr.startswith("steward log: --since") and "Traceback" not in result.stderr


CUT_KEEPS = (log.ERROR_BYTES - 30) // 2  # of a line's start and of its end, beside a 27-byte cause and CUT


@pytest.mark.parametrize(
    "line",
    [
        # Its first and last ERROR_BYTES characters, joined, would make a GitHub token of two harmless words.
        "x" * 1991 + " ghp_A1b2" + " " * 1000 + "A1b2" * 8 + " " + "y" * 1967,
        # The start the cut keeps would end in AKIA and 16, the mark meeting the pattern's right guard.
        "a" * (CUT_KEEPS - 21) + " AKIAABCDEFGHIJKLMNOPQRST " + "a" * log.ERROR_BYTES,
        # The same right after a byte that is not UTF-8, whose escape is 5 bytes in JSON.
        os.fsdecode(b"a" * (CUT_KEEPS - 25) + b"\xffAKIAABCDEFGHIJKLMNOPQ" + b"a" * log.ERROR_BYTES),
        # The end the cut keeps would start a GitHub token, the mark meeting its left guard.
        "b" * log.ERROR_BYTES + "a" + GITHUB_TOKEN + "c" * (CUT_KEEPS - len(GITHUB_TOKEN)),
    ],
    ids=["first-and-last", "start-ends-a-token", "after-an-escape", "end-starts-a-token"],
)
def test_the_cut_of_a_harmless_line_makes_no_secret_and_withholds_nothing(line):
    cause = "the agent could not start: "
    said = log.fitted(cause, refusals.Written(line))
    assert log.unrecordable(line) is None and log.unrecordable(said) is None
    assert said.startswith(cause + line[:9]) and log.CUT in said and said.endswith(line[-9:])


def test_the_cut_of_a_line_withholds_a_secret_where_it_cuts_the_line():
    line = "x" * log.ERROR_BYTES + " " + GITHUB_TOKEN + " " + "y" * log.ERROR_BYTES
    said = "the agent could not start: "
    assert log.fitted(said, refusals.Written(line)) == WITHHELD + said + "withheld"


MIDDLE_KEEPS = ((log.ERROR_BYTES - 33) // 2 - 3) // 2  # of each of two lines' start and end, by " then "


@pytest.mark.parametrize(
    ("first", "second"),
    [
        # The end the cut keeps of the first would start a GitHub token right after the mark.
        ("b" * log.ERROR_BYTES + "a" + GITHUB_TOKEN + "c" * (MIDDLE_KEEPS - len(GITHUB_TOKEN)), "d" * 3000),
        # The start the cut keeps of the second would end in AKIA and 16 right before the mark.
        ("b" * 3000, "a" * (MIDDLE_KEEPS - 21) + " AKIAABCDEFGHIJKLMNOPQRST " + "a" * log.ERROR_BYTES),
    ],
    ids=["middle-starts-a-token", "middle-ends-a-token"],
)
def test_the_cut_of_two_harmless_lines_keeps_the_text_between_their_cuts(first, second):
    cause, between = "the agent could not start: ", " then "
    said = log.fitted(cause, refusals.Written(first), between, refusals.Written(second))
    assert log.unrecordable(first + between + second) is None and log.unrecordable(said) is None
    assert said.startswith(cause + first[:9]) and said.endswith(second[-9:])
    assert first[-9:] + between + second[:9] in said


@pytest.mark.parametrize(
    ("dirs", "target"),
    [
        (8, "x" * 4000),
        (12, "x" * 2400),
        (12, chr(0x1F600) * 1000),
        (1, chr(1) * 3000),  # each 6 bytes in JSON
        (8, "x" * 10),
        (1, "./" * 3000),
        (12, "./" * 1000 + GITHUB_TOKEN + "/." * 1000),
    ],
    ids=["2008-and-4000", "3012-and-2400", "wide", "escaped", "path-only", "target-only", "secret"],
)
def test_an_exit_whose_parts_are_long_shows_each_whole_or_its_start_and_end(dirs, target):
    # However long each part, a project's path of `dirs` 250-character directories or a target, each that is
    # cut keeps its start and its end around the mark, so the cause, the words around the target and the
    # remedy still show; a target that holds a secret is withheld before any cut, which could split it.
    cause = "the agent could not start: its brief cannot be read: "
    project = "/" + "/".join(["p" * 250] * dirs)
    rest = f" is a link, so steward does not use it: {REMEDY}"
    parts = (cause, f"{project}/state/blobs", rest, ". It leads to: ", refusals.Written(target))
    said = log.fitted(*parts)
    assert len(json.dumps(said, ensure_ascii=False).encode()) <= log.ERROR_BYTES + 2  # and its quotes
    assert cause in said and f"/state/blobs{rest}. It leads to: " in said
    for part in log.withheld(*parts):
        if said.startswith(part):
            said = said[len(part) :]
            continue
        start, cut, said = said.partition(log.CUT)
        end = next((said[:size] for size in range(len(said), 0, -1) if part.endswith(said[:size])), "")
        assert cut and start and end and part.startswith(start)
        said = said[len(end) :]
    assert not said
