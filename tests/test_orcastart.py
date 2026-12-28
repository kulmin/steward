"""An Orca lane's start (`orcastart`): the checkout it makes, its agent at its prompt before any dispatch,
the Run it binds, a start tried once more, and a start refused before any Orca call, against the fake
`orca-ide` (`fakeorca.py`)."""

import json

import orcafixtures
import pytest
from faketools import ORCA_FAKES
from helpers import steward
from lanefixtures import CHOSEN, git
from orcafixtures import STAYS, commands, data_of, flag, keeps, orca_calls, raw, worker_running
from startfixtures import UNCARRIED
from systemfixtures import write_script

from steward import cli, codexhome, dispatch, lanerecord, orcastart, orcaworkers, safefiles

# The fixtures of the Orca lane tests
lab = orcafixtures.lab


@pytest.mark.parametrize(
    ("agent", "said"),
    [
        (
            "claude",
            ("Claude's SessionStart hook did not mark its prompt reached within 1 s", "`disableAllHooks`"),
        ),
        ("codex", ("Orca did not name the terminal's agent codex at its prompt within 1 s",)),
    ],
    ids=["claude", "codex"],
)
def test_no_dispatch_reaches_a_lane_before_its_agent_sits_at_its_prompt(
    lab, monkeypatch, capsys, agent, said
):
    # Orca types the task into the agent as it finds it, and a dialog (a trust dialog first) takes typed input
    # as its answer, or makes Orca refuse to type: the start waits for the prompt, which Claude's
    # SessionStart hook marks, and at which Orca names a Codex terminal's agent codex (C1, #512), and
    # dispatches only then. A prompt that does not come refuses the start: its terminal closed, nothing typed
    # into the dialog and nothing left, a Codex lane's home neither, nor a Run or task in Orca, as no command
    # of Orca's unbinds a Run (#580). The refusal names the causes it may have, a dialog, or for Claude a
    # setting that keeps the hook from running.
    monkeypatch.setenv(f"FAKE_{agent.upper()}_DIALOG", "1")
    monkeypatch.setattr(orcastart, "PROMPT_WAIT", 1.0)
    monkeypatch.chdir(lab.root)
    (lab.tmp / "spec.md").write_text("Do the thing.")
    start = ["lane", "start", *CHOSEN, "--kind", "author", "--agent", agent]
    start += ["--spec", str(lab.tmp / "spec.md")]
    assert cli.main(start) == 1
    refusal = capsys.readouterr().err
    assert "a dialog" in refusal and all(part in refusal for part in said), refusal
    lane = lab.events()[0]["subject"].removeprefix("lane:")
    assert lab.kinds(lane)[-2:] == ["lane.refused", "lane.retired"]
    order = commands(lab)
    assert not {"orchestration run-create", "orchestration task-create"} & set(order)
    assert order.index("terminal create") < order.index("terminal close") < order.index("worktree rm")
    (terminal,) = json.loads((lab.orca / "state.json").read_text())["terminals"]
    assert not (lab.orca / f"{terminal}.input").exists() and not worker_running(lab)
    assert not list(dispatch.worktrees_dir(lab.root).iterdir())
    assert not codexhome.codex_home(lab.root, lane).exists()


def test_an_orca_gate_checks_out_exactly_its_head_and_refuses_any_other_before_dispatch(lab):
    head = git("rev-parse", "feature", cwd=lab.seed)
    wrong = lab.start("--kind", "gate", "--pr", "7", "--head", git("rev-parse", "main", cwd=lab.seed))
    assert wrong.returncode == 1 and head in wrong.stderr
    (refused,) = lab.events()
    assert refused["kind"] == "lane.refused" and refused["subject"].startswith("lane:lane_")
    assert "orchestration worker-start" not in commands(lab)

    lane = lab.started("--kind", "gate", "--pr", "7", "--head", head)
    assert git("rev-parse", "HEAD", cwd=data_of(lab, lane, "lane.started")["worktree"]) == head


def test_an_orca_author_branches_from_the_fetched_remote_and_never_resets_a_branch(lab):
    # stale, on another branch, ahead locally
    git("checkout", "--quiet", "-b", "steward/taken", cwd=lab.source)
    git("commit", "--quiet", "--allow-empty", "-m", "local only", cwd=lab.source)
    local = git("rev-parse", "HEAD", cwd=lab.source)
    git("checkout", "--quiet", "main", cwd=lab.seed)
    git("commit", "--quiet", "--allow-empty", "-m", "newer main", cwd=lab.seed)
    git("push", "--quiet", "origin", "main", cwd=lab.seed)

    taken = lab.start("--kind", "author", "--branch", "steward/taken")
    assert taken.returncode == 1 and "steward/taken" in taken.stderr
    assert git("rev-parse", "steward/taken", cwd=lab.source) == local
    assert "orchestration worker-start" not in commands(lab)

    lane = lab.started("--kind", "author", "--branch", "steward/new-work")
    worktree = data_of(lab, lane, "lane.started")["worktree"]
    assert git("rev-parse", "HEAD", cwd=worktree) == git("rev-parse", "main", cwd=lab.seed)
    assert git("branch", "--show-current", cwd=worktree) == "steward/new-work"


def test_an_orca_fix_round_is_on_the_pr_branch(lab):
    lane = lab.started("--kind", "author", "--pr", "7")
    worktree = data_of(lab, lane, "lane.started")["worktree"]
    assert git("branch", "--show-current", cwd=worktree) == "feature"
    assert git("rev-parse", "HEAD", cwd=worktree) == git("rev-parse", "feature", cwd=lab.seed)


@pytest.mark.parametrize(
    ("args", "name", "pr", "issue"),
    [
        (("gate", "--pr", "7"), "gate PR #7", 7, None),
        (("author", "--issue", "4"), None, None, 4),
        (("author", "--pr", "7", "--issue", "4"), None, None, None),
        (("gate", "--pr", "7"), None, None, None),
    ],
    ids=["gate", "new branch", "PR's branch", "refused"],
)
def test_a_lane_says_in_orcas_sidebar_what_it_works_on(lab, monkeypatch, request, args, name, pr, issue):
    # Orca titles a worktree on a branch by its linked issue, else by its branch's PR, while its name is
    # automatic, and one without a branch by its name alone (#612). A refused label costs the start nothing.
    if "refused" in request.node.name:
        monkeypatch.setenv("FAKE_ORCA_FAILS", "worktree set")
    head = ("--head", git("rev-parse", "feature", cwd=lab.seed)) if args[0] == "gate" else ()
    lane = lab.started("--kind", *args, *head)
    worktree = data_of(lab, lane, "lane.started")["worktree"]
    row = raw("worktree", "show", "--worktree", f"path:{worktree}")["worktree"]
    assert (row["linkedPR"], row["linkedIssue"]) == (pr, issue)
    named = row["displayName"] if row["displayNameMode"] == "fixed" else None
    assert named == name


@pytest.mark.parametrize(
    ("fails", "unfailed"), [(1, False), (2, False), (2, True)], ids=["1", "2", "2 unfailed"]
)
def test_an_orca_start_whose_agent_was_not_ready_is_tried_once_more(lab, monkeypatch, fails, unfailed):
    # Load keeps the agent from becoming ready in time, and Orca answers the start still `starting` (#461,
    # orca-ide 1.4.305; 1.4.269 failed it at that stage): once steward stopped it and closed the terminal it
    # opened for the agent, nothing of it runs, so after RESTART_WAIT a fresh task, terminal and worker start
    # in the same worktree, and the first try's task is failed. A second such answer refuses, in Orca's
    # words, naming both tasks, as failed or, when Orca refuses that, as tasks Orca would not mark failed.
    lab.set_behaviour("exec sleep 60")
    monkeypatch.setenv("FAKE_ORCA_START_FAILS", ",".join([orcaworkers.READINESS] * fails))
    if unfailed:
        monkeypatch.setenv("FAKE_ORCA_FAILS", "orchestration task-update: task_not_startable")
    result = lab.start("--kind", "investigate")
    lane = lab.events()[0]["subject"].removeprefix("lane:")
    state = json.loads((lab.orca / "state.json").read_text())
    (_, first), (dispatched, second) = state["dispatches"].items()
    assert state["terminals"][first["terminal"]]["closed"] and first["task"] != second["task"]
    assert first["terminal"] != second["terminal"]
    assert second["answered"] - first["answered"] >= orcastart.RESTART_WAIT
    order = commands(lab)
    starts = [index for index, command in enumerate(order) if command == "orchestration worker-start"]
    assert len(starts) == 2 and starts[0] < order.index("orchestration worker-release") < starts[1]
    if fails == 1:
        assert result.returncode == 0, result.stderr
        assert data_of(lab, lane, "lane.dispatched")["dispatch"] == dispatched and worker_running(lab)
        # The first try's task is failed, and Orca is never asked to fail the started worker's
        updated = [flag(call["argv"], "--id") for call in orca_calls(lab) if "task-update" in call["argv"]]
        assert updated == [first["task"]] and state["tasks"][first["task"]]["status"] == "failed"
        return
    tasks = f"{first['task']}, {second['task']}"
    named = "The tasks Orca would not mark failed" if unfailed else "The failed tasks"
    said = (
        f"Orca: worker-start: the worker is not ready{keeps('the tasks it made')}. Orca said: starting "
        f"(stage awaiting_agent). {named}: {tasks}. The Run: run_test\n"
    )
    assert result.returncode == 1 and result.stderr.endswith(said), result.stderr
    assert lab.kinds(lane)[-2:] == ["lane.refused", "lane.retired"] and not worker_running(lab)


def test_an_orca_start_whose_agent_was_ready_once_orca_answered_starting_is_not_started_again(
    lab, monkeypatch
):
    # orca-ide 1.4.305 answered the start `starting`, then its agent became ready, and Orca typed the task in
    # (#574): the stop answers that Orca could not tell the worker stopped, not that it stopped a start still
    # waiting for its agent, so the worker may run the task. Steward starts none again, which would run the
    # task twice in the same worktree, and leaves the worker on record for the retire, which stops it.
    lab.set_behaviour("exec sleep 60")
    monkeypatch.setenv("FAKE_ORCA_START_FAILS", orcaworkers.READINESS)
    monkeypatch.setenv("FAKE_ORCA_LATE_AGENT", "1")
    result = lab.start("--kind", "investigate")
    lane = lab.events()[0]["subject"].removeprefix("lane:")
    state = json.loads((lab.orca / "state.json").read_text())
    (dispatch,), (task,) = state["dispatches"], state["tasks"]
    typed = (
        "Orca: worker-start: the worker is not ready, and Orca may have typed the task in once its agent was "
        f"ready, {STAYS}{keeps('the task it made')}; left for `steward lane retire {lane}`"
    )
    said = (
        f"starting (stage awaiting_agent). Its stop said: stop_unknown. The dispatch: {dispatch}. "
        f"The task Orca would not mark failed: {task}. The Run: run_test\n"
    )
    assert result.returncode == 1 and typed in result.stderr and result.stderr.endswith(f"Orca said: {said}")
    assert commands(lab).count("orchestration worker-start") == 1 and worker_running(lab)
    assert lanerecord.owned(lab.root, lane)["dispatch"] == dispatch
    retired = steward("lane", "retire", lane, cwd=lab.root)
    assert retired.returncode == 0 and not worker_running(lab), retired.stderr


@pytest.mark.parametrize(("spec", "rule", "setup", "refused"), UNCARRIED.values(), ids=UNCARRIED)
def test_a_control_character_in_the_agents_input_refuses_the_start_before_any_orca_call(
    lab, spec, rule, setup, refused
):
    # Orca's worker start failed on one with only an outcome_unknown: now Orca is not called at all.
    (lab.root / "rules" / "checks-in-services.md").write_text(rule)
    lab.configure(setup=setup)
    result = lab.start("--kind", "author", spec=spec)
    assert result.returncode == 1 and result.stderr.count("\n") == 1 and refused in result.stderr
    assert lab.events() == [] and commands(lab) == [] and not dispatch.worktrees_dir(lab.root).exists()


def test_a_base_the_agents_input_cannot_carry_refuses_the_start_before_any_orca_call(lab):
    result = lab.start("--kind", "author", "--base", "ma" + chr(0x202E) + "in", spec="Do the thing.\n")
    assert result.returncode == 1 and "--base holds U+202E at line 1, column 3" in result.stderr
    assert lab.events() == [] and commands(lab) == []


def test_a_start_whose_run_create_answer_steward_cannot_read_dispatches_into_the_run_orca_bound(
    lab, monkeypatch
):
    # Orca bound a Run, then answered in a shape steward does not read: the Run bound now is the one it bound,
    # so the start goes on in it rather than leave it bound unnamed (#582).
    monkeypatch.setenv("FAKE_ORCA_DROPS", "orchestration run-create: run.id")
    lab.set_behaviour("exec sleep 60")
    lane = lab.started("--kind", "investigate")
    assert data_of(lab, lane, "lane.dispatched")["run"] == "run_test"
    assert commands(lab).count("orchestration run-create") == 1


def test_a_lane_start_binds_the_coordinator_a_run_only_while_it_has_none(lab):
    lab.set_behaviour("exec sleep 60")
    lab.started("--kind", "investigate")  # none is bound, and Orca refuses `task-create` without one
    lab.started("--kind", "investigate")  # `run-create` would make a new Run and rebind the coordinator
    order = commands(lab)
    assert order.count("orchestration run-create") == 1
    assert order.index("orchestration run-create") < order.index("orchestration task-create")


def test_an_unreachable_orca_refuses_the_start_and_never_falls_back_to_plain(lab, fake_bin):
    write_script(fake_bin / "orca-ide", ORCA_FAKES["fails"])
    result = lab.start("--kind", "author")
    assert result.returncode == 1 and "Orca does not answer" in result.stderr
    assert lab.events() == [] and lab.call(1) is None
    assert not dispatch.worktrees_dir(lab.root).exists()


def test_a_start_makes_no_tree_through_a_link_in_place_of_local_worktrees(lab):
    # As on plain: on main a link a lane put at local/worktrees led the tree, and the record's real path, into
    # its target (#227). The start refuses in one line, where the link leads behind its marker, before Orca
    # or git makes anything there.
    at, other = lab.root / "local" / "worktrees", lab.tmp / "other"
    at.parent.mkdir(exist_ok=True)
    other.mkdir()
    at.symlink_to(other)
    kept = lab.start("--kind", "author")
    told = f"{at} is a link, so steward does not use it: {safefiles.REMEDY}. It leads to: {other}\n"
    assert kept.returncode == 1 and kept.stderr.endswith(told) and kept.stderr.count("\n") == 1, kept.stderr
    assert list(other.iterdir()) == []
    assert [str(other) in json.dumps(launch) for launch in lanerecord.records(lab.root).values()] == [False]
