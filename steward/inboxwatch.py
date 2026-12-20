"""`steward watch inbox`: a DELIVERY line for each delivery (`inbox.deliver`), and NOPULL for an Orca Run
this watcher cannot pull."""

from __future__ import annotations

import contextlib
from pathlib import Path

from steward import events, inbox, log, orcamessages, renewal, watch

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
        unpulled, remedies, answered = inbox.deliver(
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
