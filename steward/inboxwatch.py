"""`steward watch inbox`: a DELIVERY line for each delivery (`inbox.deliver`), and NOPULL for an Orca Run
this watcher cannot pull."""

from __future__ import annotations

import contextlib
from pathlib import Path

from steward import events, inbox, log, orca, orcamessages, renewal, watch

# The Runs this watcher said it cannot pull, and still cannot, with their remedy
_SAID: dict[str, str] = renewal.KEPT.setdefault("nopull", {})
# The ticks in a row that refused each Run's pull: counted, as time that passes with no tick (a sleep, a
# restart) says nothing of a refusal (#783)
_REFUSED: dict[str, int] = {}
LASTS = round(orca.GAP / watch.INTERVAL)  # of them make a refusal a lasting one: past a restart of Orca's app
# The remedy's end once it lasts, so `_SAID` holds over a renewal that this was said
STEP = (
    "; every pull of it is refused, so messages may wait there: stop the inbox watcher (`kill` the pid in "
    "`local/monitors/inbox.json`), as a drain leaves the pull to it, then run `steward inbox drain` in the "
    "terminal that coordinates it, which logs them or says why not, then arm the watcher again, as doctor's "
    "`watchers` line says"
)


def _tick(
    root: Path, environ: dict[str, str], interval: float, spare: orcamessages.Spare | None = None, *_
) -> None:
    """Deliver, and say in the log (`inbox.nopull`) why this watcher cannot pull a Run, once per Run and
    remedy until a pull Orca answered leaves it out: Orca's refusal names a new request each time, and doctor
    says why, but a Run whose last lane retired is then kept, with a remedy of its own (#153). A refusal that
    lasts for LASTS ticks in a row gets one of its own too, STEP, so it is said though a passing one was
    (#783); a pull Orca did not answer neither counts nor starts the count again. The holder of
    the Run the last tick left (`orcamessages.check`) it closes, unless its own pull started one, which holds
    the Run until the next tick. When that pull logged all the batch that started it, the next tick starts at
    once (`hastens`), as no waiter would hold the Run through the rest of its interval but that holder, which
    the first message that lands wakes (#634). A tick whose pull holds its batch rests its interval, as a
    failed tick does (`watch.attempt`), so the next pull, which asks Orca for that batch again, comes one
    interval later, as before, the holder holding the Run meanwhile."""
    held = spare and spare.at
    try:
        unpulled, remedies, refused = inbox.deliver(
            root, environ, actor="monitor:inbox", interval=interval, spare=spare
        )
    finally:
        if spare and spare.at == held:
            spare.close()
    if refused is not None:
        ticks = {run: _REFUSED.get(run, 0) + 1 for run in refused}
        _REFUSED.clear()
        _REFUSED.update(ticks)
    for run, why in unpulled.items():
        # one said to last before a renewal, which starts the count again, still lasts
        if _REFUSED.get(run, 0) >= LASTS or (run in _REFUSED and _SAID.get(run, "").endswith(STEP)):
            why, remedies[run] = why.then(STEP), remedies[run] + STEP
        if _SAID.get(run) != remedies[run]:
            data = {"text": log.recordable(*why)}  # which may hold what Orca said
            events.append(
                root, "inbox.nopull", actor="monitor:inbox", subject=f"run:{run}", data=data, environ=environ
            )
    if refused is not None:
        _SAID.clear()
    _SAID.update(remedies)


watch.WATCHERS["inbox"] = watch.Watcher(
    "DELIVERY lines for lane reports on either backend, and NOPULL once for an Orca Run it cannot pull, and "
    "again when what the owner can do changes or its refusal lasts for minutes, one of live Orca lanes or "
    "one that may hold a message no pull logged (from each batch a pull is handed, and from its last lane's "
    "retire, until a pull finds it empty or `steward inbox drain --drop <run>`); read them with `steward "
    "inbox drain`",
    {"inbox.delivery": "DELIVERY", "inbox.nopull": "NOPULL"},
    _tick,
    lambda *_: contextlib.closing(orcamessages.Spare()),
    leased=True,
    rests=lambda spare, leaving: not (leaving and spare.close()),  # which returns None: its holder is ended
    hastens=lambda spare: spare.logged,  # a holder from a batch its pull logged: the next pull waits at once
)
