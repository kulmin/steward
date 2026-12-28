"""`steward update` (#902): one update of the installed steward (`toolupdate.update`), with or without a
coordinator, and the user timer that runs it, which `install` places."""

from __future__ import annotations

import argparse
import contextlib
import os
import sys
from pathlib import Path

from steward import (
    dispatch,
    gitfetch,
    handoffchecks,
    log,
    safefiles,
    syncplan,
    syncrules,
    toolupdate,
    usertimer,
)
from steward.refusals import Refused, Written, parts

OFF = "update-off"  # in the `local/` of the checkout's project: `steward update off` holds until `on`
# What a run needs of the environment of the process that places the timer: PATH, on which the launcher,
# `install` and git find what they found then, as a service manager's own may hold only a Python too old for
# steward; and where that process finds the registry, Claude's and Syncthing's folders, which `install` uses
CARRIED = ("PATH", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "CLAUDE_CONFIG_DIR")
STAYS_OFF = "ok: placed no timer, as `steward update off` turned it off; `steward update on` turns it on"


def configure(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "action",
        nargs="?",
        choices=("on", "off"),
        help="place the user timer that runs `steward update` every 5 minutes, as `install` does, or remove"
        " it until `on`; without one, update now, as the timer does",
    )


def run(args: argparse.Namespace) -> int:
    try:
        usertimer.refuse_lane()
        line = {None: _update, "on": _on, "off": _off}[args.action]()
    except log.ERRORS as error:
        name = f"steward update {args.action}" if args.action else "steward update"
        print(log.inert(f"{name}: {log.recordable(*parts(error))}"), file=sys.stderr)
        return 1
    print(log.inert(log.recordable(Written(line))))
    return 0


def timer() -> usertimer.Timer:
    environ = {"PATH": os.defpath} | os.environ
    carried = (f"{name}={environ[name]}" for name in CARRIED if environ.get(name))
    argv = ("/usr/bin/env", *carried, *usertimer.RUN, _launcher(), "update")
    return usertimer.Timer(
        "steward-update", "steward update: follow its branch on origin", argv, "steward update"
    )


def arm() -> str:
    """`install`'s line, once it placed the timer, unless the user turned it off (then none stays, another
    checkout's neither), or one runs this checkout's steward already: so the `install` of an update the timer
    itself runs never places it anew, which on macOS would end that run half way."""
    try:
        usertimer.refuse_lane()
        said = STAYS_OFF if _is_off() else _kept()
        if _is_off():  # asked again, as an `off` may have come since
            disarm()
            return STAYS_OFF
        return said
    except (OSError, Refused) as error:
        said = log.recordable("note: no timer keeps steward up to date here: ", *parts(error))
        return log.inert(said)


def disarm() -> None:
    """`install`'s, from a checkout no timer moves: another checkout's goes, as the `install` of each of its
    updates would link `steward` to that one again."""
    with contextlib.suppress(OSError, Refused):
        usertimer.refuse_lane()
        if timer().left():
            timer().remove()


def followed() -> tuple[str, ...]:
    """Doctor's `tool` line: whether this checkout follows its branch without a coordinator, by its timer and
    how that timer's last run ended."""
    try:
        _, slug = handoffchecks.tool_checkout()
        if _is_off():
            with contextlib.suppress(Refused):  # where no service manager answers, nothing is known of one
                if timer().left():
                    said = "a timer is still here, though `steward update off` turned it off: run that again"
                    return "WARN", said
            return "OK", f"no timer updates {dispatch.CHECKOUT}, by choice: `steward update on` turns it on"
        if not _ours():
            raise Refused("no timer updates it: run `steward update on`")
        if timer().failed():
            agent = (  # steward's own repository needs no key
                "; where only this shell's ssh agent holds the key of origin, run "
                f"`{usertimer.passes('SSH_AUTH_SOCK')}` after each login, or give origin an HTTPS URL"
            )
            raise Refused(
                "its last update failed: run `steward update`, which says why; where that succeeds, `steward "
                "update on` has the timer find its programs and folders as this shell does, and a proxy that "
                "only this shell names goes into git's own setting, `git config --global http.proxy <URL>`"
                f"{agent if slug != gitfetch.STEWARD else ''}"
            )
    except log.ERRORS as error:
        return "WARN", f"{dispatch.CHECKOUT} may stay at an old version: ", *parts(error)
    return "OK", f"{dispatch.CHECKOUT} follows its branch on origin, by a timer"


def _launcher() -> str:
    return str(dispatch.CHECKOUT / "bin" / "steward")


def _ours() -> bool:
    files = timer().placed()
    return bool(files) and _launcher() in timer().programs(files)


def _mark() -> Path | None:
    """Where `OFF` is, None for a checkout in no project root, whose `install` places no timer."""
    root = syncplan.tool_root(syncrules.projects(os.environ))
    return safefiles.local_dir(root) / OFF if root else None


def _is_off() -> bool:
    return bool(mark := _mark()) and os.path.lexists(mark)


def _off() -> str:
    if mark := _mark():  # first, so an `install` under way places no timer after this one goes
        safefiles.replace(mark, "", top=mark.parent)
    return timer().remove()


def _on() -> str:
    handoffchecks.tool_checkout()  # refuses, with the layout, where no update moves the checkout
    if mark := _mark():
        mark.unlink(missing_ok=True)
    return _placed()


def _kept() -> str:
    with contextlib.suppress(Refused):  # one that is there and does not run is placed anew
        if _ours():
            return "ok: a timer keeps steward up to date"
    return _placed()


def _placed() -> str:
    timer().place()
    return "on: a timer keeps steward up to date; `steward update off` removes it"


def _update() -> str:
    return toolupdate.update(dispatch.CHECKOUT.parent.parent)[0]
