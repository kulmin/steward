"""A project with one repo whose `origin` is a local bare repo, and fake `claude` and `codex` agents.

The bare remote has `main`, a PR branch `feature` and `refs/pull/7/head` at its tip. Each fake agent records
its arguments, stdin, environment and cwd as `calls/<n>.json`, then runs `behaviour.sh <n> <agent>`.
"""

import contextlib
import json
import os
import re
import select
import shlex
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

from helpers import CHECKOUT, ORCA_FAKES, SAMPLES, TIMEOUT, steward, unbound, write_script

from steward import cache, dispatch, lanelock, lanerecord, lanes, lease, plainspawn, plaintmux, process

HAS_TMUX = shutil.which("tmux") is not None
# How long Lab.wait waits once nothing it waits for runs, and the most it waits on a lane however long the
# lane runs: twice the 30 s every healthy row met before #279, and short enough that a row whose agent hangs
# fails inside CI's 20-minute job, whose suite takes up to about 15 min on a slow runner (#312, #347, #591).
WAIT, WAIT_CAP = 30, 60
COORDINATOR = {"ORCA_TERMINAL_HANDLE": "term_coordinator", "ORCA_PANE_KEY": "pane_coordinator"}
OTHER = {"ORCA_TERMINAL_HANDLE": "term_other", "ORCA_PANE_KEY": "pane_other"}  # not the coordinator's
# Claude's config as an Orca lab's HOME holds it, as Claude writes it (`claude_config`): the owner's account
# and other projects, none of them a lane's
CLAUDE_CONFIG = {
    "numStartups": 7,
    "tipsHistory": {},
    "oauthAccount": {"displayName": "Zoë Ørsted", "scopes": ["user:inference", "user:profile"]},
    "cachedRatio": 0.5,
    "projects": {"/elsewhere": {"hasTrustDialogAccepted": True, "allowedTools": [], "lastCost": 1.25}},
}


def claude_config(config):
    """`config` as Claude Code writes its config: `JSON.stringify(config, null, 2)`, past ASCII as it is."""
    return json.dumps(config, indent=2, ensure_ascii=False)


# A JSON value nested past what Python's json reads, a RecursionError, on every Python 3.11+ (#572)
DEEP = "[" * 1_000_000 + "]" * 1_000_000


def accept_bypass(home):
    """Claude's user settings in `home` as accepting its Bypass Permissions warning writes them (#572)."""
    (home / ".claude").mkdir(exist_ok=True)
    (home / ".claude" / "settings.json").write_text('{\n  "skipDangerousModePermissionPrompt": true\n}')


GIT_ENV = {
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
    "GIT_CONFIG_NOSYSTEM": "1",
}
# GitHub as a gate's start reads it (`gate.breaker`): the lanes' account, and each PR's reviews as the lab's
# reviews.json holds them, none until a test writes it
GATE_GH = """case "$*" in
"api user --jq .login") echo steward-bot ;;
"api --paginate repos/kulmin/app/pulls/"*"/reviews?per_page=100") cat "{reviews}" 2>/dev/null || echo "[]" ;;
*) echo "the lab's gh serves no $*" >&2; exit 1 ;;
esac"""
RULE = """\
# Touch it, move it

A lane that changes a controller method moves that method's authorization checks into the service and lowers
the ratchet count in the same PR. Gates verify the count fell for each touched method.
"""
# What `lane start` refuses to give an agent (#193), as a brief, a rule snippet and a setup, and its refusal:
# a lone CR in a brief whose other line breaks are CRLF, a bidi override in the snippet, a C0 in the setup.
UNCARRIED = {
    "brief": ("Do the\r\nbig\rthing.\r\n", RULE, "", "the brief (--spec) holds U+000D at line 2, column 4"),
    "snippet": (
        "Do the thing.\n",
        "A " + chr(0x202E) + "rule.\n",
        "",
        "the author rule snippet touch-it-move-it holds U+202E at line 1, column 3",
    ),
    "setup": (
        "Do the thing.\n",
        RULE,
        "make" + chr(0x7),
        "repo app's setup holds U+0007 at line 1, column 5",
    ),
}

FAKE_AGENT = """\
#!{python} -IS
import json, os, subprocess, sys, time
calls = {calls!r}
os.makedirs(calls, exist_ok=True)
here = (os.getcwd(), os.path.realpath(os.getcwd()))
if {agent!r} == "claude" and "-p" not in sys.argv:
    # Interactive, as `steward launch` runs it in an Orca lane's terminal: its trust dialog in a folder its
    # config does not trust (or FAKE_CLAUDE_DIALOG), which it shows until it ends; else its SessionStart
    # hooks, its prompt, and the task Orca types into it (`fakeorca`)
    config = os.path.join(os.environ.get("CLAUDE_CONFIG_DIR") or os.environ["HOME"], ".claude.json")
    try:
        with open(config) as file:
            projects = json.load(file).get("projects", {{}})
    except (OSError, ValueError, AttributeError):
        projects = {{}}
    if os.environ.get("FAKE_CLAUDE_DIALOG") or not any(
        projects.get(path, {{}}).get("hasTrustDialogAccepted") for path in here
    ):
        print("Do you trust the files in this folder?", flush=True)
        time.sleep(3600)
    settings = json.loads(sys.argv[sys.argv.index("--settings") + 1])
    for hook in settings.get("hooks", {{}}).get("SessionStart", []):
        for each in hook["hooks"]:
            subprocess.run(each["command"], shell=True, check=True)
if {agent!r} == "codex" and "exec" not in sys.argv:
    # Interactive, as `steward launch` runs it in an Orca lane's terminal: its trust dialog in a folder no
    # `-c projects` override trusts (or FAKE_CODEX_DIALOG), which it shows until it ends; else its prompt,
    # where Orca names it codex (`fakeorca`), and the task Orca types into it
    import tomllib
    settings = [value for flag, value in zip(sys.argv, sys.argv[1:]) if flag == "-c"]
    projects = {{}}
    for setting in settings:
        projects |= tomllib.loads(setting).get("projects", {{}}) if setting.startswith("projects=") else {{}}
    if os.environ.get("FAKE_CODEX_DIALOG") or not any(
        projects.get(path, {{}}).get("trust_level") == "trusted" for path in here
    ):
        print("Do you trust the contents of this directory?", flush=True)
        time.sleep(3600)
    marked = os.path.join(os.environ["FAKE_ORCA_STATE"], os.environ["ORCA_TERMINAL_HANDLE"] + ".agent")
    with open(marked, "w") as at:
        at.write("codex")
if "-p" not in sys.argv if {agent!r} == "claude" else "exec" not in sys.argv:
    typed = os.path.join(os.environ["FAKE_ORCA_STATE"], os.environ["ORCA_TERMINAL_HANDLE"] + ".input")
    while not os.path.exists(typed):
        time.sleep(0.05)
    with open(typed) as file:
        stdin = file.read()
else:
    stdin = sys.stdin.read()
number = len(os.listdir(calls)) + 1
record = {{"argv": sys.argv[1:], "stdin": stdin, "cwd": os.getcwd(), "env": dict(os.environ)}}
# Written aside, then linked in whole, so a reader never sees a partial call, and never over another
# agent's that took the same number.
staging = os.path.join(os.path.dirname(calls), f".call-{{os.getpid()}}.json")
with open(staging, "w") as file:
    json.dump(record, file)
while True:
    try:
        os.link(staging, os.path.join(calls, f"{{number}}.json"))
        break
    except FileExistsError:
        number += 1
os.unlink(staging)
sys.stdout.flush()
sys.exit(subprocess.run(["sh", {behaviour!r}, str(number), {agent!r}]).returncode)
"""


def git(*args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


class Lab:
    """The fixture: a project, its repo and remote, the fake agents and helpers to watch a lane."""

    def __init__(self, root, tmp_path, fake_bin):
        self.root, self.tmp, self.bin = root, tmp_path, fake_bin
        self.origin = tmp_path / "origin.git"
        self.source = root / "src" / "app"
        self.calls = tmp_path / "calls"
        self.behaviour = tmp_path / "behaviour.sh"
        self.behaviour.write_text("exit 0\n")
        self.tmux_socket = plaintmux.server(root)  # steward's own server's, which the root's lanes reach
        self.skeleton = (root / "project.toml").read_text()
        for agent in ("claude", "codex"):
            script = FAKE_AGENT.format(
                python=sys.executable, calls=str(self.calls), behaviour=str(self.behaviour), agent=agent
            )
            write_script(fake_bin / agent, "").write_text(script)
        self.reviews = tmp_path / "reviews.json"
        write_script(fake_bin / "gh", GATE_GH.format(reviews=self.reviews))

    def set_behaviour(self, body):
        self.behaviour.write_text(body)

    def ignore(self, pattern):
        """Push a tracked .gitignore of `pattern` to origin's main, as a repo ignores its build's output: a
        retire never counts what it ignores as work, as it would what the shared info/exclude ignores
        (#121)."""
        git("fetch", "--quiet", "origin", "main", cwd=self.seed)
        git("checkout", "--quiet", "--detach", "FETCH_HEAD", cwd=self.seed)
        (self.seed / ".gitignore").write_text(f"{pattern}\n")
        git("add", ".gitignore", cwd=self.seed)
        git("commit", "--quiet", "-m", "ignore", cwd=self.seed)
        git("push", "--quiet", "origin", "HEAD:main", cwd=self.seed)

    def configure(self, setup="", author=("touch-it-move-it",), backend="auto", agent="claude", extra=""):
        """Rewrite project.toml from `steward init`'s skeleton with one repo, `app`."""
        repo = f'[[repos]]\nname = "app"\nslug = "kulmin/app"\nsetup = {json.dumps(setup)}\n\n'
        text = re.sub(r"(?m)^\[dispatch\]$", lambda _: repo + "[dispatch]", self.skeleton, count=1)
        text = re.sub(r"(?m)^author = \[\]$", f"author = {json.dumps(list(author))}", text, count=1)
        text = text.replace('backend = "auto"', f'backend = "{backend}"').replace(
            'agent = "claude"', f'agent = "{agent}"'
        )
        (self.root / "project.toml").write_text(text + extra)

    def start(self, *args, spec="Do the thing.", env=None):
        return steward("lane", "start", "--spec", "-", *args, cwd=self.root, stdin=spec, env=env)

    def started(self, *args, **kwargs):
        result = self.start(*args, **kwargs)
        assert result.returncode == 0, result.stderr
        return result.stdout.strip()

    def events(self, lane=None):
        connection = cache.refresh(self.root)
        try:
            rows = cache.query(connection, subject=lanes.subject(lane) if lane else None)
            return [{**json.loads(row["line"])} for row in rows]
        finally:
            connection.close()

    def kinds(self, lane):
        return [event["kind"] for event in self.events(lane)]

    def status(self, lane):
        """The status `steward lane show` shows of `lane`, a lane id or its dispatch's, from the refreshed
        cache."""
        connection = cache.refresh(self.root)
        try:
            ident = lanerecord.resolve(self.root, lane, owner=False)
            row = connection.execute("SELECT status FROM lanes WHERE id = ?", (ident,)).fetchone()
        finally:
            connection.close()
        return row and row["status"]

    def call(self, number):
        path = self.calls / f"{number}.json"
        return json.loads(path.read_text()) if path.exists() else None

    def wait(self, predicate, what="the condition", lane=None):
        """Wait WAIT until `predicate` holds. On what a `lane`'s agent or supervisor writes, a deadline that
        finds either still running gives it another WAIT, so load never cuts them short, up to WAIT_CAP in
        all, so one that runs on without writing still fails, and shows what the agent wrote (#279)."""
        began = time.monotonic()
        deadline = began + WAIT
        while not (value := predicate()):
            now = time.monotonic()
            if now >= deadline and lane and self.running(lane):
                deadline = now + WAIT
            if now >= min(deadline, began + WAIT_CAP):
                said = f"timed out waiting for {what} after {now - began:.0f} s"
                if lane is None:
                    raise AssertionError(said)
                worker = self.worker(lanerecord.record(self.root, lane) or {}) or {}
                logs = [
                    dispatch.worktrees_dir(self.root) / f"{lane}.log",
                    self.tmp / "orca" / f"{worker.get('terminal')}.log",
                ]
                output = "".join(log.read_text(errors="replace") for log in logs if log.exists())
                still = ", while the lane still runs" if self.running(lane) else ""
                raise AssertionError(f"{said}{still}; the lane's agent wrote:\n{output}")
            time.sleep(0.05)
        return value

    def wait_kind(self, lane, kind, count=1):
        self.wait(lambda: self.kinds(lane).count(kind) >= count, what=f"{count} of {kind}", lane=lane)

    def wait_unlocked(self, lane, kind, count=1):
        """Wait for the lane's `count`-th `kind`, then until the supervisor that wrote it under the lane's
        lock lets go of it: a relaunch or a tick that finds the lock held does nothing (#324)."""
        self.wait_kind(lane, kind, count)
        with lanelock.locked(self.root, lane):
            pass

    def running(self, lane):
        """Whether the lane's plain supervisor (as steward judges it) or the fake Orca's worker of it still
        runs, from the moment the lane exists, though its record names no supervisor pid or dispatch yet."""
        record = lanerecord.record(self.root, lane) or {}
        worker = self.worker(record)
        return plainspawn.running(record) or (
            worker is not None and process.start_time(worker["pid"]) is not None
        )

    def worker(self, record):
        """The fake Orca's last worker in the launch record's worktree, which Orca knows before the record
        names its dispatch."""
        state = self.tmp / "orca" / "state.json"
        workers = json.loads(state.read_text())["dispatches"].values() if state.exists() else []
        return next(
            (worker for worker in reversed(list(workers)) if worker["worktree"] == record.get("worktree")),
            None,
        )

    def reported(self, lane):
        """Settle the lane's Orca dispatch as its agent does with Orca's own `worker_done`, which steward's
        log does not see until the inbox pulls it: orca-ide 1.4.305's stop leaves one whose brief it typed as
        it is (`stop_unknown`)."""
        dispatched = next(event["data"] for event in self.events(lane) if event["kind"] == "lane.dispatched")
        ids = ["--task-id", dispatched["task"], "--dispatch-id", dispatched["dispatch"]]
        argv = ["orca-ide", "orchestration", "send", "--type", "worker_done", "--outcome", "failed"]
        subprocess.run([*argv, "--subject", "gone", *ids, "--json"], check=True, capture_output=True)

    def lane_env(self, lane):
        return {"STEWARD_PROJECT": str(self.root), "STEWARD_LANE": lane}

    def agent_env(self, lane):
        """A whole environment as an agent of `lane` has it: `steward` on PATH."""
        path = f"{dispatch.CHECKOUT / 'bin'}{os.pathsep}{os.environ['PATH']}"
        return {**os.environ, **self.lane_env(lane), "PATH": path}


def build(root, tmp_path, fake_bin, monkeypatch, made):
    for name, value in GIT_ENV.items():
        monkeypatch.setenv(name, value)
    lab = Lab(root, tmp_path, fake_bin)
    seed = lab.seed = tmp_path / "seed"
    # The clone's origin is GitHub's kulmin/app, as a retire requires; the test HOME's git config sends it
    # here, by a prefix shorter than that URL, so a rewrite of the whole URL, as a lane may write, would win.
    rewrite = f"url.{lab.origin.with_suffix('')}.insteadOf"
    git("config", "--global", rewrite, "https://github.com/kulmin/app", cwd=tmp_path)
    # A root of one name has one host id in a worker (`project`), so its lab's repos, the lease too, are one
    made = made / root.name
    repos = {lab.origin: made / "origin.git", seed: made / "seed", lab.source: made / "app"}
    if made.joinpath("app").exists():  # the worker's first lab made them: a copy is the same repos, at once
        for path, template in repos.items():
            shutil.copytree(template, path, symlinks=True)
        git("remote", "set-url", "origin", str(lab.origin), cwd=seed)
    else:
        git("init", "--quiet", "--bare", "--initial-branch=main", str(lab.origin), cwd=tmp_path)
        git("clone", "--quiet", str(lab.origin), str(seed), cwd=tmp_path)
        (seed / "README").write_text("app\n")
        (seed / ".steward").mkdir()  # a repo may track this name; a lane's generated config never touches it
        (seed / ".steward" / "mcp.json").write_text('{"mcpServers": {"the-repos-own": {}}}\n')
        git("add", "README", ".steward", cwd=seed)
        git("commit", "--quiet", "-m", "base", cwd=seed)
        git("push", "--quiet", "origin", "HEAD:main", cwd=seed)
        git("checkout", "--quiet", "-b", "feature", cwd=seed)
        git("commit", "--quiet", "--allow-empty", "-m", "pr work", cwd=seed)
        git("push", "--quiet", "origin", "feature", cwd=seed)
        git("update-ref", "refs/pull/7/head", git("rev-parse", "HEAD", cwd=seed), cwd=lab.origin)
        git("clone", "--quiet", "https://github.com/kulmin/app.git", str(lab.source), cwd=tmp_path)
        hold(lab.origin, (root / "local" / "host-id").read_text().strip())
        for path, template in repos.items():
            shutil.copytree(path, template, symlinks=True, ignore=SAMPLES)
    (root / "rules" / "touch-it-move-it.md").write_text(RULE)
    lab.configure()
    # Claude's config in the test's HOME, where steward records a Claude Orca lane's worktree trusted, and
    # its user settings, where the owner accepted its Bypass Permissions warning once (#572)
    home = Path(os.environ["HOME"])
    (home / ".claude.json").write_text(claude_config(CLAUDE_CONFIG))
    accept_bypass(home)
    monkeypatch.setenv("STEWARD_TMUX", "steward-test-no-tmux")  # plain lanes run in the background
    return lab


def hold(origin, host, epoch=1, parent=None, released_at=None):
    """The lease, held by `host` on `origin` (or released at `released_at`), as a lab's root holds it so that
    its dispatch and merge checks pass: a lease commit after `parent` put there by hand, with no event; its
    SHA."""
    message = lease.Lease("", host, epoch, "lab", "2026-01-01T00:00:00.000Z", released_at).message()

    def run(*args, stdin=""):
        done = subprocess.run(args, cwd=origin, input=stdin, check=True, capture_output=True, text=True)
        return done.stdout.strip()

    after = ("-p", parent) if parent else ()
    commit = run("git", "commit-tree", *after, run("git", "mktree"), stdin=message)
    run("git", "update-ref", lease.REF, commit)
    return commit


def stop(lab):
    """Stop what the lab's lanes left on either backend: each plain supervisor, each of the fake Orca's
    workers, and the test's own tmux server. A group steward cannot identify as a lane's is left alone: its
    number may be another's now."""
    for event in lab.events():
        if event["kind"] == "lane.supervisor" and event["data"].get("pid"):
            lane = event["subject"].removeprefix("lane:")
            with contextlib.suppress(process.Unidentified):
                process.stop_group(
                    event["data"]["pid"], event["data"].get("pid_start"), 1, marker=f"STEWARD_LANE={lane}"
                )
    path = lab.tmp / "orca" / "state.json"  # none while the fake Orca carried out no command
    state = json.loads(path.read_text()) if path.exists() else {}
    for worker in [*state.get("dispatches", {}).values(), *state.get("terminals", {}).values()]:
        with contextlib.suppress(ProcessLookupError, PermissionError):  # macOS: a group of zombies is EPERM
            os.killpg(worker["pid"], signal.SIGKILL)
    if HAS_TMUX:
        subprocess.run(["tmux", "-S", str(lab.tmux_socket), "kill-server"], capture_output=True)


def plain_lab(project, tmp_path, fake_bin, monkeypatch, made):
    """The lab with lanes on the plain backend (a generator for a fixture: it stops what the lanes left)."""
    lab = build(project, tmp_path, fake_bin, monkeypatch, made / "lab")
    yield lab
    stop(lab)


def orca_lab(project, tmp_path, fake_bin, monkeypatch, made):
    """The lab with lanes on the Orca backend, through the fake `orca-ide` (`fakeorca.py`), the coordinator
    in an Orca terminal at its root so that `auto` picks Orca and Orca takes its commands (a generator for a
    fixture, as `plain_lab` is)."""
    lab = build(project, tmp_path, fake_bin, monkeypatch, made / "lab")
    lab.orca = tmp_path / "orca"
    write_script(fake_bin / "orca-ide", ORCA_FAKES["stateful"])
    for name, value in {
        "FAKE_ORCA_STATE": lab.orca,
        "FAKE_ORCA_CALLS": lab.calls,
        "FAKE_ORCA_BEHAVIOUR": lab.behaviour,
        "FAKE_ORCA_PATH": dispatch.CHECKOUT / "bin",
        **COORDINATOR,
        "ORCA_WORKTREE_ID": f"repo_root::{project}",
    }.items():
        monkeypatch.setenv(name, str(value))
    monkeypatch.chdir(project)
    yield lab
    stop(lab)


class Session:
    """An agent's session at `cwd`: a process named as its agent's, which runs each command it is given
    through a shell of its own, as the agent's tool does, until it `end`s. Started by `launcher` (`steward
    root`) when one is given, which execs it. With `wrapped`, as npm's `codex`: one waits for the other."""

    def __init__(self, directory, agent, cwd, *args, launcher=(), env=None, wrapped=False):
        directory.mkdir(exist_ok=True)
        loop = 'while read -r line; do sh -c "$line"; done'
        starts = f'if [ -z "$INNER" ]; then INNER=1 "$0" "$@"; exit; fi\n{loop}' if wrapped else loop
        script = self.script = write_script(directory / agent, starts)
        env = {**os.environ, "PATH": f"{directory}{os.pathsep}{os.environ['PATH']}", **(env or {})}
        pipes = {"stdin": subprocess.PIPE, "stdout": subprocess.PIPE, "stderr": subprocess.STDOUT}
        self.process = subprocess.Popen(
            [*(launcher or [script]), *args], cwd=cwd, env=env, text=True, **pipes
        )

    def steward(self, *args):
        """Run `steward` with `args` in the session: its exit status and what it printed."""
        launcher = shlex.quote(str(CHECKOUT / "bin" / "steward"))
        self.process.stdin.write(f"{launcher} {shlex.join(args)}; echo exit $?\n")
        self.process.stdin.flush()
        said = []
        while not (line := self.process.stdout.readline()).startswith("exit "):
            assert line, f"the session ended: {said}"
            said.append(line)
        return int(line.split()[1]), "".join(said)

    def nest(self, *args, script=None):
        """Run an agent of the same name, or `script`, with `args` directly under the session, no shell left
        between, as `bash -lc '<one command>'` leaves none: it runs each later command until the session
        ends."""
        self.process.stdin.write(f"INNER=1 exec {shlex.join([str(script or self.script), *args])}\n")

    def end(self):
        """End the session, then wait for the watchers its `steward adopt` or `steward root` armed
        (`unbound`)."""
        self.process.stdin.close()
        self.process.wait(timeout=TIMEOUT)
        self.process.stdout.close()
        unbound(self.process.pid)


class Watching:
    """A `steward watch` subprocess whose lines are read as it prints them."""

    def __init__(
        self, name, root, env=None, interval=0.1, launcher=(CHECKOUT / "bin" / "steward",), stdin=None
    ):
        self.process = subprocess.Popen(
            [*launcher, "watch", *name.split(), "--interval", str(interval)],  # `checks <group>` too
            cwd=root,
            stdin=stdin,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env={**os.environ, **(env or {})},
        )
        self.buffer = b""

    def line(self, timeout=20):
        deadline = time.monotonic() + timeout
        while b"\n" not in self.buffer:
            left = deadline - time.monotonic()
            if left <= 0 or not select.select([self.process.stdout], [], [], left)[0]:
                raise AssertionError(f"no line within {timeout} s")
            chunk = os.read(self.process.stdout.fileno(), 4096)
            if not chunk:
                raise AssertionError(f"the watcher exited ({self.process.wait(timeout=timeout)})")
            self.buffer += chunk
        line, _, self.buffer = self.buffer.partition(b"\n")
        return line.decode()

    def until(self, path):
        """Wait WAIT for `path`, which a check this watcher runs writes; else stop the watcher and show its
        stderr, so a watcher that never runs the check fails by name rather than hang CI's job (#284)."""
        deadline = time.monotonic() + WAIT
        while not path.exists():
            if time.monotonic() >= deadline:
                self.process.kill()
                self.process.wait()
                ready = select.select([self.process.stderr], [], [], 0)[0]
                said = os.read(self.process.stderr.fileno(), 2**16).decode(errors="replace") if ready else ""
                raise AssertionError(
                    f"timed out waiting for {path.name} after {WAIT} s; the watcher wrote:\n{said}"
                )
            time.sleep(0.05)

    def quiet(self, seconds=1.0):
        """Several ticks print nothing."""
        ready = select.select([self.process.stdout], [], [], seconds)[0]
        assert not self.buffer and not ready, os.read(self.process.stdout.fileno(), 4096)

    def rest(self):
        """Every line printed before the process ended, once it has, and its stderr."""
        self.process.wait(timeout=20)
        lines = (self.buffer + self.process.stdout.read()).decode().splitlines()
        self.buffer = b""
        return lines, self.process.stderr.read().decode()

    def stop(self):
        self.process.send_signal(signal.SIGTERM)
        assert self.process.wait(timeout=20) == 0, self.process.stderr.read().decode()


def fake_orca(lab):
    return json.loads((lab.orca / "state.json").read_text())


def data_of(lab, lane, kind):
    return next(event["data"] for event in lab.events(lane) if event["kind"] == kind)


def run_mailbox(lab):
    return [entry for entry in fake_orca(lab)["messages"].values() if entry["to_handle"] == "run:run_test"]


def taken(lab):
    return all(entry["read"] for entry in run_mailbox(lab))


def orca_send(lab, lane, kind, *args):
    ids = data_of(lab, lane, "lane.dispatched")
    ids = ["--task-id", ids["task"], "--dispatch-id", ids["dispatch"], "--from", ids["terminal"]]
    sent = subprocess.run(
        ["orca-ide", "orchestration", "send", "--type", kind, *ids, *args, "--json"], capture_output=True
    )
    assert sent.returncode == 0, sent.stdout


DONE = ["--subject", "done", "--body", "found it", "--outcome", "succeeded"]
