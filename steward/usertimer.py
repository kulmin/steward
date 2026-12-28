"""The user timers steward places on this host, each a `Timer`: systemd units on Linux, a launchd agent on
macOS, which run a command of steward's every few minutes, outside every session (`alarm`, `tooltimer`)."""

from __future__ import annotations

import contextlib
import os
import plistlib
import re
import shlex
import subprocess
import sys
from pathlib import Path
from typing import NamedTuple
from xml.parsers.expat import ExpatError

from steward import environment
from steward.project import working_dir
from steward.refusals import Refusal, Refused

# Runs the words after it, whatever their paths hold, which neither a unit's first word can (systemd refuses a
# program whose path has a `$` or a quote) nor `env`'s (it takes one with a `=` for a variable)
RUN = ("/bin/sh", "-c", 'exec "$0" "$@"')
DOMAIN = f"gui/{os.getuid()}"  # where launchd holds this user's agents
EVERY = 5 * 60  # seconds between a timer's runs
ANSWER = 30  # seconds at most for a command


class Timer(NamedTuple):
    name: str  # the systemd units' name, the launchd agent's label
    about: str  # what systemd shows of it
    argv: tuple[str, ...]  # `RUN` before a program not of the system's
    command: str  # of steward's, whose `on` places it and whose `off` removes it

    def placed(self) -> list[Path]:
        """The timer's files that are there, whoever placed them (`install --timer` did before #594): on Linux
        those the user manager holds, whatever folder this shell's environment names."""
        units = f"{self.name}.service", f"{self.name}.timer"
        held = self.files() if sys.platform == "darwin" else show("FragmentPath", *units).splitlines()
        return [Path(path) for path in held if os.path.exists(path)]

    def left(self) -> bool:
        """Whether anything of it is here: a file, or a timer that runs with none."""
        return bool(self.placed()) or self.loaded()

    def programs(self, files: list[Path]) -> list[str]:
        """The absolute paths among the arguments of what the timer `placed` found runs; Refused, with the
        step, where it does not run, or one of them is not there."""
        again = f"run `{self.command} on`"
        if not self.loaded():
            raise Refused(f"its timer does not run: {again}")
        try:
            held = files[0].read_bytes()
            if sys.platform == "darwin":
                argv = plistlib.loads(held)["ProgramArguments"]
            else:
                line = os.fsdecode(held).partition("\nExecStart=")[2].partition("\n")[0]
                argv = [_unquoted(word) for word in shlex.split(line)]
        except (OSError, ValueError, LookupError, ExpatError) as error:
            raise Refused(f"what its timer runs cannot be read ({error}): {again}") from error
        programs = [word for word in argv if word.startswith("/")]
        gone = [path for path in programs if not os.path.exists(path)]
        if gone or not programs:
            raise Refused(f"its timer runs {', '.join(gone) or 'nothing'}, which is not there: {again}")
        return programs

    def place(self) -> None:
        """Place the timer, over one placed before. Nothing is written where no service manager answers."""
        files = self.files()
        if sys.platform == "darwin":
            self.loaded()
            ((path, agent),) = files.items()
            load(path, agent)
            return
        for path, content in files.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        call("systemctl", "--user", "daemon-reload")
        call("systemctl", "--user", "enable", "--now", f"{self.name}.timer")

    def remove(self) -> str:
        """Stop the timer by its name, wherever its files are, and remove those here once it is stopped; what
        it did."""
        files, ran, said = self.placed(), self.loaded(), ""
        if sys.platform == "darwin":
            stops = [("launchctl", "bootout", f"{DOMAIN}/{self.name}")]
        else:
            stops = [("systemctl", "--user", verb, f"{self.name}.timer") for verb in ("disable", "stop")]
        for stop in stops:
            try:
                call(*stop)
            except Refused as error:  # also when none is loaded, so what is loaded afterwards decides
                said = f" ({error})"
        if self.loaded():
            raise Refused(f"the timer still runs{said}: run `{self.command} off` again")
        for path in files:
            path.unlink()
        if sys.platform != "darwin":
            call("systemctl", "--user", "daemon-reload")
        if files:
            return f"off: removed {', '.join(map(str, files))}"
        return f"off: {'stopped a timer that has no file here' if ran else 'no timer was placed'}"

    def failed(self) -> bool:
        """Whether the timer's last run that ended failed, as the service manager holds it."""
        if sys.platform != "darwin":
            return show("ExecMainStatus", f"{self.name}.service").strip() not in ("", "0")
        ended = re.search(r"last exit code = (\d+)", call("launchctl", "print", f"{DOMAIN}/{self.name}"))
        return bool(ended) and ended[1] != "0"

    def files(self) -> dict[Path, bytes]:
        """What `place` places and where: a launchd agent on macOS, and on Linux systemd user units, in the
        folder of the user's own that the user manager says it reads."""
        if sys.platform == "darwin":
            agent = {"Label": self.name, "ProgramArguments": [*self.argv], "StartInterval": EVERY}
            return {Path.home() / "Library" / "LaunchAgents" / f"{self.name}.plist": plist(agent)}
        said = show(
            "UnitPath"
        ).strip()  # its first path is beside that folder, in quotes where it has a space
        first = said.split('"')[1] if said.startswith('"') else said.split(" ")[0]
        # or it is escaped
        if not re.fullmatch(r"""[^"'\\`$\x00-\x1f\x7f-\x9f]*/systemd/user\.control""", first):
            raise Refused(f"steward cannot place the timer in a folder systemd names like this: {first!r}")
        units = Path(first).with_suffix("")
        about = f"[Unit]\nDescription={self.about}\n\n"
        service = f"{about}[Service]\nType=oneshot\nExecStart={' '.join(map(_quoted, self.argv))}\n"
        every = f"{about}[Timer]\nOnStartupSec={EVERY}\nOnUnitActiveSec={EVERY}\n\n"
        every += "[Install]\nWantedBy=timers.target\n"
        named = {f"{self.name}.service": os.fsencode(service), f"{self.name}.timer": every.encode()}
        return {units / name: content for name, content in named.items()}

    def loaded(self) -> bool:
        """Whether this user's service manager, asked by the timer's name, runs it."""
        if sys.platform != "darwin":
            return show("ActiveState", f"{self.name}.timer").strip() == "active"
        _ask("launchctl", "print", DOMAIN)
        try:
            call("launchctl", "print", f"{DOMAIN}/{self.name}")
        except Refused as error:
            if "Could not find service" not in str(error):
                raise
            return False
        return True


def refuse_lane() -> None:
    role, _, why = environment.role(os.environ, working_dir(), None, {})
    if role == "lane":
        raise Refusal("refused: the timer is the host's, not a lane's (", *why, ")")


def show(name: str, *units: str) -> str:
    """The property `name` of each of `units`, or of the user manager itself."""
    return _ask("systemctl", "--user", "show", f"--property={name}", "--value", *units)


def plist(agent: dict) -> bytes:
    """The file launchd reads `agent` from: binary, as an XML one holds no control character."""
    return plistlib.dumps(agent, fmt=plistlib.FMT_BINARY)


def passes(name: str) -> str:
    """The command by which this shell gives its variable `name` to the timers' runs, until the next login."""
    if sys.platform == "darwin":
        return f'launchctl setenv {name} "${name}"'
    return f"systemctl --user import-environment {name}"


def load(path: Path, agent: bytes) -> None:
    """Have launchd hold `agent`, written at `path`, whose stem is its label, in place of the one it holds."""
    unload(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(agent)
    call("launchctl", "bootstrap", DOMAIN, str(path))


def unload(path: Path) -> None:
    with contextlib.suppress(Refused):  # when it is not loaded
        call("launchctl", "bootout", f"{DOMAIN}/{path.stem}")
    path.unlink(missing_ok=True)


def call(*argv: str, environ: dict[str, str] | None = None, wait: int = ANSWER) -> str:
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


def _quoted(word: str) -> str:
    """`word` as one argument of a systemd unit's ExecStart, which reads `%` specifiers, `$` variables and C's
    escapes, by which a control character, a line break too, stays on the line."""
    escaped = re.sub(r'[\\"\x00-\x1f\x7f]', lambda found: f"\\x{ord(found[0]):02x}", word)
    return f'"{escaped.replace("%", "%%").replace("$", "$$")}"'


def _unquoted(word: str) -> str:
    """`_quoted`'s word again, as `shlex` split it."""
    plain = word.replace("%%", "%").replace("$$", "$")
    return re.sub(r"\\x([0-9a-f]{2})", lambda found: chr(int(found[1], 16)), plain)


def _ask(*argv: str) -> str:
    """What this user's service manager answers; Refused where none does."""
    try:
        return call(*argv)
    except Refused as error:
        fix = "log in as this user, on a Mac at its desktop, not through sudo or su"
        raise Refused(f"no service manager of this user answers here ({error}): {fix}") from error
