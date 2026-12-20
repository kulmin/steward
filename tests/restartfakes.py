"""The programs on the fake host of the restart watcher's tests (`restartfixtures`), each as its source: the
agents, Orca's CLI and its app, and the user manager. A fake's source begins with the parts it shares
(`BEGIN`, `UNTOLD`, `WRITE`)."""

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
