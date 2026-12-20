"""Messages through Orca: a lane's to its Run and its asks, the coordinator's to a lane, to its own Run and in
reply to an ask, and the reads of a mailbox (`check`, `messages`), with the holder that keeps Orca's nudge
off the inbox watcher's Run (`Spare`)."""

from __future__ import annotations

import contextlib
import json
import subprocess
import time
from collections.abc import Callable, Mapping
from typing import NamedTuple

from steward import children, orca, shapes

# orca-ide 1.4.305 and 1.4.310 both answer a new `ask` from a working worker at once, pending, with its
# message id; only `ask --resume` waits, and times out
ASK_TIMEOUT_MS = 100
# Seconds an `ask` may take beyond its own timeout: the CLI's start and the round trip, never the general
# timeout, so a hanging Orca cannot hold the ask id past the agent's tool timeout.
ASK_MARGIN = 10.0


class Message(NamedTuple):
    id: str
    type: str  # worker_done, question, heartbeat, escalation, status, …
    subject: str
    body: str
    thread: str | None  # a reply's thread is the question it answers
    payload: dict  # a lane message's carries `taskId` and `dispatchId`


def read_messages(result: dict, verb: str = "check") -> list[Message]:
    messages = []
    for index, row in enumerate(orca.get(result, "messages", list, verb)):
        where = f"{verb}: messages[{index}]"
        payload = orca.get(row, "payload", (str, dict), where, optional=True) or {}
        if isinstance(payload, str):
            payload = shapes.parsed(payload)
        messages.append(
            Message(
                orca.get(row, "id", str, where),
                orca.get(row, "type", str, where),
                orca.get(row, "subject", str, where),
                orca.get(row, "body", str, where),
                orca.get(row, "thread_id", str, where, optional=True),
                payload if isinstance(payload, dict) else {},
            )
        )
    return messages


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
    return orca.get(orca.call(environ, *args, own=True), "message.id", str, "send")


def message(environ: Mapping[str, str], *, run: str, dispatch: str, subject: str, body: str) -> str:
    """The coordinator's message to one dispatched lane, as `merge_ready`, so it never starts a worker (#477):
    orca-ide 1.4.256 continues a settled dispatch with a new worker for a `status`, `dispatch` or `handoff`
    message, sent to it or left unread when its worker reported, and refuses one of any other type to it
    (`dispatch_inactive`) within the send. `merge_ready` is the one other type Orca gives no meaning: the
    lifecycle types report a worker's own state, and a `question` awaits a reply."""
    args = ["orchestration", "send", "--to", f"dispatch:{dispatch}", "--run", run, "--type", "merge_ready"]
    return orca.get(
        orca.call(environ, *args, "--subject", subject, "--body", body), "message.id", str, "send"
    )


def wake(environ: Mapping[str, str], *, run: str, line: str, entry: str) -> str:
    """The coordinator's message to its own Run, which Orca nudges an idle agent there for, as for a lane's
    (C5, #519): a `status`, which orca-ide 1.4.256 nudges for as for `merge_ready`, never a `heartbeat`,
    which no take returns. Its payload names the inbox entry (`entry`) that carries `line`, so a pull logs
    it as nothing more (`orcainbox.OrcaInbox._log`)."""
    args = ["orchestration", "send", "--to", f"run:{run}", "--type", "status", "--subject", line]
    args += ["--body", "a watcher line: `steward inbox drain` prints it"]
    args += ["--payload", json.dumps({"line": entry})]
    return orca.get(orca.call(environ, *args), "message.id", str, "send")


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
    return _asked(orca.call(environ, *args, timeout=timeout_ms / 1000 + ASK_MARGIN, own=True), "ask")


def resume(environ: Mapping[str, str], ask_id: str, sender: str | None, timeout_ms: int) -> Asked:
    """Wait up to `timeout_ms` for the answer to an earlier ask, which never asks again: its answer, else
    none, at once on Orca's unread notice on it, which orca-ide 1.4.305 and 1.4.310 answer with no answer,
    the notice's text in `notice`, and mark read, or once the wait runs out. Orca-ide 1.4.305 refuses a
    question it closed unanswered (`orca.INACTIVE`) and an asker that no longer holds its Dispatch
    (`orca.FENCED`; its source)."""
    args = ["orchestration", "ask", "--resume", ask_id, "--timeout-ms", str(timeout_ms)]
    args += ["--from", sender] if sender else []
    return _asked(orca.call(environ, *args, timeout=timeout_ms / 1000 + ASK_MARGIN, own=True), "ask")


def _asked(result: dict, verb: str) -> Asked:
    return Asked(
        orca.get(result, "messageId", str, verb),
        orca.get(result, "answer", str, verb, optional=True),
        orca.get(result, "answerMessageId", str, verb, optional=True),
    )


def reply(environ: Mapping[str, str], *, run: str, ask_id: str, body: str) -> str:
    """Answer an ask; OrcaError when Orca already holds an answer (one sent with `orca-ide` directly, or from
    another machine), which the lane gets instead of this one: orca-ide 1.4.305 answers the same text again
    as a duplicate, and refuses another (`answer_conflict`) or one to a question it closed
    (`orca.INACTIVE`)."""
    result = orca.call(environ, "orchestration", "reply", "--id", ask_id, "--body", body, "--run", run)
    if orca.get(result, "duplicate", bool, "reply"):
        raise orca.OrcaError("reply: the ask already has an answer, which the lane gets instead")
    return orca.get(result, "message.id", str, "reply")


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
    `until`, asked every `every` seconds, holds (`orca.Ended`); when the wait runs out, there is none. With
    `run`, the mailbox is that Run's, which Orca refuses (`consumer_fenced`) before it reads anything unless
    the caller's terminal is that Run's coordinator.

    With `spare`, the inbox watcher's, a Run wait with `until` (its long wait, not the rest of an interval)
    starts a holder halfway (`Spare.hold`), so a waiter holds the Run across the next wait's start (#30).
    `spare` keeps the holder past this wait's timeout; any other end closes it."""
    mailbox = ["orchestration", "check", *(["--terminal", terminal] if terminal else [])]
    mailbox += ["--run", run] if run else []
    begun, answer = time.monotonic(), None

    def holding() -> bool:  # the coordinator's evidence (`orca.call`) was read for this call, a moment ago
        if (spare.at or 0) < begun <= time.monotonic() - wait / 2:  # none of this wait's yet
            spare.hold(environ, run, wait)
        return until()

    try:
        asked = holding if spare and until else until
        retry = ["--retry-request", request] if request else []
        args = [*mailbox, *(["--peek"] if peek else []), *_waits(wait), *retry]
        result = orca.call(
            environ,
            *args,
            timeout=orca.CALL_TIMEOUT + wait,
            until=asked,
            every=every,
            own=run is None,
            pull=True,
        )
        answer = read_messages(result)
    finally:
        if spare and answer != []:
            spare.close()
    return answer


def _waits(wait: float) -> list[str]:
    return ["--wait", "--timeout-ms", str(max(1, round(wait * 1000)))] if wait else []


class Spare(contextlib.ExitStack):
    """The holder of the inbox watcher's Run, which `steward watch inbox` owns and closes as it ends, and
    which a tick whose pull started none closes (`inboxwatch._tick`). Orca types its nudge into the
    coordinator's terminal for a Run message that lands while no waiter waits on the Run, a peeking one too
    (orca-ide 1.4.310's `deliver`), so only a wait that is there at its arrival keeps the nudge off."""

    at: float | None = None  # when the holder it holds started
    logged = False  # whether the pull logged all of the batch whose arrival started it (`inboxwatch._tick`)

    def hold(self, environ: Mapping[str, str], run: str, wait: float) -> None:
        """Hold `run` for up to `wait` seconds with a wait that peeks, which takes nothing, so what wakes it
        waits unread for the pull's next wait, in place of the holder it held."""
        self.close()
        argv = [orca.cli(environ) or orca.name(environ), "orchestration", "check", "--run", run, "--peek"]
        argv += [*_waits(wait), "--json"]
        with contextlib.suppress(OSError, ValueError):  # Popen's: one that cannot start leaves the wait alone
            self.enter_context(contextlib.suppress(children.Cancelled))  # a stop's: the watcher ends anyway
            quiet = {name: subprocess.DEVNULL for name in ("stdin", "stdout", "stderr")}
            self.enter_context(children.group(argv, env=dict(environ), **quiet))
            self.at = time.monotonic()

    def close(self) -> None:
        self.at, self.logged = None, False
        super().close()


def messages(environ: Mapping[str, str], run: str | None = None) -> list[Message]:
    """The messages of the caller's mailbox, read or not, newest first (recorded: `check-all.json`), without
    marking any read; with `run`, that Run's 100 newest (orca-ide 1.4.310's `getRunMailboxHistory`), which
    Orca gives only to its coordinator (`check`)."""
    args = ["orchestration", "check", "--all", *(["--run", run] if run else [])]
    return read_messages(orca.call(environ, *args, own=run is None, pull=True), "check --all")
