"""Dispatch: the `DispatchBackend` interface and the backend-independent half of `lane start` (DESIGN §2).

Both backends share the order: the lane id first, then the checkout (a gate's exact PR head, a fix round's PR
branch, or a new branch at the fetched base), then the repo's `setup`, and only then the agent. Every refusal
after the lane id exists is an event of the lane.
"""

from __future__ import annotations

import abc
import functools
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from steward import blobs
from steward.config import Config, Repo
from steward.scrub import SecretError

SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
# Environment the agent and `setup` never inherit: Orca's (so a lane never acts as the Orca terminal it was
# started from) and the agent markers `doctor` reads (so the lane detects its own agent, not the
# coordinator's).
SCRUBBED_PREFIXES = ("ORCA_",)
SCRUBBED_NAMES = ("CLAUDECODE", "CODEX_THREAD_ID", "CODEX_SESSION_ID")
# And no git they run starts git's detached `git maintenance run --auto` (after a commit, fetch or merge),
# which could still be writing into the lane's .git when `lane retire`, or the removal after a failed setup,
# deletes it. As a `git -c` would, it goes last in GIT_CONFIG_PARAMETERS, which outranks every config file,
# GIT_CONFIG_COUNT and an earlier entry, and which reaches every git that git runs.
NO_MAINTENANCE = "'maintenance.auto'='false'"
# What the owner's git in a lane's tree runs with, so it runs no fsmonitor or hook found there.
NOTHING_RUNS = ("-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null")
# What `git status` counts in a tree: new files too, whatever the owner's `status.showUntrackedFiles`, ignored
# ones aside, and a submodule's commit but not its content, which `_held` checks.
STATUS = ("status", "--porcelain", "--untracked-files=normal", "--ignore-submodules=dirty")
# What `git init` wrote in a submodule's config: its formats, and what it found its tree's filesystem holds.
FORMAT = r"^(extensions\.(objectformat|refstorage)|core\.(filemode|symlinks|ignorecase|precomposeunicode))$"
CHECKOUT = Path(__file__).resolve().parent.parent


class Refused(Exception):
    """`lane start` (or another lane command) refuses; the message says why."""


class DispatchBackend(abc.ABC):
    """How lanes run and talk (DESIGN §2). The coordinator side: `prepare` and `remove` (the worktree),
    `start`, `send`, `inbox`, `reply`, `alive` and `stop`; the lane side: `report`, `ask`, `answer` (the
    reply to an ask, once it landed), `check` (unread replies and messages) and `mark_read` (after printing
    them)."""

    name: str

    @abc.abstractmethod
    def prepare(self, lane: str, source: Path, target: Target) -> Path:
        """Make the lane's worktree with `target` checked out and return it. The worktree goes into the lane's
        launch record before anything can refuse, so a refusal leaves it for `remove`."""

    @abc.abstractmethod
    def remove(self, source: Path, worktree: Path, gitdir: Path | None) -> list[str]:
        """Remove a lane's worktree, never its branch; `gitdir` is its launch record's git directory. Returns
        what is still there, and why (`left`); empty once it is gone."""

    @abc.abstractmethod
    def start(self, lane: str) -> None:
        """Launch the agent of a lane whose `lane.started` is written. Under the lane's lock, it sets the
        launch record's `launched` before anything can start the agent, and clears it only on a refusal
        that confirms nothing started; while it is set, the worktree may hold the agent's work."""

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
    def stop(self, lane: str, agent_stopped: bool) -> str | None:
        """Stop the lane's agent, so nothing writes to its worktree after this returns None; else why its
        agent may still write, once it stopped what it could. `agent_stopped`: the owner stopped an agent this
        backend has no record of (`lane retire --agent-stopped`)."""


def lane_env(environ: Mapping[str, str]) -> dict[str, str]:
    """What the agent and `setup` run with: `environ` scrubbed, with git's detached maintenance off."""
    env = {
        name: value
        for name, value in environ.items()
        if not name.startswith(SCRUBBED_PREFIXES) and name not in SCRUBBED_NAMES
    }
    env["GIT_CONFIG_PARAMETERS"] = " ".join(filter(None, [env.get("GIT_CONFIG_PARAMETERS"), NO_MAINTENANCE]))
    return env


def worktrees_dir(root: Path) -> Path:
    """Every backend's lane worktrees, and plain lanes' logs, machine-local: `<root>/local/worktrees/`."""
    return root / "local" / "worktrees"


def git(*args: str, cwd: Path, check: bool = True, env: Mapping[str, str] | None = None) -> str:
    """git in the repository at `cwd`, and no other: git never looks above `cwd` for one, so a directory
    that is no repository (a lane's tree a removal left without its `.git`) refuses, never reaching the
    project root's repository or any other around it. Nor does it start git's detached `git maintenance run
    --auto` (after a commit, fetch or merge), which could still be writing into a .git that steward renames or
    removes: a `-c` outranks every config file and `GIT_CONFIG_*` variable, and reaches the git it runs."""
    ceiling = {"GIT_CEILING_DIRECTORIES": str(Path(cwd).resolve().parent)}
    # Commit text and names git cannot give as UTF-8 come back with replacement characters, never a crash.
    result = subprocess.run(
        ["git", "-c", "maintenance.auto=false", *args],
        cwd=cwd,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        env={**(os.environ if env is None else env), **ceiling},
    )
    if check and result.returncode != 0:
        raise Refused(f"git {' '.join(args)} failed: {result.stderr.strip() or result.stdout.strip()}")
    return result.stdout.strip()


@dataclass(frozen=True)
class Target:
    """What a lane's worktree checks out: `sha`, on `branch` unless detached (a gate)."""

    sha: str
    branch: str | None
    base: str | None  # the remote branch a new branch starts from
    mode: str  # "detached" (gate), "pr-branch" (a fix round) or "new-branch"
    local: str | None = None  # the existing branch's tip as checked, which the fast-forward must still find


def resolve_target(
    source: Path,
    repo: Repo,
    *,
    kind: str,
    pr: int | None,
    head: str | None,
    base: str | None,
    branch: str,
    adopt: tuple[str, str] | None = None,
) -> Target:
    """Fetch what the lane needs from `origin` and decide its checkout, refusing what would be wrong:
    a gate's PR head that is not `head`, and a PR branch or `branch` that another worktree holds or that holds
    commits the remote branch lacks. Any other lane with `pr` works on `branch`, the PR's (`pr_branch`).
    `adopt`: the branch and tip a stopped lane left (`lane start --resume`), which a fix round takes over as
    they are, once the PR's branch is that branch and the tip holds all of `origin`'s. Nothing in the source
    checkout's branches changes here."""
    if kind == "gate":
        ref = f"refs/remotes/origin/pr/{pr}"
        git("fetch", "--quiet", "origin", f"+refs/pull/{pr}/head:{ref}", cwd=source)
        sha = git("rev-parse", f"{ref}^{{commit}}", cwd=source)
        if sha != head:
            raise Refused(f"PR #{pr}'s head is {sha}, not --head {head}")
        return Target(sha, None, None, "detached")
    if pr is not None:
        git("fetch", "--quiet", "origin", f"+refs/heads/{branch}:refs/remotes/origin/{branch}", cwd=source)
        remote = git("rev-parse", f"refs/remotes/origin/{branch}", cwd=source)
        if adopt is None:
            return Target(remote, branch, None, "pr-branch", _local(source, branch, branch))
        stopped, tip = adopt
        if stopped != branch:
            raise Refused(f"PR #{pr}'s branch is {branch}, not {stopped}, the branch of the lane it resumes")
        if not _contains(source, tip, remote):
            raise Refused(f"origin/{branch} has commits that the resumed lane's {tip} lacks")
        return Target(tip, branch, None, "pr-branch", tip)
    base = base or repo.default_branch
    git("fetch", "--quiet", "origin", f"+refs/heads/{base}:refs/remotes/origin/{base}", cwd=source)
    sha = git("rev-parse", f"refs/remotes/origin/{base}", cwd=source)
    return Target(sha, branch, base, "new-branch", _local(source, branch, base))


def pr_branch(source: Path, pr: int) -> str:
    """The branch on `origin` whose tip is PR #`pr`'s head: the branch a lane with `pr` works on, a gate
    excepted. Read from origin, never fetched: no ref moves before the start has checked the name
    (`resolve_target` fetches it). Refused when no branch, or more than one, has that tip."""
    pull = f"refs/pull/{pr}/head"
    lines = git("ls-remote", "origin", pull, "refs/heads/*", cwd=source).splitlines()
    refs = {ref: sha for sha, ref in (line.split("\t", 1) for line in lines)}
    if pull not in refs:
        raise Refused(f"origin has no {pull}, PR #{pr}'s head")
    sha = refs[pull]
    heads = [
        ref.removeprefix("refs/heads/")
        for ref, tip in refs.items()
        if tip == sha and ref.startswith("refs/heads/")
    ]
    if len(heads) != 1:
        where = f"the tips of {', '.join(heads)}" if heads else "the tip of no branch"
        raise Refused(f"PR #{pr}'s head {sha} is {where} on origin, so its branch is unknown")
    (name,) = heads
    return name


def _local(source: Path, name: str, remote: str) -> str | None:
    """The tip of the local branch `name`, which the lane may reuse (a fix round's PR branch, or a branch an
    earlier lane kept), or None when there is none. Refused while another worktree holds it, in any case, or
    while it holds a commit `origin/<remote>` lacks: that is someone's work, left as is."""
    # Before the lookup, which is case-sensitive for a packed ref, so a held Fix is found whether or not fix
    # resolves.
    path = None
    for line in git("worktree", "list", "--porcelain", cwd=source).splitlines():
        if line.startswith("worktree "):
            path = line.removeprefix("worktree ")
        # Case-folded, whatever the filesystem: where it ignores case, refs/heads/Fix is fix's file.
        elif line.casefold() == f"branch refs/heads/{name}".casefold():
            raise Refused(f"branch {name} is checked out in the worktree {path}")
    local = git("rev-parse", "--verify", "--quiet", f"refs/heads/{name}", cwd=source, check=False) or None
    if local is None:
        return None
    if not _contains(source, f"refs/remotes/origin/{remote}", local):
        raise Refused(f"the local branch {name} has commits that origin/{remote} lacks; it is left as is")
    return local


def _contains(source: Path, tip: str, commit: str) -> bool:
    return subprocess.run(["git", "merge-base", "--is-ancestor", commit, tip], cwd=source).returncode == 0


def _at(source: Path, target: Target) -> tuple[list[str], str]:
    """The options and start point that check `target` out. A branch that is absent is made with `-b`, which
    git refuses once it exists, so a branch that appeared since the check is never reset. One that exists is
    fast-forwarded by compare-and-swap from the tip that was checked, so a commit that landed on it since
    makes the start refuse instead of being reset away."""
    if target.branch is None:
        return ["--detach"], target.sha
    if target.local is None:
        return ["-b", target.branch], target.sha
    git("update-ref", f"refs/heads/{target.branch}", target.sha, target.local, cwd=source)
    # A branch name, which checkout and worktree add read as refs/heads/<branch> before a tag or any ref of
    # that short name; refs/heads/<branch> itself would detach.
    return [], target.branch


def add_worktree(source: Path, path: Path, target: Target) -> None:
    """The lane's checkout: `git worktree add` at `path`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    options, start = _at(source, target)
    git("worktree", "add", "--quiet", *options, str(path), start, cwd=source)
    if target.branch:
        # `git push` from the lane updates origin's branch of the same name, whatever pushDefault says.
        for key, value in (
            ("remote", "origin"),
            ("pushRemote", "origin"),
            ("merge", f"refs/heads/{target.branch}"),
        ):
            git("config", f"branch.{target.branch}.{key}", value, cwd=source)


def remove_worktree(source: Path, path: Path, gitdir: Path | None) -> list[str]:
    """Remove a lane's worktree, never its branch. Returns it while it is still there: a file it cannot
    delete."""
    git("worktree", "remove", "--force", str(path), cwd=source, check=False)
    shutil.rmtree(path, ignore_errors=True)
    git("worktree", "prune", cwd=source, check=False)
    return [left(path, gitdir, "git could not delete all of it")] if path.exists() else []


def left(worktree: Path, gitdir: Path | None, cause: str) -> str:
    """A worktree a removal left, as its refusal names it: whether its git link is whole, so what Orca or git
    names holds it, or gone, so only a file nobody may delete holds it, and what clears it."""
    if whole(worktree, gitdir):
        return f"the worktree {worktree}, its git link whole: {cause}; clear that, then retire the lane"
    link = "its git link gone" if gitdir is not None else "no git directory on record"
    return f"the worktree {worktree}, {link}: {cause}; make what is left deletable, then retire the lane"


def whole(worktree: Path, gitdir: Path | None) -> bool:
    """Whether a lane's tree has its git link: the launch record's git directory, and its `.git`."""
    return gitdir is not None and gitdir.is_dir() and (worktree / ".git").exists()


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
    return git(*NOTHING_RUNS, *args, cwd=worktree, env=pinned)


def uncommitted(gitdir: Path, worktree: Path, start: str | None) -> list[str]:
    """The work in a lane's tree that its removal would lose, ignored files aside, for `lane retire` and
    `lane start --resume` to name: the tree's uncommitted changes (a submodule's HEAD off its recorded commit
    among them) and what each submodule holds (`_held`), past what the commit its start checked out (`start`)
    records for it. The submodules' git directories, in the tree's own `modules`, go with it, so one whose
    checkout is gone (`submodule deinit`) is checked as well."""
    found = ["uncommitted changes"] if lane_git(gitdir, worktree, *STATUS) else []
    checked: set[Path] = set()
    tree_git = functools.partial(lane_git, gitdir, worktree)
    found += _submodules(worktree, tree_git, checked, start)
    modules = gitdir / "modules"
    if modules.is_dir():

        def named(path: str) -> str:  # a submodule's git directory keeps its nested ones in `modules`
            return str(Path(path).relative_to(modules)).replace("/modules/", "/")

        def unreadable(error: OSError) -> None:
            found.append(f"submodule {named(error.filename)}, which cannot be checked")

        for directory, dirs, files in os.walk(modules, onerror=unreadable):
            if "HEAD" in files and "objects" in dirs:  # a submodule's git directory
                dirs[:] = ["modules"] if "modules" in dirs else []
                if Path(directory).resolve() not in checked:
                    name = named(directory)
                    pin = _pins(tree_git, start, [name]).get(name)
                    found += _held(Path(directory), None, name, checked, pin)
    return found


def _pins(tree_git: Callable[..., str], start: str | None, paths: list[str]) -> dict[str, str]:
    """The commit that `start` records for each submodule among `paths`, which its checkout fetched from that
    submodule's remote, so the remote has it whether or not a remote branch reaches it (a shallow clone, a
    tag)."""
    if not start or not paths:  # an older steward's record has no `checked_out`
        return {}
    entries = (entry.partition("\t") for entry in tree_git("ls-tree", "-z", start, "--", *paths).split("\0"))
    return {path: info.split()[2] for info, _, path in entries if info.startswith("160000 ")}


def _submodules(
    tree: Path, tree_git: Callable[..., str], checked: set[Path], start: str | None, prefix: str = ""
) -> list[str]:
    """What the submodules checked out in `tree` hold, nested ones too (`_held`), past what `tree`'s commit
    `start` records for them. One holding files but no git counts as changed; one never checked out is
    empty."""
    found = []
    entries = (entry.partition("\t") for entry in tree_git("ls-files", "--stage", "-z").split("\0"))
    paths = list(dict.fromkeys(path for info, _, path in entries if info.startswith("160000 ")))  # gitlinks
    pins = _pins(tree_git, start, paths)
    for path in paths:
        sub, name = tree / path, prefix + path
        try:
            if not sub.is_dir() or not any(sub.iterdir()):
                continue
            link = sub / ".git"
            if link.is_file() and (text := link.read_text(errors="replace")).startswith("gitdir: "):
                source = sub / text.removeprefix("gitdir: ").strip()
            elif link.is_dir():
                source = link
            else:
                found.append(f"uncommitted changes in submodule {name}")
                continue
        except OSError:
            found.append(f"submodule {name}, which cannot be checked")
            continue
        found += _held(source, sub, name, checked, pins.get(path))
    return found


def _held(source: Path, tree: Path | None, name: str, checked: set[Path], pin: str | None) -> list[str]:
    """What submodule `name` holds that only its git directory `source` and its checkout `tree`, if any,
    keep: changes in its files or its index, ignored files aside, and commits its HEAD, branches or stash
    reach that none of its remotes has, nor `pin`, the commit its checkout fetched. Its own git would read the
    config and hooks a lane wrote in `source`, so a scratch git directory of the owner's reads its objects
    (`alternates`), refs, index and stash there as data, in the formats and with the filesystem settings its
    config names (`FORMAT`), never the owner's defaults. A submodule that cannot be read so counts as holding
    work."""
    checked.add(source.resolve())
    held = []
    try:
        with tempfile.TemporaryDirectory() as scratch:
            # `--file` reads no `include`, so reading it runs nothing; a setting it lacks is git's default.
            read = ("config", "--file", str(source / "config"), "--get-regexp", FORMAT)
            config = git(*read, cwd=Path(scratch), check=False)
            settings = dict(line.partition(" ")[::2] for line in config.splitlines())
            formats = (
                f"--object-format={settings.pop('extensions.objectformat', 'sha1')}",
                f"--ref-format={settings.pop('extensions.refstorage', 'files')}",
            )
            git("init", "--quiet", "--bare", "--template=", *formats, scratch, cwd=Path(scratch))
            Path(scratch, "objects", "info", "alternates").write_text(f"{(source / 'objects').resolve()}\n")
            for data in ("refs", "reftable"):
                if (source / data).is_dir():
                    shutil.copytree(source / data, Path(scratch, data), symlinks=True, dirs_exist_ok=True)
            for data in ("HEAD", "packed-refs", "shallow", "index", "logs/refs/stash"):
                if (source / data).is_file():  # with its mtime, which git's racily-clean check reads
                    Path(scratch, data).parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source / data, Path(scratch, data))
            env = {**os.environ, "GIT_DIR": scratch, **({"GIT_WORK_TREE": str(tree)} if tree else {})}
            settings["core.untrackedCache"] = "false"
            options = [arg for key, value in settings.items() for arg in ("-c", f"{key}={value}")]
            sub_git = functools.partial(git, *NOTHING_RUNS, *options, cwd=tree or Path(scratch), env=env)
            pushed = ("--not", "--remotes", *([pin] if pin else []))
            if sub_git("rev-list", "--count", "HEAD", "--branches", "--reflog", *pushed) != "0":
                held.append(f"commits or stashes not pushed in submodule {name}")
            if tree:
                if sub_git(*STATUS):
                    held.append(f"uncommitted changes in submodule {name}")
                held += _submodules(tree, sub_git, checked, pin, f"{name}/")
    except (Refused, OSError):
        held.append(f"submodule {name}, which cannot be checked")
    return held


def unpushed(record: dict) -> list[str]:
    """The revisions of a lane's work no remote has, for `lane_git`: its HEAD's commits that are on no remote,
    nor on its branch once a lane resumed it (`resumed_by`) and holds it now, which steward never deletes,
    nor, while no agent was launched (`launched`), in what its start checked out (`checked_out`), as a
    resume's stopped lane's tip, so only commits made there since count."""
    held = [f"refs/heads/{record['branch']}"] if record.get("resumed_by") else []
    if not record.get("launched", True) and record.get("checked_out"):  # an older steward's record has none
        held.append(record["checked_out"])
    return ["HEAD", "--not", "--remotes", *held]


def write_mcp_config(worktree: Path) -> Path:
    """The lane's generated per-role MCP config, empty for every role in phase 1 (§7 fills it in 1b). It lives
    next to the worktree, never in it, so it can neither change a tracked file nor be committed."""
    config = worktree.with_name(f"{worktree.name}.mcp.json")
    config.write_text('{"mcpServers": {}}\n')
    return config


def run_setup(repo: Repo, worktree: Path, environ: Mapping[str, str]) -> tuple[int, bytes]:
    """Run the repo's `setup` in the new worktree, with the agent's environment (`lane_env`)."""
    if not repo.setup:
        return 0, b""
    result = subprocess.run(
        ["sh", "-c", repo.setup],
        cwd=worktree,
        env=lane_env(environ),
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
