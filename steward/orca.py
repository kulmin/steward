"""The one module that calls the Orca CLI (DESIGN §2), so Orca's version drift can break only here.

Every call but one (`_request`) runs the command `_name` chooses (never a bare `orca`), with `--json`, and
reads Orca's envelope `{"ok": …, "result": …, "error": …}`; an `orchestration` call also passes `--full`,
as orca-ide (1.4.256 on) otherwise answers a compact view that leaves fields steward reads out
(`worker-list`'s `dispatchStatus`, `run-current`'s `run`). The readers below take only the fields steward
uses and name the one that is missing, so `doctor` can check the installed CLI's real output against them
(the contract). The shapes were recorded from orca-ide 1.4.310 on a scratch serve (`tests/fixtures/orca/`,
#630), but for `terminal read --screen` and `terminal send --enter`, whose fake answers follow its source, and
`terminal close`, whose answer steward does not read.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import NamedTuple

from steward import environment, events, lanes, log, process
from steward.dispatch import Marked, Parted, Written, parts

REACH_TIMEOUT = 5.0
CALL_TIMEOUT = 120.0
LISTED = 10000  # terminals a `terminal list` asks for at most, as Orca's own callers ask
# Milliseconds Orca may take to make a worker ready, below CALL_TIMEOUT: past it Orca still answers, with the
# dispatch it made, so steward can fence that dispatch instead of losing track of a starting agent.
START_TIMEOUT_MS = 90_000
# orca-ide 1.4.305 and 1.4.310 both answer a new `ask` from a working worker at once, pending, with its
# message id; only `ask --resume` waits, and times out
ASK_TIMEOUT_MS = 100
# Seconds an `ask` may take beyond its own timeout: the CLI's start and the round trip, never the general
# timeout, so a hanging Orca cannot hold the ask id past the agent's tool timeout.
ASK_MARGIN = 10.0
SCAN_TTL = 30.0  # seconds Orca keeps a repo's worktree scan before it looks for new worktrees again
NOT_FOUND = "selector_not_found"  # Orca's error code for a selector that names nothing it knows
NO_DISPATCH = "dispatch_not_found"  # its code for a dispatch it has no record of (recorded: `error.json`)
INACTIVE = "dispatch_inactive"  # its code for a write a dispatch's state refuses: a message, a release (#544)
# Its code for a caller that no longer holds the Dispatch or Run it names (orca-ide 1.4.305's source)
FENCED = "consumer_fenced"
READINESS = "agent_readiness"  # the stage of a start whose agent did not become ready (or was blocked)
# The state orca-ide 1.4.305 and 1.4.310 answer a start in whose agent is not ready by `--timeout-ms`
# (recorded: `worker-start-starting.json`), where 1.4.269 failed it at READINESS: Orca still waits and types
# the brief once the agent is ready, unless the dispatch is stopped first (`stop_worker`)
STARTING = "starting"
# How the name of a project's coordinators ends (`_share_heading`): no GitHub repo's name holds a space
COORDINATOR = " coordinator"
STALE = "terminal_handle_stale"  # its code for a terminal it forgot (recorded: `terminal-show-stale.json`)
# Its code for a call its app cannot take now, as while it restarts and no app runs (orca-ide 1.4.310's CLI)
UNAVAILABLE = "runtime_unavailable"
# Seconds a lane's own call goes on trying while Orca answers UNAVAILABLE, every RETRY: past the gap of a
# restart of its app (`restart`: its end, its start and READY_WAIT), so a lane's report reaches the Orca that
# runs after it, though the lane holds nothing that keeps a restart off (#631)
GAP, RETRY = 300.0, 2.0
# How Orca's error starts when git refused its removal of a worktree, which Orca then ran to its end
# (recorded: `worktree-rm-refused.json`; orca-ide 1.4.305 and 1.4.310 answer their own failure to delete what
# git left so)
REFUSED = "runtime_error: Failed to force delete worktree at "
# The line Orca types before the brief it pastes into a dispatch's agent, when that agent is Claude or one it
# does not know (never Codex), and with no other input of its own (orca-ide 1.4.305's source: the dispatch
# preamble's `leadLine`): a draft that starts with it is a brief Orca never submitted.
LEAD = "Please carry out this task from my Orca coordinator by following the brief I pasted below."
# The Orca version steward's suite proved: the answers the fake replays are 1.4.310's recordings from a
# scratch serve (#630), and the fake models its `check --retry-request`, its re-point and its notice on an
# unanswered question. A re-prove on another version sets it (the steward-coordinator skill, "Orca: re-prove
# an upgrade"), and doctor's `orca.cli` line warns while the installed Orca is another.
PROVEN = "1.4.310"
# The process that hosts Orca's terminals apart from its app, by its command line: it outlives the app, which
# its daemon started it below, with each terminal and what runs there (orca-ide 1.4.309 to 1.4.310, live,
# 2026-12-15, #631)
TERMINAL_HOST = re.compile(r"(?:^|/)orca-terminal-host(?: |$)")
# Where Orca.app keeps its CLI on macOS, for a process outside its terminals, which set ORCA_CLI_BIN_DIR to it
APP_BIN = "/Applications/Orca.app/Contents/Resources/bin"


class OrcaError(Parted):
    """An Orca call failed; its parts name the command and Orca's reason, all steward did not write `Written`,
    and any of it not Orca's answer (the system's words, what ORCA_* say) behind a marker (`Marked`, #356).
    `said`, when Orca's answer holds words, ends them: those words and only them, never steward's for a
    field Orca left out, which its raiser says before them in steward's voice. The raiser names it, so a
    refusal puts Orca's words behind their marker (`orcabackend.said`) without a guess at where they start.
    `code` is Orca's error code, if any."""

    def __init__(self, *parts: str, said: Written | None = None, code: object = None):
        super().__init__(*parts, *(() if said is None else (said,)))
        self.said, self.code = said, code


class Uncalled(OrcaError):
    """Steward refused before it called Orca (no coordinator evidence, no Orca CLI), so Orca did nothing."""


class Unanswered(OrcaError):
    """Orca gave no answer steward can read (none in time, or not JSON), so what the call did is unknown."""


class ContractError(Unanswered):
    """Orca answered in a shape steward does not read; the message names the field."""


class Unbound(Unanswered):
    """`run-create` gave no answer steward can read, and nor did `run-current` after it: Orca may have bound a
    Run to the caller's terminal that steward cannot name (`ensure_run`)."""


class Ended(Exception):
    """A call's `until` held, so it was ended before Orca answered."""


class StartFailed(OrcaError):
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


def cli(environ: Mapping[str, str]) -> str | None:
    """The path of the Orca CLI `_name` chooses, or None when it is not there."""
    return shutil.which(_name(environ), path=environ.get("PATH"))


def _name(environ: Mapping[str, str]) -> str:
    """The Orca CLI's command: `$ORCA_CLI_COMMAND`, else `orca-ide`, or on macOS, where it is named `orca`,
    the app's own by its path (#610). Never a bare `orca`, which may be another program (on Linux, the GNOME
    screen reader)."""
    named = "orca-ide"
    if sys.platform == "darwin":
        named = os.path.join(environ.get("ORCA_CLI_BIN_DIR") or APP_BIN, "orca")
    return environ.get("ORCA_CLI_COMMAND") or named


# The variable each multiplexer sets in every session it serves.
MULTIPLEXERS = {"TMUX": "tmux", "STY": "screen", "ZELLIJ": "zellij"}


def in_terminal(environ: Mapping[str, str], at: Path | None) -> tuple[bool, tuple[str, ...]]:
    """Whether this process runs in a live Orca terminal at `at` (the project root, or a lane's recorded
    worktree), and why (a refusal's parts, what `ORCA_*` say `Written`). Everything an Orca terminal starts
    inherits its `ORCA_*` variables, a multiplexer's server too, which hands them to every later session; so
    they count only outside a multiplexer and when `ORCA_WORKTREE_ID` (`<repo id>::<path>`, which Orca sets in
    each terminal) names `at`."""
    handle = environ.get("ORCA_TERMINAL_HANDLE")
    if not (handle and environ.get("ORCA_PANE_KEY")):
        return False, ("ORCA_TERMINAL_HANDLE and ORCA_PANE_KEY are not set",)
    path = environ.get("ORCA_WORKTREE_ID", "").partition("::")[2]
    named = (Written(handle), " at ", Written(path) if path else "no worktree")
    for variable, multiplexer in MULTIPLEXERS.items():
        if environ.get(variable):
            return False, (f"ORCA_* inherited through {multiplexer} (${variable} is set); they name ", *named)
    if at is None:
        return False, ("no project or lane worktree to compare ORCA_* with; they name ", *named)
    if not path or not events.same(path, at):
        return False, (f"ORCA_* are not for {at}; they name ", *named)
    return True, named


def coordinator(environ: Mapping[str, str], pull: bool = False) -> tuple[Path | None, tuple[str, ...]]:
    """The project root this process is the coordinator of, and why, or None and why not: the positive
    evidence steward needs before it registers, creates, changes or removes anything in the owner's Orca,
    which a lane reaches too (#124). It is the coordinator's Orca terminal at its root as steward defines it
    elsewhere: `ORCA_WORKTREE_ID` names a project root, a project.toml in a repository of its own (the `.git`
    of a worktree, a lane's or one Orca made of the root's repository, is a file), `in_terminal` holds there,
    and the role rule (`environment.role`) says coordinator: no variable names a lane, and the physical cwd
    is at or below the root, outside its `local/`. A new session on a multiplexer server that the
    coordinator's terminal started gets the server's environment, not its client's, so a lane's session
    there carries no lane variable and the coordinator's ORCA_*: nothing tells it from the coordinator's.
    Only a `pull`, the coordinator's read of its own Run (its mailbox, its id, its workers), which changes
    nothing in Orca but that Run's read state, drops the multiplexer clause, so a tmux started in its
    terminal still pulls and watches its lanes (#81)."""
    path = environ.get("ORCA_WORKTREE_ID", "").partition("::")[2]
    if not path:
        return None, ("ORCA_WORKTREE_ID is not set",)
    root = Path(events.real(path))
    if not ((root / "project.toml").is_file() and (root / ".git").is_dir()):
        return None, ("ORCA_WORKTREE_ID names ", Written(str(root)), ", which is no project root")
    served = {name: value for name, value in environ.items() if not (pull and name in MULTIPLEXERS)}
    terminal, why = in_terminal(served, root)
    if not terminal:
        return None, why
    try:
        cwd = Path.cwd()
    except FileNotFoundError:
        return None, ("the cwd no longer exists",)
    role, _, reason = environment.role(environ, cwd, root, lanes.records(root))
    if role != "coordinator":
        return None, (f"the role here is {role} (", *reason, ")")
    return root, why


def _run(
    command: str,
    args: list[str],
    environ: Mapping[str, str],
    timeout: float,
    until: Callable[[], bool] | None = None,
    every: float = 0.0,
) -> tuple[int, str, str]:
    """Run the CLI in a process group of its own (`process.group`), which a timeout kills whole, and so
    does `until`, asked every `every` seconds, once it holds (Ended). Uncalled when it started no child, and
    OrcaError when reading the child failed, the system's words behind their marker; what `until` raises,
    a check of steward's own, passes as it is, for its caller to say."""
    with contextlib.ExitStack() as stack:
        try:
            child = stack.enter_context(
                process.group(
                    [command, *args],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    env=dict(environ),
                    encoding="utf-8",  # Orca's JSON, under any locale
                    errors="replace",  # and any byte not UTF-8 a replacement, so the answer never raises
                )
            )
        except (OSError, ValueError) as error:  # Popen's: a CLI with no shebang (ENOEXEC) or one naming no
            # interpreter (ENOENT), a fork that failed, a NUL in an id from Orca or a file (ValueError)
            unstarted = Marked(("the Orca CLI did not start",))
            raise Uncalled(*unstarted.marked("The system said", Written(str(error)))) from None
        deadline = time.monotonic() + timeout
        while True:
            left = deadline - time.monotonic()
            try:  # a retried `communicate` loses no output
                out, err = child.communicate(timeout=min(every, left) if until else left)
                break
            except subprocess.TimeoutExpired:
                if until is None or left <= every:
                    raise
                if until():
                    raise Ended from None
            except (OSError, ValueError) as error:  # once the child ran
                unread = Marked(("steward could not read its answer",))
                raise Unanswered(*unread.marked("The system said", Written(str(error)))) from None
    return child.returncode, out, err


def probe(environ: Mapping[str, str]) -> dict | None:
    """The result of a read-only `worker-list`, or None when Orca does not answer within the timeout."""
    out = _printed(environ, "orchestration", "worker-list", "--limit", "1", "--full", "--json")
    try:
        return None if out is None else _result("worker-list", 0, out, "")
    except OrcaError:
        return None


def version(environ: Mapping[str, str]) -> str | None:
    """The installed Orca's version as `--version` prints it, or None when it prints none. Orca-ide 1.4.305
    reads it from its own package.json and asks no Orca, so it answers whether or not Orca runs."""
    return (_printed(environ, "--version") or "").strip() or None


def running(environ: Mapping[str, str]) -> tuple[int, str] | None:
    """The process and version of the Orca app that runs, as `status --json` names them (`app.pid`,
    `runtime.appVersion`; recorded: `status.json`), or None while no app answers with both."""
    try:
        shown = _result("status", 0, _printed(environ, "status", "--json") or "", "")
        pid = _get(shown, "app.pid", int, "status", optional=True)
        version = _get(shown, "runtime.appVersion", str, "status", optional=True)
    except OrcaError:
        return None
    return (pid, version) if pid and version else None


def _printed(environ: Mapping[str, str], *args: str) -> str | None:
    """What a read-only call prints when it exits 0 within the timeout, else None: no CLI, one that did not
    start, failed or hung. `STEWARD_ORCA_TIMEOUT` (seconds) shortens the timeout for tests."""
    command = cli(environ)
    if command is None:
        return None
    timeout = float(environ.get("STEWARD_ORCA_TIMEOUT") or REACH_TIMEOUT)
    try:
        code, out, _ = _run(command, list(args), environ, timeout)
    except (OSError, subprocess.TimeoutExpired, OrcaError):
        return None
    return out if code == 0 else None


def call(
    environ: Mapping[str, str],
    *args: str,
    timeout: float = CALL_TIMEOUT,
    until: Callable[[], bool] | None = None,
    every: float = 0.0,
    own: bool = False,
    pull: bool = False,
) -> dict:
    """Run one Orca command with `--json` and return its `result`; OrcaError when it failed, Ended when
    `until` (see `_run`) ended it. A command that is not `own`, a lane's own message or mailbox read, is the
    coordinator's and may register, create, change or remove something in the owner's Orca, which a lane
    reaches too: it runs only with the evidence that this is the coordinator (`coordinator`, which a `pull`
    of the coordinator's own Run reads without its multiplexer clause), and never without it (#124). That
    evidence is read out of files, so steward's own error there (`log.ERRORS`, out of files, say) is Uncalled
    too: every caller's handler of an Orca call catches all a call can fail with (#582). An `own` call Orca
    answers it cannot take now (UNAVAILABLE) is made again, for GAP at most."""
    command = cli(environ)
    verb = " ".join(arg for arg in args[:2] if not arg.startswith("-"))
    if not own:
        try:
            root, why = coordinator(environ, pull)
        except log.ERRORS as error:
            unread = Marked((f"{verb}: refused: steward could not read whether this is the coordinator",))
            raise Uncalled(*unread.marked("Why", *parts(error))) from None
        if root is None:
            refused = Marked((f"{verb}: refused: this is no coordinator's Orca terminal at its root",))
            raise Uncalled(*refused.marked("Why", *why))  # what ORCA_* say, behind a marker (#356)
    if command is None:
        raise Uncalled(*Marked(("the Orca CLI was not found",)).marked("Its name", Written(_name(environ))))
    full = ["--full"] if args[0] == "orchestration" else []  # Orca's whole record, not its compact view
    deadline = time.monotonic() + GAP
    while True:
        try:
            code, out, err = _run(command, [*args, *full, "--json"], environ, timeout, until, every)
        except OrcaError as error:  # it started no child, or steward could not read it
            raise type(error)(f"{verb}: ", *error.args) from None
        except subprocess.TimeoutExpired:
            raise Unanswered(f"{verb} did not answer within {timeout:g} s") from None
        try:
            return _result(verb, code, out, err)
        except OrcaError as error:
            if not own or error.code != UNAVAILABLE or time.monotonic() >= deadline:
                raise
        time.sleep(RETRY)


def _result(verb: str, code: int, out: str, err: str) -> dict:
    try:
        document = json.loads(out)  # not `events.parsed`, whose None is also the answer `null`
    except (ValueError, RecursionError):  # not JSON, or nested deeper than the decoder reads
        said = _said(out, err)
        raise Unanswered(f"{verb} exited {code}" + (": " if said else " with no output"), said=said) from None
    if not isinstance(document, dict):
        said = _said(out, err)
        raise ContractError(f"{verb}: the output is not a JSON object" + (": " if said else ""), said=said)
    if document.get("ok") is not True:
        error = document.get("error") if isinstance(document.get("error"), dict) else {}
        code, message = (word if isinstance(word := error.get(k), str) else "" for k in ("code", "message"))
        if not (code or message):  # Orca named no error: an answer steward does not read
            raise ContractError(f"{verb}: the output is neither ok nor an error")
        unnamed = "" if message else "Orca gave no error message: "
        said = Written(": ".join(word for word in (code, message) if word))
        raise OrcaError(f"{verb}: {unnamed}", said=said, code=error.get("code"))
    result = document.get("result")
    if not isinstance(result, dict):
        raise ContractError(f"{verb}: result is missing or not an object")
    return result


def _said(out: str, err: str) -> Written | None:
    """What Orca said, for a refusal: its stderr, or its stdout when that is blank, cut to its tail, which
    starts after any token shape the whole lacks (`log.trimmed`, #276), or withheld whole when it holds a
    secret (#185); None when it said nothing."""
    said = err.strip() or out.strip()
    said = said if log.unrecordable(said) else log.trimmed(said[-500:], True, False)  # never a secret's tail
    return Written(said) if said else None


def _get(value: object, path: str, kind: type | tuple, verb: str, optional: bool = False):
    """`value` at the dotted `path` (from `result`), checked to be `kind`; ContractError names the field."""
    for part in path.split("."):
        value = value.get(part) if isinstance(value, dict) else None
    if value is None and optional:
        return None
    if not isinstance(value, kind) or (isinstance(value, bool) and kind is not bool):
        names = " or ".join(k.__name__ for k in (kind if isinstance(kind, tuple) else (kind,)))
        raise ContractError(f"{verb}: result.{path} is missing or not a {names}")
    return value


# Readers: the fields of real output that steward reads.


class Worker(NamedTuple):
    dispatch: str
    task: str
    status: str  # the Dispatch's status: `dispatched` while the worker owns its task


class Message(NamedTuple):
    id: str
    type: str  # worker_done, question, heartbeat, escalation, status, …
    subject: str
    body: str
    thread: str | None  # a reply's thread is the question it answers
    payload: dict  # a lane message's carries `taskId` and `dispatchId`


def read_workers(result: dict, verb: str = "worker-list") -> list[Worker]:
    rows = _get(result, "workers", list, verb)
    return [
        Worker(
            _get(row, "dispatchId", str, f"{verb}: workers[{index}]"),
            _get(row, "taskId", str, f"{verb}: workers[{index}]"),
            _get(row, "dispatchStatus", str, f"{verb}: workers[{index}]"),
        )
        for index, row in enumerate(rows)
    ]


def read_messages(result: dict, verb: str = "check") -> list[Message]:
    messages = []
    for index, row in enumerate(_get(result, "messages", list, verb)):
        where = f"{verb}: messages[{index}]"
        payload = _get(row, "payload", (str, dict), where, optional=True) or {}
        if isinstance(payload, str):
            payload = events.parsed(payload)
        messages.append(
            Message(
                _get(row, "id", str, where),
                _get(row, "type", str, where),
                _get(row, "subject", str, where),
                _get(row, "body", str, where),
                _get(row, "thread_id", str, where, optional=True),
                payload if isinstance(payload, dict) else {},
            )
        )
    return messages


def _alone(root: Path, cause: str) -> contextlib.AbstractContextManager[bool]:
    """Hold the project's lock on what steward creates in Orca, so no other steward process checks between a
    check and the create it decides. In orca-ide 1.4.223 neither create refuses a duplicate: two `repo add`s
    of one path that overlap both add it, and every `run-create` makes a new Run and rebinds the coordinator
    to it. Both are the project's own (its root and clones, its coordinator's Run), so the lock is too. The
    system's refusal of it gives steward's `cause` first (`watch.locked`)."""
    from steward import watch  # which imports this module

    local = events.local_dir(root)
    return watch.locked(
        local / "orca.lock", top=local, cause=f"steward cannot take its Orca lock, so {cause}"
    )


# Repos.


def ensure_repo(
    environ: Mapping[str, str], root: Path, path: Path, *, show: bool = False, slug: str | None = None
) -> str:
    """Register the git repository at `path`, the project root or one of its clones, as an Orca repo unless
    Orca has it already. Orca names a repo by its folder alone (`app`), so a clone it still names so, as it
    names one it adds and as it kept steward's earlier ones, is named `<project>/<repo>` (`freightcheck/app`),
    the project by its root's name; a name the owner gave it is kept (#443). Orca hides a repo's worktrees it
    did not make, so a clone this call adds is set to show them, and the lane worktrees steward makes under
    the root appear under it; a clone Orca had keeps the owner's setting unless `show`, which only `steward
    init`, the owner's setup step, passes. The root shares its heading with the project's other machines by
    `slug` (`_share_heading`). Returns `added`; for a clone Orca had, `shown` when this call set
    it to show, `hidden` while it hides; else `ok`. Only `path` is ever added or set, so no other Orca repo
    or project changes."""
    with _alone(root, f"it cannot check {path} in Orca"):
        row, held = _held(environ, path)
        added = row is None
        verb = "repo add" if added else "repo list"
        if added:
            row = _get(call(environ, "repo", "add", "--path", held), "repo", dict, verb)
        if events.same(path, root):
            if slug:
                _share_heading(environ, row, slug)
            return "added" if added else "ok"
        if row.get("externalWorktreeVisibility") == "show":
            outcome = "added" if added else "ok"
        elif not (added or show):
            outcome = "hidden"
        else:
            call(environ, "repo", "set", "--repo", f"path:{held}", "--external-worktree-visibility", "show")
            outcome = "added" if added else "shown"
        if row.get("displayName") == Path(held).name:
            # Orca's CLI names a repo only through its project setup, whose id is the repo's and which writes
            # the name onto it (orca-ide 1.4.245). The name is a nicety: a refusal leaves Orca's, and the
            # next check tries again.
            with contextlib.suppress(OrcaError):
                setup, name = _get(row, "id", str, verb), f"{root.name}/{path.name}"
                call(environ, "project", "setup-update", "--setup", setup, "--display-name", name)
    return outcome


def _share_heading(environ: Mapping[str, str], root: dict, slug: str) -> None:
    """Give the project root, Orca's row `root`, a GitHub icon whose label names the coordinators of the repo
    `slug`, so that Orca's sidebar shows the roots of every machine under one heading: orca-ide 1.4.305 takes
    a project's id from that label before it makes a random one for a repo without a remote (#592). Orca asks
    GitHub nothing about the name, and the picture is the one Orca gives the clones. An identity or icon of
    the owner's stays, as does one the owner reset (null). A second root of one name on a host, compared as
    Orca does without case, is left apart, as Orca splits that host's heading for two and opens New Workspace
    in the first. It is a nicety: what Orca refuses, or no longer has, leaves its heading as it was, unsaid,
    and the next check tries again."""
    name = slug[: 80 - len(COORDINATOR)] + COORDINATOR  # Orca keeps 80 characters of it
    held = root.get("repoIcon", {"label": COORDINATOR})  # none yet: as one of steward's to renew
    label = (held or {}).get("label") or ""
    identity = root.get("upstream") or root.get("gitRemoteIdentity")
    if identity or label.lower() == name.lower() or not label.endswith(COORDINATOR):
        return
    with contextlib.suppress(OrcaError, OSError, LookupError, TypeError, ValueError):
        rows = _get(call(environ, "repo", "list"), "repos", list, "repo list")
        labels = [str((row.get("repoIcon") or {}).get("label")).lower() for row in rows]
        if name.lower() not in labels:
            picture = f"https://github.com/{slug.partition('/')[0]}.png?size=64"
            icon = {"type": "image", "source": "github", "src": picture, "label": name}
            _request(environ, "repo.update", {"repo": f"id:{root['id']}", "updates": {"repoIcon": icon}})


def _request(environ: Mapping[str, str], method: str, params: dict) -> None:
    """Send Orca a request its CLI has no command for, as that CLI sends its own (orca-ide 1.4.305's source):
    one line of JSON, with the token of `orca-runtime.json` in Orca's data directory, to the socket that file
    names. It returns once Orca begins to answer, and the answer is not read. The token goes to no socket in
    a directory another user may write to, as Orca's may be in /tmp."""
    config = Path(environ.get("XDG_CONFIG_HOME") or Path(environ["HOME"], ".config"))
    if sys.platform == "darwin":
        config = Path(environ["HOME"], "Library", "Application Support")
    data = Path(environ.get("ORCA_USER_DATA_PATH") or config / "orca")
    runtime = events.parsed(events.contents(data / "orca-runtime.json"))
    endpoint = {way["kind"]: way for way in runtime["transports"]}["unix"]["endpoint"]
    directory = os.stat(os.path.dirname(endpoint))
    if directory.st_uid != os.getuid() or directory.st_mode & 0o022:
        return
    request = {"id": "steward", "authToken": runtime["authToken"], "method": method, "params": params}
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(REACH_TIMEOUT)
        connection.connect(endpoint)
        connection.sendall(json.dumps(request).encode() + b"\n")
        connection.recv(1)


def repos_under(environ: Mapping[str, str], top: Path) -> list[str]:
    """The paths of Orca's repos at `top` or below it, by their text, as a root that moved away is no longer
    there to compare by identity."""
    verb = "repo list"
    rows = _get(call(environ, "repo", "list"), "repos", list, verb)
    paths = [_get(row, "path", str, f"{verb}: repos[{index}]") for index, row in enumerate(rows)]
    return [path for path in paths if Path(path).is_relative_to(top)]


def _held(environ: Mapping[str, str], path: Path) -> tuple[dict | None, str]:
    """Orca's row of the repo at `path`, by identity (`events.same`), and the text that selects it: the row's
    path, which an owner may have added in another case, else `path`'s. Orca's `path:` selector of a repo
    compares text, NFC-normalized, case and all, on Linux and macOS (orca-ide 1.4.245), so the selector of a
    repo steward sends (`repo set`) names it by this one text (#228)."""
    verb = "repo list"
    for index, row in enumerate(_get(call(environ, "repo", "list"), "repos", list, verb)):
        if events.same(held := _get(row, "path", str, f"{verb}: repos[{index}]"), path):
            return row, held
    return None, str(path)


# Worktrees: steward makes each with git under the root, and Orca discovers it.


def await_worktree(environ: Mapping[str, str], path: Path) -> None:
    """Wait until Orca has discovered the worktree at `path`, which `worker-start` refuses until then: Orca
    rescans a repo's worktrees once its scan is SCAN_TTL old (orca-ide 1.4.223)."""
    deadline = time.monotonic() + SCAN_TTL + REACH_TIMEOUT
    while True:
        try:
            call(environ, "worktree", "show", "--worktree", f"path:{path}")
            return
        except OrcaError as error:
            if error.code != NOT_FOUND or time.monotonic() > deadline:
                raise
        time.sleep(1.0)


def label_worktree(environ: Mapping[str, str], record: dict) -> None:
    """Have Orca's sidebar say what the new lane of the launch `record` works on (#612). Orca-ide 1.4.305
    shows a worktree on a branch, until somebody names it, by its linked issue's title, else by the title of
    its branch's PR, which Orca finds itself: so a new branch is linked to its issue and gets no name, and a
    PR's branch gets nothing. One without a branch, a gate's, it shows by name alone. It is a nicety: what
    Orca refuses, or does not answer in time, leaves the worktree as it was, unsaid."""
    if record["branch"] is None:
        label = ["--pr", str(record["pr"]), "--display-name", f"{record['kind']} PR #{record['pr']}"]
    elif record["pr"] is None and record["issue"] is not None:
        label = ["--issue", str(record["issue"])]
    else:
        return
    with contextlib.suppress(OrcaError):
        worktree = f"path:{record['worktree']}"
        call(environ, "worktree", "set", "--worktree", worktree, *label, timeout=REACH_TIMEOUT)


def remove_worktree(environ: Mapping[str, str], path: Path) -> None:
    """Remove the worktree from Orca and git; OrcaError with code NOT_FOUND when Orca has no record of it.
    orca-ide 1.4.269 on waits for the removal, and for a retry of one that failed, and answers once it is
    done, so steward never races it (#118); it answers a removal git refused, which it ended, as an error
    (`REFUSED`). An answer that Orca still removes the tree (`removing`), as one before 1.4.269 answers at
    once, is one steward does not read: what is left deleted meanwhile could make Orca prune the repo.
    Orca-ide 1.4.305 keeps the tree when git lists a checkout at its path once its removal ran, or it could
    not ask git (`replacementCheckoutAtPath`, exit 1, its source): OrcaError, so steward deletes none of
    it."""
    result = call(environ, "worktree", "rm", "--worktree", f"path:{path}", "--force")
    if _get(result, "removing", bool, "worktree rm", optional=True):
        raise ContractError("worktree rm: Orca still removes it in the background (result.removing)")
    if _get(result, "replacementCheckoutAtPath", bool, "worktree rm", optional=True):
        unconfirmed = _get(result, "replacementCheckoutUnconfirmed", bool, "worktree rm", optional=True)
        kept = "it could not check with git" if unconfirmed else "git lists a checkout at its path"
        raise OrcaError(f"worktree rm: Orca kept the worktree, as {kept}")


# The coordinator's Run, which `task-create` needs bound (`run_required` otherwise).


def current_run(environ: Mapping[str, str], pull: bool = False) -> str | None:
    """The id of the Run bound to the caller's coordinator terminal (`run-current`), or None when none is.
    Only a `pull` (see `call`) reads it from a multiplexer session: `lane start` binds a Run from it."""
    result = call(environ, "orchestration", "run-current", pull=pull)
    if "run" not in result:  # read as unbound, it would make ensure_run create a Run at every start
        raise ContractError("run-current: result.run is missing")
    run = _get(result, "run", dict, "run-current", optional=True)
    return None if run is None else _get(run, "id", str, "run-current: run")


def ensure_run(environ: Mapping[str, str], root: Path, objective: str) -> tuple[str, bool]:
    """The id of the Run bound to the caller's coordinator terminal of the project at `root`, which it
    creates and binds unless one is: `run-create` always makes a new Run and rebinds to it, which would
    leave every running lane's messages in the old one. And whether it bound that Run: a `run-create` that
    gave no answer steward reads may have bound one all the same, so the Run bound once it failed is the one
    it bound (#582); Unbound when steward cannot read that either."""
    with _alone(root, "it cannot check the coordinator's Run in Orca"):
        if (run := current_run(environ)) is not None:
            return run, False
        try:
            result = call(environ, "orchestration", "run-create", "--objective", objective)
            return _get(result, "run.id", str, "run-create"), True
        except Unanswered as error:
            try:
                run = current_run(environ)
            except OrcaError:
                raise Unbound(*error.args[: -1 if error.said else None], said=error.said) from None
            if run is None:
                raise
            return run, True


def fresh_run(environ: Mapping[str, str], root: Path, objective: str, kept: str | None) -> str:
    """The id of the coordinator's Run on a machine that takes the project over (`steward resume`): `kept`,
    the one this host started for its lease, while the caller's coordinator terminal is still bound to it;
    else a new one, which `run-create` makes and binds that terminal to. Never one of another machine's,
    which `run-create` cannot rebind."""
    with _alone(root, "it cannot check the coordinator's Run in Orca"):
        if kept is not None and current_run(environ) == kept:
            return kept
        result = call(environ, "orchestration", "run-create", "--objective", objective)
    return _get(result, "run.id", str, "run-create")


# Tasks and workers (the coordinator's side).


class Dispatched(NamedTuple):
    run: str
    task: str
    dispatch: str
    terminal: str | None  # the worker's agent terminal, the `--from` of the lane's messages


def create_task(environ: Mapping[str, str], spec: str, title: str) -> tuple[str, str]:
    """The new task's id, and the Run it is in: the caller's."""
    result = call(environ, "orchestration", "task-create", "--spec", spec, "--task-title", title)
    return _get(result, "task.id", str, "task-create"), _get(result, "task.run_id", str, "task-create")


def fail_task(environ: Mapping[str, str], task: str) -> None:
    call(environ, "orchestration", "task-update", "--id", task, "--status", "failed", "--result", "cancelled")


def create_terminal(environ: Mapping[str, str], worktree: Path, title: str, command: str) -> str:
    """The handle of a new terminal at the worktree, which runs `command` typed into its login shell. Its
    answer follows orca-ide 1.4.256's source (`terminal.create`), not a recording, since recording it would
    open a terminal in the owner's Orca: `{"terminal": {"handle": …, …}}`."""
    result = call(
        environ,
        "terminal",
        "create",
        "--worktree",
        f"path:{worktree}",
        "--title",
        title,
        "--command",
        command,
    )
    return _get(result, "terminal.handle", str, "terminal create")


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
    result = call(environ, *args)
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
        state = _get(result, "state", str, verb)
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
        _get(result, "effects", list, verb)
        return Dispatched(
            _get(result, "runId", str, verb),
            _get(result, "taskId", str, verb),
            _get(result, "dispatchId", str, verb),
            terminal,
        )
    except ContractError as error:
        if dispatch is None:
            raise  # a worker may run, and nothing names it
        raise StartFailed(*error.args, dispatch=dispatch, terminal=terminal) from None


def workers(environ: Mapping[str, str], run: str) -> list[Worker]:
    found, cursor = [], None
    while True:
        args = ["orchestration", "worker-list", "--run", run, "--limit", "100"]
        result = call(environ, *args, *(["--cursor", cursor] if cursor else []), pull=True)  # a read only
        found += read_workers(result)
        cursor = _get(result, "page.nextCursor", str, "worker-list", optional=True)
        if not cursor:
            return found


def stop_worker(environ: Mapping[str, str], dispatch: str) -> str:
    """Fence the Dispatch and stop its worker; a settled one is left as it is. Returns the state Orca
    answers, `already <state>` for one it found settled. Orca-ide 1.4.305 answers `stopped` for a start
    still waiting for its agent, whose brief it then never types, as it tells that wait and the stop apart
    in one step; one whose brief it typed, on a terminal steward opened, it answers `stop_unknown`, or
    refuses (`dispatch_inactive`) while it types it, and refuses a second stop of a `stop_unknown` one alike
    (its source)."""
    result = call(environ, "orchestration", "worker-stop", "--dispatch", dispatch)
    state = _get(result, "state", str, "worker-stop")
    return f"already {state}" if _get(result, "alreadySettled", bool, "worker-stop", optional=True) else state


def release_worker(environ: Mapping[str, str], dispatch: str) -> str:
    """Close a settled worker's agent terminal, after Orca archived its output; returns the release state
    (`released`, `already_released`, or `retained` and `release_pending` when the terminal stays)."""
    result = call(environ, "orchestration", "worker-release", "--dispatch", dispatch)
    return _get(result, "state", str, "worker-release")


def _running_terminal(environ: Mapping[str, str], terminal: str) -> dict | None:
    """What `terminal show` answers for the terminal, or None once it no longer runs: Orca answers a handle it
    forgot `terminal_handle_stale` (recorded: `terminal-show-stale.json`), and still shows one the operator
    closed, with its `exitCause` (`terminal-show-exited.json`); a live one may be `orphaned` too, as
    orca-ide 1.4.256 showed a live worker's terminal. Any other failure is OrcaError, as it tells nothing."""
    try:
        shown = call(environ, "terminal", "show", "--terminal", terminal)
    except OrcaError as error:
        if error.code == STALE:
            return None
        raise
    if _get(shown, "terminal.exitCause", dict, "terminal show", optional=True) is not None:
        return None
    return shown


def terminal_worktree(environ: Mapping[str, str], terminal: str) -> str | None:
    """The worktree path the terminal runs at (blank when Orca names none), or None once it no longer runs
    (`_running_terminal`)."""
    if (shown := _running_terminal(environ, terminal)) is None:
        return None
    return _get(shown, "terminal.worktreePath", str, "terminal show", optional=True) or ""


def terminal_agent(environ: Mapping[str, str], terminal: str) -> str | None:
    """The agent Orca names the terminal's (`agentIdentity`), blank when it names none, or None once the
    terminal no longer runs (`_running_terminal`). Orca-ide 1.4.256 names an interactive Codex `codex` at
    its prompt and none while its trust dialog shows (C1, #512)."""
    if (shown := _running_terminal(environ, terminal)) is None:
        return None
    return _get(shown, "terminal.agentIdentity", str, "terminal show", optional=True) or ""


def terminals(environ: Mapping[str, str]) -> set[str]:
    """The handle of every terminal Orca lists live (`terminal list`, read as Orca's CLI prints it: no answer
    of it is recorded), in one call, however many lanes are on record. ContractError when it lists only some
    of them (`truncated`)."""
    listed = call(environ, "terminal", "list", "--limit", str(LISTED))
    if _get(listed, "truncated", bool, "terminal list"):
        raise ContractError(f"terminal list: Orca lists more than {LISTED} terminals, so not each one")
    return {
        _get(each, "handle", str, "terminal list")
        for each in _get(listed, "terminals", list, "terminal list")
    }


def terminal_prompt(
    environ: Mapping[str, str], terminal: str
) -> tuple[int | float | None, Written] | bool | None:
    """While Orca shows the terminal's agent waiting on an input prompt (`agentWait`, which Orca reads from
    the screen, the terminal's title or the agent's hook): when that wait began, as Orca stamps it (`since`;
    none for a wait read from the title, or from the screen before Orca stamps it), and the terminal's last
    lines as Orca shows them (`preview`: its last six lines with text, at most 300 characters). False when
    Orca finds no wait (`agentWait` null, `terminal-show.json`); None when it cannot tell: it leaves
    `agentWait` out, or the terminal no longer runs (`_running_terminal`)."""
    shown = _running_terminal(environ, terminal)
    if shown is None or "agentWait" not in _get(shown, "terminal", dict, "terminal show"):
        return None
    if _get(shown, "terminal.agentWait", dict, "terminal show", optional=True) is None:
        return False
    since = _get(shown, "terminal.agentWait.since", (int, float), "terminal show", optional=True)
    return since, Written(_get(shown, "terminal.preview", str, "terminal show"))


def unsent_brief(environ: Mapping[str, str], terminal: str) -> Written | None:
    """The brief Orca typed into the terminal's agent and left unsubmitted in its prompt, as Orca reads the
    prompt from the rendered screen (`draft` of `terminal read --screen`, composer text and never output,
    orca-ide 1.4.305's source): that draft when it starts with Orca's LEAD, its wrapped rows joined; else
    None, as for other text there, an empty prompt or a terminal Orca forgot (STALE)."""
    try:
        shown = call(environ, "terminal", "read", "--terminal", terminal, "--screen")
    except OrcaError as error:
        if error.code == STALE:
            return None
        raise
    draft = _get(shown, "terminal.draft", str, "terminal read", optional=True) or ""
    return Written(draft) if " ".join(draft.split()).startswith(LEAD) else None


def press_enter(environ: Mapping[str, str], terminal: str, text: str = "") -> None:
    """Type `text` into the terminal and press Enter: `terminal send --enter` with no text writes a carriage
    return alone (orca-ide 1.4.305's source), which submits what its agent's prompt holds (`unsent_brief`).
    OrcaError when Orca does not accept it (`send.accepted` false)."""
    typed = ["--text", text] if text else []
    sent = call(environ, "terminal", "send", "--terminal", terminal, *typed, "--enter")
    if not _get(sent, "send.accepted", bool, "terminal send"):
        raise OrcaError("terminal send: Orca did not accept the input")


def close_terminal(environ: Mapping[str, str], terminal: str) -> None:
    """Ask Orca to close that one terminal and stop its process. Orca fails a close whose process it cannot
    confirm stopped (`terminal_stop_live`, `terminal_stop_unverifiable`), but also answers ok on `ptyKilled:
    false` with no `ptyStopVerdict`, while the process may still run: a caller confirms with
    `terminal_worktree`."""
    call(environ, "terminal", "close", "--terminal", terminal)


# Messages.


def send(
    environ: Mapping[str, str],
    kind: str,
    *,
    subject: str,
    body: str,
    task: str,
    dispatch: str,
    sender: str | None,
    outcome: str | None = None,
    phase: str | None = None,
) -> str:
    """A lane's `worker_done`, `heartbeat` or `escalation` to its Run, with both its task and dispatch id."""
    args = ["orchestration", "send", "--type", kind, "--subject", subject, "--body", body]
    args += ["--task-id", task, "--dispatch-id", dispatch, *(["--from", sender] if sender else [])]
    args += [*(["--outcome", outcome] if outcome else []), *(["--phase", phase] if phase else [])]
    return _get(call(environ, *args, own=True), "message.id", str, "send")


def message(environ: Mapping[str, str], *, run: str, dispatch: str, subject: str, body: str) -> str:
    """The coordinator's message to one dispatched lane, as `merge_ready`, so it never starts a worker (#477):
    orca-ide 1.4.256 continues a settled dispatch with a new worker for a `status`, `dispatch` or `handoff`
    message, sent to it or left unread when its worker reported, and refuses one of any other type to it
    (`dispatch_inactive`) within the send. `merge_ready` is the one other type Orca gives no meaning: the
    lifecycle types report a worker's own state, and a `question` awaits a reply."""
    args = ["orchestration", "send", "--to", f"dispatch:{dispatch}", "--run", run, "--type", "merge_ready"]
    return _get(call(environ, *args, "--subject", subject, "--body", body), "message.id", str, "send")


def wake(environ: Mapping[str, str], *, run: str, line: str, entry: str) -> str:
    """The coordinator's message to its own Run, which Orca nudges an idle agent there for, as for a lane's
    (C5, #519): a `status`, which orca-ide 1.4.256 nudges for as for `merge_ready`, never a `heartbeat`,
    which no take returns. Its payload names the inbox entry (`entry`) that carries `line`, so a pull logs
    it as nothing more (`OrcaBackend._log`)."""
    args = ["orchestration", "send", "--to", f"run:{run}", "--type", "status", "--subject", line]
    args += ["--body", "a watcher line: `steward inbox drain` prints it"]
    args += ["--payload", json.dumps({"line": entry})]
    return _get(call(environ, *args), "message.id", str, "send")


class Asked(NamedTuple):
    id: str
    answer: str | None
    answer_id: str | None


def ask(
    environ: Mapping[str, str], question: str, options: list[str], sender: str | None, timeout_ms: int
) -> Asked:
    """Ask the coordinator; Orca stamps the question with the asker's task and dispatch id. Orca-ide 1.4.305
    and 1.4.310 both answer a new ask from a working worker at once, `pending`, with no answer (recorded on
    1.4.310: `ask-pending.json`), without waiting for `timeout_ms`; only a resume waits, and times out."""
    args = ["orchestration", "ask", "--question", question, "--timeout-ms", str(timeout_ms)]
    args += [*(["--options", ",".join(options)] if options else []), *(["--from", sender] if sender else [])]
    return _asked(call(environ, *args, timeout=timeout_ms / 1000 + ASK_MARGIN, own=True), "ask")


def resume(environ: Mapping[str, str], ask_id: str, sender: str | None, timeout_ms: int) -> Asked:
    """Wait up to `timeout_ms` for the answer to an earlier ask, which never asks again: its answer, else
    none, at once on Orca's unread notice on it, which orca-ide 1.4.305 and 1.4.310 answer with no answer,
    the notice's text in `notice`, and mark read, or once the wait runs out. Orca-ide 1.4.305 refuses a
    question it closed unanswered (INACTIVE) and an asker that no longer holds its Dispatch (FENCED; its
    source)."""
    args = ["orchestration", "ask", "--resume", ask_id, "--timeout-ms", str(timeout_ms)]
    args += ["--from", sender] if sender else []
    return _asked(call(environ, *args, timeout=timeout_ms / 1000 + ASK_MARGIN, own=True), "ask")


def _asked(result: dict, verb: str) -> Asked:
    return Asked(
        _get(result, "messageId", str, verb),
        _get(result, "answer", str, verb, optional=True),
        _get(result, "answerMessageId", str, verb, optional=True),
    )


def reply(environ: Mapping[str, str], *, run: str, ask_id: str, body: str) -> str:
    """Answer an ask; OrcaError when Orca already holds an answer (one sent with `orca-ide` directly, or from
    another machine), which the lane gets instead of this one: orca-ide 1.4.305 answers the same text again
    as a duplicate, and refuses another (`answer_conflict`) or one to a question it closed (INACTIVE)."""
    result = call(environ, "orchestration", "reply", "--id", ask_id, "--body", body, "--run", run)
    if _get(result, "duplicate", bool, "reply"):
        raise OrcaError("reply: the ask already has an answer, which the lane gets instead")
    return _get(result, "message.id", str, "reply")


def check(
    environ: Mapping[str, str],
    *,
    terminal: str | None = None,
    run: str | None = None,
    peek: bool = False,
    wait: float = 0.0,
    until: Callable[[], bool] | None = None,
    every: float = 0.0,
    spare: Spare | None = None,
    request: str | None = None,
) -> list[Message]:
    """The oldest unread messages of the caller's mailbox (a lane's, or the coordinator's Run's). orca-ide
    1.4.256 marks the batch it returns read as it returns it, the 50 oldest at most (`takeMailboxDelivery`),
    so a batch no one logs before that answer is lost; with `peek` it marks nothing and answers the 100
    oldest, in the same order (`getUnreadRunMailbox`), so a caller logs what a peek showed, then takes it.
    With `request`, a UUID, Orca keeps its answer under that id (30 days, 10 000 at most), and the same call
    with the same id and arguments answers that batch again, joins the call while it still waits, or answers
    none once the call was cut off or timed out; other arguments are refused (`request_mismatch`, orca-ide
    1.4.269). With `wait`, a mailbox with no unread message is waited on for up to that many seconds, or until
    `until`, asked every `every` seconds, holds (Ended); when the wait runs out, there is none. With `run`,
    the mailbox is that Run's, which Orca refuses (`consumer_fenced`) before it reads anything unless the
    caller's terminal is that Run's coordinator.

    With `spare`, the inbox watcher's, a Run wait with `until` (its long wait, not the rest of an interval)
    starts a holder halfway (`Spare.hold`), so a waiter holds the Run across the next wait's start (#30),
    and keeps the status holder from its start on (`Spare.ready`). `spare` keeps the holder past this wait's
    timeout; any other end ends it (`Spare.release`)."""
    mailbox = ["orchestration", "check", *(["--terminal", terminal] if terminal else [])]
    mailbox += ["--run", run] if run else []
    begun, answer = time.monotonic(), None

    def holding() -> bool:  # the coordinator's evidence (`call`) was read for this call, a moment ago
        if (spare.at or 0) < begun <= time.monotonic() - wait / 2:  # none of this wait's yet
            spare.hold(environ, run, wait)
        spare.ready(environ, run, wait)  # so the status holder it replaced ends within one `every`
        return until()

    try:
        if spare and until:
            spare.ready(environ, run, wait)
        asked = holding if spare and until else until
        retry = ["--retry-request", request] if request else []
        args = [*mailbox, *(["--peek"] if peek else []), *_waits(wait), *retry]
        result = call(
            environ, *args, timeout=CALL_TIMEOUT + wait, until=asked, every=every, own=run is None, pull=True
        )
        answer = read_messages(result)
    finally:
        if spare and answer != []:
            spare.release()
    return answer


def _waits(wait: float) -> list[str]:
    return ["--wait", "--timeout-ms", str(max(1, round(wait * 1000)))] if wait else []


# Seconds after which a holder's CLI surely waits on the Run: its start-up took 0.2-0.4 s on a scratch 1.4.310
STARTED = 3.0


class Spare:
    """The holders of the inbox watcher's Run, which `steward watch inbox` owns and closes as it ends, and
    which a tick whose pull started none closes (`inbox._tick`). Orca types its nudge into the coordinator's
    terminal for a Run message that lands while no waiter of its type waits on the Run, a peeking one too,
    and the message ends at once each wait of its type it finds there (orca-ide 1.4.310's `deliver` and
    `notifyMessageArrived`). So only a wait that is there at a message's arrival keeps the nudge off, and the
    holder a batch starts (`hold`) waits only once its CLI has started, 0.2-0.4 s on (#637)."""

    at: float | None = None  # when the holder it holds started
    logged = False  # whether the pull logged all of the batch whose arrival started it (`inbox._tick`)

    def __init__(self) -> None:
        self.holder = contextlib.ExitStack()
        self.statuses: list[tuple[float, subprocess.Popen, contextlib.ExitStack]] = []  # oldest first

    def hold(self, environ: Mapping[str, str], run: str, wait: float) -> None:
        """Hold `run` for up to `wait` seconds with a wait that peeks, which takes nothing, so what wakes it
        waits unread for the pull's next wait, in place of the holder it held; and keep the status holder."""
        self.release()
        if _holder(self.holder, environ, run, wait):
            self.at = time.monotonic()
        self.ready(environ, run, wait)

    def ready(self, environ: Mapping[str, str], run: str, wait: float) -> None:
        """Keep a holder on `run` that only a `status` ends, which the batch before it leaves waiting: Orca
        makes a status of the `worker_done` that Orca's brief has a lane's agent send after `lane done`'s own,
        which lands that CLI's start-up after it (#637). A new one once the one it holds ended or waited half
        its `wait`; the one it replaces waits on until the new one surely waits (STARTED)."""
        now, live = time.monotonic(), []
        for started, child, stack in self.statuses:
            if child.poll() is None:
                live.append((started, child, stack))
            else:  # a status woke it, or it timed out
                stack.close()
        if live and now - live[-1][0] >= STARTED:
            for _, _, stack in live[:-1]:
                stack.close()
            live = live[-1:]
        if not live or now - live[-1][0] >= wait / 2:
            stack = contextlib.ExitStack()
            if child := _holder(stack, environ, run, wait, "status"):
                live.append((now, child, stack))
        self.statuses = live

    def release(self) -> None:
        """End the holder (`hold`), keeping the status holder (`ready`)."""
        self.at, self.logged = None, False
        self.holder.close()

    def close(self) -> None:
        self.release()
        for _, _, stack in self.statuses:
            stack.close()
        self.statuses = []


def _holder(
    stack: contextlib.ExitStack, environ: Mapping[str, str], run: str, wait: float, *types: str
) -> subprocess.Popen | None:
    """A wait on `run` for up to `wait` seconds that peeks, which only a message of `types` ends (any, with
    none), entered into `stack`; None when it cannot start."""
    argv = [cli(environ) or _name(environ), "orchestration", "check", "--run", run, "--peek"]
    argv += [*(["--types", ",".join(types)] if types else []), *_waits(wait), "--json"]
    with contextlib.suppress(OSError, ValueError):  # Popen's: one that cannot start leaves the wait alone
        stack.enter_context(contextlib.suppress(process.Cancelled))  # a stop's: the watcher ends anyway
        quiet = {name: subprocess.DEVNULL for name in ("stdin", "stdout", "stderr")}
        return stack.enter_context(process.group(argv, env=dict(environ), **quiet))
    return None


def messages(environ: Mapping[str, str]) -> list[Message]:
    """Every message of the caller's mailbox, without marking any read."""
    return read_messages(call(environ, "orchestration", "check", "--all", own=True), "check --all")
