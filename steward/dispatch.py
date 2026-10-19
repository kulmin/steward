"""Dispatch: the `DispatchBackend` interface and the backend-independent half of `lane start` (DESIGN §2).

Both backends share the order: the lane id first, then the checkout (a gate's exact PR head, a fix round's PR
branch, or a new branch at the fetched base), then the repo's `setup`, and only then the agent. Every refusal
after the lane id exists is an event of the lane.
"""

from __future__ import annotations

import abc
import os
import re
import shutil
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from steward import blobs, cache
from steward.config import Config, Repo
from steward.scrub import SecretError

SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
# Environment the agent and `setup` never inherit: Orca's (so a lane never acts as the Orca terminal it was
# started from) and the agent markers `doctor` reads (so the lane detects its own agent, not the
# coordinator's).
SCRUBBED_PREFIXES = ("ORCA_",)
SCRUBBED_NAMES = ("CLAUDECODE", "CODEX_THREAD_ID", "CODEX_SESSION_ID")
CHECKOUT = Path(__file__).resolve().parent.parent


class Refused(Exception):
    """`lane start` (or another lane command) refuses; the message says why."""


class WorkerLeft(Refused):
    """`start` refuses, but an agent it could not stop may still run in the worktree, which so stays.
    `dispatch` is the Orca dispatch that may run it, when one is known; `lane retire` stops it."""

    def __init__(self, message: str, dispatch: str | None = None):
        super().__init__(message)
        self.dispatch = dispatch


class DispatchBackend(abc.ABC):
    """How lanes run and talk (DESIGN §2). The coordinator side: `prepare` and `remove` (the worktree),
    `start`, `send`, `inbox`, `reply`, `alive` and `stop`; the lane side: `report`, `ask`, `answer` (the
    reply to an ask, once it landed), `check` (unread replies and messages) and `mark_read` (after printing
    them)."""

    name: str

    @abc.abstractmethod
    def prepare(self, lane: str, source: Path, target: Target) -> tuple[Path, bool]:
        """Make the lane's worktree with `target` checked out. Returns it, and whether the start created
        `target.branch`; a refusal leaves no worktree behind."""

    @abc.abstractmethod
    def remove(self, source: Path, worktree: Path, branch: str | None) -> list[str]:
        """Remove a lane's worktree, and `branch` when given (one the start created, holding nothing new).
        Returns what is still there, and why; empty once all of it is gone."""

    def retire(self, source: Path, worktree: Path) -> None:
        """Remove a retired lane's worktree; Refused when it could not, and the lane is not retired."""
        left = self.remove(source, worktree, None)
        if left:
            raise Refused(f"could not remove {'; '.join(left)}")

    @abc.abstractmethod
    def start(self, lane: str) -> None:
        """Launch the agent of a lane whose `lane.started` is written; Refused leaves nothing running."""

    @abc.abstractmethod
    def send(self, lane: str, text: str) -> str:
        """Steer a lane; returns the message id."""

    @abc.abstractmethod
    def reply(self, lane: str, ask: str, text: str) -> str:
        """Answer a lane's ask; returns the reply id."""

    @abc.abstractmethod
    def inbox(self, interval: float, undelivered: Callable[[], bool]) -> None:
        """Bring the lane reports that reached the coordinator into the log, where `steward inbox` reads
        them. Given a watcher's `interval`, it waits for them where the backend can; once `undelivered`
        (checked after each batch) says the log holds an entry no delivery holds, it returns no later than
        one interval after it started, or at once when that has passed."""

    @abc.abstractmethod
    def report(self, lane: str, kind: str, data: dict) -> str:
        """A lane's `done`, `heartbeat` or `escalation`; returns its id."""

    @abc.abstractmethod
    def ask(self, lane: str, question: str, options: list[str]) -> str:
        """Ask the coordinator; returns the ask id at once, before any wait."""

    @abc.abstractmethod
    def answer(self, lane: str, ask: str, wait: float) -> dict | None:
        """The reply to `ask` (its `text` resolved) if it lands within `wait` seconds, else None. A backend
        may return at once; the caller then asks again until its own wait is over."""

    @abc.abstractmethod
    def check(self, lane: str) -> list[dict]:
        """The lane's unread replies and messages, oldest first."""

    @abc.abstractmethod
    def mark_read(self, lane: str, ids: list[str], via: str) -> None:
        """Record that the lane printed these replies or messages; called only after printing them."""

    @abc.abstractmethod
    def alive(self, lane: str) -> bool:
        """Whether the lane's process (or worker) runs."""

    @abc.abstractmethod
    def stop(self, lane: str, agent_stopped: bool) -> None:
        """Stop the lane's agent, so nothing writes to its worktree after this returns. `agent_stopped`: the
        owner stopped an agent this backend has no record of (`lane retire --agent-stopped`)."""


def scrubbed(environ: Mapping[str, str]) -> dict[str, str]:
    return {
        name: value
        for name, value in environ.items()
        if not name.startswith(SCRUBBED_PREFIXES) and name not in SCRUBBED_NAMES
    }


def worktrees_dir(root: Path, environ: Mapping[str, str]) -> Path:
    """Machine-local: `~/.local/share/steward/worktrees/<project-id>/`, never under the project root."""
    data_home = environ.get("XDG_DATA_HOME") or os.path.join(os.path.expanduser("~"), ".local", "share")
    return Path(data_home) / "steward" / "worktrees" / cache.project_id(root)


def git(*args: str, cwd: Path, check: bool = True, env: Mapping[str, str] | None = None) -> str:
    # Commit text and names git cannot give as UTF-8 come back with replacement characters, never a crash.
    result = subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, encoding="utf-8", errors="replace", env=env
    )
    if check and result.returncode != 0:
        raise Refused(f"git {' '.join(args)} failed: {result.stderr.strip() or result.stdout.strip()}")
    return result.stdout.strip()


def has_ref(source: Path, ref: str) -> bool:
    return git("rev-parse", "--verify", "--quiet", ref, cwd=source, check=False) != ""


@dataclass(frozen=True)
class Target:
    """What a lane's worktree checks out: `sha`, on `branch` unless detached (a gate)."""

    sha: str
    branch: str | None
    base: str | None  # the remote branch a new branch starts from
    mode: str  # "detached" (gate), "pr-branch" (a fix round) or "new-branch"
    local: str | None = None  # a fix round's local branch as checked, which the fast-forward must still find


def resolve_target(
    source: Path,
    repo: Repo,
    *,
    kind: str,
    pr: int | None,
    head: str | None,
    base: str | None,
    branch: str,
) -> Target:
    """Fetch what the lane needs from `origin` and decide its checkout, refusing what would be wrong:
    a gate's PR head that is not `head`, a PR branch held by another worktree or holding local-only commits,
    and a new branch whose name exists. Nothing in the source checkout's branches changes here."""
    if kind == "gate":
        sha = _fetch_pull(source, pr)
        if sha != head:
            raise Refused(f"PR #{pr}'s head is {sha}, not --head {head}")
        return Target(sha, None, None, "detached")
    if pr is not None:
        sha = _fetch_pull(source, pr)
        heads = [
            line.split("\t", 1)[1].removeprefix("refs/heads/")
            for line in git("ls-remote", "origin", "refs/heads/*", cwd=source).splitlines()
            if line.startswith(sha + "\t")
        ]
        if len(heads) != 1:
            where = f"the tips of {', '.join(heads)}" if heads else "the tip of no branch"
            raise Refused(f"PR #{pr}'s head {sha} is {where} on origin, so its branch is unknown")
        (name,) = heads
        git("fetch", "--quiet", "origin", f"+refs/heads/{name}:refs/remotes/origin/{name}", cwd=source)
        holder = _worktree_holding(source, name)
        if holder:
            raise Refused(f"branch {name} of PR #{pr} is checked out in the worktree {holder}")
        remote = git("rev-parse", f"refs/remotes/origin/{name}", cwd=source)
        local = git("rev-parse", "--verify", "--quiet", f"refs/heads/{name}", cwd=source, check=False) or None
        if (
            local
            and subprocess.run(["git", "merge-base", "--is-ancestor", local, remote], cwd=source).returncode
        ):
            raise Refused(f"the local branch {name} has commits that origin/{name} lacks; it is left as is")
        return Target(remote, name, None, "pr-branch", local)
    base = base or repo.default_branch
    git("check-ref-format", "--branch", base, cwd=source)
    git("check-ref-format", "--branch", branch, cwd=source)
    git("fetch", "--quiet", "origin", f"+refs/heads/{base}:refs/remotes/origin/{base}", cwd=source)
    if has_ref(source, f"refs/heads/{branch}"):
        raise Refused(f"branch {branch} already exists; it is left as is (pass another --branch)")
    return Target(git("rev-parse", f"refs/remotes/origin/{base}", cwd=source), branch, base, "new-branch")


def _fetch_pull(source: Path, pr: int | None) -> str:
    ref = f"refs/remotes/origin/pr/{pr}"
    git("fetch", "--quiet", "origin", f"+refs/pull/{pr}/head:{ref}", cwd=source)
    return git("rev-parse", f"{ref}^{{commit}}", cwd=source)


def _worktree_holding(source: Path, branch: str) -> str | None:
    path = None
    for line in git("worktree", "list", "--porcelain", cwd=source).splitlines():
        if line.startswith("worktree "):
            path = line.removeprefix("worktree ")
        elif line == f"branch refs/heads/{branch}":
            return path
    return None


def add_worktree(source: Path, path: Path, target: Target) -> bool:
    """The plain backend's checkout: `git worktree add` at `path`. True when it created `target.branch`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if target.mode == "detached":
        git("worktree", "add", "--quiet", "--detach", str(path), target.sha, cwd=source)
    elif target.mode == "pr-branch":
        _fast_forward(source, target)
        git("worktree", "add", "--quiet", str(path), target.branch, cwd=source)
    else:
        git("worktree", "add", "--quiet", "-b", target.branch, str(path), target.sha, cwd=source)
    return _track(path, target)


def checkout(source: Path, path: Path, target: Target) -> bool:
    """The Orca backend's checkout, in the worktree Orca already made at `path`: `git checkout`, so the lane
    never stays on Orca's own branch and base. True when it created `target.branch`."""
    if target.mode == "detached":
        git("checkout", "--quiet", "--detach", target.sha, cwd=path)
    elif target.mode == "pr-branch":
        _fast_forward(source, target)
        git("checkout", "--quiet", target.branch, cwd=path)
    else:  # git refuses an existing <branch>, so a branch that appeared since the check is never reset
        git("checkout", "--quiet", "-b", target.branch, target.sha, cwd=path)
    return _track(path, target)


def _fast_forward(source: Path, target: Target) -> None:
    # A compare-and-swap from the local tip that was checked (or from none), so a commit that lands on the
    # branch in between makes the start refuse instead of being reset away.
    git("update-ref", f"refs/heads/{target.branch}", target.sha, target.local or "0" * 40, cwd=source)


def _track(path: Path, target: Target) -> bool:
    if target.branch:
        # `git push` from the lane updates origin's branch of the same name, whatever pushDefault says.
        for key, value in (
            ("remote", "origin"),
            ("pushRemote", "origin"),
            ("merge", f"refs/heads/{target.branch}"),
        ):
            git("config", f"branch.{target.branch}.{key}", value, cwd=path)
    return target.mode == "new-branch" or (target.mode == "pr-branch" and target.local is None)


def remove_worktree(source: Path, path: Path, branch: str | None) -> list[str]:
    """Remove a lane's worktree, and `branch` when given (one the lane start created, holding nothing new);
    returns what is still there (a file it cannot delete keeps the tree, a branch git keeps stays)."""
    git("worktree", "remove", "--force", str(path), cwd=source, check=False)
    shutil.rmtree(path, ignore_errors=True)
    git("worktree", "prune", cwd=source, check=False)
    if branch:
        git("branch", "-D", branch, cwd=source, check=False)
    left = [f"the worktree {path}"] if path.exists() else []
    if branch and has_ref(source, f"refs/heads/{branch}"):
        left.append(f"the branch {branch} in {source}")
    return left


def git_dirs(gitdir: Path) -> list[Path]:
    """The git directories a commit or push in the worktree of `gitdir` writes, and no more: the repo's
    objects, refs and reflogs, and the worktree's own git directory `gitdir` (which Codex's sandbox otherwise
    keeps read-only as the target of the cwd's `.git` pointer). The repo's `config` and `hooks` stay read-only
    to a Codex lane, so it cannot plant anything that later runs outside its sandbox, in the owner's checkout
    or another lane."""
    shared = [gitdir.parent.parent / name for name in ("objects", "refs", "logs")]
    for directory in shared:
        directory.mkdir(exist_ok=True)
    return [*shared, gitdir]


def lane_git(gitdir: Path, worktree: Path, *args: str) -> str:
    """Run git in a lane's worktree from the coordinator's side. That git runs as the owner, outside any
    sandbox, so it reads no git directory or config a lane can redirect: the git directory is `gitdir`, the
    launch record's, and the shared one is its repo's, never what the worktree's `.git` pointer or the git
    directory's `commondir` name (a live lane may flip either at any time). A repo whose worktrees read their
    own config (which the lane's git directory holds) is refused, and fsmonitor and hooks, which git would run
    as the owner, are off."""
    common = gitdir.parent.parent  # git keeps a worktree's git directory at <common>/worktrees/<id>
    worktree_config = git(
        "config", "--file", "config", "--type=bool", "extensions.worktreeConfig", cwd=common, check=False
    )
    if worktree_config == "true":
        raise Refused(
            f"the worktrees of {common} read their own config, which a lane may write; inspect it by hand"
        )
    pinned = {
        **os.environ,
        "GIT_DIR": str(gitdir),
        "GIT_COMMON_DIR": str(common),
        "GIT_WORK_TREE": str(worktree),
    }
    return git(
        "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", *args, cwd=worktree, env=pinned
    )


def write_mcp_config(worktree: Path) -> Path:
    """The lane's generated per-role MCP config, empty for every role in phase 1 (§7 fills it in 1b). It lives
    next to the worktree, never in it, so it can neither change a tracked file nor be committed."""
    config = worktree.with_name(f"{worktree.name}.mcp.json")
    config.write_text('{"mcpServers": {}}\n')
    return config


def run_setup(repo: Repo, worktree: Path, environ: Mapping[str, str]) -> tuple[int, bytes]:
    """Run the repo's `setup` in the new worktree, with the agent's scrubbed environment."""
    if not repo.setup:
        return 0, b""
    result = subprocess.run(
        ["sh", "-c", repo.setup],
        cwd=worktree,
        env=scrubbed(environ),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    return result.returncode, result.stdout


def output_ref(root: Path, output: bytes) -> str:
    """Setup output as a blob; output the scrubber refuses is replaced by the refusal, never stored."""
    try:
        return blobs.put(root, output)
    except SecretError as error:
        return str(error)


def snippets(config: Config, kind: str) -> list[tuple[str, str]]:
    """The rule snippets for a lane kind, in `project.toml` order; a missing one refuses the start."""
    found = []
    for name in config.rules[kind]:
        path = config.root / "rules" / f"{name}.md"
        try:
            found.append((name, path.read_text()))
        except (OSError, UnicodeDecodeError) as error:
            raise Refused(f"the {kind} rule snippet {name} cannot be read: {path}: {error}") from None
    return found


def contract(kind: str) -> str:
    """The lane contract (DESIGN §1): the steward-lane skill, and for a gate the steward-gate skill too."""
    names = ("steward-lane", "steward-gate") if kind == "gate" else ("steward-lane",)
    return "\n\n".join((CHECKOUT / "skills" / name / "SKILL.md").read_text() for name in names)


def preamble(
    config: Config,
    lane: str,
    kind: str,
    repo: Repo,
    worktree: Path,
    target: Target,
    *,
    issue: int | None,
    pr: int | None,
) -> str:
    """The project preamble: who and where the lane is."""
    if target.mode == "detached":
        checkout = f"{target.sha} (detached: the exact head under review)"
    elif target.mode == "pr-branch":
        checkout = f"branch {target.branch} at {target.sha}; `git push` updates the PR"
    else:
        checkout = f"new branch {target.branch} at origin/{target.base} ({target.sha})"
    lines = [
        f"# Steward lane {lane}",
        "",
        f"- Project: {config.root.name} ({config.root})",
        f"- Lane: {lane}, kind {kind}",
        f"- Repo: {repo.slug}, worktree {worktree}",
        f"- Checkout: {checkout}",
    ]
    lines += [f"- Issue: #{issue}"] if issue else []
    lines += [f"- PR: #{pr}"] if pr else []
    return "\n".join(lines)


def compose(*parts: str) -> str:
    """The one brief order (DESIGN §1, §2): preamble, contract, brief, then each rule snippet verbatim."""
    return "\n\n".join(parts)
