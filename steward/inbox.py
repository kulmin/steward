"""Lane reports reach the coordinator as deliveries, which `steward inbox drain` prints (`inboxcmd`) and
`steward watch inbox` announces (`inboxwatch`).

An inbox entry is a lane's `lane.done`, `lane.ask` or `lane.escalation`, an `inbox.message`: a message in
the coordinator's Orca mailbox that is none of these, or an `inbox.line`: a watcher's line that `steward
watch --wake` delivers to a Codex coordinator on Orca (`wake`). The Orca backend first pulls its mailbox into
the log (DESIGN §2), so both backends deliver the same entries. A delivery (`inbox.delivery`) groups the
entries no earlier delivery holds, and stays pending until `inbox drain --ack <delivery>` acknowledges it
(`inbox.acked`): the coordinator acknowledges only what it processed, so a delivery that lands meanwhile is
drained again. An ack retires each lane whose `lane.done` it acknowledges, as `steward lane retire` does.
Delivery is at least once; the coordinator skips a delivery id it has already handled.

Here: the pull of the coordinator's Orca Runs and the grouping into deliveries (`deliver`), a watcher's line
for a Codex root (`wake`), and the Runs a pull must still read (`kept`); `inboxlog` reads the entries and
deliveries back.
"""

from __future__ import annotations

import contextlib
import functools
import json
import sqlite3
import sys
import time
from collections.abc import Mapping
from pathlib import Path

from steward import (
    cache,
    clock,
    events,
    inboxlog,
    lanerecord,
    lanes,
    locks,
    log,
    orca,
    orcamessages,
    orcaworkers,
    safefiles,
    shapes,
    watch,
)
from steward.orca import said
from steward.orcabackend import OrcaBackend, cut
from steward.refusals import Marked, Refusal, Written

WAKE_TRIES = 3  # times `wake` sends a line's wake that Orca refuses before it gives it up
WAKE_PAUSE = 1.0  # seconds between them
KEPT = "inbox.kept"  # the Runs `kept`; not `.json`, which names a watcher's file here (`cache`)


def deliver(
    root: Path,
    environ: Mapping[str, str],
    *,
    actor: str,
    pull: bool = True,
    interval: float = 0.0,
    spare: orcamessages.Spare | None = None,
) -> tuple[dict[str, tuple[str, ...]], dict[str, str], set[str] | None]:
    """Pull the coordinator's Orca mailbox into the log (`_pull`; a watcher's, given its `interval`, waits
    until the log holds an entry to deliver), then group the entries no delivery holds into deliveries. Each
    step under its own lock, so two pulls never log one message twice and a watcher and a drain never deliver
    one entry twice. A pull that does not wait (a drain's) leaves the pull to one under way, so a drain never
    waits for a watcher's pull, which may wait for minutes. Returns why this process cannot pull, by Run (or,
    for a drain's pull, why it holds a batch it read), as a refusal's parts, the remedy that text names, by
    Run, and the Runs whose pull was refused, None when no pull was answered."""
    directory, local = cache.monitors_dir(root), safefiles.local_dir(root)
    unpulled: dict[str, tuple[str, ...]] = {}
    remedies: dict[str, str] = {}
    refused = None
    if pull:
        wait = None if interval else 0
        pulls = "steward cannot take the inbox's pull lock, so it pulls no Orca mailbox"
        with locks.locked(directory / "inbox.pull.lock", top=local, timeout=wait, cause=pulls) as alone:
            if alone:
                unpulled, remedies, refused = _pull(root, environ, interval, spare)
    delivers = "steward cannot take the inbox's delivery lock, so it delivers nothing"
    with locks.locked(directory / "inbox.deliver.lock", top=local, cause=delivers):
        fresh = inboxlog.fresh(root)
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
    return unpulled, remedies, refused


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
) -> tuple[dict[str, tuple[str, ...]], dict[str, str], set[str] | None]:
    """Pull the Run, of those live Orca lanes recorded at their start (`lanerecord.orca_runs`) and those
    `kept`, that this process's terminal coordinates, whatever `dispatch.backend` or the ORCA_* variables say:
    Orca gives a Run only to its coordinator's terminal, which this process is when its ORCA_TERMINAL_HANDLE
    names that terminal (a tmux started there inherits it), and refuses any other caller, so no other mailbox
    is ever read. Lanes record several Runs once the coordinator moved terminals and got a new Run. With no
    such Run there is nothing to pull, as a plain lane's reports are events already. Returns, by Run, why it
    is not pulled (Orca's refusal, or the Run this terminal coordinates) or, for a drain, why it holds a batch
    it read (a watcher's next pull logs that quietly), the remedy that text names (`cannot_pull`), and the
    Runs whose pull was refused (a lone one whoever coordinates it, of several none that Orca says another
    terminal does), or None when Orca did not answer."""
    runs = lanerecord.orca_runs(lanerecord.records(root), kept(root))
    if not runs:
        return {}, {}, set()
    unpulled: dict[str, tuple[str, ...]] = {}
    refused: set[str] | None = set()
    mine = coordinated = held = None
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
            held = OrcaBackend(root, environ).inbox(
                mine, interval, lambda: bool(inboxlog.fresh(root)), marks, spare
            )
    except orca.Unanswered as error:  # the next pull asks again; what the log holds is still delivered
        print(
            log.shown(f"steward: the Orca inbox: {log.recordable(*said(error))}"),
            file=sys.stderr,
            flush=True,
        )
        refused = None
    except orca.OrcaError as error:  # Orca refused this terminal the Run, or no Orca CLI is here
        refused = runs.keys() - unpulled.keys()
        unpulled |= dict.fromkeys(refused, said(error))
        if len(runs) == 1:  # any error refuses it, so its remedy hangs on whose it is, as beside other Runs
            with contextlib.suppress(orca.OrcaError):
                coordinated = orcaworkers.current_run(environ, pull=True)
    cannot = {run: cannot_pull(run, runs[run], why, coordinated) for run, why in unpulled.items()}
    remedies = {run: _remedy(run, runs[run], coordinated) for run in unpulled}
    if held and not interval:  # a command says what it held
        later = Marked(("a later pull asks Orca for its batch again, as ", *held))
        cannot[mine] = later.then(" (drain again)")
    return cannot, remedies, refused


def kept(root: Path) -> set[str]:
    """The Runs that may hold a message no pull logged: a Run is kept from each batch a pull of it is
    handed (`orcainbox.OrcaInbox.inbox`), and from the retire that ends its last live lane on this host, once
    that lane's agent is stopped (`lanerun.retire`), until a pull of it is handed none or the owner drops it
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
    (`lanerecord.orca_runs`), or, for a kept Run with none, what the owner can do (`_remedy`), given the Run
    Orca says this terminal coordinates (`mine`, None when it did not say); only then what Orca said, behind
    the markers `why` holds (`said`, `coordinates`), `Written`, so `log.recordable` withholds it and keeps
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
    (`mine`), a pull, as `inboxcmd._drop` refuses there; in any other, once that one is closed, a drop.
    Nothing for a Run of live lanes, whose last retire keeps it."""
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


def _type(row: sqlite3.Row) -> str:
    if row["kind"] == "inbox.line":
        return "line"
    return inboxlog.TYPES.get(row["kind"]) or str(lanes.event_data(row).get("type"))
