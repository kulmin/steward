"""The fake Orca's Runs, tasks and workers (`fakeorca.py`).

A terminal coordinates no Run until its `run-create`, which makes a new Run (the first is `run_test`) and
rebinds that terminal to it, and `task-create` refuses `run_required` until then, as Orca does.

`worker-start --terminal` types the task spec into the fake agent `terminal create` started there, which
records it as its stdin (`faketools.FAKE_AGENT`), and `terminal show` names a terminal's agent once that
agent marked its prompt reached, as Orca names it there (`agentIdentity`). `worker-start` records when it
answered, as its dispatch's `answered` (`time.time()`), so a row ordered by FAKE_ORCA_START_DELAY can tell
that load lost that order.
FAKE_ORCA_START_FAILS names, comma-separated, the stage at which each start in turn fails, until as many
failed: it starts the worker's terminal but answers that it failed at that stage (recorded:
`worker-start-failed.json`), or, for `agent_readiness`, as orca-ide 1.4.305 and 1.4.310 answer a start whose
agent is not ready by `--timeout-ms`, that it is still `starting` (recorded: `worker-start-starting.json`),
the brief not typed and the dispatch waiting for its agent until `worker-stop` stops it, or with
FAKE_ORCA_LATE_AGENT, the agent ready just after that answer, the brief typed and the worker running, as Orca
goes on; like Orca it then answers only by `--timeout-ms`, and hangs without one. Each command answers from
the state of the dispatch, its worker, question or terminal as orca-ide 1.4.305's handler does, a second or
late call too: `worker-stop` and `worker-release` as for a worker on a terminal Orca did not open (every
steward lane's), a stop or a report closing the dispatch's open questions, which `ask --resume` and `reply`
then refuse; `reply` refuses another answer than the one it holds; a lane's `check` reads only an active
dispatch's mailbox; and `task-update` refuses while a worker of the task is not settled.
FAKE_ORCA_START_MALFORMED answers ready without `effects`, and FAKE_ORCA_START_UNREADABLE starts the worker
but answers no JSON, so nothing names its dispatch: text, or with `nested` an array nested deeper than a JSON
decoder reads.
`worker-list` answers a page of `--limit` workers (100 by default) from its `--cursor`, newest first, and the
next page's `nextCursor` while more follow, each as a running one whose agent Orca heard no hook of
(recorded: `worker-list-unhooked.json`).
FAKE_ORCA_FORGETS_DISPATCHES answers every `worker-stop` `dispatch_not_found`, as an Orca that restarted does,
and leaves the dispatch's terminal running and shown.
FAKE_ORCA_HELPERS, a JSON object, is what each `worker-stop` Orca does not refuse adds to its result of the
worker's helpers (`helpers`, `helperStopError`), and, as `ok`, whether it answers so with `ok: true` (its
source).
"""

import copy
import json
import os
import sys
import time

from fakeorcarepos import discovered
from fakeorcastate import (
    RUN,
    STATE,
    awaited,
    bound,
    caller,
    emit,
    fixture,
    new_id,
    ok,
    overlap,
    refuse,
    state,
)
from fakeorcaterminals import LEAD, held_terminal

READINESS = "agent_readiness"  # the stage FAKE_ORCA_START_FAILS names for an agent not ready in time


def run_current(args):
    with state() as data:
        run = bound(data, caller(args))
    overlap("run-current")
    ok({"run": fixture("run-current")["result"]["run"] | {"id": run} if run else None})


def run_create(args):
    with state() as data:
        run = new_id(data, "run_") if data["runs"] else RUN
        data["runs"] = {
            key: None if coordinator == caller(args) else coordinator
            for key, coordinator in data["runs"].items()
        }
        data["runs"][run] = caller(args)
    result = fixture("run-create")["result"]
    result["run"] |= {"id": run, "objective": args["objective"]}
    ok(result)


def task_create(args):
    with state() as data:
        run = bound(data, caller(args))
        if not run:
            message = "No Run is bound. Use orchestration run-create or run-use first."
            refuse("run_required", message)
        task = new_id(data, "task_")
        data["tasks"][task] = {"spec": args["spec"], "status": "ready", "run": run}
    result = fixture("task-create")["result"]
    result["task"] |= {"id": task, "run_id": run, "spec": args["spec"], "task_title": args.get("task-title")}
    ok(result)


def task_update(args):
    with state() as data:
        # As orca-ide 1.4.305's `updateTaskStatus`, never while a worker of the task may run
        for key, dispatch in data["dispatches"].items():
            if (
                dispatch["task"] == args["id"]
                and dispatch["status"] in ACTIVE
                and dispatch["worker"] not in SETTLED
            ):
                said = f"Task {args['id']} cannot move to {args['status']} while supervised Dispatch {key} is"
                refuse("task_not_startable", f"{said} active; stop or settle its worker first.")
        data["tasks"][args["id"]]["status"] = args["status"]
    ok({"task": {"id": args["id"], "status": args["status"]}})


def worker_start(args):
    worktree = args["worktree"].removeprefix("path:")
    if not discovered(worktree):
        emit(fixture("worktree-not-found"), 1)
    with state() as data:
        dispatch = new_id(data, "ctx_")
        spec = data["tasks"][args["task"]]["spec"]
        data["tasks"][args["task"]]["status"] = "dispatched"
        run = data["tasks"][args["task"]]["run"]
        stages = os.environ.get("FAKE_ORCA_START_FAILS", "").split(",")
        stage = stages[data["failedStarts"]] if data["failedStarts"] < len(stages) else ""
        if stage:
            data["failedStarts"] += 1
        # Still waiting for its agent, Orca has typed nothing yet
        waits = stage == READINESS and not os.environ.get("FAKE_ORCA_LATE_AGENT")
        # The agent runs there already: Orca types the task into it and starts none (B3, #387)
        terminal = args["terminal"]
        staging = STATE / f".input-{os.getpid()}"
        # Typed and submitted; with FAKE_ORCA_UNSENT, left a draft in the agent's prompt (#562)
        unsent = os.environ.get("FAKE_ORCA_UNSENT")
        if not waits:
            staging.write_text(f"{LEAD} \x1b[200~{spec}\x1b[201~" if unsent else spec)
            os.replace(staging, STATE / f"{terminal}.{'draft' if unsent else 'input'}")
        failed = stage and stage != READINESS
        data["dispatches"][dispatch] = {
            "task": args["task"],
            "run": run,
            "terminal": terminal,
            "worktree": worktree,
            "status": "pending" if waits else "failed" if failed else "dispatched",
            "worker": "starting" if waits else "failed" if failed else "ready",  # Orca's worker state
            "pid": data["terminals"][terminal]["pid"],
        }
    # Orca returns only once the worker took its input, so the worker may already run lane commands.
    time.sleep(float(os.environ.get("FAKE_ORCA_START_DELAY", 0)))
    while not awaited("start", args["task"]):
        time.sleep(0.02)
    with state() as data:
        data["dispatches"][dispatch]["answered"] = time.time()
    result = fixture("worker-start")["result"] | {
        "runId": run,
        "taskId": args["task"],
        "dispatchId": dispatch,
    }
    failed, starting = fixture("worker-start-failed")["result"], fixture("worker-start-starting")["result"]
    for effect in result["effects"] + failed["effects"] + starting["effects"]:
        if effect["kind"] in ("terminal", "dispatch_input"):
            effect["id"] = terminal
        if effect["kind"] == "terminal":
            effect["action"] = "reused"
        elif effect["kind"] == "worktree":
            effect["id"] = worktree
    if stage:  # the terminal of a failed start stays, idle, until worker-release closes it
        if "timeout-ms" not in args:
            time.sleep(3600)
        ids = {"runId": run, "taskId": args["task"], "dispatchId": dispatch}
        if stage == READINESS:
            emit({"id": "fake", "ok": True, "result": starting | ids}, 1)
        emit({"id": "fake", "ok": True, "result": failed | ids | {"stage": stage, "failedStage": stage}}, 1)
    if unreadable := os.environ.get("FAKE_ORCA_START_UNREADABLE"):
        print(
            "[" * 1_000_000 + "]" * 1_000_000
            if unreadable == "nested"
            else "orca-ide: lost the connection to the app"
        )
        sys.exit(1)
    if os.environ.get("FAKE_ORCA_START_MALFORMED"):
        ok({key: value for key, value in result.items() if key != "effects"})
    ok(result)


def worker_list(args):
    template = fixture("worker-list")["result"]
    row = fixture("worker-list-unhooked")["result"]["workers"][0]
    with state() as data:
        rows = [
            copy.deepcopy(row)
            | {
                "dispatchId": key,
                "taskId": value["task"],
                "runId": value["run"],
                "dispatchStatus": value["status"],
                "agentTerminalHandle": value["terminal"],
            }
            for key, value in reversed(data["dispatches"].items())
        ]
    limit, start = int(args.get("limit", 100)), int(args.get("cursor", 0))
    more = start + limit < len(rows)
    page = {"total": len(rows), "hasMore": more, "nextCursor": str(start + limit) if more else None}
    ok(template | {"workers": rows[start : start + limit], "page": template["page"] | page})


SETTLED = ("succeeded", "failed", "stopped", "abandoned")  # the worker states Orca counts as settled
ACTIVE = ("pending", "dispatched")  # the dispatch states Orca counts as active


def worker_stop(args):
    """As orca-ide 1.4.305's `beginWorkerStop` and its CLI handler answer from the worker's state: a settled
    one its own state, settled already; a start still waiting for its agent `stopped`, its dispatch failed;
    one whose brief it typed `stop_unknown`, its dispatch left as it is, as Orca cannot close a terminal it
    did not open, and `ok: false` with that result from 1.4.329 on (recorded: `worker-stop-unknown.json`); any
    other (`stop_unknown`, a second stop) refused `dispatch_inactive`, until its terminal ends, which settles
    it. A stop closes the dispatch's open questions."""
    with state() as data:
        dispatch = data["dispatches"].get(args["dispatch"])
        if dispatch is None or os.environ.get("FAKE_ORCA_FORGETS_DISPATCHES"):
            emit(fixture("error"), 1)
        if dispatch["worker"] == "stop_unknown" and held_terminal(data, dispatch["terminal"]).get("closed"):
            dispatch |= {"status": "failed", "worker": "stopped"}
        was = dispatch["worker"]
        result = fixture("worker-stop")["result"] | {"dispatchId": args["dispatch"], "state": was}
        if was in SETTLED:
            stop_answered(result | {"alreadySettled": True})
        if was not in ("starting", "ready"):
            said = f"Dispatch {args['dispatch']} cannot stop from {was}."
            refuse("dispatch_inactive", said)
        closed(data, args["dispatch"])
        if was == "starting":
            dispatch |= {"status": "failed", "worker": "stopped"}
            stop_answered(result | {"state": "stopped", "alreadySettled": False})
        dispatch["worker"] = "stop_unknown"
    stop_answered(fixture("worker-stop-unknown")["result"] | {"dispatchId": args["dispatch"]}, False)


def stop_answered(result, confirmed=True):
    helpers = json.loads(os.environ.get("FAKE_ORCA_HELPERS", "{}"))
    answered = helpers.pop("ok", confirmed)
    emit({"id": "fake", "ok": answered, "result": result | helpers}, 0 if answered else 1)


def closed(data, dispatch):
    """Close the dispatch's unanswered questions, as Orca does once its worker stops or reports."""
    for asked in data["questions"].values():
        if asked["dispatch"] == dispatch and asked["answer"] is None:
            asked["closed"] = True


def worker_release(args):
    """As orca-ide 1.4.305 releases a worker on a terminal it did not open (`external`): refused
    `dispatch_inactive` until the worker is settled; then `retained` while that terminal runs (1.4.310's,
    recorded), `released` once it is gone, and `already_released` after that."""
    with state() as data:
        dispatch = data["dispatches"][args["dispatch"]]
        worker = dispatch["worker"]
        if worker not in SETTLED:
            said = f"Dispatch {args['dispatch']} is {worker}; only a settled worker can release."
            said += " Use worker-stop to cancel an active worker."
            refuse("dispatch_inactive", said)
        recorded = fixture("worker-release")["result"]
        result = {key: value for key, value in recorded.items() if key != "reason"} | {
            "dispatchId": args["dispatch"],
            "processAction": "none",
        }
        if dispatch.get("released"):
            ok(result | {"state": "already_released"})
        if not held_terminal(data, dispatch["terminal"]).get("closed"):
            ok(result | {"state": "retained", "reason": "external_terminal"})
        dispatch["released"] = True
    ok(result | {"state": "released"})
