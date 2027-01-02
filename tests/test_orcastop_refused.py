"""An Orca lane's stop that Orca fails or refuses (`orcastop`): what the lane is left as, and steward's
cause and step said before Orca's words, against the fake `orca-ide` (`fakeorca.py`)."""

import json
import os
from pathlib import Path

import orcafixtures
import pytest
from helpers import steward
from orcafixtures import KEY, KEY_WITHHELD, STAYS, commands, data_of, orca_calls, worker_running
from wording import STEP

from steward import lanerecord, log, orca, orcaterminals, orcaworkers
from steward.orcabackend import OrcaBackend

# The fixtures of the Orca lane tests
lab = orcafixtures.lab


@pytest.mark.parametrize(
    ("failing", "command"),
    [
        ("orchestration worker-stop", "retire"),
        ("orchestration worker-release", "retire"),
        ("terminal show", "retire"),
        ("orchestration worker-stop", "resume"),  # whose stop is the retire's (`laneretire._stop`)
    ],
)
def test_an_orca_call_that_fails_to_stop_a_lane_stops_it_naming_orca_s_answer_written(
    lab, monkeypatch, command, failing
):
    # A retire or a resume's hand-over that cannot stop the worker records the lane stopped with why, as
    # for a terminal it cannot close, and prints the same; what Orca said is withheld alone, as it holds a key
    # (#115). Once the owner stopped the agent and says so, it goes on, Orca failing still, as plain (#298).
    lab.set_behaviour("steward lane done --outcome succeeded --body paused; exec sleep 60")
    lane = lab.started("--kind", "author", "--agent", "codex", "--pr", "7")
    lab.wait_kind(lane, "lane.done")
    worktree = Path(lanerecord.owned(lab.root, lane)["worktree"])
    monkeypatch.setenv("FAKE_ORCA_FAILS", f"{failing}: Orca lost it, {KEY}")
    before = len(orca_calls(lab))
    if command == "retire":
        refused = steward("lane", "retire", lane, cwd=lab.root)
    else:
        refused = lab.start("--kind", "author", "--agent", "codex", "--pr", "7", "--resume", lane)
    said = f"Orca could not stop lane {lane}'s worker ({failing}); retire or resume {lane} again"
    assert refused.returncode == 1 and len(refused.stderr.splitlines()) == 1, refused.stderr
    assert refused.stderr.endswith(". Orca said: withheld\n"), refused.stderr
    assert lab.kinds(lane)[-1] == "lane.stopped" and lab.status(lane) == "stopped"
    assert KEY_WITHHELD in refused.stderr and said in refused.stderr and KEY not in refused.stderr
    reason = data_of(lab, lane, "lane.stopped")["reason"]
    assert reason.startswith(KEY_WITHHELD) and said in reason and KEY not in json.dumps(lab.events())
    assert commands(lab)[before:][-1] == failing and worktree.is_dir()

    if command == "retire":
        done = steward("lane", "retire", lane, "--agent-stopped", cwd=lab.root)
        assert done.returncode == 0 and lab.status(lane) == "retired" and not worktree.exists(), done.stderr
    else:
        done = lab.start(
            "--kind", "author", "--agent", "codex", "--pr", "7", "--resume", lane, "--agent-stopped"
        )
        assert done.returncode == 0 and lanerecord.owned(lab.root, lane).get("resumed_by"), done.stderr


@pytest.mark.parametrize(
    ("terminal", "command"),
    [
        *(
            (each, "retire")
            for each in ("closes", "none on record", "terminal close fails", "terminal show fails")
        ),
        *((each, "resume") for each in ("closes", "none on record")),  # whose stop is the retire's
    ],
)
def test_a_dispatch_orca_has_no_record_of_is_stopped_once_orca_shows_its_terminal_gone(
    lab, monkeypatch, command, terminal
):
    # Orca restarted or forgot the dispatch, so `worker-stop` answers `dispatch_not_found` on every try: no
    # worker of it runs, but its agent's terminal may. The retire or resume goes on without `--agent-stopped`
    # only once it closed the terminal on record and Orca shows it gone; with none on record, or a close or
    # show that fails, it keeps the lane stopped until the owner stopped the agent and says so (#298).
    lab.set_behaviour("steward lane done --outcome succeeded --body paused; exec sleep 60")
    lane = lab.started("--kind", "author", "--agent", "codex", "--pr", "7")
    lab.wait_kind(lane, "lane.done")
    launch = lanerecord.owned(lab.root, lane)
    worktree, opened = Path(launch["worktree"]), launch["terminal"]
    lanerecord.update_record(lab.root, lane, dispatch="ctx_000000000000")
    if terminal == "none on record":
        lanerecord.update_record(lab.root, lane, terminal=None)
    elif terminal != "closes":
        monkeypatch.setenv("FAKE_ORCA_FAILS", terminal.removesuffix(" fails"))

    def go(*flags):
        if command == "retire":
            return steward("lane", "retire", lane, *flags, cwd=lab.root)
        return lab.start("--kind", "author", "--agent", "codex", "--pr", "7", "--resume", lane, *flags)

    before = len(orca_calls(lab))
    if terminal != "closes":
        refused = go()
        assert refused.returncode == 1 and len(refused.stderr.splitlines()) == 1, refused.stderr
        assert lab.kinds(lane)[-1] == "lane.stopped" and "--agent-stopped" in refused.stderr
        assert "--agent-stopped" in data_of(lab, lane, "lane.stopped")["reason"]
        assert worktree.is_dir() and not lanerecord.owned(lab.root, lane).get("resumed_by")
        assert "worktree rm" not in commands(lab)[before:]
        assert not json.loads((lab.orca / "state.json").read_text())["terminals"][opened].get("closed")
        done = go("--agent-stopped")
    else:
        done = go()
        assert json.loads((lab.orca / "state.json").read_text())["terminals"][opened].get("closed")
    assert done.returncode == 0, done.stderr
    if command == "retire":
        assert lab.status(lane) == "retired" and not worktree.exists()
        if terminal == "closes":  # closed before the checks that follow, not by Orca's removal
            retire = commands(lab)[before:]
            assert retire.index("terminal close") < retire.index("worktree rm")
    else:
        assert lanerecord.owned(lab.root, lane).get("resumed_by")


@pytest.mark.parametrize("command", ["retire", "start"])
def test_a_release_orca_refuses_as_inactive_leaves_only_the_terminal_on_record_to_close(
    lab, monkeypatch, command
):
    # Orca refuses to release a dispatch whose stop it could not confirm (`dispatch_inactive`, as on 11-21),
    # which leaves no worker to release, as one it forgot does (#298): only the agent's terminal on record,
    # which a retire, or a failed start's cleanup, closes, then going on without `--agent-stopped` (#544).
    if command == "retire":
        lab.set_behaviour("steward lane done --outcome succeeded --body done; exec sleep 60")
        lane = lab.started("--kind", "investigate")
        lab.wait_kind(lane, "lane.done")
    else:
        lab.set_behaviour("exec sleep 60")
        monkeypatch.setenv("FAKE_ORCA_START_FAILS", "dispatch_input")
    said = "Dispatch ctx_1 is stop_unknown; only a settled worker can release."
    monkeypatch.setenv("FAKE_ORCA_FAILS", f"orchestration worker-release: {said}")
    monkeypatch.setenv("FAKE_ORCA_FAILS_CODE", orca.INACTIVE)
    if command == "retire":
        result = steward("lane", "retire", lane, cwd=lab.root)
        assert (result.returncode, lab.status(lane)) == (0, "retired"), result.stderr
    else:
        result = lab.start("--kind", "investigate")
        lane = lab.events()[0]["subject"].removeprefix("lane:")
        assert result.returncode == 1, result.stderr
        assert lab.kinds(lane)[-2:] == ["lane.refused", "lane.retired"]
    order = commands(lab)
    assert (
        order.index("orchestration worker-release")
        < order.index("terminal close")
        < order.index("worktree rm")
    )
    assert not Path(lanerecord.owned(lab.root, lane)["worktree"]).exists() and not worker_running(lab)


@pytest.mark.parametrize(
    ("lane_is", "ok", "answer", "named"),
    [
        ("done", False, "unconfirmed", "The helpers: ctx_helper (unconfirmed)"),
        ("at work", False, "unconfirmed", "The helpers: ctx_helper (unconfirmed)"),
        ("done", True, "unconfirmed", "The helpers: ctx_helper (unconfirmed)"),  # up to orca-ide 1.4.322
        ("done", True, "kept_open", "The helpers: ctx_helper (kept_open)"),
        ("done", True, "starting", "The helpers: ctx_helper (starting)"),
        ("done", False, "helperStopError", "Orca said: the host did not answer"),
    ],
)
def test_a_retire_keeps_the_tree_while_a_helper_its_lane_started_may_still_write_there(
    lab, monkeypatch, lane_is, ok, answer, named
):
    # Orca answers a stop with what became of the worker's helpers, whatever the worker's own state: each
    # retire keeps the tree until all of them ended, also one after a stop Orca could not confirm, whose
    # second stop it refuses without a word of them (#920).
    done = "steward lane done --outcome succeeded --body done; " if lane_is == "done" else ""
    lab.set_behaviour(f"{done}exec sleep 60")
    lane = lab.started("--kind", "investigate")
    if done:
        lab.wait_kind(lane, "lane.done")
    worktree = Path(lanerecord.owned(lab.root, lane)["worktree"])
    ended = {"dispatchId": "ctx_ended", "outcome": "already_finished"}
    helpers = {"helpers": [ended, {"dispatchId": "ctx_helper", "outcome": answer}]}
    if answer == "helperStopError":
        helpers = {answer: "the host did not answer"}
    monkeypatch.setenv("FAKE_ORCA_HELPERS", json.dumps({"ok": ok} | helpers))
    for _ in range(2):
        kept = steward("lane", "retire", lane, cwd=lab.root)
        assert kept.returncode == 1 and lab.status(lane) == "stopped", kept.stderr
        assert "close that helper's terminal in Orca first); retire or resume" in kept.stderr, kept.stderr
        assert kept.stderr.endswith(f". {named}\n") and worktree.is_dir(), kept.stderr
    monkeypatch.setenv("FAKE_ORCA_HELPERS", json.dumps({"helpers": [ended]}))
    retired = steward("lane", "retire", lane, cwd=lab.root)
    assert retired.returncode == 0 and not worktree.exists(), retired.stderr


CLOSE = "close it, then retire or resume {lane} again, with `--agent-stopped` once it is stopped"
NOT_ON_RECORD = (
    "and no terminal of it is on record here; close it yourself, then retire or resume {lane} again with "
    "`--agent-stopped`"
)


@pytest.mark.parametrize(
    ("row", "told"),
    [
        pytest.param(
            "stop fails",
            "Orca could not stop lane {lane}'s worker (orchestration worker-stop); retire or resume {lane} "
            "again, with `--agent-stopped` once you stopped its agent. Orca said: fake_failure: {step}",
            id="unstopped",
        ),
        pytest.param(
            "kept, none on record",
            "Orca did not close the terminal of lane {lane}'s worker (worker-release), "
            + NOT_ON_RECORD
            + ". "
            "Orca said: {step}. The dispatch: ctx_1",
            id="shut-kept",
        ),
        pytest.param(
            "forgot, none on record",
            "Orca did not close the terminal of lane {lane}'s worker (orchestration worker-stop), "
            + NOT_ON_RECORD
            + ". Orca said: dispatch_not_found: {step}. The dispatch: ctx_1",
            id="shut-forgot",
        ),
        pytest.param(
            "kept, elsewhere",
            "Orca did not close the terminal of lane {lane}'s worker (worker-release), and it runs elsewhere "
            "than at the lane's worktree, so steward leaves it; "
            + CLOSE
            + ". Orca said: {step}. The terminal: "
            "term_1. It runs at: {step}",
            id="close-elsewhere",
        ),
        pytest.param(
            "kept, at no worktree",
            "Orca did not close the terminal of lane {lane}'s worker (worker-release), and it runs at no "
            "worktree, so steward leaves it; " + CLOSE + ". Orca said: {step}. The terminal: term_1",
            id="close-nowhere",
        ),
        pytest.param(
            "kept, close fails",
            "Orca did not close the terminal of lane {lane}'s worker (worker-release), and closing it failed "
            "(terminal close); " + CLOSE + ". Orca said: {step}. The terminal: term_1. Orca said: "
            "fake_failure: {step}",
            id="close-fails",
        ),
        pytest.param(
            "kept, still runs",
            "Orca did not close the terminal of lane {lane}'s worker (worker-release), and closing it failed "
            "(it still runs after `terminal close`); " + CLOSE + ". Orca said: {step}. The terminal: term_1",
            id="close-runs",
        ),
        pytest.param(
            "start: stop fails",
            "stopping its dispatch failed (orchestration worker-stop), "
            + STAYS
            + ". Orca said: fake_failure: "
            "{step}. The dispatch: ctx_1",
            id="fence-unstopped",
        ),
        pytest.param(
            "start: forgot, none on record",
            "Orca did not close the terminal of lane {lane}'s worker (orchestration worker-stop), "
            + NOT_ON_RECORD
            + ". Orca said: dispatch_not_found: {step}. The dispatch: ctx_1",
            id="fence-forgot",
        ),
    ],
)
def test_a_stop_names_what_orca_said_only_after_its_cause_and_step(project, monkeypatch, row, told):
    # What Orca answers a stop, a release, a terminal's show or close, and the ids and path it gave, may read
    # as a step: a retire's or resume's stop, and a failed start's fence, give steward's cause and whole step
    # first, and Orca's words only behind a fixed marker (#322). Each Orca call fails as `orca` reads Orca's
    # failure, or answers as Orca does.
    lane, worktree = "lane_x", str(project / "local" / "worktrees" / "lane_x")
    terminal = None if "none on record" in row else "term_1"
    lanerecord.write_record(
        project, lane, {"backend": "orca", "dispatch": "ctx_1", "terminal": terminal, "worktree": worktree}
    )

    def fails(verb, code="fake_failure"):
        def call(*_):
            orca._result(verb, 1, json.dumps({"ok": False, "error": {"code": code, "message": STEP}}), "")

        return call

    at = {"kept, elsewhere": STEP, "kept, at no worktree": ""}.get(row, worktree)
    monkeypatch.setattr(orcaworkers, "release_worker", lambda *_: STEP)
    monkeypatch.setattr(orcaterminals, "terminal_worktree", lambda *_: at)
    monkeypatch.setattr(orcaterminals, "close_terminal", lambda *_: None)
    monkeypatch.setattr(orcaworkers, "stop_worker", lambda *_: None)
    if row.endswith("stop fails"):
        monkeypatch.setattr(orcaworkers, "stop_worker", fails("orchestration worker-stop"))
    elif "forgot" in row:
        monkeypatch.setattr(orcaworkers, "stop_worker", fails("orchestration worker-stop", orca.NO_DISPATCH))
    elif row.endswith("close fails"):
        monkeypatch.setattr(orcaterminals, "close_terminal", fails("terminal close"))
    backend = OrcaBackend(project, os.environ)
    if row.startswith("start"):
        failed = orcaworkers.StartFailed("worker-start: lost", dispatch="ctx_1", terminal=terminal)
        said = backend._fence(lane, lanerecord.owned(project, lane), failed, "ctx_1")
    else:
        said = backend.stop(lane, False)
    assert log.recordable(*said) == told.format(lane=lane, step=STEP)
