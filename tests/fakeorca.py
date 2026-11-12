"""A fake `orca-ide` that replays the recorded output shapes in `fixtures/orca/`: each `orchestration` command
answers its whole record, as orca-ide 1.4.256 does with `--full`, which steward passes to every one.

It keeps the few facts steward reads (worktrees, tasks, dispatches, messages, questions) in a state file and
answers each command with its recorded fixture, ids and fields replaced. Every invocation is appended to
`calls.jsonl` with the caller's terminal. `worker-start` records the worker like the fake agents do
(`calls/<n>.json`, the task spec as its stdin) and runs `behaviour.sh <n> orca` in the worktree as the
worker's terminal. It, `worktree show` and `worktree rm` answer `selector_not_found` for a path that is no git
worktree of a repo Orca has, or one git made less than FAKE_ORCA_SCAN_DELAY seconds ago, which Orca has not
discovered yet (it rescans every 30 s).

A mailbox replays its unacknowledged batch until `check --ack`, and `check --wait` waits for one. A batch
holds the oldest 50 unread messages at most, as Orca's, and counts only while one of them is unread, and a
`worker_done` marks its dispatch's unread heartbeats read. A message to the Run is marked `nudged` when
neither a live waiter nor such a batch holds the Run's mailbox, as Orca then wakes the coordinator's terminal
for it. That whole-mailbox hold is the older one, modelled on orca-ide 1.4.223 and not measured again since:
orca-ide 1.4.245 holds back only the messages of an unacknowledged batch. The fake keeps the older hold, and
one row depends on it (test_watch's `..._never_leaves_a_batch_of_heartbeats_alone_holding_the_run_mailbox`):
under 1.4.245 both its reports land while a batch is unacknowledged, the window #30 keeps open as an upstream
ask, and get a nudge. Several waits may wait on one mailbox, and a batch wakes each with the same delivery, as
orca-ide 1.4.245's do. That replay is the older Orca's too: orca-ide 1.4.256 marks a batch handled as it
returns it, which FAKE_ORCA_TAKES models, every wait the batch woke still getting it, and a check with
`--ack` and no `--wait` then only acknowledges, answering no batch. `check --peek` answers
the unread messages and marks none handled; with `--wait`, it waits, a waiter as any other, until one is
unread or one arrives. FAKE_ORCA_CHECK_DELAY is the seconds a `check` takes to start, as the CLI's start-up,
before it acknowledges, reads or waits.

FAKE_ORCA_AWAIT names, comma-separated, steps the fake holds until the other side's step reached it, so a row
orders them by events rather than by a delay: each step waits for the file `await.<step>.<key>` in the state
directory. `wait`: a `check --wait` past its timeout answers only once that file, keyed by the check's pid,
exists, which the row writes; `start`: `worker-start` answers only once the row wrote it, keyed by the task.
`rm`: `worktree rm`'s background removal starts only once a `worktree list` left the tree out as one it
removes, or the tree's git directory is gone, as when steward took the tree first; `scan`: Orca finds a new
tree only once a `worktree show` refused it. The fake writes those two itself, keyed by the tree's directory
name. `worker-start` records when it answered, as its dispatch's `answered` (`time.time()`), so a row ordered
by FAKE_ORCA_START_DELAY can tell that load lost that order.

Like the real CLI, it answers in text without `--json`, and refuses a `worker_done` without `--outcome`.
A `send --to dispatch:<id>` to a settled dispatch does what orca-ide 1.4.256's runtime does (its follow-up
planner, then its `dispatch_inactive` check): a `status`, `dispatch` or `handoff` starts a follow-up worker,
recorded in the state's `followUps` and answered as a worker-start receipt with no `message`, and any other
type is refused `dispatch_inactive`, nothing stored. Its report hook too: a `worker_done` with such a message
still unread in its dispatch's mailbox (a reply is stored as `status`) records a follow-up worker for it.

Environment: FAKE_ORCA_STATE (its directory), FAKE_ORCA_REPOS (JSON: the paths Orca already has),
FAKE_ORCA_CALLS and FAKE_ORCA_BEHAVIOUR (the lab's), FAKE_ORCA_PATH (prepended to the worker's PATH).
FAKE_ORCA_START_FAILS starts the worker's terminal but answers, as the real Orca did when its readiness wait
timed out, that it failed (recorded: `worker-start-failed.json`); like Orca it then answers only by
`--timeout-ms`, and hangs without one. FAKE_ORCA_START_MALFORMED answers ready without `effects`, and
FAKE_ORCA_START_UNREADABLE starts the worker but answers no JSON, so nothing names its dispatch: text, or with
`nested` an array nested deeper than a JSON decoder reads.
FAKE_ORCA_OVERLAP holds the checks `repo list` and `run-current` open for a second caller (`overlap`).
FAKE_ORCA_FAILS fails the command it names (`orchestration worker-stop`, say) with the recorded error,
saying what follows its `: `, if anything, under a code of its own that steward takes as any failure (the
recorded code, `dispatch_not_found`, is what `worker-stop` answers for a dispatch it has no record of, as
Orca's does). FAKE_ORCA_RM_FAILS fails `worktree rm`, which answers at once and removes the tree in the
background once the file that FAKE_ORCA_RM_GATE names exists, the state's `removing` naming the tree until it
is done, and `worktree list` leaving it out until then.
FAKE_ORCA_RELEASE_RETAINS answers `worker-release` the state it holds and leaves
the terminal, as Orca does `retained` for one it counts as taken over: `terminal show` answers it as live
until `terminal close` closes it, and then as exited, as Orca shows one the operator closed; with
FAKE_ORCA_FORGETS_CLOSED, `terminal_handle_stale`, as Orca answers a handle it forgot. FAKE_ORCA_CLOSE_FAILS
fails `terminal close` as Orca does one that cannot confirm the process stopped, and leaves the terminal;
FAKE_ORCA_CLOSE_LEAVES answers it closed and leaves it live, as Orca does when it did not kill the PTY.
`terminal list` lists the terminal of each dispatch not closed, as many as its `--limit` (200 by default),
`truncated` when there are more, as orca-ide 1.4.245 does; `terminal-list.json` follows that version's
source: the runtime's listing answers `terminals` (a summary of each, as `terminal show` answers one),
`hostScope`, `topologyRevisions`, `totalCount` and `truncated`, as orca-ide 1.4.256 still does. `terminal
show` shows a live terminal's last lines as `preview`, and an `agentWait` while the last of them is Claude
Code's question to proceed, as Orca shows one it reads from the screen, stamped with when it began.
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
`consumer_fenced` before anything else unless the caller coordinates it, as Orca does. `run-current.json` is
orca-ide 1.4.256's, recorded; `run-create.json` follows orca-ide 1.4.223's source, not a recording, since
recording it would bind a Run in the owner's Orca: the `orchestration.runCreate` handler answers a Run as
`run-current` does, its `runs` row with the coordinator's pane and session columns and `home_database`
dropped, and its times as ISO 8601 UTC, as orca-ide 1.4.256's still does with `--full`.
"""

import contextlib
import copy
import fcntl
import json
import os
import signal
import subprocess
import sys
import time
import unicodedata
from pathlib import Path

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "orca"
STATE = Path(os.environ["FAKE_ORCA_STATE"])
RUN = "run_test"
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
    emit({"id": "fake", "ok": True, "result": result})


@contextlib.contextmanager
def state():
    STATE.mkdir(parents=True, exist_ok=True)
    with open(STATE / "lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        path = STATE / "state.json"
        data = json.loads(path.read_text()) if path.exists() else {}
        for key in ("dispatches", "messages", "questions", "deliveries", "tasks", "waiters", "runs"):
            data.setdefault(key, {})
        data.setdefault("repos", [])
        data.setdefault("shown", [])  # the repos that show their non-Orca worktrees
        data.setdefault("names", {})  # each renamed repo's display name, by its path
        data.setdefault("worktrees", [])  # Orca's record of each worktree it found
        data.setdefault("removing", [])  # the worktrees its background removal has not finished
        data.setdefault("seq", 0)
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
    }
    if to.startswith("run:"):
        entry["nudged"] = not held(data, to)
    data["messages"][entry["id"]] = entry
    return entry


def run_of(data, dispatch):
    return data["dispatches"].get(dispatch, {}).get("run", RUN)


def held(data, mailbox):
    for waiter in data["waiters"].get(mailbox, []):
        with contextlib.suppress(ProcessLookupError):  # a waiter killed while it waited holds nothing
            os.kill(waiter["pid"], 0)
            return True
    return outstanding(data, mailbox) is not None


def outstanding(data, mailbox):
    """The mailbox's unacknowledged batch while one of its messages is unread."""
    return next(
        (
            key
            for key, batch in data["deliveries"].items()
            if batch["mailbox"] == mailbox
            and not all(data["messages"][item]["read"] for item in batch["messages"])
        ),
        None,
    )


def public(entry):
    return {key: value for key, value in entry.items() if key not in ("read", "nudged")}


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
    return fixture("repo-add")["result"]["repo"] | {
        "id": path.encode().hex(),  # its own, never its path
        "path": path,
        "displayName": name,
        "externalWorktreeVisibility": "show" if shown else "hide",
    }


def repo_list(args):
    paths = repos()
    overlap("repo-list")
    ok({"repos": [repo_row(path) for path in paths]})


def repo_add(args):
    path = args["path"]
    if subprocess.run(["git", "-C", path, "rev-parse"], capture_output=True).returncode != 0:
        error = {"code": "runtime_error", "message": f"Not a valid git repository: {path}"}
        emit({"id": "fake", "ok": False, "error": error}, 1)
    with state() as data:
        data["repos"].append(path)
    ok({"repo": repo_row(path)})


def selected(selector):
    """The repo a `path:` selector names: the one held by its text, NFC-normalized, as Orca matches it."""
    text = unicodedata.normalize("NFC", os.path.normpath(selector.removeprefix("path:")))
    held = [path for path in repos() if unicodedata.normalize("NFC", os.path.normpath(path)) == text]
    if not held:
        emit({"id": "fake", "ok": False, "error": {"code": "repo_not_found", "message": "repo_not_found"}}, 1)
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
        emit({"id": "fake", "ok": False, "error": {"code": "runtime_error", "message": "setup not found"}}, 1)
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
    result["worktree"] |= {"path": path}
    ok(result)


def worktree_rm(args):
    if os.environ.get("FAKE_ORCA_RM_FAILS"):
        emit(fixture("error"), 1)
    path = Path(args["worktree"].removeprefix("path:"))
    gitdir = discovered(path)
    if not gitdir:
        emit(fixture("worktree-not-found"), 1)
    with state() as data:
        for dispatch in data["dispatches"].values():
            if dispatch["worktree"] == str(path):  # Orca closes the worktree's terminals
                close(dispatch)
        data["worktrees"].remove(str(path))
        data["removing"].append(str(path))
    head = (gitdir / "HEAD").read_text().strip()
    branch = head.removeprefix("ref: refs/heads/") if head.startswith("ref: refs/heads/") else None
    if os.fork() == 0:
        os.setsid()
        null = os.open(os.devnull, os.O_RDWR)
        for descriptor in (0, 1, 2):  # so the caller, reading the answer, never waits for this
            os.dup2(null, descriptor)
        # Orca's removal, late as under a load or behind Orca's queue (orca-ide 1.4.223), once the gate and
        # FAKE_ORCA_AWAIT let it. When git finds no such tree, Orca takes it for an orphan and prunes the
        # repo, every tree whose directory is gone; else it deletes the branch that was checked out there, as
        # it read it when it answered, once a remote branch holds all of it. A removal git refuses just fails.
        common = gitdir.parent.parent
        try:
            gate = os.environ.get("FAKE_ORCA_RM_GATE")
            while (gate and not os.path.exists(gate)) or (not awaited("rm", path.name) and gitdir.exists()):
                time.sleep(0.02)
            removal = subprocess.run(
                ["git", "worktree", "remove", "--force", str(path)], cwd=common, capture_output=True
            )
            held = removal.returncode == 0 and branch
            held = held and git("branch", "--remotes", "--contains", f"refs/heads/{branch}", cwd=common)
            if b"is not a working tree" in removal.stderr:
                git("worktree", "prune", cwd=common)
            elif held:
                git("branch", "--quiet", "-D", branch, cwd=common)
        finally:
            with state() as data:
                data["removing"].remove(str(path))
            os._exit(0)
    ok(fixture("worktree-rm")["result"])


def worktree_list(args):
    """The repo's worktrees Orca found, but one its background removal has not finished, which Orca leaves
    out of a list until then, and lists again once that removal failed, as git still does. It follows
    orca-ide 1.4.223's `worktree.list` handler, not a recording: each row as `worktree show` answers one."""
    repo = Path(selected(args["repo"]))
    with state() as data:
        removing = list(data["removing"])
    listed = git("worktree", "list", "--porcelain", cwd=repo).splitlines()
    paths = [line.removeprefix("worktree ") for line in listed if line.startswith("worktree ")]
    rows = [
        fixture("worktree-show")["result"]["worktree"] | {"path": path}
        for path in paths
        if path not in removing and discovered(path)
    ]
    for path in paths:
        if path in removing:
            mark("rm", Path(path).name).touch()
    ok({"worktrees": rows, "totalCount": len(rows), "truncated": False})


def stop(dispatch):
    with contextlib.suppress(ProcessLookupError):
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
            emit({"id": "fake", "ok": False, "error": {"code": "run_required", "message": message}}, 1)
        task = new_id(data, "task_")
        data["tasks"][task] = {"spec": args["spec"], "status": "ready", "run": run}
    result = fixture("task-create")["result"]
    result["task"] |= {"id": task, "run_id": run, "spec": args["spec"], "task_title": args.get("task-title")}
    ok(result)


def task_update(args):
    with state() as data:
        data["tasks"][args["id"]]["status"] = args["status"]
    ok({"task": {"id": args["id"], "status": args["status"]}})


def worker_start(argv, args):
    worktree = args["worktree"].removeprefix("path:")
    if not discovered(worktree):
        emit(fixture("worktree-not-found"), 1)
    with state() as data:
        dispatch, terminal = new_id(data, "ctx_"), new_id(data, "term_worker_")
        spec = data["tasks"][args["task"]]["spec"]
        data["tasks"][args["task"]]["status"] = "dispatched"
        calls = Path(os.environ["FAKE_ORCA_CALLS"])
        calls.mkdir(parents=True, exist_ok=True)
        number = len(os.listdir(calls)) + 1
        env = {key: value for key, value in os.environ.items() if not key.startswith(("STEWARD_", "ORCA_"))}
        env |= {"ORCA_TERMINAL_HANDLE": terminal, "ORCA_PANE_KEY": f"pane_{terminal}"}
        env["ORCA_WORKTREE_ID"] = f"repo_fake::{worktree}"  # as Orca sets it in each terminal
        env["PATH"] = f"{os.environ['FAKE_ORCA_PATH']}{os.pathsep}{env['PATH']}"
        record = {"argv": argv, "stdin": spec, "cwd": worktree, "env": env}
        staging = calls.parent / f".call-{os.getpid()}.json"  # linked in whole, as the fake agents do
        staging.write_text(json.dumps(record))
        os.link(staging, calls / f"{number}.json")
        staging.unlink()
        behaviour = os.environ["FAKE_ORCA_BEHAVIOUR"]
        log = open(STATE / f"{terminal}.log", "wb")  # noqa: SIM115 - the worker owns it
        worker = subprocess.Popen(
            ["sh", behaviour, str(number), "orca"],
            cwd=worktree,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,  # never this command's own pipes, which its caller reads to the end
            start_new_session=True,
        )
        run = data["tasks"][args["task"]]["run"]
        data["dispatches"][dispatch] = {
            "task": args["task"],
            "run": run,
            "terminal": terminal,
            "worktree": worktree,
            "status": "dispatched",
            "pid": worker.pid,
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
    failed = fixture("worker-start-failed")["result"]
    for effect in result["effects"] + failed["effects"]:
        if effect["kind"] in ("terminal", "dispatch_input"):
            effect["id"] = terminal
        elif effect["kind"] == "worktree":
            effect["id"] = worktree
    if os.environ.get("FAKE_ORCA_START_FAILS"):
        if "timeout-ms" not in args:
            time.sleep(3600)
        with state() as data:  # the terminal stays, idle, until worker-release closes it
            data["dispatches"][dispatch]["status"] = "failed"
        failed |= {"runId": run, "taskId": args["task"], "dispatchId": dispatch}
        emit({"id": "fake", "ok": True, "result": failed}, 1)
    if unreadable := os.environ.get("FAKE_ORCA_START_UNREADABLE"):
        print(
            "[" * 100000 + "]" * 100000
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
    limit = int(args.get("limit", 100))
    ok(template | {"workers": rows[:limit], "page": template["page"] | {"total": len(rows)}})


def worker_stop(args):
    with state() as data:
        dispatch = data["dispatches"].get(args["dispatch"])
        if dispatch is None or os.environ.get("FAKE_ORCA_FORGETS_DISPATCHES"):
            emit(fixture("error"), 1)
        settled = dispatch["status"] != "dispatched"
        if not settled:
            stop(dispatch)
            dispatch["status"] = "failed"
    result = fixture("worker-stop")["result"] | {"dispatchId": args["dispatch"], "alreadySettled": settled}
    ok(result | {"state": "succeeded" if dispatch["status"] == "completed" else "stopped"})


def worker_release(args):
    with state() as data:
        dispatch = data["dispatches"][args["dispatch"]]
        if dispatch["status"] == "dispatched" or os.environ.get("FAKE_ORCA_RELEASE_RETAINS"):
            kept = os.environ.get("FAKE_ORCA_RELEASE_RETAINS") or "retained"
            ok({"dispatchId": args["dispatch"], "state": kept})  # the terminal stays
        close(dispatch)  # Orca closes the settled worker's agent terminal
    ok(fixture("worker-release")["result"] | {"dispatchId": args["dispatch"]})


def terminal_show(args):
    with state() as data:
        dispatch = data["dispatches"].get(lane_dispatch(data, args["terminal"]))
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
        if lines and lines[-1] == "Do you want to proceed?":  # stamped, as Orca does, when the wait began
            wait = {"source": "prompt-text", "reason": "agent-approval-prompt", "since": len(screen)}
            result["terminal"]["agentWait"] = wait
    result["terminal"]["handle"] = args["terminal"]
    ok(result)


def terminal_list(args):
    with state() as data:
        live = [value for value in data["dispatches"].values() if not value.get("closed")]
    template = fixture("terminal-list")["result"]
    row, limit = template["terminals"][0], int(args.get("limit", 200))
    rows = [row | {"handle": value["terminal"], "worktreePath": value["worktree"]} for value in live]
    ok(template | {"terminals": rows[:limit], "totalCount": len(rows), "truncated": len(rows) > limit})


def terminal_close(args):
    if os.environ.get("FAKE_ORCA_CLOSE_FAILS"):
        said = f"Terminal {args['terminal']} close failed to confirm the PTY stopped (live). The PTY is live."
        emit({"id": "fake", "ok": False, "error": {"code": "terminal_stop_live", "message": said}}, 1)
    if os.environ.get("FAKE_ORCA_CLOSE_LEAVES"):
        ok({"close": {"handle": args["terminal"], "ptyKilled": False}})
    with state() as data:
        close(data["dispatches"][lane_dispatch(data, args["terminal"])])
    ok({"close": {"handle": args["terminal"], "ptyKilled": True}})  # steward reads no field of this


CONTINUES = ("status", "dispatch", "handoff")  # the types for which Orca continues a settled dispatch


def follow(data, dispatch):
    """A new worker that continues the settled `dispatch`, as Orca starts one: its id."""
    follow_up = new_id(data, "ctx_")
    data["followUps"] = {**data.get("followUps", {}), follow_up: dispatch}
    return follow_up


def send(args):
    if args["type"] == "worker_done" and args.get("outcome") not in ("succeeded", "failed"):
        error = {"code": "invalid_argument", "message": "worker_done requires --outcome succeeded or failed"}
        emit({"id": "fake", "ok": False, "error": error}, 1)
    with state() as data:
        if "to" in args:  # the coordinator to one dispatch
            to = args["to"].removeprefix("dispatch:")
            status = data["dispatches"].get(to, {}).get("status", "dispatched")
            if status != "dispatched" and args["type"] in CONTINUES:
                follow_up = follow(data, to)  # a new worker continues the settled one, no message stored
                start = fixture("worker-start")["result"] | {"dispatchId": follow_up}
                ok(start | {"delivery": "started_fresh", "followUpOf": to})
            if status != "dispatched":
                said = f"Dispatch {to} is {status}; its worker will never read that mailbox."
                emit({"id": "fake", "ok": False, "error": {"code": "dispatch_inactive", "message": said}}, 1)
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
            if args["type"] == "worker_done":
                data["dispatches"][args["dispatch-id"]]["status"] = "completed"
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
            if asked["answer"] is not None:
                data["messages"][asked["answer_id"]]["read"] = True  # as Orca: the answer was delivered
                result = fixture("ask-answered")["result"]
                ok(result | {"messageId": question, "threadId": question} | asked["result"])
        if time.monotonic() >= deadline:
            result = fixture("ask-timed-out")["result"] | {"messageId": question, "threadId": question}
            emit({"id": "fake", "ok": True, "result": result}, 1)
        time.sleep(0.05)


def reply(args):
    with state() as data:
        asked = data["questions"][args["id"]]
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
    ack, peek, since = args.get("ack"), "peek" in args, None
    takes = bool(os.environ.get("FAKE_ORCA_TAKES"))
    while True:
        with state() as data:
            handle = caller(args)
            dispatch = None if "run" in args else lane_dispatch(data, handle)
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
                emit({"id": "fake", "ok": False, "error": error}, 1)
            if not (dispatch or run):  # the terminal's own mailbox, which steward never sends to
                ok(fixture("check-empty")["result"] | {"acknowledged": None, "timedOut": False})
            mailbox = f"dispatch:{dispatch}" if dispatch else f"run:{run}"
            unread = [key for key, entry in data["messages"].items() if entry["to_handle"] == mailbox]
            unread = [key for key in unread if not data["messages"][key]["read"]][:BATCH]
            waiters = data["waiters"].setdefault(mailbox, [])
            due = time.monotonic() >= deadline and awaited("wait", os.getpid())
            since = data["seq"] if since is None else since
            if peek and (unread or "wait" not in args or due or data["seq"] > since):  # it marks nothing
                waiters[:] = [waiter for waiter in waiters if waiter["pid"] != os.getpid()]
                messages = [public(data["messages"][key]) for key in unread]
                ok({"runId": run, "messages": messages, "count": len(messages), "acknowledged": None})
            if ack:  # in the same step as the wait it starts, as Orca's
                for key in data["deliveries"].pop(ack, {"messages": []})["messages"]:
                    data["messages"][key]["read"] = True
                if takes and "wait" not in args:  # orca-ide 1.4.256 then only acknowledges
                    ok(fixture("check-empty")["result"] | {"acknowledged": ack, "timedOut": False})
                ack = None
            # The delivery an arrival woke this wait with, shared with every wait it woke (FAKE_ORCA_TAKES).
            deliveries = data["deliveries"].items()
            delivery = next((key for key, batch in deliveries if os.getpid() in batch["woken"]), None)
            replayed = delivery is None and outstanding(data, mailbox) is not None
            delivery = delivery or outstanding(data, mailbox)
            if delivery is None and unread and not peek:
                delivery = new_id(data, "delivery_")
                woken = [waiter["pid"] for waiter in waiters if not waiter["peek"]] if takes else []
                data["deliveries"][delivery] = {"mailbox": mailbox, "messages": unread, "woken": woken}
            if delivery is not None or "wait" not in args or due:
                waiters[:] = [waiter for waiter in waiters if waiter["pid"] != os.getpid()]
                if delivery is None:
                    timed_out = "wait" in args
                    ok(
                        fixture("check-empty")["result"]
                        | {"acknowledged": args.get("ack"), "timedOut": timed_out}
                    )
                batch = data["deliveries"][delivery]
                batch["woken"] = [pid for pid in batch["woken"] if pid != os.getpid()]
                if takes:  # as orca-ide 1.4.256 marks a batch handled as it returns it
                    for key in batch["messages"]:
                        data["messages"][key]["read"] = True
                messages = [public(data["messages"][key]) for key in batch["messages"]]
                template = fixture("check-lane" if dispatch else "check")["result"]
                ok(template | {"deliveryId": delivery, "messages": messages, "replayed": replayed})
            if os.getpid() not in [waiter["pid"] for waiter in waiters]:
                # When it times out, in wall-clock time, so a test can send while it surely waits.
                until = time.time() + deadline - time.monotonic()
                waiters.append({"pid": os.getpid(), "until": until, "peek": peek})
        time.sleep(0.02)


def main():
    argv = sys.argv[1:]
    STATE.mkdir(parents=True, exist_ok=True)
    with open(STATE / "calls.jsonl", "a") as calls:
        calls.write(json.dumps({"argv": argv, "handle": os.environ.get("ORCA_TERMINAL_HANDLE")}) + "\n")
    if "--json" not in argv:
        print(f"orca {' '.join(argv[:2])}: (text output; pass --json for JSON)")
        sys.exit(0)
    args = flags(argv)
    command = " ".join(part for part in argv[:2] if not part.startswith("--"))
    failing, _, says = os.environ.get("FAKE_ORCA_FAILS", "").partition(": ")
    if command == failing:
        error = fixture("error")
        error["error"] |= {"code": "fake_failure", "message": says or error["error"]["message"]}
        emit(error, 1)
    handlers = {
        "repo list": repo_list,
        "repo add": repo_add,
        "repo set": repo_set,
        "project setup-update": setup_update,
        "worktree show": worktree_show,
        "worktree list": worktree_list,
        "worktree rm": worktree_rm,
        "orchestration run-current": run_current,
        "orchestration run-create": run_create,
        "orchestration task-create": task_create,
        "orchestration task-update": task_update,
        "orchestration worker-start": lambda args: worker_start(argv, args),
        "orchestration worker-list": worker_list,
        "orchestration worker-stop": worker_stop,
        "orchestration worker-release": worker_release,
        "terminal list": terminal_list,
        "terminal show": terminal_show,
        "terminal close": terminal_close,
        "orchestration send": send,
        "orchestration ask": ask,
        "orchestration reply": reply,
        "orchestration check": check,
    }
    handlers[command](args)


main()
