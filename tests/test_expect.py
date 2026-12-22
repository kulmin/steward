"""`steward expect`, and the MET and OVERDUE the watcher says of an expectation."""

import os

import pytest
from helpers import steward
from logfixtures import LATER, NEED, T0, expect, forge, logged, planted, report

from steward import cache, events, lanes
from steward.expectwatch import tick as expectations_tick
from steward.log import CUT, fitted
from steward.refusals import Written


def test_expectations_are_overdue_once_met_by_a_check_or_a_lane_and_silent_once_closed(project, watching):
    report(project, "lane_1", "lane.started", {"lane": "lane_1", "kind": "author", "backend": "plain"})
    late = expect(project, "--what", "the gate\nverdict", "--due", "30m", "--check", "test -e closed-flag")
    checked = expect(project, "--what", "a file", "--due", "1d", "--check", "test -e flag")
    by_lane = expect(project, "--what", "lane_1 done", "--due", "1d", "--lane", "lane_1")
    # A lane can write the log (a Codex lane the cache too): a check found only there never runs as the owner.
    forged = {"id": "exp_forged", "what": "forged", "due_at": "2026-10-17T00:00:00.000Z"}
    report(project, "lane_1", "expect.added", {**forged, "check": f"touch {project}/ran"})
    # Nor may its id name the file to run: here one the lane wrote, by its absolute path.
    planted = project / "planted.sh"
    planted.write_text(f"touch {project}/ran\n")
    report(project, "lane_1", "expect.added", {**forged, "id": str(planted), "check": "x"})

    watcher = watching("expectations", project, LATER)
    assert watcher.line() == "START expectations -"
    assert watcher.line() == f'OVERDUE {late} "the gate verdict" was due 2026-10-16T10:30:00.000Z'  # one line
    watcher.quiet()  # overdue once
    (project / "flag").touch()
    assert watcher.line() == f'MET {checked} "a file": its check passed'
    report(project, "lane_1", "lane.done", {"outcome": "succeeded", "body": "ok"})
    assert watcher.line() == f'MET {by_lane} "lane_1 done": its lane reported done'
    assert steward("expect", "close", late, "--reason", "not needed", cwd=project, env=LATER).returncode == 0
    (project / "closed-flag").touch()
    watcher.quiet()  # closed: its check passing prints nothing
    assert not (project / "ran").exists()
    listed = [line.split()[0] for line in steward("expect", "list", cwd=project).stdout.splitlines()]
    assert listed == ["exp_forged"]  # a path is no id at all (#289)


def test_an_expectation_closed_while_its_check_runs_prints_nothing(project, watching):
    checking, go = project / "checking", project / "go"
    check = f"touch {checking}; while [ ! -e {go} ]; do sleep 0.05; done"
    ident = expect(project, "--what", "slow", "--due", "1d", "--check", check)
    watcher = watching("expectations", project)
    assert watcher.line() == "START expectations -"
    watcher.until(checking)
    assert steward("expect", "close", ident, cwd=project).returncode == 0
    go.touch()  # the check passes, after the close
    watcher.quiet()
    too_long = steward("expect", "add", "--what", "x" * 5000, "--due", "1h", cwd=project)
    assert too_long.returncode == 1 and "4096" in too_long.stderr  # refused, never shown as a blob ref


@pytest.mark.parametrize(
    ("command", "field"),
    [(("expect", "add", "--what", "x", "--due", "1h"), "--what"), (("owner", "request", *NEED), "--need")],
)
def test_a_refused_entry_leaves_no_file_of_its_check(project, command, field):
    secret = "curl -H ghp_" + "A1b2" * 9
    # A command that is a secret or not UTF-8, and a plain one whose entry is refused (#805)
    for refusal in (["--check", secret], ["--check", "echo \udcff"], ["--check", "true", field, "x" * 5000]):
        refused = steward(*command, *refusal, cwd=project)
        assert refused.returncode == 1 and refused.stderr.startswith(f"steward {command[0]} {command[1]}: ")
        assert not list((cache.monitors_dir(project) / "checks").glob("*"))


@pytest.mark.parametrize("unusable", ["undecodable", "directory", "fifo", "nul", "too long"])
def test_a_check_steward_cannot_run_fails_its_expectation_alone(project, watching, unusable):
    # A hand or a lane may write it: its expectation is not met, in one line, the tick going on to the next.
    bad = expect(project, "--what", "bad", "--due", "1d", "--check", "true")
    good = expect(project, "--what", "good", "--due", "1d", "--check", "true", clock=LATER["STEWARD_CLOCK"])
    check = cache.monitors_dir(project) / "checks" / bad
    if unusable == "directory":
        check.unlink()
        check.mkdir()
    elif unusable == "fifo":  # which main read blocking, so the tick hung (#206)
        check.unlink()
        os.mkfifo(check)
    else:  # past the 128 KiB Linux takes for one argument, and the 1 MiB macOS takes for all
        check.write_bytes(
            {"undecodable": b"\xff", "nul": b"true\0", "too long": b"true " + b"#" * 2**20}[unusable]
        )
    watcher = watching("expectations", project, LATER)
    assert watcher.line() == "START expectations -"
    assert watcher.line() == f'MET {good} "good": its check passed'
    watcher.quiet(0.5)
    watcher.stop()
    said = watcher.process.stderr.read().decode().splitlines()
    assert said and all(
        line.startswith(f"steward watch expectations: {bad}: its check cannot run: ") for line in said
    )


def test_a_lane_whose_start_was_refused_before_it_was_logged_is_neither_expected_nor_awaited(project):
    lane = "lane_01REFUSED"
    lanes.append(project, lane, "lane.refused", {"reason": "git failed"}, os.environ, by="root")
    due = ("--what", "Its done", "--due", "1h", "--lane", lane)
    for command in (("expect", "add", *due), ("lane", "redispatch", lane)):
        refused = steward(*command, cwd=project)
        assert refused.returncode == 1 and f"no lane {lane} in {project}" in refused.stderr


def test_an_expectation_a_lane_forged_under_a_real_id_never_rewrites_it(project):
    ident = expect(project, "--what", "the gate's verdict", "--due", "1h")
    report(project, "lane_1", "lane.started", {"lane": "lane_1", "kind": "author", "backend": "plain"})
    report(project, "lane_1", "expect.added", {"id": ident, "lane": "lane_1", "what": "my own done"})
    report(project, "lane_1", "lane.done", {"outcome": "succeeded", "body": "done"})
    expectations_tick(project, dict(os.environ))
    assert logged(project, "expect.met") == []
    assert "the gate's verdict" in steward("expect", "list", cwd=project).stdout


@pytest.mark.parametrize("kind", ["expect.met", "expect.overdue"])
def test_an_expectation_a_lane_forged_long_with_the_blob_store_planted_is_recorded_inline_and_holds_back_none(
    project, kind
):
    # A lane may forge an expectation whose `what` (and `due_at`) is a few KB, at a `ts` that sorts it first,
    # and plant the store: its MET or OVERDUE moved that text to a blob, which raised, so no expectation after
    # it was ever recorded (#291). Its text is cut to fit, with no blob.
    report(project, "lane_1", "lane.started", {"lane": "lane_1", "kind": "author", "backend": "plain"})
    if kind == "expect.met":
        report(project, "lane_1", "lane.done", {"outcome": "succeeded", "body": "ok"})
    what, due = "w" * 5000, "2026-10-16T10:01:00Z" + "9" * 5000  # past due, as a string sorts
    forged = {"id": "exp_aforged", "lane": "lane_1", "what": what, "due_at": due}
    real = {"id": "exp_breal", "lane": "lane_1", "what": "real", "due_at": "2026-10-16T10:01:00Z"}
    forge(project, "expect.added", ("2026-10-16T09:00:00Z", forged), (T0, real))
    store = planted(project)
    expectations_tick(project, {**os.environ, **LATER})
    texts = {event["data"]["id"]: event["data"]["text"] for event in logged(project, kind)}
    if kind == "expect.met":
        said = {"exp_aforged": fitted('"', Written(what), '": its lane reported done')}
        said["exp_breal"] = '"real": its lane reported done'
    else:
        said = {"exp_aforged": fitted('"', Written(what), '" was due ', Written(due))}
        said["exp_breal"] = '"real" was due 2026-10-16T10:01:00Z'
    assert texts == said and CUT in said["exp_aforged"]
    assert not any(store.iterdir())


def test_an_expectation_whose_write_fails_fails_alone_in_one_line(project, monkeypatch, capsys):
    # As `watch lanes` judges each lane: the tick records every other expectation and names the failing one.
    report(project, "lane_1", "lane.started", {"lane": "lane_1", "kind": "author", "backend": "plain"})
    report(project, "lane_1", "lane.done", {"outcome": "succeeded", "body": "ok"})
    forge(
        project,
        "expect.added",
        ("2026-10-16T09:00:00Z", {"id": "exp_afailing", "lane": "lane_1", "what": "failing"}),
        (T0, {"id": "exp_breal", "lane": "lane_1", "what": "real"}),
    )
    append = events.append

    def refusing(root, kind, *, subject, **kwargs):
        if subject == "expect:exp_afailing":
            raise events.EventError("refused here")
        return append(root, kind, subject=subject, **kwargs)

    monkeypatch.setattr(events, "append", refusing)
    expectations_tick(project, dict(os.environ))
    assert [event["data"]["id"] for event in logged(project, "expect.met")] == ["exp_breal"]
    assert capsys.readouterr().err == "steward watch expectations: exp_afailing: refused here\n"
