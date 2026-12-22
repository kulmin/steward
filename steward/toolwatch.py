"""`steward watch tool`: step 1 of `steward resume` (`toolupdate.update`) alone, again and again, while a
root coordinates here (#585), or once after each start of a lane for another machine (`hostedlogin`, #803),
and in the log why the tool cannot follow its branch on origin, once per state."""

from __future__ import annotations

import contextlib
import time
from pathlib import Path

from steward import (
    clock,
    config,
    dispatch,
    events,
    handoffchecks,
    log,
    owngit,
    renewal,
    secretclient,
    toolupdate,
    watch,
)
from steward.refusals import Marked, Refused, Written, parts

LASTING = 3600  # seconds `watch tool` tries again before it says what keeps failing


# `since`: when (`time.monotonic`) the tries that fail for now began
_FAILING: dict[str, float] = renewal.KEPT.setdefault("failing", {})


def _tick(root: Path, environ: dict[str, str], *_) -> None:
    attempt(root, environ, LASTING)


def attempt(root: Path, environ: dict[str, str], lasting: int = 0) -> None:
    """Update the tool (`toolupdate.update`), and say in the log why it cannot be (`tool.stuck`), once per
    state until it holds origin's commit and is installed again (`tool.updated`), whatever fails between: by
    the log, so a watcher started again says nothing twice. A state is the checkout's HEAD, when its code was
    written, if that was tried, and steward's own words, which name the commit tried on origin: never what git
    or a trial said, which may differ each time. What the next try may find gone, any error but a refusal, is
    a line on stderr, as any failed tick's, until it has lasted `lasting` seconds, none for a try that no
    other follows: then it is said so too, whatever it is. First, the vault's agent ends once it runs older
    code, where the OS keyring starts it anew (`secretclient.renew`)."""
    try:  # an update's code reaches the vault's agent too (#664)
        secretclient.renew(root, environ)
    except Exception as error:  # which ends no watcher: doctor's `secret.agent` line says what is left
        watch.say("secret", error, "tool")
    told = watch.told(root, environ, "tool")
    written = 0
    try:
        said, changed, installs = toolupdate.update(root, output=2)  # stdout holds only the watcher's lines
        if changed:  # maybe by a hand, which nothing tried
            written = sum(renewal.changed() or ())  # another number after each save
            fix = "undo or correct the change there; if only the hand-over is missing, start the root again"
            toolupdate.tried(dispatch.CHECKOUT, f"in {dispatch.CHECKOUT}", fix)
    except Exception as error:  # of any kind, as a commit may hold anything: none ends this watcher
        why = Marked(parts(error))
        if isinstance(error, (Refused, config.ConfigError)) and not isinstance(error, renewal.Later):
            _FAILING.clear()  # origin answered
        elif lasting and time.monotonic() < _FAILING.setdefault("since", time.monotonic()) + lasting:
            watch.say("tool", error, "tool")
            return
        else:
            span = f" for {clock.span(lasting)}" if lasting else ""
            stays = (
                f"{dispatch.CHECKOUT}, the tool's own checkout, could not be updated{span}, so this host may "
                "run old code; clear what stops it",
            )
            why = Marked(stays).marked("The last try said", *map(Written, why))
        head = ""
        with contextlib.suppress(*watch.ERRORS):  # none where the tool has no checkout steward may ask
            shown = ("rev-parse", "HEAD", "--symbolic-full-name", "HEAD")  # its commit, and its branch
            head = owngit.source_git(handoffchecks.tool_checkout()[0], *shown, check=False)
        cause = log.fitted(Written(head), f" {written}: ", *why.split()[0])
        if cause in told:
            return
        kind, data = "tool.stuck", {"cause": cause, "text": log.fitted(*why)}
    else:
        _FAILING.clear()
        if not (installs or told):
            return
        kind, data = "tool.updated", {"text": said}
    who = {"actor": "monitor:tool", "subject": f"tool:{dispatch.CHECKOUT.name}"}
    events.append(root, kind, **who, data=data, environ=environ, inline=("cause",))


watch.WATCHERS["tool"] = watch.Watcher(
    "TOOL once when steward's own checkout cannot follow its branch on origin, with the fix; else it "
    "fast-forwards the checkout and runs its install, and the watchers and the relay go on with the new code",
    {"tool.stuck": "TOOL"},
    _tick,
    interval=300.0,
)
