"""Running Orca's CLI (`orca`): which CLI runs, a call's `until`, a refusal shown in steward's words with
Orca's behind them and a secret withheld, and a lane's call made again while Orca restarts, against the fake
`orca-ide` (`fakeorca.py`)."""

import contextlib
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import orcafixtures
import pytest
from faketools import FIXTURES, ORCA_FAKES
from helpers import TIMEOUT
from lanefixtures import CHOSEN
from orcafixtures import KEY, KEY_WITHHELD, commands, flag, orca_calls
from systemfixtures import write_script
from wording import GITHUB_TOKEN, STEP, WITHHELD

from steward import children, cli, doctor, lanerecord, lanewatch, log, orca, orcaworkers, process

# The fixtures of the Orca lane tests
lab = orcafixtures.lab


@pytest.mark.parametrize("told", [True, False], ids=["in an Orca terminal", "ORCA_CLI_BIN_DIR unset"])
def test_on_macos_init_doctor_and_lane_start_run_the_orca_of_orcas_app(
    lab, fake_bin, monkeypatch, capsys, told
):
    # There it is named `orca` (#610). The one on PATH is another program, and fails the test once it runs
    lab.set_behaviour("exec sleep 60")
    (lab.tmp / "spec.md").write_text("Do the thing.")
    app = lab.tmp / "Orca.app"
    app.mkdir()
    with monkeypatch.context() as mac:  # this process alone, never the lab's own steps
        mac.setattr(sys, "platform", "darwin")
        if told:
            mac.setenv("ORCA_CLI_BIN_DIR", str(app))
        else:
            mac.delenv("ORCA_CLI_BIN_DIR")
            mac.setattr(orca, "APP_BIN", str(app))
        assert orca.cli(os.environ) is None  # never the `orca-ide` or the `orca` on PATH in its place
        write_script(app / "orca", ORCA_FAKES["stateful"])
        assert cli.main(["init"]) == 0
        assert f"registered in Orca: {lab.root}\n" in capsys.readouterr().out
        report = doctor.diagnose(None, dict(os.environ), lab.root)
        assert (report["orca"]["cli"], report["orca"]["reachable"]) == (str(app / "orca"), True)
        assert (
            cli.main(["lane", "start", *CHOSEN, "--kind", "author", "--spec", str(lab.tmp / "spec.md")]) == 0
        )
    lane = capsys.readouterr().out.strip()
    assert lanerecord.record(lab.root, lane)["backend"] == "orca"
    assert "orchestration worker-start" in commands(lab)


TAIL = "ghp_" + "A1b2" * 9 + " " + "e" * 459  # the last 500 characters, which start a GitHub token's shape


@pytest.mark.parametrize(
    "out, err, said",
    [
        (
            f"orca-ide: lost the app with {KEY}",
            "",
            KEY_WITHHELD + "worker-start exited 1. Orca said: withheld",
        ),
        (
            json.dumps({"ok": False, "error": {"message": KEY}}),
            "",
            KEY_WITHHELD + "worker-start. Orca said: withheld",
        ),
        # An answer cut short, its token right after an escaped line break, which the cut to 500 splits (#879)
        (
            '{"ok": true, "result": {"text": "key:\\n' + GITHUB_TOKEN + " " + "e" * (498 - len(GITHUB_TOKEN)),
            "",
            WITHHELD + "worker-start exited 1. Orca said: withheld",
        ),
        # The key straddles the cut to the last 500 characters, which keeps the tail, not the prefix (#185).
        ("", "e" * 94 + f" {KEY} " + "e" * 465, KEY_WITHHELD + "worker-start exited 1. Orca said: withheld"),
        # The cut drops the `a` that makes it no token, so the tail starts after its `g` instead (#276).
        ("", "e" * 99 + "a" + TAIL, "worker-start exited 1. Orca said: " + TAIL[1:]),
        ("orca-ide: no such worker", "\n", "worker-start exited 1. Orca said: orca-ide: no such worker"),
        # JSON, but no object: a shape steward does not read, which doctor names as such (#200).
        ('["orca-ide"]', "", 'worker-start: the output is not a JSON object. Orca said: ["orca-ide"]'),
        ("null", "", "worker-start: the output is not a JSON object. Orca said: null"),
        # A field Orca left out is named in steward's words, never as Orca's (#322).
        ("", "", "worker-start exited 1 with no output"),
        (json.dumps({"ok": False}), "", "worker-start: the output is neither ok nor an error"),
        (json.dumps({"result": {}}), "", "worker-start: the output is neither ok nor an error"),
        # One without the state its reader tells it apart by is never taken as done (#920)
        (json.dumps({"ok": False, "result": {}}), "", "worker-start: the output is neither ok nor an error"),
        (
            json.dumps({"ok": False, "error": {"code": "c"}}),
            "",
            "worker-start: Orca gave no error message. Orca said: c",
        ),
    ],
    ids=[
        "text",
        "json",
        "json cut short",
        "straddled",
        "tail-starts-a-token",
        "blank stderr",
        "no object",
        "null",
        "no output",
        "no error",
        "no ok",
        "no state",
        "no message",
    ],
)
def test_an_orca_refusal_shows_what_orca_said_and_withholds_only_that(out, err, said):
    # Orca's output holds a key: steward's own words (the command, what it found) stay, Orca's go (#171), and
    # only Orca's go behind its marker (#322).
    with pytest.raises(orca.OrcaError) as refused:
        orca._result("worker-start", 1, out, err)
    assert log.recordable(*orca.said(refused.value)) == said


def test_a_start_orca_names_no_stage_of_shows_its_state_alone(monkeypatch):
    # Orca's not-ready answer names no stage: steward names none in Orca's words (#322).
    failed = json.loads((FIXTURES / "orca" / "worker-start-failed.json").read_text())["result"]
    answer = {key: value for key, value in failed.items() if key not in ("failedStage", "stage")}
    monkeypatch.setattr(orca, "call", lambda *_, **__: answer)
    with pytest.raises(orcaworkers.StartFailed) as refused:
        orcaworkers.start_worker({}, "task_1", Path("/w"), "term_1")
    assert log.recordable(*orca.said(refused.value)) == (
        "worker-start: the worker is not ready. Orca said: failed"
    )


@pytest.mark.parametrize(
    ("answer", "raised"),
    [(True, orca.Ended), (False, subprocess.TimeoutExpired), (OSError("cache"), OSError)],
    ids=["until-holds", "deadline", "until-raises"],
)
def test_a_call_with_until_kills_and_reaps_its_cli_however_it_ends(monkeypatch, answer, raised):
    # The inbox pull's `check --wait` is a waiter on the Run: a CLI left running after the call (an `until`
    # that holds or raises, or a hung Orca past the deadline) stays one, out of `cancel`'s reach.
    seen, started = [], time.monotonic()

    def until():
        assert time.monotonic() - started < 10, "asked long past the deadline"
        seen.extend(children._running)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(process, "REAP_WAIT", 30)  # steward's own reap, given time however slow the host
    with pytest.raises(raised):
        orca._run("sleep", ["60"], dict(os.environ), 0.3, until, 0.05)
    assert (seen[0].returncode, children._running) == (-signal.SIGKILL, set())


@pytest.mark.parametrize("every", [0.05, 1e-6])
def test_a_call_asked_every_tick_keeps_all_its_cli_said_and_returns_once_the_cli_exits(tmp_path, every):
    # The inbox pull asks its `until` every watcher interval, which may be 0.05 s or far less: a try cut short
    # keeps what the CLI said so far, and the call returns once the CLI exits, though a process that left its
    # group (a transport's `setsid` child) holds its output on. The CLI says more than its pipe holds, which
    # it can say only while the tries read it.
    escaped = tmp_path / "escaped"
    setsid = f'{sys.executable} -c \'import os; os.setsid(); os.execvp("sleep", ["sleep", "60"])\''
    script = f"{setsid} & echo $! > {escaped}.new && mv {escaped}.new {escaped}\n"
    script += "echo a; sleep 0.3; seq 30000"
    said = "a\n" + "".join(f"{n}\n" for n in range(1, 30001))
    began = time.monotonic()
    try:
        answer = orca._run("sh", ["-c", script], dict(os.environ), 5, lambda: False, every)
        assert (answer, time.monotonic() - began < 2) == ((0, said, ""), True)
    finally:
        with contextlib.suppress(FileNotFoundError, ProcessLookupError):
            os.kill(int(escaped.read_text()), signal.SIGKILL)


def test_an_orca_lane_s_report_while_orca_restarts_reaches_the_orca_after_it(lab):
    # A lane holds nothing that keeps a restart of Orca's app off (#631): its report, which Orca cannot take
    # while no app runs, is made again until the app that runs after the restart takes it, once.
    down = lab.tmp / "down"
    lab.set_behaviour(
        f"touch {down}\nFAKE_ORCA_DOWN={down} steward lane heartbeat --phase testing\n"
        "steward lane done --outcome succeeded --body done\n"
    )
    lane = lab.started("--kind", "author", "--issue", "4")

    def heartbeats():
        return [call for call in orca_calls(lab) if flag(call["argv"], "--type") == "heartbeat"]

    lab.wait(lambda: len(heartbeats()) >= 2, what="the report made again", lane=lane)
    down.unlink()
    lab.wait_kind(lane, "lane.done")
    assert lab.kinds(lane).count("lane.heartbeat") == 1
    messages = json.loads((lab.orca / "state.json").read_text())["messages"].values()
    assert [entry["type"] for entry in messages if entry["from_handle"] == heartbeats()[0]["handle"]] == [
        "heartbeat",
        "worker_done",
    ]


def test_a_lane_tick_says_an_orca_refusal_as_it_reads(lab, capsys):
    # An Orca upgrade removed `orca-ide` for one tick, and the watcher woke the coordinator with the
    # refusal's repr, `Refusal('Orca: ', …)`, rather than its text (#151). Each of the lane's two Orca checks,
    # whether its worker runs and whether it waits on a prompt, says it, and goes on (gate on PR #345).
    lab.set_behaviour("exec sleep 60")
    lane = lab.started("--kind", "investigate")
    capsys.readouterr()
    lanewatch._tick_lanes(lab.root, {**os.environ, "ORCA_CLI_COMMAND": "orca-gone"})
    said = f"steward watch lanes: {lane}: Orca: the Orca CLI was not found. Its name: orca-gone\n"
    assert capsys.readouterr() == ("", said * 2)


def test_a_call_whose_answer_steward_cannot_read_gives_the_system_s_words_last(tmp_path, monkeypatch):
    # An OSError reading the CLI once it ran, shaped as a step, comes behind its marker, so a step a refusal
    # adds comes before it (#356). Orca may have carried the call out, so it is unanswered (#582).
    cli = write_script(tmp_path / "orca-slow", "exec sleep 60")

    def unread(*_, **__):
        raise OSError(5, STEP)

    monkeypatch.setattr(children.Leader, "communicate", unread)
    environ = {**os.environ, "ORCA_CLI_COMMAND": str(cli)}
    with pytest.raises(orca.Unanswered) as failed:
        orca.call(environ, "orchestration", "check", own=True)
    told = "".join(orca.said(failed.value).then("; drain again"))
    unread = "orchestration check: steward could not read its answer; drain again"
    assert told == f"{unread}. The system said: [Errno 5] {STEP}"


def test_only_a_lane_s_own_call_is_made_again_while_orca_cannot_take_it_and_only_for_a_gap(lab, monkeypatch):
    # The retry of #631 hides no failure: while Orca cannot take a call, a lane's own call is made again
    # until GAP and then fails with Orca's code, and the coordinator's fails at once.
    monkeypatch.setattr(orca, "GAP", 1.0)
    monkeypatch.setattr(orca, "RETRY", 0.1)
    down = lab.tmp / "down"
    down.touch()
    up = threading.Timer(TIMEOUT, down.unlink)  # so a call made again past the gap, a hang, is answered
    up.start()
    try:
        for own, verb in ((False, ["repo", "list"]), (True, ["orchestration", "check"])):
            before = len(orca_calls(lab))
            with pytest.raises(orca.OrcaError) as failed:
                orca.call({**os.environ, "FAKE_ORCA_DOWN": str(down)}, *verb, own=own)
            assert failed.value.code == orca.UNAVAILABLE
            made = [call for call in orca_calls(lab)[before:] if call["argv"][:2] == verb]
            assert (len(made) > 1) is own, made
    finally:
        up.cancel()
