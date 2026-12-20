"""`steward inbox drain` and `steward watch inbox`: lane reports reach the coordinator as deliveries.

An inbox entry is a lane's `lane.done`, `lane.ask` or `lane.escalation`, an `inbox.message`: a message in
the coordinator's Orca mailbox that is none of these, or an `inbox.line`: a watcher's line that `steward
watch --wake` delivers to a Codex coordinator on Orca (`wake`). The Orca backend first pulls its mailbox into
the log (DESIGN §2), so both backends deliver the same entries. A delivery (`inbox.delivery`) groups the
entries no earlier delivery holds, and stays pending until `inbox drain --ack <delivery>` acknowledges it
(`inbox.acked`): the coordinator acknowledges only what it processed, so a delivery that lands meanwhile is
drained again. An ack retires each lane whose `lane.done` it acknowledges, as `steward lane retire` does.
Delivery is at least once; the coordinator skips a delivery id it has already handled.

A long text is a blob, which syncs apart from its event: a delivery naming one not here yet is held back, so
the coordinator never acknowledges it unread, and printed by a later drain once it arrived.
"""

from __future__ import annotations

import argparse
import contextlib
import functools
import json
import os
import sqlite3
import sys
import time
from collections.abc import Mapping
from pathlib import Path

from steward import (
    blobs,
    cache,
    clock,
    eventread,
    events,
    lanecmd,
    lanes,
    locks,
    log,
    orca,
    orcamessages,
    orcaworkers,
    renewal,
    safefiles,
    shapes,
    watch,
)
from steward.orca import said
from steward.orcabackend import OrcaBackend, cut
from steward.project import resolve, working_dir
from steward.refusals import Marked, Refusal, Refused, Written, parts

TYPES = {"lane.done": "worker_done", "lane.ask": "question", "lane.escalation": "escalation"}
ENTRY_KINDS = (*TYPES, "inbox.message", "inbox.line")
WAKE_TRIES = 3  # times `wake` sends a line's wake that Orca refuses before it gives it up
WAKE_PAUSE = 1.0  # seconds between them
KEPT = "inbox.kept"  # the Runs `kept`; not `.json`, which names a watcher's file here (`cache`)


def configure(parser: argparse.ArgumentParser) -> None:
    from steward.cli import global_options

    actions = parser.add_subparsers(title="actions", dest="action", metavar="<action>", required=True)
    drain = actions.add_parser(
        "drain",
        parents=[global_options()],
        help="print every pending delivery, after acknowledging the --ack ones",
        description="Acknowledge each --ack delivery (one you processed), retiring each lane whose done it "
        "holds as `steward lane retire` does, then print every delivery still pending, each entry under its "
        "`DELIVERY <id> <count> <types>` line. Acknowledge only what you processed: a delivery that arrived "
        "since the last drain stays pending and is printed again. "
        "--drop a kept Run first, once the terminal that coordinates it is closed.",
    )
    drain.add_argument(
        "--ack",
        action="append",
        default=[],
        metavar="<delivery>",
        help="a delivery you processed; may repeat",
    )
    drain.add_argument(
        "--drop",
        action="append",
        default=[],
        metavar="<run>",
        help="stop pulling a kept Orca Run, losing what it may hold: only once the terminal that coordinates "
        "it is closed, as a drain there logs it (refused in that terminal, or when Orca cannot say which Run "
        "this terminal coordinates); may repeat",
    )


def run(args: argparse.Namespace) -> int:
    environ = dict(os.environ)
    try:
        root = resolve(args.project, environ, working_dir()).root
        if args.ack:
            connection = cache.refresh(root)
            try:
                known = {
                    data["id"]: entries for data, entries in _deliveries(root, connection, pending=False)
                }
            finally:
                connection.close()
            unknown = [delivery for delivery in args.ack if delivery not in known]
            if unknown:
                raise Refused(f"no delivery {', '.join(unknown)}")
            for start in range(0, len(args.ack), lanes.BATCH):  # bounded, so each event stays under 4 KB
                acked = {"deliveries": args.ack[start : start + lanes.BATCH]}
                events.append(root, "inbox.acked", actor="root", data=acked, environ=environ)
            # Each lane whose done the coordinator acknowledged it processed, which this host launched and has
            # not retired, is retired, as the coordinator retired it by hand (#544), unless a handoff parks
            # it (`parking`), whose park retires it. Its retire keeps a tree that holds work, the lane
            # stopped, and says so, as `lane retire` does; one lane's refusal is said, and the drain goes on.
            launched = lanes.records(root)
            for lane in dict.fromkeys(
                (row["subject"] or "").removeprefix("lane:")
                for ident in args.ack
                for row in known[ident]
                if row and row["kind"] == "lane.done"
            ):
                launch = launched.get(lane, {"retired": True})
                if launch.get("retired") or launch.get("parking"):
                    continue
                try:
                    lanecmd.retire(
                        root, argparse.Namespace(lane=lane, agent_stopped=False, by_hand=False), environ
                    )
                except (*log.ERRORS, ValueError) as error:
                    print(log.inert(f"steward lane retire: {log.recordable(*parts(error))}"), file=sys.stderr)
        for orca_run in args.drop:
            _drop(root, environ, orca_run)
        # While this host's inbox watcher runs it is the mailbox's one consumer: a drain's pull would take
        # what wakes the watcher's wait (`orcainbox.OrcaInbox.inbox`).
        unpulled, _, _ = deliver(root, environ, actor="root", pull=not watch.running(root, "inbox"))
        for orca_run, why in unpulled.items():
            why = log.recordable(*why)
            print(log.shown(f"steward inbox {args.action}: Orca's Run {orca_run}: {why}"), file=sys.stderr)
        connection = cache.refresh(root)
        try:
            pending = _deliveries(root, connection, pending=True)
        finally:
            connection.close()
    except (*log.ERRORS, ValueError) as error:
        print(log.inert(f"steward inbox {args.action}: {log.recordable(*parts(error))}"), file=sys.stderr)
        return 1
    for data, entries in pending:
        if None in entries:  # an entry's event syncs apart from the delivery: never acknowledged unseen
            held = f"{data['id']} held back until all its entries sync (drain again)"
            print(log.shown(f"steward inbox {args.action}: {held}"), file=sys.stderr)
            continue
        try:
            described = [_describe(root, row) for row in entries]
        except (blobs.BlobError, OSError) as error:
            held = f"{data['id']} held back until its blob syncs (drain again)"
            print(
                log.shown(f"steward inbox {args.action}: {held}: {log.recordable(*parts(error))}"),
                file=sys.stderr,
            )
            continue
        print(log.shown(f"DELIVERY {data['id']} {data.get('text', '')}"))
        for text in described:
            print("  " + "\n    ".join(map(log.inert, text.splitlines())))
    return 0


def deliver(
    root: Path,
    environ: Mapping[str, str],
    *,
    actor: str,
    pull: bool = True,
    interval: float = 0.0,
    spare: orcamessages.Spare | None = None,
) -> tuple[dict[str, tuple[str, ...]], dict[str, str], bool]:
    """Pull the coordinator's Orca mailbox into the log (`_pull`; a watcher's, given its `interval`, waits
    until the log holds an entry to deliver), then group the entries no delivery holds into deliveries. Each
    step under its own lock, so two pulls never log one message twice and a watcher and a drain never deliver
    one entry twice. A pull that does not wait (a drain's) leaves the pull to one under way, so a drain never
    waits for a watcher's pull, which may wait for minutes. Returns why this process cannot pull, by Run (or,
    for a drain's pull, why it holds a batch it read), as a refusal's parts, the remedy that text names, by
    Run, and whether Orca answered a pull."""
    directory, local = cache.monitors_dir(root), safefiles.local_dir(root)
    unpulled: dict[str, tuple[str, ...]] = {}
    remedies: dict[str, str] = {}
    answered = False
    if pull:
        wait = None if interval else 0
        pulls = "steward cannot take the inbox's pull lock, so it pulls no Orca mailbox"
        with locks.locked(directory / "inbox.pull.lock", top=local, timeout=wait, cause=pulls) as alone:
            if alone:
                unpulled, remedies, answered = _pull(root, environ, interval, spare)
    delivers = "steward cannot take the inbox's delivery lock, so it delivers nothing"
    with locks.locked(directory / "inbox.deliver.lock", top=local, cause=delivers):
        fresh = _fresh(root)
        for start in range(0, len(fresh), lanes.BATCH):  # bounded, so each event stays under 4 KB
            batch = fresh[start : start + lanes.BATCH]
            ident = "d_" + events.ulid(clock.millis(clock.now(environ)))
            # An inbox.message's type a lane may forge, a few KB long: cut to fit, with no blob (#291).
            types = Written(",".join(dict.fromkeys(_type(row) for row in batch)))
            text = log.fitted(f"{len(batch)} ", types)
            data = {"id": ident, "entries": [row["id"] for row in batch], "text": text}
            events.append(
                root, "inbox.delivery", actor=actor, subject=f"delivery:{ident}", data=data, environ=environ
            )
    return unpulled, remedies, answered


def wake(root: Path, environ: Mapping[str, str], *, event: str, line: str, actor: str) -> None:
    """Deliver `line`, the one a watcher prints for its event `event`, to the Codex coordinator on Orca whose
    terminal this watcher runs from (`steward watch --wake`, C5): log it as an inbox entry once
    (`inbox.line`), which `inbox drain` delivers as any other, then send the coordinator's Run a wake that
    names that entry, which Orca nudges the idle root for. The entry carries the line, never the Orca
    message: once the root's agent quits, Orca types its nudge into the terminal's shell, which runs the
    nudge's `orca orchestration check` and discards what it took (#519). A pull takes the wake and logs
    nothing of it (`orcainbox.OrcaInbox._note`), so the line is delivered once, however often its wake is
    sent. The Run is kept once the wake is sent, so a drain pulls it, as it pulls no Run without lanes
    otherwise. The wake is best effort, as the entry already holds the line: one Orca refuses is tried
    WAKE_TRIES times, then given up with a note on stderr, the watcher's log, so it never holds the watcher
    before its later lines. Orca shows the line as its subject, as a terminal shows it (`log.shown`) and cut
    as a lane message's subject is (`orcabackend.cut`): the line is a check's output, a lane's text, which an
    argv may not carry as it is (a NUL)."""
    entry = watch.entry(root, environ, "inbox.line", event=event, line=line, actor=actor)
    shown = cut(log.shown(line))
    for tries in range(1, WAKE_TRIES + 1):
        try:
            run, _ = orcaworkers.ensure_run(environ, root, f"steward {root.name}")
            orcamessages.wake(environ, run=run, line=shown, entry=entry)
        except orca.OrcaError as error:
            if tries == WAKE_TRIES:
                gave_up = f"steward: gave up waking the root for {entry} after {tries} tries: "
                print(log.shown(gave_up + log.recordable(*said(error))), file=sys.stderr, flush=True)
                return
            time.sleep(WAKE_PAUSE)
        else:
            keep(root, run, True)
            return


def _pull(
    root: Path, environ: Mapping[str, str], interval: float, spare: orcamessages.Spare | None
) -> tuple[dict[str, tuple[str, ...]], dict[str, str], bool]:
    """Pull the Run, of those live Orca lanes recorded at their start (`lanes.orca_runs`) and those `kept`,
    that this process's terminal coordinates, whatever `dispatch.backend` or the ORCA_* variables say: Orca
    gives a Run only to its coordinator's terminal, which this process is when its ORCA_TERMINAL_HANDLE names
    that terminal (a tmux started there inherits it), and refuses any other caller, so no other mailbox is
    ever read. Lanes record several Runs once the coordinator moved terminals and got a new Run. With no such
    Run there is nothing to pull, as a plain lane's reports are events already. Returns, by Run, why it is
    not pulled (Orca's refusal, or the Run this terminal coordinates) or, for a drain, why it holds a batch
    it read (a watcher's next pull logs that quietly), the remedy that text names (`cannot_pull`), and
    whether Orca answered."""
    runs = lanes.orca_runs(lanes.records(root), kept(root))
    if not runs:
        return {}, {}, True
    unpulled: dict[str, tuple[str, ...]] = {}
    answered, mine, coordinated, held = True, None, None, None
    try:
        # A lone Run is pulled without asking, so a watcher's pulls add no call to the gap between waits
        # (#30); whose it is is asked only once its pull is refused (below)
        if len(runs) == 1:
            mine = next(iter(runs))
        else:
            mine = coordinated = orcaworkers.current_run(environ, pull=True)
        unpulled = {run: coordinates(mine) for run in runs if run != mine}
        if mine in runs:
            marks = functools.partial(keep, root, mine)
            # a Run kept with no live lane gets no holder (`orcamessages.check`), so its pulls end
            spare = spare if runs[mine] else None
            held = OrcaBackend(root, environ).inbox(mine, interval, lambda: bool(_fresh(root)), marks, spare)
    except orca.Unanswered as error:  # the next pull asks again; what the log holds is still delivered
        print(
            log.shown(f"steward: the Orca inbox: {log.recordable(*said(error))}"),
            file=sys.stderr,
            flush=True,
        )
        answered = False
    except orca.OrcaError as error:  # Orca refused this terminal the Run, or no Orca CLI is here
        unpulled |= dict.fromkeys(runs.keys() - unpulled.keys(), said(error))
        if len(runs) == 1:  # any error refuses it, so its remedy hangs on whose it is, as beside other Runs
            with contextlib.suppress(orca.OrcaError):
                coordinated = orcaworkers.current_run(environ, pull=True)
    cannot = {run: cannot_pull(run, runs[run], why, coordinated) for run, why in unpulled.items()}
    remedies = {run: _remedy(run, runs[run], coordinated) for run in unpulled}
    if held and not interval:  # a command says what it held
        later = Marked(("a later pull asks Orca for its batch again, as ", *held))
        cannot[mine] = later.then(" (drain again)")
    return cannot, remedies, answered


def kept(root: Path) -> set[str]:
    """The Runs that may hold a message no pull logged: a Run is kept from each batch a pull of it is
    handed (`orcainbox.OrcaInbox.inbox`), and from the retire that ends its last live lane on this host, once
    that lane's agent is stopped (`lanecmd`), until a pull of it is handed none or the owner drops it
    (`--drop`); nothing else (an Orca error, a refusal, no answer) changes that. Each is pulled, whether a
    live lane records it or not, so a message a lane sent before its retire is logged, however late a pull
    reads it (#140, #143)."""
    # None when there is none yet, or one cut off before its rename, unreachable or written by hand
    return set(shapes.stored(cache.monitors_dir(root) / KEPT, [str], top=safefiles.local_dir(root)) or ())


def keep(root: Path, run: str, mark: bool) -> None:
    """Mark `run` kept, or clear it. Under a lock, as a retire marks a Run while a pull clears another. Both
    the lock and the file are under `local/`, so a refusal of either takes the one form (`locks.refused`)."""
    path, local = cache.monitors_dir(root) / KEPT, safefiles.local_dir(root)
    keeps = "steward cannot record which Orca Runs it keeps pulling"
    try:
        with locks.locked(path.with_name(f"{KEPT}.lock"), top=local, cause=keeps):
            runs = kept(root)
            if (run in runs) != mark:
                runs = runs | {run} if mark else runs - {run}
                safefiles.replace(path, json.dumps(sorted(runs)), top=local)
    except OSError as error:
        if error.errno is None:  # a planted or linked file's refusal, steward's own (`safefiles.replace`)
            raise
        raise Refusal(*locks.refused(keeps, local, error)) from None


def cannot_pull(run: str, names: list[str], why: tuple[str, ...], mine: str | None) -> Marked:
    """Why this process cannot pull `run`, as NOPULL, a drain, a retire and doctor say it, in the one form
    (`Marked`): steward's words, `why`'s among them, naming the live lanes that report there
    (`lanes.orca_runs`), or, for a kept Run with none, what the owner can do (`_remedy`), given the Run Orca
    says this terminal coordinates (`mine`, None when it did not say); only then what Orca said, behind the
    markers `why` holds (`said`, `coordinates`), `Written`, so `log.recordable` withholds it and keeps
    the rest."""
    who = f"{', '.join(names)} report there" if names else "it is kept with no live lane"
    return Marked((f"{who}, and this process cannot pull it: ", *why)).then(_remedy(run, names, mine))


def coordinates(run: str | None) -> Marked:
    """Which Run Orca says this terminal coordinates, as a refusal's parts: its id, Orca's, behind a marker,
    so no remedy after it reads as Orca's."""
    if run is None:
        return Marked(("this terminal coordinates no Run",))
    return Marked(("this terminal coordinates another Run",)).marked("The Run it coordinates", Written(run))


def _remedy(run: str, names: list[str], mine: str | None) -> str:
    """What the owner can do about a kept Run with no live lane: in the terminal that coordinates it
    (`mine`), a pull, as `_drop` refuses there; in any other, once that one is closed, a drop. Nothing for a
    Run of live lanes, whose last retire keeps it."""
    if names:
        return ""
    if run == mine:
        return (
            "; it may hold a message no pull logged, and this terminal coordinates it: a pull here (the "
            "inbox watcher's, or `steward inbox drain` while none runs here) logs that once Orca gives it, "
            "and stops pulling it once it is empty"
        )
    return (
        f"; it may hold a message no pull logged: a drain in the terminal that coordinates it, while no "
        f"inbox watcher runs here, logs that and stops pulling it once it is empty; once that terminal is "
        f"closed, `steward inbox drain --drop {run}` stops pulling it, losing what it may hold"
    )


def _drop(root: Path, environ: Mapping[str, str], run: str) -> None:
    """Unkeep `run` on the owner's word, unless this terminal coordinates it, and so can pull what it holds:
    Orca must say which Run this terminal coordinates. Whether the terminal that coordinates it is still open
    nobody can tell here, so that is the owner's to know (`_remedy`). A live lane's Run is pulled kept or
    not, and its last retire keeps it again."""
    if run not in kept(root):
        raise Refused(f"no kept Run {run}")
    try:
        mine = orcaworkers.current_run(environ, pull=True)
    except orca.OrcaError as error:
        raise Refusal(f"cannot tell whether this terminal can pull Run {run}: ", *said(error)) from None
    if mine == run:
        raise Refused(f"this terminal coordinates Run {run}, so a drain here pulls it")
    keep(root, run, False)


def _fresh(root: Path) -> list[sqlite3.Row]:
    """The entries no delivery holds, in log order."""
    connection = cache.refresh(root)
    try:
        held = {key for data, _ in _deliveries(root, connection, pending=False) for key in data["entries"]}
        return [row for row in _entries(connection) if row["id"] not in held]
    finally:
        connection.close()


def _entries(connection: sqlite3.Connection) -> list[sqlite3.Row]:
    return connection.execute(
        f"SELECT * FROM events WHERE kind IN ({','.join('?' * len(ENTRY_KINDS))}) AND NOT {cache.FENCED}"
        " ORDER BY hlc, host, id",
        ENTRY_KINDS,
    ).fetchall()


def _deliveries(
    root: Path, connection: sqlite3.Connection, *, pending: bool
) -> list[tuple[dict, list[sqlite3.Row | None]]]:
    """Each delivery's data and entries, in log order, None for an entry (or the blob of an over-long entry
    list) not synced here yet; with `pending`, only those not acknowledged. One whose id steward never makes
    (`eventread.ID`), which a lane may forge, is none, so no ack lists it."""
    acked = set()
    for row in cache.query(connection, kind="inbox.acked"):
        with contextlib.suppress(blobs.BlobError, OSError):  # its blob not synced yet: nothing acked yet
            acked.update(_list(root, row, "deliveries"))
    entries = {row["id"]: row for row in _entries(connection)}
    found = []
    for row in cache.query(connection, kind="inbox.delivery"):
        data = lanes.event_data(row)
        known = isinstance(data.get("id"), str) and eventread.ID.fullmatch(data["id"])
        if known and not (pending and data["id"] in acked):
            try:
                data["entries"] = _list(root, row, "entries")
                found.append((data, [entries.get(key) for key in data["entries"]]))
            except (blobs.BlobError, OSError):
                data["entries"] = []
                found.append((data, [None]))
    return found


def unacknowledged(root: Path, connection: sqlite3.Connection) -> str | None:
    """When the oldest entry no acknowledged delivery holds was logged, delivered yet or not: what the
    coordinator has still to process (`alarmcheck`)."""
    pending = {key for data, _ in _deliveries(root, connection, pending=True) for key in data["entries"]}
    acked = {key for data, _ in _deliveries(root, connection, pending=False) for key in data["entries"]}
    return min((row["ts"] for row in _entries(connection) if row["id"] not in acked - pending), default=None)


def _list(root: Path, row: sqlite3.Row, key: str) -> list[str]:
    """The strings an event lists under `key`: a synced line's may be anything, and a list too long for its
    line is a blob of its JSON (BlobError or OSError until that blob syncs)."""
    value = lanes.event_data(row).get(key)
    if isinstance(value, str):
        value = shapes.parsed(blobs.text_of(root, value))
    return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []


def _type(row: sqlite3.Row) -> str:
    if row["kind"] == "inbox.line":
        return "line"
    return TYPES.get(row["kind"]) or str(lanes.event_data(row).get("type"))


def _describe(root: Path, row: sqlite3.Row) -> str:
    """One entry as the coordinator reads it: the lane, the type, and what it says; a watcher's line as the
    watcher prints it."""
    data = lanes.event_data(row)
    kind = row["kind"]
    if kind == "inbox.line":
        return _text(root, data.get("line"))
    if kind == "inbox.message":
        subject = _text(root, data.get("subject"))
        heading = f"{data.get('lane') or '-'} {data.get('type')} {data.get('message')}: {subject}"
        return f"{heading}\n{_text(root, data.get('body'))}"
    lane = (row["subject"] or "").removeprefix("lane:")
    if kind == "lane.done":
        return f"{lane} worker_done {data.get('outcome')}: {_text(root, data.get('body'))}"
    if kind == "lane.ask":
        ask = lanes.message_id(row, data)
        options = _list(root, row, "options")
        choose = f" [{', '.join(options)}]" if options else ""
        return f"{lane} question {ask}: {_text(root, data.get('question'))}{choose}"
    return f"{lane} escalation: {_text(root, data.get('body'))}"


def _text(root: Path, value: object) -> str:
    return blobs.text_of(root, value).strip()


# The Runs this watcher said it cannot pull, and still cannot, with their remedy
_SAID: dict[str, str] = renewal.KEPT.setdefault("nopull", {})


def _tick(
    root: Path, environ: dict[str, str], interval: float, spare: orcamessages.Spare | None = None, *_
) -> None:
    """Deliver, and say in the log (`inbox.nopull`) why this watcher cannot pull a Run, once per Run and
    remedy until a pull Orca answered leaves it out: Orca's refusal names a new request each time, and doctor
    says why, but a Run whose last lane retired is then kept, with a remedy of its own (#153). The holder of
    the Run the last tick left (`orcamessages.check`) it closes, unless its own pull started one, which holds
    the Run until the next tick. When that pull logged all the batch that started it, the next tick starts at
    once (`hastens`), as no waiter would hold the Run through the rest of its interval but that holder, which
    the first message that lands wakes (#634). A tick whose pull holds its batch rests its interval, as a
    failed tick does (`watch.attempt`), so the next pull, which asks Orca for that batch again, comes one
    interval later, as before, the holder holding the Run meanwhile."""
    held = spare and spare.at
    try:
        unpulled, remedies, answered = deliver(
            root, environ, actor="monitor:inbox", interval=interval, spare=spare
        )
    finally:
        if spare and spare.at == held:
            spare.close()
    for run in unpulled:
        if _SAID.get(run) != remedies[run]:
            data = {"text": log.recordable(*unpulled[run])}  # which may hold what Orca said
            events.append(
                root, "inbox.nopull", actor="monitor:inbox", subject=f"run:{run}", data=data, environ=environ
            )
    if answered:
        _SAID.clear()
    _SAID.update(remedies)


watch.WATCHERS["inbox"] = watch.Watcher(
    "DELIVERY lines for lane reports on either backend, and NOPULL once for an Orca Run it cannot pull, and "
    "again when what the owner can do changes, one of live Orca lanes or one that may hold a message no pull "
    "logged (from each batch a pull is handed, and from its last lane's retire, until a pull finds it empty "
    "or `steward inbox drain --drop <run>`); read them with `steward inbox drain`",
    {"inbox.delivery": "DELIVERY", "inbox.nopull": "NOPULL"},
    _tick,
    lambda *_: contextlib.closing(orcamessages.Spare()),
    leased=True,
    rests=lambda spare, leaving: not (leaving and spare.close()),  # which returns None: its holder is ended
    hastens=lambda spare: spare.logged,  # a holder from a batch its pull logged: the next pull waits at once
)
