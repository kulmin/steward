"""The Orca dispatch backend (DESIGN §2): Orca-managed worktrees, agents dispatched as Orca workers, and lane
messages as Orca orchestration messages.

`lane start` binds the coordinator's Run, if it has none, before it makes the lane id, so a Run refusal
makes nothing. Orca makes the worktree with no agent and no setup; steward checks out the lane's target in it
and runs the repo's `setup`, and only then creates the task and dispatches the worker into the worktree, so
Orca never starts an agent on an unchecked tree and a refused start leaves no task behind. Every Orca message
a lane sends, and every one the coordinator reads, is also the same steward event as under the plain backend,
with the Orca message id in `message`, so the log does not depend on the backend.

The coordinator's side acts only on this host's launch record of the lane (`lanes.record`): the brief and
worktree it dispatches, and the dispatch and Run it messages, judges and stops, which `start` adds there
before it logs `lane.dispatched`. A lane may write the log, so a dispatch named only there is never stopped or
messaged, and never maps a mailbox message to a lane.
"""

from __future__ import annotations

import contextlib
import datetime
import time
from collections.abc import Callable, Mapping
from pathlib import Path

from steward import blobs, cache, clock, events, lanes, orca, scrub
from steward.dispatch import (
    DispatchBackend,
    Refused,
    Target,
    checkout,
    git,
    remove_worktree,
)
from steward.lanes import Lane

# Orca message type → the steward event a lane's message of that type is.
INBOX_KINDS = {
    "worker_done": "lane.done",
    "question": "lane.ask",
    "heartbeat": "lane.heartbeat",
    "escalation": "lane.escalation",
}
ORCA_TYPES = {kind: orca_type for orca_type, kind in INBOX_KINDS.items()}
SUBJECT = 80  # characters of a body's first line that make a message's subject
DISPATCH_WAIT = 30.0  # seconds a lane command waits for the coordinator to record lane.dispatched
RELEASED = ("released", "already_released")  # worker-release states in which the agent's terminal is closed
# Intervals the watcher's pull waits for a batch (120 s at the default, as Orca's): Orca's mailbox is unheld
# only between two waits, so the longer each is, the rarer that gap (DESIGN §2).
WAITS = 12


def require(environ: Mapping[str, str], reason: str) -> None:
    """Refuse when the chosen Orca does not answer; a lane never falls back to plain (DESIGN §2)."""
    if orca.cli(environ) is None:
        raise Refused(f"the orca backend is chosen ({reason}), but the Orca CLI is not on PATH")
    if orca.probe(environ) is None:
        raise Refused(f"the orca backend is chosen ({reason}), but Orca does not answer")


def _subject(prefix: str, body: str) -> str:
    line = body.strip().splitlines()[0] if body.strip() else ""
    return f"{prefix}: {line[:SUBJECT]}" if line else prefix


class OrcaBackend(DispatchBackend):
    name = "orca"

    def __init__(self, root: Path, environ: Mapping[str, str]):
        self.root, self.environ = root, environ
        self._delivery: str | None = None  # the mailbox batch the last `check` returned, acked by mark_read
        # Run → the dispatches on record before its worker list was read, and that list, read once per backend
        self._workers: dict[str, tuple[set, list[orca.Worker]]] = {}

    def _lane(self, lane: str, *, dispatched: bool = True) -> Lane:
        """The lane; with `dispatched`, once its lane.dispatched is written. The worker may run its first
        lane command before `worker-start` returned to the coordinator, so that waits a while for it."""
        deadline = time.monotonic() + DISPATCH_WAIT
        while True:
            found = lanes.read(self.root, lane, self.environ)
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
            raise Refused(f"Orca: {error}") from None

    # The worktree.

    def prepare(self, lane: str, source: Path, target: Target) -> Path:
        self._orca(orca.ensure_repo, source)  # a repo added to project.toml since Orca last saw it
        made = self._orca(orca.create_worktree, source, lane.lower())
        lanes.update_record(self.root, lane, self.environ, worktree=str(made.path))
        try:
            checkout(source, made.path, target)
        finally:  # Orca's own branch, the lane's alone: deleted only while it still points where Orca made it
            if made.branch and made.head:
                git("update-ref", "-d", made.branch, made.head, cwd=source, check=False)
        return made.path

    def remove(self, source: Path, worktree: Path) -> list[str]:
        """While Orca keeps the worktree, all of it stays, so a `lane retire` asks Orca again rather than
        leave it registered in Orca with its directory gone."""
        if worktree.exists():
            try:
                orca.remove_worktree(self.environ, worktree)
            except orca.OrcaError as error:
                return [f"the worktree {worktree}, which Orca keeps ({error})"]
        return remove_worktree(source, worktree)  # what Orca left

    # The coordinator's side.

    def start(self, lane: str) -> None:
        """Under the lane's lock from `worker-start` until its dispatch is recorded, so a `lane retire` in
        between waits for the dispatch it must stop, never finding none and removing a tree a worker uses."""
        with lanes.locked(self.root, lane, self.environ):
            self._start(lane)

    def _start(self, lane: str) -> None:
        record = lanes.owned(self.root, lane, self.environ)
        if record.get("retired"):
            raise Refused(f"lane {lane} was retired before its worker started")
        brief = blobs.get(self.root, record["brief"]).decode()
        title = f"{lane} {record['kind']} {record['repo']}"
        task = self._orca(orca.create_task, brief, title)
        lanes.update_record(self.root, lane, self.environ, launched=True)
        try:
            worker = orca.start_worker(
                self.environ,
                task,
                Path(record["worktree"]),
                record["agent"],
                record.get("model"),
                record.get("effort"),
            )
        except orca.OrcaError as error:
            dispatch = error.dispatch if isinstance(error, orca.StartFailed) else None
            running = self._fence(error, dispatch)
            with contextlib.suppress(orca.OrcaError):
                orca.fail_task(self.environ, task)
            if running is None:
                lanes.update_record(self.root, lane, self.environ, launched=False)
                raise Refused(f"Orca: {error}") from None
            # Under the lock, so `lane retire` stops that dispatch, or refuses while none names the agent.
            if dispatch:
                lanes.update_record(self.root, lane, self.environ, dispatch=dispatch, terminal=error.terminal)
            raise Refused(
                f"Orca: {error}, and {running}, so the worktree stays: stop the worker first"
            ) from None
        data = {
            "task": worker.task,
            "dispatch": worker.dispatch,
            "run": worker.run,
            "terminal": worker.terminal,
        }
        lanes.update_record(self.root, lane, self.environ, **data)  # first: what the coordinator acts on
        lanes.append(self.root, lane, "lane.dispatched", data, self.environ, by="root")

    def _fence(self, error: orca.OrcaError, dispatch: str | None) -> str | None:
        """After a failed `worker-start`: stop the dispatch it left and close its agent terminal, which Orca
        keeps even for a failed start. None when nothing can still write to the worktree, else why not."""
        if dispatch is None:
            return (
                "no dispatch names a worker it may have started"
                if isinstance(error, orca.Unanswered)
                else None
            )
        try:
            orca.stop_worker(self.environ, dispatch)
            released = orca.release_worker(self.environ, dispatch)
        except orca.OrcaError as failure:
            return f"stopping its dispatch {dispatch} failed ({failure})"
        return None if released in RELEASED else f"Orca kept its agent terminal (worker-release: {released})"

    def _dispatched(self, lane: str) -> dict:
        """The lane's launch record, once `start` added the dispatch it made."""
        record = lanes.owned(self.root, lane, self.environ)
        if not record.get("dispatch"):
            raise Refused(f"lane {lane} was never dispatched to an Orca worker from this host")
        return record

    def _deliverable(self, lane: str, kind: str) -> Lane:
        state = self._lane(lane, dispatched=False)  # the dispatch is the launch record's (`_dispatched`)
        if state.status in lanes.TERMINAL:
            raise Refused(f"lane {lane} is {state.status}; nothing reads a {kind.removeprefix('lane.')} now")
        return state

    # `send` and `reply` hold the lane's lock from the check through the Orca send to the event, so two
    # coordinators never both answer an ask, and a lane that sees the message first records it only if this
    # did not.

    def send(self, lane: str, text: str) -> str:
        scrub.check(text)
        with lanes.locked(self.root, lane, self.environ):
            self._deliverable(lane, "lane.message")
            record = self._dispatched(lane)
            subject = _subject("steward lane send", text)
            message = self._orca(
                orca.message, run=record["run"], dispatch=record["dispatch"], subject=subject, body=text
            )
            data = {"text": text, "message": message}
            lanes.append(self.root, lane, "lane.message", data, self.environ, by="root")
        return message

    def reply(self, lane: str, ask: str, text: str) -> str:
        scrub.check(text)
        with lanes.locked(self.root, lane, self.environ):
            state = self._deliverable(lane, "lane.reply")
            if state.reply_to(ask) is not None:
                raise Refused(f"ask {ask} of lane {lane} already has a reply")
            message = self._orca(orca.reply, run=self._dispatched(lane)["run"], ask_id=ask, body=text)
            data = {"ask": ask, "text": text, "message": message}
            lanes.append(self.root, lane, "lane.reply", data, self.environ, by="root")
        return message

    def inbox(self, interval: float, undelivered: Callable[[], bool]) -> None:
        """Pull the coordinator's mailbox into the log, a batch at a time. Orca replays a batch until it is
        acknowledged, and steward acknowledges one only once every message in it is logged: a lane's message
        as the lane's event, any other as an `inbox.message`. A message of a lane whose `lane.dispatched` is
        not written yet holds its batch for a later pull, so it is never logged without its lane.

        Orca nudges the coordinator's terminal for a message while neither a waiter nor a batch with an
        unread message holds the mailbox, so the inbox watcher's pull (`interval`, its tick) keeps one there:
        it waits up to WAITS intervals for each batch and acknowledges it as it waits again. Once the log
        holds an entry no delivery holds (`undelivered`), however it got there, the pull returns on the first
        batch it logs that holds a message other than a heartbeat, leaving that batch to hold the mailbox
        until the next pull acknowledges it. A batch of heartbeats only never does: Orca marks a dispatch's
        unread heartbeats read on its `worker_done`, and their batch then holds nothing. So until such a
        batch comes, the pull waits on only until one interval after it started, when the watcher's next
        tick is due."""
        ack, due, deadline = None, False, time.monotonic() + interval
        while True:
            wait = max(0.0, deadline - time.monotonic()) if due else interval * WAITS
            delivery, messages = self._orca(orca.check, ack=ack, wait=wait)
            if delivery is None or not all(self._log(message) for message in messages):
                return
            due = due or (bool(interval) and undelivered())
            if due and any(message.type != "heartbeat" for message in messages):
                return
            ack = delivery

    def _log(self, message: orca.Message) -> bool:
        """Log one mailbox message unless an event already records it; False to hold its batch."""
        lane = self._lane_of(message)
        kind = INBOX_KINDS.get(message.type)
        if lane is None and isinstance(message.payload.get("dispatchId"), str) and self._dispatching():
            return False
        if lane and kind:
            self._record(lane, kind, self._data(kind, message), lanes.actor(lane))
            return True
        if not self._logged(message):  # the caller holds the inbox lock, so no other pull logs it meanwhile
            data = {"message": message.id, "type": message.type, "lane": lane}
            data |= {"subject": message.subject, "body": message.body}
            by = lanes.actor(lane) if lane else "root"
            events.append(
                self.root,
                "inbox.message",
                actor=by,
                subject=f"orca:{message.id}",
                data=_scrubbed(data),
                environ=self.environ,
            )
        return True

    def _logged(self, message: orca.Message) -> bool:
        """Whether an `inbox.message` records a message that is no lane's report."""
        connection = cache.refresh(self.root, self.environ)
        try:
            return bool(cache.query(connection, subject=f"orca:{message.id}"))
        finally:
            connection.close()

    def unpulled(self) -> list[tuple[str, orca.Message]]:
        """The unread messages of this host's lanes in the coordinator's mailbox that a pull would deliver
        and no event records yet (one sent with `orca-ide` directly, say), each with its lane. Read with
        `check --peek`, which marks, acknowledges and holds nothing, so it never stands in for a pull."""
        found = []
        for message in self._orca(orca.messages, unread=True):
            lane, kind = self._lane_of(message), INBOX_KINDS.get(message.type)
            if lane is None or kind == "lane.heartbeat":  # a heartbeat is no delivery
                continue
            state = lanes.read(self.root, lane, self.environ)
            if _takes(state, kind, message.id) if kind else not self._logged(message):
                found.append((lane, message))
        return found

    def _dispatching(self) -> bool:
        """Whether an Orca lane this host started recently enough to be in `worker-start` still has no
        dispatch: by its launch record, whose start time no lane can push into the future."""
        since = clock.iso(clock.now(self.environ) - datetime.timedelta(seconds=orca.CALL_TIMEOUT))
        starting = [
            lane
            for lane, record in lanes.records(self.root, self.environ).items()
            if record.get("backend") == "orca"
            and not record.get("dispatch")
            and str(record.get("started_at") or "") >= since  # none until the start dispatches it
        ]
        if not starting:
            return False
        connection = cache.refresh(self.root, self.environ)
        try:
            settled = {
                row["id"]
                for row in connection.execute(
                    f"SELECT id FROM lanes WHERE status IN ({','.join('?' * len(lanes.TERMINAL))})",
                    lanes.TERMINAL,
                )
            }
        finally:
            connection.close()
        return any(lane not in settled for lane in starting)

    def _lane_of(self, message: orca.Message) -> str | None:
        dispatch = message.payload.get("dispatchId")
        if not isinstance(dispatch, str):
            return None
        lane = lanes.resolve(self.root, dispatch, self.environ)
        return lane if lane != dispatch else None

    @staticmethod
    def _data(kind: str, message: orca.Message) -> dict:
        payload = message.payload
        if kind == "lane.done":
            return {"outcome": payload.get("outcome"), "body": message.body, "message": message.id}
        if kind == "lane.ask":
            question = payload.get("question") if isinstance(payload.get("question"), str) else message.body
            options = payload.get("options") if isinstance(payload.get("options"), list) else []
            options = [option for option in options if isinstance(option, str)]
            return {"question": question, "options": options, "message": message.id}
        if kind == "lane.heartbeat":
            phase = payload.get("phase")
            return {"phase": phase if isinstance(phase, str) else None, "message": message.id}
        return {"body": message.body, "message": message.id}

    def _record(self, lane: str, kind: str, data: dict, by: str) -> None:
        """Write the message's event unless one of the lane's events already records it. Under the lane's
        lock, which a lane holds from its Orca send to its own event, so the two are never both written."""
        with lanes.locked(self.root, lane, self.environ):
            if not _takes(lanes.read(self.root, lane, self.environ), kind, data["message"]):
                return
            lanes.append(self.root, lane, kind, _scrubbed(data), self.environ, by=by)

    def alive(self, lane: str) -> bool:
        """Whether the lane's worker still owns its task. The worker list is read once per Run, and again for
        a dispatch that was not on record yet when it was read: Orca lists a dispatch while `worker-start`
        runs, before it is `dispatched` and before the start records it (#27)."""
        record = self._dispatched(lane)
        run = record.get("run")
        recorded, workers = self._workers.get(run, (set(), []))
        if record["dispatch"] not in recorded:
            recorded = {launch.get("dispatch") for launch in lanes.records(self.root, self.environ).values()}
            self._workers[run] = recorded, (workers := self._orca(orca.workers, run))
        return any(
            worker.dispatch == record["dispatch"] and worker.status == "dispatched" for worker in workers
        )

    def stop(self, lane: str, agent_stopped: bool) -> str | None:
        """Stop the worker, then close its terminal, so its agent cannot write to the worktree any more. A
        failed `worker-stop` refuses; once it stopped, a terminal Orca kept is the reason the retire keeps
        the tree, and the lane is stopped."""
        record = lanes.owned(self.root, lane, self.environ)
        dispatch, terminal = record.get("dispatch"), record.get("terminal")
        if dispatch:
            self._orca(orca.stop_worker, dispatch)
            # A settled worker's agent still idles in its terminal, which only the release closes. Orca keeps
            # one it does not close (retained, pending) as such even once it is gone, so the retire keeps the
            # tree only while that terminal still runs, as its agent could still write; with no terminal on
            # record (an older failed start's, or one Orca's answer did not name), until the owner closed it.
            released = self._orca(orca.release_worker, dispatch)
            if released in RELEASED:
                return None
            if terminal is None and not agent_stopped:
                return (
                    f"Orca did not close the terminal of lane {lane}'s worker (dispatch {dispatch}, "
                    f"worker-release: {released}), and no terminal of it is on record here; close it "
                    f"yourself, then retire or resume {lane} again with `--agent-stopped`"
                )
            if terminal is not None and self._orca(orca.terminal_live, terminal):
                return (
                    f"Orca did not close the worker's terminal {terminal} of lane {lane} "
                    f"(worker-release: {released}); close it, then retire or resume {lane} again"
                )
        return None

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
        with lanes.locked(
            self.root, lane, self.environ
        ):  # the coordinator's inbox waits, then sees the event
            message = self._orca(orca.send, ORCA_TYPES[kind], **send, **ids)
            data = {**data, "message": message}
            lanes.append(self.root, lane, kind, data, self.environ, by=lanes.actor(lane))
        return message

    def ask(self, lane: str, question: str, options: list[str]) -> str:
        state = self._lane(lane)
        if state.status in lanes.TERMINAL:
            raise Refused(f"lane {lane} is already {state.status}")
        scrub.check("\n".join([question, *options]))
        with lanes.locked(self.root, lane, self.environ):
            asked = self._orca(orca.ask, question, options, state.terminal, orca.ASK_TIMEOUT_MS)
            data = {"question": question, "options": options, "message": asked.id}
            lanes.append(self.root, lane, "lane.ask", data, self.environ, by=lanes.actor(lane))
        return asked.id

    def answer(self, lane: str, ask: str, wait: float) -> dict | None:
        state = self._lane(lane)
        asked = self._orca(orca.resume, ask, state.terminal, max(1, int(wait * 1000)))
        if asked.answer is None or asked.answer_id is None:
            return None
        data = {"ask": ask, "text": asked.answer, "message": asked.answer_id}
        # Recorded unless `lane reply` did (it holds the lock until its event is written): a reply sent with
        # `orca-ide` directly still settles the ask in the log.
        self._record(lane, "lane.reply", data, lanes.actor(lane))
        return {"id": asked.answer_id, "kind": "lane.reply", "data": data, "text": asked.answer}

    def check(self, lane: str) -> list[dict]:
        """The lane's mailbox batch; a reply already printed (by `lane ask`) is acked but not shown again.
        A message no event records yet (sent with `orca-ide` directly) is written as its event."""
        state = self._lane(lane)
        self._delivery, messages = self._orca(orca.check, terminal=state.terminal)
        unread = []
        for message in messages:
            data = {"text": message.body, "message": message.id}
            kind = "lane.reply" if message.thread in state.asks else "lane.message"
            if kind == "lane.reply":
                data["ask"] = message.thread
            self._record(lane, kind, data, lanes.actor(lane))  # unless the coordinator's command did
            if message.id not in state.read:
                unread.append({"id": message.id, "kind": kind, "data": data, "text": message.body})
        return unread

    def mark_read(self, lane: str, ids: list[str], via: str) -> None:
        if self._delivery:
            self._orca(orca.check, terminal=self._lane(lane).terminal, ack=self._delivery)
            self._delivery = None
        lanes.mark_read(self.root, self._lane(lane), ids, via, self.environ)


def _takes(state: Lane | None, kind: str, message: str) -> bool:
    """Whether the lane takes its message as its event: none of its events records it yet, and a settled lane
    keeps its outcome, so it takes only a message (a reply, say)."""
    if state is None or message in state.seen:
        return False
    return kind in lanes.MESSAGE_KINDS or state.status not in lanes.TERMINAL


def _scrubbed(data: dict) -> dict:
    """A read message's data with any text the scrubber refuses replaced by the refusal, so a message that
    holds a secret is still logged, and its batch acknowledged, without the secret."""
    clean = {}
    for key, value in data.items():
        try:
            scrub.check("\n".join(events.strings(value)))  # of any type: a payload's value may be anything
        except scrub.SecretError as error:
            value = str(error) if isinstance(value, str) else [str(error)]
        clean[key] = value
    return clean
