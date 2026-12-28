"""An Orca lane's start refused once Orca made something (`orcastart`): no worktree left, and the task
and Run it leaves in Orca named, or what Orca may keep, against the fake `orca-ide` (`fakeorca.py`)."""

import json

import orcafixtures
import pytest
from faketools import FIXTURES, ORCA_FAKES
from helpers import steward
from lanefixtures import CHOSEN, git
from orcafixtures import commands, data_of, flag, keeps, orca_calls, worker_running
from systemfixtures import write_script
from wording import STEP

from steward import cli, dispatch, lanerecord, orcacoordinator, orcastart, orcatree, orcaworkers, refusals

# The fixtures of the Orca lane tests
lab = orcafixtures.lab


@pytest.mark.parametrize("failure", ["worker-start", "malformed"])
def test_a_refused_orca_start_leaves_no_worktree_and_names_the_task_and_run_it_leaves_in_orca(
    lab, monkeypatch, failure
):
    lab.set_behaviour("exec sleep 60")
    if failure == "worker-start":  # failed past its agent's readiness, so never tried again (#461)
        monkeypatch.setenv("FAKE_ORCA_START_FAILS", "dispatch_input")
    else:
        monkeypatch.setenv("FAKE_ORCA_START_MALFORMED", "1")
    result = lab.start("--kind", "author", "--branch", "steward/fix-it")
    assert result.returncode == 1
    lane = lab.events()[0]["subject"].removeprefix("lane:")
    assert lane in result.stderr
    # Nothing of it runs or is left, so it retires itself, never waiting for a `lane retire` by hand; a later
    # one finds it retired and retires it no second time.
    assert lab.kinds(lane)[-2:] == ["lane.refused", "lane.retired"]
    again = steward("lane", "retire", lane, cwd=lab.root)
    assert again.returncode == 0 and "already retired" in again.stdout
    assert lab.kinds(lane).count("lane.retired") == 1
    order = commands(lab)
    assert "worktree rm" in order
    # No usable worker: its dispatch is stopped and its agent terminal closed before the worktree goes. Its
    # task and the Run it bound stay in Orca, which has no command to remove either; the task failed, unless
    # Orca kept the worker it typed the brief to unsettled, as it cannot close a terminal it did not open.
    state = json.loads((lab.orca / "state.json").read_text())
    (task,) = state["tasks"]
    said, failed, named = {
        "worker-start": ("Orca said: failed (stage dispatch_input)", True, "The failed task"),
        "malformed": ("effects", False, "The task Orca would not mark failed"),
    }[failure]
    assert keeps("the task it made") in result.stderr and said in result.stderr
    assert result.stderr.endswith(f". {named}: {task}. The Run: run_test\n")
    assert (state["tasks"][task]["status"] == "failed") is failed
    assert state["runs"] == {"run_test": "term_coordinator"}
    (left,) = state["dispatches"]
    for verb in ("worker-stop", "worker-release"):
        argv = next(call["argv"] for call in orca_calls(lab) if verb in call["argv"])
        assert flag(argv, "--dispatch") == left
        assert order.index(f"orchestration {verb}") < order.index("worktree rm")
    assert not worker_running(lab)
    assert not list(dispatch.worktrees_dir(lab.root).iterdir())
    assert git("branch", "--list", "steward/fix-it", cwd=lab.source) == "steward/fix-it"


def test_a_checkout_that_fails_once_git_made_the_tree_leaves_no_tree(lab, monkeypatch):
    # `git worktree add` may fail once it made part of the tree: recorded first, the tree is the refusal's
    # to remove (#47 F11, M11).
    made = orcatree.add_worktree

    def fails(source, path, target):
        made(source, path, target)
        raise refusals.Refused("git worktree add failed")

    monkeypatch.setattr(orcatree, "add_worktree", fails)
    monkeypatch.chdir(lab.root)
    (lab.tmp / "spec.md").write_text("Do the thing.")
    assert cli.main(["lane", "start", *CHOSEN, "--kind", "author", "--spec", str(lab.tmp / "spec.md")]) == 1
    lane = lab.events()[0]["subject"].removeprefix("lane:")
    assert lab.kinds(lane) == ["lane.refused", "lane.retired"]
    assert not list(dispatch.worktrees_dir(lab.root).iterdir())


@pytest.mark.parametrize("failure", ["unwritable", "unrecordable"])
def test_a_start_that_cannot_record_its_task_fails_it_and_starts_no_worker(lab, monkeypatch, capsys, failure):
    # A task no launch record names is never left ready, whatever keeps the record from naming it (#47 F6).
    if failure == "unwritable":
        update = lanerecord.update_record

        def fails(root, lane, **changes):
            if "run" in changes:
                raise PermissionError(13, "Permission denied")  # a record the owner cannot write just then
            return update(root, lane, **changes)

        monkeypatch.setattr(lanerecord, "update_record", fails)
    else:
        create = orcaworkers.create_task

        def surrogate(*args):  # a Run id a record cannot hold, so `update_record` refuses it
            task, run = create(*args)
            return task, run + chr(0xDC80)

        monkeypatch.setattr(orcaworkers, "create_task", surrogate)
    monkeypatch.chdir(lab.root)
    spec = lab.tmp / "spec.md"
    spec.write_text("Do the thing.")
    assert cli.main(["lane", "start", *CHOSEN, "--kind", "investigate", "--spec", str(spec)]) == 1
    ((task, made),) = json.loads((lab.orca / "state.json").read_text())["tasks"].items()
    assert made["status"] == "failed" and "orchestration worker-start" not in commands(lab)
    assert f". The failed task: {task}. The Run: " in capsys.readouterr().err


@pytest.mark.parametrize("failing", ["record", "worker-start", "worker-stop"])
def test_a_start_refused_past_its_task_by_an_error_of_steward_s_own_fails_and_names_that_task(
    lab, monkeypatch, capsys, failing
):
    # Any failure past the task, steward's own as well as Orca's refusal, fails the task where Orca allows and
    # names what the start leaves (#582): here the system's, on a full disk or out of files, as it records a
    # refused `worker-start`, as `worker-start` reads the coordinator's evidence, and as the stop that fences
    # a refused one does.
    lab.set_behaviour("exec sleep 60")
    if failing != "worker-start":
        monkeypatch.setenv("FAKE_ORCA_START_FAILS", "dispatch_input")
    update, function = (
        lanerecord.update_record,
        {"worker-start": "start_worker", "worker-stop": "stop_worker"},
    )

    def full(root, lane, **changes):
        if changes.get("launched") is False:
            raise OSError(28, "No space left on device")
        return update(root, lane, **changes)

    def out_of_files(*_, **__):
        raise OSError(24, "Too many open files")

    if failing == "record":
        monkeypatch.setattr(lanerecord, "update_record", full)
    else:
        monkeypatch.setattr(orcaworkers, function[failing], out_of_files)
    monkeypatch.chdir(lab.root)
    (lab.tmp / "spec.md").write_text("Do the thing.")
    assert (
        cli.main(["lane", "start", *CHOSEN, "--kind", "investigate", "--spec", str(lab.tmp / "spec.md")]) == 1
    )
    ((task, made),) = json.loads((lab.orca / "state.json").read_text())["tasks"].items()
    err = capsys.readouterr().err
    assert ("No space left" if failing == "record" else "Too many open files") in err
    assert keeps("the task it made") in err and made["status"] == "failed"
    assert f". The failed task: {task}. The Run: run_test" in err


@pytest.mark.parametrize("worker", ["started", "fenced"])
def test_a_start_that_cannot_record_a_dispatch_orca_reported_names_it(lab, monkeypatch, capsys, worker):
    # The disk fills as steward records the dispatch of a worker that may run: one `worker-start` started, or
    # one whose refused start Orca would not stop. No record names that dispatch, for `lane retire` to stop,
    # so the refusal does, beside what Orca keeps (#582). The started worker's start meets the Run a project's
    # earlier start bound, so the dispatch is all it leaves.
    lab.set_behaviour("exec sleep 60")
    if worker == "fenced":
        monkeypatch.setenv("FAKE_ORCA_START_FAILS", orcaworkers.READINESS)
        monkeypatch.setenv("FAKE_ORCA_FAILS", "orchestration worker-stop")
    else:
        lab.orca.mkdir()
        (lab.orca / "state.json").write_text(json.dumps({"runs": {"run_test": "term_coordinator"}}))
    update = lanerecord.update_record

    def full(root, lane, **changes):
        if "dispatch" in changes:
            raise OSError(28, "No space left on device")
        return update(root, lane, **changes)

    monkeypatch.setattr(lanerecord, "update_record", full)
    monkeypatch.chdir(lab.root)
    (lab.tmp / "spec.md").write_text("Do the thing.")
    assert (
        cli.main(["lane", "start", *CHOSEN, "--kind", "investigate", "--spec", str(lab.tmp / "spec.md")]) == 1
    )
    (dispatched,) = json.loads((lab.orca / "state.json").read_text())["dispatches"]
    err = capsys.readouterr().err
    assert "No space left on device" in err and "the worker Orca started may still run" in err
    assert f". The dispatch: {dispatched}." in err


@pytest.mark.parametrize("failure", ["out of files", "interrupt"])
def test_a_start_whose_retry_started_a_worker_records_it_whatever_failing_the_first_task_meets(
    lab, monkeypatch, failure
):
    # The first try's agent was not ready; the retry started a worker; failing the first try's task then meets
    # steward's own error as `task-update` reads the coordinator's evidence, or an interrupt. The worker's
    # dispatch is on record before that, and an Orca call fails with an Orca error alone, which the cleanup
    # catches: the start is reported as it went, started and recorded, or cut off with its worker on record
    # for the retire (#582).
    lab.set_behaviour("exec sleep 60")
    monkeypatch.setenv("FAKE_ORCA_START_FAILS", orcaworkers.READINESS)
    monkeypatch.setattr(orcastart, "RESTART_WAIT", 0)
    evidence, raised = orcacoordinator.coordinator, []

    def fails(environ, pull=False):  # once, at the first Orca call after the second worker started
        if not raised and len(json.loads((lab.orca / "state.json").read_text())["dispatches"]) == 2:
            raised.append(failure)
            raise KeyboardInterrupt if failure == "interrupt" else OSError(24, "Too many open files")
        return evidence(environ, pull)

    monkeypatch.setattr(orcacoordinator, "coordinator", fails)
    monkeypatch.chdir(lab.root)
    (lab.tmp / "spec.md").write_text("Do the thing.")
    argv = ["lane", "start", *CHOSEN, "--kind", "investigate", "--spec", str(lab.tmp / "spec.md")]
    if failure == "interrupt":
        with pytest.raises(KeyboardInterrupt):
            cli.main(argv)
    else:
        assert cli.main(argv) == 0
    lane = lab.events()[0]["subject"].removeprefix("lane:")
    (dispatched,) = [
        d
        for d, made in json.loads((lab.orca / "state.json").read_text())["dispatches"].items()
        if made["status"] == "dispatched"
    ]
    assert raised and lanerecord.owned(lab.root, lane)["dispatch"] == dispatched and worker_running(lab)
    if failure != "interrupt":
        assert data_of(lab, lane, "lane.dispatched")["dispatch"] == dispatched


@pytest.mark.parametrize("failing", ["run-create", "run record"])
def test_a_start_that_cannot_bind_or_record_its_run_closes_its_terminal_and_leaves_no_tree(
    lab, fake_bin, monkeypatch, capsys, failing
):
    # The Run is bound only once the agent sits at its prompt (#580): a failure from there to `worker-start`,
    # Orca's refusal or not (the Run's record write, say), closes the agent's terminal, and the start's
    # refusal removes the tree and retires the lane.
    if failing == "run-create":
        error = FIXTURES / "orca" / "error.json"
        refuses = f'case "$*" in *run-create*) cat "{error}"; exit 1;; esac'
        write_script(fake_bin / "orca-ide", f"{refuses}\n{ORCA_FAKES['stateful']}")
        said = "Orca: orchestration run-create"
    else:
        update_record = lanerecord.update_record

        def full(root, lane, **fields):
            if "run" in fields:
                raise OSError(28, "No space left on device")
            return update_record(root, lane, **fields)

        monkeypatch.setattr(lanerecord, "update_record", full)
        said = "No space left on device"
    lab.set_behaviour("exec sleep 60")
    monkeypatch.chdir(lab.root)
    (lab.tmp / "spec.md").write_text("Do the thing.")
    assert (
        cli.main(["lane", "start", *CHOSEN, "--kind", "investigate", "--spec", str(lab.tmp / "spec.md")]) == 1
    )
    assert said in capsys.readouterr().err
    lane = lab.events()[0]["subject"].removeprefix("lane:")
    assert lab.kinds(lane)[-2:] == ["lane.refused", "lane.retired"]
    assert "terminal close" in commands(lab) and not worker_running(lab)
    assert not list(dispatch.worktrees_dir(lab.root).iterdir())


# What a refused start says Orca may keep, unnamed, once a creating call's answer was one steward cannot read
TASK_UNNAMED = (
    "; Orca keeps the Run this start bound to the coordinator's terminal and may keep a task it made there "
    "that steward could not name, as no command of Orca's removes a task or unbinds a Run: the next lane "
    "start dispatches into that Run. The Run: run_test"
)
RUN_UNNAMED = (
    "; Orca may keep a Run bound to the coordinator's terminal that steward could not name, as no command of "
    "Orca's unbinds a Run: the next lane start dispatches into that Run\n"
)


@pytest.mark.parametrize(
    ("drops", "said", "left"),
    [
        ("task-create: task.id", "task-create: result.task.id", TASK_UNNAMED),
        ("task-create: task.run_id", "task-create: result.task.run_id", TASK_UNNAMED),
        ("run-create: run.id", "run-create: result.run.id", RUN_UNNAMED),
    ],
    ids=["task id", "task run", "run id"],
)
def test_a_start_whose_creating_call_s_answer_steward_cannot_read_says_what_orca_may_keep(
    lab, monkeypatch, capsys, drops, said, left
):
    # Orca made the task, or bound the Run, then answered in a shape steward does not read, and for the Run
    # steward could not read the bound one either, out of files as it reads the coordinator's evidence: the
    # refusal says Orca may keep what steward cannot name (#582).
    monkeypatch.setenv("FAKE_ORCA_DROPS", f"orchestration {drops}")
    evidence, raised = orcacoordinator.coordinator, []

    def unread(environ, pull=False):  # once, as steward reads the bound Run again: steward's own error (#582)
        if not raised and json.loads((lab.orca / "state.json").read_text())["runs"]:
            raised.append(True)
            raise OSError(24, "Too many open files")
        return evidence(environ, pull)

    if drops.startswith("run-create"):
        monkeypatch.setattr(orcacoordinator, "coordinator", unread)
    lab.set_behaviour("exec sleep 60")
    monkeypatch.chdir(lab.root)
    (lab.tmp / "spec.md").write_text("Do the thing.")
    assert (
        cli.main(["lane", "start", *CHOSEN, "--kind", "investigate", "--spec", str(lab.tmp / "spec.md")]) == 1
    )
    err = capsys.readouterr().err
    state = json.loads((lab.orca / "state.json").read_text())
    assert f"Orca: {said} is missing or not a str{left}" in err
    assert state["runs"] == {"run_test": "term_coordinator"} and not worker_running(lab)


@pytest.mark.parametrize(
    ("failing", "left", "run"),
    [
        ("orchestration run-current", "", ""),
        ("orchestration task-create", keeps(), ". The Run: run_test"),  # the Run it bound stays (#582)
    ],
)
def test_a_start_orca_refuses_names_what_orca_said_only_after_its_cause(lab, monkeypatch, failing, left, run):
    # Orca's words come behind their marker, after all of steward's, in a start's refusal before its lane id
    # (reading the Run) and after it (making the task), where a step may follow them (#322).
    monkeypatch.setenv("FAKE_ORCA_FAILS", f"{failing}: {STEP}")
    result = lab.start("--kind", "investigate")
    lane = "".join(f"{event['subject'].removeprefix('lane:')}: " for event in lab.events()[:1])
    told = f"steward lane start: {lane}Orca: {failing}{left}. Orca said: fake_failure: {STEP}{run}\n"
    assert result.returncode == 1 and result.stderr == told
