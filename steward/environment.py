"""What environment steward runs in (DESIGN §2): the agent, the role and the dispatch backend."""

from __future__ import annotations

import contextlib
import sqlite3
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


def role(environ: Mapping[str, str], cwd: Path, root: Path | None) -> tuple[str, str, str | None]:
    """`lane`, `coordinator` or `unknown`, why, and the lane: `$STEWARD_LANE`, else the lane whose recorded
    worktree holds the cwd (an unreadable cache only hides it). Inherited `ORCA_*` variables alone never make
    a lane. `doctor`'s role line and the gate on every command that writes both read it here."""
    if environ.get("STEWARD_LANE"):
        return "lane", f"STEWARD_LANE={environ['STEWARD_LANE']}", environ["STEWARD_LANE"]
    lane = None
    if root is not None:
        with contextlib.suppress(OSError, sqlite3.Error):
            lane = lanes.at(root, cwd, environ)
    if lane:
        return "lane", f"the cwd is the worktree of {lane}", lane
    if root is not None and cwd.is_relative_to(root):
        return "coordinator", "the cwd is at or below the project root", None
    return "unknown", "not a lane, and the cwd is outside the project root", None


def backend(configured: str, environ: Mapping[str, str], at: Path | None) -> tuple[str, str]:
    """The backend `dispatch.backend` selects, and why. `auto` reads the terminal (an Orca terminal at `at`,
    see `orca.in_terminal`), never reachability."""
    if configured != "auto":
        return configured, f'dispatch.backend = "{configured}"'
    if orca.in_terminal(environ, at)[0]:
        return "orca", "dispatch.backend = auto, in an Orca terminal"
    return "plain", "dispatch.backend = auto, not in an Orca terminal"


def inbox_backend(configured: str, environ: Mapping[str, str]) -> str:
    """The backend the inbox pull (`watch inbox`, `inbox drain`) reads. It keeps the choice from before #50,
    `ORCA_TERMINAL_HANDLE` and `ORCA_PANE_KEY` set, so ORCA_* inherited through a multiplexer still pull
    Orca's mailbox: which mailbox an inbox pull may read is #55's, not `backend`'s."""
    if configured != "auto":
        return configured
    return "orca" if environ.get("ORCA_TERMINAL_HANDLE") and environ.get("ORCA_PANE_KEY") else "plain"
