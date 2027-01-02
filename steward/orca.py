"""Running the Orca CLI and reading its answer (DESIGN §2): `call` runs one command and returns its result,
and `get` reads one field of it. Every Orca call lives in `orca.py`, which runs the CLI and reads its envelope
(`call`) and makes the read-only calls (`probe`, `version`, `running`), and in the four modules of Orca's
commands: `orcarepos` (repos and their worktrees), `orcaworkers` (the coordinator's Run, its tasks and their
workers), `orcaterminals` (terminals) and `orcamessages` (messages and mailboxes); these five alone build
Orca's command lines and read the fields of its answers. So Orca's version drift can break only these five,
but for a message's payload, which the inbox pull reads as Orca hands it over, and Orca's error codes and the
starts of one error of its (`REFUSED`), named below and compared by the Orca backend.

Every call but one (`orcarepos._request`) runs the command `name` chooses (never a bare `orca`), with
`--json`, and reads Orca's envelope `{"ok": …, "result": …, "error": …}`; an `orchestration` call also
passes `--full`, as orca-ide (1.4.256 on) otherwise answers a compact view that leaves fields steward reads
out (`worker-list`'s `dispatchStatus`, `run-current`'s `run`). The readers of these five take only
the fields steward uses and name the one that is missing (`get`), so `doctor` can check the installed CLI's
real output against them (the contract). The shapes were recorded from orca-ide 1.4.329 on a scratch serve
(`tests/fixtures/orca/`, #920), but for `terminal read --screen` and `terminal send --enter`, whose fake
answers follow its source, and `terminal close`, whose answer steward does not read.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from pathlib import Path

from steward import children, locks, log, orcacoordinator, safefiles, scrub
from steward.refusals import Marked, Parted, Written, parts

REACH_TIMEOUT = 5.0
CALL_TIMEOUT = 120.0
NOT_FOUND = "selector_not_found"  # Orca's error code for a selector that names nothing it knows
NO_DISPATCH = "dispatch_not_found"  # its code for a dispatch it has no record of (recorded: `error.json`)
INACTIVE = "dispatch_inactive"  # its code for a write a dispatch's state refuses: a message, a release (#544)
# Its code for a caller that no longer holds the Dispatch or Run it names (orca-ide 1.4.305's source)
FENCED = "consumer_fenced"
# Its code for a request id it keeps an answer under, asked with other arguments: refused before anything
# runs (orca-ide 1.4.310's source: its fingerprint covers the params a CLI sends, and another CLI's differ)
MISMATCH = "request_mismatch"
# Its code for a request id whose call Orca's own end cut off (a crash, a kill), at every retry: that id is
# never answered (orca-ide 1.4.310 to 1.4.317, #772)
UNKNOWN = "operation_unknown"
STALE = "terminal_handle_stale"  # its code for a terminal it forgot (recorded: `terminal-show-stale.json`)
# Its code for a call its app cannot take now, as while it restarts and no app runs (orca-ide 1.4.310's CLI)
UNAVAILABLE = "runtime_unavailable"
# Seconds a lane's own call goes on trying while Orca answers UNAVAILABLE, every RETRY: past the gap of a
# restart of its app (`restartwatch`: its end, its start and READY_WAIT), so a lane's report reaches the Orca
# that runs after it, though the lane holds nothing that keeps a restart off (#631)
GAP, RETRY = 300.0, 2.0
# How Orca's error starts when git refused its removal of a worktree, or Orca could not delete what git left,
# which it says first of a tree it moved aside (recorded: `worktree-rm-trashed.json`, orca-ide 1.4.329), and
# which Orca then ran to its end; so too of a tree git locked meanwhile, with nothing removed (orca-ide
# 1.4.322, #846)
REFUSED = (
    "runtime_error: Failed to force delete worktree at ",
    "runtime_error: Orca moved this checkout aside and may already have deleted some files. "
    "Failed to force delete worktree at ",
)
# The Orca version steward's suite proved: the answers the fake replays are recordings of it on a scratch
# serve (#920), and the fake models its `check --retry-request`, its re-point and its notice on an unanswered
# question. A re-prove on another version sets it (the steward-coordinator skill, "Orca: re-prove an
# upgrade"), and doctor's `orca.cli` line warns while the installed Orca is another.
PROVEN = "1.4.329"
# The process that hosts Orca's terminals apart from its app, by its command line: it outlives the app, which
# its daemon started it below, with each terminal and what runs there (orca-ide 1.4.309 to
# 1.4.310, #631)
TERMINAL_HOST = re.compile(r"(?:^|/)orca-terminal-host(?: |$)")
# Where Orca.app keeps its CLI on macOS, for a process outside its terminals, which set ORCA_CLI_BIN_DIR to it
APP_BIN = "/Applications/Orca.app/Contents/Resources/bin"


class OrcaError(Parted):
    """An Orca call failed; its parts name the command and Orca's reason, all steward did not write `Written`,
    and any of it not Orca's answer (the system's words, what ORCA_* say) behind a marker (`Marked`, #356).
    `said`, when Orca's answer holds words, ends them: those words and only them, never steward's for a
    field Orca left out, which its raiser says before them in steward's voice. The raiser names it, so a
    refusal puts Orca's words behind their marker (`said`) without a guess at where they start.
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


class Ended(Exception):
    """A call's `until` held, so it was ended before Orca answered."""


def said(error: OrcaError) -> Marked:
    """`error`'s parts in the one form (`Marked`, #322): steward's words, which name the Orca call that
    failed, then, behind `Orca said`, what Orca answered, the part its raiser named so (`OrcaError.said`),
    so a refusal adds its step before Orca's words (`Marked.then`), never after them. An error without words
    of Orca's (an `Uncalled` one, a timeout, an answer of none, a duplicate reply) stays as it is."""
    if error.said is None:
        return Marked(error.args)
    return Marked(("".join(error.args[:-1]).removesuffix(": "),)).marked("Orca said", error.said)


def cli(environ: Mapping[str, str]) -> str | None:
    """The path of the Orca CLI `name` chooses, or None when it is not there."""
    return shutil.which(name(environ), path=environ.get("PATH"))


def name(environ: Mapping[str, str]) -> str:
    """The Orca CLI's command: `$ORCA_CLI_COMMAND`, else `orca-ide`, or on macOS, where it is named `orca`,
    the app's own by its path (#610). Never a bare `orca`, which may be another program (on Linux, the GNOME
    screen reader)."""
    named = "orca-ide"
    if sys.platform == "darwin":
        named = os.path.join(environ.get("ORCA_CLI_BIN_DIR") or APP_BIN, "orca")
    return environ.get("ORCA_CLI_COMMAND") or named


def _run(
    command: str,
    args: list[str],
    environ: Mapping[str, str],
    timeout: float,
    until: Callable[[], bool] | None = None,
    every: float = 0.0,
) -> tuple[int, str, str]:
    """Run the CLI in a process group of its own (`children.group`), which a timeout kills whole, and so
    does `until`, asked every `every` seconds, once it holds (Ended). Uncalled when it started no child, and
    OrcaError when reading the child failed, the system's words behind their marker; what `until` raises,
    a check of steward's own, passes as it is, for its caller to say."""
    with contextlib.ExitStack() as stack:
        try:
            child = stack.enter_context(
                children.group(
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
        pid = get(shown, "app.pid", int, "status", optional=True)
        version = get(shown, "runtime.appVersion", str, "status", optional=True)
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
    reaches too: it runs only with the evidence that this is the coordinator (`orcacoordinator.coordinator`,
    which a `pull` of the coordinator's own Run reads without its multiplexer clause), and never without it
    (#124). That evidence is read out of files, so steward's own error there (`log.ERRORS`, out of files,
    say) is Uncalled too: every caller's handler of an Orca call catches all a call can fail with (#582). An
    `own` call Orca answers it cannot take now (UNAVAILABLE) is made again, for GAP at most."""
    command = cli(environ)
    verb = " ".join(arg for arg in args[:2] if not arg.startswith("-"))
    if not own:
        try:
            root, why = orcacoordinator.coordinator(environ, pull)
        except log.ERRORS as error:
            unread = Marked((f"{verb}: refused: steward could not read whether this is the coordinator",))
            raise Uncalled(*unread.marked("Why", *parts(error))) from None
        if root is None:
            refused = Marked((f"{verb}: refused: this is no coordinator's Orca terminal at its root",))
            raise Uncalled(*refused.marked("Why", *why))  # what ORCA_* say, behind a marker (#356)
    if command is None:
        raise Uncalled(*Marked(("the Orca CLI was not found",)).marked("Its name", Written(name(environ))))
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
        document = json.loads(out)  # not `shapes.parsed`, whose None is also the answer `null`
    except (ValueError, RecursionError):  # not JSON, or nested deeper than the decoder reads
        said = _said(out, err)
        raise Unanswered(f"{verb} exited {code}" + (": " if said else " with no output"), said=said) from None
    if not isinstance(document, dict):
        said = _said(out, err)
        raise ContractError(f"{verb}: the output is not a JSON object" + (": " if said else ""), said=said)
    if document.get("ok") is not True:
        error = document.get("error") if isinstance(document.get("error"), dict) else {}
        code, message = (word if isinstance(word := error.get(k), str) else "" for k in ("code", "message"))
        if code or message:
            unnamed = "" if message else "Orca gave no error message: "
            said = Written(": ".join(word for word in (code, message) if word))
            raise OrcaError(f"{verb}: {unnamed}", said=said, code=error.get("code"))
        # One that names its `state` is that outcome, which its reader tells apart: from 1.4.329 on, a stop or
        # release Orca could not confirm (recorded: `worker-stop-unknown.json`, #920), or a stop, whatever its
        # `state`, that left a helper of the worker unconfirmed (its source; `orcaworkers.stop_worker`)
        result = document.get("result")
        if document.get("ok") is not False or not isinstance(result, dict) or "state" not in result:
            raise ContractError(f"{verb}: the output is neither ok nor an error")
    result = document.get("result")
    if not isinstance(result, dict):
        raise ContractError(f"{verb}: result is missing or not an object")
    return result


def _said(out: str, err: str) -> Written | None:
    """What Orca said, for a refusal: its stderr, or its stdout when that is blank, cut to its tail, which
    starts after any token shape the whole lacks (`log.trimmed`, #276), or withheld whole when it holds a
    secret (#185); None when it said nothing."""
    said = scrub.exposed((err.strip() or out.strip()).encode()).decode(errors="replace")  # may be JSON
    said = said if log.unrecordable(said) else log.trimmed(said[-500:], True, False)  # never a secret's tail
    return Written(said) if said else None


def get(value: object, path: str, kind: type | tuple, verb: str, optional: bool = False):
    """`value` at the dotted `path` (from `result`), checked to be `kind`; ContractError names the field."""
    for part in path.split("."):
        value = value.get(part) if isinstance(value, dict) else None
    if value is None and optional:
        return None
    if not isinstance(value, kind) or (isinstance(value, bool) and kind is not bool):
        names = " or ".join(k.__name__ for k in (kind if isinstance(kind, tuple) else (kind,)))
        raise ContractError(f"{verb}: result.{path} is missing or not a {names}")
    return value


def _alone(root: Path, cause: str) -> contextlib.AbstractContextManager[bool]:
    """Hold the project's lock on what steward creates in Orca, so no other steward process checks between a
    check and the create it decides. In orca-ide 1.4.223 neither create refuses a duplicate: two `repo add`s
    of one path that overlap both add it, and every `run-create` makes a new Run and rebinds the coordinator
    to it. Both are the project's own (its root and clones, its coordinator's Run), so the lock is too. The
    system's refusal of it gives steward's `cause` first (`locks.locked`)."""
    local = safefiles.local_dir(root)
    return locks.locked(
        local / "orca.lock", top=local, cause=f"steward cannot take its Orca lock, so {cause}"
    )
