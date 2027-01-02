"""The coordinator's Run in Orca, its tasks and their workers: the Run a task needs, bound under the project's
Orca lock (`orca._alone`), and each lane's task, dispatched to the agent steward started for it, listed,
stopped and released."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import NamedTuple

from steward import orca, scrub
from steward.dispatch import Work
from steward.refusals import Marked, Written

# Milliseconds Orca may take to make a worker ready, below `orca.CALL_TIMEOUT`: past it Orca still answers,
# with the dispatch it made, so steward can fence that dispatch instead of losing track of a starting agent.
START_TIMEOUT_MS = 90_000
READINESS = "agent_readiness"  # the stage of a start whose agent did not become ready (or was blocked)
# The state orca-ide 1.4.305 and 1.4.310 answer a start in whose agent is not ready by `--timeout-ms`
# (recorded: `worker-start-starting.json`), where 1.4.269 failed it at READINESS: Orca still waits and types
# the brief once the agent is ready, unless the dispatch is stopped first (`stop_worker`)
STARTING = "starting"
# The outcomes of a stopped worker's helper that Orca counts as ended. Any other may still be at work: one
# whose stop is `unconfirmed`, one the user keeps open (`kept_open`, which Orca says only of one not settled),
# and one `starting`, which Orca stops only once its start ends (orca-ide 1.4.310 to 1.4.329's source)
HELPER_ENDED = ("stopped", "already_finished")


class Unbound(orca.Unanswered):
    """`run-create` gave no answer steward can read, and nor did `run-current` after it: Orca may have bound a
    Run to the caller's terminal that steward cannot name (`ensure_run`)."""


class StartFailed(orca.OrcaError):
    """`worker-start` answered, but no worker steward can use is ready; `dispatch` names the Dispatch it may
    leave behind, still running or holding the agent terminal `terminal`, `stage` the stage at which Orca
    says the start failed (`state: failed`), if it does, READINESS for a start still waiting for its agent,
    and `state` the state Orca answered, STARTING for that one."""

    def __init__(
        self,
        *parts: str,
        said: Written | None = None,
        dispatch: str | None,
        terminal: str | None,
        stage: str | None = None,
        state: str | None = None,
    ):
        super().__init__(*parts, said=said)
        self.dispatch, self.terminal, self.stage, self.state = dispatch, terminal, stage, state


class Worker(NamedTuple):
    dispatch: str
    task: str
    status: str  # the Dispatch's status: `dispatched` while the worker owns its task
    projection: object = None  # what Orca shows of its agent, unread (`work`)


def read_workers(result: dict, verb: str = "worker-list") -> list[Worker]:
    rows = orca.get(result, "workers", list, verb)
    return [
        Worker(
            orca.get(row, "dispatchId", str, f"{verb}: workers[{index}]"),
            orca.get(row, "taskId", str, f"{verb}: workers[{index}]"),
            orca.get(row, "dispatchStatus", str, f"{verb}: workers[{index}]"),
            row.get("projection"),
        )
        for index, row in enumerate(rows)
    ]


def work(worker: Worker) -> Work | None:
    """What the worker's agent last did, as its hooks told Orca: its last step, or the background shell its
    turn ended over (`backgroundWait`; over a background subagent there is none, orca-ide 1.4.317). None when
    Orca cannot tell: no hook, or none for 30 minutes, or the agent waits on a prompt."""
    wait = orca.get(worker.projection, "stage.backgroundWait", dict, "worker-list", True)
    if wait is not None:
        commands = orca.get(wait, "commands", list, "worker-list: backgroundWait")
        since = orca.get(wait, "since", (int, float), "worker-list: backgroundWait")
        said = ", ".join(map(str, commands)).encode(errors="surrogatepass")  # may hold JSON
        return Work(since / 1000, scrub.exposed(said).decode(errors="surrogatepass"))
    activity = orca.get(worker.projection, "stage.activity", str, "worker-list", True)
    at = orca.get(worker.projection, "liveness.observedAt", (int, float), "worker-list", True)
    return Work(at / 1000) if activity in ("working", "done") and at is not None else None


# The coordinator's Run, which `task-create` needs bound (`run_required` otherwise).


def current_run(environ: Mapping[str, str], pull: bool = False) -> str | None:
    """The id of the Run bound to the caller's coordinator terminal (`run-current`), or None when none is.
    Only a `pull` (see `orca.call`) reads it from a multiplexer session: `lane start` binds a Run from it."""
    result = orca.call(environ, "orchestration", "run-current", pull=pull)
    if "run" not in result:  # read as unbound, it would make ensure_run create a Run at every start
        raise orca.ContractError("run-current: result.run is missing")
    run = orca.get(result, "run", dict, "run-current", optional=True)
    return None if run is None else orca.get(run, "id", str, "run-current: run")


def ensure_run(environ: Mapping[str, str], root: Path, objective: str) -> tuple[str, bool]:
    """The id of the Run bound to the caller's coordinator terminal of the project at `root`, which it
    creates and binds unless one is: `run-create` always makes a new Run and rebinds to it, which would
    leave every running lane's messages in the old one. And whether it bound that Run: a `run-create` that
    gave no answer steward reads may have bound one all the same, so the Run bound once it failed is the one
    it bound (#582); Unbound when steward cannot read that either."""
    with orca._alone(root, "it cannot check the coordinator's Run in Orca"):
        if (run := current_run(environ)) is not None:
            return run, False
        try:
            result = orca.call(environ, "orchestration", "run-create", "--objective", objective)
            return orca.get(result, "run.id", str, "run-create"), True
        except orca.Unanswered as error:
            try:
                run = current_run(environ)
            except orca.OrcaError:
                raise Unbound(*error.args[: -1 if error.said else None], said=error.said) from None
            if run is None:
                raise
            return run, True


def fresh_run(environ: Mapping[str, str], root: Path, objective: str, kept: str | None) -> str:
    """The id of the coordinator's Run on a machine that takes the project over (`steward resume`): `kept`,
    the one this host started for its lease, while the caller's coordinator terminal is still bound to it;
    else a new one, which `run-create` makes and binds that terminal to. Never one of another machine's,
    which `run-create` cannot rebind."""
    with orca._alone(root, "it cannot check the coordinator's Run in Orca"):
        if kept is not None and current_run(environ) == kept:
            return kept
        result = orca.call(environ, "orchestration", "run-create", "--objective", objective)
    return orca.get(result, "run.id", str, "run-create")


# Tasks and workers (the coordinator's side).


class Dispatched(NamedTuple):
    run: str
    task: str
    dispatch: str
    terminal: str | None  # the worker's agent terminal, the `--from` of the lane's messages


def create_task(environ: Mapping[str, str], spec: str, title: str) -> tuple[str, str]:
    """The new task's id, and the Run it is in: the caller's."""
    result = orca.call(environ, "orchestration", "task-create", "--spec", spec, "--task-title", title)
    return orca.get(result, "task.id", str, "task-create"), orca.get(
        result, "task.run_id", str, "task-create"
    )


def fail_task(environ: Mapping[str, str], task: str) -> None:
    orca.call(
        environ, "orchestration", "task-update", "--id", task, "--status", "failed", "--result", "cancelled"
    )


def start_worker(environ: Mapping[str, str], task: str, worktree: Path, terminal: str) -> Dispatched:
    """Dispatch `task` to the agent steward started in `terminal` at the existing worktree, which takes no
    model or effort of Orca's (it refuses them with `--terminal`) and starts none of its own (B3, #387); it
    never reruns setup there.

    Orca answers a worker that is not ready (`failed`, `outcome_unknown` or STARTING, exit 1) with `ok: true`
    and the dispatch it made (recorded: `worker-start-failed.json`, `worker-start-starting.json`); that, and a
    ready answer steward cannot read, is StartFailed with that dispatch."""
    verb = "worker-start"
    args = ["orchestration", "worker-start", "--task", task, "--worktree", f"path:{worktree}"]
    args += ["--terminal", terminal, "--timeout-ms", str(START_TIMEOUT_MS)]
    result = orca.call(environ, *args)
    dispatch = result.get("dispatchId") if isinstance(result.get("dispatchId"), str) else None
    # Read leniently, so a failed start still names the terminal it leaves; a ready one must list its effects.
    effects = result.get("effects") if isinstance(result.get("effects"), list) else []
    terminal = next(
        (
            effect.get("id")
            for effect in effects
            if isinstance(effect, dict) and effect.get("kind") == "terminal" and effect.get("role") == "agent"
        ),
        None,
    )
    terminal = terminal if isinstance(terminal, str) else None
    try:
        state = orca.get(result, "state", str, verb)
        if state != "ready":
            stage = result.get("failedStage") or result.get("stage")
            stage = stage if stage and isinstance(stage, str) else None
            raise StartFailed(
                f"{verb}: the worker is not ready: ",
                said=Written(f"{state} (stage {stage})" if stage else state),
                dispatch=dispatch,
                terminal=terminal,
                stage=READINESS if state == STARTING else stage if state == "failed" else None,
                state=state,
            )
        orca.get(result, "effects", list, verb)
        return Dispatched(
            orca.get(result, "runId", str, verb),
            orca.get(result, "taskId", str, verb),
            orca.get(result, "dispatchId", str, verb),
            terminal,
        )
    except orca.ContractError as error:
        if dispatch is None:
            raise  # a worker may run, and nothing names it
        raise StartFailed(*error.args, dispatch=dispatch, terminal=terminal) from None


def workers(environ: Mapping[str, str], run: str) -> list[Worker]:
    found, cursor = [], None
    while True:
        args = ["orchestration", "worker-list", "--run", run, "--limit", "100"]
        result = orca.call(
            environ, *args, *(["--cursor", cursor] if cursor else []), pull=True
        )  # a read only
        found += read_workers(result)
        cursor = orca.get(result, "page.nextCursor", str, "worker-list", optional=True)
        if not cursor:
            return found


def stop_worker(environ: Mapping[str, str], dispatch: str) -> str:
    """Fence the Dispatch and stop its worker; a settled one is left as it is. Returns the state Orca
    answers, `already <state>` for one it found settled. Orca-ide 1.4.305 answers `stopped` for a start
    still waiting for its agent, whose brief it then never types, as it tells that wait and the stop apart
    in one step; one whose brief it typed, on a terminal steward opened, it answers `stop_unknown`, or
    refuses (`dispatch_inactive`) while it types it, and refuses a second stop of a `stop_unknown` one alike
    (its source).

    Orca stops the helper workers it started too, which may work in the same worktree, and answers what became
    of each: OrcaError, naming them, unless all have ended, whatever the worker's own state (#920)."""
    verb = "worker-stop"
    result = orca.call(environ, "orchestration", verb, "--dispatch", dispatch)
    state = orca.get(result, "state", str, verb)
    running = []
    for index, helper in enumerate(orca.get(result, "helpers", list, verb, optional=True) or []):
        outcome = orca.get(helper, "outcome", str, f"{verb}: helpers[{index}]")
        if outcome not in HELPER_ENDED:
            running.append(f"{orca.get(helper, 'dispatchId', str, f'{verb}: helpers[{index}]')} ({outcome})")
    # Why Orca could not stop or list helpers on the worker's host
    unstopped = [
        Written(why)
        for field in ("helperStopError", "helperWarning")
        if (why := orca.get(result, field, str, verb, optional=True))
    ]
    if running or unstopped:
        at_work = "a helper worker it started may still be at work"
        step = "close that helper's terminal in Orca first"
        refusal = Marked((f"orchestration {verb}: {at_work}; {step}",))
        refusal = refusal.marked("The helpers", *([Written(", ".join(running))] if running else []))
        raise orca.OrcaError(*refusal.marked("Orca said", *unstopped))
    return f"already {state}" if orca.get(result, "alreadySettled", bool, verb, optional=True) else state


def release_worker(environ: Mapping[str, str], dispatch: str) -> str:
    """Close a settled worker's agent terminal, after Orca archived its output; returns the release state
    (`released`, `already_released`, or `retained` and `release_pending` when the terminal stays)."""
    result = orca.call(environ, "orchestration", "worker-release", "--dispatch", dispatch)
    return orca.get(result, "state", str, "worker-release")
