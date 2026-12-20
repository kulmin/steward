"""`steward watch restart` (#631): a coordinator's session and Orca's app go on after steward restarted each
onto the version installed, at a safe point, and steward installs nothing. On a fake host: agents whose files
say which session and version run and whether a turn is on, an Orca whose terminals are tmux panes, which
outlive its app as Orca's daemons do, an app that is a process of its own, a user manager that starts units
apart from their caller, and a fake of every installer, which must never run. Each tick is the watcher's, run
here, so the rows order it by events: the roots' own restart watchers are told no version (`UNTOLD`), so none
of theirs restarts anything, however long a row runs."""

import contextlib
import ctypes
import json
import os
import shlex
import signal
import subprocess
import sys
import types

import pytest
from helpers import CHECKOUT, initialised, soon, steward, unbound, write_script
from lanefixtures import plain_lab

from steward import arming, cache, events, lanes, launch, orca, process, restart, watch
from steward.project import registry_path

INSTALLERS = ("apt", "apt-get", "dpkg", "snap", "flatpak", "npm", "brew", "curl", "wget", "gh", "pip")
OLD = {"claude": "2.1.347", "codex": "0.177.4"}
NEW = {"claude": "2.1.350", "codex": "0.178.0"}

# A turn the coordinator begins while a fake answers, as the owner's message starts one then: once, when its
# file names a transcript and the row that begins it (`Host.begin`).
BEGIN = r"""
def begin(flag):
    if flag.exists():
        said = json.loads(flag.read_text())
        with open(said["path"], "a") as file:
            file.write(json.dumps(said["row"]) + "\n")
        flag.unlink()
"""

# Whether `--version` names the version installed to its caller: never to a root's own `steward watch
# restart`, whose ticks would else race the test's on the same host once a row ran past their interval
# (#633's gate round 4).
UNTOLD = r"""
def told():
    return b"\0watch\0restart\0" not in Path(f"/proc/{os.getppid()}/cmdline").read_bytes()
"""

# A file a row waits on or reads while its writer may still write it: each writer writes a temp file of its
# own and renames it into place, so a reader sees all of it or none, whichever writer ends first (#633's gate
# round 6).
WRITE = r"""
def write(path, text):
    temp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    temp.write_text(text)
    os.replace(temp, path)
"""

# An agent: `--version` names the one installed now (`UNTOLD`); a session writes its transcript as the
# version installed as it started, Claude its file of the session its process runs, and records its start. A
# root runs `steward adopt` first, as the coordinator's skill has it, with the conversation's id where Codex
# gives its tools one, and records what it said; and has a watcher of its own that relaunched a lane. Then
# each starts a child of its own: a Claude root the relay, as its Monitor, a Codex one a task, which steward
# must end with the session. SIGUSR1 starts another conversation in the same process, in a turn, as /clear or
# /new does. `resume.fails` fails a root's resume, as one that finds no conversation, a second after it
# began, as a real one loads first; `starts.fail` each start of a root.
AGENT = r"""
import json, os, signal, subprocess, sys, time, uuid
from pathlib import Path

name, args, host = Path(sys.argv[0]).name, sys.argv[1:], Path(os.environ["FAKE_HOST"])
root = "STEWARD_LANE" not in os.environ
if args[:1] in (["update"], ["install"], ["upgrade"]):
    with open(host / "installs", "a") as file:
        file.write(f"{name} {' '.join(args)}\n")
    sys.exit(0)
runs = (host / f"{name}.installed").read_text().strip()
if args[:1] == ["--version"]:
    print(f"{runs} ({name})" if told() else "")
    sys.exit(0)
claude_home = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
resumed = "--resume" in args or "resume" in args
failed = root and ((host / "starts.fail").exists() or resumed and (host / "resume.fails").exists())


def conversation(sid, rows):
    if name == "claude":
        path = claude_home / "projects" / "-fake" / f"{sid}.jsonl"
        rows = [{**row, "version": runs, "cwd": os.getcwd(), "sessionId": sid} for row in rows]
        sessions = claude_home / "sessions"
        sessions.mkdir(parents=True, exist_ok=True)
        live = {"pid": os.getpid(), "sessionId": sid, "version": runs}
        (sessions / f"{os.getpid()}.json").write_text(json.dumps(live))
    else:
        home = Path(os.environ["CODEX_HOME"])
        found = list(home.glob(f"sessions/*/*/*/rollout-*-{sid}.jsonl"))
        path = found[0] if found else home / f"sessions/2026/12/15/rollout-x-{sid}.jsonl"
        if not found:
            rows = [{"type": "session_meta", "payload": {"id": sid, "cli_version": runs}}, *rows]
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as file:
        file.writelines(json.dumps(row) + "\n" for row in rows)
    return path


def adopt(sid):
    tools = {"CODEX_THREAD_ID": sid} if name == "codex" else {}
    said = subprocess.run([steward, "adopt"], capture_output=True, text=True, env={**os.environ, **tools})
    write(host / f"adopt.{os.getpid()}", said.stdout + said.stderr)


resume = "--resume" if name == "claude" else "resume"
sid = args[args.index(resume) + 1] if resume in args else str(uuid.uuid4())
if name == "claude":
    turn = [{"type": "user"}, {"type": "assistant"}, {"type": "system", "subtype": "turn_duration"}]
else:
    turn = [{"type": "event_msg", "payload": {"type": kind}} for kind in ("task_started", "task_complete")]
path = None if failed else conversation(sid, turn)
with open(host / "starts", "a") as file:
    started = {"agent": name, "pid": os.getpid(), "args": args, "runs": runs, "path": str(path), "sid": sid}
    home = os.environ.get("CODEX_HOME" if name == "codex" else "CLAUDE_CONFIG_DIR")
    started |= {"cwd": os.getcwd(), "home": home, "root": root, "failed": failed}
    file.write(json.dumps(started) + "\n")
if failed:
    time.sleep(1)
    sys.exit(1)
steward = os.path.join(os.environ["STEWARD_CHECKOUT"], "bin", "steward")
if root:
    adopt(sid)
    relaunched = "import signal, subprocess, sys; lane = subprocess.Popen(['sleep', '3600']); " + (
        "open(sys.argv[1], 'a').write(f'{lane.pid}\\n'); signal.pause()"
    )
    flag = "--parent" if name == "claude" else "--wake"  # as `arming.arm` binds a root's watchers to it
    watcher = [sys.executable, "-c", relaunched, str(host / "relaunched"), "watch", "lanes", flag]
    with open(host / "watchers", "a") as file:
        file.write(f"{subprocess.Popen([*watcher, str(os.getpid())]).pid}\n")
child = subprocess.Popen([steward, "watch", "relay"] if name == "claude" else ["sleep", "3600"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
with open(host / "children", "a") as file:
    file.write(f"{child.pid}\n")


def another(*_):
    new = str(uuid.uuid4())
    path = conversation(new, [turn[0]])  # a turn begun
    adopt(new)
    write(host / f"cleared.{os.getpid()}", json.dumps({"agent": name, "path": str(path), "sid": new}))


signal.signal(signal.SIGUSR1, another)
signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
while True:
    signal.pause()
"""

# Orca: `--version` names the one installed (`UNTOLD`); `status --json` the app that runs, in its recorded
# answer (a scratch orca-ide 1.4.309's), or as 1.4.305's source answers while none runs; a terminal is a tmux
# pane, `term_<n>` for `%<n>`, whose shell gets Orca's variables, as Orca's has. With `orca.goes`, the next
# `terminal show` is the last terminal call it answers, as an Orca that stops answering then.
ORCA = r"""
import json, os, subprocess, sys
from pathlib import Path

host, args = Path(os.environ["FAKE_HOST"]), sys.argv[1:]
with open(host / "orca-calls", "a") as file:
    file.write(json.dumps(args) + "\n")

def answer(result=None, error=None):
    said = {"result": result} if error is None else {"error": error}
    print(json.dumps({"id": "x", "ok": error is None, **said}))
    sys.exit(1 if error else 0)

def tmux(*argv):
    return subprocess.run(["tmux", *argv], capture_output=True, text=True)

def flag(name):
    return args[args.index(name) + 1]

if args == ["--version"]:
    print((host / "orca.installed").read_text().strip() if told() else "")
    sys.exit(0)
if args[:1] == ["status"]:
    try:
        app = json.loads((host / "app.json").read_text())
        os.kill(app["pid"], 0)
        state = Path(f"/proc/{app['pid']}/stat").read_text().rpartition(")")[2].split()[0]
        assert state not in "ZX"
    except (OSError, ValueError, AssertionError):
        answer({"app": {"running": False, "pid": None}, "runtime": {"state": "not_running"}})
    recorded = json.loads(Path(os.environ["STEWARD_CHECKOUT"], "tests/fixtures/orca/status.json").read_text())
    recorded["result"]["app"]["pid"], recorded["result"]["runtime"]["appVersion"] = app["pid"], app["version"]
    answer(recorded["result"])
if args[:1] == ["terminal"] and (host / "orca.gone").exists():
    answer(error={"code": "runtime_unavailable", "message": "Orca is not running"})
if args[:2] == ["terminal", "show"]:
    begin(host / "turn.at.show")
    if (host / "orca.goes").exists():
        os.replace(host / "orca.goes", host / "orca.gone")
    pane = "%" + flag("--terminal").removeprefix("term_")
    shown = tmux("display-message", "-p", "-t", pane, "#{pane_current_path}")
    if shown.returncode:
        answer(error={"code": "terminal_handle_stale", "message": "gone"})
    answer({"terminal": {"handle": flag("--terminal"), "worktreePath": shown.stdout.strip()}})
if args[:2] == ["terminal", "send"]:
    pane = "%" + flag("--terminal").removeprefix("term_")
    sent = tmux("send-keys", "-t", pane, "-l", flag("--text")).returncode == 0
    sent = sent and tmux("send-keys", "-t", pane, "Enter").returncode == 0
    answer({"send": {"accepted": sent}})
if args[:2] == ["terminal", "create"]:
    worktree = flag("--worktree").removeprefix("path:")
    pane = tmux("new-window", "-d", "-P", "-F", "#{pane_id}", "-c", worktree).stdout.strip()
    handle = "term_" + pane[1:]
    shell = os.environ["FAKE_ORCA_SHELL"].format(handle=handle)
    tmux("send-keys", "-t", pane, "-l", f"{shell}; {flag('--command')}")
    tmux("send-keys", "-t", pane, "Enter")
    answer({"terminal": {"handle": handle}})
answer(error={"code": "unfaked", "message": " ".join(args)})
"""

# Orca's app: it runs the Orca installed as it started, and records its command line and environment, then
# which Orca it runs, so a status that names it finds that record there.
# Its daemon's terminal host, which it starts the first time, runs a lane's terminal and outlives it, as
# Orca's does (#631's live run); a lane, or a root, it runs in its own processes, as before Orca's daemons,
# ends with it.
APP = r"""
import json, os, signal, subprocess, sys
from pathlib import Path

host = Path(os.environ["FAKE_HOST"])
version = (host / "orca.installed").read_text().strip()
if (host / "app.fails").exists():
    sys.exit(1)
if (host / "app.lane").exists():
    subprocess.Popen(["sleep", "3600"], cwd=(host / "app.lane").read_text())
if (host / "app.root").exists():
    launcher = [os.path.join(os.environ["STEWARD_CHECKOUT"], "bin", "steward"), "root", "--agent", "claude"]
    null = subprocess.DEVNULL
    subprocess.Popen(launcher, cwd=(host / "app.root").read_text(), stdin=null, stdout=null, stderr=null)
if (host / "app.hosted").exists():
    terminals = os.path.join(os.path.dirname(sys.argv[0]), "orca-terminal-host")
    subprocess.Popen([terminals, (host / "app.hosted").read_text()], start_new_session=True)
    (host / "app.hosted").unlink()
with open(host / "apps", "a") as file:
    file.write(json.dumps({"pid": os.getpid(), "argv": sys.argv, "environ": dict(os.environ)}) + "\n")
write(host / "app.json", json.dumps({"pid": os.getpid(), "version": version}))
signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
while True:
    signal.pause()
"""

# The user manager: `show-environment` writes its environment, a value with whitespace or a shell's special
# character as systemd escapes it (systemctl(1)); `systemctl.hangs` hangs it. `systemd-run --user` starts a
# command in a unit of its own, in that environment and at its HOME, as no child of its caller's.
SYSTEMCTL = r"""
import json, os, re, sys, time
from pathlib import Path

host = Path(os.environ["FAKE_HOST"])
if sys.argv[1:] != ["--user", "show-environment"]:
    with open(host / "installs", "a") as file:
        file.write(f"systemctl {' '.join(sys.argv[1:])}\n")
    sys.exit(0)
if (host / "systemctl.hangs").exists():
    time.sleep(3600)
begin(host / "turn.at.systemctl")
for line in (host / "manager.env").read_text().splitlines():
    name, value = line.split("=", 1)
    if not re.fullmatch(r"[\w./:@%+,-]*", value):
        value = "$'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"
    print(f"{name}={value}")
"""
SYSTEMD_RUN = r"""
import json, os, sys
from pathlib import Path

host, args = Path(os.environ["FAKE_HOST"]), sys.argv[1:]
with open(host / "units", "a") as file:
    file.write(json.dumps(args) + "\n")
command = args[args.index("--") + 1 :]
given = dict(line.split("=", 1) for line in (host / "manager.env").read_text().splitlines())
if os.fork() == 0:  # its output the journal's, never the caller's
    os.setsid()
    os.chdir(given["HOME"])
    null = os.open(os.devnull, os.O_RDWR)
    for each in (0, 1, 2):
        os.dup2(null, each)
    os.execve(command[0], command, given)
"""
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
        write_script(fake_bin / name, "").write_text(f"#!{sys.executable}\nimport json\n{body}")
    for name in INSTALLERS:
        write_script(fake_bin / name, f'echo "{name} $*" >> "{directory}/installs"')
    write_script(
        fake_bin / "open",
        f'echo "$@" > "{directory}/opened"\n'
        '[ "$1" = -g ] && "$2/Contents/MacOS/Orca" </dev/null >/dev/null 2>&1 &',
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


def ancestors(pid):
    while pid > 1:
        yield pid
        pid = int(
            subprocess.run(["ps", "-o", "ppid=", "-p", str(pid)], capture_output=True, text=True).stdout
        )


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


# Every root a watcher restarts: Claude's on either backend, Codex's in its Orca terminal (DESIGN §2, Known
# limits: nothing wakes a Codex root elsewhere, so nothing is armed for it), which `steward root` started, as
# an adopted one's version no file names
ROOTS = [("claude", "orca"), ("claude", "tmux"), ("claude", "none"), ("codex", "orca")]


@pytest.mark.parametrize(("agent", "terminal"), ROOTS, ids=["-".join(each) for each in ROOTS])
def test_a_coordinator_goes_on_resumed_on_the_harness_installed_once_it_is_between_turns(
    project, host, agent, terminal, monkeypatch
):
    monkeypatch.chdir(project)  # where a coordinator's watchers run
    # A root on a home of its own, which the shell it runs in does not name: a Claude root `steward root`
    # started with `CLAUDE_CONFIG_DIR` for that command alone
    home = host.dir / "own-claude" if (agent, terminal) == ("claude", "tmux") else None
    environ, pane = root_in(project, agent, terminal, home)
    (old,) = host.roots(1)
    record = arming.armed(project)
    assert record["pid"] == old["pid"] and old["runs"] == OLD[agent]
    alone = {**os.environ, "STEWARD_LANE": "x", "CODEX_HOME": str(host.dir / "lane")}
    lane = subprocess.Popen([host.bin / agent], env=alone, cwd=host.dir)
    soon(lambda: len(host.starts()) == 2, "the lane's agent")
    message = {"message": "msg_1", "type": "status", "body": "hi"}  # a delivery that arrives meanwhile
    events.append(project, "inbox.message", actor="monitor:inbox", data=message, environ=environ)

    restart._tick(project, environ)  # nothing newer is installed
    host.installed(agent, NEW[agent])
    # It goes on in another conversation, in a turn, while the one it started with is between turns
    live = host.another(old)
    restart._tick(project, environ)
    host.turn(live, on=False)
    if terminal == "orca":  # one begins as Orca shows its terminal, the last call before the end
        host.begin("show", live)
        restart._tick(project, environ)
        assert "session" not in restart._tried(project)
        host.turn(live, on=False)
    with restart.held_off(project):  # the coordinator starts or retires a lane
        restart._tick(project, environ)
        assert len(host.starts()) == 2 and arming.armed(project)["pid"] == old["pid"]

    if terminal == "tmux":  # the owner scrolled its pane back, into copy mode, which takes keys as its own
        tmux("copy-mode", "-t", pane)
    restart._tick(project, environ)
    new = host.starts()[-1]
    assert len(host.starts()) == 3 and new["runs"] == NEW[agent]
    resume = "--resume" if agent == "claude" else "resume"
    assert new["args"][-3:] == [resume, live["sid"], launch.AGAIN.format(agent=agent)]
    assert new["cwd"] == str(project) and new["home"] == old["home"]  # in the root, on its own home
    soon(lambda: (now := arming.armed(project)) and now["pid"] == new["pid"], "the new root on record")
    assert not process.alive(old["pid"], record["started"])

    def children():
        return host.pids("children")

    assert not process.alive(children()[0], process.start_time(children()[0]))  # the old session's ended
    assert process.alive(lane.pid, process.start_time(lane.pid))  # a lane runs on, on its harness
    relaunched = host.pids("relaunched")[0]  # by the old root's watcher, which ends by itself
    assert process.alive(relaunched, process.start_time(relaunched))

    # In its terminal, or a new tmux session; where the coordinator goes on as one: its adoption is ready,
    # a Claude root's relay is to be armed again, as none runs, and each watcher runs for it alone.
    shells = dict(
        line.split() for line in tmux("list-panes", "-a", "-F", "#{pane_id} #{pane_pid}").splitlines()
    )
    (runs,) = (each for each, shell in shells.items() if int(shell) in ancestors(new["pid"]))
    assert runs == pane if pane else len(shells) == 1
    said = host.dir / f"adopt.{new['pid']}"
    soon(said.exists, "its adoption")
    adoption = said.read_text()
    assert adoption.startswith(f"ready: this {agent} session (pid {new['pid']}) coordinates "), adoption
    assert ("next: arm `steward watch relay`" in adoption) is (agent == "claude")
    soon(lambda: len(children()) == 3, "the new session's child")  # the old session's, the lane's, its own
    assert process.alive(children()[2], process.start_time(children()[2]))  # one relay, the new session's
    names = [name for name in watch.instances(project) if agent == "claude" or name != "inbox"]
    soon(lambda: all(watch.running(project, name) for name in names), "its watchers")
    (done,) = logged(project, "restart.done")
    assert (done["data"]["from"], done["data"]["to"]) == (OLD[agent], NEW[agent])
    drained = steward("inbox", "drain", cwd=project).stdout  # pending still, for the new root to drain
    assert drained.startswith("DELIVERY ") and " msg_1: \n    hi\n" in drained, drained

    restart._tick(project, environ)  # once per version
    assert len(host.starts()) == 3 and host.installs() == ""
    lane.terminate()
    lane.wait()


def test_a_session_that_does_not_resume_starts_afresh_and_one_that_cannot_start_is_said_once(
    project, host, monkeypatch
):
    # The resumed start ends without running, as one that finds no conversation: a fresh start follows in
    # its shell. Where that ends too, steward says so once, as a RESTART line. A process of the session that
    # steward may not signal, as a root-owned `sudo` it started, runs on, and the restart names it.
    monkeypatch.chdir(project)
    monkeypatch.setattr(restart, "ENDS", ((signal.SIGTERM, 1.0), (signal.SIGKILL, 1.0)))  # for that one
    environ, _ = root_in(project, "claude", "tmux")
    host.roots(1)
    (kept,) = host.pids("children")

    def kill(pid, number):
        if pid == kept:
            raise PermissionError(1, "Operation not permitted")
        os.kill(pid, number)

    monkeypatch.setattr(restart, "os", types.SimpleNamespace(**{**vars(os), "kill": kill}))
    host.installed("claude", NEW["claude"])
    (host.dir / "resume.fails").touch()
    restart._tick(project, environ)
    _, resumed, fresh = host.starts()
    assert resumed["failed"] and "--resume" in resumed["args"]
    assert not fresh["failed"] and "--resume" not in fresh["args"] and fresh["runs"] == NEW["claude"]
    assert fresh["args"][-1] == launch.AGAIN.format(agent="claude")
    (done,) = logged(project, "restart.done")
    assert ", afresh, as the resumed session ended" in done["data"]["text"]
    assert f"; its processes {kept} run on, as steward could not end them" in done["data"]["text"]
    host.roots(2)  # the fresh one adopted

    host.installed("claude", "2.1.351")
    (host.dir / "starts.fail").touch()
    restart._tick(project, environ)
    restart._tick(project, environ)
    assert [each["failed"] for each in host.starts()[3:]] == [True, True]
    (said,) = logged(project, "restart.failed")
    text = said["data"]["text"]
    assert "neither the resumed session nor a fresh one ran on 2.1.351" in text and "none runs" in text


@pytest.mark.parametrize("remain", ["on", "off"], ids=["dead", "gone"])
def test_the_command_is_typed_only_into_a_pane_whose_process_runs(project, host, remain):
    # A pane whose own command was the coordinator, as one a restart started a session for, ends with it:
    # dead where tmux keeps it (`remain-on-exit`), which takes keys and loses them, else gone. The next
    # restart's command runs in a new session then, on the tmux server the owner's other sessions keep.
    tmux("new-session", "-d")
    pane = tmux("new-session", "-d", "-P", "-F", "#{pane_id}", "sleep 3600")
    tmux("set-option", "-w", "-t", pane, "remain-on-exit", remain)
    os.kill(int(tmux("display-message", "-p", "-t", pane, "#{pane_pid}")), signal.SIGTERM)

    def panes():
        return tmux("list-panes", "-a", "-F", "#{pane_id}#{?pane_dead,:dead,}").split()

    soon(lambda: pane not in panes(), "its end")
    assert (f"{pane}:dead" in panes()) is (remain == "on")
    typed = host.dir / "typed"
    runs = restart._type(project, dict(os.environ), pane, f"touch {shlex.quote(str(typed))}")
    assert runs != pane
    soon(typed.exists, "the command's run")


def app_in(tmp_path, host, platform, *args):
    """Start Orca's app, installed where `platform` installs it, with `args`; its executable, and the
    environment a watcher reaches its CLI with: on a Mac, the CLI's in the app's bundle (`orca._name`)."""
    if platform == "darwin":
        bundle = tmp_path / "Applications" / "Orca.app" / "Contents"
        executable, cli = bundle / "MacOS" / "Orca", bundle / "Resources" / "bin" / "orca"
        cli.parent.mkdir(parents=True)
        write_script(cli, "").write_text(f"#!{sys.executable}\nimport json\n{BEGIN}\n{UNTOLD}\n{ORCA}")
        environ = {**os.environ, "ORCA_CLI_COMMAND": str(cli)}
    else:
        executable, environ = tmp_path / "opt" / "Orca" / "orca-ide", dict(os.environ)
    executable.parent.mkdir(parents=True, exist_ok=True)
    write_script(executable, "").write_text(f"#!{sys.executable}\n{WRITE}\n{APP}")
    hosted = host.dir / "hosted"
    hosting = (
        f'cd "$1" && sleep 3600 &\necho $! > "{hosted}.$$" && mv "{hosted}.$$" "{hosted}"\n'
        f'echo $$ $! >> "{host.dir}/hosts"\nwait'
    )
    write_script(executable.parent / "orca-terminal-host", hosting)
    subprocess.Popen([executable, *args], start_new_session=True)
    soon((host.dir / "app.json").exists, "Orca's app")  # its status, which it writes after its record
    return executable, environ


def lane_at(project, tmp_path, lane):
    """A live lane of the project as `lanes.on_host` tells it: its launch record and its worktree."""
    tree = tmp_path / lane
    tree.mkdir()
    lanes.state_dir(project).mkdir(parents=True, exist_ok=True)
    lanes.write_record(project, lane, {"backend": "orca", "worktree": str(tree)})
    return tree


@pytest.mark.parametrize("onto", ["proven", "unproven"])
@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_orca_s_app_is_restarted_onto_the_installed_orca_with_its_terminals_kept_at_a_safe_point(
    project, host, tmp_path, made, monkeypatch, platform, onto
):
    # The app is restarted onto the Orca installed while every coordinator on the host, of either project, is
    # between turns and starts or retires no lane, and no lane's process is one of the app's, which its end
    # would end; lanes whose terminals run in Orca's daemons run on, as the coordinators do. On Linux as
    # the app was started, in a unit of the user manager's, so in its environment alone and as no child of
    # steward's; on a Mac by `open`, in the background.
    monkeypatch.chdir(project)
    old, new = ("1.4.300", orca.PROVEN) if onto == "proven" else (orca.PROVEN, "1.4.399")
    host.installed("orca", old)
    other = initialised(tmp_path / "other", made)
    roots = {each: root_in(each, "claude", "none")[0] for each in (project, other)}
    host.roots(2)
    (host.dir / "app.hosted").write_text(str(lane_at(project, tmp_path, "lane_hosted")))
    (host.dir / "app.lane").write_text(str(in_app := lane_at(other, tmp_path, "lane_app")))
    executable, environ = app_in(tmp_path, host, platform, "--disable-features=Vulkan")
    soon((host.dir / "hosted").exists, "the lane in Orca's terminal host")
    hosted = int((host.dir / "hosted").read_text())
    if platform == "darwin":
        monkeypatch.setattr(restart, "sys", types.SimpleNamespace(platform="darwin"))
    (app,) = host.apps()
    ran = process.command(app["pid"]).split()  # as the OS started it, its interpreter first
    host.installed("orca", new)

    before = {each: arming.armed(each)["pid"] for each in roots}
    (theirs,) = (each for each in host.starts() if each["pid"] == before[other])
    restart._tick(project, environ)  # a lane runs in the app's own processes
    assert len(host.apps()) == 1
    with restart.held_off(other):  # the other project's coordinator starts or retires a lane
        ((inside, _),) = process.inside(str(in_app))[0]
        os.kill(inside, signal.SIGTERM)
        (host.dir / "app.lane").unlink()
        soon(lambda: process.start_time(inside) is None, "the lane in the app to end")
        restart._tick(project, environ)
        assert len(host.apps()) == 1
    lanes.state_dir(other).chmod(0)  # the other project's lanes cannot be told
    try:
        restart._tick(project, environ)
    finally:
        lanes.state_dir(other).chmod(0o700)
    assert len(host.apps()) == 1
    if platform == "linux":  # the other project's coordinator begins a turn as the user manager answers
        host.begin("systemctl", theirs)
    else:
        host.turn(theirs, on=True)
    restart._tick(project, environ)  # that turn alone holds it off
    assert len(host.apps()) == 1 and "orca" not in restart._tried(project)
    host.turn(theirs, on=False)

    restart._tick(project, environ)
    (_, again) = host.apps()
    assert process.start_time(app["pid"]) is None
    assert orca.running(environ) == (again["pid"], new)
    if platform == "linux":
        assert again["argv"] == app["argv"] == [str(executable), "--disable-features=Vulkan"]
        (unit,) = host.lines("units")
        assert unit == ["--user", "--collect", "--quiet", "--property=KillMode=process", "--", *ran]
        assert again["pid"] not in process.below(os.getpid())  # no child of what restarted it
        manager = dict(line.split("=", 1) for line in host.manager.read_text().splitlines())
        assert {k: v for k, v in again["environ"].items() if k not in ("LC_CTYPE", "PWD")} == manager
    else:
        assert (host.dir / "opened").read_text().split() == ["-g", str(executable.parents[2])]
    assert process.start_time(hosted) is not None  # what runs in Orca's terminals runs on
    assert {each: arming.armed(each)["pid"] for each in roots} == before
    (done,) = logged(project, "restart.done")
    assert (done["data"]["from"], done["data"]["to"]) == (old, new)
    proved = [event["subject"] for event in logged(project, "restart.unproven")]
    assert proved == ([] if onto == "proven" else [f"orca:{new}"])

    restart._tick(project, environ)
    restart._tick(other, roots[other])  # once per version, whichever project's watcher looks
    assert len(host.apps()) == 2 and host.installs() == ""


def test_orca_s_app_waits_while_a_coordinator_runs_among_its_own_processes(
    project, host, tmp_path, monkeypatch
):
    # A coordinator in a terminal the app runs itself would end with it, and nothing would start it again
    monkeypatch.chdir(project)
    (host.dir / "app.root").write_text(str(project))
    _, environ = app_in(tmp_path, host, "linux")
    host.roots(1)
    host.installed("orca", "1.4.400")
    (app,) = host.apps()
    restart._tick(project, environ)
    assert orca.running(environ) == (app["pid"], orca.PROVEN) and "orca" not in restart._tried(project)
    assert not logged(project, "restart.done") and not logged(project, "restart.failed")


@pytest.mark.parametrize("moved", [False, True], ids=["new", "moved"])
def test_orca_s_app_counts_each_project_on_the_host_once_and_the_caller_s_own_always(
    project, host, tmp_path, made, monkeypatch, moved
):
    # The caller's project is not registered, as after a move, and another that is sorts before it, under two
    # names: the caller's lane among the app's own processes holds the restart off, and the other project's
    # second name is no second lock that the restart can never take beside the first (#633's review). Where
    # the registry still names the path the caller's project moved from, the restart makes nothing there, as
    # `steward init` at the new path reads a path that is there again as one the project never left.
    monkeypatch.chdir(project)
    other = initialised(tmp_path / "other", made)
    (link := tmp_path / "link").symlink_to(other)
    old = tmp_path / "moved-from"
    registry_path(os.environ).write_text(
        "".join(f"[[projects]]\nroot = {json.dumps(str(each))}\n" for each in (other, link, old)[: 2 + moved])
    )
    (host.dir / "app.lane").write_text(str(in_app := lane_at(project, tmp_path, "lane_app")))
    _, environ = app_in(tmp_path, host, "linux")
    host.installed("orca", "1.4.400")
    (app,) = host.apps()
    restart._tick(project, environ)
    assert orca.running(environ) == (app["pid"], orca.PROVEN) and "orca" not in restart._tried(project)
    ((inside, _),) = process.inside(str(in_app))[0]
    os.kill(inside, signal.SIGTERM)
    (host.dir / "app.lane").unlink()
    soon(lambda: process.start_time(inside) is None, "the lane in the app to end")
    restart._tick(project, environ)
    (_, again) = host.apps()
    assert orca.running(environ) == (again["pid"], "1.4.400")
    assert not os.path.lexists(old)


def test_a_restart_that_cannot_be_made_leaves_the_old_running_says_so_once_and_waits_for_a_newer_version(
    project, host, tmp_path, made, monkeypatch
):
    monkeypatch.setattr(restart, "READY_WAIT", 3.0)  # for the app that does not start
    monkeypatch.setattr(restart, "RUN_WAIT", 1.0)  # for the user manager that does not answer
    # Orca: a user manager that does not answer, then one with no display, where an app started would find
    # none (2026-12-15), then an app that does not start; a session: one in no terminal, with no tmux to
    # start one in. Each is tried once, whichever project's watcher looks.
    monkeypatch.chdir(project)
    other = initialised(tmp_path / "other", made)
    environ, _ = root_in(project, "claude", "none")
    host.roots(1)
    _, orca_environ = app_in(tmp_path, host, "linux")
    (app,) = host.apps()
    (host.dir / "systemctl.hangs").touch()
    host.installed("orca", "1.4.399")
    restart._tick(project, orca_environ)
    (said,) = logged(project, "restart.failed")
    assert "systemctl --user show-environment did not end in 1 s" in said["data"]["text"]
    (host.dir / "systemctl.hangs").unlink()

    host.manager.write_text(f"HOME={os.environ['HOME']}\nFAKE_HOST={host.dir}\n")
    host.installed("orca", "1.4.400")
    restart._tick(project, orca_environ)
    restart._tick(project, orca_environ)
    restart._tick(other, orca_environ)
    assert orca.running(orca_environ) == (app["pid"], orca.PROVEN)
    said = logged(project, "restart.failed")[1]
    assert said["subject"] == "restart:orca" and "names no DISPLAY or WAYLAND_DISPLAY" in said["data"]["text"]
    assert f"Orca {orca.PROVEN} runs" in said["data"]["text"]
    assert len(logged(project, "restart.failed")) == 2 and not logged(other, "restart.failed")

    host.manager.write_text(f"HOME={os.environ['HOME']}\nFAKE_HOST={host.dir}\nWAYLAND_DISPLAY=wayland-1\n")
    (host.dir / "app.fails").touch()
    host.installed("orca", "1.4.401")  # a newer one is tried
    restart._tick(project, orca_environ)
    texts = [event["data"]["text"] for event in logged(project, "restart.failed")]
    assert len(texts) == 3 and "no Orca runs: start it" in texts[2] and orca.running(orca_environ) is None
    restart._tick(project, orca_environ)
    assert len(logged(project, "restart.failed")) == 3

    record = arming.armed(project)
    host.installed("claude", NEW["claude"])
    without = {**environ, "PATH": str(host.bin)}  # its fakes alone: no tmux
    restart._tick(project, without)
    restart._tick(project, without)
    session = [event for event in logged(project, "restart.failed") if event["subject"] == "restart:claude"]
    assert len(session) == 1 and f"the coordinator runs as pid {record['pid']}" in session[0]["data"]["text"]
    assert arming.armed(project)["pid"] == record["pid"] and host.installs() == ""

    # A session in an Orca terminal, which Orca shows as the last step before the end, and then neither
    # shows again nor opens a new one for: whichever watcher tick tries it says so once.
    monkeypatch.chdir(other)  # its root, where the coordinator calls Orca
    environ, _ = root_in(other, "claude", "orca")
    host.roots(2)
    host.installed("claude", "2.1.351")
    (host.dir / "orca.goes").touch()
    restart._tick(other, environ)
    (said,) = logged(other, "restart.failed")
    assert "Orca did not open a terminal for the coordinator: " in said["data"]["text"]
    assert "none runs" in said["data"]["text"] and (host.dir / "orca.gone").exists()


@pytest.mark.parametrize(
    ("installed", "running", "newer"),
    [
        ("1.4.10", "1.4.9", True),  # in numbers, not as text
        ("2.0", "1.9.9", True),
        ("1.4.9", "1.4.10", False),  # a downgrade
        ("1.4.10", "1.4.10", False),
        ("1.4.310-rc1", "1.4.309", False),  # of another shape
        ("abc", "1.4.309", False),
        ("1.4.310", None, False),
    ],
)
def test_only_a_newer_version_in_numbers_is_restarted_onto(installed, running, newer):
    assert restart._newer(installed, running) is newer


def test_the_session_judged_is_the_one_its_agent_runs_now(tmp_path):
    # Claude names the session of its process, the next after a /clear; Codex's is the one on record while
    # its rollout is the one written last, so neither a /new nor a rollout no root named is judged as it.
    # Codex's version is the one `steward root` recorded as it started it: a rollout names the one it began
    # on, which a Codex resumed on a newer one names again, so an adopted root's is none, never restarted.
    def transcript(path, *rows):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(row) + "\n" for row in rows))
        os.utime(path, (len(list(tmp_path.rglob("*.jsonl"))),) * 2)  # each written after the one before

    claude = tmp_path / "claude"
    transcript(claude / "projects/-root/before.jsonl", {"type": "user"}, {"subtype": "turn_duration"})
    transcript(claude / "projects/-root/after.jsonl", {"type": "user"})
    (claude / "sessions").mkdir()
    (claude / "sessions/7.json").write_text(
        json.dumps({"pid": 7, "sessionId": "after", "version": "2.1.347"})
    )
    judged = restart._session({"agent": "claude", "pid": 7, "home": str(claude)})
    assert (judged.id, judged.version, judged.idle) == ("after", "2.1.347", False)
    assert restart._session({"agent": "claude", "pid": 8, "home": str(claude)}) is None

    codex = tmp_path / "codex"
    day = codex / "sessions/2026/12/15"
    idle = [{"type": "event_msg", "payload": {"type": kind}} for kind in ("task_started", "task_complete")]
    meta = {"type": "session_meta", "payload": {"id": "first", "cli_version": "0.177.4"}}
    transcript(day / "rollout-x-first.jsonl", meta, *idle)
    record = {"agent": "codex", "pid": 7, "home": str(codex), "session": "first"}
    judged = restart._session(record)
    assert (judged.id, judged.version, judged.idle) == ("first", None, True)
    assert restart._session({**record, "version": "0.178.0"}).version == "0.178.0"  # `steward root` started
    assert restart._session({**record, "session": None}) is None
    transcript(day / "rollout-x-second.jsonl", {**meta, "payload": {"id": "second"}}, idle[0])
    assert restart._session(record) is None


@pytest.fixture
def lab(project, tmp_path, fake_bin, monkeypatch, made):
    yield from plain_lab(project, tmp_path, fake_bin, monkeypatch, made)


def test_a_lane_start_and_retire_wait_while_a_restart_runs(lab):
    # A restart holds the lock alone, which each holds shared from its first step that a restart would break,
    # so none runs then; the restarts above wait for each in turn (`held_off`).
    lane = []

    def started():
        return list(lanes.state_dir(lab.root).glob("*.launch.json"))

    def retired():
        return lanes.record(lab.root, lane[0]).get("retired")

    for argv, done in [
        (["lane", "start", "--kind", "author", "--issue", "1", "--spec", "-"], started),
        (["lane", "retire"], retired),
    ]:
        with restart._holding([lab.root]) as alone:
            assert alone
            command = subprocess.Popen(
                [CHECKOUT / "bin" / "steward", *argv, *lane],
                cwd=lab.root,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            command.stdin.write("Do the thing.")
            command.stdin.close()
            with pytest.raises(subprocess.TimeoutExpired):
                command.wait(timeout=2)
            assert not done()
        assert command.wait(timeout=60) == 0, command.stderr.read()
        assert done()
        lane = lane or [command.stdout.read().split()[-1]]


# A Codex lane's sandbox on Linux, as the permission profile of its launch (`plainargv.launch_args`) has Codex
# grant it, by Landlock, as Codex's own: what follows the lab's calls and the call number runs where it writes
# only what the profile grants, and /dev/null. /tmp, which holds the lab's root as it holds no real root, is
# not granted, as in the live probe of #633's gate (codex-cli 0.177.4, a root outside /tmp).
SANDBOX = r"""
import ctypes, json, os, sys, tomllib

calls, number, *command = sys.argv[1:]
argv = json.load(open(os.path.join(calls, number + ".json")))["argv"]
(table,) = (arg.split("=", 1)[1] for arg in argv if arg.startswith("permissions.steward.filesystem="))
named = {":workspace_roots": os.getcwd(), ":tmpdir": os.environ.get("TMPDIR"), ":slash_tmp": None}
granted = [
    named.get(path, path)
    for path, access in tomllib.loads(f"table = {table}")["table"].items()
    if access == "write" and named.get(path, path)
]


class Ruleset(ctypes.Structure):
    _fields_ = [("handled_access_fs", ctypes.c_uint64)]


class Beneath(ctypes.Structure):  # packed in the kernel: its 12 bytes at these offsets
    _fields_ = [("allowed_access", ctypes.c_uint64), ("parent_fd", ctypes.c_int32)]


libc = ctypes.CDLL(None, use_errno=True)
abi = libc.syscall(444, None, 0, 1)  # landlock_create_ruleset's version query
# Every write: a file's, a removal, a making of each kind, a rename across directories, a truncation
writes = sum(1 << bit for bit in (1, 4, 5, 6, 7, 8, 9, 10, 11, 12, *[13][: abi >= 2], *[14][: abi >= 3]))
ruleset = libc.syscall(444, ctypes.byref(Ruleset(writes)), ctypes.sizeof(Ruleset), 0)
for path, allowed in [*((path, writes) for path in granted), ("/dev/null", writes & (1 << 1 | 1 << 14))]:
    if os.path.exists(path):
        descriptor = os.open(path, os.O_PATH)
        assert libc.syscall(445, ruleset, 1, ctypes.byref(Beneath(allowed, descriptor)), 0) == 0, path
assert libc.prctl(38, 1, 0, 0, 0) == 0 and libc.syscall(446, ruleset, 0) == 0  # no new privileges; restrict
os.execvp(command[0], command)
"""


def test_a_plain_codex_lane_reports_from_its_sandbox_while_a_restart_runs(lab):
    # A lane's report holds nothing a restart takes: a plain Codex lane's sandbox cannot write
    # `local/monitors`, where the restart lock is, and its report only appends to the log, which no restart
    # breaks, so it reports from its sandbox, while a restart runs too (#631, #633's gate round 2).
    if not sys.platform.startswith("linux") or ctypes.CDLL(None).syscall(444, None, 0, 1) < 1:
        pytest.skip("this kernel has no Landlock, the sandbox Codex runs a lane in on Linux")
    lab.configure(backend="plain", agent="codex")
    go, sandbox = lab.tmp / "go", lab.tmp / "sandbox.py"
    sandbox.write_text(SANDBOX)
    sandboxed = f"{shlex.quote(sys.executable)} {sandbox} {lab.calls} $1 steward"
    lab.set_behaviour(
        f"""
        while [ ! -e {go} ]; do sleep 0.05; done
        {sandboxed} lane heartbeat --phase testing
        {sandboxed} lane ask --question "ok?" --wait 0
        {sandboxed} lane done --outcome succeeded --body done
        """
    )
    lane = lab.started("--kind", "author")
    with restart._holding([lab.root]) as alone:
        assert alone
        go.touch()
        lab.wait_kind(lane, "lane.done")
    assert [kind for kind in lab.kinds(lane) if kind in ("lane.heartbeat", "lane.ask", "lane.done")] == [
        "lane.heartbeat",
        "lane.ask",
        "lane.done",
    ]
