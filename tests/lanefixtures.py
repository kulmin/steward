"""A project with one repo whose `origin` is a local bare repo, and fake `claude` and `codex` agents.

The bare remote has `main`, a PR branch `feature` and `refs/pull/7/head` at its tip.
"""

import contextlib
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from faketools import CLAUDE_CONFIG, FAKE_AGENT, ORCA_FAKES, accept_bypass, claude_config
from helpers import steward
from rootfixtures import SAMPLES
from systemfixtures import write_script

from steward import (
    agenttmp,
    cache,
    cli,
    dispatch,
    filesystem,
    lanelock,
    lanerecord,
    lanes,
    lease,
    locks,
    plainspawn,
    plaintmux,
    process,
    safefiles,
)

HAS_TMUX = shutil.which("tmux") is not None
# How long Lab.wait waits once nothing it waits for runs, and the most it waits on a lane however long the
# lane runs: twice the 30 s every healthy row met before #279, and short enough that a row whose agent hangs
# fails inside CI's 20-minute job, whose suite takes up to about 15 min on a slow runner (#312, #347, #591).
WAIT, WAIT_CAP = 30, 60
# The model and effort a start names (`lanemodel.chosen`); one a test names itself, after these, wins
CHOSEN = ("--model", "opus", "--effort", "high")
COORDINATOR = {"ORCA_TERMINAL_HANDLE": "term_coordinator", "ORCA_PANE_KEY": "pane_coordinator"}
OTHER = {"ORCA_TERMINAL_HANDLE": "term_other", "ORCA_PANE_KEY": "pane_other"}  # not the coordinator's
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
# Checks in services

A lane that changes a controller method moves that method's authorization checks into the service and lowers
the ratchet count in the same PR. Gates verify the count fell for each touched method.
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
            script = FAKE_AGENT.format(calls=str(self.calls), behaviour=str(self.behaviour), agent=agent)
            write_script(fake_bin / agent, script, interpreter=f"{sys.executable} -IS")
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

    def configure(self, setup="", author=("checks-in-services",), backend="auto", agent="claude", extra=""):
        """Rewrite project.toml from `steward init`'s skeleton with one repo, `app`."""
        repo = f'[[repos]]\nname = "app"\nslug = "kulmin/app"\nsetup = {json.dumps(setup)}\n\n'
        text = re.sub(r"(?m)^\[dispatch\]$", lambda _: repo + "[dispatch]", self.skeleton, count=1)
        text = re.sub(r"(?m)^author = \[\]$", f"author = {json.dumps(list(author))}", text, count=1)
        text = text.replace('backend = "auto"', f'backend = "{backend}"').replace(
            'agent = "claude"', f'agent = "{agent}"'
        )
        (self.root / "project.toml").write_text(text + extra)

    def start(self, *args, spec="Do the thing.", env=None):
        return steward("lane", "start", *CHOSEN, "--spec", "-", *args, cwd=self.root, stdin=spec, env=env)

    def started(self, *args, **kwargs):
        result = self.start(*args, **kwargs)
        assert result.returncode == 0, result.stderr
        return result.stdout.strip()

    def worked(self, *args, did=""):
        """A lane whose agent did `did`, a shell script, in its tree, for a row on what follows. Its start is
        steward's own, run here. On the plain backend the process it starts is no supervisor of an agent, some
        0.3 s of CPU, but does `did` alone, and what those two log and record of an agent that reported done
        and exited is written. On Orca the agent, through the fake, does it and stays."""
        if hasattr(self, "orca"):
            (did_it := self.tmp / "did-it").unlink(missing_ok=True)
            self.set_behaviour(f"{did}\ntouch {did_it}\nexec sleep 60")
            lane = self.started(*args)
            self.wait(did_it.exists, what="the agent's work", lane=lane)
            return lane
        self.behaviour.write_text(did)
        spec = self.tmp / "ended-spec.md"
        spec.write_text("Do the thing.")
        agents = []

        def popen(_, **how):  # one that begins once told, so the start has recorded it as it ran
            argv = ["sh", "-c", 'read -r go; exec >&2; . "$0"', self.behaviour]
            agents.append(subprocess.Popen(argv, **how | {"stdin": subprocess.PIPE}))
            return agents[0]

        with pytest.MonkeyPatch.context() as patched, contextlib.redirect_stdout(io.StringIO()) as said:
            patched.chdir(self.root)
            stand_in = SimpleNamespace(Popen=popen, DEVNULL=subprocess.DEVNULL)
            patched.setattr(plainspawn, "subprocess", stand_in)
            assert cli.main(["lane", "start", *CHOSEN, *args, "--spec", str(spec)]) == 0
        lane = said.getvalue().strip()
        try:
            agents[0].communicate(b"\n", timeout=WAIT_CAP)
        except subprocess.TimeoutExpired:  # the fixture's `stop` ends it
            wrote = (dispatch.worktrees_dir(self.root) / f"{lane}.log").read_text(errors="replace")
            pytest.fail(f"the agent's work still runs after {WAIT_CAP} s; it wrote:\n{wrote}")
        lanerecord.update_record(self.root, lane, ran=True, exited=True)
        done, left = {"outcome": "succeeded", "body": "done"}, {"code": 0, "reason": "the lane is done"}
        for kind, data in (("lane.done", done), ("lane.exited", left)):
            lanes.append(self.root, lane, kind, data, os.environ, by=lanes.actor(lane))
        return lane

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

    def wait_ran(self, lane):
        """Wait until the plain lane's supervisor wrote `ran` to its launch record, as it may after the start
        returned: a test that compares or rewrites the record while the agent runs waits first (#786)."""
        self.wait(lambda: lanerecord.owned(self.root, lane).get("ran"), what="`ran` on record", lane=lane)

    def write_record(self, lane, text=None, *, without=()):
        """Make `text`, which may be no record, the lane's whole launch record, or drop the keys `without`
        from the one it has, as an older steward's lacks them. Written as `lanerecord.update_record` does: a
        `write_text` empties the file first, which a supervisor may read just then (#795)."""
        path, local = lanerecord.record_path(self.root, lane), safefiles.local_dir(self.root)
        with locks.locked(path.with_name(f"{lane}.launch.lock"), top=local, cause="held"):
            if text is None:
                record = lanerecord.owned(self.root, lane)
                text = json.dumps({key: record[key] for key in record if key not in without})
            safefiles.replace(path, text, top=local)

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
    (root / "rules" / "checks-in-services.md").write_text(RULE)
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


def kept(root, lane, *, tree=True):
    """What a retire that keeps the lane says it keeps, with their sizes: its worktree, but one that is gone
    or leads through a link (`tree`), and its own folder."""
    worktree, folder = Path(lanerecord.owned(root, lane)["worktree"]), agenttmp.own_tmp(root, lane)
    said = f"its worktree kept ({filesystem.disk_use(worktree)}), " if tree else ""
    return f"{said}its folder {folder} kept ({filesystem.disk_use(folder)})"
