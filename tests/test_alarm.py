import os
import plistlib
import shlex
import sys
from pathlib import Path

import pytest
from helpers import CHECKOUT
from systemfixtures import write_script

from steward import alarm, cli, doctor

LAUNCHER = CHECKOUT / "bin" / "steward"
HOST = sys.platform  # the real one, whatever a row fakes
LIBNOTIFY = "install the package `libnotify-bin` (Debian, Ubuntu)"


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

    def systemd(self, refuses: str = "nothing") -> None:
        """Its user manager runs a command in its own environment, as a timer's, never in the caller's, and
        reads `$$` as `$` in each argument, but never in the program's path. It holds the units in `units`
        alone, and refuses the verb `refuses`. It quotes a path with a space in a list. A row that fakes
        Linux skips on another system."""
        if sys.platform == "linux" != HOST:
            pytest.skip(f"systemd's timer runs steward itself, which is on {HOST} here, where none is")
        timer = self.loaded / "steward-alarm.timer"
        first = f"{self.units}.control"
        if " " in first:
            first = f'"{first}"'
        answers = rf"""units={shlex.quote(str(self.units))}; first={shlex.quote(first)}
        case "$2" in
        {refuses}) echo "$2 refused" >&2; exit 1;;
        enable) : < "$units/{timer.name}" && : > "{timer}" || exit 1;;
        stop) /bin/rm "{timer}" 2>/dev/null || exit 5;;
        show) case "$3" in
            *=UnitPath) printf '%s\n' "$first /run/systemd/user.control /etc/systemd/user";;
            *=FragmentPath) shift 4; for unit; do /bin/ls "$units/$unit" 2>/dev/null; echo; done;;
            *) [ -e "{timer}" ] && echo active || echo inactive;;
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
            print*/steward-alarm*)
                [ -e "$held" ] || {{ echo "Could not find service \\"$name\\" in domain" >&2; exit 113; }}
                [ "$name" = steward-alarm ] || /bin/cp -r "{self.loaded}" "{self.loaded}-killed"
                echo "	last exit code = {exit_code}";;
            esac""",
        )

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
    units = host.units
    service, timer = units / "steward-alarm.service", units / "steward-alarm.timer"
    assert host.alarm("status") == (1, "off: `steward alarm on` turns it on\n")
    assert host.alarm("off") == (0, "off: no timer was placed\n")
    assert host.doctor() == []
    units.mkdir(parents=True)
    service.write_text(f'[Service]\nExecStart="{sys.executable}" "{LAUNCHER}" "alarm"\n')
    timer.write_text("[Timer]\n")
    (host.loaded / timer.name).touch()
    assert host.alarm("status") == (0, f"on: {service}, {timer}\n")
    host.calls()
    assert host.alarm("on") == (0, f"on: {service}, {timer}; it sent a test notification\n")
    ran = f"/usr/bin/env {sys.executable} {LAUNCHER} alarm test"
    assert host.calls()[1:4] == [
        "systemctl --user daemon-reload",
        "systemctl --user enable --now steward-alarm.timer",
        f"systemd-run --user --quiet --collect --wait --pipe {ran}",
    ]
    assert len(host.shown()) == 1
    about = "[Unit]\nDescription=steward alarm: notify when a project's coordinator looks down\n\n"
    argv = f'"/usr/bin/env" "{sys.executable}" "{LAUNCHER}" "alarm"'
    assert service.read_text() == f"{about}[Service]\nType=oneshot\nExecStart={argv}\n"
    assert timer.read_text() == (
        f"{about}[Timer]\nOnStartupSec=300\nOnUnitActiveSec=300\n\n[Install]\nWantedBy=timers.target\n"
    )
    assert host.doctor() == [("OK", "its timer runs and can notify")]
    assert len(host.shown()) == 1  # doctor and status show nothing
    assert host.alarm("off") == (0, f"off: removed {service}, {timer}\n")
    done = {"systemctl --user disable steward-alarm.timer", "systemctl --user daemon-reload"}
    assert done <= set(host.calls()) and os.listdir(units) == os.listdir(host.loaded) == []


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
        (host.loaded / "steward-alarm.timer").unlink()
        says = "its timer does not run: run `steward alarm on`"
    code, said = host.alarm("status")
    assert code == 1 and said.startswith("placed, but ") and says in said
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
    for action in ("on", "off", "status"):
        code, said = host.alarm(action)
        assert code == 1 and said.startswith(f"steward alarm {action}: no ") and said.count("\n") == 1
    assert host.doctor() == []
    assert sorted(host.home.rglob("*")) == before


@pytest.mark.parametrize("exit_code", [0, 1])
def test_macos_places_tests_and_removes_the_launchd_agent(host, monkeypatch, exit_code):
    monkeypatch.setattr(sys, "platform", "darwin")
    host.launchd(exit_code=exit_code)
    plist = host.home / "Library" / "LaunchAgents" / "steward-alarm.plist"
    spare = host.home / "Library" / "Caches" / "steward-alarm-test.plist"
    code, said = host.alarm("on")
    assert code == exit_code and "Script Editor in System Settings > Notifications" in said
    assert ("its test notification failed" in said) == bool(exit_code)
    argv = ["/usr/bin/env", sys.executable, str(LAUNCHER), "alarm"]
    agent = {"Label": "steward-alarm", "ProgramArguments": argv, "StartInterval": 300}
    test = {"Label": "steward-alarm-test", "ProgramArguments": [*argv, "test"], "RunAtLoad": True}
    # A kill during the test leaves the timer's own agent whole, and the test's, which never runs again
    killed = {
        path.name: plistlib.loads(path.read_bytes()) for path in Path(f"{host.loaded}-killed").iterdir()
    }
    assert killed == {"steward-alarm": agent, "steward-alarm-test": test}
    assert os.listdir(host.loaded) == ["steward-alarm"] and not spare.exists()
    assert plistlib.loads(plist.read_bytes()) == agent
    assert host.alarm("status") == (0, f"on: {plist}\n")
    assert host.doctor() == []  # nothing changes there
    for left in (host.loaded / spare.stem, spare):
        left.write_bytes(plistlib.dumps(test))
    assert host.alarm("off") == (0, f"off: removed {plist}\n")
    assert os.listdir(host.loaded) == [] and not plist.exists() and not spare.exists()


@pytest.mark.parametrize("platform", ["linux", "darwin"])
@pytest.mark.parametrize("gone", ["python", "checkout"])
def test_a_timer_whose_program_is_gone_is_not_on(host, monkeypatch, platform, gone):
    monkeypatch.setattr(sys, "platform", platform)
    host.systemd()
    host.launchd()
    path = host.home / gone  # a versioned Python upgraded away, or a moved checkout
    path.symlink_to(sys.executable if gone == "python" else LAUNCHER)
    argv = ("/usr/bin/env", path, LAUNCHER) if gone == "python" else ("/usr/bin/env", sys.executable, path)
    monkeypatch.setattr(alarm, "ARGV", (*map(str, argv), "alarm"))
    assert host.alarm("on")[0] == 0
    path.unlink()
    says = f"its timer runs {path}, which is not there: run `steward alarm on`"
    code, said = host.alarm("status")
    assert code == 1 and said.startswith(f"placed, but {says}")
    assert host.doctor() == ([("WARN", says)] if platform == "linux" else [])


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_off_says_removed_only_once_nothing_is_loaded(host, monkeypatch, platform):
    monkeypatch.setattr(sys, "platform", platform)
    host.systemd()
    host.launchd()
    assert host.alarm("on")[0] == 0
    files = alarm.placed()
    host.systemd(refuses="stop")
    host.launchd(refuses="bootout")
    code, said = host.alarm("off")
    assert (
        code == 1 and "the timer still runs (" in said and " refused): run `steward alarm off` again" in said
    )
    assert alarm.placed() == files and host.alarm("status")[0] == 0
    host.systemd()
    host.launchd()
    for path in files:  # by hand
        path.unlink()
    assert host.alarm("status") == (1, "a timer runs that has no file here: `steward alarm off` stops it\n")
    assert host.alarm("off") == (0, "off: stopped a timer that has no file here\n")
    assert os.listdir(host.loaded) == []


def test_linux_runs_a_python_whose_path_systemd_takes_as_no_program(host, monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    host.systemd()
    python = host.home / "a $b\"c'd\\e%f" / "python"
    python.parent.mkdir()
    python.symlink_to(sys.executable)
    monkeypatch.setattr(alarm, "ARGV", tuple(str(python) if w == sys.executable else w for w in alarm.ARGV))
    code, said = host.alarm("on")
    assert code == 0 and len(host.shown()) == 1, said
    assert host.alarm("status")[0] == 0  # it reads the path back from the unit


@pytest.mark.parametrize("config", [".config", "a (b)"])
def test_linux_judges_and_places_the_units_its_manager_reads_whatever_the_shell_names(
    host, monkeypatch, config
):
    monkeypatch.setattr(sys, "platform", "linux")
    host.units = host.home / config / "systemd" / "user"
    host.systemd()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(host.home / "other"))  # which the manager does not have
    service, timer = host.units / "steward-alarm.service", host.units / "steward-alarm.timer"
    assert host.alarm("on") == (0, f"on: {service}, {timer}; it sent a test notification\n")
    service.write_text('[Service]\nExecStart="/gone/python"\n')
    says = "its timer runs /gone/python, which is not there: run `steward alarm on`"
    assert host.alarm("status") == (1, f"placed, but {says} ({service}, {timer})\n")
    assert host.doctor() == [("WARN", says)]
    assert host.alarm("on")[0] == 0 and "/gone/python" not in service.read_text()
    assert host.alarm("off") == (0, f"off: removed {service}, {timer}\n")
    assert os.listdir(host.units) == [] and not (host.home / "other").exists()


@pytest.mark.parametrize(
    "answer",
    [
        "",
        "[unprintable] /etc/systemd/user",  # systemd 245, for a space
        *(f"~/{name}/systemd/user.control" for name in ("o'b", 'a"b', "a\\b", "a$b", "a`b", "a\x01b")),
        r'"~/a\tb/systemd/user.control" /etc/systemd/user',  # since 246, for a tab
        r'"~/a\$b\`c\"d\\e/systemd/user.control" /etc/systemd/user',
    ],
)
def test_linux_places_nothing_in_a_folder_its_manager_does_not_name_plainly(host, monkeypatch, answer):
    monkeypatch.setattr(sys, "platform", "linux")
    answer = answer.replace("~", str(host.home))
    host.fake(host.ours, "systemctl", f"printf '%s\\n' {shlex.quote(answer)}")
    before = sorted(host.home.rglob("*"))
    code, said = host.alarm("on")
    assert code == 1 and "steward cannot place the timer in" in said and said.count("\n") == 1
    assert sorted(host.home.rglob("*")) == before


@pytest.mark.parametrize("variable", ["STEWARD_LANE", "ORCA_WORKTREE_ID"])
def test_a_lane_turns_the_hosts_alarm_neither_on_nor_off(host, monkeypatch, variable):
    host.systemd()
    monkeypatch.setenv(variable, {"STEWARD_LANE": "lane_1"}.get(variable, "id::/p/local/worktrees/lane_1"))
    for action in ("on", "off"):
        code, said = host.alarm(action)
        assert code == 1 and said.startswith(f"steward alarm {action}: refused: the timer is the host's")
    assert host.calls() == []


def test_macos_sends_the_test_notification_through_osascript_and_says_when_it_fails(host, monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    host.notifier(host.ours, "osascript")
    assert host.alarm("test") == (0, "sent a test notification\n")
    assert len(host.shown()) == 1
    host.notifier(host.ours, "osascript", "echo 'execution error' >&2; exit 1")
    failed = f"steward alarm test: osascript: execution error; {alarm.ALLOW}\n"
    assert host.alarm("test") == (1, failed)
