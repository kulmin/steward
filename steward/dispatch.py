"""Dispatch: the `DispatchBackend` interface and what every backend shares (DESIGN §2): where a lane's tree
goes (`worktrees_dir`, `new_tree`) and its real paths on record (`resolved`), what it checks out (`Target`),
and what its agent runs with (`lane_env`).

Both backends share the order: the lane id first, then the checkout (a gate's or an audit's PR head, a fix
round's PR branch, or a new branch at the fetched base: `gitfetch.resolve_target`, `lanetree.add_worktree`),
and only then the agent, whose first step is the repo's `setup` (`lanebrief.preamble`). Every refusal after
the lane id exists is an event of the lane."""

from __future__ import annotations

import abc
import os
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import NamedTuple

from steward import safefiles, samefile
from steward.lanes import Lane
from steward.project import working_dir

# Environment the agent never inherits: Orca's (so a lane never acts as the Orca terminal it was
# started from) and the agent markers `doctor` reads (so the lane detects its own agent, not the
# coordinator's).
SCRUBBED_PREFIXES = ("ORCA_",)
SCRUBBED_NAMES = ("CLAUDECODE", "CODEX_THREAD_ID", "CODEX_SESSION_ID")
# Nor tmux's names for the pane its supervisor runs in, which lead to a server that runs any command outside a
# lane's sandbox (#449). Not markers: the owner's own terminal may be a tmux pane (`secretowner.owned`).
TMUX_NAMES = ("TMUX", "TMUX_PANE")
# Nor the effort of the session it was started from, which Claude Code takes over `--effort` (#890). No marker
# either: the owner's own shell may set it.
EFFORT_NAMES = ("CLAUDE_CODE_EFFORT_LEVEL",)
# And no git they run starts git's detached `git maintenance run --auto` (after a commit, fetch or merge),
# which could still be writing into the lane's .git when `lane retire` deletes it. As a `git -c` would, it
# goes last in GIT_CONFIG_PARAMETERS, which outranks every config file, GIT_CONFIG_COUNT and an earlier
# entry, and which reaches every git that git runs.
NO_MAINTENANCE = "'maintenance.auto'='false'"
# The names an agent's temporary root comes from, first to last: Claude Code's own, then Node's `os.tmpdir()`
# (`agenttmp.agent_tmp`), which a plain lane's agent gets as its record pins them (`plainspawn.spawn`, #427).
TMP_NAMES = ("CLAUDE_CODE_TMPDIR", "TMPDIR", "TMP", "TEMP")
# The owner's Codex home (`owner_codex_home`), which steward hands every Codex it runs on a home of its own
# (`codexhome.codex_env`), whose `$CODEX_HOME` is then steward's: the steward commands that Codex runs find
# the owner's here, and the plain lanes they start run on it (`lane_env`).
OWNER_CODEX_HOME = "STEWARD_OWNER_CODEX_HOME"
CHECKOUT = Path(__file__).resolve().parent.parent


class Work(NamedTuple):
    """The last a lane's agent shows of its work (`DispatchBackend.work`)."""

    at: float  # the epoch second of its last step, or since when it waits
    waits: str | None = None  # the background run of its own it waits for, which wakes it


def written(paths: Iterable[Path]) -> Work | None:
    """The last write to any of an agent's own files, as its last step; None for no file."""
    times = [path.stat().st_mtime for path in paths]
    return Work(max(times)) if times else None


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
        still there, and why, as a refusal's parts (`lanetree.left`); empty once it is gone."""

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
    def send(self, lane: str, text: str, given: str | None = None) -> str:
        """Steer a lane; returns the message id. `given`: the id its home sends it under, once (`plain`): a
        lane another machine started here, which no other backend runs."""

    @abc.abstractmethod
    def reply(self, lane: str, ask: str, text: str, given: str | None = None) -> str:
        """Answer a lane's ask; returns the reply id. `given` as `send`'s."""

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
    def work(self, lane: str) -> Work | None:
        """What the lane's agent last did, by its own files or Orca; None where the backend cannot tell."""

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
        if not name.startswith(SCRUBBED_PREFIXES) and name not in SCRUBBED_NAMES + TMUX_NAMES + EFFORT_NAMES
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
    return safefiles.local_dir(root) / "worktrees"


def new_tree(root: Path, lane: str) -> Path:
    """Where a backend's `prepare` makes the lane's worktree, in `worktrees_dir`, made with no link on the way
    (`safefiles.beneath`), so none a lane put there before leads the record's real path or git's checkout
    elsewhere (#227). Both go by path after the walk (DESIGN §2)."""
    os.close(safefiles.beneath(safefiles.local_dir(root), worktrees_dir(root), make=True))
    return worktrees_dir(root) / lane


class Target(NamedTuple):
    """What a lane's worktree checks out: `sha`, on `branch` unless detached (`config.PR_READERS`)."""

    sha: str
    branch: str | None
    base: str | None  # the remote branch a new branch starts from
    mode: str  # "detached" (PR_READERS), "pr-branch" (a fix round, or a parked lane's branch) or "new-branch"
    url: str  # origin's (`gitfetch.origin_url`), whence the checkout fetches what a partial clone lacks
    local: str | None = None  # the existing branch's tip as checked, which the fast-forward must still find
    saved: str | None = None  # the commit of saved work (`keep.taken`), laid over the HEAD it was saved on


class Adopted(NamedTuple):
    """What a resume takes over of a stopped lane (`laneretire.hand_over`), by its launch record."""

    launch: dict
    tip: str  # its branch's
    saved: str | None = None  # `Target.saved`, once the lane's worktree is gone
    told: str = ""  # what the brief says of that


def resolved(launch: dict) -> list[Path]:
    """The lane's tree and its git directory, whichever is on record, as real paths when its start made
    them, before any agent ran there: the tree's `resolved` and its `gitdir`, which git records real. An older
    steward's record has only the tree's `worktree`: its `local/` is taken as it resolves now, an owner's link
    there or above it trusted, and `local/worktrees` and the tree itself are still checked."""
    worktree = Path(launch["worktree"])
    tree = Path(launch.get("resolved") or Path(samefile.real(worktree.parents[1]), *worktree.parts[-2:]))
    return [tree, *([Path(launch["gitdir"])] if launch.get("gitdir") else [])]
