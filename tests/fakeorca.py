"""A fake `orca-ide` that replays the recorded output shapes in `fixtures/orca/`: each `orchestration` command
answers its whole record, as orca-ide 1.4.305 and 1.4.310 do with `--full`, which steward passes to every one.
The recordings are 1.4.310's, made on a scratch `orca-ide serve` with its own HOME and data (#630), whose
shapes 1.4.317 still answers (#772), but for `terminal-show-stale.json` (1.4.317's), `check-told.json` (not
seen again on 1.4.317, whose source still writes that notice) and `worker-start-failed.json` (an earlier
version's, in the shape 1.4.305's and 1.4.310's source still answer a start that fails at a stage).

This file answers one call: it hands the command to the part that answers it, each in a file of its own:
`fakeorcastate.py` (the state file and the answers every part gives), `fakeorcarepos.py` (repos and
worktrees), `fakeorcaterminals.py` (terminals), `fakeorcaworkers.py` (Runs, tasks and workers) and
`fakeorcamail.py` (the messages sent, asked, answered and taken). Every invocation is appended to
`calls.jsonl` with the caller's terminal. Like the real CLI, it answers in text without `--json`.

Environment: FAKE_ORCA_STATE (its directory), FAKE_ORCA_REPOS (JSON: the paths Orca already has),
FAKE_ORCA_CALLS and FAKE_ORCA_BEHAVIOUR (the lab's), FAKE_ORCA_PATH (prepended to the worker's PATH).
FAKE_ORCA_DOWN names a file while which every command answers `runtime_unavailable`, as orca-ide 1.4.310's CLI
does while no app runs, as in its restart.
FAKE_ORCA_FAILS fails the command it names (`orchestration worker-stop`, say) with the recorded error,
saying what follows its `: `, if anything, under a code of its own that steward takes as any failure, or
under FAKE_ORCA_FAILS_CODE (the recorded code, `dispatch_not_found`, is what `worker-stop` answers for a
dispatch it has no record of, as Orca's does).
"""

import json
import os
import sys

from fakeorcamail import ask, check, reply, send
from fakeorcarepos import (
    repo_add,
    repo_list,
    repo_set,
    setup_update,
    worktree_rm,
    worktree_set,
    worktree_show,
)
from fakeorcastate import COMMAND, STATE, emit, fixture, refuse
from fakeorcaterminals import (
    terminal_close,
    terminal_create,
    terminal_list,
    terminal_read,
    terminal_send,
    terminal_show,
)
from fakeorcaworkers import (
    run_create,
    run_current,
    task_create,
    task_update,
    worker_list,
    worker_release,
    worker_start,
    worker_stop,
)


def flags(argv):
    found, index = {}, 0
    while index < len(argv):
        if argv[index].startswith("--"):
            name = argv[index][2:]
            if index + 1 < len(argv) and not argv[index + 1].startswith("--"):
                found[name] = argv[index + 1]
                index += 2
                continue
            found[name] = True
        index += 1
    return found


def main():
    argv = sys.argv[1:]
    STATE.mkdir(parents=True, exist_ok=True)
    with open(STATE / "calls.jsonl", "a") as calls:
        calls.write(json.dumps({"argv": argv, "handle": os.environ.get("ORCA_TERMINAL_HANDLE")}) + "\n")
    if "--json" not in argv:
        print(f"orca {' '.join(argv[:2])}: (text output; pass --json for JSON)")
        sys.exit(0)
    args = flags(argv)
    if os.path.exists(os.environ.get("FAKE_ORCA_DOWN", "")):
        refuse(
            "runtime_unavailable",
            "Orca is not running: the process that last served this profile has exited.",
        )
    failing, _, says = os.environ.get("FAKE_ORCA_FAILS", "").partition(": ")
    if failing == COMMAND:
        error = fixture("error")
        code = os.environ.get("FAKE_ORCA_FAILS_CODE", "fake_failure")
        error["error"] |= {"code": code, "message": says or error["error"]["message"]}
        emit(error, 1)
    handlers = {
        "repo list": repo_list,
        "repo add": repo_add,
        "repo set": repo_set,
        "project setup-update": setup_update,
        "worktree show": worktree_show,
        "worktree set": worktree_set,
        "worktree rm": worktree_rm,
        "orchestration run-current": run_current,
        "orchestration run-create": run_create,
        "orchestration task-create": task_create,
        "orchestration task-update": task_update,
        "orchestration worker-start": worker_start,
        "orchestration worker-list": worker_list,
        "orchestration worker-stop": worker_stop,
        "orchestration worker-release": worker_release,
        "terminal create": terminal_create,
        "terminal list": terminal_list,
        "terminal show": terminal_show,
        "terminal read": terminal_read,
        "terminal send": terminal_send,
        "terminal close": terminal_close,
        "orchestration send": send,
        "orchestration ask": ask,
        "orchestration reply": reply,
        "orchestration check": check,
    }
    handlers[COMMAND](args)


main()
