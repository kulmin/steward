"""The coordinator's Orca inbox (DESIGN §2): the pull of its Run's mailbox into the log (`OrcaInbox.inbox`), a
lane's message as the lane's event and any other as an `inbox.message`, under a check the pull puts on record
first (`OrcaInbox._request`); a message the log refuses whole is cut to fit a line (`_written`), and each text
read is as the log records it (`scrubbed`)."""

from __future__ import annotations

import functools
import json
import re
import time
from collections.abc import Callable

from steward import (
    cache,
    events,
    lanelock,
    lanerecord,
    lanes,
    locks,
    log,
    orca,
    orcamessages,
    safefiles,
    shapes,
)
from steward.refusals import Marked, Refusal, Written, parts

# Orca message type → the steward event a lane's message of that type is.
INBOX_KINDS = {
    "worker_done": "lane.done",
    "question": "lane.ask",
    "heartbeat": "lane.heartbeat",
    "escalation": "lane.escalation",
}
# Orca's words in its notice of unread messages it holds back only while the agent says it is in a turn
# (`busy-program` in orca-ide 1.4.310's and 1.4.317's source)
IN_TURN = "is running a program Orca does not type into"
# Intervals the watcher's pull waits for a batch (120 s at the default, as Orca's)
WAITS = 12
REQUEST = "inbox.request"  # the pull's check of each Run on record (`OrcaInbox._request`)
# A check on record as steward writes it: a UUID as `events.uuid4` makes it, and its wait in the milliseconds
# `orcamessages.check` sends, below a JavaScript timer's bound
REQUEST_ID = re.compile("[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
REQUEST_WAIT = range(2**31)
# Seconds of a waiting check on record that a pull with no interval (a drain's) asks again, after the CLI's
# start and round trip, which it times first; the check stays on record after
REPLAY_WAIT = 3.0
# Bytes of a field's JSON that a report cut to fit a line keeps as it is (`_written`): with its text cut to
# log.ERROR_BYTES, the four other fields an `inbox.message` has at most and the event around them fit
# events.MAX_LINE
FIELD = 300


class OrcaInbox:
    """The inbox's part of `orcabackend.OrcaBackend`, which gives it `root` and `environ`."""

    def inbox(
        self,
        run: str,
        interval: float,
        undelivered: Callable[[], bool],
        keep: Callable[[bool], None],
        spare: orcamessages.Spare | None = None,
    ) -> Marked | None:
        """Pull the mailbox of `run`, the coordinator's Run, into the log; returns why it holds a message it
        read, or None when it logged every message it read. Orca gives a Run's mailbox only to its
        coordinator's terminal and refuses any other caller before it reads anything (`orcamessages.check`);
        that refusal, like no answer, is OrcaError. Each wait takes the batch at its arrival, so the batch is
        read before Orca's nudge for it is due (#547), under a request id the pull puts on record first and
        forgets once it logged every message of the batch, a lane's as the lane's event and any other as an
        `inbox.message` (`_request`). A message it holds, a wait cut off (`orca.Ended`) and a pull that dies
        before it logged the batch leave the id on record, and the next pull asks Orca again under it, which
        answers the same batch, and logs what no event records yet, or, when Orca refuses it as asked with
        other arguments, logs it from the Run's history as its batch and takes anew (#639), or, when Orca
        refuses it as cut off by its own end, takes anew (#772); a drain's pull, which never waits, asks a
        check on record that waits only for as long as a check that does not wait takes, plus REPLAY_WAIT, so
        it reaches Orca however slowly the CLI starts, and a check it cuts off stays on record, held. A
        message of a lane whose `lane.dispatched` is not written yet holds the batch, so it is never logged
        without its lane, and so does, in the watcher's pull, one of a lane whose lock is still held after its
        wait (`_record`); a drain's refuses, naming the lane, as any command does (`lanelock.locked`). It
        calls `keep(True)` when a batch holds a message, before it logs any, and `keep(False)` only once Orca
        shows none and leaves no holder (`spare`): so the Run stays kept (`inbox.kept`) while a message it
        read may not be all logged, or more may wait behind it, until a pull finds the mailbox empty.

        Orca nudges the coordinator's terminal for a message no waiter waits for, so the inbox watcher's pull
        (`interval`, its tick) keeps a waiter there: it waits up to WAITS intervals for each message, with a
        holder (`orcamessages.check`), and each batch it is handed starts a holder at once, which holds the
        Run as the batch is logged and into the next tick, which starts at once (`inboxwatch._tick`, #634).
        Once the log holds an entry no delivery holds (`undelivered`), however it got there, the pull returns
        on the first batch that holds a message other than a heartbeat; until one comes, it waits on only
        until one interval after it started, when the watcher's next tick is due. An entry no Orca message
        brings (a plain lane's report) ends the long wait at the next interval, so it too is delivered within
        one. An error after a check Orca answered ends the watcher's pull with None, as it was answered,
        and the next one asks again (#783)."""
        due, answered, deadline = False, False, time.monotonic() + interval
        wait = lanelock.LOCK_WAIT if interval else None  # only the watcher's pull (`interval`) holds quietly
        while True:
            span = max(0.0, deadline - time.monotonic()) if due else interval * WAITS
            until = None if due or not interval else undelivered  # a drain's pull (no interval) never waits
            request, span, replay = self._request(run, span)
            every = interval
            if replay and span and not interval:  # a wait on record, maybe the watcher's long one
                begun = time.monotonic()
                orcamessages.check(
                    self.environ, run=run, peek=True
                )  # how long the CLI takes to start and answer
                until, every = (lambda: True), time.monotonic() - begun + REPLAY_WAIT
            try:
                messages = orcamessages.check(
                    self.environ,
                    run=run,
                    wait=span,
                    until=until,
                    every=every,
                    spare=spare,
                    request=request,
                )
            except orca.Ended:  # its id stays on record, so the next pull asks for what it took
                return None if interval else Marked((f"the check on record did not answer in {every:.1f} s",))
            except orca.OrcaError as error:
                if answered and interval:
                    return None
                if not (replay and error.code in (orca.MISMATCH, orca.UNKNOWN)):
                    raise
                # Refused as asked with other arguments (another CLI after an upgrade, #639): Orca refuses
                # before it reads anything, and its take marks a batch read in the transaction that keeps its
                # answer under the id (orca-ide 1.4.310's `finalizeMailboxDelivery`), so that batch is only in
                # the Run's history now. Log it as a batch, oldest first; the check is then forgotten, and the
                # pull takes anew under a new id. A heartbeat is left out: a `worker_done` marks its
                # dispatch's heartbeats read, so the history holds ones no pull took. Refused for ever, as
                # Orca died under it before that transaction, it took nothing, so the new take finds all of it
                # unread, oldest first, where the history holds only the newest (#772).
                history = orcamessages.messages(self.environ, run) if error.code == orca.MISMATCH else []
                messages = [message for message in reversed(history) if message.type != "heartbeat"]
                answered = error.code == orca.MISMATCH  # by the history; an UNKNOWN answers nothing
            else:
                answered = True
            if messages:
                if spare:  # what wakes no wait as the batch is logged, nor as the next tick starts (#634)
                    spare.hold(self.environ, run, interval * WAITS)
                keep(True)
            for message in messages:
                if held := self._log(message, wait):
                    return held
            self._requested(run, None)
            if spare and messages:
                spare.logged = True
            if not messages:
                if replay:  # Orca took nothing under it (cut off, or timed out), so wait anew
                    continue
                if not (spare and spare.at):  # and no holder waits: what wakes one stays for the next pull
                    keep(False)
                return None
            due = due or (bool(interval) and undelivered())
            if due and any(message.type != "heartbeat" for message in messages):
                return None

    def _request(self, run: str, wait: float) -> tuple[str, float, bool]:
        """The request id and wait of the pull's next check of `run`, and whether it repeats one on record: a
        check a pull did not log all of, asked again as it was first asked, so Orca answers its batch again
        (`orcamessages.check`); else a new one, on record before Orca sees it. Each Run keeps its own, as Orca
        answers one only to the terminal that asked it, and the coordinator moves terminals: a pull of one Run
        leaves another's for the pull of that one. The pull's lock keeps any other pull from them."""
        if request := self._requests().get(run):
            return request[0], request[1] / 1000, True
        request = [events.uuid4(), min(round(wait * 1000), REQUEST_WAIT.stop - 1)]
        self._requested(run, request)
        return request[0], request[1] / 1000, False

    def _requests(self) -> dict[str, list]:
        """The checks on record by Run (`_request`), each only in the form steward writes: a hand or a lane
        may write there, and a value reaches argv only once it fits (`shapes.stored`), so any other is none,
        and the next record clears it."""
        local, shape = safefiles.local_dir(self.root), (str, REQUEST_WAIT)
        stored = shapes.stored(cache.monitors_dir(self.root) / REQUEST, {}, top=local) or {}
        return {
            run: request
            for run, request in stored.items()
            if shapes.fits(request, shape) and REQUEST_ID.fullmatch(request[0])
        }

    def _requested(self, run: str, request: list | None) -> None:
        """Put the pull's check of `run` on record (`_request`), or, with None, forget it."""
        local = safefiles.local_dir(self.root)
        requests = {other: each for other, each in self._requests().items() if other != run}
        try:
            text = json.dumps(requests | ({run: request} if request else {}))
            safefiles.replace(cache.monitors_dir(self.root) / REQUEST, text, top=local)
        except OSError as error:
            if error.errno is None:  # a planted or linked file's refusal, steward's own (`safefiles.replace`)
                raise
            cause = "steward cannot record its Orca inbox pull, so it pulls nothing"
            raise Refusal(*locks.refused(cause, local, error)) from None

    def _log(self, message: orcamessages.Message, wait: float | None) -> Marked | None:
        """Log one mailbox message unless an event already records it; else why it is held, in the one form
        (`Marked`): the dispatch id a worker sends with it (`--dispatch-id`) behind its marker. `wait` is how
        long it waits for its lane's lock (`_record`)."""
        lane = self._lane_of(message)
        kind = INBOX_KINDS.get(message.type)
        dispatch = message.payload.get("dispatchId")
        if lane is None and isinstance(dispatch, str):
            if self._dispatching():
                waits = Marked(("a message waits for a lane's start to record its dispatch",))
                return waits.marked("The dispatch", Written(dispatch))
            lane = self._lane_of(message)  # a start that ended since the lookup recorded its dispatch first
        if lane and kind:
            if self._in_turn(lane, message.payload):
                return None
            data = self._data(kind, message)
            record = functools.partial(self._record, lane, kind, by=lanes.actor(lane), wait=wait)
            if not _written(record, data):
                return Marked((f"lane {lane} is locked",))
            return None
        self._note(message, lane)
        return None

    def _in_turn(self, lane: str, notice: dict) -> bool:
        """Whether `notice` is the payload of Orca's notice, five minutes after a send, of messages the lane
        has not read because its agent is in a turn: nothing is wrong, so it reaches nobody (#823). Orca says
        it once, so only when the log holds all it counts, as a `lane check` since its latest shows, or as
        many up to that, itself and the unread ones: `lanewatch` says each that stays unread."""
        if IN_TURN not in str(notice.get("reason")) or (state := lanes.read(self.root, lane)) is None:
            return False
        latest = str(notice.get("latestMessageId"))
        held = [key for key in state.through(latest) if key == latest or key not in state.read]
        return latest in state.checked or notice.get("unreadCount") in range(1, len(held) + 1)

    def _note(self, message: orcamessages.Message, lane: str | None) -> None:
        """Log `message` as an `inbox.message` unless one already records it, or it is the wake of a
        watcher's line, whose `inbox.line` the log holds (`inbox.wake`), so that line is delivered once."""
        subject = f"orca:{message.id}"
        line = message.payload.get("line")
        connection = cache.refresh(self.root)
        try:
            logged = bool(cache.query(connection, subject=subject, fenced=True))  # logged at all
            entry = "SELECT 1 FROM events WHERE id = ? AND kind = 'inbox.line'"
            woke = isinstance(line, str) and bool(connection.execute(entry, (line,)).fetchone())
        finally:
            connection.close()
        if not (logged or woke):  # the caller holds the inbox lock, so no other pull logs it meanwhile
            data = {"message": message.id, "type": message.type, "lane": lane}
            data |= {"subject": message.subject, "body": message.body}
            by = lanes.actor(lane)
            _written(
                lambda data: events.append(
                    self.root,
                    "inbox.message",
                    actor=by,
                    subject=subject,
                    data=scrubbed(data),
                    environ=self.environ,
                ),
                data,
            )

    def _dispatching(self) -> bool:
        """Whether an Orca lane this host started may be in `worker-start` still: its Run is on record
        (`orcastart.OrcaStart.start` records it just before), its dispatch is not, and its lane's lock is
        held, as `lane start` holds it until it records the dispatch, and its end releases it, however it
        ends. No worker of a start still in its checkout can have sent anything, so that start holds no
        message."""
        return any(
            record.get("backend") == "orca"
            and record.get("run")
            and not record.get("dispatch")
            and lanelock.held(self.root, lane)
            for lane, record in lanerecord.records(self.root).items()
        )

    def _lane_of(self, message: orcamessages.Message) -> str | None:
        dispatch = message.payload.get("dispatchId")
        if not isinstance(dispatch, str):
            return None
        lane = lanerecord.resolve(self.root, dispatch)
        return lane if lane != dispatch else None

    @staticmethod
    def _data(kind: str, message: orcamessages.Message) -> dict:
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
        # Orca's own notice of unread messages names the latest it covers (`lanewatch._late`)
        latest = {"latest": payload["latestMessageId"]} if "latestMessageId" in payload else {}
        return {"body": message.body, "message": message.id, **latest}

    def _record(self, lane: str, kind: str, data: dict, by: str, *, wait: float | None = None) -> bool:
        """Write the message's event unless one of the lane's events already records it. Under the lane's
        lock, which a lane holds from its Orca send to its own event, so the two are never both written.
        The inbox watcher says how long it waits (`wait`, `lanelock.locked`) and gets False once that runs
        out: it then holds the message for its next pull rather than refuse."""
        with lanelock.locked(self.root, lane, wait=wait) as free:
            if not free:
                return False
            state = lanes.read(self.root, lane)
            if state is None or data["message"] in state.seen:
                return True
            lanes.append(self.root, lane, kind, scrubbed(data), self.environ, by=by)
        return True


def _written(write: Callable[[dict], bool | dict], data: dict) -> bool | dict:
    """What `write` returns for a read message's data, or, when the log refuses it whole (a long field's blob
    store, which a lane may plant, or a value no JSON holds), for the data cut to fit a line: so one message
    never stops the pull, nor holds back the messages behind it, while the coordinator still reads it (#293).
    Its text, the one field a reader shows whole, keeps its start and its end, and after them each field over
    FIELD bytes or that no JSON holds as `<field>: <value>`, as `scrubbed` leaves it, since its JSON text
    would hide a token from the scrub (`events.strings`), then why it is cut and the Orca message that holds
    it whole, all cut together (`log.fitted`); the other fields, the outcome a lane's status comes from
    among them, stay as they are."""
    try:
        return write(data)
    except (OSError, events.EventError) as error:
        key = next(field for field in ("body", "question", "phase") if field in data)
        kept, folded = {}, []
        for field, value in scrubbed(data).items():
            if field == key:
                continue
            try:
                short = len(json.dumps(value, ensure_ascii=False, allow_nan=False).encode()) <= FIELD
            except ValueError:  # NaN or an infinity, which Orca's raw payload may hold
                short = False
            if short or field == "message":
                kept[field] = value
            else:
                folded += [f"\n{field}: ", Written(value if isinstance(value, str) else json.dumps(value))]
        why = (
            "\n(cut to fit a line, as the log refused it whole: ",
            *parts(error),
            "; the whole is Orca message ",
        )
        text = log.fitted(Written(data[key] or ""), *folded, *why, Written(data["message"]), ")")
        return write({**kept, key: text})


def scrubbed(data: dict) -> dict:
    """A read message's data with each text as `log.recordable` records it, so a message that holds a
    secret, or text no event can hold, is still logged, and taken, without it."""

    def shown(value):  # of any type: a payload's value may be anything
        text = "\n".join(events.strings(value))
        said = log.recordable(Written(text))
        return value if said == text else said

    clean = {}
    for key, value in data.items():
        # A list item by item, so one withheld or escaped leaves the others as they are; whole only when the
        # items, as they print line by line, hold what none holds alone.
        each = [shown(item) for item in value] if isinstance(value, list) else value
        whole = shown(each)
        clean[key] = each if whole is each else whole if isinstance(value, str) else [whole]
    return clean
