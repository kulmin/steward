"""Dispatch: the `DispatchBackend` interface and the backend-independent half of `lane start` (DESIGN §2).

Both backends share the order: the lane id first, then the checkout (a gate's exact PR head, a fix round's PR
branch, or a new branch at the fetched base), and only then the agent, whose first step is the repo's
`setup` (`preamble`). Every refusal after the lane id exists is an event of the lane.
"""

from __future__ import annotations

import abc
import contextlib
import errno
import hashlib
import itertools
import json
import os
import re
import resource
import shutil
import stat
import subprocess
import sys
import tempfile
import unicodedata
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Literal, NamedTuple

from steward import events, process
from steward.config import Config, Repo
from steward.project import GITHUB_REMOTE, ProjectError, registered, working_dir

if TYPE_CHECKING:  # which imports this module
    from steward.lanes import Lane

SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
# A fetch that writes no ref but those its refspecs name: no tag, no FETCH_HEAD, no submodule's
FETCH = ("fetch", "--quiet", "--no-tags", "--no-write-fetch-head", "--no-recurse-submodules")
# Environment the agent never inherits: Orca's (so a lane never acts as the Orca terminal it was
# started from) and the agent markers `doctor` reads (so the lane detects its own agent, not the
# coordinator's).
SCRUBBED_PREFIXES = ("ORCA_",)
SCRUBBED_NAMES = ("CLAUDECODE", "CODEX_THREAD_ID", "CODEX_SESSION_ID")
# Nor tmux's names for the pane its supervisor runs in, which lead to a server that runs any command outside a
# lane's sandbox (#449). Not markers: the owner's own terminal may be a tmux pane (`secret._owned`).
TMUX_NAMES = ("TMUX", "TMUX_PANE")
# And no git they run starts git's detached `git maintenance run --auto` (after a commit, fetch or merge),
# which could still be writing into the lane's .git when `lane retire` deletes it. As a `git -c` would, it
# goes last in GIT_CONFIG_PARAMETERS, which outranks every config file, GIT_CONFIG_COUNT and an earlier
# entry, and which reaches every git that git runs.
NO_MAINTENANCE = "'maintenance.auto'='false'"
# The names an agent's temporary root comes from, first to last: Claude Code's own, then Node's `os.tmpdir()`
# (`agent_tmp`), which a plain lane's agent gets as its record pins them (`plain.spawn`, #427).
TMP_NAMES = ("CLAUDE_CODE_TMPDIR", "TMPDIR", "TMP", "TEMP")
# A Claude Code session's id, which names its transcript and its directory under its tree's slug
CLAUDE_SESSION = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
# The owner's Codex home (`owner_codex_home`), which steward hands every Codex it runs on a home of its own
# (`orcabackend.codex_env`), whose `$CODEX_HOME` is then steward's: the steward commands that Codex runs find
# the owner's here, and the plain lanes they start run on it (`lane_env`).
OWNER_CODEX_HOME = "STEWARD_OWNER_CODEX_HOME"
# No lane, nor a coordinator session at the root, may block on the owner with an interactive question
# (#448, DESIGN §2): Claude Code's AskUserQuestion is denied, and Codex's question tools are off
# (`request_user_input` and its async form, which `codex exec` offers too). Every lane and `steward root` take
# them as flags (`plain.launch_args`, `orcabackend.launch_args`); a session the owner launches at the root
# takes no flag of steward's, so it reads them from its file there (`init`). Probed on Claude Code 2.1.316
# and Codex 0.166.
NO_ASK_CLAUDE = {"permissions": {"deny": ["AskUserQuestion"]}}
NO_ASK_CODEX = "tools.experimental_request_user_input={enabled=false}"  # as Codex's `-c` takes it
NO_ASK_FILES = {"claude": ".claude/settings.local.json", "codex": ".codex/config.toml"}
# What a `codex` the owner starts at the root takes from that file to coordinate (#593), each key's value and
# what it means: its question tools off; full access, as `steward root --agent codex` gives too, since its
# default sandbox hides its process from steward, and a coordinator needs `gh`, git and the host outside the
# root; and no shared server started by it, which would run its tools and outlive it (codex 0.177.4)
CODEX_ROOT = {
    "tools.experimental_request_user_input.enabled": (False, "asks the owner nothing interactively"),
    "approval_policy": ("never", "asks for no approval"),
    "sandbox_mode": ("danger-full-access", "has full access to this machine, with no sandbox"),
    "features.daemon_auto_start": (False, "starts no shared server"),
}


def codex_lacks(held: bytes | None) -> dict[str, str | None]:
    """The keys of `CODEX_ROOT` that the Codex config `held` does not hold as needed, each with the key by
    which the owner set it otherwise, None where nothing sets it: `default_permissions` sets the sandbox too,
    and Codex takes no `sandbox_mode` beside it (0.177.4). ValueError when `held` is no UTF-8 TOML."""
    import tomllib  # here alone, as every command's start-up imports this module (#441)

    config, lacks = tomllib.loads((held or b"").decode()), {}
    for key, (value, _) in CODEX_ROOT.items():
        at: object = config
        for part in key.split("."):
            at = at.get(part) if isinstance(at, dict) else None
        if key == "sandbox_mode" and "default_permissions" in config:
            lacks[key] = "default_permissions"
        elif at != value:
            lacks[key] = None if at is None else key
    return lacks


def guarded(agent: str, held: bytes | None) -> str | None:
    """The agent's guard file (`NO_ASK_FILES`) with its guard, from `held`, what the file holds (None: no
    file): None when steward has nothing it can add, else the text with that beside what it holds: Claude's
    deny in its JSON, and in Codex's TOML each key nothing sets (`codex_lacks`), so the owner's values stay.
    Steward writes no TOML, so a bare key goes above the first table, one of a table below that table's header
    or in a table appended, and the text is read back, as a table written inline takes none. Claude's is read
    as Claude reads it (`environment.claude_value`: a BOM, an invalid byte, UTF-16LE, a blank file), written
    as its own save writes it (`claude_dumps`), so Claude reads after whatever it read before, the deny added
    (#578). ValueError when `held` is no JSON as Claude reads it or of another shape, or no UTF-8 TOML;
    RecursionError when it is nested deeper than Python's json reads or writes."""
    from steward import environment  # here, as environment imports this module

    if agent == "claude":
        found = environment.claude_value(held or b"")
        permissions = found.setdefault("permissions", {}) if isinstance(found, dict) else None
        deny = permissions.setdefault("deny", []) if isinstance(permissions, dict) else None
        if not isinstance(deny, list):
            raise ValueError("its permissions.deny is no list")
        if "AskUserQuestion" in deny:
            return None
        deny.append("AskUserQuestion")
        return environment.claude_dumps(found) + "\n"
    unset = [key for key, by in codex_lacks(held).items() if by is None]
    text = (held or b"").decode()
    text += "\n" if text and not text.endswith("\n") else ""
    for key in unset:
        table, _, name = key.rpartition(".")
        line = f"{name} = {json.dumps(CODEX_ROOT[key][0])}\n"
        if not table:
            text = line + text
        elif header := re.search(rf"(?m)^[ \t]*\[[ \t]*{re.escape(table)}[ \t]*\].*\n", text):
            text = text[: header.end()] + line + text[header.end() :]
        else:
            text += f"[{table}]\n{line}"
    with contextlib.suppress(ValueError):
        if unset and None not in codex_lacks(text.encode()).values():
            return text
    return None


# githooks(5)'s events, each of which `hook.<event>.enabled=false` turns off whole (git 2.54 and later).
HOOKS = (
    "applypatch-msg pre-applypatch post-applypatch pre-commit pre-merge-commit prepare-commit-msg commit-msg "
    "post-commit pre-rebase post-checkout post-merge pre-push pre-receive update proc-receive post-receive "
    "post-update reference-transaction push-to-checkout pre-auto-gc post-rewrite sendemail-validate "
    "fsmonitor-watchman p4-changelist p4-prepare-changelist p4-post-changelist p4-pre-submit "
    "post-index-change"
)
# What every git steward runs leaves off, as `-c`, which outranks every config file, the owner's too: no
# detached `git maintenance run --auto` (after a commit, fetch or merge), which could still be writing into
# a .git that steward renames or removes, nor an fsmonitor daemon, which outlives the call too (empty is off
# both to the hook path of git 2.35 and before and to the bool since); no hook, in a hooks directory or, from
# git 2.54, in config; no signature check that `log` runs unasked; and no checkout that recurses into a
# submodule, whose git reads that submodule's config, which a lane may write.
OFF = (
    "maintenance.auto=false",
    "core.fsmonitor=",
    "core.hooksPath=/dev/null",
    *(f"hook.{event}.enabled=false" for event in HOOKS.split()),
    "log.showSignature=false",
    "submodule.recurse=false",
)
# What steward's own git common directory for a repository (`own_common`) links to in the shared one: all a
# git reads there but its config and `info`, of which only `info/exclude` is linked, so git ignores what the
# lane's git does; a lane can write it, so a retire counts what only it ignores as work (`changes.changed`).
# Never its hooks nor `info/attributes`.
LINKED = "HEAD refs packed-refs reftable objects logs shallow worktrees info/exclude"
# What of the shared repository's config steward's own common directory (`own_common`) copies, by value: its
# format and extensions, which say how to read its objects and refs, from that file alone, as git's format
# check reads them; and, as the owner's git in the source checkout resolves them there, each file it includes
# too (`settings`), the settings that change only how a tree's files compare with its index (`COMPARED`),
# which git writes at clone for the filesystem or the owner sets, so steward's git sees a lane's tree as the
# lane's own git does. None names a program, a path, a URL or a file to include. As `git config
# --get-regexp` matches them: lowercase.
COPIED = r"^(core\.repositoryformatversion|extensions\..+)$"
COMPARED = r"^core\.(filemode|symlinks|ignorecase|precomposeunicode|autocrlf|eol|checkstat|trustctime)$"
# The keys git follows an include by, which every read of the owner's settings (`settings`) lists too, so a
# file git followed shows where it sets only another include.
INCLUDES = r"^include\.path$|^includeif\..+\.path$"
GIT_WAIT = 60  # seconds a git of steward's may take (`git`)
# And the heap, in bytes (`git`, RLIMIT_DATA): so a file a lane made endless, a ref linked to /dev/zero or a
# sparse HEAD of any size, which git reads to its end, costs the host no more (#216). No git of steward's
# needs near it: a pack, which git maps from its file, never counts, and a fetch's index-pack runs on few
# threads (`git`). A host may refuse it (`heap`).
GIT_MEMORY = 2 << 30
CHECKOUT_WAIT = 3600  # and the one that writes a lane's whole tree (`add_worktree`)
# And the span a git that moves a whole repository, a clone, a fetch or a submodule update, may go while its
# git directory does not change at all (`git`'s `grows`): however long it takes while it progresses
GIT_STALL = 120
CHECKOUT = Path(__file__).resolve().parent.parent
OWN_LIMITS = (errno.EMFILE, errno.ENFILE, errno.ENOMEM)  # steward's, which stop its reading, never a lane's
# The link check's bound on the entries it reads of a lane's git directory (`followed`), before every git of
# steward's there, a watcher tick's too: 130 ms of reading in the worst run measured, on a loaded host
# (DESIGN). A tree's git directory holds its HEAD, index, logs, its own refs and a rebase's or bisect's
# state, some dozens of entries, and each checked-out submodule's git directory, a clone's some dozens more
# (`submodules.checked_out`).
GIT_DIR_ENTRIES = 10_000
# The link check's bound on depth (`followed`), as a path's length below the git directory: so at most 2,048
# levels. No path git opens is that long (PATH_MAX, 4,096 bytes, is the longest any lookup by name takes),
# and no real tree's or git directory's comes near it.
DEEPEST = 4096
# And its remedy, in words (DESIGN): what lies that deep, no git made.
DEEP_FIX = (
    ": git makes and opens no path that long, so once no lane is live, deleting what lies that deep below it "
    "loses nothing git reads"
)
# What every link refusal says steward itself does about a link it found, or one a directory may hide, never
# what stays: a removal by name, as Orca's, may have deleted through it already (#269), and steward's own
# looks may read through one swapped in before they find it, but delete nothing through one (#277).
FOUND = ", and steward deletes nothing through it"
SIZE_UNITS = ("bytes", "KiB", "MiB", "GiB", "TiB")  # `disk_use`, each 1024 of the one before
HIDDEN = ", so it may hide a link, and steward touches nothing through one"
# What clears a refusal of a path steward cannot read or search for a permission bit, which a lane may take
# off what it writes (`git_dirs`), said after the directory it names (`Denied`): the owner's bits back,
# which keep the lane, where removing what it names would end one a resume takes over (#104).
RESTORE = (
    " and all in it readable and writable by you, each directory searchable too (u+rw, u+rwx on a directory)"
)
# What of the shared repository every git of steward's reads, through a link too, and a sandboxed lane writes
# (`git_dirs`): its loose refs, its reftable and its objects, where a lane may make a link (`planted`, #216)
# or take a bit off what git reads (`unreadable_store`, #104).
STORE = ("refs", "reftable", "objects")
# And what of it a start's gits read and write: the store, and the reflogs `worktree add -b` appends to,
# walked for a bit a lane took off only once one of them failed (`startchecks.denied`, #313).
STARTED = (*STORE, "logs")
# And all of it a Codex lane writes, which cannot write its config (`git_dirs`): those, its LFS objects and
# each tree's own git directory.
GIT_WRITTEN = (*STARTED, "lfs", "worktrees")
# The link check's bound on the entries it reads of each: one per loose ref and loose object, some thousands
# in a repository nobody packs, at about 1 µs each (DESIGN).
STORE_ENTRIES = 100_000


class Refused(Exception):
    """`lane start` (or another lane command) refuses; the message says why, a name in it as its bytes
    (surrogate escapes), which `log.recordable` scrubs before it escapes them to print or record."""


class Written(str):
    """Text in a refusal that steward did not write: what git, Orca or any other command said, and what was
    read from a lane's tree or git directory. The one part of a refusal `log.recordable` withholds."""


class Marker(str):
    """A fixed marker in a refusal's parts (`Marked`): steward's words, behind which come only parts a lane
    chose or influenced."""


class Marked(tuple):
    """A refusal's parts in the one form every refusal that names what a lane chose or influenced takes (#311,
    #314): steward's own words, its cause and whole step, first, and only then the parts a lane chose or
    influenced (`Written`: a path, what git said, with the words that list them), each behind a fixed marker
    (`Marker`, such as `. Git said: `), so none of them can read as a step of steward's, nor a finding of
    steward's as theirs. Its parts grow only two ways: steward's words go before its first marker (`then`),
    a lane's behind a marker of their own at the end (`marked`), in whichever order they are added, so no
    word of steward's but a marker ever follows a marker. Without a marker, steward's words end it."""

    def then(self, *own: str) -> Marked:
        """The parts with `own`, steward's words, after steward's others and before the first marker; what of
        `own` follows a marker of its own (a refusal's parts that `then` adds as a step) goes last."""
        mine, marked = self.split()
        words, theirs = Marked(own).split()
        return Marked((*mine, *words, *marked, *theirs))

    def split(self) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """Steward's words, the parts before the first marker, and the rest, from that marker on."""
        cut = next((at for at, part in enumerate(self) if isinstance(part, Marker)), len(self))
        return self[:cut], self[cut:]

    def marked(self, marker: str, *parts: str) -> Marked:
        """The parts with `parts`, a lane's, last, behind the marker `. <marker>: `; without any, the same."""
        return Marked((*self, Marker(f". {marker}: "), *parts)) if parts else self


class Denied(Marked):
    """The parts of a refusal a permission bit caused (#104), in the one form every such refusal takes
    (`Marked`): steward's cause, which names no path a lane chose, and its step, the owner's bits back on a
    directory steward names (`RESTORE`), then whatever step its caller adds (`then`), and only then, behind a
    fixed marker (`The directory: `, `The file: `), the path a lane's names chose, `Written` (#310, #311).
    Without such a path, the step ends it."""

    def __new__(cls, cause: tuple[str, ...], top: str, marker: str = "", path: str = "") -> Denied:
        own = Marked((*cause, "; make ", top, RESTORE))
        return super().__new__(cls, own.marked(marker, Written(path)) if marker else own)


def restorable(error: OSError) -> bool:
    """Whether the owner's bits back clear `error`, so a refusal gives them as its step (`Denied`): EACCES
    alone, which a permission bit raises. No bit of the owner's clears any other errno: steward's own limits
    (EMFILE, ENFILE, ENOMEM), a failing disk (EIO), or EPERM, which a sandbox, a file's flags or macOS
    privacy controls raise, so each keeps the system's words, with no such step (#440)."""
    return error.errno == errno.EACCES


class Parted(Exception):
    """An error as its parts: steward's own text (its literals and the launch record's paths), and the rest,
    `Written`."""

    def __str__(self) -> str:
        return "".join(self.args)


class Refusal(Refused, Parted):
    """A refusal as its parts."""


class Failed(Refusal):
    """A git of steward's that ran and exited non-zero (`git`), in the one form (`Marked`): steward's words,
    the git that failed, then its command behind `The command` when it names what a lane or origin chose,
    and what git said behind `Git said`. The one refusal a bit a lane took off the shared store can cause
    (`startchecks.denied`)."""


class Warned(Refusal):
    """A `quiet` git's refusal (`git`), as `Failed`: its last part is what git said on stderr."""


class Planted(Parted, OSError):
    """A file steward does not use at a name it makes its own (`events.planted`), as its parts: an OSError, as
    is each refusal of a file steward opens."""

    def __init__(self, *parts: str):
        super().__init__()
        self.args = parts  # set here, as OSError's own init keeps only the first two of three or more


def parts(error: Exception) -> tuple[str, ...]:
    """`error`'s message as a refusal's parts: a `Parted` error's own (a `Refusal`, an `orca.OrcaError`), also
    when another error raised from it passes on its message alone (a `ConfigError` or `ProjectError` of
    `events.planted`, #225); any other's whole, as `Written`, since nothing in it marks what steward wrote."""
    if isinstance(error.__cause__, Parted) and str(error) == str(error.__cause__):
        error = error.__cause__
    return error.args if isinstance(error, Parted) else (Written(str(error)),)


class DispatchBackend(abc.ABC):
    """How lanes run and talk (DESIGN §2). The coordinator side: `prepare` and `remove` (the worktree),
    `start`, `send`, `inbox`, `reply`, `alive` and `stop`; the lane side: `report`, `ask`, `answer` (the
    reply to an ask, once it landed), `check` (unread replies and messages) and `mark_read` (after printing
    them)."""

    name: str
    environ: Mapping[str, str]

    @abc.abstractmethod
    def prepare(self, lane: str, source: Path, target: Target) -> Path:
        """Make the lane's worktree with `target` checked out and return it. The worktree goes into the lane's
        launch record before anything can refuse, so a refusal leaves it for `remove`."""

    @abc.abstractmethod
    def remove(self, lane: str, source: Path, launch: dict) -> list[tuple[str, ...]]:
        """Remove the worktree of `lane`, whose launch record is `launch`, never its branch. Returns what is
        still there, and why, as a refusal's parts (`left`); empty once it is gone."""

    @abc.abstractmethod
    def start(self, lane: str) -> Exception | None:
        """Launch the agent of a lane whose `lane.started` is written. Under the lane's lock, which `lane
        start` holds from its launch record on, it sets the record's `launched` before anything can start the
        agent, and clears it only on a refusal that confirms nothing started; while it is set, the worktree
        may hold the agent's work. A `lane retire` meanwhile waits for the dispatch or supervisor it must
        stop, never finding none and removing a tree an agent uses. Returns why its launch is not logged when
        the lane runs and reports without that entry, which is no refusal (#601)."""

    @abc.abstractmethod
    def deliverable(self, lane: str, kind: str) -> Lane:
        """The lane's state, refused as `send` and `reply` refuse before they send anything when nothing
        could reach it with a `kind` (`lane.message`, `lane.reply`), by what its record and the log show; so
        `handoff --park` asks it of every lane before it tells any. The caller may hold the lane's lock."""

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
        """The reply to `ask` (its `text` resolved, or `held` while its text has not synced here) if it lands
        within `wait` seconds, else None. A backend may return at once; the caller then asks again until its
        own wait is over."""

    @abc.abstractmethod
    def check(self, lane: str) -> list[dict]:
        """The lane's unread replies and messages, oldest first, each with its `text` resolved, up to and
        ending at the first whose text has not synced here, which has `held`, why, instead."""

    @abc.abstractmethod
    def mark_read(self, lane: str, ids: list[str], via: str) -> None:
        """Record that the lane printed these replies or messages; called only after printing them."""

    @abc.abstractmethod
    def alive(self, lane: str) -> bool:
        """Whether the lane's process (or worker) runs."""

    @abc.abstractmethod
    def prompt(self, lane: str) -> tuple[object, str] | bool | None:
        """While the lane's agent waits on an input prompt, when that wait began, as the backend stamps it
        (None when it stamps none), and what its terminal shows (`Written`); False while it waits on none;
        None where the backend cannot tell."""

    @abc.abstractmethod
    def stop(self, lane: str, agent_stopped: bool) -> tuple[str, ...] | None:
        """Stop the lane's agent, so nothing writes to its worktree after this returns None; else why its
        agent may still write, as a refusal's parts, once it stopped what it could. `agent_stopped`: the owner
        stopped the lane's agent, which this backend could not stop or nothing on record names (`lane retire
        --agent-stopped`)."""


def lane_env(environ: Mapping[str, str]) -> dict[str, str]:
    """What the agent runs with: `environ` scrubbed, on the owner's Codex home (`OWNER_CODEX_HOME`), with
    git's detached maintenance off."""
    env = {
        name: value
        for name, value in environ.items()
        if not name.startswith(SCRUBBED_PREFIXES) and name not in SCRUBBED_NAMES + TMUX_NAMES
    }
    if owner := env.pop(OWNER_CODEX_HOME, None):
        env["CODEX_HOME"] = owner
    env["GIT_CONFIG_PARAMETERS"] = " ".join(filter(None, [env.get("GIT_CONFIG_PARAMETERS"), NO_MAINTENANCE]))
    return env


def owner_codex_home(environ: Mapping[str, str]) -> str:
    """The owner's Codex home, absolute, which every steward command finds the same, in the owner's shell or
    in a Codex steward runs on a home of its own: `$STEWARD_OWNER_CODEX_HOME` there (`OWNER_CODEX_HOME`),
    else the home Codex runs on (`codex_dir`)."""
    return os.path.abspath(
        working_dir() / os.path.expanduser(environ.get(OWNER_CODEX_HOME) or codex_dir(environ))
    )


def codex_dir(environ: Mapping[str, str]) -> str:
    """The home a Codex run in `environ` keeps its login and sessions in, absolute: `$CODEX_HOME`, else
    `~/.codex`."""
    home = environ.get("CODEX_HOME") or os.path.join(environ.get("HOME") or "~", ".codex")
    return os.path.abspath(working_dir() / os.path.expanduser(home))


def worktrees_dir(root: Path) -> Path:
    """Every backend's lane worktrees, and plain lanes' logs, machine-local: `<root>/local/worktrees/`."""
    return events.local_dir(root) / "worktrees"


def new_tree(root: Path, lane: str) -> Path:
    """Where a backend's `prepare` makes the lane's worktree, in `worktrees_dir`, made with no link on the way
    (`events.beneath`), so none a lane put there before leads the record's real path or git's checkout
    elsewhere (#227). Both go by path after the walk (DESIGN §2)."""
    os.close(events.beneath(events.local_dir(root), worktrees_dir(root), make=True))
    return worktrees_dir(root) / lane


def git(
    *args: str | tuple[str, ...],
    cwd: Path,
    check: bool = True,
    env: Mapping[str, str] | None = None,
    errors: str = "replace",
    stdin: str = "",
    remote: str | Literal[True] | None = None,
    ok: tuple[int, ...] = (0,),
    wait: int | None = None,
    quiet: bool = False,
    grows: Path | None = None,
) -> str:
    """git in the repository at `cwd`, and no other: git never looks above `cwd` for one, so a directory that
    is no repository (a lane's tree a removal left without its `.git`) refuses, never reaching the project
    root's repository or any other around it. On a lane's repository it runs against steward's own git
    common directory (`source_git`, `lane_git`), which holds no config a lane may write, save where it reads
    the repository's config itself: to find that directory (`common_dir`), to read the owner's settings as
    git resolves them, each file that config includes too (`settings`), following an include only where it
    gives no power beyond a direct key and refusing one into a file a lane writes though it cannot write
    that config, and as the owner's own git in their checkout (a `True` remote, below). It runs no hook nor
    anything else `OFF` names, and no transport at all (`GIT_ALLOW_PROTOCOL`, which outranks every
    `protocol.*.allow`), so neither a promisor's lazy fetch nor a submodule's. Nor does any `GIT_*` variable
    of the environment steward runs in, which a lane's may set (a `GIT_DIR`, a `GIT_CONFIG_*`), reach it: only
    `env`, steward's own for the call. No replace ref, which any lane may write in the shared repository,
    stands in for an object that it or any git it runs reads (#122). No checkout fetches LFS content, so
    git-lfs asks no host (`add_worktree`). A `cwd` that is gone, or no directory, refuses as git's failure
    does. Its input is `stdin`, which holds any count of revisions an argv cannot. A `remote` call, the one
    kind that may reach a host, is given origin's URL, as `origin_url` gives it, in `remote`, which it sets as
    `remote.origin.url`, with origin as the promisor, so a partial clone's lazy fetch asks that URL by these
    settings, never a promisor a lane's config names, and writes nothing to steward's config (#144); or,
    `True`, by the remotes the repository's own config names, the owner's, whatever name they give origin,
    for the owner's own git in their checkout (resume's submodule update). It
    allows https, ssh and file, and runs against steward's own common directory (`source_git`, `lane_git`,
    `add_worktree`'s checkout), and its fetch's index-pack takes 3 threads, whatever the host's CPUs and the
    owner's `pack.threads`, so it stays within `heap` (#230). The owner's global and system config applies,
    each `includeIf` of theirs matching as in the repository, save `"hasconfig:remote.*.url:"`, which git
    before 2.36 never matches, and
    git 2.36 or newer matches on the remote URLs that config sets and, on a call that may reach origin, the
    URL steward asks origin by (`origin_url`), never one the repository's config sets. No config a lane wrote
    picks its URL or transport, but on a `True` call, which goes by the repository's config as the owner's own
    git there does. It asks no one: no terminal for ssh to ask on, with git's prompt and every
    askpass off. It goes by https or ssh, or to a local repository, whatever transport the owner's config
    names. No call waits on anything for long, a file a lane made neither (a FIFO a lane-written
    `include.path`, its index, a `.gitattributes` or a tree's registration names, #141): each runs in a
    process group of its own and refuses once `wait` seconds pass (`GIT_WAIT`, or `CHECKOUT_WAIT` for the
    checkout that writes a lane's whole tree, `add_worktree`), or, for a git that moves a whole repository,
    once `GIT_STALL` seconds pass in which `grows`, its git directory or a clone's whole destination, did not
    change at all (`_changed`: the bytes of its objects and packs, a pack in progress too, which git writes as
    they come, whatever it says, up or down, as the owner's gc may delete there meanwhile, and its newest
    mtime), so one that progresses runs to its end, however long, and one that stalls refuses; nor does it
    outlive its call, however it is left (`process.group`). Nor does any read a file a lane made endless to
    its end: each, and what it runs, takes at most `heap`, past which it fails at once
    (#216), or, on a host that refuses that bound, runs without it (#229). One that exits with a code not `ok`
    refuses as `Failed`, git's words behind a marker. A git that cannot be set up refuses in one line too. A
    `quiet` call refuses as `Warned` on whatever git says on stderr, even when it succeeds, in git's own
    untranslated words (`LC_ALL=C`), so its caller can quote them."""
    wait = GIT_WAIT if wait is None else wait
    fixed = {
        "GIT_ALLOW_PROTOCOL": "",
        "GIT_CEILING_DIRECTORIES": str(Path(cwd).resolve().parent),
        "GIT_LFS_SKIP_SMUDGE": "1",
        "GIT_NO_REPLACE_OBJECTS": "1",
    }
    if quiet:
        fixed["LC_ALL"] = "C"
    if remote:
        fixed |= {
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_ASKPASS": "",
            "SSH_ASKPASS": "",
            "SSH_ASKPASS_REQUIRE": "never",
            "GIT_ALLOW_PROTOCOL": "https:ssh:file",
        }
    # Each thread of a fetch's index-pack holds a delta base and the object it rebuilds from it, up to 100 MiB
    # each on GitHub, and git's own count is half the CPUs, up to 20: a fetch of 3 million objects and 30
    # files of 64 MiB took 3.6 GiB of heap at 20 threads, and 0.7 GiB, as fast, at 3 (#230).
    # As the promisor, which a lazy fetch the call starts asks with these settings (#144), with the filter
    # that fetch asks by, so it never writes one into steward's own config. Not for a git that moves a whole
    # repository (`grows`), which asks origin for all it needs and whose settings reach each git it runs, a
    # submodule's fetch too, which would then take the filter: what it makes is whole, as the owner's git
    # needs it. Each pack it gets stays a pack, which index-pack writes as it comes, where unpack-objects
    # writes an object only once the whole of it is here (`_changed`). A fetch reads `fetch.unpackLimit`,
    # which the command line sets over any config the owner has, and `transfer.unpackLimit` only without it.
    if grows is None:
        whole = ("remote.origin.promisor=true", "remote.origin.partialclonefilter=blob:none")
    else:
        whole = ("fetch.unpackLimit=1",)
    asked = (f"remote.origin.url={remote}",) if isinstance(remote, str) else ()
    settings = (*OFF, *asked, *whole, "pack.threads=3") if remote else OFF
    environment = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    # Commit text and names git cannot give as UTF-8 come back with replacement characters, never a crash,
    # unless the caller reads paths (`errors="surrogateescape"`), which then name the files they are. A
    # refusal's text always has replacements, so it can be printed and recorded whatever git said. Its command
    # is steward's text, but for a name the owner, a lane or origin chose (a branch, a config key), which its
    # caller gives `Written`, alone or as a part of an arg given as its parts (`refs/heads/`, the name). A
    # refusal names a command that holds one by its words before its first option or name alone, and quotes
    # it whole only behind a marker of its own, after any step its caller adds: git takes a branch that reads
    # as a step, such as one with U+00A0 for its spaces (#318).
    words = [(arg,) if isinstance(arg, str) else arg for arg in args]
    command = [part for word in words for part in (" ", *word)][1:]
    named, quoted = ("git ", *command), Marked(())
    if any(isinstance(part, Written) for part in command):
        quoted = quoted.marked("The command", *named)
        mine = itertools.takewhile(
            lambda word: len(word) == 1 and type(word[0]) is str and word[0][:1] != "-", words
        )
        named = (" ".join(("git", *(word for (word,) in mine))),)

    try:  # its group too: the ssh or credential helper it started, which would outlive it
        with process.group(
            ["git", *(word for setting in settings for word in ("-c", setting)), *map("".join, words)],
            starting=bounded,
            cwd=cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env={**environment, **(env or {}), **fixed},
        ) as child:
            # Retried while that changes: `communicate` loses no output
            last = _changed(grows) if grows else None
            while True:
                try:
                    stdout, stderr = child.communicate(
                        stdin.encode(errors="surrogateescape"), timeout=wait if grows is None else GIT_STALL
                    )
                    break
                except subprocess.TimeoutExpired:
                    if grows is None:
                        raise Refusal(*named, f" in {cwd} gave no answer in {wait} s", *quoted) from None
                    if (now := _changed(grows)) == last:
                        stalled = f" in {cwd} made no progress in {GIT_STALL} s: {grows} did not change"
                        raise Refusal(*named, stalled, *quoted) from None
                    last = now
    except OSError as error:
        raise Refusal(*named, f" could not run in {cwd}: {error.strerror}", *quoted) from None
    except subprocess.SubprocessError as error:  # its start failed (`bounded`)
        raise Refusal(*named, f" could not be set up in {cwd}: ", Written(str(error)), *quoted) from None
    if check and child.returncode not in ok:
        said = (stderr.strip() or stdout.strip()).decode(errors="replace")
        raise Failed(*Marked((*named, " failed", *quoted)).marked("Git said", Written(said)))
    if quiet and (warned := stderr.decode(errors="surrogateescape").strip()):
        raise Warned(*Marked((*named, " warned", *quoted)).marked("Git said", Written(warned)))
    # Only the trailing newline: a name may start or end with other whitespace, such as U+00A0.
    return stdout.decode(errors=errors).removesuffix("\n")


def _changed(top: Path) -> tuple[int, int]:
    """The bytes of the files under `top`, a git directory or a clone's, and the newest mtime of it and all in
    it, by one walk that follows no link and recurses at no depth (`directories`): what changes as a git that
    moves a whole repository progresses (`git`'s `grows`), its loose objects, its packs, the one it receives
    (`objects/pack/tmp_pack_*`) and its submodules' (`modules/`). A file gone, or one steward cannot look at,
    as the walk reaches it counts nothing: a pack renamed whole counts under its new name."""
    total, newest = 0, 0
    with contextlib.suppress(OSError):  # each directory below it counts by its entry in the one above it
        newest = os.lstat(top).st_mtime_ns
    for _, fd, entries, *_ in directories(str(top)):
        for entry in entries if fd is not None else ():
            with contextlib.suppress(OSError):
                found = os.stat(entry.name, dir_fd=fd, follow_symlinks=False)
                total += 0 if entry.is_dir(follow_symlinks=False) else found.st_size
                newest = max(newest, found.st_mtime_ns)
    return total, newest


@contextlib.contextmanager
def bounded() -> Iterator[bool]:
    """Where every git of steward's starts: within it steward's own soft RLIMIT_DATA is its gits' heap bound
    (`heap`), which a git started there keeps, as a child keeps every limit of the process that starts it, and
    however it is left, steward's own is back. A `preexec_fn` would set the bound in the child instead, but
    makes Python fork the whole of steward and run Python there, where without one it vforks: 2.8 ms of CPU
    for each git against 0.95 (#416). It holds the lock of every start (`process.STARTING`) from its set to
    its restore, so no other start, on any thread, interleaves them or keeps the bound. It yields whether the
    bound holds: a host may refuse it, as XNU does, and a git then starts without it (`doctor`); any other
    failure to set it is the git's failure to be set up, as SubprocessError."""
    with process.STARTING:
        own = resource.getrlimit(resource.RLIMIT_DATA)
        try:
            resource.setrlimit(resource.RLIMIT_DATA, heap())
        except (ValueError, OSError):  # XNU's refusal
            own = None
        except Exception as error:
            unset = f"its heap bound could not be set ({type(error).__name__})"
            raise subprocess.SubprocessError(unset) from None
        try:
            yield own is not None
        finally:
            if own is not None:
                resource.setrlimit(resource.RLIMIT_DATA, own)


def heap() -> tuple[int, int]:
    """The heap bound each git of steward's runs with (`bounded`), RLIMIT_DATA's soft and hard limits:
    `GIT_MEMORY`, or the owner's lower limit. XNU refuses it, as any RLIMIT_DATA below the size of the whole
    address map, which macOS's shared region alone passes, so there git runs without it (`doctor`)."""
    soft, hard = resource.getrlimit(resource.RLIMIT_DATA)  # the owner's own, when lower, stays
    return (GIT_MEMORY if soft == resource.RLIM_INFINITY else min(soft, GIT_MEMORY), hard)


def common_dir(source: Path) -> Path:
    """The git common directory of the checkout `source`: its `.git`, or the directory a `.git` file names
    (`--separate-git-dir`). Read by a git that runs nothing (`git`) and reads the repository's config and
    each file it includes, as only the reads of the owner's settings do besides (`settings`), and never
    through a link a lane made (`planted`). A checkout with no repository refuses, named (`repository`)."""
    repository(source)
    if cause := planted(source):
        raise Refusal(*cause)
    return Path(
        git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=source, errors="surrogateescape")
    )


def repository(checkout: Path) -> None:
    """Refuses, naming it and the remedy, a checkout with no `.git`: git there reads no repository, or that of
    a directory above it; one not here at all names `steward init`, which clones it. A `.git` steward cannot
    look up, as in a checkout it cannot search, may be there, so it refuses with its cause instead."""
    try:
        os.lstat(checkout / ".git")
    except FileNotFoundError:
        if not os.path.lexists(checkout):  # a `[[repos]]` one this machine has yet to clone (#573)
            raise Refused(
                f"{checkout} is not cloned here; run `steward init` at the project root, which clones it"
            ) from None
        raise Refused(
            f"{checkout} has no .git, so it is no checkout of a git repository; replace it with a clone of "
            "its repository"
        ) from None
    except OSError as error:
        raise Refused(f"{checkout / '.git'} cannot be read as git reads it ({error.strerror})") from None


def own_common(source: Path) -> Path:
    """Steward's own git common directory for the repository of the checkout `source` (`<root>/src/<name>`):
    `<root>/local/git/<name>`, outside every lane's sandbox, made once. Its config is steward's, what the
    repository's says of how to read it and how a tree's files compare copied by value (`COPIED`, not
    `worktreeConfig`, which reads a `config.worktree` a lane may write), a key set without a value as true:
    the compare settings as the owner's git in `source` resolves that config, each file it includes followed
    (`settings`, #429), once for every tree, so an include there by a condition, which may hold for some trees
    and not others, of a file that sets them refuses, named; a later change of the owner's applies once
    steward makes the directory again (`planted`'s remedy). All else git reads there links to the shared one
    (`LINKED`). So a git run against it reads no other config a lane may write, no file
    such config includes (`includeIf` too) and no `info/attributes`, while the owner's LFS filter,
    credential helper and ssh still apply (#132). The owner's global and system config applies, each
    `includeIf` of theirs matching as in the repository, save `"hasconfig:remote.*.url:"`, which git before
    2.36 never matches, and git 2.36 or newer matches on the remote URLs that config sets and, on a call that
    may reach origin, the URL steward asks origin by (`origin_url`), never one the repository's config
    sets."""
    own = source.parent.parent / "local" / "git" / source.name
    if own.is_dir():
        return own
    common = common_dir(source)
    shared = Written(str(common / "config"))  # read from the `.git`, as `planted` names it
    copied = ("config", "--file", shared, "-z", "--get-regexp", COPIED)
    found = git(*copied, cwd=Path("/"), errors="surrogateescape")  # copied byte for byte
    root = source.parent.parent
    resolved = settings(root, source, f"{COMPARED}|{INCLUDES}", "--local", "--includes")
    for key, value, file in resolved:
        if not key.startswith("includeif."):
            continue
        # What it may include, matched here or not, by its path as git takes it: one that starts with ~ or
        # %(prefix)/ expanded by git, as `--type=path` expands it alike, any other as it is, relative to its
        # file, its bytes kept; one git cannot expand (`~nosuchuser/`) it follows from no tree, failing where
        # it holds
        path = value or ""
        if path.startswith(("~", "%(prefix)/")):
            expand = ("config", "--file", os.devnull, "--type=path", "--default", Written(path))
            path = git(*expand, "--get", "include.path", cwd=Path("/"), ok=(0, 128), errors="surrogateescape")
            if not path:
                continue
        target = file.parent / path
        # a setting there, or another include by a condition, which git follows only where it holds
        sets = settings(root, Path("/"), f"{COMPARED}|{INCLUDES}", "--includes", "--file", str(target))
        if any(not re.fullmatch(INCLUDES, each) or each.startswith("includeif.") for each, _, _ in sets):
            once = Marked(
                (
                    f"steward copies how git compares a tree of {source.name} once, for every tree, from the "
                    "repository's config and each file it includes, so it follows no include there by a "
                    "condition, which may hold for some trees and not others, of a file that sets how; set "
                    "that in the repository's config itself, or in a file a plain `include.path` names, or "
                    "keep the `includeIf` in your global config, where steward's git matches it for each "
                    "tree as yours does; then run this again",
                )
            )
            once = once.marked("The file", Written(str(file)))
            raise Refusal(*once.marked("The line", Written(f"{key} = {value or ''}")))
    partial = None
    try:
        # made with no link on the way (`events.beneath`); what follows goes by path after the walk, steward's
        # steps as git's (DESIGN §2), and `planted` checks again before the first git through the links
        os.close(events.beneath(events.local_dir(source.parent.parent), own.parent, make=True))
        partial = Path(tempfile.mkdtemp(prefix=f".{source.name}.", dir=own.parent))  # whole, or never `own`
        config = str(partial / "config")
        for key, valued, value in (entry.partition("\n") for entry in found.split("\0") if entry):
            if key != "extensions.worktreeconfig":
                value = Written(value) if valued else "true"
                git("config", "--file", config, Written(key), value, cwd=Path("/"))
        for key, value, _ in resolved:
            if re.fullmatch(COMPARED, key):
                setting = "true" if value is None else Written(value)
                git("config", "--file", config, Written(key), setting, cwd=Path("/"))
        (partial / "info").mkdir()
        (common / "logs").mkdir(exist_ok=True)  # which git makes only once it needs it, never through a link
        for name in LINKED.split():
            (partial / name).symlink_to(common / name)
        try:
            partial.rename(own)
        except OSError:
            if not own.is_dir():  # else another steward made it first
                raise
    except OSError as error:
        raise Refusal(f"steward's git directory {own} could not be made: ", *parts(error)) from None
    finally:
        if partial is not None:
            shutil.rmtree(partial, ignore_errors=True)
    return own


def planted(source: Path, *refs: tuple[str, ...], registrations: bool = False) -> tuple[str, ...] | None:
    """Why a git of steward's in the source checkout `source` (`<root>/src/<repo>`), or against steward's own
    common directory for it (`own_common`), would write or read through a link a lane made (#187, #194), as a
    refusal's parts, or None. Below the owner's `local/` and `src/<repo>`, trusted as they resolve now (a
    retire holds the source to its start's, `followed`): a link at `local/git`, `local/git/<repo>`, its
    `config` or `info`, or at the source's `.git`; a `.git` steward cannot read as git does (`_common`); one
    of steward's links there (`LINKED`) leading elsewhere than into the common directory that `.git`, or the
    `.git` file and its `commondir`, lead to, or all of them, as once the repository moved; or a link, looked
    for from / down, on the way to or at what of it steward's links lead to, its `config`, or the reflog of
    each of `refs` (`logs/<ref>`, each as its parts, which the git writes), which git appends to through one;
    a link anywhere in what every git of its reads and writes (`STORE`), a loose ref or object, a pack, a
    table, a directory of them, or an `alternates` file, which names other object stores (#216), each refusal
    with its remedy; and, for a git that reads every tree's registration (`registrations`: a fetch,
    `worktree list`, `worktree add` and `worktree remove` read each one's HEAD, gitdir, rebase and bisect
    state; what is no directory there, git ignores), a link in one; or a `commondir` in a registration that
    leads, as git reads it (`_commondir`), elsewhere than to the common directory or through a link, whose
    refs that tree's HEAD would resolve in, each walk within its bounds (`walked`). Each path read from a
    link or `.git` is `Written`, and each a lane's names chose, or a link's target, goes behind a marker of
    its own (`Marked`, #318). Before steward's links are made, only the first. Never raises, on any input
    and any Python: whatever its body raises, from any helper, is its one line, the exception's class and
    message `Written`, while KeyboardInterrupt and SystemExit, no `Exception`, still stop steward."""
    try:
        own = source.parent.parent / "local" / "git" / source.name
        for path in (own.parent, own, own / "config", own / "info", source / ".git"):
            if os.path.islink(path):
                return (f"{path} is a link{FOUND}",)
        if not os.path.lexists(own):
            return None
        try:
            common = _common(source)
        except OSError as error:
            return (f"{source / '.git'} cannot be read as git reads it ({error.strerror})",)
        try:
            led = {name: os.readlink(own / name) for name in LINKED.split()}
        except OSError as error:
            return (f"{error.filename} is not the link steward made ({error.strerror})",)
        # each leads to its own name in the common directory, a link there left to the walk below: not through
        # a link on the way, as a lane swaps one in at src/<repo>, nor to another link that leads there
        # a link once on the way to each directory they lead into, nearly all into one (#416), and as text, as
        # each git of steward's pays for this check, whose cost was mostly its `Path`s (#591)
        ends = {name: os.path.split(os.path.join(own, to)) for name, to in led.items()}
        through = {parent: linked([parent]) for parent in {parent for parent, _ in ends.values()}}
        wrong = []
        for name, (parent, last) in ends.items():
            beside, its = os.path.split(os.path.join(common, name))
            if through[parent] or last != its or not events.same(parent, beside):
                wrong.append(name)
        if len(wrong) == len(led):
            moved = (
                f"{source / '.git'} leads elsewhere than the links of {own} do: if its owner moved it, check "
                f"that no lane of {source.name} is live and that no directory above {own}, from / down, is a "
                f"link, then delete {own} with all it holds, a link there alone, never what it leads to; "
                "steward makes it again"
            )
            return Marked((moved,)).marked("It leads to", Written(common))
        if wrong:
            astray = f"{own / wrong[0]} leads elsewhere than where {source / '.git'} leads"
            return Marked((astray,)).marked("It leads to", Written(led[wrong[0]]))
        paths = [f"{common}/{name}" for name in (*LINKED.split(), "config")]
        paths += [f"{common}/logs/{''.join(ref)}" for ref in refs]
        on = dict.fromkeys(up for path in paths for up in downto(path))
        if link := next(filter(os.path.islink, on), None):
            # its path, a ref's reflog, a name origin or the owner chose: behind its marker (#318)
            return Marked((Written(common), f" holds a link{FOUND}")).marked("The link", Written(link))
        packed = (  # each remedy in steward's own text alone, in words (DESIGN)
            ": git's maintenance packs loose objects and refs, which steward turns off for its gits and "
            f"every lane's; once no lane of {source.name} is live, check that nothing below refs, reftable "
            f"and objects of the repository {source} uses is a link, then pack its loose objects and refs, "
            "which brings all git made there back under the bound"
        )
        for name in STORE:
            if cause := walked(Written(f"{common}/{name}"), STORE_ENTRIES, packed):
                return cause
        if os.path.lexists(alternates := f"{common}/objects/info/alternates"):
            return (  # whoever made it: once a git wrote there, what it found through it is not copied in
                Written(alternates),
                f" names other object stores, so steward uses none: check that no lane of {source.name} is "
                f"live and that objects and objects/info of the repository {source} uses are no links, then, "
                "whoever made it, copy every object it borrows from them into that repository, as a full "
                "repack does, before deleting objects/info/alternates there, or the repository is left "
                "without them",
            )
        if not registrations:
            return None
        registered = Written(f"{common}/worktrees")  # where a step names any tree's registration
        try:
            with os.scandir(registered) as listing:  # what is no directory, git ignores
                held = [
                    (entry.path, entry.is_symlink())
                    for entry in listing
                    if entry.is_symlink() or entry.is_dir(follow_symlinks=False)
                ]
        except (FileNotFoundError, NotADirectoryError):  # no tree left, which git deletes it for
            held = []
        except OSError as error:
            if restorable(error):
                return Denied((registered, f" cannot be read ({error.strerror}){HIDDEN}"), registered)
            return (registered, f" cannot be read ({error.strerror}){HIDDEN}")
        for registration, link in held:
            if link:
                return Marked((registered, f" holds a link{FOUND}")).marked("The link", Written(registration))
            # its name, any tree's, as not steward's: a step names their directory, never it
            if cause := walked(Written(registration), restored=registered):
                return cause
            commondir = Written(os.path.join(registration, "commondir"))
            of_tree = ("the commondir of a tree's registration in ", registered)
            try:  # the ref store git resolves that tree's HEAD in, as git reads it
                led = _commondir(registration)
            except OSError as error:
                why = f" cannot be read as git reads it ({error.strerror})"
                if restorable(error):
                    return Denied((*of_tree, why), registered, "The file", commondir)
                return Marked((*of_tree, why)).marked("The file", commondir)
            if led is None:  # git then takes the registration itself, just walked, for it
                continue
            if link := next(filter(os.path.islink, downto(str(led))), None):
                through = Marked((*of_tree, f" leads through a link{FOUND}")).marked("The file", commondir)
                return through.marked("The link", Written(link))
            if not events.same(led, common):
                elsewhere = (
                    " leads to another common directory than the repository's, so steward uses nothing there"
                )
                return Marked((*of_tree, elsewhere)).marked("The file", commondir)
        return None
    except Exception as error:  # from any helper, on any input and any Python: one line, never a traceback
        told = f"steward cannot tell whether a link is in {source}'s git, so it touches nothing through one"
        return Marked((told,)).marked("The error", Written(f"{type(error).__name__}: {error}"))


def _common(source: Path) -> str:
    """The real path of the common directory of the checkout `source`, found as git finds it: its `.git`
    directory, or the git directory a `.git` file names (`gitdir: `), relative to `source` or not, and the one
    that one's `commondir` names, relative to it or not, if it has one (a linked worktree's). Raises
    OSError, also for a path either names that git cannot use, empty or longer than PATH_MAX."""

    dot = source / ".git"
    if os.path.isdir(dot):  # not `Path.is_dir`, which raises on Python 3.11 on a path it cannot search
        return os.path.realpath(dot)
    named = events.contents(dot).rstrip(b"\r\n")
    if not named.startswith(b"gitdir: "):
        raise OSError(errno.EINVAL, "it names no git directory")
    gitdir = os.path.join(source, _usable(named.removeprefix(b"gitdir: "), "the git directory it names"))
    return os.path.realpath(_commondir(gitdir) or gitdir)


def _commondir(gitdir: str) -> Path | None:
    """The common directory the `commondir` of the git directory `gitdir` names, as git reads it: its trailing
    line ends dropped, relative to `gitdir` or not, unresolved; or None when it has none. Raises OSError, also
    for one git cannot use (`_usable`)."""
    try:
        named = events.contents(Path(gitdir, "commondir"), follow=True).rstrip(b"\r\n")
    except FileNotFoundError:
        return None
    return Path(gitdir, _usable(named, "the commondir there"))


def _usable(value: bytes, what: str) -> str:
    """The path `value` that the file `what` names, refused (OSError) when git cannot use it: empty or longer
    than PATH_MAX."""
    wrong = {
        "is empty": not value,
        "is over 4,096 bytes": len(value) > 4096,  # PATH_MAX
    }
    if why := next((why for why, held in wrong.items() if held), None):
        raise OSError(errno.EINVAL, f"{what} {why}")
    return os.fsdecode(value)


def source_git(
    source: Path,
    *args: str | tuple[str, ...],
    check: bool = True,
    errors: str = "replace",
    remote: str | None = None,
    writes: Iterable[tuple[str, ...]] = (),
    registrations: bool = False,
    stdin: str = "",
    quiet: bool = False,
    grows: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> str:
    """git in the source checkout `source`, against steward's own common directory for it (`own_common`),
    never through a link a lane made there, nor on the way to a ref of `writes` or its reflog, nor, for a git
    that reads every tree's registration, in one (`planted`); bounded by the growth of `grows` (`git`)."""
    own = {**(env or {}), "GIT_COMMON_DIR": str(own_common(source))}
    if cause := planted(source, *writes, registrations=registrations):
        raise Refusal(*cause)
    return git(
        *args,
        cwd=source,
        check=check,
        env=own,
        errors=errors,
        remote=remote,
        stdin=stdin,
        quiet=quiet,
        grows=grows,
    )


class Target(NamedTuple):
    """What a lane's worktree checks out: `sha`, on `branch` unless detached (a gate)."""

    sha: str
    branch: str | None
    base: str | None  # the remote branch a new branch starts from
    mode: str  # "detached" (gate), "pr-branch" (a fix round, or a parked lane's branch) or "new-branch"
    url: str  # origin's (`origin_url`), whence the checkout fetches what a partial clone lacks
    local: str | None = None  # the existing branch's tip as checked, which the fast-forward must still find


def settings(
    root: Path,
    at: Path,
    pattern: str,
    *how: str,
    kind: str | None = None,
    run: Callable[..., str] | None = None,
) -> list[tuple[str, str | None, Path]]:
    """Each key `pattern` matches, its value (None for a key set without one) as git converts it to `kind`
    (`--type`: `bool-or-str`, `path`), and the file git reads it from, in git's order, as git in `at`, a
    checkout of the project `root` or a submodule of one, reads them `how` (`--file <f>`, one file alone,
    whose includes git never follows; `--local --includes`, the repository's config and each file it
    includes, `own_common`), or as `run` does, a git in a lane's tree (`changes.changed`): the
    owner's settings by git's own resolution, each include and conditional include followed as git follows it
    there, so the last value is the one git takes. The one way steward reads config as the owner (#429).
    Following an include gives no power beyond a direct key: a lane that can write a config could set each
    key there itself. A lane that cannot, as a Codex lane cannot write the repository's config nor the
    owner's own, still writes files where it works (`lane_written`), its tree's `config.worktree` too, and an
    include that leads there would set what it could not: so a key, or an include line, git reads from such a
    file refuses, naming the file and the key, never followed. Read by a git that runs nothing, bounded
    (`git`); a key on its command line, as steward's own `-c` (`OFF`), none matches."""

    def listed(*query: str) -> list[tuple[str, str, str, str]]:
        shown = ("config", "-z", "--show-origin", *how, *query)
        asked = {"ok": (0, 1), "errors": "surrogateescape"}
        found = (run(*shown, **asked) if run else git(*shown, cwd=at, **asked)).split("\0")[:-1]
        # Each entry is its origin (`file:<path>`, relative to `at` for the repository's own config), then
        # the key and, after a newline, its value
        return [
            (origin, *entry.partition("\n")) for origin, entry in zip(found[::2], found[1::2], strict=True)
        ]

    # Include lines apart from a `kind`, which git applies to each line it lists, followed or not: a path of
    # `~user/` that names no user fails `path`, though git never follows an include whose condition fails
    if kind:
        entries = listed(f"--type={kind}", "--get-regexp", pattern) + listed("--get-regexp", INCLUDES)
    else:
        entries = listed("--get-regexp", f"{pattern}|{INCLUDES}")
    # A file an include names may be any project's: the registry is read for that alone, so one steward
    # cannot read refuses a read of a config that holds an include line, followed or not, never one that holds
    # none
    roots = [root]
    if any(re.fullmatch(INCLUDES, key) for _, key, _, _ in entries):
        try:
            roots += registered(os.environ)
        except ProjectError as error:
            unread = Marked(
                (
                    f"the config git reads in {at} holds an include line, whose file steward judges against "
                    "the root of every project registered on this host, and it cannot read the registry; "
                    "correct it, so it "
                    "lists each project's root as `steward init` writes it",
                )
            )
            raise Refusal(*unread.marked("The error", Written(str(error)))) from None
    read = []
    for origin, key, valued, value in entries:
        file = at / origin.removeprefix("file:")
        if origin.startswith("file:") and lane_written(roots, file):
            # Never "move it into your own config": the lane may have written it
            planted = Marked(
                (
                    f"git in {at} reads a setting steward uses from a file a lane may write, which never "
                    "steers steward; unset it in that file, and point no include of yours where a lane "
                    "writes",
                )
            )
            raise Refusal(*planted.marked("The file", Written(str(file))).marked("The setting", Written(key)))
        if re.search(pattern, key):  # not an include line listed for this check alone
            read.append((key, value if valued else None, file))
    return read


def lane_written(roots: Iterable[Path], path: Path) -> bool:
    """Whether a lane that cannot write a git config may write the file `path`, as git names it, or swap it,
    or a directory on its way, for a link once git read it: whether `path` or any directory it names is,
    by its real path and its identity (`events.identity`), so no link, nor a name in another case or form that
    a filesystem folds, leads past it, where a Codex lane's sandbox grants it writes (`plain.launch_args`)
    below each project root of `roots`, those steward runs lanes of on this host (`project.registered`):
    `state/`, `local/cache`, every lane's tree and a plain lane's temporary directory (`local/t`); or, of any
    git directory, all `git_dirs` grants there (`GIT_WRITTEN`). Not /tmp nor the TMPDIR it writes too, which
    every process of the host may write, nor a link of the owner's whose target a lane swaps once git read
    it (DESIGN, known limits)."""
    tops = [
        top
        for project in roots
        for local in (events.local_dir(project),)
        for top in (project / "state", local / "cache", local / "t", worktrees_dir(project))
    ]
    keys = [events.identity(top) for top in tops]
    for named in (path, *path.parents):
        real = Path(events.real(named))
        if any(events.identity(up) in keys for up in (real, *real.parents)) or any(
            os.path.isdir(up / "objects")
            and os.path.lexists(up / "HEAD")
            and any(events.same(below, up / name) for name in GIT_WRITTEN)
            for below, up in zip((real, *real.parents), real.parents, strict=False)
        ):
            return True
    return False


def https_url(slug: str) -> str:
    """GitHub's https URL of the repo `slug`."""
    return f"https://github.com/{slug}.git"


def origin_url(source: Path, slug: str) -> str:
    """GitHub's URL of the repo `slug`, by the transport of origin's first URL in the config git reads in the
    checkout `source` (`settings`, the files it includes too), https or ssh: the one thing of that config,
    which a lane may write (#122, #128), that picks what steward asks. Nothing else of it reaches git or a
    refusal. Of several URLs, the first, which git fetches from; none refuses, naming the command that sets
    one. A checkout with no repository, or a link a lane made in its git, refuses first (`common_dir`), as
    git there would read another repository's config, or the owner's global config alone. Read in `source`
    alone, never in a lane's tree: it is the repository's one origin, which each fetch of steward's for it
    asks, a lane tree's lazy one too (`lane_git`), whatever URL that tree's own git would take."""
    common_dir(source)
    urls = settings(source.parent.parent, source, r"^remote\.origin\.url$")
    if not urls:
        raise Refused(
            f"the config git reads in {source} names no URL for origin, which steward asks GitHub by; set "
            f"GitHub's, `git -C {source} config remote.origin.url {https_url(slug)}`"
        )
    url = urls[0][1] or ""
    if GITHUB_REMOTE.fullmatch(url) is None:
        raise Refusal(
            f"origin's first URL in the config git reads in {source} is no https or ssh URL of GitHub's"
        )
    return https_url(slug) if url.startswith("https:") else f"git@github.com:{slug}.git"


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
    at: str | None = None,
) -> Target:
    """Fetch what the lane needs from origin, at `url` (`origin_url`), and decide its checkout, refusing what
    would be wrong: a gate's PR head that is not `head`, and a PR branch or `branch` that another worktree
    holds or that holds commits the remote branch lacks. Any other lane with `pr` works on `branch`, the PR's
    (`pr_branch`). `adopt`: the branch and tip a stopped lane left (`lane start --resume`), which a fix round
    takes over as they are, once the PR's branch is that branch and the tip holds all of `origin`'s. `at`: the
    commit a parked lane's `branch`, or a parked gate's PR, is at on origin (`lane redispatch`), with or
    without `pr`, refused unless the fetched tip, the one checked out, is exactly it; one without `pr` keeps
    the `base` it started from. Nothing in the source checkout's branches changes here."""
    if kind == "gate":
        ref = f"refs/remotes/origin/pr/{pr}"
        sha = _fetch(source, url, (f"refs/pull/{pr}/head",), (ref,))
        if at is not None and sha != at:
            moved = Marked(
                (
                    f"PR #{pr} has moved from the head the gate was parked at, which its brief names; gate "
                    "its head now with a brief of its own (`steward lane start --kind gate`)",
                )
            )
            raise Refusal(*moved.marked("Its head", Written(sha)).marked("The head", Written(at)))
        if sha != head:
            raise Refusal(f"PR #{pr}'s head is ", Written(sha), ", not --head ", Written(head))
        return Target(sha, None, None, "detached", url)
    if pr is not None or at is not None:
        name = Written(branch)
        remote = _fetch(source, url, ("refs/heads/", name), ("refs/remotes/origin/", name))
        if at is not None and remote != at:
            moved = Marked(
                (
                    "origin's branch has moved from the head the lane was parked at; redispatch it with "
                    "`--head <its head now>` once you have checked what that holds",
                )
            )
            moved = moved.marked("The branch", name).marked("Its head", Written(remote))
            raise Refusal(*moved.marked("The head", Written(at)))
        if adopt is None:
            kept = base if pr is None else None  # a parked lane's, which a PR has in its own
            return Target(remote, branch, kept, "pr-branch", url, _local(source, branch, branch, remote))
        stopped, tip = adopt
        if stopped != branch:
            refusal = Marked((f"PR #{pr}'s branch is not the branch of the lane it resumes",))
            refusal = refusal.marked("The PR's branch", name)
            raise Refusal(*refusal.marked("The lane's branch", Written(stopped)))
        if not _contains(source, tip, remote):
            refusal = Marked((f"origin's branch of PR #{pr} has commits that the resumed lane's tip lacks",))
            raise Refusal(*refusal.marked("The branch", name).marked("The tip", Written(tip)))
        return Target(tip, branch, None, "pr-branch", url, tip)
    base = base or repo.default_branch
    name = Written(base)
    sha = _fetch(source, url, ("refs/heads/", name), ("refs/remotes/origin/", name))
    return Target(sha, branch, base, "new-branch", url, _local(source, branch, base, sha))


def _fetch(
    source: Path, url: str, remote: tuple[str, ...], ref: tuple[str, ...], grows: Path | None = None
) -> str:
    """Origin's ref of exactly the name `remote`, at `url`, as the ref `ref`, each given as its parts,
    forced, refused when origin has none: fetched by the SHA of its line in `ls-remote`, as a refspec's
    source is taken by git's rev-parse rules, so where origin lacks `refs/heads/<b>` it takes
    `refs/tags/refs/heads/<b>`, and ls-remote lists each ref whose tail its pattern matches. The one ref
    this writes, never through a link a lane made on its way or its reflog's (`planted`), no tag it would
    follow, no FETCH_HEAD and no submodule's ref, so a fetch never moves a ref steward does not name and
    walk (`unfolded`). As every git of steward's in the source, against steward's own common directory
    (`source_git`), so it reads none of the source repository's config, which a lane may write (#128, #132),
    and with the source's objects, refs and shallow file: origin sends only what is new, and a shallow source
    gets what its boundary needs. With `grows`, bounded by its growth (`git`), not by `GIT_WAIT`. Returns
    that SHA, origin's, which a lane cannot change as it may the ref (#450)."""
    # Lines split on \n alone, which no ref name holds; names keep their bytes, as `pr_branch` reads them
    listed = source_git(source, "ls-remote", url, remote, errors="surrogateescape", remote=url).split("\n")
    name = "".join(remote)
    tip = next((sha for sha, _, each in (line.partition("\t") for line in listed) if each == name), "")
    if not tip:
        missing = Marked(
            ("origin has no ref of the exact name steward fetches; push it, or name one origin has",)
        )
        raise Refusal(*missing.marked("The ref", *remote))
    refspec = ("+", tip, ":", *ref)
    source_git(source, *FETCH, url, refspec, remote=url, writes=[ref], registrations=True, grows=grows)
    return tip


def pr_branch(source: Path, url: str, pr: int) -> str:
    """The branch on `origin` whose tip is PR #`pr`'s head: the branch a lane with `pr` works on, a gate
    excepted. Read from origin, never fetched: no ref moves before the start has checked the name
    (`resolve_target` fetches it). Refused when no branch, or more than one, has that tip."""
    pull = f"refs/pull/{pr}/head"
    # Lines split on \n alone, which no ref name holds: one may hold any other line break. Names keep their
    # bytes, so one that is not UTF-8 is never taken for another.
    listed = source_git(source, "ls-remote", url, pull, "refs/heads/*", errors="surrogateescape", remote=url)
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
        where = "the tip of several branches" if heads else "the tip of no branch"
        refusal = Marked((f"PR #{pr}'s head is {where} on origin, so its branch is unknown",))
        found = (Written(", ".join(heads)),) if heads else ()
        raise Refusal(*refusal.marked("The head", Written(sha)).marked("Its branches", *found))
    (name,) = heads
    return name


def _local(source: Path, name: str, remote: str, tip: str) -> str | None:
    """The tip of the local branch `name`, which the lane may reuse (a fix round's PR branch, or a branch an
    earlier lane kept), or None when there is none. Refused while another worktree holds it, in any case, or
    while it holds a commit that `tip`, origin's branch `remote` as `_fetch` read it, lacks: that is someone's
    work, left as is."""
    # Before the lookup, which is case-sensitive for a packed ref, so a held Fix is found whether or not fix
    # resolves.
    # Lines split on \n alone, which no branch name holds: -z needs git 2.36. A path that holds a \n reads as
    # more lines, never fewer, so at worst a name made of its tail is refused as held.
    # The first tree is the source, which git names by the common directory it runs with.
    path = None
    listed = source_git(
        source, "worktree", "list", "--porcelain", errors="surrogateescape", registrations=True
    )
    for line in listed.split("\n"):
        if line.startswith("worktree "):
            path = line.removeprefix("worktree ") if path is not None else str(source)
        # Folded, whatever the filesystem: where it folds, refs/heads/Fix is fix's file.
        elif folded(line) == folded(f"branch refs/heads/{name}"):
            refusal = Marked(("the lane's branch is checked out in a worktree",))
            raise Refusal(*refusal.marked("The branch", Written(name)).marked("The worktree", Written(path)))
    ref = ("refs/heads/", Written(name))
    local = source_git(source, "rev-parse", "--verify", "--quiet", ref, check=False) or None
    if local is None:
        return None
    if not _contains(source, tip, local):
        refusal = Marked(("the local branch has commits that origin's branch lacks; it is left as is",))
        refusal = refusal.marked("The branch", Written(name))
        raise Refusal(*refusal.marked("Origin's branch", Written(remote)))
    return local


def folded(name: str) -> str:
    """`name` as a case- and normalization-insensitive filesystem compares it (Linux casefold: NFD and full
    case folding), segment by segment, since no segment's fold crosses a `/`: two ref names that fold alike
    are one file there."""
    return unicodedata.normalize("NFD", unicodedata.normalize("NFD", name).casefold())


def listed(directory: Path, name: str) -> str | None:
    """The entry of `directory`'s listing that is the file `name` opens there, None where it opens nothing
    steward can stat, as git cannot open it either: the one lookup of an entry by its name, which a
    filesystem that folds case and normalization opens under another (#228). A sibling gone or unstattable
    mid-listing is skipped; refused, never a raw OSError, where the listing cannot be read or no entry is
    `name`'s file, as when it went meanwhile."""
    try:
        found = os.lstat(directory / name)
    except OSError:
        return None
    said: tuple[str, ...] = ()
    try:
        entries = os.listdir(directory)
    except OSError as error:
        said = (Written(str(error)),)
    else:
        if name in entries:
            return name
        for each in entries:
            with contextlib.suppress(OSError):  # gone, or never there for steward
                if os.path.samestat(os.lstat(directory / each), found):
                    return each
    refusal = Marked(("steward cannot tell which entry of a directory is the file a name opens there",))
    refusal = refusal.marked("The directory", Written(str(directory))).marked("The name", Written(name))
    raise Refusal(*refusal.marked("The system said", *said))


def escaped(name: str) -> str:
    """A name read with surrogate escapes, as a refusal shows it: UTF-8 as it is, any other byte as a
    backslash escape, so a name that is not UTF-8 is never shown as one that is."""
    return os.fsencode(name).decode(errors="backslashreplace")


def unfolded(source: Path, refs: Iterable[tuple[str, ...]]) -> None:
    """Refuse unless the filesystem opens each of `refs`, each as its parts (`Written` for a name steward did
    not write), and the reflog git writes beside it, by the loose path of its bytes, as a case-sensitive store
    does. Where it folds case and normalization, a loose file or directory of another case (a
    refs/heads/Steward/ that refs/heads/steward/x opens) stands in for it to every git that reads or writes
    it, while git's packed lookup and its listings go by the bytes. Asked of the filesystem itself, so a store
    that folds nothing never refuses. The refusal says what it found and leaves it to a person, with no
    remedy: every git command that repairs a twin follows a link a lane can plant (DESIGN §2, known limits).
    It names the path the start reads, which opens the twin there, only where that path is steward's own
    text, and each ref it needs and the twin that ref opens only after its cause, behind fixed markers
    (`Marked`, #326)."""
    common = common_dir(source)
    opened = {}  # each path, as its parts, that opens another's file or directory: what it reads, and that
    for path in (each for ref in sorted(refs, key="".join) for each in (ref, ("logs/", *ref))):
        at = common
        for part in "".join(path).split("/"):
            if (twin := listed(at, part)) is None:  # nor below it: git reads a packed ref by its bytes
                break
            if twin != part:
                opened[path] = (at / part, at / twin)
                break
            at /= part
    if not opened:
        return
    found, read = Marked(()), set()
    for path, (at, twin) in opened.items():
        found = found.marked("Steward needs", *path).marked("It opens", Written(twin.relative_to(common)))
        own = "".join(itertools.takewhile(lambda part: not isinstance(part, Written), path))
        if len(str(at.relative_to(common))) <= len(own):
            read.add(str(at))
    where = [", read at ", ", ".join(sorted(read))] if read else []
    raise Refusal(
        "a ref or reflog steward needs opens another's, which differs only in case or normalization from it, "
        "on this filesystem, which folds case",
        *where,
        "; steward starts no lane that needs such a ref until a person resolves the twin (DESIGN §2, known "
        "limits: case twins)",
        *found,
    )


def _contains(source: Path, tip: str | tuple[str, ...], commit: str) -> bool:
    return source_git(source, "rev-list", "--count", commit, "--not", tip, "--") == "0"


def _at(source: Path, target: Target) -> tuple[list[str], str]:
    """The options and start point that check `target` out. A branch that is absent is made with `-b`, which
    git refuses once it exists, so a branch that appeared since the check is never reset. One that exists is
    fast-forwarded by compare-and-swap from the tip that was checked, so a commit that landed on it since
    makes the start refuse instead of being reset away."""
    if target.branch is None:
        return ["--detach"], target.sha
    branch = Written(target.branch)
    if target.local is None:
        return ["-b", branch], target.sha
    ref = ("refs/heads/", branch)
    source_git(source, "update-ref", ref, target.sha, target.local, writes=[ref])
    # A branch name, which checkout and worktree add read as refs/heads/<branch> before a tag or any ref of
    # that short name; refs/heads/<branch> itself would detach.
    return [], branch


def add_worktree(source: Path, path: Path, target: Target) -> None:
    """The lane's checkout: `git worktree add` at `path`, and its checkout, against steward's own common
    directory (`source_git`), so the only filter that runs is one the owner's config defines, as git-lfs,
    which leaves each file it tracks as its pointer (`GIT_LFS_SKIP_SMUDGE` in `git`), so it asks no host,
    whatever a committed `.lfsconfig` names: a lane that needs the content fetches it itself, with its own
    git (`git lfs pull` in the repo's `setup`, which the lane runs). The checkout, which writes the whole
    tree, is a call of its own, bounded by `CHECKOUT_WAIT`, so a large one runs to its end, while what reads
    every tree's registration, which a lane may make a FIFO, refuses within `GIT_WAIT`. A git cut off by its
    bound leaves its registration (`worktree add` killed mid-way, locked), which holds the branch: that one
    is this start's, made by none other, and it goes, at its real path, never through a link swapped in
    meanwhile (`delete`), so only the tree is left to the start's refusal."""
    options, start = _at(source, target)
    own = own_common(source)
    if cause := planted(source):  # before the first write through steward's links
        raise Refusal(*cause)
    common = (own / "worktrees").readlink().parent  # where `planted` holds steward's links to lead
    (common / "worktrees").mkdir(exist_ok=True)  # git deletes it once no tree is left
    # git names it by the tree, while no other has that name; a real path, as `planted` just checked
    registration = common / "worktrees" / path.name
    made = not os.path.lexists(registration)
    # The branch, and its reflog, which `-b` appends to (`planted`)
    writes = [("refs/heads/", Written(target.branch))] if target.branch else []
    try:
        add = ("worktree", "add", "--quiet", "--no-checkout", *options, str(path), start)
        # for `laneremove.completed`
        source_git(source, *add, writes=writes, registrations=True, env={"LC_ALL": "C"})
        # As `worktree add` checks a tree out, in the tree, whose `.git` git just wrote, fetching from origin
        # what a partial clone lacks (#144).
        checkout = ("reset", "--hard", "--no-recurse-submodules", "--quiet")
        git(*checkout, cwd=path, env={"GIT_COMMON_DIR": str(own)}, wait=CHECKOUT_WAIT, remote=target.url)
    except Refused:
        if made:
            delete(registration)
        raise
    if target.branch:
        # `git push` from the lane updates origin's branch of the same name, whatever pushDefault says: in
        # the repository's own config, which the lane's git reads.
        config, branch = Written(str(common / "config")), Written(target.branch)
        for key, value in (
            ("remote", "origin"),
            ("pushRemote", "origin"),
            ("merge", ("refs/heads/", branch)),
        ):
            git("config", "--file", config, ("branch.", branch, f".{key}"), value, cwd=Path("/"))


def recorded(gitdir: Path) -> Path | None:
    """The `.git` of the tree git records in its registration `gitdir`, relative to that or not, or None."""
    with contextlib.suppress(OSError):
        if named := os.fsdecode(events.contents(gitdir / "gitdir").strip()):
            return gitdir / named
    return None


def remove_worktree(launch: dict) -> list[tuple[str, ...]]:
    """Remove a lane's worktree, never its branch, and no other tree's registration: no repository-wide
    prune, which deletes the git directory of every tree whose directory is gone, another lane's or the
    owner's, with the commits only its HEAD holds (#118). Steward deletes the tree and then the launch
    record's git directory, which is the tree's registration, itself (`delete`), at their real paths
    (`resolved`), never git, which deletes by name, and deletes nothing through a link nor anything that was
    not in the two (#214). The git directory stays while git records it at another tree that is there, as a
    prune judges it, never by a path git reads from a file the lane may write; a locked tree, which git keeps,
    never comes here (`laneremove.remove`). Returns what of the two is still there, one cause at a time, a
    link that keeps it first (`linked`), with the remedy that clears it; a link a process the lane left swaps
    in meanwhile may go unnamed. Never raises."""
    tree, *rest = paths = resolved(launch)
    path, gitdir = Path(launch["worktree"]), rest[0] if rest else None
    there, at = None, linked(paths)
    if at is None:
        delete(tree)
        link = recorded(gitdir) if gitdir else None  # this tree's, if its top could not be deleted
        # Not `Path.exists`, which raises on Python 3.11 on a path too long or that cannot be searched
        if link and os.path.exists(link) and not events.same(link.parent, tree):
            there = link.parent
        # None, or empty, is prunable too, and so is a git directory that is no directory, a file a lane left
        # there, but not once a link swapped in at the tree hid its `.git` from `exists`, which reads through
        # one: the look keeps the pair on the tree's side
        if gitdir is not None and there is None and (at := linked(paths)) is None:
            delete(gitdir)
        at = at or linked(paths)
    if at:
        link = f"{at} is a link{FOUND}"
        return [(f"the worktree {path}: ", link, "; clear that, then retire the lane")]
    deletable = "make what is left deletable"
    if os.path.lexists(tree):
        return [left(path, gitdir, "steward could not delete all of it", remedy=deletable)]
    if there is not None:
        # the path read from the `gitdir` a lane writes: behind its marker, after the step (#318)
        elsewhere = Marked(("git records it at another tree that is there",))
        return [left(path, gitdir, *elsewhere.marked("The directory", Written(str(there))))]
    if gitdir is not None and os.path.lexists(gitdir):
        return [left(path, gitdir, "its git directory could not be deleted", remedy=deletable)]
    return []


def delete(path: Path, *, restore: bool = False) -> tuple[str, OSError] | None:
    """Delete what is at the real path `path`, a directory and all in it, as far as it can, or a file a lane
    left in its place, a FIFO too (#275), never a link it finds there, nor through one, on its way from /
    neither: `shutil.rmtree(path, ignore_errors=True)`, without its recursion (`directories`), however deep,
    so it deletes nothing that was not in `path`, whatever link is swapped in meanwhile (#214); a link swapped
    in at `path` between its look and its unlink, which no call of Linux's refuses, it deletes, the link
    alone, never what it leads to. It opens no directory above `path` to read (`O_PATH`, from / down), save
    on macOS, which has no `O_PATH` and opens `path`'s parent to read, by a path no link may lead along
    (`O_NOFOLLOW_ANY`, macOS 11 or later). With `restore`, each directory in it gets the owner's bits back
    first (`directories`). Never raises; whatever is left, the caller names: it returns the first thing it
    could not delete, by its path, and why, a link at `path` as ELOOP, else None."""
    parent, failed = None, None
    try:
        if hasattr(os, "O_PATH"):
            flags = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW
            parent = os.open("/", flags)
            for name in path.parent.parts[1:]:
                parent, above = os.open(name, flags, dir_fd=parent), parent
                os.close(above)
        else:
            parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW_ANY)
    except OSError as error:
        if parent is not None:
            os.close(parent)
        return None if isinstance(error, FileNotFoundError) else (str(path.parent), error)

    # The first error that leaves something there, never one of a name gone meanwhile, nor a directory's
    # open that found none: the top's is the stat's below to judge, any other's the unlink's of its name
    try:
        for named, fd, entries, error, _ in directories(path.name, dir_fd=parent, restore=restore):
            if failed is None and error and not isinstance(error, (FileNotFoundError, NotADirectoryError)):
                failed = str(path.parent / named()), error
            for entry in entries if fd is not None else ():  # never by name from where steward runs
                try:
                    (os.rmdir if entry.is_dir(follow_symlinks=False) else os.unlink)(entry.name, dir_fd=fd)
                except FileNotFoundError:
                    pass
                except OSError as error:
                    failed = failed or (str(path.parent / named() / entry.name), error)
        mode = os.stat(path.name, dir_fd=parent, follow_symlinks=False).st_mode
        if stat.S_ISDIR(mode):
            os.rmdir(path.name, dir_fd=parent)
        elif stat.S_ISLNK(mode):
            failed = failed or (str(path), OSError(errno.ELOOP, os.strerror(errno.ELOOP)))
        else:
            os.unlink(path.name, dir_fd=parent)
    except FileNotFoundError:
        pass
    except OSError as error:
        failed = failed or (str(path), error)
    finally:
        os.close(parent)
    return failed


def left(worktree: Path, gitdir: Path | None, *cause: str, remedy: str = "clear that") -> tuple[str, ...]:
    """A worktree a removal left, as its refusal's parts name it (`Marked`): whether its git link is whole, or
    its directory is gone but git still lists it, or its link is gone (or none on record); `cause`; and
    `remedy`, what clears that cause, whatever the link's state; and last, what `cause` holds behind its
    markers, such as what git said (#320)."""
    if whole(worktree, gitdir):
        state = "its git link whole"
    elif counts_as_worktrees(gitdir) and not worktree.is_dir():
        state = "its directory gone, git still lists it"
    else:
        state = "its git link gone" if gitdir is not None else "no git directory on record"
    return Marked((f"the worktree {worktree}, {state}: ", *cause)).then(f"; {remedy}, then retire the lane")


def whole(worktree: Path, gitdir: Path | None) -> bool:
    """Whether a lane's tree has its git link: the launch record's git directory, and its `.git`."""
    return counts_as_worktrees(gitdir) and os.path.exists(worktree / ".git")


def counts_as_worktrees(gitdir: Path | None) -> bool:
    """Whether steward counts the launch record's git directory `gitdir` as still a worktree's, one to detach,
    remove through Orca and check for work. Steward's own rule, not git's: only while it holds both its HEAD,
    without which git cannot read it, so there is no branch to detach and no work to check, and its `gitdir`,
    without which git neither lists it nor keeps it. What a removal that a directory it could not delete
    stopped left of one, steward's, which deletes all else, or the git Orca's runs, which deletes what comes
    before it, either of the two gone, steward counts as leftovers its deletion alone removes, a retire only
    once the launch record holds that removal's receipt (#275)."""
    return gitdir is not None and all(os.path.lexists(gitdir / name) for name in ("HEAD", "gitdir"))


def git_dirs(gitdir: Path) -> list[Path]:
    """The git directories a commit or push in the worktree of `gitdir` writes, and no more: the repo's
    objects, refs and reflogs (and its `reftable`, which holds both in a reftable-format repo), its LFS store
    (which `git lfs pull` writes, in a lane's setup too), and the worktree's own git directory `gitdir` (which
    Codex's sandbox otherwise keeps read-only as the target of the cwd's `.git` pointer). The repo's `config`
    and `hooks` stay read-only to a Codex lane, so it cannot plant anything that later runs outside its
    sandbox, in the owner's checkout or another lane."""
    common = gitdir.parent.parent
    shared = [common / name for name in ("objects", "refs", "logs", "lfs")]
    for directory in shared:
        directory.mkdir(exist_ok=True)
    reftable = [common / "reftable"] if (common / "reftable").is_dir() else []
    return [*shared, *reftable, gitdir]


def lane_git(
    source: Path,
    launch: dict,
    *args: str,
    errors: str = "replace",
    index: str | None = None,
    common: Path | None = None,
    ok: tuple[int, ...] = (0,),
    stdin: str = "",
    quiet: bool = False,
    remote: str | None = None,
    grows: Path | None = None,
) -> str:
    """Run git in the worktree of the lane whose launch record is `launch`, from the coordinator's side: the
    one way every git of steward's in a lane's tree goes, on every backend, save the start's own two, which
    run in the tree it has just made, before any agent ran there (`add_worktree`'s checkout and the start's
    `rev-parse --absolute-git-dir`). That git runs as the owner, outside any sandbox, so it never runs while a
    lane's link would lead it out of the tree and the repository (`followed`, #183). The git directory is the
    launch record's, never the one the worktree's `.git` pointer names, and the common directory git takes
    config, objects and the shallow file from is steward's own for the source checkout `source`
    (`own_common`), never the one the git directory's `commondir` names (a live lane may flip either at any
    time), so it reads no config the lane wrote, its own `config.worktree` neither. Refs are another matter:
    git's ref store takes its common directory from the git directory's own `commondir` file, never from
    GIT_COMMON_DIR, so a lane that rewrites or deletes that file makes this git read the shared refs and their
    reflogs, the tip of the branch HEAD names too, from a store it chose; the tree's own refs and reflogs,
    HEAD's among them, still come from the git directory. No caller loses work by it (#335): a forged tip
    shows no more than the lane's own checkout of that commit would, the shared refs it adds to a retire's
    count only count more, a retire's removal refuses a `commondir` that leads elsewhere (`followed`), and its
    count a ref planted in the git directory (`gitdirs.unclean`). As every git of steward's, it runs no
    command and reaches no host the lane's config chose (`git`), so an object git lacks is never fetched
    lazily from a promisor remote the lane configured, nor by a command it names; a `remote` call fetches
    what a partial clone lacks from origin at steward's URL instead (`git`, #144). Once the worktree's
    directory is gone, git runs in the git directory as its work tree too, for what needs none (`update-ref`
    on its HEAD), whatever is left of the worktree's path. An `index` file steward made stands in for the
    lane's own index, whole in that file: no split index, whose shared part git writes into, and reads from,
    the lane's git directory. A `common` directory steward made, linked to its own, stands in for that one.
    With `grows`, bounded by its growth, not by `GIT_WAIT` (`git`)."""
    worktree, gitdir = Path(launch["worktree"]), Path(launch["gitdir"])
    if cause := followed(launch):
        raise Refusal(f"the worktree {worktree}: ", *cause)
    tree = worktree if worktree.is_dir() else gitdir  # git dies on a work tree whose parent is gone, too
    pinned = {
        "GIT_DIR": str(gitdir),
        "GIT_COMMON_DIR": str(common or own_common(source)),
        "GIT_WORK_TREE": str(tree),
    }
    if index:
        pinned |= {
            "GIT_INDEX_FILE": index,
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "core.splitIndex",
            "GIT_CONFIG_VALUE_0": "false",
        }
    out = {"errors": errors, "stdin": stdin, "ok": ok, "quiet": quiet}
    return git(*args, cwd=tree, env=pinned, remote=remote, grows=grows, **out)


def followed(launch: dict, registrations: bool = False) -> tuple[str, ...] | None:
    """Why a git of steward's, or a removal of the lane's tree by name, would follow a link out of the
    repository and the tree (#176, #183), as a refusal's parts, which name no follower, only what steward
    does (`FOUND`, `HIDDEN`, #277), or None: a link at the tree or its git directory, or at a directory above
    either, looked for from / down, one component at a time, so none is read through, or the tree's recorded
    path leading elsewhere than at its start, through a link of the owner's there then; or a link inside its
    git directory, which a sandboxed lane writes (`git_dirs`), as git's checkout and the Orca removal's detach
    append their reflog line to `logs/HEAD` through one, or a directory there steward cannot list but git can
    search, or one steward cannot read to its end, which may hide one that git, opening it by name, would
    follow, or one the walk could not climb back out of, as it changed while steward read it (`Unclimbed`),
    which leaves the rest unread; steward's own limit stopping it (open files, memory) is named as that, never
    as the lane's, and so is a git directory past the walk's bounds (`GIT_DIR_ENTRIES`, `DEEPEST`), by the
    bound alone. A git directory that is gone, or is no directory, holds none. Only what a lane could change
    since its start is checked: its real paths then (`resolved`), so an owner's link on their way, at the
    root, `local/`, `src/<repo>` or its git directory, is trusted. And what leads the git in `src/<repo>`,
    against steward's own common directory, through a link (#187): `src/<repo>` leading elsewhere than at the
    start, through an owner's link there then, or a link a lane made below it or in `local/git`, or in every
    tree's registration, for a removal that reads them all (`planted`). Never raises, as `planted`. Each path
    a lane's names chose goes behind a marker of its own (`Marked`, #318)."""
    try:
        paths = resolved(launch)
        if link := linked(paths):
            return (f"{link} is a link{FOUND}",)
        now = os.path.realpath(launch["worktree"])  # where a lane's link leads
        if not events.same(now, paths[0]):
            astray = f"{launch['worktree']} leads elsewhere than to {paths[0]}, as at its start"
            return Marked((astray,)).marked("It leads to", Written(now))
        source = Path(launch["worktree"]).parents[2] / "src" / launch["repo"] if launch.get("repo") else None
        recorded = launch.get("source")  # real then: a link on its way now, as a lane's swap, leads elsewhere
        if source and recorded and (linked([Path(recorded)]) or not events.same(source, recorded)):
            astray = f"{source} leads elsewhere than to {recorded}, as at its start"
            return Marked((astray,)).marked("It leads to", Written(os.path.realpath(source)))
        if source and (cause := planted(source, registrations=registrations)):
            return cause
        return walked(launch["gitdir"]) if launch.get("gitdir") else None
    except Exception as error:  # as `planted`'s
        told = "steward cannot tell whether the tree leads through a link, so it touches nothing through one"
        return Marked((told,)).marked("The error", Written(f"{type(error).__name__}: {error}"))


def linked(paths: Sequence[Path | str]) -> str | None:
    """The first link at one of `paths` or at a directory above one, looked for from / down, one component at
    a time, so none is read through, or None."""
    downs = [downto(str(path)) for path in paths]
    above = dict.fromkeys(up for down in downs for up in down[:-1])
    return next(filter(os.path.islink, [*above, *(up for down in downs for up in down[-1:])]), None)


def downto(path: str) -> list[str]:
    """Each directory on the way to `path`, from the one below / down, then `path` itself."""
    return [up for up in itertools.accumulate(path.split("/"), "{}/{}".format) if up]


def walked(
    gitdir: str, most: int = GIT_DIR_ENTRIES, under: str = "", restored: str | None = None
) -> tuple[str, ...] | None:
    """Why a git would follow a link inside the git directory `gitdir`, which a sandboxed lane writes
    (`git_dirs`): a lane's tree's registration (`followed`), or the shared one's refs, reftable or objects
    (`planted`), read to at most `most` entries, past which `under` says what brings it back under; as a
    refusal's parts, each that a permission bit caused as `Denied`, naming `restored` (`gitdir` when not
    given) as what holds it, which steward's words name, and each path a lane's names chose behind a marker
    of its own (`Marked`, #318), or None. A git directory that is gone, or is no directory, holds none.
    Never raises."""
    hiding, gone, held = None, (FileNotFoundError, NotADirectoryError), restored or gitdir

    def found(*cause: str, marker: str = "The directory", path: str = "") -> Marked:
        """`cause`, after `held`, then `path` behind `marker`."""
        return Marked((held, *cause)).marked(marker, *((Written(path),) if path else ()))

    def denied(path: str, why: str, error: OSError) -> Marked:
        """The refusal of the directory `path` that cannot be read, `why`: `Denied`, with the owner's bits
        back on `held`, when a permission bit caused it; else for the caller to say what clears it."""
        if restorable(error):
            return Denied((held, f" or a directory in it {why}"), held, "The directory", path)
        return found(f" or a directory in it {why}", path=path)

    for at, _, entries, error, lookup in directories(gitdir, most, DEEPEST):
        if isinstance(error, Bounded):  # steward's own text; `gitdir` behind a marker when not `held`
            what = f" holds {error}, past which steward reads no further"
            fix = DEEP_FIX if isinstance(error, Deep) else under
            return found(what, HIDDEN, fix, path=gitdir if restored else "")
        if link := next((entry for entry in entries if entry.is_symlink()), None):
            return found(f" holds a link{FOUND}", marker="The link", path=os.path.join(at(), link.name))
        if error and error.errno in OWN_LIMITS:
            return found(f" holds a directory steward could not read ({error.strerror}){HIDDEN}", path=at())
        if isinstance(error, Unclimbed):
            return found(" holds a directory that changed as steward read it", HIDDEN, path=error.filename)
        if lookup:  # not one that is gone, or is no directory, nor one git cannot search: none hides a link
            name, parent = lookup  # searched in the one above it: a cost that never grows with the depth
            if hiding is None and not isinstance(error, gone):
                searchable = os.access(name, os.X_OK, dir_fd=parent, follow_symlinks=False)
                hiding = (at(), error) if searchable else None
        elif error:  # listed in part, or an entry that cannot be read
            return denied(at(), f"cannot be read ({error.strerror}){HIDDEN}", error)
    if hiding:
        path, error = hiding
        return denied(path, f"cannot be listed ({error.strerror}){HIDDEN}", error)
    return None


def unreadable(top: str, most: int | None, but: str = "") -> Denied | None:
    """What git reads in the directory `top` and the owner cannot, as a refusal's parts (`Denied`, with the
    owner's bits back on `top`), or None: `top` is one a lane writes and every git of steward's reads, a
    lane's tree or git directory (`submodules.checked_out`) or the shared store's refs, reftable or objects
    (`unreadable_store`), so a lane may take its bits off; a directory there, `top` too, not readable and
    searchable by them, or a file not readable, the first found; never the directory `but`, nor what lies in
    a directory that cannot be searched, which is named instead, so the walk (`directories`, within `most`
    entries, unbounded when None) joins at most two paths, that and `but`. Run once `walked` found no link
    there, and through none; what is gone holds nothing to read, and so does what a git removes or renames
    as the walk reads it (`denied`). Never raises."""

    def denied(name: str, dir_fd: int | None, bits: int) -> bool:
        """Whether the owner lacks the permission `bits` (`os.R_OK`, `os.X_OK`) on `name` in `dir_fd`, never
        through a link. `os.access` says no of an entry that is gone too, so the entry's mode, read in one
        call, decides, or an error reading it that the owner's bits clear (`restorable`): an entry a live
        lane's git removes or renames meanwhile (a `.lock`, a `tmp_obj_`) is gone, never unreadable, and one
        it makes in its place has the owner's bits, as git's always do; any other error is git's to say."""
        if os.access(name, bits, dir_fd=dir_fd, follow_symlinks=False):
            return False
        try:
            mode = os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mode
        except OSError as error:  # gone, or no directory any more, holds nothing to read
            return restorable(error)
        return mode >> 6 & bits != bits  # the owner's bits

    for at, fd, entries, error, lookup in directories(top, most, DEEPEST):
        if lookup:  # not opened: looked up by its name in the one above it, once that can be searched
            name, parent = lookup
            closed = (
                not isinstance(error, (FileNotFoundError, NotADirectoryError))
                and (parent is None or os.access(".", os.X_OK, dir_fd=parent))
                and denied(name, parent, os.R_OK | os.X_OK)
            )
        elif fd is None:
            continue
        # through its descriptor, so one removed meanwhile is still checked by its own bits, never as gone
        elif not (closed := not os.access(".", os.R_OK | os.X_OK, dir_fd=fd)):
            for entry in entries:
                if not entry.is_dir(follow_symlinks=False) and denied(entry.name, fd, os.R_OK):
                    path = os.path.join(at(), entry.name)
                    return Denied((top, " holds a file that is not readable by you"), top, "The file", path)
        if closed and (path := at()) != but:
            cause = (top, " or a directory in it is not readable and searchable by you")
            return Denied(cause, top, "The directory", path)
    return None


def unreadable_store(source: Path, names: tuple[str, ...] = STORE) -> Denied | None:
    """What of the shared store's directories `names` of the source checkout `source` git reads and the
    owner cannot (`unreadable`), with the owner's bits back on that directory as its step (`Denied`), or
    None. Run by a retire and a resume, once the lane's agent is stopped and before the first git that reads
    the store, the last moment the lane can change it; by a resume before its first git too, ahead of the
    stop, once `planted` found no link there (#104); and by a start only once one of its gits failed, with
    the reflogs too (`STARTED`, #313): a lane may take its bits off what it writes there (`git_dirs`), which
    every git of steward's then fails on. A live lane's git writes there as it runs, and what it removes or
    renames meanwhile is gone, never unreadable, while what it makes has the owner's bits, so only a lane's
    chmod refuses. Never raises."""
    try:
        common = _common(source)
    # No repository steward can find, or a `.git` Python raises on (a NUL, a chain of links Python 3.11's
    # `realpath` recurses through): its git, or `planted`, says so.
    except (OSError, ValueError, RecursionError):
        return None
    for name in names:
        if cause := unreadable(Written(os.path.join(common, name)), STORE_ENTRIES):
            return cause
    return None


class Bounded(OSError):
    """The walk's bound crossed (`directories`), as what lies past it, which stops the walk."""


class Deep(Bounded):
    """The walk's bound on depth crossed (`directories`), which no path git makes reaches (`DEEPEST`)."""


class Unclimbed(OSError):
    """The walk's own ESTALE (`directories`), naming the directory it could not climb back out of, so no
    filesystem's ESTALE, which names what the call was given (a bare name, a descriptor), passes for it."""


KINDS = {stat.S_IFDIR: "a directory", stat.S_IFREG: "a file", stat.S_IFLNK: "a link"}


def probe(kind: Callable[[int], bool], path: Path, *, follow: bool = True) -> bool:
    """Whether `path`, past a link only when it may `follow` one, is there and of `kind` (`stat.S_ISDIR`,
    `stat.S_ISREG`). One steward cannot look at refuses (`unlooked`), never read as absent."""
    try:
        return kind(os.stat(path, follow_symlinks=follow).st_mode)
    except OSError as error:
        unlooked(error)
        return False


def unlooked(error: OSError, refusal: Callable[[str], Exception] = Refused) -> None:
    """Refuses a look that failed (`error`), as `refusal`, naming its path and cause, unless nothing is
    there: every probe of steward's (`probe`, handoff's `_listed` and walk of `_carried`, the scan of
    ~/Projects, Syncthing's `config.xml`) decides from a definite answer (DESIGN §6.6). Its step makes the
    path readable only where the owner's bits clear the error (`restorable`); any other, a file where a
    directory is looked through (ENOTDIR), a loop of links (ELOOP), macOS privacy's EPERM, is to clear."""
    if not isinstance(error, FileNotFoundError):
        step = "make it readable by you" if restorable(error) else "clear that"
        cause = f"steward cannot look at {error.filename} ({error.strerror}), so it cannot tell what is there"
        raise refusal(f"{cause}; {step}")


def other(path: Path, kind: int) -> Refused | None:
    """The refusal of what is at `path` where steward writes a `kind` (`KINDS`) and a look (lstat) shows
    something else, which steward writes nothing over: moving it away loses nothing. None when the look shows
    nothing there or that kind; one steward cannot make refuses (`unlooked`)."""
    try:
        found = stat.S_IFMT(os.lstat(path).st_mode)
    except OSError as error:
        unlooked(error)
        return None
    if found == kind:
        return None
    there = KINDS.get(found, "a FIFO, a socket or a device")
    return Refused(f"{path} is {there}, not {KINDS[kind]}, so steward writes nothing over it; move it away")


def walk(
    top: str | Path, onerror: Callable[[OSError], object] | None = None
) -> Iterator[tuple[str, list[str], list[str]]]:
    """`os.walk(top, onerror=onerror)`, top down, entering no link, but by a stack, as `os.walk` recurses per
    level on Python 3.11 (`directories`): so a chain of directories as deep as any is walked whole, and its
    caller prunes what it enters by the list of directories it is given, as with `os.walk`."""
    stack = [os.fspath(top)]
    while stack:
        at = stack.pop()
        try:
            with os.scandir(at) as listing:
                entries = list(listing)
        except OSError as error:
            if onerror is not None:
                onerror(error)
            continue
        names, files, entered = [], [], set()
        for entry in entries:
            try:
                is_dir, link = entry.is_dir(), entry.is_symlink()
            except OSError:  # as `os.walk`: one that cannot be looked at is no directory
                is_dir, link = False, False
            (names if is_dir else files).append(entry.name)
            if is_dir and not link:
                entered.add(entry.name)
        yield at, names, files
        stack.extend(os.path.join(at, name) for name in reversed(names) if name in entered)


def disk_use(top: Path) -> str:
    """What the directory `top` and all in it take on disk, readably (`3.1 GiB`), entering no link (`walk`):
    what a retire keeps of a lane's folder and doctor finds left (#687). What cannot be read counts as 0."""
    total = 0
    for at, names, files in walk(top):
        for name in (*names, *files):
            with contextlib.suppress(OSError):
                total += os.lstat(os.path.join(at, name)).st_blocks * 512
    power = min(len(SIZE_UNITS) - 1, (total.bit_length() - 1) // 10) if total else 0
    return f"{total} bytes" if power == 0 else f"{total / 1024**power:.1f} {SIZE_UNITS[power]}"


def directories(
    top: str,
    most: int | None = None,
    deepest: int | None = None,
    dir_fd: int | None = None,
    *,
    restore: bool = False,
) -> Iterator[
    tuple[
        Callable[[], str], int | None, list[os.DirEntry[str]], OSError | None, tuple[str, int | None] | None
    ]
]:
    """Each directory at and below `top`, never through a link, bottom up, so each comes after all below it:
    what gives its path, until the next is asked for, at a cost that grows with its length, so a caller asks
    only for those it names; a descriptor open on it until then, or None when it cannot be opened; its
    entries, each one's type read already, so asking it again never raises; why it could not be opened, or
    read to its end (listed in part, or an entry that cannot be read); and, when it could not be opened, its
    name and a descriptor on the directory it is in, open until the next is asked for (for `top`, `dir_fd`,
    which `top` is relative to when given, else None, as its name is its path), so it can be looked up again
    without its path (#197), else None. A stack, not
    recursion, as `os.walk`, `os.fwalk` and `shutil.rmtree` recurse per level on Python 3.11, past its
    recursion limit in a chain of directories as deep as a lane may make one (#183, #196); a name per level,
    not its path, so memory grows with the depth, not its square; and two descriptors held at a time (four
    while the next opens and is listed), not one per level, which the open-file limit cuts off (a soft limit
    of 1024 is common). Each directory is opened in the one above it, which stays open until one below opens
    in turn, so climbing out of one steward can list but not search (mode 644), which has none below it to
    open, needs no lookup in it; above that, a directory is opened again through the `..` of the one it came
    up from, only while it is still the directory it came from, which a lane may move meanwhile; else what is
    left above comes with no descriptor, its entries as they were read, the rest of it unwalked, and why:
    steward's limit, or that the one it came from changed while it was read (`Unclimbed`, naming it). Never
    raises. Past its bounds when given, more than `most` entries in all or a path longer than `deepest` below
    `top`, it reads no further: what is left comes with its descriptor and its entries as they were read, the
    first of it (where the bound was crossed) its error `Bounded`, the rest of it unwalked. With `restore`,
    each directory gets the owner's bits back before it is read: one it opens, through its descriptor; one
    the owner cannot open, by its name in the one above, once a look that follows no link finds a directory
    there (a link a lane swaps in between the two gets the owner's bits added to what it leads to)."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    read, bounded = 0, None

    def opened(name: str, dir_fd: int | None, length: int) -> tuple[int | None, list]:
        """A descriptor on `name` in `dir_fd`, and its frame: its name, what it is (its device and inode, all
        `up` compares), its entries, why they stop short or it cannot be opened, the directories among them,
        to go down into, and its path's length below `top`."""
        nonlocal read, bounded
        entries: list[os.DirEntry[str]] = []
        itself, error = None, None
        try:
            try:
                fd = os.open(name, flags, dir_fd=dir_fd)
            except PermissionError:
                if not restore or not stat.S_ISDIR(
                    mode := os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mode
                ):
                    raise
                os.chmod(name, stat.S_IMODE(mode) | stat.S_IRWXU, dir_fd=dir_fd)
                fd = os.open(name, flags, dir_fd=dir_fd)
        except OSError as failed:
            return None, [name, itself, entries, failed, iter(()), length]
        try:
            itself = (st := os.fstat(fd)).st_dev, st.st_ino
            if restore and st.st_mode & stat.S_IRWXU != stat.S_IRWXU:
                os.fchmod(fd, stat.S_IMODE(st.st_mode) | stat.S_IRWXU)
            with os.scandir(fd) as listing:
                for entry in listing:
                    read += 1
                    if most is not None and read > most:
                        bounded = Bounded(f"more than {most:,} entries")
                        raise bounded
                    entry.is_dir(follow_symlinks=False)
                    entries.append(entry)
        except OSError as failed:
            error = failed
        return fd, [
            name,
            itself,
            entries,
            error,
            iter([e.name for e in entries if e.is_dir(follow_symlinks=False)]),
            length,
        ]

    def path() -> str:
        """The path of the directory atop the stack."""
        return os.path.join(top, *(frame[0] for frame in stack[1:]))

    def up(fd: int, frame: list) -> int | None:
        """A descriptor on the directory above the one atop the stack, open on `fd`, through its `..`, while
        that is `frame`'s; else None, and `frame` and those above it say why."""
        lost: OSError | None = None
        try:
            above = os.open("..", flags, dir_fd=fd)
        except OSError as failed:
            lost = failed if failed.errno in OWN_LIMITS else None
        else:
            with contextlib.suppress(OSError):
                if ((st := os.fstat(above)).st_dev, st.st_ino) == frame[1]:
                    return above
            os.close(above)
        lost = lost or Unclimbed(errno.ESTALE, "changed while it was read", path())
        for each in stack:
            each[3] = each[3] or lost
        return None

    fd, frame = opened(top, dir_fd, 0)
    stack, above = [frame], None  # `above`: one on the directory above `fd`'s, until one below `fd`'s opens
    if fd is None:
        yield path, None, frame[2], frame[3], (top, dir_fd)
        return
    try:
        while stack:
            _, _, entries, error, below, length = stack[-1]
            if fd is not None and not bounded and (name := next(below, None)) is not None:
                if deepest is not None and length + 1 + len(name) > deepest:
                    stack[-1][3] = bounded = Deep(f"a path more than {deepest:,} characters below it")
                    continue
                child, frame = opened(name, fd, length + 1 + len(name))
                stack.append(frame)
                if child is None:
                    yield path, None, frame[2], frame[3], (name, fd)
                    stack.pop()
                    continue
                if above is not None:  # `fd`'s is searchable, as `child` opened in it: its `..` leads up
                    os.close(above)
                above, fd = fd, child
                continue
            yield path, fd, entries, error, None
            if fd is not None:
                done, fd, above = fd, above, None
                if fd is None and len(stack) > 1:
                    fd = up(done, stack[-2])
                os.close(done)
            stack.pop()
    finally:  # a caller that stopped early
        for each in (fd, above):
            if each is not None:
                os.close(each)


def removal(paths: Iterable[object]) -> str:
    """The words, never a command, that remove `paths` and all they hold, whichever of them is still there:
    once no directory above them is a link, the check `followed` makes, their own directories made readable,
    writable and searchable, which a deletion alone cannot always remove, and a link among them, a path itself
    too, deleted alone. No command: every one that deletes follows a link on the path it is given. The paths
    are the launch record's real ones (`resolved`), never a lane's, or words that point at one a lane named,
    which goes behind a marker (`Marked`). A retire's refusal to remove a tree and doctor's step for a lane's
    leftover folder both say this, so the owner meets one wording (#687)."""
    return (
        f"check that no directory above {', '.join(map(str, paths))}, from / down, is a link, then make the "
        "directories in each readable, writable and searchable by you (u+rwx) and delete it with all it "
        "holds, a link alone, never what it points to"
    )


def resolved(launch: dict) -> list[Path]:
    """The lane's tree and its git directory, whichever is on record, as real paths when its start made
    them, before any agent ran there: the tree's `resolved` and its `gitdir`, which git records real. An older
    steward's record has only the tree's `worktree`: its `local/` is taken as it resolves now, an owner's link
    there or above it trusted, and `local/worktrees` and the tree itself are still checked."""
    worktree = Path(launch["worktree"])
    tree = Path(launch.get("resolved") or Path(events.real(worktree.parents[1]), *worktree.parts[-2:]))
    return [tree, *([Path(launch["gitdir"])] if launch.get("gitdir") else [])]


def agent_tmp(launch: Mapping, environ: Mapping[str, str]) -> list[Path]:
    """The lane's agent's temporary directories, which a retire deletes: those its launch record names
    (`tmp`); else Claude Code's own for the tree, by 2.1.316's rule (DESIGN §2, `lane retire`), relative to
    the tree, under each temp root its environment may name, none for Codex, which keeps none, each by its
    backend's rule. A plain lane's agent has the environment its spawn gives it (`plain.spawn`), as
    `environ` holds it, so its root is the one Claude Code takes. An Orca lane's has the Orca app's, as
    `worker-start` passes none, which `environ` holds but for what Claude Code's sandbox changed
    (`SANDBOX_RUNTIME`): on macOS, the per-user directory launchd gives every app as `TMPDIR`, by `confstr`,
    which no `TMPDIR` changes; on Linux, under the sandbox, whose `TMPDIR` is its own, each root the agent's
    may be."""
    if launch.get("tmp") is not None:
        return [Path(tmp) for tmp in launch["tmp"]]
    if launch.get("agent") != "claude" or not launch.get("worktree"):
        return []
    names, own = [environ.get(name) for name in TMP_NAMES], launch.get("backend") == "plain"
    if not (names[0] or own) and sys.platform == "darwin":
        roots = [os.confstr(65537)]  # _CS_DARWIN_USER_TEMP_DIR, <unistd.h>
    elif not (names[0] or own) and environ.get("SANDBOX_RUNTIME"):
        roots = [*filter(None, names[2:]), "/tmp"]
    else:
        roots = [next(filter(None, names), "/tmp")]
    tree = str(resolved(launch)[0])
    units = memoryview(os.fsencode(tree).decode("utf-8", "replace").encode("utf-16-le")).cast("H")
    slug = "".join(chr(unit) if chr(unit).isascii() and chr(unit).isalnum() else "-" for unit in units)
    if len(slug) > 200:
        code = 0
        for unit in units:
            code = (code * 31 + unit) % 2**32  # JavaScript's `(h << 5) - h + unit | 0`, as unsigned
        code = abs(code - 2**32 if code >= 2**31 else code)
        digits = ""
        while code or not digits:
            code, digit = divmod(code, 36)
            digits = "0123456789abcdefghijklmnopqrstuvwxyz"[digit] + digits
        slug = f"{slug[:200]}-{digits}"
    tops = {os.path.realpath(os.path.join(tree, root, f"claude-{os.getuid()}")): None for root in roots}
    return [Path(top, slug) for top in tops]


def scratchpads(tmp: Path, environ: Mapping[str, str], *, restore: bool = False) -> list[Path]:
    """The directories `s/<12 digits>` Claude Code 2.1.346 keeps beside `tmp`, its own for a lane's tree
    (`agent_tmp`), for the sessions that ran there: a scratchpad each, named by the session's id alone
    (DESIGN §2, `lane retire`). Those sessions are the ones the tree's slug names, in `tmp` and in Claude's
    transcripts, which outlive it. A scratchpad is the lane's only on proof: one whose session another slug
    names too, in either place, may be someone else's and is left out, and while steward cannot tell, it
    raises Refusal, saying why: a look failed, once `restore`, a retire's, gave the owner's bits back on `tmp`
    alone, never through a link; or, only for a scratchpad whose session steward found, by `tmp` or by a
    transcript in `projects/<slug>/`, there is no `projects/` (so only `tmp` can have named it), or one folder
    holds every tree's transcripts. One that only a transcript names is not found, and not reported,
    from a config directory that lacks that transcript, or from that one folder. A config directory that is
    not the agent's but has a `projects/` can let another session's through, when `tmp` names that session and
    no other slug steward finds does. None for a directory in the root, a plain lane's own or a Codex home,
    which holds all of its agent's."""
    from steward import environment  # here, as environment imports this module

    top, slug = tmp.parent, tmp.name
    if top.name != f"claude-{os.getuid()}":
        return []

    def untold(why: str, step: str, marker: str, path: Path) -> Refusal:
        said = f"steward could not tell which scratchpads are its sessions' ({why}), so it deletes nothing "
        cause = Marked((said, f"there; {step}, then retire the lane"))
        return Refusal(*cause.marked(marker, Written(str(path))))

    def look(how: Callable, path: Path, *missing: object):
        """`how(path)`, or `missing` where nothing is there; without one, that is a failed look too."""
        try:
            return how(path)
        except OSError as error:
            if missing and isinstance(error, (FileNotFoundError, NotADirectoryError)):
                return missing[0]
            step = "make what it could not look up readable, or set the CLAUDE_CONFIG_DIR its agent had"
            raise untold(str(error.strerror), step, "It could not look up", path) from None

    mode = getattr(look(os.lstat, tmp, None), "st_mode", 0)
    if restore and stat.S_ISDIR(mode) and mode & stat.S_IRWXU != stat.S_IRWXU and not linked([tmp]):
        look(lambda path: os.chmod(path, stat.S_IMODE(mode) | stat.S_IRWXU), tmp)
    projects, found = environment.claude_dir(environ) / "projects", []
    named = {
        name.removesuffix(".jsonl") for at in (tmp, projects / slug) for name in look(os.listdir, at, [])
    }
    for session in sorted(filter(CLAUDE_SESSION.fullmatch, named)):
        number = int.from_bytes(hashlib.sha256(session.encode()).digest()[:8], "big")
        if look(os.lstat, scratchpad := top / "s" / f"{number % 10**12:012}", None) is None:
            continue
        if environ.get("CLAUDE_CONFIG_DIR") and environ.get("CLAUDE_CODE_PROJECT_DIR_NAME"):
            why = "CLAUDE_CODE_PROJECT_DIR_NAME has Claude keep every tree's transcripts in one folder"
            raise untold(why, "delete the scratchpad if it is the lane's", "The scratchpad", scratchpad)
        others = [at / name for at in (projects, top) for name in look(os.listdir, at) if name != slug]
        names = (session, f"{session}.jsonl")
        if all(look(os.lstat, at / name, None) is None for at in others for name in names):
            found.append(scratchpad)
    return found


def unpushed(record: dict, tips: Mapping[str, str] | None = None) -> list[str]:
    """The revisions of a lane's work, for `lane_git`, less what the caller counts as a remote's: its HEAD's
    commits that are not on its branch once a lane resumed it (`resumed_by`) and holds it now, which steward
    never deletes, nor, while no agent was launched (`launched`), in what its start checked out
    (`checked_out`), as a resume's stopped lane's tip, so only commits made there since count. Each is one
    revision, so they read the same on argv and on `--stdin`. Given `tips`, each ref's tip by its name, the
    branch is its tip there, never its name, so it holds nothing where `tips` has none."""
    held = []
    if record.get("resumed_by"):
        branch = f"refs/heads/{record['branch']}"
        held.append(branch if tips is None else tips.get(branch, ""))
    if not record.get("launched", True) and record.get("checked_out"):  # an older steward's record has none
        held.append(record["checked_out"])
    return ["HEAD", *(f"^{revision}" for revision in held if revision)]


def snippets(config: Config, kind: str) -> list[tuple[str, str]]:
    """The rule snippets for a lane kind, in `project.toml` order; a missing one refuses the start."""
    found = []
    for name in config.rules[kind]:
        path = config.root / "rules" / f"{name}.md"
        try:
            found.append((name, events.contents(path, whose="owner").decode()))
        except (OSError, UnicodeDecodeError) as error:
            raise Refusal(f"the {kind} rule snippet {name} cannot be read: {path}: ", *parts(error)) from None
    return found


def contract(kind: str) -> str:
    """The lane contract (DESIGN §1): the steward-lane skill, and for a gate the steward-gate skill too."""
    names = ("steward-lane", "steward-gate") if kind == "gate" else ("steward-lane",)
    return "\n\n".join(
        (CHECKOUT / "skills" / name / "SKILL.md").read_text(encoding="utf-8") for name in names
    )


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
    sandboxed: bool,
) -> str:
    """The project preamble: who and where the lane is, and the setup it runs first, as written, in a fence
    longer than any run of backticks it holds, and, in Codex's sandbox (`sandboxed`), what that setup may
    write (`plain.launch_args`) and how the lane clears the git state its sandbox keeps git from deleting."""
    if target.mode == "detached":
        checkout = f"{target.sha} (detached: the exact head under review)"
    elif target.mode == "pr-branch":
        checkout = f"branch {target.branch} at {target.sha}" + ("; `git push` updates the PR" if pr else "")
        checkout += f", from origin/{target.base}" if target.base else ""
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
    if sandboxed:  # the stale state the git root's lock leaves (#167), which the lane's own git dir holds
        lines.append(
            "- Git: your sandbox cannot delete a ref in a files-format repository, because git takes that "
            "lock in the git directory's root, which stays read-only. So a rebase, cherry-pick, revert or "
            "merge leaves its state behind, `git status` reports it still in progress and the next commit "
            "can take a picked commit's author: after each one ends, finished or aborted, run "
            '`(cd "$(git rev-parse --git-dir)" && '
            "rm -f CHERRY_PICK_HEAD REBASE_HEAD REVERT_HEAD AUTO_MERGE)`. Avoid `branch -D`, `branch -m`, "
            "`fetch --prune` and a `stash pop` or `stash drop` of the last entry, which fail or leave their "
            "ref behind"
        )
    # The lane's to run, never steward's, so a build file a lane wrote runs only with what the lane has.
    if repo.setup:
        fence = "`" * max([3, *(len(run) + 1 for run in re.findall("`+", repo.setup))])
        lines.append(
            "- Setup: first, in the worktree, run the script between the fences exactly as written, as "
            "`sh -c` runs it; when it fails, report that as `lane done --outcome failed`, with its exit code "
            "and output"
        )
        if sandboxed:
            lines.append(
                "  Your sandbox lets it write the worktree and, of the repository's git directory, its "
                "objects, refs, reflogs, LFS store and your own git directory, never the repository's config "
                "nor anything under HOME: a store or cache it needs goes to a path in the worktree the repo "
                "ignores"
            )
        lines += [fence, repo.setup, fence]
    return "\n".join(lines)


def compose(*parts: str) -> str:
    """The one brief order (DESIGN §1, §2): preamble, contract, brief, then each rule snippet verbatim."""
    return "\n\n".join(parts)
