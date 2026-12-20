"""The fake Orca's state and the answers every part of it gives (`fakeorca.py`).

It keeps the few facts steward reads (worktrees, tasks, dispatches, messages, questions) in a state file and
answers each command with its recorded fixture, ids and fields replaced.

FAKE_ORCA_AWAIT names, comma-separated, steps the fake holds until the other side's step reached it, so a row
orders them by events rather than by a delay: each step waits for the file `await.<step>.<key>` in the state
directory. `wait`: a `check --wait` past its timeout answers only once that file, keyed by the check's pid,
exists, which the row writes; `start`: `worker-start` answers only once the row wrote it, keyed by the task.
`scan`: Orca finds a new tree only once a `worktree show` refused it, which the fake writes itself, keyed by
the tree's directory name.
FAKE_ORCA_OVERLAP holds the checks `repo list` and `run-current` open for a second caller (`overlap`).
FAKE_ORCA_DROPS carries out the command it names (`orchestration run-create`, say), then drops the field of
its result that follows its `: ` (`run.id`) from its answer, which steward then cannot read.
"""

import contextlib
import fcntl
import functools
import json
import os
import sys
import time
from pathlib import Path

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "orca"
STATE = Path(os.environ["FAKE_ORCA_STATE"])
COMMAND = " ".join(part for part in sys.argv[1:3] if not part.startswith("--"))
RUN = "run_test"


def awaited(step, key):
    """Whether `step` of `key` goes on: at once, unless FAKE_ORCA_AWAIT names the step (`mark`)."""
    return step not in os.environ.get("FAKE_ORCA_AWAIT", "").split(",") or mark(step, key).exists()


def mark(step, key):
    return STATE / f"await.{step}.{key}"


def fixture(name):
    return json.loads((FIXTURES / f"{name}.json").read_text())


def emit(document, code=0):
    print(json.dumps(document))
    sys.exit(code)


def ok(result):
    dropping, _, field = os.environ.get("FAKE_ORCA_DROPS", "").partition(": ")
    if dropping == COMMAND:
        *path, last = field.split(".")
        functools.reduce(dict.get, path, result).pop(last)
    emit({"id": "fake", "ok": True, "result": result})


def refuse(code, message):
    emit({"id": "fake", "ok": False, "error": {"code": code, "message": message}}, 1)


@contextlib.contextmanager
def state():
    STATE.mkdir(parents=True, exist_ok=True)
    with open(STATE / "lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        path = STATE / "state.json"
        data = json.loads(path.read_text()) if path.exists() else {}
        for key in ("dispatches", "messages", "questions", "tasks", "waiters", "runs", "terminals"):
            data.setdefault(key, {})
        data.setdefault("repos", [])
        data.setdefault("shown", [])  # the repos that show their non-Orca worktrees
        data.setdefault("names", {})  # each renamed repo's display name, by its path
        data.setdefault("fields", {})  # what Orca holds of a repo beyond the fixture, by its id
        data.setdefault("worktrees", [])  # Orca's record of each worktree it found
        data.setdefault("labels", {})  # what `worktree set` set of each worktree's row, by its path
        data.setdefault("removing", [])  # the worktrees whose removal has not finished
        data.setdefault("seq", 0)
        data.setdefault("failedStarts", 0)  # the starts FAKE_ORCA_START_FAILS failed
        try:
            yield data
        finally:  # also when a handler exits inside, having answered; whole, as test readers take no lock
            staging = STATE / f".state.{os.getpid()}.json"
            staging.write_text(json.dumps(data))
            os.replace(staging, path)


def new_id(data, prefix):
    data["seq"] += 1
    return f"{prefix}{data['seq']:012d}"


def caller(args):
    return args.get("from") or args.get("terminal") or os.environ.get("ORCA_TERMINAL_HANDLE")


def bound(data, handle):
    """The Run the terminal coordinates."""
    return next((run for run, coordinator in data["runs"].items() if handle and coordinator == handle), None)


def lane_dispatch(data, handle):
    return next((key for key, value in data["dispatches"].items() if value["terminal"] == handle), None)


def overlap(check):
    """With FAKE_ORCA_OVERLAP, a check answers only once a second caller made it too, or after half a second,
    so two steward processes that check at once both see what Orca had before either creates."""
    if not os.environ.get("FAKE_ORCA_OVERLAP"):
        return
    arrivals = STATE / f"overlap-{check}"
    with open(arrivals, "a") as file:
        file.write(".")
    deadline = time.monotonic() + 0.5
    while len(arrivals.read_text()) < 2 and time.monotonic() < deadline:
        time.sleep(0.02)
