"""The host the tests of steward's user timers run on (`usertimer`): a fake systemd or launchd, and fake
notifiers. Each test file binds the fixture `host`."""

import os
import shlex
import sys
from pathlib import Path

import pytest
from systemfixtures import write_script

from steward import cli, doctor

HOST = sys.platform  # the real one, whatever a row fakes


class Host:
    """A host whose service manager and notifiers are fakes: each command they are given, in `calls`, and
    what the desktop was sent, in `shown`."""

    def __init__(self, home: Path, tmp: Path, monkeypatch, capsys):
        self.home, self.capsys = home, capsys
        self.ours, self.theirs = tmp / "shell", tmp / "manager"  # the caller's PATH, the timer's
        self.log, self.sent = tmp / "calls", tmp / "sent"
        self.units = home / ".config" / "systemd" / "user"  # where the user manager reads this user's units
        self.loaded = tmp / "loaded"  # what the service manager holds, by name
        for directory in (self.ours, self.theirs, self.loaded):
            directory.mkdir()
        monkeypatch.setenv("PATH", str(self.ours))
        monkeypatch.chdir(tmp)  # no project's

    def fake(self, where: Path, name: str, body: str = "") -> None:
        write_script(where / name, f'echo "{name} $*" >> "{self.log}"\n{body}')

    def notifier(self, where: Path, name: str, body: str = "") -> None:
        write_script(where / name, f'for last; do :; done; echo "$last" >> "{self.sent}"\n{body}')

    def systemd(self, refuses: str = "nothing", ended: int = 0) -> None:
        """Its user manager runs a command in its own environment, as a timer's, never in the caller's, and
        reads `$$` as `$` in each argument, but never in the program's path. It holds the units in `units`
        alone, and refuses the verb `refuses`; each unit's last run ended as `ended` says. It quotes a path
        with a space in a list. A row that fakes Linux skips on another system."""
        if sys.platform == "linux" != HOST:
            pytest.skip(f"systemd's timer runs steward itself, which is on {HOST} here, where none is")
        first = f"{self.units}.control"
        if " " in first:
            first = f'"{first}"'
        answers = rf"""units={shlex.quote(str(self.units))}; first={shlex.quote(first)}
        for named; do :; done; held="{self.loaded}/$named"
        case "$2" in
        {refuses}) echo "$2 refused" >&2; exit 1;;
        enable) : < "$units/$named" && : > "$held" || exit 1;;
        stop) /bin/rm "$held" 2>/dev/null || exit 5;;
        show) case "$3" in
            *=UnitPath) printf '%s\n' "$first /run/systemd/user.control /etc/systemd/user";;
            *=FragmentPath) shift 4; for unit; do /bin/ls "$units/$unit" 2>/dev/null; echo; done;;
            *=ExecMainStatus) echo {ended};;
            *) [ -e "$held" ] && echo active || echo inactive;;
            esac;;
        show-environment) echo "LANG=C"; echo "PATH=\$'{self.theirs}'";;
        esac"""
        self.fake(self.ours, "systemctl", answers)
        run = """while [ "${1#--}" != "$1" ]; do shift; done
        case "$1" in *\\$*) echo "Failed to find executable $1" >&2; exit 1;; esac
        for word; do shift; set -- "$@" "$(printf %s "$word" | /bin/sed 's/[$][$]/$/g')"; done\n"""
        run += f'exec /usr/bin/env -i HOME="$HOME" PATH="{self.theirs}" "$@"'
        self.fake(self.ours, "systemd-run", run)
        self.fake(self.theirs, "busctl")
        self.notifier(self.theirs, "notify-send")

    def launchd(self, refuses: str = "nothing", exit_code: int = 0) -> None:
        """It holds each agent it was given under its label, and one that runs at its load has ended. At each
        look at the test's agent it keeps what it holds then, which is what a kill of `on` there leaves."""
        self.fake(
            self.ours,
            "launchctl",
            f"""name="${{2##*/}}"; held="{self.loaded}/$name"
            case "$1 $2" in
            {refuses}*) echo "$1 refused" >&2; exit 1;;
            bootstrap*) /bin/cp "$3" "{self.loaded}/$(/usr/bin/basename "$3" .plist)";;
            bootout*) /bin/rm "$held" 2>/dev/null || exit 3;;
            print*/steward-*)
                [ -e "$held" ] || {{ echo "Could not find service \\"$name\\" in domain" >&2; exit 113; }}
                case "$name" in *-test) /bin/cp -r "{self.loaded}" "{self.loaded}-killed";; esac
                echo "	last exit code = {exit_code}";;
            esac""",
        )

    def alarm(self, action: str) -> tuple[int, str]:
        return self.steward("alarm", action)

    def steward(self, *argv: str) -> tuple[int, str]:
        code = cli.main([*argv])
        out, err = self.capsys.readouterr()
        return code, out + err

    def calls(self) -> list[str]:
        calls = self.log.read_text().splitlines() if self.log.exists() else []
        self.log.unlink(missing_ok=True)
        return calls

    def shown(self) -> list[str]:
        return self.sent.read_text().splitlines() if self.sent.exists() else []

    def doctor(self, name: str) -> list[tuple[str, str]]:
        checks = doctor.diagnose(None, dict(os.environ), Path.cwd())["checks"]
        return [(check["status"], check["detail"]) for check in checks if check["name"] == name]


@pytest.fixture
def host(isolated_env, tmp_path, monkeypatch, capsys):
    return Host(isolated_env, tmp_path, monkeypatch, capsys)
