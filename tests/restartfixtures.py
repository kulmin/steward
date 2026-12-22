"""`steward watch restart` (#631): a coordinator's session and Orca's app go on after steward restarted each
onto the version installed, at a safe point, and steward installs nothing. On a fake host: agents whose files
say which session and version run and whether a turn is on, an Orca whose terminals are tmux panes, which
outlive its app as Orca's daemons do, an app that is a process of its own, a user manager that starts units
apart from their caller, and a fake of every installer, which must never run. Each tick is the watcher's, run
here, so the rows order it by events: the roots' own restart watchers are told no version (`UNTOLD`), so none
of theirs restarts anything, however long a row runs. Each test file binds the fixtures it takes."""

import contextlib
import json
import os
import shlex
import signal
import subprocess
import sys
import types

import pytest
from helpers import CHECKOUT, soon, unbound
from restartfakes import AGENT, APP, BEGIN, ORCA, SYSTEMCTL, SYSTEMD_RUN, UNTOLD, WRITE
from systemfixtures import write_script

from steward import cache, orca, process

INSTALLERS = ("apt", "apt-get", "dpkg", "snap", "flatpak", "npm", "brew", "curl", "wget", "gh", "pip")
OLD = {"claude": "2.1.347", "codex": "0.177.4"}
NEW = {"claude": "2.1.350", "codex": "0.178.0"}

# What the user manager's environment holds besides the desktop session's: values systemd escapes
ESCAPED = {"STEWARD_SPACED": "a b; 'c'", "QT_IM_MODULES": "wayland;ibus"}


class Host(types.SimpleNamespace):
    def installed(self, name, version):
        (self.dir / f"{name}.installed").write_text(version)

    def starts(self):
        return self.lines("starts")

    def roots(self, count):
        """The starts of the first `count` roots, once each adopted itself and then listed its child, which
        no lane started before this lists among them."""

        def adopted():
            started = [each for each in self.starts() if each["root"] and not each["failed"]][:count]
            return (
                len(started) == count
                and all((self.dir / f"adopt.{each['pid']}").exists() for each in started)
                and len(self.pids("children")) >= count
            )

        soon(adopted, "the roots' adoptions")
        return [each for each in self.starts() if each["root"] and not each["failed"]][:count]

    def apps(self):
        return self.lines("apps")

    def lines(self, name):
        return [json.loads(line) for line in self.ended(name)]

    def ended(self, name):
        """The lines of the file `name` their writers ended: one read halfway through its append is none."""
        path = self.dir / name
        return path.read_text().split("\n")[:-1] if path.exists() else []

    def installs(self):
        path = self.dir / "installs"
        return path.read_text() if path.exists() else ""

    def pids(self, name):
        return [int(pid) for line in self.ended(name) for pid in line.split()]

    @staticmethod
    def row(agent, on):
        """The transcript row that begins a turn of `agent`'s session, or ends it."""
        if agent == "claude":
            return {"type": "user"} if on else {"type": "system", "subtype": "turn_duration"}
        return {"type": "event_msg", "payload": {"type": "task_started" if on else "task_complete"}}

    def turn(self, start, on):
        """Begin a turn in the transcript of the session `start` names, or end it."""
        with open(start["path"], "a") as file:
            file.write(json.dumps(self.row(start["agent"], on)) + "\n")

    def begin(self, at, start):
        """Have the fake `at` names begin a turn in the session `start` names as it next answers."""
        said = {"path": start["path"], "row": self.row(start["agent"], True)}
        (self.dir / f"turn.at.{at}").write_text(json.dumps(said))

    def another(self, start):
        """Have the session `start` names go on in another conversation, in a turn, as /clear or /new does."""
        os.kill(start["pid"], signal.SIGUSR1)
        cleared = self.dir / f"cleared.{start['pid']}"
        soon(cleared.exists, "another conversation")
        return json.loads(cleared.read_text())


@pytest.fixture
def host(tmp_path, fake_bin, monkeypatch):
    directory = tmp_path / "host"
    directory.mkdir()
    monkeypatch.setenv("FAKE_HOST", str(directory))
    monkeypatch.setenv("STEWARD_CHECKOUT", str(CHECKOUT))
    agent = UNTOLD + WRITE + AGENT
    fakes = {"claude": agent, "codex": agent, "orca-ide": BEGIN + UNTOLD + ORCA}
    fakes["systemctl"] = BEGIN + SYSTEMCTL
    for name, body in {**fakes, "systemd-run": SYSTEMD_RUN}.items():
        write_script(fake_bin / name, f"import json\n{body}", interpreter=sys.executable)
    for name in INSTALLERS:
        write_script(fake_bin / name, f'echo "{name} $*" >> "{directory}/installs"')
    write_script(  # `exec`: a /bin/sh that is bash keeps a shell around `a && b &`, on `open`'s output (#815)
        fake_bin / "open",
        f'echo "$@" > "{directory}/opened"\n'
        '[ "$1" = -g ] && exec "$2/Contents/MacOS/Orca" </dev/null >/dev/null 2>&1 &',
    )
    manager = directory / "manager.env"
    session = {"HOME": os.environ["HOME"], "FAKE_HOST": str(directory), "DISPLAY": ":7", "XAUTHORITY": "/x"}
    manager.write_text("".join(f"{name}={value}\n" for name, value in {**session, **ESCAPED}.items()))
    fake = Host(dir=directory, bin=fake_bin, manager=manager)
    for name, version in {**OLD, "orca": orca.PROVEN}.items():
        fake.installed(name, version)
    yield fake
    subprocess.run(["tmux", "kill-server"], capture_output=True)
    apps = [each["pid"] for each in fake.apps()]
    below = [pid for app in apps for pid in process.below(app)]
    started = [each["pid"] for each in fake.starts()]
    names = ("children", "hosts", "watchers", "relaunched")
    for pid in [*(pid for name in names for pid in fake.pids(name)), *below, *apps, *started]:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)
    for pid in started:  # the watchers `steward root` and `steward adopt` armed for each root
        unbound(pid)


def tmux(*args):
    said = subprocess.run(["tmux", *args], capture_output=True, text=True, check=True)
    return said.stdout.strip()


def root_in(project, agent, terminal, home=None):
    """Start the root with `steward root` in `terminal`: an Orca terminal, a tmux pane, or none (a process of
    the test's). With `home`, the agent's home for that command alone, which the terminal's shell does not
    keep. Its environment, as the watchers it arms get it, and the pane it runs in."""
    launcher = [str(CHECKOUT / "bin" / "steward"), "root", "--agent", agent]
    if terminal == "none":
        null = subprocess.DEVNULL
        subprocess.Popen(launcher, cwd=project, stdin=null, stdout=null, stderr=null, start_new_session=True)
        return dict(os.environ), None
    pane = tmux("new-session", "-d", "-P", "-F", "#{pane_id}", "-c", str(project), "-x", "250", "-y", "50")
    environ = {
        **os.environ,
        "TMUX": tmux("display-message", "-p", "#{socket_path},#{pid},0"),
        "TMUX_PANE": pane,
    }
    typed = shlex.join(launcher)
    if home:
        typed = (
            f"{'CODEX_HOME' if agent == 'codex' else 'CLAUDE_CONFIG_DIR'}={shlex.quote(str(home))} {typed}"
        )
    if terminal == "orca":
        shell = (
            "unset TMUX TMUX_PANE; export ORCA_TERMINAL_HANDLE={handle} ORCA_PANE_KEY=key "
            f"ORCA_WORKTREE_ID=repo::{shlex.quote(str(project))}"
        )
        os.environ["FAKE_ORCA_SHELL"] = shell
        typed = f"{shell.format(handle='term_' + pane[1:])}; {typed}"
        environ = {k: v for k, v in environ.items() if k not in ("TMUX", "TMUX_PANE")}
        environ |= {"ORCA_TERMINAL_HANDLE": f"term_{pane[1:]}", "ORCA_PANE_KEY": "key"}
        environ |= {"ORCA_WORKTREE_ID": f"repo::{project}", "FAKE_ORCA_SHELL": shell}
    tmux("send-keys", "-t", pane, "-l", typed)
    tmux("send-keys", "-t", pane, "Enter")
    return environ, pane


def logged(project, kind):
    connection = cache.refresh(project)
    try:
        return [json.loads(row["line"]) for row in cache.query(connection, kind=kind)]
    finally:
        connection.close()


def app_in(tmp_path, host, platform, *args):
    """Start Orca's app, installed where `platform` installs it, with `args`; its executable, and the
    environment a watcher reaches its CLI with: on a Mac, the CLI's in the app's bundle (`orca.name`)."""
    if platform == "darwin":
        bundle = tmp_path / "Applications" / "Orca.app" / "Contents"
        executable, cli = bundle / "MacOS" / "Orca", bundle / "Resources" / "bin" / "orca"
        cli.parent.mkdir(parents=True)
        write_script(cli, f"import json\n{BEGIN}\n{UNTOLD}\n{ORCA}", interpreter=sys.executable)
        environ = {**os.environ, "ORCA_CLI_COMMAND": str(cli)}
    else:
        executable, environ = tmp_path / "opt" / "Orca" / "orca-ide", dict(os.environ)
    executable.parent.mkdir(parents=True, exist_ok=True)
    write_script(executable, f"{WRITE}\n{APP}", interpreter=sys.executable)
    hosted = host.dir / "hosted"
    hosting = (  # `exec`: `$!` is the lane's sleep itself, whatever /bin/sh is (`open`)
        f'cd "$1" && exec sleep 3600 &\necho $! > "{hosted}.$$" && mv "{hosted}.$$" "{hosted}"\n'
        f'echo $$ $! >> "{host.dir}/hosts"\nwait'
    )
    write_script(executable.parent / "orca-terminal-host", hosting)
    subprocess.Popen([executable, *args], start_new_session=True)
    soon((host.dir / "app.json").exists, "Orca's app")  # its status, which it writes after its record
    return executable, environ
