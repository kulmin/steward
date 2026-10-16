"""A project with one repo whose `origin` is a local bare repo, and fake `claude` and `codex` agents.

The bare remote has `main`, a PR branch `feature` and `refs/pull/7/head` at its tip. Each fake agent records
its arguments, stdin, environment and cwd as `calls/<n>.json`, then runs `behaviour.sh <n> <agent>`.
"""

import contextlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time

from helpers import CHECKOUT, steward, write_script

from steward import cache, dispatch, lanes, process

HAS_TMUX = shutil.which("tmux") is not None
COORDINATOR = {"ORCA_TERMINAL_HANDLE": "term_coordinator", "ORCA_PANE_KEY": "pane_coordinator"}
REMOTE = "git@github.com:kulmin/app.git"

GIT_ENV = {
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
    "GIT_CONFIG_NOSYSTEM": "1",
}
RULE = """\
# Touch it, move it

A lane that changes a controller method moves that method's authorization checks into the service and lowers
the ratchet count in the same PR. Gates verify the count fell for each touched method.
"""

FAKE_AGENT = """\
#!{python}
import json, os, subprocess, sys
calls = {calls!r}
os.makedirs(calls, exist_ok=True)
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
        self.skeleton = (root / "project.toml").read_text()
        self.orca_repo = None
        for agent in ("claude", "codex"):
            script = FAKE_AGENT.format(
                python=sys.executable, calls=str(self.calls), behaviour=str(self.behaviour), agent=agent
            )
            write_script(fake_bin / agent, "").write_text(script)

    def set_behaviour(self, body):
        self.behaviour.write_text(body)

    def configure(self, setup="", author=("touch-it-move-it",), backend="auto", agent="claude", extra=""):
        """Rewrite project.toml from `steward init`'s skeleton with one repo, `app`."""
        repo = f'[[repos]]\nname = "app"\nslug = "kulmin/app"\nsetup = {json.dumps(setup)}\n'
        repo += f'orca_repo = "{self.orca_repo}"\n\n' if self.orca_repo else "\n"
        text = re.sub(r"(?m)^\[dispatch\]$", repo + "[dispatch]", self.skeleton, count=1)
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
        connection = cache.refresh(self.root, os.environ)
        try:
            rows = cache.query(connection, subject=lanes.subject(lane) if lane else None)
            return [{**json.loads(row["line"])} for row in rows]
        finally:
            connection.close()

    def kinds(self, lane):
        return [event["kind"] for event in self.events(lane)]

    def status(self, lane):
        shown = steward("lane", "show", lane, "--json", cwd=self.root)
        return json.loads(shown.stdout)["lane"].get("status")

    def call(self, number):
        path = self.calls / f"{number}.json"
        return json.loads(path.read_text()) if path.exists() else None

    def wait(self, predicate, timeout=30, what="the condition"):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            value = predicate()
            if value:
                return value
            time.sleep(0.05)
        raise AssertionError(f"timed out waiting for {what}")

    def wait_kind(self, lane, kind, count=1):
        self.wait(lambda: self.kinds(lane).count(kind) >= count, what=f"{count} of {kind}")

    def lane_env(self, lane):
        return {"STEWARD_PROJECT": str(self.root), "STEWARD_LANE": lane}

    def agent_env(self, lane):
        """A whole environment as an agent of `lane` has it: `steward` on PATH."""
        path = f"{dispatch.CHECKOUT / 'bin'}{os.pathsep}{os.environ['PATH']}"
        return {**os.environ, **self.lane_env(lane), "PATH": path}


def build(root, tmp_path, fake_bin, monkeypatch):
    for name, value in GIT_ENV.items():
        monkeypatch.setenv(name, value)
    lab = Lab(root, tmp_path, fake_bin)
    seed = tmp_path / "seed"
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
    lab.seed = seed
    git("clone", "--quiet", str(lab.origin), str(lab.source), cwd=tmp_path)
    (root / "rules" / "touch-it-move-it.md").write_text(RULE)
    lab.configure()
    return lab


def plain_lab(project, tmp_path, fake_bin, monkeypatch):
    """The lab with lanes on the plain backend (a generator for a fixture: it stops what the lanes left)."""
    lab = build(project, tmp_path, fake_bin, monkeypatch)
    # A private tmux server per test, never the owner's; background lanes when STEWARD_TMUX names nothing.
    monkeypatch.setenv("TMUX_TMPDIR", str(tmp_path))
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.setenv("STEWARD_TMUX", "steward-test-no-tmux")
    yield lab
    for event in lab.events():
        if event["kind"] == "lane.supervisor":
            process.stop_group(event["data"]["pid"], event["data"]["pid_start"], grace=1)
    if HAS_TMUX:
        subprocess.run(["tmux", "kill-server"], capture_output=True)


def orca_lab(project, tmp_path, fake_bin, monkeypatch):
    """The lab with lanes on the Orca backend, through the fake `orca-ide` (`fakeorca.py`), the coordinator
    in an Orca terminal so that `auto` picks Orca (a generator for a fixture: it stops the fake's workers)."""
    lab = build(project, tmp_path, fake_bin, monkeypatch)
    lab.orca = tmp_path / "orca"
    write_script(
        fake_bin / "orca-ide", f'exec "{sys.executable}" "{CHECKOUT / "tests" / "fakeorca.py"}" "$@"'
    )
    for name, value in {
        "FAKE_ORCA_STATE": lab.orca,
        "FAKE_ORCA_REPOS": json.dumps({"app-src": str(lab.source)}),
        "FAKE_ORCA_CALLS": lab.calls,
        "FAKE_ORCA_BEHAVIOUR": lab.behaviour,
        "FAKE_ORCA_PATH": dispatch.CHECKOUT / "bin",
        **COORDINATOR,
    }.items():
        monkeypatch.setenv(name, str(value))
    # As in a real Orca worktree, a lane finds its project from its GitHub remote, with no flag or variable.
    git("config", "remote.origin.url", REMOTE, cwd=lab.source)
    git("config", f"url.{lab.origin}.insteadOf", REMOTE, cwd=lab.source)
    lab.orca_repo = "app-src"
    lab.configure()
    assert steward("init", str(project)).returncode == 0  # registers kulmin/app
    yield lab
    state = lab.orca / "state.json"
    for worker in json.loads(state.read_text())["dispatches"].values() if state.exists() else []:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(worker["pid"], signal.SIGKILL)
