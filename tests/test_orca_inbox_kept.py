"""The coordinator's Run kept for the inbox's pull past its last live lane's retire (`orcainbox`): a
report logged once, the Run dropped once pulled, and a kept Run this terminal cannot pull named with its
remedy, against the fake `orca-ide` (`fakeorca.py`)."""

import contextlib
import json
import os
import re
import subprocess

import orcafixtures
import pytest
from helpers import steward
from lanefixtures import OTHER, data_of
from orcafixtures import NO_RUN, inbox_line, mailbox, raw, watcher_runs

from steward import cache, cli, dispatch, inbox, inboxwatch, lanelock, lanes, lanewatch, orca, orcamessages
from steward.orcabackend import OrcaBackend

# The fixtures of the Orca lane tests
lab = orcafixtures.lab


def test_a_retire_waiting_for_orcas_removal_leaves_the_watchers_silent_and_a_drain_refuses(
    lab, monkeypatch, capsys
):
    # A retire holds the lane's lock while Orca removes the tree, here longer than a command waits for that
    # lock: a watcher that refused would wake the coordinator with nothing to act on. The lanes tick skips
    # the lane, and the inbox watcher holds the batch with the lane's message, both silent; a drain, run by
    # the coordinator, says why it delivered nothing; a later tick finds the lane retired (#127). The retire
    # ends the Run's last live lane, and the next pull still reads it: the message is logged once (#140).
    removed = lab.tmp / "removed"
    monkeypatch.setenv("FAKE_ORCA_RM_GATE", str(removed))
    monkeypatch.setattr(lanelock, "LOCK_WAIT", 0.5)
    lab.set_behaviour("exec sleep 60")
    lane = lab.started("--kind", "author")
    dispatched = data_of(lab, lane, "lane.dispatched")
    ids = ["--task-id", dispatched["task"], "--dispatch-id", dispatched["dispatch"]]
    raw("orchestration", "send", "--type", "escalation", "--subject", "s", "--body", "late", *ids)
    retiring = [dispatch.CHECKOUT / "bin" / "steward", "lane", "retire", lane]
    retire = subprocess.Popen(
        retiring, cwd=lab.root, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    )
    try:
        lab.wait(lambda: json.loads((lab.orca / "state.json").read_text())["removing"], what="Orca's removal")
        lanewatch._tick_lanes(lab.root, dict(os.environ))
        inbox.deliver(lab.root, dict(os.environ), actor="monitor:inbox", interval=0.1)
        assert capsys.readouterr() == ("", "")
        monkeypatch.chdir(lab.root)
        assert cli.main(["inbox", "drain"]) == 1
        assert retire.poll() is None  # all of it while the retire holds the lock
        assert capsys.readouterr().err == (
            f"steward inbox drain: lane {lane} is still locked after 0.5 s, by its start until it launches or"
            " refuses, or by another steward command; try again later\n"
        )
        (late,) = [entry for entry in mailbox(lab, "run:run_test") if entry["body"] == "late"]
        assert late["read"] and "lane.escalation" not in lab.kinds(lane)  # Orca keeps it for the next pull
        removed.touch()  # Orca's removal ends
        assert retire.communicate(timeout=30) == (f"retired {lane}\n", "")
    finally:
        retire.kill()  # a row that fails above leaves no retire running
    lanewatch._tick_lanes(lab.root, dict(os.environ))
    assert capsys.readouterr() == ("", "") and lab.status(lane) == "retired"
    assert cli.main(["inbox", "drain"]) == 0
    delivery, entry = capsys.readouterr().out.splitlines()
    assert re.fullmatch(r"DELIVERY d_\w+ 1 escalation", delivery) and entry == f"  {lane} escalation: late"
    assert lab.kinds(lane).count("lane.escalation") == 1 and all(
        entry["read"] for entry in mailbox(lab, "run:run_test")
    )


def test_a_watcher_killed_in_its_wait_keeps_no_run_once_its_lanes_retired(lab, monkeypatch):
    # Orca handed the watcher's pull nothing before a kill ended its wait, so once the Run's last live lane
    # retired no pull reads the Run and doctor names none (#140).
    lab.set_behaviour("exec sleep 60")
    lane = lab.started("--kind", "author")

    def killed(*args, **kwargs):
        raise KeyboardInterrupt  # as a kill, while Orca has handed the pull nothing

    with monkeypatch.context() as patched:
        patched.setattr(orcamessages, "check", killed)
        with pytest.raises(KeyboardInterrupt):
            inbox.deliver(lab.root, dict(os.environ), actor="monitor:inbox", interval=0.1)
    assert steward("lane", "retire", lane, cwd=lab.root).returncode == 0
    assert inbox_line(lab) == NO_RUN


@pytest.mark.parametrize(
    "cut", [None, "killed in its wait", "unanswered", "killed before its log", "killed after it"]
)
def test_a_batch_a_pull_took_is_logged_once_however_the_pull_ends_and_no_run_is_kept_after(
    lab, monkeypatch, cut
):
    # A pull's wait takes the lane's message (#547). The pull logs it and forgets its request, or is cut off
    # once Orca took the batch: the watcher killed as Orca answers, or between its wait and its log, or once
    # it logged the batch, before it forgot the request; a drain's answer lost. The lane's retire then ends
    # the Run's last live lane, and its own pull asks Orca again under the same request, as first asked, so
    # Orca answers the same batch: the message is logged once. Then no pull reads the Run, from this terminal
    # or another one the coordinator moved to, and doctor names none (#140).
    lab.set_behaviour("exec sleep 60")
    lane = lab.started("--kind", "author")
    dispatched = data_of(lab, lane, "lane.dispatched")
    ids = ["--task-id", dispatched["task"], "--dispatch-id", dispatched["dispatch"]]
    raw("orchestration", "send", "--type", "escalation", "--subject", "s", "--body", "late", *ids)
    check, log = orcamessages.check, OrcaBackend._log

    def lost(environ, **kwargs):
        check(environ, **kwargs)  # Orca takes the batch; its answer is lost
        raise orca.Unanswered("no answer in time") if cut == "unanswered" else KeyboardInterrupt

    def killed(self, message, wait):
        if cut == "killed after it":
            log(self, message, wait)
        raise KeyboardInterrupt  # as a kill

    watcher = {"actor": "root"} if cut == "unanswered" else {"actor": "monitor:inbox", "interval": 0.1}
    with monkeypatch.context() as patched:
        if cut in ("killed in its wait", "unanswered"):
            patched.setattr(orcamessages, "check", lost)
        elif cut:
            patched.setattr(OrcaBackend, "_log", killed)
        with pytest.raises(KeyboardInterrupt) if cut and cut != "unanswered" else contextlib.nullcontext():
            inbox.deliver(lab.root, dict(os.environ), **watcher)
    assert all(entry["read"] for entry in mailbox(lab, "run:run_test"))  # taken by the wait
    assert steward("lane", "retire", lane, cwd=lab.root).returncode == 0
    assert lab.kinds(lane).count("lane.escalation") == 1
    assert inbox_line(lab) == inbox_line(lab, OTHER) == NO_RUN
    drained = steward("inbox", "drain", cwd=lab.root, env=OTHER)
    assert (drained.returncode, drained.stderr) == (0, "") and lab.kinds(lane).count("lane.escalation") == 1
    delivery, entry = drained.stdout.splitlines()
    assert re.fullmatch(r"DELIVERY d_\w+ 1 escalation", delivery) and entry == f"  {lane} escalation: late"


@pytest.mark.parametrize("pull", ["retire", "watcher", "watcher mid-pull"])
def test_a_report_sent_just_before_its_lanes_retire_is_logged_once(lab, monkeypatch, pull):
    # A lane reports, and no pull reads it before the retire that ends its Run's last live lane. The retire
    # pulls the Run itself or, while the inbox watcher runs, keeps it for the watcher's next pull (#143). A
    # report that lands as the watcher's pull logs a batch is taken by the watcher's next pull, and the one
    # after finds the Run empty.
    lab.set_behaviour("exec sleep 60")
    lane = lab.started("--kind", "author")
    dispatched = data_of(lab, lane, "lane.dispatched")
    ids = ["--task-id", dispatched["task"], "--dispatch-id", dispatched["dispatch"]]
    done = ["orchestration", "send", "--type", "worker_done", "--outcome", "succeeded", "--subject", "s"]

    def report_and_retire():
        raw(*done, "--body", "late", *ids)
        retired = steward("lane", "retire", lane, cwd=lab.root)
        assert (retired.returncode, retired.stderr) == (0, "")

    if pull == "retire":
        report_and_retire()
        assert all(entry["read"] for entry in mailbox(lab, "run:run_test")) and inbox_line(lab) == NO_RUN
    else:
        with watcher_runs(lab):
            if pull == "watcher":
                report_and_retire()
            else:
                early = ["--subject", "s", "--body", "early", *ids]
                raw("orchestration", "send", "--type", "escalation", *early)
                log, retired = OrcaBackend._log, []

                def retiring(self, message, wait):  # as the pull logs its batch
                    if not retired:
                        retired.append(report_and_retire())
                    return log(self, message, wait)

                with monkeypatch.context() as patched:
                    patched.setattr(OrcaBackend, "_log", retiring)
                    inbox.deliver(lab.root, dict(os.environ), actor="monitor:inbox", interval=0.1)
            inbox.deliver(lab.root, dict(os.environ), actor="monitor:inbox", interval=0.1)
    assert lab.kinds(lane).count("lane.done") == 1 and lab.status(lane) == "retired"


def test_an_expectation_of_a_lane_whose_retire_pulls_its_run_is_closed_before_that_pull(lab, monkeypatch):
    # The retire's own pull may wait on Orca, past the due time of an expectation of the lane it retired:
    # that expectation is closed before the pull, so `watch expectations` never says OVERDUE (#143).
    lab.set_behaviour("exec sleep 60")
    lane = lab.started("--kind", "author")
    steward("expect", "add", "--lane", lane, "--what", "worker_done by due", "--due", "1h", cwd=lab.root)
    deliver, open_then = inbox.deliver, []

    def slow(root, environ, **options):
        open_then.append(steward("expect", "list", cwd=lab.root).stdout)
        return deliver(root, environ, **options)

    monkeypatch.setattr(inbox, "deliver", slow)
    monkeypatch.chdir(lab.root)
    assert cli.main(["lane", "retire", lane]) == 0
    assert open_then == [""]


def test_a_kept_run_this_terminal_cannot_pull_is_named_with_its_remedy_and_dropped_on_the_owners_word(
    lab, monkeypatch
):
    # A lane reported, and its retire, while the watcher ran, kept its Run for the watcher's next pull; the
    # coordinator then moved to another terminal, with a Run of its own, so no pull there can read the old
    # one. Its drain and doctor name that Run with what the owner can do. A drop refuses in the terminal
    # that coordinates the Run, which can still pull it, and where Orca cannot say which Run a terminal
    # coordinates; in the new one it stops pulling it (#143).
    lab.set_behaviour("exec sleep 60")
    lane = lab.started("--kind", "author")
    dispatched = data_of(lab, lane, "lane.dispatched")
    ids = ["--task-id", dispatched["task"], "--dispatch-id", dispatched["dispatch"]]
    raw("orchestration", "send", "--type", "escalation", "--subject", "s", "--body", "late", *ids)
    with watcher_runs(lab):
        assert steward("lane", "retire", lane, cwd=lab.root).returncode == 0
    with monkeypatch.context() as moved:
        for name, value in OTHER.items():
            moved.setenv(name, value)
        raw("orchestration", "run-create", "--objective", "moved")
    remedy = "`steward inbox drain --drop run_test` stops pulling it, losing what it may hold. "
    drained = steward("inbox", "drain", cwd=lab.root, env=OTHER)
    assert drained.returncode == 0 and f"{remedy}Orca said: " in drained.stderr and lane not in drained.stderr
    status, detail = inbox_line(lab, OTHER)
    told = f"{remedy}The Run it coordinates: "
    assert status == "FAIL" and told in detail and lane not in detail  # no retired lane (#149)
    here = steward("inbox", "drain", "--drop", "run_test", cwd=lab.root)
    assert (here.returncode, here.stderr) == (
        1,
        "steward inbox drain: this terminal coordinates Run run_test, so a drain here pulls it\n",
    )
    assert inbox.kept(lab.root) == {"run_test"}
    blind = steward("inbox", "drain", "--drop", "run_test", cwd=lab.root, env={"ORCA_WORKTREE_ID": ""})
    assert blind.returncode == 1 and "cannot tell whether this terminal can pull Run run_test" in blind.stderr
    assert inbox.kept(lab.root) == {"run_test"}
    dropped = steward("inbox", "drain", "--drop", "run_test", cwd=lab.root, env=OTHER)
    assert (dropped.returncode, dropped.stderr) == (0, "") and not inbox.kept(lab.root)
    assert inbox_line(lab, OTHER) == NO_RUN and "lane.escalation" not in lab.kinds(lane)


def test_a_refused_pull_of_this_terminals_own_kept_run_names_one_remedy_that_works_here(lab, monkeypatch):
    # This terminal coordinates a kept Run, and Orca refuses each pull of it, first beside a Run of a lane
    # started in another terminal and then, once that one is retired and dropped, alone: the watcher names
    # one remedy, a pull here, once, as doctor says its pulls read it, and a drain here then pulls it (#153).
    lab.set_behaviour("exec sleep 60")
    lane = lab.started("--kind", "author")
    with watcher_runs(lab):
        assert steward("lane", "retire", lane, cwd=lab.root).returncode == 0
    other = lab.started("--kind", "author", env=OTHER)

    def refused(*args, **kwargs):
        raise orca.OrcaError("orchestration check: internal_error: try again")

    monkeypatch.setattr(inboxwatch, "_SAID", {})
    monkeypatch.chdir(lab.root)
    with monkeypatch.context() as patched:
        patched.setattr(orcamessages, "check", refused)
        inboxwatch._tick(lab.root, dict(os.environ), 0.0)
        assert cli.main(["lane", "retire", other]) == 0
        assert cli.main(["inbox", "drain", "--drop", data_of(lab, other, "lane.dispatched")["run"]]) == 0
        inboxwatch._tick(lab.root, dict(os.environ), 0.0)
    nopull = steward("log", "--json", "--kind", "inbox.nopull", cwd=lab.root).stdout.splitlines()
    assert [json.loads(line)["data"]["text"] for line in nopull if '"run:run_test"' in line] == [
        "it is kept with no live lane, and this process cannot pull it: orchestration check: internal_error: "
        "try again; it may hold a message no pull logged, and this terminal coordinates it: a pull here (the "
        "inbox watcher's, or `steward inbox drain` while none runs here) logs that once Orca gives it, and "
        "stops pulling it once it is empty"
    ]
    assert inbox_line(lab) == (
        "OK",
        "orca (Run run_test, kept with no live lane); this terminal coordinates it, so its pulls read it",
    )
    assert steward("inbox", "drain", cwd=lab.root).returncode == 0 and not inbox.kept(lab.root)


def test_a_report_logged_once_its_lane_retired_is_the_lanes_outcome(lab):
    # A lane retired without reporting done, and a pull logs its worker_done only then, as its event: the lane
    # stays retired, and its outcome and report are that late one's, as its events say (#140).
    lab.set_behaviour("exec sleep 60")
    lane = lab.started("--kind", "author")
    assert steward("lane", "retire", lane, cwd=lab.root).returncode == 0
    late = {"outcome": "succeeded", "body": "late", "message": "msg_late"}
    assert OrcaBackend(lab.root, dict(os.environ))._record(lane, "lane.done", late, lanes.actor(lane))
    shown = json.loads(steward("lane", "show", lane, "--json", cwd=lab.root).stdout)["lane"]
    assert (shown["status"], shown["outcome"], shown["summary"]) == ("retired", "succeeded", "late")


@pytest.mark.parametrize("text", ["", "5", '["\\ud800"]'], ids=["empty", "number", "surrogate"])
def test_a_kept_file_steward_cannot_read_keeps_no_run(lab, text):
    # A crash between its staging write and its rename can leave it empty: a drain and doctor read it as
    # keeping no Run, as they read any other file under `local/` they cannot (#140), and a Run UTF-8 cannot
    # take never reaches Orca's argv (#203).
    cache.monitors_dir(lab.root).mkdir(parents=True, exist_ok=True)
    (cache.monitors_dir(lab.root) / inbox.KEPT).write_text(text)
    assert inbox.kept(lab.root) == set()
    drained = steward("inbox", "drain", cwd=lab.root)
    assert (drained.returncode, drained.stderr) == (0, "") and inbox_line(lab) == NO_RUN
