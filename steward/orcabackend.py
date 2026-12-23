"""The Orca dispatch backend (DESIGN §2): the plain backend's worktrees, shown in Orca, agents dispatched as
Orca workers, and lane messages as Orca orchestration messages.

`lane start` reads the coordinator's Run before it makes the lane id, so a Run Orca refuses to name makes
nothing. Steward makes the worktree under the root with git, as the plain backend does; once Orca has
discovered the worktree and the lane's agent sits at its prompt, it binds a Run if none is, creates the task
and dispatches the worker into it, so Orca never starts an agent on an unchecked tree, and a start refused
before then binds no Run and leaves no task (#580); one refused after names the tasks and the Run it leaves
in Orca, which has no command to remove either, or says Orca may hold one whose creating call's answer it
could not read (#582). Every Orca message a lane sends, and every one the coordinator reads, is also the same
steward event as under the plain backend, with the Orca message id in `message`, so the log does not depend
on the backend.

The coordinator's side acts only on this host's launch record of the lane (`lanerecord.record`): the brief and
worktree it dispatches, and the dispatch and Run it messages, judges and stops, which `start` adds there
before it logs `lane.dispatched`. A lane may write the log, so a dispatch named only there is never stopped or
messaged, and never maps a mailbox message to a lane.

`OrcaBackend` is made of one part per job, each in its own file: the worktree (`orcatree.OrcaTree`), the start
(`orcastart.OrcaStart`), the stop (`orcastop.OrcaStop`) and the inbox's pull (`orcainbox.OrcaInbox`). Here
are what they share (`root`, `environ`, `_orca`) and the messages both ways: the coordinator's and the lane's.
What a lane's agent runs is `orcaargv`'s, on a Codex home of `codexhome`'s, past Claude's dialogs
(`claudedialogs`).
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from pathlib import Path

from steward import (
    agentsession,
    codexhome,
    lanelock,
    lanerecord,
    lanes,
    log,
    orca,
    orcainbox,
    orcamessages,
    orcaterminals,
    orcaworkers,
    plain,
    scrub,
)
from steward.dispatch import DispatchBackend, Turn
from steward.lanes import Lane
from steward.orcainbox import OrcaInbox
from steward.orcastart import OrcaStart
from steward.orcastop import OrcaStop
from steward.orcatree import OrcaTree
from steward.refusals import Refusal, Refused, Written

ORCA_TYPES = {kind: orca_type for orca_type, kind in orcainbox.INBOX_KINDS.items()}
SUBJECT = 80  # characters of a body's first line that make a message's subject
DISPATCH_WAIT = 30.0  # seconds a lane command waits for the coordinator to record lane.dispatched


def require(environ: Mapping[str, str], reason: tuple[str, ...]) -> None:
    """Refuse when the chosen Orca does not answer; a lane never falls back to plain (DESIGN §2)."""
    if orca.cli(environ) is None:
        raise Refusal("the orca backend is chosen (", *reason, "), but the Orca CLI was not found")
    if orca.probe(environ) is None:
        raise Refusal("the orca backend is chosen (", *reason, "), but Orca does not answer")


def _subject(prefix: str, body: str) -> str:
    """The subject of a lane's message, which Orca shows and an `inbox.message` records, should no lane here
    own the message's dispatch: the body's first line, which `scrub.check` passed, `cut`."""
    line = body.strip().splitlines()[0] if body.strip() else ""
    return f"{prefix}: {cut(line)}" if line else prefix


def cut(line: str) -> str:
    """A line as a subject Orca shows: cut to SUBJECT characters and before a token shape the line lacks
    (`log.trimmed`, #276)."""
    return log.trimmed(line[:SUBJECT], False, True)


class OrcaBackend(OrcaTree, OrcaStart, OrcaStop, OrcaInbox, DispatchBackend):
    name = "orca"

    def __init__(self, root: Path, environ: Mapping[str, str]):
        self.root, self.environ = root, environ
        # Run → the dispatches on record before its worker list was read, and that list, read once per backend
        self._workers: dict[str, tuple[set, list[orcaworkers.Worker]]] = {}

    def _lane(self, lane: str, *, dispatched: bool = True) -> Lane:
        """The lane; with `dispatched`, once its lane.dispatched is written. The worker may run its first
        lane command before `worker-start` returned to the coordinator, so that waits a while for it."""
        deadline = time.monotonic() + DISPATCH_WAIT
        while True:
            found = lanes.read(self.root, lane)
            if found is None:
                raise Refused(f"no lane {lane} in {self.root}")
            if not dispatched or found.dispatch:
                return found
            if found.status in lanes.TERMINAL or time.monotonic() > deadline:
                raise Refused(f"lane {lane} was never dispatched to an Orca worker")
            time.sleep(0.2)

    def _orca(self, call, *args, **kwargs):
        try:
            return call(self.environ, *args, **kwargs)
        except orca.OrcaError as error:
            raise Refusal("Orca: ", *orca.said(error)) from None

    # The coordinator's side.

    def _dispatched(self, lane: str) -> dict:
        """The lane's launch record, once `start` added the dispatch it made."""
        record = lanerecord.owned(self.root, lane)
        if not record.get("dispatch"):
            raise Refused(f"lane {lane} was never dispatched to an Orca worker from this host")
        return record

    def deliverable(self, lane: str, kind: str) -> Lane:
        state = self._lane(lane, dispatched=False)  # the dispatch is the launch record's (`_dispatched`)
        if state.status in lanes.TERMINAL:
            raise Refused(f"lane {lane} is {state.status}; nothing reads a {kind.removeprefix('lane.')} now")
        self._dispatched(lane)
        return state

    # `send` and `reply` hold the lane's lock from the check through the Orca send to the event, so two
    # coordinators never both answer an ask, and a lane that sees the message first records it only if this
    # did not.

    def send(self, lane: str, text: str, given: str | None = None) -> str:
        scrub.check(text)
        with lanelock.locked(self.root, lane):
            state = self.deliverable(lane, "lane.message")
            record = self._dispatched(lane)
            subject = _subject("steward lane send", text)
            try:
                message = orcamessages.message(
                    self.environ, run=record["run"], dispatch=record["dispatch"], subject=subject, body=text
                )
            except orca.OrcaError as error:
                if error.code != orca.INACTIVE:  # Orca's own refusal of a settled dispatch (`message`)
                    raise Refusal("Orca: ", *orca.said(error)) from None
                raise Refusal(
                    f"lane {lane} is {state.status} here, but its Orca worker has finished, so nothing reads "
                    f"a message now; retire it (`steward lane retire {lane}`) and start a new lane. Orca: ",
                    *orca.said(error),
                ) from None
            data = {"text": text, "message": message}
            lanes.append(self.root, lane, "lane.message", data, self.environ, by="root")
        return message

    def reply(self, lane: str, ask: str, text: str, given: str | None = None) -> str:
        scrub.check(text)
        with lanelock.locked(self.root, lane):
            state = self.deliverable(lane, "lane.reply")
            if state.reply_to(ask) is not None:
                raise Refused(f"ask {ask} of lane {lane} already has a reply")
            message = self._orca(orcamessages.reply, run=self._dispatched(lane)["run"], ask_id=ask, body=text)
            data = {"ask": ask, "text": text, "message": message}
            lanes.append(self.root, lane, "lane.reply", data, self.environ, by="root")
        return message

    def alive(self, lane: str) -> bool:
        """Whether the lane's worker still owns its task."""
        worker = self._worker(self._dispatched(lane))
        return worker is not None and worker.status == "dispatched"

    def _worker(self, record: dict) -> orcaworkers.Worker | None:
        """The worker of the launch record's dispatch, as Orca lists it. The worker list is read once per Run,
        and again for a dispatch that was not on record yet when it was read: Orca lists a dispatch while
        `worker-start` runs, before it is `dispatched` and before the start records it (#27)."""
        run = record.get("run")
        recorded, workers = self._workers.get(run, (set(), []))
        if record["dispatch"] not in recorded:
            recorded = {launch.get("dispatch") for launch in lanerecord.records(self.root).values()}
            self._workers[run] = recorded, (workers := self._orca(orcaworkers.workers, run))
        return next((worker for worker in workers if worker.dispatch == record["dispatch"]), None)

    def turn(self, lane: str) -> Turn | None:
        """The agent's turn, by what its hooks told Orca (`orcaworkers.turn`), or a Codex's, which has none
        there, by its rollout in the lane's own home."""
        record = self._dispatched(lane)
        if record.get("agent") == "codex":
            return agentsession.codex_turn(codexhome.codex_home(self.root, lane))
        worker = self._worker(record)
        return worker and orcaworkers.turn(worker)

    def prompt(self, lane: str) -> tuple[int | float | None, str] | bool | None:
        terminal = lanerecord.owned(self.root, lane).get("terminal")
        return self._orca(orcaterminals.terminal_prompt, terminal) if terminal else None

    def unsent(self, lane: str) -> Written | None:
        """The brief Orca left unsubmitted in the lane's agent's prompt (`orcaterminals.unsent_brief`)."""
        terminal = lanerecord.owned(self.root, lane).get("terminal")
        return self._orca(orcaterminals.unsent_brief, terminal) if terminal else None

    def submit(self, lane: str) -> None:
        """Press Enter in the lane's terminal, submitting the brief its agent's prompt holds (`unsent`)."""
        self._orca(orcaterminals.press_enter, lanerecord.owned(self.root, lane)["terminal"])

    # The lane's side, run in the worker's terminal: messages go out as that terminal (`--from`).

    def report(self, lane: str, kind: str, data: dict) -> str:
        state = self._lane(lane)
        if state.status in lanes.TERMINAL:
            raise Refused(f"lane {lane} is already {state.status}")
        scrub.check("\n".join(value for value in data.values() if isinstance(value, str)))  # as written
        ids = {"task": state.task, "dispatch": state.dispatch, "sender": state.terminal}
        if kind == "lane.done":
            body, outcome = data["body"], data["outcome"]
            send = {"subject": _subject(f"lane {outcome}", body), "body": body, "outcome": outcome}
        elif kind == "lane.heartbeat":
            send = {"subject": "alive", "body": "", "phase": data["phase"]}
        else:
            send = {"subject": _subject("Blocked", data["body"]), "body": data["body"]}
        with lanelock.locked(self.root, lane):  # the coordinator's inbox waits, then sees the event
            # orca-ide 1.4.256 starts a new worker for the first unread `status`, `dispatch` or `handoff`
            # message, which a reply always is, once the `worker_done` lands (#477). Held, as `send` and
            # `reply` hold it, from this peek to the `worker_done`, after which Orca refuses them
            # (`dispatch_inactive`): nothing lands unread in between.
            unread = kind == "lane.done" and self._orca(
                orcamessages.check, terminal=state.terminal, peek=True
            )
            if unread:
                raise Refused(
                    f"lane {lane} has {len(unread)} unread message(s), for which Orca would start a new "
                    "worker once this lane reports; read them with `steward lane check` and act on them first"
                )
            message = self._orca(orcamessages.send, ORCA_TYPES[kind], **send, **ids)
            data = {**data, "message": message}
            lanes.append(self.root, lane, kind, data, self.environ, by=lanes.actor(lane))
        return message

    def ask(self, lane: str, question: str, options: list[str]) -> str:
        state = self._lane(lane)
        if state.status in lanes.TERMINAL:
            raise Refused(f"lane {lane} is already {state.status}")
        scrub.check("\n".join([question, *options]))
        with lanelock.locked(self.root, lane):
            asked = self._orca(
                orcamessages.ask, question, options, state.terminal, orcamessages.ASK_TIMEOUT_MS
            )
            data = {"question": question, "options": options, "message": asked.id}
            lanes.append(self.root, lane, "lane.ask", data, self.environ, by=lanes.actor(lane))
        return asked.id

    def answer(self, lane: str, ask: str, wait: float) -> dict | None:
        state = self._lane(lane)
        return self._replied(
            lane, self._orca(orcamessages.resume, ask, state.terminal, max(1, int(wait * 1000)))
        )

    def _replied(self, lane: str, asked: orcamessages.Asked) -> dict | None:
        """The lane's reply to its ask once Orca names the ask's answer, None until then. Recorded unless
        `lane reply` did (it holds the lock until its event is written): a reply sent with `orca-ide`
        directly still settles the ask in the log. Orca's notice on the ask (`orcamessages.resume`) is no
        reply."""
        if asked.answer is None or asked.answer_id is None:
            return None
        # as recorded
        data = orcainbox.scrubbed({"ask": asked.id, "text": asked.answer, "message": asked.answer_id})
        self._record(lane, "lane.reply", data, lanes.actor(lane))
        return {"id": asked.answer_id, "kind": "lane.reply", "data": data, "text": data["text"]}

    def check(self, lane: str) -> list[dict]:
        """The lane's unread replies and messages, as the plain backend reads them from the log, once its
        Orca mailbox is in the log: each message a peek shows is written as its event unless the coordinator's
        command did (one sent with `orca-ide` directly is not), and only then taken, as Orca marks what a
        check returns read (`orcamessages.check`); one that arrived after the peek is written as the take
        returns it. So a lock that refuses leaves the mailbox unread in Orca, and a kill before the lane
        prints leaves the log's events unread; a reply already printed (by `lane ask`) is read there, not
        shown again."""
        state = self._lane(lane)
        peeked = self._orca(orcamessages.check, terminal=state.terminal, peek=True)
        self._recorded(state, peeked, taken=False)
        if peeked:
            shown = {message.id for message in peeked}
            taken = self._orca(orcamessages.check, terminal=state.terminal)
            self._recorded(state, [message for message in taken if message.id not in shown], taken=True)
        return plain.PlainBackend(self.root, self.environ).check(lane)

    def _recorded(self, state: Lane, messages: list[orcamessages.Message], *, taken: bool) -> None:
        """Write each message as the lane's event, and each open ask's reply as Orca names it, so an answer
        is the lane's reply however it reaches the lane: a message threaded on one of the lane's asks is
        either the reply, which Orca's `ask --resume` names, or Orca's notice, threaded on it in the reply's
        shape, which orca-ide 1.4.305 sends that no one will answer (a coordinator with no running agent took
        it, as steward's inbox watcher takes it; it was withdrawn; no one coordinates the Run) and answers in
        the reply's place while it is unread, marking it read (`orcamessages.resume`, #574). Steward's
        coordinator reads asks from the log and answers them there, so the notice is false here: it is written
        as no event, on every path, `lane ask`'s too (`answer`), and the ask stays open for the reply. Every
        open ask is resumed before its messages are `taken`, so one whose reply was taken unrecorded is
        settled now; a failure that leaves the answer unknown refuses before anything is written or taken, but
        for messages already `taken`, whose reply the next check's resume settles. An ask Orca no longer
        resumes, closed or no longer the asker's (INACTIVE, FENCED), has no answer it names."""
        asks = [ask for ask in state.asks if state.reply_to(ask) is None]
        for ask in {message.thread for message in messages}.intersection(asks) if taken else asks:
            try:
                self._replied(state.id, orcamessages.resume(self.environ, ask, state.terminal, 1))
            except orca.OrcaError as error:
                if not (taken or error.code in (orca.INACTIVE, orca.FENCED)):
                    raise Refusal("Orca: ", *orca.said(error)) from None
        for message in messages:
            if message.thread not in state.asks:  # unless the coordinator's command wrote it
                data = {"text": message.body, "message": message.id}
                self._record(state.id, "lane.message", data, lanes.actor(state.id))

    def mark_read(self, lane: str, ids: list[str], via: str) -> None:
        lanes.mark_read(self.root, self._lane(lane), ids, via, self.environ)
