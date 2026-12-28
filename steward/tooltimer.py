"""`steward update` (#902): one update of the installed steward (`toolupdate.update`), with or without a
coordinator, and the user timer that runs it, which `install` places."""

from __future__ import annotations

import argparse
import contextlib
import os
import sys

from steward import dispatch, handoffchecks, log, toolupdate, usertimer
from steward.refusals import Refused, Written, parts


def configure(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "action",
        nargs="?",
        choices=("on", "off"),
        help="place the user timer that runs `steward update` every 5 minutes, as `install` does, or remove"
        " it, until `install` runs again; without one, update now, as the timer does",
    )


def run(args: argparse.Namespace) -> int:
    try:
        usertimer.refuse_lane()
        line = {None: _update, "on": _on, "off": timer().remove}[args.action]()
    except log.ERRORS as error:
        name = f"steward update {args.action}" if args.action else "steward update"
        print(log.inert(f"{name}: {log.recordable(*parts(error))}"), file=sys.stderr)
        return 1
    print(log.inert(log.recordable(Written(line))))
    return 0


def timer() -> usertimer.Timer:
    """Its runs get the PATH of the process that places it, on which the launcher, `install` and git find
    what they found then: a service manager's own may hold only a Python too old for steward."""
    argv = ("/usr/bin/env", f"PATH={os.environ.get('PATH', os.defpath)}", _launcher(), "update")
    return usertimer.Timer(
        "steward-update", "steward update: follow its branch on origin", argv, "steward update"
    )


def arm() -> str:
    """`install`'s line, once it placed the timer, unless one runs this checkout's steward already: so the
    `install` of an update the timer itself runs never places it anew, which on macOS would end that run half
    way."""
    try:
        usertimer.refuse_lane()
        with contextlib.suppress(Refused):
            if _ours():
                return "ok: a timer keeps steward up to date"
        return _on()
    except (OSError, Refused) as error:
        said = log.recordable("note: no timer keeps steward up to date here: ", *parts(error))
        return log.inert(said)


def disarm() -> None:
    """`install`'s, from a checkout no update moves: another checkout's timer goes, as the `install` of each
    of its updates would link `steward` to that one again."""
    with contextlib.suppress(OSError, Refused):
        usertimer.refuse_lane()
        if timer().placed():
            timer().remove()


def followed() -> tuple[str, ...]:
    """Doctor's `tool` line: whether this checkout follows its branch without a coordinator, by its timer and
    how that timer's last run ended."""
    try:
        handoffchecks.tool_checkout()
        if not _ours():
            raise Refused("no timer updates it: run `steward update on`")
        if timer().failed():
            raise Refused(
                "its last update failed: run `steward update`, which says why; where that succeeds, `steward "
                "update on` has the timer find its programs as this shell does"
            )
    except log.ERRORS as error:
        return "WARN", f"{dispatch.CHECKOUT} may stay at an old version: ", *parts(error)
    return "OK", f"{dispatch.CHECKOUT} follows its branch on origin, by a timer"


def _launcher() -> str:
    return str(dispatch.CHECKOUT / "bin" / "steward")


def _ours() -> bool:
    files = timer().placed()
    return bool(files) and _launcher() in timer().programs(files)


def _on() -> str:
    timer().place()
    return "on: a timer keeps steward up to date; `steward update off` removes it"


def _update() -> str:
    return toolupdate.update(dispatch.CHECKOUT.parent.parent)[0]
