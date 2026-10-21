"""Dispatch: the `DispatchBackend` interface and the backend-independent half of `lane start` (DESIGN §2).

Both backends share the order: the lane id first, then the checkout (a gate's exact PR head, a fix round's PR
branch, or a new branch at the fetched base), then the repo's `setup`, and only then the agent. Every refusal
after the lane id exists is an event of the lane.
"""

from __future__ import annotations

import abc
import os
import re
import shlex
import shutil
import signal
import subprocess
import tempfile
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

from steward import blobs
from steward.config import Config, Repo
from steward.project import GITHUB_REMOTE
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
# Every git steward runs reads config a lane may write: the shared repository's, any file it includes, and the
# attributes in `info/attributes` and the lane's tree. None of it makes that git run a command or reach a host
# (#132), by this allowlist, which `git`, the one way steward runs git, applies to every call. From
# git-config(1) and githooks(5), 2.32 to current: no transport at all (`GIT_ALLOW_PROTOCOL`, which outranks
# every `protocol.*.allow`), so nothing a transport runs or reaches, an ssh command, an askpass or a
# credential helper, an http proxy, an upload-pack, a remote helper, a URL rewrite, an `ext::` URL, a
# promisor's lazy fetch nor a submodule's; and no editor, which the environment names over config. A `remote`
# call allows https, ssh and file, and runs where no repository's config is read (`git`).
NO_COMMANDS = {"GIT_ALLOW_PROTOCOL": "", "GIT_EDITOR": ":", "GIT_SEQUENCE_EDITOR": ":"}
# And as `-c`, which outranks every config file: no detached `git maintenance run --auto` (after a commit,
# fetch or merge), which could still be writing into a .git that steward renames or removes; no fsmonitor
# (empty is off both to the hook path of git 2.35 and before and to the bool since); no hook in any hooks
# directory; no external diff, alternate refs command or gpg program; no signature check that `log` runs
# unasked; and no submodule's git, which reads that submodule's config.
OFF = (
    "maintenance.auto=false",
    "advice.graftFileDeprecated=false",
    "core.fsmonitor=",
    "core.hooksPath=/dev/null",
    "diff.external=",
    "core.alternateRefsCommand=",
    "gpg.program=",
    "gpg.openpgp.program=",
    "gpg.x509.program=",
    "gpg.ssh.program=",
    "gpg.ssh.defaultKeyCommand=",
    "log.showSignature=false",
    "submodule.recurse=false",
)
# The commands config names under a name of its own choosing, which no fixed `-c` reaches: a filter, diff or
# merge driver an attribute picks, and a hook config defines (git 2.54), which `core.hooksPath` leaves on.
# Each such key config holds, from any scope or include, is emptied for the call: no driver runs (nor is one
# required) and no such hook has an event. A lane that writes one in the instant between that listing and the
# call can still win; git offers no switch for the whole mechanism (`attr.tree` leaves info/attributes).
NAMED = (
    r"^(filter\..+\.(clean|smudge|process|required)|diff\..+\.(textconv|command)|merge\..+\.driver"
    r"|hook\..+\.event)$"
)
REMOTE_WAIT = 60  # seconds a query of a remote may take (`git`)
CHECKOUT = Path(__file__).resolve().parent.parent


class Refused(Exception):
    """`lane start` (or another lane command) refuses; the message says why."""


class Written(str):
    """Text in a refusal that steward did not write: what git, Orca or any other command said, and what was
    read from a lane's tree or git directory. The one part of a refusal `lanecmd._recordable` withholds."""


class Refusal(Refused):
    """A refusal as its parts: steward's own text (its literals and the launch record's paths), and the rest,
    `Written`."""

    def __str__(self) -> str:
        return "".join(self.args)


def parts(error: Exception) -> tuple[str, ...]:
    """`error`'s message as a refusal's parts: a `Refusal`'s own; any other's whole, as `Written`, since
    nothing in it marks what steward wrote."""
    return error.args if isinstance(error, Refusal) else (Written(str(error)),)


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
    def remove(self, source: Path, worktree: Path, gitdir: Path | None) -> list[tuple[str, ...]]:
        """Remove a lane's worktree, never its branch; `gitdir` is its launch record's git directory. Returns
        what is still there, and why, as a refusal's parts (`left`); empty once it is gone."""

    @abc.abstractmethod
    def start(self, lane: str) -> None:
        """Launch the agent of a lane whose `lane.started` is written. Under the lane's lock, which `lane
        start` holds from its launch record on, it sets the record's `launched` before anything can start the
        agent, and clears it only on a refusal that confirms nothing started; while it is set, the worktree
        may hold the agent's work. A `lane retire` meanwhile waits for the dispatch or supervisor it must
        stop, never finding none and removing a tree an agent uses."""

    @abc.abstractmethod
    def send(self, lane: str, text: str) -> str:
        """Steer a lane; returns the message id."""

    @abc.abstractmethod
    def reply(self, lane: str, ask: str, text: str) -> str:
        """Answer a lane's ask; returns the reply id."""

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
    def stop(self, lane: str, agent_stopped: bool) -> tuple[str, ...] | None:
        """Stop the lane's agent, so nothing writes to its worktree after this returns None; else why its
        agent may still write, as a refusal's parts, once it stopped what it could. `agent_stopped`: the owner
        stopped an agent this backend has no record of (`lane retire --agent-stopped`)."""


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


def git(
    *args: str,
    cwd: Path,
    check: bool = True,
    env: Mapping[str, str] | None = None,
    errors: str = "replace",
    stdin: str = "",
    remote: bool = False,
) -> str:
    """git in the repository at `cwd`, and no other: git never looks above `cwd` for one, so a directory that
    is no repository (a lane's tree a removal left without its `.git`) refuses, never reaching the project
    root's repository or any other around it. Whatever config it reads, it runs no command and reaches no host
    that config chose (`NO_COMMANDS`, `OFF`, `NAMED`): a `-c` outranks every config file, and like the
    environment reaches every git it runs. Nor does any `GIT_*` variable of the environment steward runs in,
    which a lane's may set (a `GIT_DIR`, a `GIT_CONFIG_*`), reach it: only `env`, steward's own for the call.
    No replace ref nor graft, which any lane may write in the shared repository, stands in for an object or a
    commit's parents that it or any git it runs reads (#122): both are off in its environment, and so is the
    advice git gives on every graft file. A `cwd` that is gone, or no directory, refuses as git's failure
    does. Its input is `stdin`, which holds any count of revisions an argv cannot. A `remote` call, the one
    kind that may reach a host, runs from `/`, outside every repository, or in a git directory of steward's
    own (`GIT_DIR` in `env`), so no config a lane wrote picks its URL or transport. It waits on no one: it
    runs in a session of its own, so no terminal for ssh to ask on, with git's prompt and every askpass off,
    and refuses once `REMOTE_WAIT` seconds pass. It goes by https or ssh, or to a local repository, whatever
    transport the owner's config names; nor does it outlive its call, however it is left (its time up, a
    Ctrl-C its session no longer gets)."""
    fixed = {
        **NO_COMMANDS,
        "GIT_CEILING_DIRECTORIES": str(Path(cwd).resolve().parent),
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_GRAFT_FILE": os.devnull,
    }
    if remote:
        fixed |= {
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_ASKPASS": "",
            "SSH_ASKPASS": "",
            "SSH_ASKPASS_REQUIRE": "never",
            "GIT_ALLOW_PROTOCOL": "https:ssh:file",
        }
    command = ["git", *(word for setting in OFF for word in ("-c", setting))]
    environment = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    environment |= {**(env or {}), **fixed}
    # Each `NAMED` key, as config is now, emptied: as a quoted 'key'='' of GIT_CONFIG_PARAMETERS, since a name
    # may hold a `=` that `-c` would split at.
    try:
        named = subprocess.run(
            [*command, "config", "-z", "--name-only", "--get-regexp", NAMED],
            cwd=cwd,
            capture_output=True,
            env=environment,
        )
    except OSError as error:
        raise Refusal(f"git {' '.join(args)} could not run in {cwd}: {error.strerror}") from None
    if named.returncode not in (0, 1):  # 1: no such key
        said = named.stderr.strip().decode(errors="replace")
        raise Refusal(f"git {' '.join(args)} failed: ", Written(said))
    emptied = [
        "'" + key.replace("'", "'\\''") + "'=''" for key in os.fsdecode(named.stdout).split("\0") if key
    ]
    if emptied:
        environment["GIT_CONFIG_PARAMETERS"] = " ".join(emptied)
    # Commit text and names git cannot give as UTF-8 come back with replacement characters, never a crash,
    # unless the caller reads paths (`errors="surrogateescape"`), which then name the files they are. A
    # refusal's text always has replacements, so it can be printed and recorded whatever git said.
    try:
        with subprocess.Popen(
            [*command, *args],
            cwd=cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=environment,
            start_new_session=remote,
        ) as process:
            try:
                stdout, stderr = process.communicate(stdin.encode(), timeout=REMOTE_WAIT if remote else None)
            except subprocess.TimeoutExpired:
                raise Refusal(f"git {' '.join(args)} gave no answer in {REMOTE_WAIT} s") from None
            finally:  # its session too: the ssh or credential helper it started, which would outlive it
                if remote and process.returncode is None:
                    os.killpg(process.pid, signal.SIGKILL)
                    # Reaped, the pipes left to the `with` to close: a child that left the session (one a
                    # transport `setsid`s) may hold them open, so a drain would wait as long as it lives.
                    process.wait()
    except OSError as error:
        raise Refusal(f"git {' '.join(args)} could not run in {cwd}: {error.strerror}") from None
    if check and process.returncode != 0:
        said = (stderr.strip() or stdout.strip()).decode(errors="replace")
        raise Refusal(f"git {' '.join(args)} failed: ", Written(said))
    # Only the trailing newline: a name may start or end with other whitespace, such as U+00A0.
    return stdout.decode(errors=errors).removesuffix("\n")


@dataclass(frozen=True)
class Target:
    """What a lane's worktree checks out: `sha`, on `branch` unless detached (a gate)."""

    sha: str
    branch: str | None
    base: str | None  # the remote branch a new branch starts from
    mode: str  # "detached" (gate), "pr-branch" (a fix round) or "new-branch"
    local: str | None = None  # the existing branch's tip as checked, which the fast-forward must still find


def origin_url(common: Path, slug: str) -> str:
    """GitHub's URL of the repo `slug`, by the transport of origin's first URL in the config of the repository
    whose git directory is `common`, https or ssh: the one thing of that config, which a lane may write
    (#122, #128), that picks what steward asks. Nothing else of it reaches git or a refusal. Of several URLs,
    the first, which git fetches from."""
    urls = git("config", "--file", "config", "-z", "--get-all", "remote.origin.url", cwd=common)
    url = urls.partition("\0")[0]
    if GITHUB_REMOTE.fullmatch(url) is None:
        raise Refusal(f"origin's URL in {common / 'config'} is no https or ssh URL of GitHub's")
    return f"https://github.com/{slug}.git" if url.startswith("https:") else f"git@github.com:{slug}.git"


def resolve_target(
    source: Path,
    repo: Repo,
    url: str,
    *,
    kind: str,
    pr: int | None,
    head: str | None,
    base: str | None,
    branch: str,
    adopt: tuple[str, str] | None = None,
) -> Target:
    """Fetch what the lane needs from origin, at `url` (`origin_url`), and decide its checkout, refusing what
    would be wrong: a gate's PR head that is not `head`, and a PR branch or `branch` that another worktree
    holds or that holds commits the remote branch lacks. Any other lane with `pr` works on `branch`, the PR's
    (`pr_branch`). `adopt`: the branch and tip a stopped lane left (`lane start --resume`), which a fix round
    takes over as they are, once the PR's branch is that branch and the tip holds all of `origin`'s. Nothing
    in the source checkout's branches changes here."""
    if kind == "gate":
        ref = f"refs/remotes/origin/pr/{pr}"
        _fetch(source, url, f"refs/pull/{pr}/head", ref)
        sha = git("rev-parse", f"{ref}^{{commit}}", cwd=source)
        if sha != head:
            raise Refused(f"PR #{pr}'s head is {sha}, not --head {head}")
        return Target(sha, None, None, "detached")
    if pr is not None:
        _fetch(source, url, f"refs/heads/{branch}", f"refs/remotes/origin/{branch}")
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
    _fetch(source, url, f"refs/heads/{base}", f"refs/remotes/origin/{base}")
    sha = git("rev-parse", f"refs/remotes/origin/{base}", cwd=source)
    return Target(sha, branch, base, "new-branch", _local(source, branch, base))


def _fetch(source: Path, url: str, ref: str, into: str) -> None:
    """`ref` of origin, at `url`, into `into`, the one ref this writes: no tag it would follow, no FETCH_HEAD
    and no submodule's ref, so a fetch never moves a ref steward does not name and walk (`unfolded`). It runs
    in a git directory of steward's own, so it reads none of the source repository's config, which a lane may
    write (#128, #132), with the source's objects, where what it fetches lands, and as its refs the source's
    tips, so origin sends only what is new and git checks only that."""
    objects = git("rev-parse", "--path-format=absolute", "--git-path", "objects", cwd=source)
    tips = sorted(set(git("for-each-ref", "--format=%(objectname)", cwd=source).split()))
    form = git("rev-parse", "--show-object-format", cwd=source)
    with tempfile.TemporaryDirectory() as scratch:
        git("init", "--quiet", "--bare", "--template=", f"--object-format={form}", scratch, cwd=Path("/"))
        own = {"GIT_DIR": scratch, "GIT_OBJECT_DIRECTORY": objects}
        created = "".join(f"create refs/tips/{number} {tip}\n" for number, tip in enumerate(tips))
        git("update-ref", "--stdin", cwd=Path("/"), env=own, stdin=created)
        fetch = ("fetch", "--quiet", "--no-tags", "--no-write-fetch-head", "--no-recurse-submodules")
        git(*fetch, url, f"+{ref}:refs/fetched", cwd=Path("/"), env=own, remote=True)
        fetched = git("rev-parse", "refs/fetched", cwd=Path("/"), env=own)
    git("update-ref", into, fetched, cwd=source)


def pr_branch(url: str, pr: int) -> str:
    """The branch on `origin` whose tip is PR #`pr`'s head: the branch a lane with `pr` works on, a gate
    excepted. Read from origin, never fetched: no ref moves before the start has checked the name
    (`resolve_target` fetches it). Refused when no branch, or more than one, has that tip."""
    pull = f"refs/pull/{pr}/head"
    # Lines split on \n alone, which no ref name holds: one may hold any other line break. Names keep their
    # bytes, so one that is not UTF-8 is never taken for another.
    listed = git("ls-remote", url, pull, "refs/heads/*", cwd=Path("/"), errors="surrogateescape", remote=True)
    lines = listed.split("\n")
    refs = {ref: sha for sha, ref in (line.split("\t", 1) for line in lines if line)}
    if pull not in refs:
        raise Refused(f"origin has no {pull}, PR #{pr}'s head")
    sha = refs[pull]
    heads = [
        ref.removeprefix("refs/heads/")
        for ref, tip in refs.items()
        if tip == sha and ref.startswith("refs/heads/")
    ]
    if len(heads) != 1:
        where = f"the tips of {', '.join(map(escaped, heads))}" if heads else "the tip of no branch"
        raise Refused(f"PR #{pr}'s head {sha} is {where} on origin, so its branch is unknown")
    (name,) = heads
    return name


def _local(source: Path, name: str, remote: str) -> str | None:
    """The tip of the local branch `name`, which the lane may reuse (a fix round's PR branch, or a branch an
    earlier lane kept), or None when there is none. Refused while another worktree holds it, in any case, or
    while it holds a commit `origin/<remote>` lacks: that is someone's work, left as is."""
    # Before the lookup, which is case-sensitive for a packed ref, so a held Fix is found whether or not fix
    # resolves.
    # Lines split on \n alone, which no branch name holds: -z needs git 2.36. A path that holds a \n reads as
    # more lines, never fewer, so at worst a name made of its tail is refused as held.
    path = None
    for line in git("worktree", "list", "--porcelain", cwd=source, errors="surrogateescape").split("\n"):
        if line.startswith("worktree "):
            path = escaped(line.removeprefix("worktree "))
        # Folded, whatever the filesystem: where it folds, refs/heads/Fix is fix's file.
        elif folded(line) == folded(f"branch refs/heads/{name}"):
            raise Refused(f"branch {name} is checked out in the worktree {path}")
    local = git("rev-parse", "--verify", "--quiet", f"refs/heads/{name}", cwd=source, check=False) or None
    if local is None:
        return None
    if not _contains(source, f"refs/remotes/origin/{remote}", local):
        raise Refused(f"the local branch {name} has commits that origin/{remote} lacks; it is left as is")
    return local


def folded(name: str) -> str:
    """`name` as a case- and normalization-insensitive filesystem compares it (Linux casefold: NFD and full
    case folding), segment by segment, since no segment's fold crosses a `/`: two ref names that fold alike
    are one file there."""
    return unicodedata.normalize("NFD", unicodedata.normalize("NFD", name).casefold())


def escaped(name: str) -> str:
    """A name read with surrogate escapes, as a refusal shows it: UTF-8 as it is, any other byte as a
    backslash escape, so a name that is not UTF-8 is never shown as one that is."""
    return os.fsencode(name).decode(errors="backslashreplace")


def quoted(word: str | Path) -> str:
    """`word`, a name or a path read with surrogate escapes, as one shell word that any POSIX shell reads back
    as its bytes: single-quoted, with each run of bytes that are not UTF-8 written by printf in octal. None is
    a newline, which a command substitution would drop."""
    words = []
    for index, part in enumerate(re.split("([\udc80-\udcff]+)", str(word))):
        if index % 2:
            words.append("\"$(printf '" + "".join(f"\\{ord(each) - 0xDC00:03o}" for each in part) + "')\"")
        elif part:
            words.append(shlex.quote(part))
    return "".join(words)


def unfolded(source: Path, refs: Iterable[str]) -> None:
    """Refuse unless the filesystem opens each of `refs`, and the reflog git writes beside it, by the loose
    path of its bytes, as a case-sensitive store does. Where it folds case and normalization, a loose file or
    directory of another case (a refs/heads/Steward/ that refs/heads/steward/x opens) stands in for it to
    every git that reads or writes it, while git's packed lookup and its listings go by the bytes. Asked of
    the filesystem itself, so a store that folds nothing never refuses. The refusal's remedy packs every ref,
    then removes what is left at each twin: a reflog, a symbolic ref or a directory, which no pack holds."""
    common = Path(
        git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=source, errors="surrogateescape")
    )
    opened = {}  # each path that opens another's file or directory: that file or directory
    for path in (each for ref in sorted(refs) for each in (ref, f"logs/{ref}")):
        at = common
        for part in path.split("/"):
            if not os.path.lexists(at / part):  # nor anything below it: git reads a packed ref by its bytes
                break
            if part not in (entries := os.listdir(at)):
                found = os.lstat(at / part)
                opened[path] = at / next(
                    each for each in entries if os.path.samestat(os.lstat(at / each), found)
                )
                break
            at /= part
    if not opened:
        return
    said = ", ".join(f"{path} opens {twin.relative_to(common)}" for path, twin in opened.items())
    twins = " ".join(map(quoted, sorted(set(opened.values()))))
    remedy = f"git -C {quoted(source)} pack-refs --all && rm -rf {twins}"
    said += f", another ref's, on this filesystem, which folds case; `{remedy}` packs each ref by its bytes"
    said += " and removes what no pack holds"
    raise Refused(escaped(said))


def _contains(source: Path, tip: str, commit: str) -> bool:
    return git("rev-list", "--count", commit, "--not", tip, cwd=source) == "0"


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


def remove_worktree(source: Path, path: Path, gitdir: Path | None) -> list[tuple[str, ...]]:
    """Remove a lane's worktree, never its branch, and no other tree's registration: no repository-wide
    prune, which deletes the git directory of every tree whose directory is gone, another lane's or the
    owner's, with the commits only its HEAD holds (#118). Git refuses a tree whose `.git` the lane redirected
    or deleted, and finds none at `path` once the lane moved it or rewrote where git records it; so once the
    directory is gone, the launch record's git directory, which is the tree's registration, is deleted as a
    prune deletes one, that alone, unless git records it at a tree that is there, never by a path git reads
    from a file the lane may write; a locked tree, which git keeps, never comes here (`lanecmd._remove`).
    Returns what is still there: a file it cannot delete, or that tree."""
    git("worktree", "remove", "--force", str(path), cwd=source, check=False)
    shutil.rmtree(path, ignore_errors=True)
    if path.exists():
        return [left(path, gitdir, "git could not delete all of it")]
    if gitdir is None or not gitdir.is_dir():
        return []
    try:  # the tree's `.git`, as git records it, relative to the git directory or not
        recorded = os.fsdecode((gitdir / "gitdir").read_bytes().strip())
    except OSError:
        recorded = ""
    if recorded and (gitdir / recorded).exists():  # none, or empty, git counts prunable too
        return [left(path, gitdir, f"at {(gitdir / recorded).parent}, which is there")]
    shutil.rmtree(gitdir, ignore_errors=True)
    return [left(path, gitdir, "its git directory could not be deleted")] if gitdir.exists() else []


def left(worktree: Path, gitdir: Path | None, *cause: str) -> tuple[str, ...]:
    """A worktree a removal left, as its refusal's parts name it, `cause` among them: whether its git link is
    whole, or its directory is gone but git still lists it, so what Orca or git names holds it, or its link is
    gone, so only a file nobody may delete holds it, and what clears it."""
    if whole(worktree, gitdir):
        return f"the worktree {worktree}, its git link whole: ", *cause, "; clear that, then retire the lane"
    if gitdir is not None and gitdir.is_dir() and not worktree.exists():
        gone = f"the worktree {worktree}, its directory gone, git still lists it: "
        return gone, *cause, "; clear that, then retire the lane"
    link = "its git link gone" if gitdir is not None else "no git directory on record"
    return f"the worktree {worktree}, {link}: ", *cause, "; make what is left deletable, then retire the lane"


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


def lane_git(gitdir: Path, worktree: Path, *args: str, errors: str = "replace", stdin: str = "") -> str:
    """Run git in a lane's worktree from the coordinator's side. That git runs as the owner, outside any
    sandbox, so it reads no git directory or config a lane can redirect: the git directory is `gitdir`, the
    launch record's, and the shared one is its repo's, never what the worktree's `.git` pointer or the git
    directory's `commondir` name (a live lane may flip either at any time). A repo whose worktrees read their
    own config (which the lane's git directory holds) is refused. As every git of steward's, it runs no
    command and reaches no host that config chose (`git`), so an object git lacks is never fetched lazily from
    a promisor remote the lane configured, nor by a command it names. Once the worktree's directory is gone,
    git runs in `gitdir` as its work tree too, for what needs none (`update-ref` on its HEAD), whatever is
    left of the worktree's path."""
    common = gitdir.parent.parent  # git keeps a worktree's git directory at <common>/worktrees/<id>
    worktree_config = git(
        "config", "--file", "config", "--type=bool", "extensions.worktreeConfig", cwd=common, check=False
    )
    if worktree_config == "true":
        raise Refusal(
            f"the worktrees of {common} read their own config, which a lane may write; inspect it by hand"
        )
    tree = worktree if worktree.is_dir() else gitdir  # git dies on a work tree whose parent is gone, too
    pinned = {"GIT_DIR": str(gitdir), "GIT_COMMON_DIR": str(common), "GIT_WORK_TREE": str(tree)}
    return git(*args, cwd=tree, env=pinned, errors=errors, stdin=stdin)


def unpushed(record: dict) -> list[str]:
    """The revisions of a lane's work, for `lane_git`, less what the caller counts as a remote's: its HEAD's
    commits that are not on its branch once a lane resumed it (`resumed_by`) and holds it now, which steward
    never deletes, nor, while no agent was launched (`launched`), in what its start checked out
    (`checked_out`), as a resume's stopped lane's tip, so only commits made there since count. Each is one
    revision, so they read the same on argv and on `--stdin`."""
    held = [f"refs/heads/{record['branch']}"] if record.get("resumed_by") else []
    if not record.get("launched", True) and record.get("checked_out"):  # an older steward's record has none
        held.append(record["checked_out"])
    return ["HEAD", *(f"^{revision}" for revision in held)]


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
