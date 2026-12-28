"""`steward alarm on|off|status|test` (#594): the user timer that runs bare `steward alarm`
(`alarmcheck.run`, #545) outside every coordinator's session, and the desktop notification it raises."""

from __future__ import annotations

import argparse
import os
import plistlib
import re
import shutil
import sys
import time
from pathlib import Path

from steward import dispatch, log, refusals, usertimer
from steward.refusals import Refused, Written

TIMER = usertimer.Timer(
    "steward-alarm",
    "steward alarm: notify when a project's coordinator looks down",
    # This Python, as launchd's PATH finds an older one
    ("/usr/bin/env", sys.executable, str(dispatch.CHECKOUT / "bin" / "steward"), "alarm"),
    "steward alarm",
)
WAIT = 100  # seconds at most for the timer's test run, whose launcher may wait 60 before the notifier starts
# The notifiers, which take a title and a body. AppleScript reads its arguments as text, never as script
NOTIFY = (
    "osascript",
    "-e",
    "on run argv",
    "-e",
    "display notification (item 2 of argv) with title (item 1 of argv)",
    "-e",
    "end run",
)
NOTIFY_SEND = ("notify-send", "--app-name=steward")
SERVICE = "org.freedesktop.Notifications"  # what `notify-send` talks to
MISSING = (
    "notify-send is not on the PATH: install the package `libnotify-bin` (Debian, Ubuntu) or `libnotify`"
    " (Fedora, Arch)"
)
REFUSED = "it shows only in a desktop session of this user with a notification service, not on a plain server"
ALLOW = "allow notifications for Script Editor in System Settings > Notifications"


def configure(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "action",
        nargs="?",
        choices=("on", "off", "status", "test"),
        help="place the user timer that runs `steward alarm` every 5 minutes and send a test notification"
        " through it, remove it, say whether it is on and can notify, or send a test notification from here;"
        " without one, check the projects now, as the timer does",
    )


def run(args: argparse.Namespace) -> int:
    if not args.action:
        from steward import alarmcheck  # which imports this module

        return alarmcheck.run(args)
    try:
        if args.action in ("on", "off"):
            usertimer.refuse_lane()
        code, line = {"on": _on, "off": _off, "status": _status, "test": _test}[args.action]()
    except (OSError, Refused) as error:
        said = log.recordable(*refusals.parts(error))
        print(log.inert(f"steward alarm {args.action}: {said}"), file=sys.stderr)
        return 1
    print(log.inert(log.recordable(Written(line))))
    return code


def notify(title: str, body: str) -> None:
    """Raise a desktop notification; Refused, naming what to do, when the notifier is missing or fails."""
    darwin = sys.platform == "darwin"
    notifier = NOTIFY if darwin else NOTIFY_SEND
    if not shutil.which(notifier[0]):
        raise Refused("osascript, a part of macOS, is not on PATH: add /usr/bin" if darwin else MISSING)
    try:
        usertimer.call(*notifier, title, body)
    except Refused as error:
        raise Refused(f"{error}; {ALLOW if darwin else REFUSED}") from error


def fault(files: list[Path]) -> str | None:
    """Why the timer `placed` found raises no notification, or None, found without raising one: whether it
    runs and the programs it names are there, and on Linux whether the notification service, which
    `notify-send` would start too, answers in the user manager's environment, which the timer's runs have."""
    try:
        TIMER.programs(files)
    except Refused as error:
        return str(error)
    if sys.platform == "darwin":
        return None
    try:
        theirs = {}
        for line in usertimer.call("systemctl", "--user", "show-environment").splitlines():
            name, _, value = line.partition("=")
            theirs[name] = value[2:-1] if value.startswith("$'") else value  # so it prints one with a space
        if not shutil.which(NOTIFY_SEND[0], path=theirs.get("PATH", os.defpath)):
            return f"it cannot notify: {MISSING}"
        path = f"/{SERVICE.replace('.', '/')}"
        usertimer.call(
            "busctl", "--user", "call", SERVICE, path, SERVICE, "GetServerInformation", environ=theirs
        )
    except Refused as error:
        return f"it cannot notify: {error}; {REFUSED}"
    return None


def _on() -> tuple[int, str]:
    """Place the timer and have the service manager run `steward alarm test` once, as it runs the timer's own.
    A failed test leaves the timer, which notifies once what it names is fixed."""
    TIMER.place()
    try:
        _try()
    except Refused as error:
        raise Refused(f"the timer is placed, but its test notification failed: {error}") from error
    code, said = _status()
    hint = f"; if none appeared, {ALLOW}" if sys.platform == "darwin" else ""
    return code, f"{said}; it sent a test notification{hint}"


def _off() -> tuple[int, str]:
    if sys.platform == "darwin":
        usertimer.unload(_spare())  # a killed `on` leaves it
    return 0, TIMER.remove()


def _status() -> tuple[int, str]:
    """0 only where the timer runs and, as far as `fault` can tell, notifies."""
    files = TIMER.placed()
    if not files:
        runs = "a timer runs that has no file here: `steward alarm off` stops it"
        return 1, runs if TIMER.loaded() else "off: `steward alarm on` turns it on"
    why = fault(files)
    where = ", ".join(map(str, files))
    return (1, f"placed, but {why} ({where})") if why else (0, f"on: {where}")


def _test() -> tuple[int, str]:
    notify("steward: the alarm works", "steward notifies here when a project's coordinator looks down")
    return 0, "sent a test notification"


def _spare() -> Path:
    """The plist of the test's own agent, in a folder launchd loads nothing from at a login."""
    return Path.home() / "Library" / "Caches" / f"{TIMER.name}-test.plist"


def _try() -> None:
    """Have the service manager run `steward alarm test` once, as it runs the timer's own, and wait for it;
    Refused when it failed. On macOS that is an agent of its own, which runs at its load and never again, so
    one a killed `on` leaves does nothing more, and the next `on` or `off` removes it."""
    argv = [*TIMER.argv, "test"]
    if sys.platform != "darwin":
        ran = [word.replace("$", "$$") for word in argv]  # systemd reads `$` variables there too
        usertimer.call("systemd-run", "--user", "--quiet", "--collect", "--wait", "--pipe", *ran, wait=WAIT)
        return
    spare, deadline = _spare(), time.monotonic() + WAIT
    try:
        once = {"Label": spare.stem, "ProgramArguments": argv, "RunAtLoad": True}
        usertimer.load(spare, plistlib.dumps(once))
        while time.monotonic() < deadline:
            held = usertimer.call("launchctl", "print", f"{usertimer.DOMAIN}/{spare.stem}")
            if ended := re.search(r"last exit code = (\d+)", held):
                if ended[1] != "0":
                    raise Refused(f"launchd's run of it exited with {ended[1]}; {ALLOW}")
                return
            time.sleep(0.2)
        raise Refused(f"launchd's run of it did not end within {WAIT} s")
    finally:
        usertimer.unload(spare)
