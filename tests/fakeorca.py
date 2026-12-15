"""A fake `orca-ide` that replays the recorded output shapes in `fixtures/orca/`: each `orchestration` command
answers its whole record, as orca-ide 1.4.305 and 1.4.310 do with `--full`, which steward passes to every one.
The recordings are 1.4.310's, made on a scratch `orca-ide serve` with its own HOME and data (#630), but for
`worker-start-failed.json` (an earlier version's, in the shape 1.4.305's and 1.4.310's source still answer a
start that fails at a stage).

It keeps the few facts steward reads (worktrees, tasks, dispatches, messages, questions) in a state file and
answers each command with its recorded fixture, ids and fields replaced. Every invocation is appended to
`calls.jsonl` with the caller's terminal. `worker-start --terminal` types the task spec into the fake agent
`terminal create` started there, which records it as its stdin (`lanefixtures.FAKE_AGENT`), and `terminal
show` names a terminal's agent once that agent marked its prompt reached, as Orca names it there
(`agentIdentity`). `worker-start`, `worktree show` and `worktree rm` answer `selector_not_found` for a path
that is no git worktree of a repo Orca has, or one git made less than FAKE_ORCA_SCAN_DELAY seconds ago, which
Orca has not discovered yet (it rescans every 30 s).

A mailbox's messages are taken as orca-ide 1.4.256 takes them: a `check` answers the oldest 50 unread at most
and marks them read as it answers (`takeMailboxDelivery`), and `check --wait` waits for one; `check --peek`
answers the unread messages and marks none read, and with `--wait` it waits, a waiter as any other, until one
is unread or one arrives; with `--types` it answers and waits for those types alone; `check --all` answers
every message and marks none read. A `worker_done` marks its dispatch's unread heartbeats read. A message ends
at once each live wait on its mailbox of no type or of its type, as orca-ide 1.4.310's `notifyMessageArrived`
does. A message to the Run is marked `nudged` when it ended none, as Orca then wakes the coordinator's
terminal for it, and, with FAKE_ORCA_REPOINT, when a take that began after it landed takes it that many
seconds after it landed (`repointed`). FAKE_ORCA_CHECK_DELAY is the seconds a `check` takes to start, as the
CLI's start-up, before it reads or waits. A `check --retry-request <id>` keeps its answer under its caller
and id, as orca-ide 1.4.269 does: the same check again answers it again, waits with the first while that one
waits, and answers `cancelled` with no message once the first was killed first; one with other arguments is
refused `request_mismatch`, and one whose id is no UUID is refused, as Orca refuses it (the code is the
fake's own).

FAKE_ORCA_AWAIT names, comma-separated, steps the fake holds until the other side's step reached it, so a row
orders them by events rather than by a delay: each step waits for the file `await.<step>.<key>` in the state
directory. `wait`: a `check --wait` past its timeout answers only once that file, keyed by the check's pid,
exists, which the row writes; `start`: `worker-start` answers only once the row wrote it, keyed by the task.
`scan`: Orca finds a new tree only once a `worktree show` refused it, which the fake writes itself, keyed by
the tree's directory name. `worker-start` records when it answered, as its dispatch's `answered`
(`time.time()`), so a row ordered by FAKE_ORCA_START_DELAY can tell that load lost that order.

Like the real CLI, it answers in text without `--json`, and refuses a `worker_done` without `--outcome`.
A `send --to run:<id>`, the coordinator's to its own Run, stores the message there with its `--payload` as
sent, as orca-ide 1.4.256 did in C5's spike (#519).
A `send --to dispatch:<id>` to a settled dispatch does what orca-ide 1.4.256's runtime does (its follow-up
planner, then its `dispatch_inactive` check): a `status`, `dispatch` or `handoff` starts a follow-up worker,
recorded in the state's `followUps` and answered as a worker-start receipt with no `message`, and any other
type is refused `dispatch_inactive`, nothing stored. Its report hook too: a `worker_done` with such a message
still unread in its dispatch's mailbox (a reply is stored as `status`) records a follow-up worker for it.

Environment: FAKE_ORCA_STATE (its directory), FAKE_ORCA_REPOS (JSON: the paths Orca already has),
FAKE_ORCA_CALLS and FAKE_ORCA_BEHAVIOUR (the lab's), FAKE_ORCA_PATH (prepended to the worker's PATH).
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
FAKE_ORCA_OVERLAP holds the checks `repo list` and `run-current` open for a second caller (`overlap`).
FAKE_ORCA_DROPS carries out the command it names (`orchestration run-create`, say), then drops the field of
its result that follows its `: ` (`run.id`) from its answer, which steward then cannot read.
FAKE_ORCA_DOWN names a file while which every command answers `runtime_unavailable`, as orca-ide 1.4.310's CLI
does while no app runs, as in its restart.
FAKE_ORCA_FAILS fails the command it names (`orchestration worker-stop`, say) with the recorded error,
saying what follows its `: `, if anything, under a code of its own that steward takes as any failure, or
under FAKE_ORCA_FAILS_CODE (the recorded code, `dispatch_not_found`, is what `worker-stop` answers for a
dispatch it has no record of, as Orca's does). FAKE_ORCA_RM_FAILS fails `worktree rm`, which otherwise answers
once its removal is done, as orca-ide 1.4.269 on waits for Orca's removal, and a removal git refused with
Orca's error (recorded: `worktree-rm-refused.json`), Orca keeping its record of the tree, as orca-ide 1.4.305
does: a tree whose `.git` is gone it drops from git and answers removed, what is in it left, and one whose
`.git` git's removal left it moves aside to `.orca-trash-<uuid>`, deletes there and names what it could not
delete (recorded: `worktree-rm-trashed.json`); it deletes no branch. The removal runs
apart from the CLI, as Orca's own, so it goes on when its caller stops waiting; with FAKE_ORCA_RM_GATE it
starts only once the file that names exists, the state's `removing` naming the tree from when the removal
runs apart from the CLI until it is done.
`terminal show` answers a terminal as live until `terminal close` closes it, and then as exited, as Orca
shows one the operator closed; with FAKE_ORCA_FORGETS_CLOSED, `terminal_handle_stale`, as Orca answers a
handle it forgot. FAKE_ORCA_CLOSE_FAILS
fails `terminal close` as Orca does one that cannot confirm the process stopped, and leaves the terminal;
FAKE_ORCA_CLOSE_LEAVES answers it closed and leaves it live, as Orca does when it did not kill the PTY.
`worktree set` keeps the name and links it is given, which `worktree show` then answers.
`worker-list` answers a page of `--limit` workers (100 by default) from its `--cursor`, newest first, and the
next page's `nextCursor` while more follow.
`terminal list` lists the terminal of each dispatch not closed, as many as its `--limit` (200 by default),
`truncated` when there are more, as orca-ide 1.4.245 does: the runtime's listing answers `terminals` (a
summary of each, as `terminal show` answers one), `hostScope`, `topologyRevisions`, `totalCount` and
`truncated`, as orca-ide 1.4.305 and 1.4.310 still do (recorded). `terminal
show` shows a live terminal's last lines as `preview`, and an `agentWait` while the last of them is Claude
Code's question to proceed, as Orca shows one it reads from the screen, stamped with when it began.
FAKE_ORCA_UNSENT has `worker-start` leave the task a draft in the agent's prompt, as orca-ide 1.4.269 did
(#562): typed as Orca types a brief, its LEAD and then the task as a bracketed paste, which `terminal read
--screen` shows as `draft`, the paste folded as Claude Code shows one, and `terminal send --enter` submits to
the agent.
FAKE_ORCA_FORGETS_DISPATCHES answers every `worker-stop` `dispatch_not_found`, as an Orca that restarted does,
and leaves the dispatch's terminal running and shown.
`repo list` names the FAKE_ORCA_REPOS paths and those `repo add` added, which refuses a path that is not a git
repository as Orca does; each hides its non-Orca worktrees, as a new Orca repo does, until `repo set` shows
them. Each has an id of its own and is named by its folder, as Orca names one, until `project setup-update
--setup <its id> --display-name` names it: orca-ide 1.4.245's source writes a repo-backed setup's name onto
the repo, whose id the setup's is. It answers the repo's row alone, of which steward reads nothing: no
recording, since one would rename a repo in the owner's Orca. A `path:` repo selector names the repo held by
that text, NFC-normalized, case and all, else none (`repo_not_found`), as orca-ide 1.4.245 compares them on
Linux and macOS.

A terminal coordinates no Run until its `run-create`, which makes a new Run (the first is `run_test`) and
rebinds that terminal to it, and `task-create` refuses `run_required` until then, as Orca does. A lane's
messages go to its task's Run. `check` reads the caller's mailbox: a worker's dispatch's, else the Run its
terminal coordinates, else its own, which steward never sends to; `check --run` reads that Run's, and refuses
`consumer_fenced` before anything else unless the caller coordinates it, as Orca does. With FAKE_ORCA_TELLS,
a question taken from a Run's mailbox gets Orca's notice that no one is running to answer it (`told`).
"""

import contextlib
import copy
import fcntl
import functools
import json
import os
import re
import signal
import sys
import time
import unicodedata
from pathlib import Path

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "orca"
READINESS = "agent_readiness"  # the stage FAKE_ORCA_START_FAILS names for an agent not ready in time
STATE = Path(os.environ["FAKE_ORCA_STATE"])
COMMAND = " ".join(part for part in sys.argv[1:3] if not part.startswith("--"))
RUN = "run_test"
LINKS = {"pr": "linkedPR", "issue": "linkedIssue"}  # `worktree set`'s flags and the fields they set
# What Orca types before a brief it then pastes into Claude, and how (orca-ide 1.4.305's source)
LEAD = "Please carry out this task from my Orca coordinator by following the brief I pasted below."
PASTE = re.compile("\x1b\\[200~(.*?)\x1b\\[201~", re.S)
BATCH = 50  # messages in one batch, at most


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
        data.setdefault("woken", [])  # the waits a message ended, by pid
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


def git(*args, cwd):
    import subprocess  # only where it is used, as the suite starts the fake thousands of times; shutil too

    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def caller(args):
    return args.get("from") or args.get("terminal") or os.environ.get("ORCA_TERMINAL_HANDLE")


def bound(data, handle):
    """The Run the terminal coordinates."""
    return next((run for run, coordinator in data["runs"].items() if handle and coordinator == handle), None)


def lane_dispatch(data, handle):
    return next((key for key, value in data["dispatches"].items() if value["terminal"] == handle), None)


def message(data, *, sender, to, kind, subject, body, thread=None, payload=None):
    template = fixture("send")["result"]["message"]
    entry = template | {
        "id": new_id(data, "msg_"),
        "run_id": to.removeprefix("run:")
        if to.startswith("run:")
        else run_of(data, to.removeprefix("dispatch:")),
        "from_handle": sender,
        "to_handle": to,
        "subject": subject,
        "body": body,
        "type": kind,
        "thread_id": thread,
        "payload": json.dumps(payload) if isinstance(payload, dict) else payload,
        "read": False,
        "at": time.time(),  # when it landed
    }
    waiters = data["waiters"].get(to, [])
    woken = [waiter for waiter in waiters if live(waiter["pid"]) and kind in waiter.get("types", [kind])]
    waiters[:] = [waiter for waiter in waiters if waiter not in woken]
    data["woken"].extend(waiter["pid"] for waiter in woken)
    if to.startswith("run:"):
        entry["nudged"] = not woken
    data["messages"][entry["id"]] = entry
    return entry


def run_of(data, dispatch):
    return data["dispatches"].get(dispatch, {}).get("run", RUN)


def live(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def public(entry):
    return {key: value for key, value in entry.items() if key not in ("read", "nudged", "at")}


def repos():
    with state() as data:
        return [*json.loads(os.environ.get("FAKE_ORCA_REPOS", "[]")), *data["repos"]]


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


def repo_row(path):
    with state() as data:
        shown, name = path in data["shown"], data["names"].get(path, os.path.basename(path))
        ident = path.encode().hex()  # its own, never its path
        fields = data["fields"].get(ident, {})
    return fixture("repo-add")["result"]["repo"] | {
        **fields,
        "id": ident,
        "path": path,
        "displayName": name,
        "externalWorktreeVisibility": "show" if shown else "hide",
    }


def repo_list(args):
    paths = repos()
    overlap("repo-list")
    ok({"repos": [repo_row(path) for path in paths]})


def repo_add(args):
    import subprocess

    path = args["path"]
    if subprocess.run(["git", "-C", path, "rev-parse"], capture_output=True).returncode != 0:
        refuse("runtime_error", f"Not a valid git repository: {path}")
    with state() as data:
        data["repos"].append(path)
    ok({"repo": repo_row(path)})


def selected(selector):
    """The repo a `path:` selector names: the one held by its text, NFC-normalized, as Orca matches it."""
    text = unicodedata.normalize("NFC", os.path.normpath(selector.removeprefix("path:")))
    held = [path for path in repos() if unicodedata.normalize("NFC", os.path.normpath(path)) == text]
    if not held:
        refuse("repo_not_found", "repo_not_found")
    return held[0]


def repo_set(args):
    path = selected(args["repo"])
    with state() as data:
        shown = [other for other in data["shown"] if other != path]
        data["shown"] = [*shown, path] if args["external-worktree-visibility"] == "show" else shown
    ok({"repo": fixture("repo-set")["result"]["repo"] | repo_row(path)})


def setup_update(args):
    path = next((path for path in repos() if repo_row(path)["id"] == args["setup"]), None)
    if path is None:
        refuse("runtime_error", "setup not found")
    with state() as data:
        data["names"][path] = args["display-name"]
    ok({"repo": repo_row(path)})


def discovered(path):
    """The git directory of the worktree at `path` once Orca has found it, else None. Orca lists what `git
    worktree list` lists in a repo it has, a tree whose directory is gone too until git prunes it, once
    FAKE_ORCA_SCAN_DELAY seconds have passed since git made it, as Orca rescans a repo's worktrees only every
    30 s. Its record of a tree it found (`worktrees`) outlives git's and drops only in its `worktree rm`."""
    delay = float(os.environ.get("FAKE_ORCA_SCAN_DELAY", 0))
    for repo in repos():
        for link in Path(repo, ".git", "worktrees").glob("*/gitdir"):
            if (
                Path(link.read_text().strip()).parent == Path(path)
                and time.time() - link.stat().st_mtime >= delay
            ):
                with state() as data:
                    found = str(path) in data["worktrees"] or awaited("scan", Path(path).name)
                    if found and str(path) not in data["worktrees"]:
                        data["worktrees"].append(str(path))
                return link.parent if found else None
    return None


def worktree_show(args):
    path = args["worktree"].removeprefix("path:")
    if not discovered(path):
        mark("scan", Path(path).name).touch()
        emit(fixture("worktree-not-found"), 1)
    result = fixture("worktree-show")["result"]
    with state() as data:
        result["worktree"] |= {"path": path, **data["labels"].get(path, {})}
    ok(result)


def worktree_set(args):
    path = args["worktree"].removeprefix("path:")
    if not discovered(path):
        emit(fixture("worktree-not-found"), 1)
    label = {row: int(args[link]) for link, row in LINKS.items() if link in args}
    if "display-name" in args:
        label |= {"displayName": args["display-name"], "displayNameMode": "fixed"}
    with state() as data:
        data["labels"].setdefault(path, {}).update(label)
    worktree_show(args)


def worktree_rm(args):
    if os.environ.get("FAKE_ORCA_RM_FAILS"):
        emit(fixture("error"), 1)
    path = Path(args["worktree"].removeprefix("path:"))
    gitdir = discovered(path)
    if not gitdir:
        emit(fixture("worktree-not-found"), 1)
    refused = mark("refused", path.name)
    refused.unlink(missing_ok=True)
    removal = os.fork()
    if removal == 0:  # Orca's, which goes on when the CLI waiting for it is killed
        os.setsid()
        null = os.open(os.devnull, os.O_RDWR)
        for descriptor in (0, 1, 2):
            os.dup2(null, descriptor)
        import shutil
        import subprocess

        # Only now, apart from the CLI, the removal shows in the state: a caller that sees it there and
        # kills the CLI leaves a removal that goes on, never one that did not start.
        with state() as data:
            for dispatch in [*data["dispatches"].values(), *data["terminals"].values()]:
                if dispatch["worktree"] == str(path):  # Orca closes the worktree's terminals
                    close(dispatch)
            data["worktrees"].remove(str(path))
            data["removing"].append(str(path))
        failed = None
        try:
            gate = os.environ.get("FAKE_ORCA_RM_GATE")
            while gate and not os.path.exists(gate):  # late, as under a load or behind Orca's queue
                time.sleep(0.02)
            # When git finds no such tree, Orca takes it for an orphan and prunes the repo, every tree whose
            # directory is gone. A tree whose `.git` is gone it drops from git and answers removed, all in it
            # left. Else git removes it; a removal git refuses fails, Orca's record of the tree kept, and one
            # git ran that left the tree's `.git`, Orca moves aside to delete there, and leaves what it
            # cannot. It deletes no branch.
            common = gitdir.parent.parent
            git_rm = ["git", "worktree", "remove", "--force", str(path)]
            gone = path.is_dir() and not os.path.lexists(path / ".git")
            removed = None if gone else subprocess.run(git_rm, cwd=common, capture_output=True, text=True)
            if removed is None:
                shutil.rmtree(gitdir)
            elif "is not a working tree" in removed.stderr:
                git("worktree", "prune", cwd=common)
            elif removed.returncode and os.path.lexists(path / ".git") and not gitdir.exists():
                failed = trashed(path)
            elif removed.returncode:
                failed = removed.stderr.strip()
        finally:
            if failed is not None:
                refused.write_text(failed)
            with state() as data:
                data["removing"].remove(str(path))
                data["worktrees"] += [str(path)] if failed is not None else []
            os._exit(0)
    os.waitpid(removal, 0)
    if refused.exists():
        answer = fixture("worktree-rm-refused")
        answer["error"]["message"] = f"Failed to force delete worktree at {path}. {refused.read_text()}"
        emit(answer, 1)
    ok(fixture("worktree-rm")["result"])


def trashed(path):
    """Delete the tree at `path` as orca-ide 1.4.305 deletes one whose `.git` git's removal left: moved aside
    to `.orca-trash-<uuid>` first, then deleted there, which leaves what it cannot delete and says so, as its
    error answers it (recorded: `worktree-rm-trashed.json`). None once it deleted it all."""
    import shutil
    import uuid  # which imports platform

    trash = path.with_name(f".orca-trash-{uuid.uuid4()}")
    os.rename(path, trash)
    shutil.rmtree(trash, ignore_errors=True)
    if not os.path.lexists(trash):
        return None
    recorded = fixture("worktree-rm-trashed")["error"]["message"]
    _, _, said = recorded.removeprefix("Failed to force delete worktree at ").partition(". ")
    return said.replace(re.search(r"[^ ]*/\.orca-trash-[0-9a-f-]{36}", said)[0], str(trash))


def stop(dispatch):
    with contextlib.suppress(ProcessLookupError, PermissionError):  # macOS: a group of zombies is EPERM
        os.killpg(dispatch["pid"], signal.SIGKILL)


def close(dispatch):
    stop(dispatch)
    dispatch["closed"] = True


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


def terminal_env(terminal, worktree):
    """The environment Orca gives a terminal it opens at `worktree`: the caller's, but steward's and Orca's
    own variables, which it sets anew."""
    env = {key: value for key, value in os.environ.items() if not key.startswith(("STEWARD_", "ORCA_"))}
    env |= {"ORCA_TERMINAL_HANDLE": terminal, "ORCA_PANE_KEY": f"pane_{terminal}"}
    env["ORCA_WORKTREE_ID"] = f"repo_fake::{worktree}"  # as Orca sets it in each terminal
    if app := os.environ.get("ORCA_CLI_BIN_DIR"):  # which Orca sets there too, to its CLI's directory (#610)
        env["ORCA_CLI_BIN_DIR"] = app
    env["PATH"] = f"{os.environ['FAKE_ORCA_PATH']}{os.pathsep}{env['PATH']}"
    return env


def opened(argv, terminal, worktree, env):
    """The process of a terminal at `worktree`, its output the terminal's log, which `terminal show`
    previews."""
    import subprocess

    log = open(STATE / f"{terminal}.log", "wb")  # noqa: SIM115 - the terminal owns it
    return subprocess.Popen(
        argv,
        cwd=worktree,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=log,
        stderr=log,  # never this command's own pipes, which its caller reads to the end
        start_new_session=True,
    )


def terminal_create(args):
    """A terminal at the worktree that runs `--command` as the login shell it starts would (`sh -c`); it ends
    when that command does, as one that execs its program, and `terminal show` then shows it exited."""
    worktree = args["worktree"].removeprefix("path:")
    with state() as data:
        terminal = new_id(data, "term_opened_")
        process = opened(["sh", "-c", args["command"]], terminal, worktree, terminal_env(terminal, worktree))
        data["terminals"][terminal] = {"worktree": worktree, "pid": process.pid, "title": args.get("title")}
    ok({"terminal": {"handle": terminal, "worktreeId": f"repo_fake::{worktree}", "title": args.get("title")}})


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
    row = template["workers"][0]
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
    did not open; any other (`stop_unknown`, a second stop) refused `dispatch_inactive`. A stop closes the
    dispatch's open questions."""
    with state() as data:
        dispatch = data["dispatches"].get(args["dispatch"])
        if dispatch is None or os.environ.get("FAKE_ORCA_FORGETS_DISPATCHES"):
            emit(fixture("error"), 1)
        was = dispatch["worker"]
        result = fixture("worker-stop")["result"] | {"dispatchId": args["dispatch"], "state": was}
        if was in SETTLED:
            ok(result | {"alreadySettled": True})
        if was not in ("starting", "ready"):
            said = f"Dispatch {args['dispatch']} cannot stop from {was}."
            refuse("dispatch_inactive", said)
        closed(data, args["dispatch"])
        if was == "starting":
            dispatch |= {"status": "failed", "worker": "stopped"}
            ok(result | {"state": "stopped", "alreadySettled": False})
        dispatch["worker"] = "stop_unknown"
    lost = "The worker terminal is external; no terminal was closed."
    ok(result | {"state": "stop_unknown", "alreadySettled": False, "lastError": lost})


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


def held_terminal(data, handle):
    """The record of the terminal: one `terminal create` opened, which ends with its process too, else its
    worker's."""
    if handle not in data["terminals"]:
        return data["dispatches"].get(lane_dispatch(data, handle))
    found = data["terminals"][handle]
    try:
        os.getpgid(found["pid"])
    except ProcessLookupError:
        found["closed"] = True
    return found


def terminal_show(args):
    with state() as data:
        dispatch = held_terminal(data, args["terminal"])
    if dispatch is None or (dispatch.get("closed") and os.environ.get("FAKE_ORCA_FORGETS_CLOSED")):
        emit(fixture("terminal-show-stale"), 1)
    if dispatch.get("closed"):
        result = fixture("terminal-show-exited")["result"]
    else:
        result = fixture("terminal-show")["result"]
        result["terminal"]["worktreePath"] = dispatch["worktree"]
        # As Orca's `preview`, the last six lines with text, at most 300 characters; and a wait while the
        # last asks Claude Code's question to proceed, as Orca reads it from the screen.
        screen = (STATE / f"{args['terminal']}.log").read_text(errors="replace").splitlines()
        lines = [line.strip() for line in screen if line.strip()]
        result["terminal"]["preview"] = "\n".join(lines[-6:])[-300:]
        named = STATE / f"{args['terminal']}.agent"  # what the fake agent marks once at its prompt
        result["terminal"]["agentIdentity"] = named.read_text() if named.exists() else None
        if lines and lines[-1] == "Do you want to proceed?":  # stamped, as Orca does, when the wait began
            wait = {"source": "prompt-text", "reason": "agent-approval-prompt", "since": len(screen)}
            result["terminal"]["agentWait"] = wait
    result["terminal"]["handle"] = args["terminal"]
    ok(result)


def terminal_read(args):
    """`terminal read --screen`, as orca-ide 1.4.305's source answers it: the draft its agent's prompt holds
    unsubmitted, each bracketed paste folded as Claude Code shows one, and no output, which steward does not
    read."""
    with state() as data:
        if held_terminal(data, args["terminal"]) is None:
            emit(fixture("terminal-show-stale"), 1)
    typed = STATE / f"{args['terminal']}.draft"
    held = typed.read_text() if typed.exists() else ""
    draft = PASTE.sub(lambda paste: f"[Pasted text #1 +{len(paste[1].splitlines()) - 1} lines]", held)
    shown = {
        "handle": args["terminal"],
        "status": "running",
        "tail": [],
        "truncated": False,
        "nextCursor": None,
    }
    ok({"terminal": shown | {"source": "screen"} | ({"draft": draft} if draft else {})})


def terminal_send(args):
    """`terminal send --enter` with no text, as orca-ide 1.4.305's source answers it: a carriage return,
    which submits the draft the agent's prompt holds, so the agent reads it."""
    typed = STATE / f"{args['terminal']}.draft"
    if typed.exists():
        typed.write_text(PASTE.sub(r"\1", typed.read_text()))  # what the agent reads: the paste's text
        os.replace(typed, STATE / f"{args['terminal']}.input")
    ok({"send": {"handle": args["terminal"], "accepted": True, "bytesWritten": 1}})


def terminal_list(args):
    with state() as data:
        handles = dict.fromkeys(
            [*(value["terminal"] for value in data["dispatches"].values()), *data["terminals"]]
        )
        live = [(handle, held_terminal(data, handle)) for handle in handles]
    template = fixture("terminal-list")["result"]
    row, limit = template["terminals"][0], int(args.get("limit", 200))
    rows = [
        row | {"handle": handle, "worktreePath": value["worktree"]}
        for handle, value in live
        if not value.get("closed")
    ]
    ok(template | {"terminals": rows[:limit], "totalCount": len(rows), "truncated": len(rows) > limit})


def terminal_close(args):
    if os.environ.get("FAKE_ORCA_CLOSE_FAILS"):
        said = f"Terminal {args['terminal']} close failed to confirm the PTY stopped (live). The PTY is live."
        refuse("terminal_stop_live", said)
    if os.environ.get("FAKE_ORCA_CLOSE_LEAVES"):
        ok({"close": {"handle": args["terminal"], "ptyKilled": False}})
    with state() as data:
        close(held_terminal(data, args["terminal"]))
    ok({"close": {"handle": args["terminal"], "ptyKilled": True}})  # steward reads no field of this


CONTINUES = ("status", "dispatch", "handoff")  # the types for which Orca continues a settled dispatch


def follow(data, dispatch):
    """A new worker that continues the settled `dispatch`, as Orca starts one: its id."""
    follow_up = new_id(data, "ctx_")
    data["followUps"] = {**data.get("followUps", {}), follow_up: dispatch}
    return follow_up


def send(args):
    if args["type"] == "worker_done" and args.get("outcome") not in ("succeeded", "failed"):
        refuse("invalid_argument", "worker_done requires --outcome succeeded or failed")
    with state() as data:
        if args.get("to", "").startswith("run:"):  # the coordinator to its own Run: a watcher line's wake
            entry = message(
                data,
                sender=caller(args),
                to=args["to"],
                kind=args["type"],
                subject=args["subject"],
                body=args.get("body", ""),
                payload=args.get("payload"),
            )
            ok(fixture("send")["result"] | {"message": public(entry)})
        if "to" in args:  # the coordinator to one dispatch
            to = args["to"].removeprefix("dispatch:")
            status = data["dispatches"].get(to, {}).get("status", "dispatched")
            if status != "dispatched" and args["type"] in CONTINUES:
                follow_up = follow(data, to)  # a new worker continues the settled one, no message stored
                start = fixture("worker-start")["result"] | {"dispatchId": follow_up}
                ok(start | {"delivery": "started_fresh", "followUpOf": to})
            if status != "dispatched":
                said = f"Dispatch {to} is {status}; its worker will never read that mailbox."
                refuse("dispatch_inactive", said)
            entry = message(
                data,
                sender=caller(args),
                to=args["to"],
                kind=args["type"],
                subject=args["subject"],
                body=args.get("body", ""),
            )
            lifecycle = None
        else:  # a worker to its Run, as `--from` the dispatched terminal; Orca stores a raw --payload as sent
            payload = {"taskId": args.get("task-id"), "dispatchId": args.get("dispatch-id")}
            payload |= {key: args[key] for key in ("outcome", "phase") if key in args}
            payload = args.get("payload", payload)
            if args["type"] == "worker_done":  # Orca coalesces the dispatch's heartbeats into its completion
                for earlier in data["messages"].values():
                    sent = {}
                    with contextlib.suppress(TypeError, ValueError, RecursionError):  # none, or a raw one
                        sent = json.loads(earlier["payload"]) if earlier["type"] == "heartbeat" else {}
                    if isinstance(sent, dict) and sent.get("dispatchId") == args.get("dispatch-id"):
                        earlier["read"] = True
            entry = message(
                data,
                sender=caller(args),
                to=f"run:{run_of(data, args.get('dispatch-id'))}",
                kind=args["type"],
                subject=args["subject"],
                body=args.get("body", ""),
                payload=payload,
            )
            lifecycle = None
            if args["type"] == "worker_done":  # as orca-ide 1.4.305 settles it, a `stop_unknown` worker's too
                succeeded = args["outcome"] == "succeeded"
                data["dispatches"][args["dispatch-id"]] |= {
                    "status": "completed" if succeeded else "failed",
                    "worker": "succeeded" if succeeded else "failed",
                }
                closed(data, args["dispatch-id"])
                mailbox = f"dispatch:{args['dispatch-id']}"
                unread = [entry for entry in data["messages"].values() if entry["to_handle"] == mailbox]
                if any(entry["type"] in CONTINUES for entry in unread if not entry["read"]):  # report hook
                    follow(data, args["dispatch-id"])
                lifecycle = {
                    "action": "completed",
                    "taskId": args["task-id"],
                    "dispatchId": args["dispatch-id"],
                }
    result = {"message": public(entry), **({"lifecycle": lifecycle} if lifecycle else {})}
    ok(fixture("send")["result"] | result)


def ask(args):
    with state() as data:
        if "resume" in args:
            question = args["resume"]
        else:
            dispatch = lane_dispatch(data, caller(args))
            task = data["dispatches"][dispatch]["task"]
            options = args["options"].split(",") if "options" in args else []
            payload = {
                "taskId": task,
                "dispatchId": dispatch,
                "question": args["question"],
                "options": options,
            }
            entry = message(
                data,
                sender=f"dispatch:{dispatch}",
                to=f"run:{run_of(data, dispatch)}",
                kind="question",
                subject="Question",
                body=args["question"],
                payload=payload,
            )
            question = entry["id"]
            entry["thread_id"] = question
            data["questions"][question] = {"dispatch": dispatch, "answer": None}
    deadline = time.monotonic() + int(args["timeout-ms"]) / 1000
    while True:
        with state() as data:
            asked = data["questions"][question]
            if asked.get("closed"):  # as orca-ide 1.4.305's resume loop (`_An`) refuses a closed question
                said = f"Question {question} closed because its Dispatch is inactive."
                refuse("dispatch_inactive", said)
            if asked["answer"] is not None:
                data["messages"][asked["answer_id"]]["read"] = True  # as Orca: the answer was delivered
                result = fixture("ask-answered")["result"]
                ok(result | {"messageId": question, "threadId": question} | asked["result"])
            notice = data["messages"].get(asked.get("notice"), {"read": True})
            if not notice["read"]:  # as orca-ide 1.4.305 answers its unread notice, and marks it read
                notice["read"] = True
                result = fixture("ask-timed-out")["result"] | {"messageId": question, "threadId": question}
                ok(result | {"timedOut": False, "notice": notice["body"], "told": asked["told"]})
        # orca-ide 1.4.305 and 1.4.310 both answer a new ask from a working worker at once, pending, where
        # this fake waits out its deadline first; only a resume waits in Orca, and times out
        if time.monotonic() >= deadline:
            name, code = ("ask-timed-out", 1) if "resume" in args else ("ask-pending", 0)
            result = fixture(name)["result"] | {"messageId": question, "threadId": question}
            emit({"id": "fake", "ok": True, "result": result}, code)
        time.sleep(0.05)


def reply(args):
    """As orca-ide 1.4.305's `answerQuestion`: a closed question refused `dispatch_inactive`; an answered one
    answered again, its first answer kept, for the same body, and refused `answer_conflict` for another; else
    the answer; the question marked read in the Run's mailbox."""
    with state() as data:
        asked = data["questions"][args["id"]]
        if asked.get("closed"):
            said = f"Question {args['id']} is closed because its Dispatch is inactive."
            refuse("dispatch_inactive", said)
        data["messages"][args["id"]]["read"] = True
        if asked["answer"] is not None and asked["answer"] != args["body"]:
            said = f"Question {args['id']} already has a different answer."
            refuse("answer_conflict", said)
        if asked["answer"] is not None:  # Orca keeps the first answer and returns it
            earlier = public(data["messages"][asked["answer_id"]])
            ok(fixture("reply")["result"] | {"message": earlier, "duplicate": True})
        entry = message(
            data,
            sender=f"run:{run_of(data, asked['dispatch'])}",
            to=f"dispatch:{asked['dispatch']}",
            kind="status",
            subject="Re: Question",
            body=args["body"],
            thread=args["id"],
        )
        asked |= {
            "answer": args["body"],
            "answer_id": entry["id"],
            "result": {"answer": args["body"], "answerMessageId": entry["id"]},
        }
    ok(fixture("reply")["result"] | {"message": public(entry)})


def check(args):
    time.sleep(float(os.environ.get("FAKE_ORCA_CHECK_DELAY", 0)))
    deadline = time.monotonic() + int(args.get("timeout-ms", 0)) / 1000
    peek, begun, registered = "peek" in args, None, False
    types = args["types"].split(",") if "types" in args else None
    asked = {key: value for key, value in args.items() if key not in ("retry-request", "json", "full")}
    while True:
        with state() as data:
            handle = caller(args)
            dispatch = None if "run" in args else lane_dispatch(data, handle)
            # As orca-ide 1.4.305: only an active dispatch's mailbox, else the terminal's own, and no take
            # once the terminal's last dispatch failed
            status = data["dispatches"][dispatch]["status"] if dispatch else None
            if status == "failed" and not {"peek", "all"} & args.keys():
                said = (
                    "This process no longer owns its Dispatch: the Attempt was re-attached to another worker"
                )
                refuse(
                    "consumer_fenced",
                    f"{said} or settled. Stop; do not send worker_done and do not retry the check.",
                )
            dispatch = dispatch if status in ACTIVE else None
            run = args.get("run") or bound(data, handle)
            if "run" in args and bound(data, handle) != run:
                if run not in data["runs"]:
                    error = {"code": "run_not_found", "message": f"Run {run} was not found."}
                elif bound(data, handle):
                    error = {
                        "code": "consumer_fenced",
                        "message": f"This coordinator terminal is bound to {bound(data, handle)}, not {run}.",
                    }
                else:
                    error = {
                        "code": "consumer_fenced",
                        "message": f"This coordinator terminal is no longer bound to Run {run}.",
                    }
                import uuid  # only here: the suite starts the fake thousands of times; uuid imports platform

                error["message"] += f" Orchestration mutation request ID: {uuid.uuid4()}."  # as Orca's
                refuse(**error)
            receipt = None
            if "retry-request" in args:  # Orca's receipt, by its caller and id; none of a refusal
                uuid_form = r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}"
                if not re.fullmatch(uuid_form, args["retry-request"], re.I):
                    refuse("invalid_argument", "--retry-request must be a UUID.")
                receipt = data.setdefault("receipts", {}).setdefault(f"{handle} {args['retry-request']}", {})
                if receipt.setdefault("args", asked) != asked:
                    said = f"Mutation request {args['retry-request']} was already used with other input."
                    refuse("request_mismatch", said)
                if "result" in receipt:  # the same answer again
                    ok(receipt["result"])
                if receipt.setdefault("pid", os.getpid()) != os.getpid():
                    if live(receipt["pid"]):  # its first call waits still: this one waits with it
                        time.sleep(0.02)
                        continue
                    cut = {"messages": [], "count": 0, "cancelled": True, "connectionLost": True}
                    receipt["result"] = fixture("check-empty")["result"] | {"acknowledged": None} | cut
                    ok(receipt["result"])  # cut off: Orca took nothing under it, and says so
            if not (dispatch or run):  # the terminal's own mailbox, which steward never sends to
                ok(fixture("check-empty")["result"] | {"acknowledged": None, "timedOut": False})
            mailbox = f"dispatch:{dispatch}" if dispatch else f"run:{run}"
            unread = [key for key, entry in data["messages"].items() if entry["to_handle"] == mailbox]
            if "all" in args:  # every message, read or not, and it marks none read
                messages = [public(data["messages"][key]) for key in unread]
                ok({"runId": run, "messages": messages, "count": len(messages), "acknowledged": None})
            unread = [key for key in unread if not data["messages"][key]["read"]][:BATCH]
            if peek and types:  # only a peek answers the types alone; a take answers the whole batch
                unread = [key for key in unread if data["messages"][key]["type"] in types]
            waiters = data["waiters"].setdefault(mailbox, [])
            due = time.monotonic() >= deadline and awaited("wait", os.getpid())
            begun = time.time() if begun is None else begun
            woke = registered and os.getpid() in data["woken"]  # a message of its types ended its wait
            if unread or "wait" not in args or due or (peek and woke):
                waiters[:] = [waiter for waiter in waiters if waiter["pid"] != os.getpid()]
                data["woken"] = [pid for pid in data["woken"] if pid != os.getpid()]
                messages = [public(data["messages"][key]) for key in unread]
                if peek:  # it marks nothing
                    ok({"runId": run, "messages": messages, "count": len(messages), "acknowledged": None})
                if not unread:
                    timed_out = "wait" in args
                    result = fixture("check-empty")["result"] | {"acknowledged": None, "timedOut": timed_out}
                else:
                    for key in unread:  # as orca-ide 1.4.256 marks a batch read as it returns it
                        data["messages"][key]["read"] = True
                        repointed(data["messages"][key], begun)
                        told(data, data["messages"][key])
                    template = fixture("check-lane" if dispatch else "check")["result"]
                    delivery = new_id(data, "delivery_")
                    result = template | {"deliveryId": delivery, "messages": messages, "replayed": False}
                if receipt is not None:
                    receipt["result"] = result
                ok(result)
            if os.getpid() not in [waiter["pid"] for waiter in waiters]:
                # When it times out, in wall-clock time, so a test can send while it surely waits.
                until = time.time() + deadline - time.monotonic()
                waiters.append({"pid": os.getpid(), "until": until, **({"types": types} if types else {})})
                registered = True
        time.sleep(0.02)


def told(data, entry):
    """Tell the asker of a question taken from a Run's mailbox that no one is running to answer it, as
    orca-ide 1.4.305 does when the taker's agent is not running and has no unread mail (FAKE_ORCA_TELLS: the
    suite runs no coordinator agent): its notice, threaded on the question in a reply's shape (recorded:
    `check-told.json`), once, the question left open, so a later reply still answers it; `ask --resume`
    answers it while it is unread."""
    asked = data["questions"].get(entry["id"]) if entry["type"] == "question" else None
    if (
        not os.environ.get("FAKE_ORCA_TELLS")
        or asked is None
        or asked["answer"] is not None
        or "told" in asked
    ):
        return
    asked["told"] = "unanswered"
    notice = fixture("check-told")["result"]["messages"][0]
    asked["notice"] = message(
        data,
        sender=f"run:{run_of(data, asked['dispatch'])}",
        to=f"dispatch:{asked['dispatch']}",
        kind=notice["type"],
        subject=notice["subject"],
        body=notice["body"],
        thread=entry["id"],
    )["id"]


def repointed(entry, begun):
    """Mark a Run message nudged as orca-ide 1.4.269 on re-points one (FAKE_ORCA_REPOINT): a take that began
    after it landed is no wait that took it at its arrival, and one that takes it that many seconds after it
    landed finds it unread with no waiter. Never a heartbeat's, which Orca never nudges for."""
    repoint = os.environ.get("FAKE_ORCA_REPOINT")
    if repoint is None or not entry["to_handle"].startswith("run:") or entry["type"] == "heartbeat":
        return
    if entry["at"] <= begun and time.time() - entry["at"] >= float(repoint):
        entry["nudged"] = True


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
