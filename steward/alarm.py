"""`steward alarm on|off|status|test` (#594): the user timer that runs bare `steward alarm`
(`doctor.run_alarm`, #545) outside every coordinator's session, and the desktop notification it raises."""

from __future__ import annotations

import argparse
import contextlib
import os
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
import time
from collections.abc import Mapping
from pathlib import Path
from xml.parsers.expat import ExpatError

from steward import dispatch, environment, log
from steward.dispatch import Refused, Written

TIMER = "steward-alarm"  # the systemd units' name, the launchd agent's label
EVERY = 5 * 60  # seconds between the timer's runs
# What the timer runs: this Python, as launchd's PATH finds an older one, and as an argument of `env`, as
# systemd runs no program whose own path holds a `$`, a quote or a backslash
ARGV = ("/usr/bin/env", sys.executable, str(dispatch.CHECKOUT / "bin" / "steward"), "alarm")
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
AGAIN = "run `steward alarm on`"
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
    # Not `Path.exists`, which raises PermissionError under a folder it cannot search before Python 3.14
    return [path for path in _files(environ) if os.path.exists(path)]


def fault(environ: Mapping[str, str]) -> str | None:
    """Why the placed timer raises no notification, or None, found without raising one: whether it runs, and
    whether the programs it names are there, as a checkout moves and a Python is upgraded away. On Linux it
    also asks the notification service, which `notify-send` would start too, for its name, in the user
    manager's environment, which the timer's runs have."""
    try:
        if not _loaded():
            return f"its timer does not run: {AGAIN}"
    except Refused as error:
        return f"whether its timer runs cannot be told: {error}"
    darwin = sys.platform == "darwin"
    try:
        held = next(iter(_files(environ))).read_bytes()
        if darwin:
            argv = plistlib.loads(held)["ProgramArguments"]
        else:
            line = os.fsdecode(held).partition("\nExecStart=")[2].partition("\n")[0]
            argv = [word.replace("%%", "%").replace("$$", "$") for word in shlex.split(line)]
    except (OSError, ValueError, LookupError, ExpatError) as error:
        return f"what its timer runs cannot be read ({error}): {AGAIN}"
    programs = [word for word in argv if word.startswith("/")]
    gone = [path for path in programs if not os.path.exists(path)]
    if gone or not programs:
        return f"its timer runs {', '.join(gone) or 'nothing'}, which is not there: {AGAIN}"
    if darwin:
        return None
    try:
        theirs = {}
        for line in _call("systemctl", "--user", "show-environment").splitlines():
            name, _, value = line.partition("=")
            if value.startswith("$'"):  # how systemd prints a value with a space or another special character
                value = value[2:-1].encode("latin-1", "backslashreplace").decode("unicode_escape", "replace")
            theirs[name] = value
        if not shutil.which(NOTIFY_SEND[0], path=theirs.get("PATH", os.defpath)):
            return f"it cannot notify: {MISSING}"
        path = f"/{SERVICE.replace('.', '/')}"
        _call("busctl", "--user", "call", SERVICE, path, SERVICE, "GetServerInformation", environ=theirs)
    except Refused as error:
        return f"it cannot notify: {error}; {REFUSED}"
    return None


def _on(environ: Mapping[str, str]) -> tuple[int, str]:
    """Place the timer, over one placed before, and have the service manager run `steward alarm test` once, as
    it runs the timer's own. Nothing is written where no service manager answers. A failed test leaves the
    timer, which notifies once what it names is fixed."""
    role, _, why = environment.role(environ, Path.cwd(), None, {})
    if role == "lane":
        refused = "refused: the timer is the host's, and a lane's worktree, which it may name, goes away ("
        raise dispatch.Refusal(refused, *why, ")")
    _loaded()
    files, hint = _files(environ), ""
    if sys.platform == "darwin":
        ((path, agent),) = files.items()
        _load(path, agent)
        hint = f"; if none appeared, {ALLOW}"
    else:
        for path, content in files.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        _call("systemctl", "--user", "daemon-reload")
        _call("systemctl", "--user", "enable", "--now", f"{TIMER}.timer")
    try:
        _try(environ)
    except Refused as error:
        raise Refused(f"the timer is placed, but its test notification failed: {error}") from error
    code, said = _status(environ)
    return code, f"{said}; it sent a test notification{hint}"


def _off(environ: Mapping[str, str]) -> tuple[int, str]:
    """Stop the timer by its name, wherever its files are, and remove those here once it is stopped."""
    files, ran, said = placed(environ), _loaded(), ""
    if sys.platform == "darwin":
        _unload(_spare(environ))  # a killed `on` leaves it
        stops = [("launchctl", "bootout", f"{_domain()}/{TIMER}")]
    else:
        stops = [("systemctl", "--user", verb, f"{TIMER}.timer") for verb in ("disable", "stop")]
    for stop in stops:
        try:
            _call(*stop)
        except Refused as error:  # also when none is loaded, so what is loaded afterwards decides
            said = f" ({error})"
    if _loaded():
        raise Refused(f"the timer still runs{said}: run `steward alarm off` again")
    for path in files:
        path.unlink()
    if sys.platform != "darwin":
        _call("systemctl", "--user", "daemon-reload")
    if files:
        return 0, f"off: removed {', '.join(map(str, files))}"
    return 0, f"off: {'stopped a timer that has no file here' if ran else 'no timer was placed'}"


def _status(environ: Mapping[str, str]) -> tuple[int, str]:
    """0 only where the timer runs and, as far as `fault` can tell, notifies."""
    files = placed(environ)
    if not files:
        if _loaded():
            return 1, "a timer runs that has no file here: `steward alarm off` stops it"
        return 1, "off: `steward alarm on` turns it on"
    why = fault(environ)
    where = ", ".join(map(str, files))
    return (1, f"placed, but {why} ({where})") if why else (0, f"on: {where}")


def _test(environ: Mapping[str, str]) -> tuple[int, str]:
    notify("steward: the alarm works", "steward notifies here when a project's coordinator looks down")
    return 0, "sent a test notification"


def _files(environ: Mapping[str, str]) -> dict[Path, bytes]:
    """The timer's files and what each holds: systemd user units on Linux, a launchd agent on macOS."""
    home = Path(environ.get("HOME") or os.path.expanduser("~"))
    if sys.platform == "darwin":
        agent = {"Label": TIMER, "ProgramArguments": [*ARGV], "StartInterval": EVERY}
        return {home / "Library" / "LaunchAgents" / f"{TIMER}.plist": plistlib.dumps(agent)}
    units = Path(environ.get("XDG_CONFIG_HOME") or home / ".config") / "systemd" / "user"
    about = "[Unit]\nDescription=steward alarm: notify when a project's coordinator looks down\n\n"
    service = f"{about}[Service]\nType=oneshot\nExecStart={' '.join(map(_quoted, ARGV))}\n"
    every = f"{about}[Timer]\nOnStartupSec={EVERY}\nOnUnitActiveSec={EVERY}\n\n"
    every += "[Install]\nWantedBy=timers.target\n"
    return {units / f"{TIMER}.service": os.fsencode(service), units / f"{TIMER}.timer": every.encode()}


def _quoted(word: str) -> str:
    """`word` as one argument of a systemd unit's ExecStart, which reads `%` specifiers and `$` variables."""
    escaped = word.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$")
    return f'"{escaped}"'


def _domain() -> str:
    return f"gui/{os.getuid()}"


def _loaded() -> bool:
    """Whether this user's service manager, asked by the timer's name, runs it; Refused where none answers."""
    darwin = sys.platform == "darwin"
    asked = ("systemctl", "--user", "show", "--property=ActiveState", "--value", f"{TIMER}.timer")
    try:
        state = _call(*(("launchctl", "print", _domain()) if darwin else asked))
    except Refused as error:
        fix = "sign in at this Mac's desktop" if darwin else "log in as this user, not through sudo or su"
        manager = "launchd session" if darwin else "systemd user manager"
        raise Refused(f"no {manager} of this user answers here ({error}): {fix}") from error
    if not darwin:
        return state.strip() == "active"
    try:
        _call("launchctl", "print", f"{_domain()}/{TIMER}")
    except Refused as error:
        if "Could not find service" not in str(error):
            raise
        return False
    return True


def _load(path: Path, agent: bytes) -> None:
    """Have launchd hold `agent`, written at `path`, whose stem is its label, in place of the one it holds."""
    _unload(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(agent)
    _call("launchctl", "bootstrap", _domain(), str(path))


def _unload(path: Path) -> None:
    with contextlib.suppress(Refused):  # when it is not loaded
        _call("launchctl", "bootout", f"{_domain()}/{path.stem}")
    path.unlink(missing_ok=True)


def _spare(environ: Mapping[str, str]) -> Path:
    """The plist of the test's own agent, in a folder launchd loads nothing from at a login."""
    home = Path(environ.get("HOME") or os.path.expanduser("~"))
    return home / "Library" / "Caches" / f"{TIMER}-test.plist"


def _try(environ: Mapping[str, str]) -> None:
    """Have the service manager run `steward alarm test` once, as it runs the timer's own, and wait for it;
    Refused when it failed. On macOS that is an agent of its own, which runs at its load and never again, so
    one a killed `on` leaves does nothing more, and the next `on` or `off` removes it."""
    argv = [*ARGV, "test"]
    if sys.platform != "darwin":
        ran = [word.replace("$", "$$") for word in argv]  # systemd reads `$` variables there too
        _call("systemd-run", "--user", "--quiet", "--collect", "--wait", "--pipe", *ran, wait=WAIT)
        return
    spare, deadline = _spare(environ), time.monotonic() + WAIT
    try:
        once = {"Label": spare.stem, "ProgramArguments": argv, "RunAtLoad": True}
        _load(spare, plistlib.dumps(once))
        while time.monotonic() < deadline:
            held = _call("launchctl", "print", f"{_domain()}/{spare.stem}")
            if ended := re.search(r"last exit code = (\d+)", held):
                if ended[1] != "0":
                    raise Refused(f"launchd's run of it exited with {ended[1]}; {ALLOW}")
                return
            time.sleep(0.2)
        raise Refused(f"launchd's run of it did not end within {WAIT} s")
    finally:
        _unload(spare)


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
