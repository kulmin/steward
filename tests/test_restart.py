"""`steward watch restart` (#631): a coordinator's session and Orca's app go on after steward restarted each
onto the version installed, at a safe point, and steward installs nothing. On a fake host: agents whose
transcripts say which version runs and whether a turn is on, an Orca whose terminals are tmux panes, which
outlive its app as Orca's daemons do, an app that is a process of its own, and a fake of every installer,
which must never run. Each tick is the watcher's, run here, so the rows order it by events."""

import contextlib
import json
import os
import shlex
import signal
import subprocess
import sys
import types
import uuid

import pytest
from helpers import CHECKOUT, initialised, soon, steward, write_script
from lanefixtures import plain_lab

from steward import cache, events, lanes, launch, orca, process, restart, watch

INSTALLERS = ("apt", "apt-get", "dpkg", "snap", "flatpak", "npm", "brew", "curl", "wget", "gh", "pip")
OLD = {"claude": "2.1.347", "codex": "0.177.4"}
NEW = {"claude": "2.1.350", "codex": "0.178.0"}

# An agent: `--version` names the one installed now; a session writes its transcript as the version installed
# as it started, and records its start. One steward started again runs `steward adopt` first, as the
# coordinator's skill has it, and records what it said; then each starts a child of its own: a Claude root the
# relay, as its Monitor, a Codex one a task, which steward must end with the session.
AGENT = r"""
import json, os, signal, subprocess, sys, uuid
from pathlib import Path

name, args, host = Path(sys.argv[0]).name, sys.argv[1:], Path(os.environ["FAKE_HOST"])
if args[:1] in (["update"], ["install"], ["upgrade"]):
    with open(host / "installs", "a") as file:
        file.write(f"{name} {' '.join(args)}\n")
    sys.exit(0)
runs = (host / f"{name}.installed").read_text().strip()
if args[:1] == ["--version"]:
    print(f"{runs} ({name})")
    sys.exit(0)
if name == "claude":
    sid = args[args.index("--resume" if "--resume" in args else "--session-id") + 1]
    home = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    path = home / "projects" / "-fake" / f"{sid}.jsonl"
    rows = [{"type": "user"}, {"type": "assistant"}, {"type": "system", "subtype": "turn_duration"}]
    rows = [{**row, "version": runs, "cwd": os.getcwd(), "sessionId": sid} for row in rows]
else:
    sid = args[args.index("resume") + 1] if "resume" in args else str(uuid.uuid4())
    found = list(Path(os.environ["CODEX_HOME"]).glob(f"sessions/*/*/*/rollout-*-{sid}.jsonl"))
    day = Path(os.environ["CODEX_HOME"], "sessions/2026/12/15")
    path = found[0] if found else day / f"rollout-x-{sid}.jsonl"
    meta = {"type": "session_meta", "payload": {"id": sid, "cli_version": runs, "cwd": os.getcwd()}}
    turn = [{"type": "event_msg", "payload": {"type": kind}} for kind in ("task_started", "task_complete")]
    rows = [meta, *turn]
path.parent.mkdir(parents=True, exist_ok=True)
with open(path, "a") as file:
    file.writelines(json.dumps(row) + "\n" for row in rows)
with open(host / "starts", "a") as file:
    started = {"agent": name, "pid": os.getpid(), "args": args, "runs": runs, "path": str(path)}
    file.write(json.dumps(started) + "\n")
steward = os.path.join(os.environ["STEWARD_CHECKOUT"], "bin", "steward")
if any(arg.startswith("Steward restarted") for arg in args):
    said = subprocess.run([steward, "adopt"], capture_output=True, text=True)
    (host / "adopt").write_text(said.stdout + said.stderr)
    os.replace(host / "adopt", host / f"adopt.{os.getpid()}")
child = subprocess.Popen([steward, "watch", "relay"] if name == "claude" else ["sleep", "3600"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
with open(host / "children", "a") as file:
    file.write(f"{child.pid}\n")
signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
while True:
    signal.pause()
"""

# Orca: `--version` names the one installed; `status --json` the app that runs, in its recorded answer (a
# scratch orca-ide 1.4.309's), or as 1.4.305's source answers while none runs; a terminal is a tmux pane,
# `term_<n>` for `%<n>`, whose shell gets Orca's variables, as Orca's has.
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
    print((host / "orca.installed").read_text().strip())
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
if args[:2] == ["terminal", "show"]:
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

# Orca's app: it runs the Orca installed as it started, and records that, its command line and environment.
# Its daemon's terminal host, which it starts the first time, runs a lane's terminal and outlives it, as
# Orca's does (#631's live run); a lane it runs in its own processes, as before Orca's daemons, ends with it.
APP = r"""
import json, os, signal, subprocess, sys
from pathlib import Path

host = Path(os.environ["FAKE_HOST"])
version = (host / "orca.installed").read_text().strip()
if (host / "app.fails").exists():
    sys.exit(1)
if (host / "app.lane").exists():
    subprocess.Popen(["sleep", "3600"], cwd=(host / "app.lane").read_text())
if (host / "app.hosted").exists():
    terminals = os.path.join(os.path.dirname(sys.argv[0]), "orca-terminal-host")
    subprocess.Popen([terminals, (host / "app.hosted").read_text()], start_new_session=True)
    (host / "app.hosted").unlink()
(host / "app.json").write_text(json.dumps({"pid": os.getpid(), "version": version}))
with open(host / "apps", "a") as file:
    file.write(json.dumps({"pid": os.getpid(), "argv": sys.argv, "environ": dict(os.environ)}) + "\n")
signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
while True:
    signal.pause()
"""


class Host(types.SimpleNamespace):
    def installed(self, name, version):
        (self.dir / f"{name}.installed").write_text(version)

    def starts(self):
        return self.lines("starts")

    def apps(self):
        return self.lines("apps")

    def ticked(self, roots):
        """Wait for the first tick of each of `roots`' own restart watcher, which asks Orca's `status` once,
        as `steward root` armed it: its next is a minute on, so each tick that acts here is the test's."""
        soon(
            lambda: [call[:1] for call in self.lines("orca-calls")].count(["status"]) >= roots, "first ticks"
        )

    def spawn(self, argv, **how):
        started = subprocess.Popen(argv, **how)
        with open(self.dir / "children", "a") as file:
            file.write(f"{started.pid}\n")
        return started

    def lines(self, name):
        path = self.dir / name
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def installs(self):
        path = self.dir / "installs"
        return path.read_text() if path.exists() else ""

    def turn(self, start, on):
        """Begin a turn in the transcript of the session `start` names, or end it."""
        if start["agent"] == "claude":
            row = {"type": "user"} if on else {"type": "system", "subtype": "turn_duration"}
        else:
            row = {"type": "event_msg", "payload": {"type": "task_started" if on else "task_complete"}}
        with open(start["path"], "a") as file:
            file.write(json.dumps(row) + "\n")


@pytest.fixture
def host(tmp_path, fake_bin, monkeypatch):
    directory = tmp_path / "host"
    directory.mkdir()
    monkeypatch.setenv("FAKE_HOST", str(directory))
    monkeypatch.setenv("STEWARD_CHECKOUT", str(CHECKOUT))
    for name, body in {"claude": AGENT, "codex": AGENT, "orca-ide": ORCA}.items():
        write_script(fake_bin / name, "").write_text(f"#!{sys.executable}\n{body}")
    for name in INSTALLERS:
        write_script(fake_bin / name, f'echo "{name} $*" >> "{directory}/installs"')
    manager = directory / "manager.env"
    shown = f'[ "$*" = "--user show-environment" ] && exec cat "{manager}"'
    write_script(fake_bin / "systemctl", f'{shown}\necho "systemctl $*" >> "{directory}/installs"')
    write_script(
        fake_bin / "open", f'echo "$@" > "{directory}/opened"\n[ "$1" = -g ] && "$2/Contents/MacOS/Orca" &'
    )
    session = {"HOME": os.environ["HOME"], "FAKE_HOST": str(directory), "DISPLAY": ":7", "XAUTHORITY": "/x"}
    manager.write_text("".join(f"{name}={value}\n" for name, value in session.items()))
    fake = Host(dir=directory, bin=fake_bin, manager=manager)
    for name, version in {**OLD, "orca": orca.PROVEN}.items():
        fake.installed(name, version)
    yield fake
    subprocess.run(["tmux", "kill-server"], capture_output=True)
    path = directory / "children"
    children = [int(line) for line in path.read_text().splitlines()] if path.exists() else []
    apps = [each["pid"] for each in fake.apps()]
    below = [pid for app in apps for pid in process.below(app)]
    path = directory / "hosts"
    hosts = (
        [int(pid) for line in path.read_text().splitlines() for pid in line.split()] if path.exists() else []
    )
    for pid in [*children, *hosts, *below, *apps, *(each["pid"] for each in fake.starts())]:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)


def tmux(*args):
    said = subprocess.run(["tmux", *args], capture_output=True, text=True, check=True)
    return said.stdout.strip()


def ancestors(pid):
    while pid > 1:
        yield pid
        pid = int(
            subprocess.run(["ps", "-o", "ppid=", "-p", str(pid)], capture_output=True, text=True).stdout
        )


def root_in(project, agent, terminal):
    """Start the root with `steward root` in `terminal`: an Orca terminal, a tmux pane, or none (a process of
    the test's); its environment, as the watchers it arms get it, and the pane it runs in."""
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


# Every root a watcher runs for: Claude's on either backend, Codex's in its Orca terminal (DESIGN §2, Known
# limits: nothing wakes a Codex root elsewhere, so nothing is armed for it)
ROOTS = [("claude", "orca"), ("claude", "tmux"), ("claude", "none"), ("codex", "orca")]


@pytest.mark.parametrize(("agent", "terminal"), ROOTS, ids=["-".join(each) for each in ROOTS])
def test_a_coordinator_goes_on_resumed_on_the_harness_installed_once_it_is_between_turns(
    project, host, agent, terminal, monkeypatch
):
    monkeypatch.chdir(project)  # where a coordinator's watchers run
    environ, pane = root_in(project, agent, terminal)
    soon(lambda: watch.armed(project) and len(host.starts()) == 1, "the root")
    host.ticked(1)
    (old,) = host.starts()
    record = watch.armed(project)
    assert record["pid"] == old["pid"] and old["runs"] == OLD[agent]
    alone = {**os.environ, "STEWARD_LANE": "x", "CODEX_HOME": str(host.dir / "lane")}
    lane = subprocess.Popen([host.bin / agent, "--session-id", str(uuid.uuid4())], env=alone, cwd=host.dir)
    soon(lambda: len(host.starts()) == 2, "the lane's agent")
    message = {"message": "msg_1", "type": "status", "body": "hi"}  # a delivery that arrives meanwhile
    events.append(project, "inbox.message", actor="monitor:inbox", data=message, environ=environ)

    restart._tick(project, environ)  # nothing newer is installed
    host.installed(agent, NEW[agent])
    host.turn(old, on=True)
    restart._tick(project, environ)  # in a turn
    host.turn(old, on=False)
    with restart.held_off(project):  # a lane starts or retires
        restart._tick(project, environ)
        assert len(host.starts()) == 2 and watch.armed(project)["pid"] == old["pid"]

    restart._tick(project, environ)
    new = host.starts()[-1]
    assert len(host.starts()) == 3 and new["runs"] == NEW[agent]
    prompt = launch.AGAIN.format(agent=agent)
    resumed = (
        ["--resume", record["session"], prompt] if agent == "claude" else ["resume", old_id(old), prompt]
    )
    assert new["args"][-3:] == resumed
    soon(lambda: (now := watch.armed(project)) and now["pid"] == new["pid"], "the new root on record")
    assert not process.alive(old["pid"], record["started"])

    def children():
        return [int(line) for line in (host.dir / "children").read_text().splitlines()]

    assert not process.alive(children()[0], process.start_time(children()[0]))  # the old session's ended
    assert process.alive(lane.pid, process.start_time(lane.pid))  # a lane runs on, on its harness

    # In its terminal, or a new tmux session; where the coordinator goes on as one: its adoption is ready,
    # a Claude root's relay is to be armed again, as none runs, and each watcher runs for it alone.
    shells = dict(
        line.split() for line in tmux("list-panes", "-a", "-F", "#{pane_id} #{pane_pid}").splitlines()
    )
    (runs,) = (each for each, shell in shells.items() if int(shell) in ancestors(new["pid"]))
    assert runs == pane if pane else len(shells) == 1
    said = host.dir / f"adopt.{new['pid']}"
    soon(said.exists, "its adoption")
    adopted = said.read_text()
    assert adopted.startswith(f"ready: this {agent} session (pid {new['pid']}) coordinates "), adopted
    assert ("next: arm `steward watch relay`" in adopted) is (agent == "claude")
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


def old_id(start):
    return json.loads(open(start["path"]).readline())["payload"]["id"]


def app_in(tmp_path, host, platform, *args):
    """Start Orca's app, installed where `platform` installs it, with `args`; its executable, and the
    environment a watcher reaches its CLI with: on a Mac, the CLI's in the app's bundle (`orca._name`)."""
    if platform == "darwin":
        bundle = tmp_path / "Applications" / "Orca.app" / "Contents"
        executable, cli = bundle / "MacOS" / "Orca", bundle / "Resources" / "bin" / "orca"
        cli.parent.mkdir(parents=True)
        write_script(cli, "").write_text(f"#!{sys.executable}\n{ORCA}")
        environ = {**os.environ, "ORCA_CLI_COMMAND": str(cli)}
    else:
        executable, environ = tmp_path / "opt" / "Orca" / "orca-ide", dict(os.environ)
    executable.parent.mkdir(parents=True, exist_ok=True)
    write_script(executable, "").write_text(f"#!{sys.executable}\n{APP}")
    hosting = (
        f'cd "$1" && sleep 3600 &\necho $! > "{host.dir}/hosted"\necho $$ $! >> "{host.dir}/hosts"\nwait'
    )
    write_script(executable.parent / "orca-terminal-host", hosting)
    subprocess.Popen([executable, *args], start_new_session=True)
    soon(lambda: len(host.apps()) == 1, "Orca's app")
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
    # between turns, no lane starts or retires, and no lane's process is one of the app's, which its end would
    # end; lanes whose terminals run in Orca's daemons run on, as the coordinators do. On Linux as the app was
    # started, in the user manager's environment and nothing else; on a Mac by `open`, in the background.
    monkeypatch.chdir(project)
    old, new = ("1.4.300", orca.PROVEN) if onto == "proven" else (orca.PROVEN, "1.4.399")
    host.installed("orca", old)
    other = initialised(tmp_path / "other", made)
    roots = {each: root_in(each, "claude", "none")[0] for each in (project, other)}
    soon(lambda: all(watch.armed(each) for each in roots) and len(host.starts()) == 2, "both roots")
    host.ticked(2)
    (host.dir / "app.hosted").write_text(str(lane_at(project, tmp_path, "lane_hosted")))
    (host.dir / "app.lane").write_text(str(in_app := lane_at(other, tmp_path, "lane_app")))
    executable, environ = app_in(tmp_path, host, platform, "--disable-features=Vulkan")
    soon((host.dir / "hosted").exists, "the lane in Orca's terminal host")
    hosted = int((host.dir / "hosted").read_text())
    if platform == "darwin":
        monkeypatch.setattr(restart, "sys", types.SimpleNamespace(platform="darwin"))
    (app,) = host.apps()
    host.installed("orca", new)

    before = {each: watch.armed(each)["pid"] for each in roots}
    (theirs,) = (each for each in host.starts() if each["pid"] == before[other])
    host.turn(theirs, on=True)  # the other project's coordinator is in a turn
    restart._tick(project, environ)
    assert len(host.apps()) == 1
    host.turn(theirs, on=False)
    restart._tick(project, environ)  # a lane runs in the app's own processes
    assert len(host.apps()) == 1
    with restart.held_off(other):  # a lane of the other project starts or retires
        ((inside, _),) = process.inside(str(in_app))[0]
        os.kill(inside, signal.SIGTERM)
        (host.dir / "app.lane").unlink()
        soon(lambda: process.start_time(inside) is None, "the lane in the app to end")
        restart._tick(project, environ)
        assert len(host.apps()) == 1

    restart._tick(project, environ)
    (_, again) = host.apps()
    assert process.start_time(app["pid"]) is None
    assert orca.running(environ) == (again["pid"], new)
    if platform == "linux":
        assert again["argv"] == app["argv"] == [str(executable), "--disable-features=Vulkan"]
        manager = dict(line.split("=", 1) for line in host.manager.read_text().splitlines())
        assert {k: v for k, v in again["environ"].items() if k not in ("LC_CTYPE", "PWD")} == manager
    else:
        assert (host.dir / "opened").read_text().split() == ["-g", str(executable.parents[2])]
    assert process.start_time(hosted) is not None  # what runs in Orca's terminals runs on
    assert {each: watch.armed(each)["pid"] for each in roots} == before
    (done,) = logged(project, "restart.done")
    assert (done["data"]["from"], done["data"]["to"]) == (old, new)
    proved = [event["subject"] for event in logged(project, "restart.unproven")]
    assert proved == ([] if onto == "proven" else [f"orca:{new}"])

    restart._tick(project, environ)
    restart._tick(other, roots[other])  # once per version, whichever project's watcher looks
    assert len(host.apps()) == 2 and host.installs() == ""


def test_a_restart_that_cannot_be_made_leaves_the_old_running_says_so_once_and_waits_for_a_newer_version(
    project, host, tmp_path, monkeypatch
):
    monkeypatch.setattr(restart, "READY_WAIT", 3.0)  # for the app that does not start
    # Orca: a user manager with no display, where an app started would find none (2026-12-15), then an app
    # that does not start; a session: one in no terminal, with no tmux to start one in.
    monkeypatch.chdir(project)
    environ, _ = root_in(project, "claude", "none")
    soon(lambda: watch.armed(project) and host.starts(), "the root")
    host.ticked(1)
    _, orca_environ = app_in(tmp_path, host, "linux")
    (app,) = host.apps()
    host.manager.write_text(f"HOME={os.environ['HOME']}\nFAKE_HOST={host.dir}\n")
    host.installed("orca", "1.4.400")
    restart._tick(project, orca_environ)
    restart._tick(project, orca_environ)
    assert orca.running(orca_environ) == (app["pid"], orca.PROVEN)
    (said,) = logged(project, "restart.failed")
    assert said["subject"] == "restart:orca" and "names no DISPLAY or WAYLAND_DISPLAY" in said["data"]["text"]
    assert f"Orca {orca.PROVEN} runs" in said["data"]["text"]

    host.manager.write_text(f"HOME={os.environ['HOME']}\nFAKE_HOST={host.dir}\nWAYLAND_DISPLAY=wayland-1\n")
    (host.dir / "app.fails").touch()
    host.installed("orca", "1.4.401")  # a newer one is tried
    restart._tick(project, orca_environ)
    texts = [event["data"]["text"] for event in logged(project, "restart.failed")]
    assert len(texts) == 2 and "no Orca runs: start it" in texts[1] and orca.running(orca_environ) is None
    restart._tick(project, orca_environ)
    assert len(logged(project, "restart.failed")) == 2

    record = watch.armed(project)
    host.installed("claude", NEW["claude"])
    without = {**environ, "PATH": str(host.bin)}  # its fakes alone: no tmux
    restart._tick(project, without)
    restart._tick(project, without)
    session = [event for event in logged(project, "restart.failed") if event["subject"] == "restart:claude"]
    assert len(session) == 1 and "the old session runs on" in session[0]["data"]["text"]
    assert watch.armed(project)["pid"] == record["pid"] and host.installs() == ""


@pytest.fixture
def lab(project, tmp_path, fake_bin, monkeypatch, made):
    yield from plain_lab(project, tmp_path, fake_bin, monkeypatch, made)


def test_a_lane_start_and_its_retire_wait_while_a_restart_runs(lab):
    # A restart holds the lock alone, which each holds shared from its first step that Orca's restart would
    # break, so neither runs then; the restarts above wait for each in turn (`held_off`).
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
