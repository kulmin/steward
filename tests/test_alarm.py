import os
import plistlib
import sys
from pathlib import Path

import pytest
from helpers import CHECKOUT, write_script

from steward import alarm, cli, doctor

LAUNCHER = CHECKOUT / "bin" / "steward"
LIBNOTIFY = "install the package `libnotify-bin` (Debian, Ubuntu)"


class Host:
    """A host whose service manager and notifiers are fakes: each command they are given, in `calls`, and
    what the desktop was sent, in `shown`."""

    def __init__(self, home: Path, tmp: Path, monkeypatch, capsys):
        self.home, self.capsys = home, capsys
        self.ours, self.theirs = tmp / "shell", tmp / "manager"  # the caller's PATH, the timer's
        self.log, self.sent = tmp / "calls", tmp / "sent"
        for directory in (self.ours, self.theirs):
            directory.mkdir()
        monkeypatch.setenv("PATH", str(self.ours))
        monkeypatch.chdir(tmp)  # no project's

    def fake(self, where: Path, name: str, body: str = "") -> None:
        write_script(where / name, f'echo "{name} $*" >> "{self.log}"\n{body}')

    def notifier(self, where: Path, name: str, body: str = "") -> None:
        write_script(where / name, f'for last; do :; done; echo "$last" >> "{self.sent}"\n{body}')

    def systemd(self) -> None:
        """Its user manager runs a command in its own environment, as a timer's, never in the caller's."""
        theirs = f'{{"PATH":"{self.theirs}"}}'
        self.fake(self.ours, "systemctl", f"case \"$*\" in *json) echo '{theirs}';; esac")
        run = 'while [ "${1#--}" != "$1" ]; do shift; done\n'
        run += f'exec /usr/bin/env -i HOME="$HOME" PATH="{self.theirs}" "$@"'
        self.fake(self.ours, "systemd-run", run)
        self.fake(self.theirs, "busctl")
        self.notifier(self.theirs, "notify-send")

    def alarm(self, action: str) -> tuple[int, str]:
        code = cli.main(["alarm", action])
        out, err = self.capsys.readouterr()
        return code, out + err

    def calls(self) -> list[str]:
        calls = self.log.read_text().splitlines() if self.log.exists() else []
        self.log.unlink(missing_ok=True)
        return calls

    def shown(self) -> list[str]:
        return self.sent.read_text().splitlines() if self.sent.exists() else []

    def doctor(self) -> list[tuple[str, str]]:
        checks = doctor.diagnose(None, dict(os.environ), Path.cwd())["checks"]
        return [(check["status"], check["detail"]) for check in checks if check["name"] == "alarm"]


@pytest.fixture
def host(isolated_env, tmp_path, monkeypatch, capsys):
    return Host(isolated_env, tmp_path, monkeypatch, capsys)


def test_linux_places_tests_and_removes_the_systemd_timer_over_one_install_placed(host, monkeypatch):
    # #545, #594: the same units `install --timer` placed, so a host's old one is replaced and removed
    monkeypatch.setattr(sys, "platform", "linux")
    host.systemd()
    units = host.home / ".config" / "systemd" / "user"
    service, timer = units / "steward-alarm.service", units / "steward-alarm.timer"
    assert host.alarm("status") == (1, "off: `steward alarm on` turns it on\n")
    assert host.alarm("off") == (0, "off: no timer was placed\n")
    assert host.doctor() == [] and host.calls() == []
    units.mkdir(parents=True)
    service.write_text("[Service]\nExecStart=/an/older/checkout\n")
    timer.write_text("[Timer]\n")
    assert host.alarm("status") == (0, f"on: {service}, {timer}\n")
    host.calls()
    assert host.alarm("on") == (0, f"on: {service}, {timer}; it sent a test notification\n")
    ran = f"{sys.executable} {LAUNCHER} alarm test"
    assert host.calls() == [
        "systemctl --user show-environment",
        "systemctl --user daemon-reload",
        "systemctl --user enable --now steward-alarm.timer",
        f"systemd-run --user --quiet --collect --wait --pipe {ran}",
    ]
    assert len(host.shown()) == 1
    about = "[Unit]\nDescription=steward alarm: notify when a project's coordinator looks down\n\n"
    argv = f'"{sys.executable}" "{LAUNCHER}" "alarm"'
    assert service.read_text() == f"{about}[Service]\nType=oneshot\nExecStart={argv}\n"
    assert timer.read_text() == (
        f"{about}[Timer]\nOnStartupSec=300\nOnUnitActiveSec=300\n\n[Install]\nWantedBy=timers.target\n"
    )
    assert host.doctor() == [("OK", "its timer runs and can notify the desktop")]
    assert len(host.shown()) == 1  # doctor and status show nothing
    host.calls()
    assert host.alarm("off") == (0, f"off: removed {service}, {timer}\n")
    assert host.calls() == [
        "systemctl --user show-environment",
        "systemctl --user disable --now steward-alarm.timer",
        "systemctl --user daemon-reload",
    ]
    assert os.listdir(units) == []


@pytest.mark.parametrize("state", ["no notifier", "no notification service", "stopped"])
def test_linux_says_when_a_placed_timer_cannot_notify(host, monkeypatch, state):
    monkeypatch.setattr(sys, "platform", "linux")
    host.systemd()
    if state == "no notifier":  # the caller's shell has one, where the timer's environment has none
        (host.theirs / "notify-send").unlink()
        host.notifier(host.ours, "notify-send")
        says = LIBNOTIFY
    elif state == "no notification service":  # a plain server
        refusal = "echo 'org.freedesktop.Notifications was not provided' >&2; exit 1"
        host.notifier(host.theirs, "notify-send", refusal)
        host.fake(host.theirs, "busctl", refusal)
        says = "was not provided; it shows only in a desktop session"
    if state != "stopped":
        code, said = host.alarm("on")
        assert (
            code == 1 and "the timer is placed, but its test notification failed: " in said and says in said
        )
    else:
        assert host.alarm("on")[0] == 0
        host.fake(host.ours, "systemctl", 'case "$*" in *is-active*) echo inactive; exit 3;; esac')
        says = "its timer does not run (systemctl: inactive): run `steward alarm on`"
    code, said = host.alarm("status")
    assert code == 1 and said.startswith("placed, but it cannot notify: ") and says in said
    ((status, detail),) = host.doctor()
    assert status == "WARN" and says in detail


@pytest.mark.parametrize("platform", ["linux", "darwin"])
@pytest.mark.parametrize("manager", ["missing", "refuses"])
def test_a_host_whose_service_manager_does_not_answer_is_told_so_and_gets_no_file(
    host, monkeypatch, platform, manager
):
    monkeypatch.setattr(sys, "platform", platform)
    if manager == "refuses":
        for name in ("systemctl", "launchctl"):
            host.fake(host.ours, name, "echo 'Failed to connect to bus' >&2; exit 1")
    before = sorted(host.home.rglob("*"))
    code, said = host.alarm("on")
    assert code == 1 and said.startswith("steward alarm on: no ") and said.count("\n") == 1
    assert "so no timer can run" in said
    assert sorted(host.home.rglob("*")) == before


@pytest.mark.parametrize("exit_code", [0, 1])
def test_macos_places_tests_and_removes_the_launchd_agent(host, monkeypatch, exit_code):
    # Faked: launchd holds the plist it was last given, and one that runs at its load has ended
    monkeypatch.setattr(sys, "platform", "darwin")
    loaded = host.ours.parent / "loaded"
    host.fake(
        host.ours,
        "launchctl",
        f"""case "$1 $2" in
        bootstrap*) /bin/cat "$3" >> "{loaded}"; echo "<!-- end -->" >> "{loaded}";;
        *steward-alarm) [ -e "{loaded}" ] || exit 113; echo "	last exit code = {exit_code}";;
        esac""",
    )
    domain = f"gui/{os.getuid()}"
    plist = host.home / "Library" / "LaunchAgents" / "steward-alarm.plist"
    code, said = host.alarm("on")
    load = [f"launchctl bootout {domain}/steward-alarm", f"launchctl bootstrap {domain} {plist}"]
    asked = f"launchctl print {domain}/steward-alarm"
    assert host.calls() == [f"launchctl print {domain}", *load, asked, *load]
    assert code == exit_code and "Script Editor in System Settings > Notifications" in said
    assert ("its test notification failed" in said) == bool(exit_code)
    agent = {
        "Label": "steward-alarm",
        "ProgramArguments": [sys.executable, str(LAUNCHER), "alarm"],
        "StartInterval": 300,
    }
    held = [plistlib.loads(each.encode()) for each in loaded.read_text().split("<!-- end -->\n")[:-1]]
    test = {**agent, "ProgramArguments": [*agent["ProgramArguments"], "test"], "RunAtLoad": True}
    assert held == [test, agent]
    assert plistlib.loads(plist.read_bytes()) == agent
    assert host.alarm("status") == (0, f"on: {plist}\n")
    assert host.doctor() == []  # nothing changes there
    host.calls()
    assert host.alarm("off") == (0, f"off: removed {plist}\n")
    assert host.calls() == [f"launchctl print {domain}", load[0]]
    assert not plist.exists()


def test_macos_sends_the_test_notification_through_osascript_and_says_when_it_fails(host, monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    host.notifier(host.ours, "osascript")
    assert host.alarm("test") == (0, "sent a test notification\n")
    assert len(host.shown()) == 1
    host.notifier(host.ours, "osascript", "echo 'execution error' >&2; exit 1")
    failed = f"steward alarm test: osascript: execution error; {alarm.ALLOW}\n"
    assert host.alarm("test") == (1, failed)
