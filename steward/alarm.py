"""`steward alarm on|off|status|test` (#594): the user timer that runs bare `steward alarm`
(`doctor.run_alarm`, #545) outside every coordinator's session, and the desktop notification it raises."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Mapping
from pathlib import Path

from steward import dispatch, log
from steward.dispatch import Refused, Written

TIMER = "steward-alarm"  # the systemd units' name, the launchd agent's label
EVERY = 5 * 60  # seconds between the timer's runs
# What the timer runs: this Python, as launchd's PATH finds an older one
ARGV = (sys.executable, str(dispatch.CHECKOUT / "bin" / "steward"), "alarm")
ANSWER = 30  # seconds at most for a command, a notifier among them
WAIT = 100  # and for the timer's test run, whose launcher may wait 60 before the notifier starts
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
        from steward import doctor  # which imports this module

        return doctor.run_alarm(args)
    try:
        code, line = {"on": _on, "off": _off, "status": _status, "test": _test}[args.action](os.environ)
    except (OSError, Refused) as error:
        said = log.recordable(*dispatch.parts(error))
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
        _call(*notifier, title, body)
    except Refused as error:
        raise Refused(f"{error}; {ALLOW if darwin else REFUSED}") from error


def placed(environ: Mapping[str, str]) -> list[Path]:
    """The timer's files that are there, whoever placed them (`install --timer` did before #594)."""
    return [path for path in _files(environ) if path.exists()]


def fault() -> str | None:
    """Why the placed timer raises no notification, or None, found without raising one: on Linux it asks the
    notification service, which `notify-send` would start too, for its name, in the user manager's
    environment, which the timer's runs have. On macOS only whether the timer is loaded can be told."""
    try:
        if sys.platform == "darwin":
            _call("launchctl", "print", f"{_domain()}/{TIMER}")
        else:
            _call("systemctl", "--user", "is-active", f"{TIMER}.timer")
    except Refused as error:
        return f"its timer does not run ({error}): run `steward alarm on`"
    if sys.platform == "darwin":
        return None
    try:
        theirs = json.loads(_call("systemctl", "--user", "show-environment", "--output=json"))
        if not shutil.which(NOTIFY_SEND[0], path=theirs.get("PATH", os.defpath)):
            return MISSING
        path = f"/{SERVICE.replace('.', '/')}"
        _call("busctl", "--user", "call", SERVICE, path, SERVICE, "GetServerInformation", environ=theirs)
    except (Refused, ValueError) as error:
        return f"{error}; {REFUSED}"
    return None


def _on(environ: Mapping[str, str]) -> tuple[int, str]:
    """Place the timer, over one placed before, and have the service manager run `steward alarm test` once, as
    it runs the timer's own. Nothing is written where no service manager answers. A failed test leaves the
    timer, which notifies once what it names is fixed."""
    _reach()
    files, failed = _files(environ), None
    if sys.platform == "darwin":
        ((path, agent),) = files.items()
        try:  # launchd runs only what a plist holds, so this one holds the test first
            _load(path, plistlib.dumps({**plistlib.loads(agent), **_program("test"), "RunAtLoad": True}))
            _tested()
        except Refused as error:
            failed = error
        finally:
            _load(path, agent)
        hint = f"; if none appeared, {ALLOW}"
    else:
        for path, content in files.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        _call("systemctl", "--user", "daemon-reload")
        _call("systemctl", "--user", "enable", "--now", f"{TIMER}.timer")
        ran = [word.replace("$", "$$") for word in (*ARGV, "test")]  # systemd reads `$` variables there too
        try:
            _call("systemd-run", "--user", "--quiet", "--collect", "--wait", "--pipe", *ran, wait=WAIT)
        except Refused as error:
            failed = error
        hint = ""
    if failed:
        raise Refused(f"the timer is placed, but its test notification failed: {failed}") from failed
    return 0, f"on: {', '.join(map(str, files))}; it sent a test notification{hint}"


def _off(environ: Mapping[str, str]) -> tuple[int, str]:
    files = placed(environ)
    if not files:
        return 0, "off: no timer was placed"
    _reach()
    if sys.platform == "darwin":
        stop = ("launchctl", "bootout", f"{_domain()}/{TIMER}")
    else:
        stop = ("systemctl", "--user", "disable", "--now", f"{TIMER}.timer")
    with contextlib.suppress(Refused):  # when it is not loaded
        _call(*stop)
    for path in files:
        path.unlink()
    if sys.platform != "darwin":
        _call("systemctl", "--user", "daemon-reload")
    return 0, f"off: removed {', '.join(map(str, files))}"


def _status(environ: Mapping[str, str]) -> tuple[int, str]:
    """0 only where the timer runs and, as far as `fault` can tell, notifies."""
    files = placed(environ)
    if not files:
        return 1, "off: `steward alarm on` turns it on"
    why = fault()
    where = ", ".join(map(str, files))
    return (1, f"placed, but it cannot notify: {why} ({where})") if why else (0, f"on: {where}")


def _test(environ: Mapping[str, str]) -> tuple[int, str]:
    notify("steward: the alarm works", "steward notifies here when a project's coordinator looks down")
    return 0, "sent a test notification"


def _files(environ: Mapping[str, str]) -> dict[Path, bytes]:
    """The timer's files and what each holds: systemd user units on Linux, a launchd agent on macOS."""
    home = Path(environ.get("HOME") or os.path.expanduser("~"))
    if sys.platform == "darwin":
        agent = {"Label": TIMER, **_program(), "StartInterval": EVERY}
        return {home / "Library" / "LaunchAgents" / f"{TIMER}.plist": plistlib.dumps(agent)}
    units = Path(environ.get("XDG_CONFIG_HOME") or home / ".config") / "systemd" / "user"
    about = "[Unit]\nDescription=steward alarm: notify when a project's coordinator looks down\n\n"
    service = f"{about}[Service]\nType=oneshot\nExecStart={' '.join(map(_quoted, ARGV))}\n"
    every = f"{about}[Timer]\nOnStartupSec={EVERY}\nOnUnitActiveSec={EVERY}\n\n"
    every += "[Install]\nWantedBy=timers.target\n"
    return {units / f"{TIMER}.service": os.fsencode(service), units / f"{TIMER}.timer": every.encode()}


def _program(*action: str) -> dict[str, list[str]]:
    return {"ProgramArguments": [*ARGV, *action]}


def _quoted(word: str) -> str:
    """`word` as one argument of a systemd unit's ExecStart, which reads `%` specifiers and `$` variables."""
    escaped = word.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$")
    return f'"{escaped}"'


def _domain() -> str:
    return f"gui/{os.getuid()}"


def _reach() -> None:
    """Refuse where this user's service manager, which is to run the timer, does not answer."""
    darwin = sys.platform == "darwin"
    try:
        _call(*(("launchctl", "print", _domain()) if darwin else ("systemctl", "--user", "show-environment")))
    except Refused as error:
        fix = "sign in at this Mac's desktop" if darwin else "log in as this user, not through sudo or su"
        manager = "launchd session" if darwin else "systemd user manager"
        raise Refused(f"no {manager} of this user answers, so no timer can run ({error}): {fix}") from error


def _load(path: Path, agent: bytes) -> None:
    """Have launchd hold `agent`, written at `path`, in place of the one it holds."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(agent)
    with contextlib.suppress(Refused):  # when none is loaded
        _call("launchctl", "bootout", f"{_domain()}/{TIMER}")
    _call("launchctl", "bootstrap", _domain(), str(path))


def _tested() -> None:
    """Wait for the test run of the agent launchd just loaded; Refused when it failed."""
    deadline = time.monotonic() + WAIT
    while time.monotonic() < deadline:
        ended = re.search(r"last exit code = (\d+)", _call("launchctl", "print", f"{_domain()}/{TIMER}"))
        if ended and ended[1] == "0":
            return
        if ended:
            raise Refused(f"launchd's run of it exited with {ended[1]}; {ALLOW}")
        time.sleep(0.2)
    raise Refused(f"launchd's run of it did not end within {WAIT} s")


def _call(*argv: str, environ: Mapping[str, str] | None = None, wait: int = ANSWER) -> str:
    """The command's stdout; Refused, with what it said, when it is missing, fails or hangs."""
    try:
        ran = subprocess.run(
            argv, capture_output=True, text=True, errors="replace", timeout=wait, env=environ
        )
    except (OSError, subprocess.SubprocessError) as error:
        why = error.strerror if isinstance(error, OSError) else f"no answer within {wait} s"
        raise Refused(f"{argv[0]}: {why}") from error
    if ran.returncode:
        said = " ".join((ran.stderr.strip() or ran.stdout.strip()).split())
        raise Refused(f"{argv[0]}: {said or f'exit {ran.returncode}'}")
    return ran.stdout
