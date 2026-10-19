"""What environment steward runs in (DESIGN §2): the agent, the role and the dispatch backend."""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path

from steward import lanes, orca

CODEX_VARIABLES = ("CODEX_THREAD_ID", "CODEX_SESSION_ID")


def agent(environ: Mapping[str, str]) -> str:
    """`claude`, `codex` or `none`: the agent this process runs under."""
    if environ.get("CLAUDECODE"):
        return "claude"
    if any(environ.get(name) for name in CODEX_VARIABLES):
        return "codex"
    return "none"


def role(environ: Mapping[str, str], cwd: Path, root: Path | None) -> tuple[str, str | None, str]:
    """`lane`, `coordinator` or `unknown`, the lane when it is `lane`, and why: who the caller is, for the
    write gate, `doctor`, a lane's own commands and the actor of `note`, which take it from here alone. The
    lane is `$STEWARD_LANE`, else the one whose recorded worktree holds the cwd (`lanes.at`); every lane's
    worktree is under the root's `local/`, so that lookup comes first, and the rest of `local/` is never the
    coordinator's: an Orca lane, which has no `$STEWARD_LANE`, may cd up out of its worktree. Inherited
    `ORCA_*` variables alone never make a lane. The cwd is physical (getcwd), and `local/` and the worktrees
    compare as real paths, so a symlinked `local/` never moves a cwd out of its lane or `local/`."""
    if environ.get("STEWARD_LANE"):
        return "lane", environ["STEWARD_LANE"], f"STEWARD_LANE={environ['STEWARD_LANE']}"
    lane = lanes.at(root, cwd, environ) if root else None
    if lane:
        return "lane", lane, f"the cwd is the worktree of {lane}"
    if root is not None and in_local(cwd, root):
        return "unknown", None, f"the cwd is under {root / 'local'}, in no live lane's worktree"
    if root is not None and cwd.is_relative_to(root):
        return "coordinator", None, "the cwd is at or below the project root"
    return "unknown", None, "not a lane, and the cwd is outside the project root"


def in_local(cwd: Path, root: Path) -> bool:
    """Whether the (physical) cwd is under the root's real `local/`: only a lane process is there. `realpath`
    never raises on a symlink loop."""
    return cwd.is_relative_to(os.path.realpath(root / "local"))


def backend(configured: str, environ: Mapping[str, str], at: Path | None) -> tuple[str, str]:
    """The backend `dispatch.backend` selects, and why. `auto` reads the terminal (an Orca terminal at `at`,
    see `orca.in_terminal`), never reachability."""
    if configured != "auto":
        return configured, f'dispatch.backend = "{configured}"'
    if orca.in_terminal(environ, at)[0]:
        return "orca", "dispatch.backend = auto, in an Orca terminal"
    return "plain", "dispatch.backend = auto, not in an Orca terminal"


def inbox_backend(configured: str, environ: Mapping[str, str], root: Path) -> tuple[str, str]:
    """The backend the inbox pull (`watch inbox`, `inbox drain`) reads, and why. While a lane this host
    started on Orca is not retired, Orca's: its messages land in the Run mailbox whatever `dispatch.backend`
    says now, and a pull that skips it leaves each one to Orca's nudge (#25). Else it keeps the choice from
    before #50, `ORCA_TERMINAL_HANDLE` and `ORCA_PANE_KEY` set, so ORCA_* inherited through a multiplexer
    still pull Orca's mailbox: which mailbox an inbox pull may read is #55's, not `backend`'s."""
    live = [
        lane
        for lane, launch in lanes.records(root, environ).items()
        if launch["backend"] == "orca" and not launch.get("retired")
    ]
    if live:
        return "orca", f"Orca lanes not retired: {', '.join(live)}"
    if configured != "auto":
        return configured, f'dispatch.backend = "{configured}"'
    if environ.get("ORCA_TERMINAL_HANDLE") and environ.get("ORCA_PANE_KEY"):
        return "orca", "dispatch.backend = auto, ORCA_TERMINAL_HANDLE and ORCA_PANE_KEY set"
    return "plain", "dispatch.backend = auto, ORCA_TERMINAL_HANDLE and ORCA_PANE_KEY not both set"
