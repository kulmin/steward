"""What environment steward runs in (DESIGN §2): the agent, the role and the dispatch backend."""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path

from steward import lanes

CODEX_VARIABLES = ("CODEX_THREAD_ID", "CODEX_SESSION_ID")


def agent(environ: Mapping[str, str]) -> str:
    """`claude`, `codex` or `none`: the agent this process runs under."""
    if environ.get("CLAUDECODE"):
        return "claude"
    if any(environ.get(name) for name in CODEX_VARIABLES):
        return "codex"
    return "none"


def role(
    environ: Mapping[str, str], cwd: Path, root: Path | None, launches: Mapping[str, dict]
) -> tuple[str, str | None, str]:
    """`lane`, `coordinator` or `unknown`, the lane when it is `lane`, and why: who the caller is, for the
    write gate, `doctor`, a lane's own commands and the actor of `note`, which take it from here alone. The
    lane is the one its variables name (`lane_variables`), wherever it runs, else the one whose worktree in
    `launches` (the root's `lanes.records`) holds the cwd (`lanes.at`); every lane's worktree is under the
    root's `local/`, so that lookup comes first, and the rest of `local/` is never the coordinator's: a lane
    may cd up out of its worktree. The cwd is physical (getcwd), and `local/` and the worktrees compare as
    real paths, so a symlinked `local/` never moves a cwd out of its lane or `local/`."""
    if found := lane_variables(environ):
        return "lane", *found
    lane = lanes.at(launches, cwd)
    if lane:
        return "lane", lane, f"the cwd is the worktree of {lane}"
    if root is not None and in_local(cwd, root):
        return "unknown", None, f"the cwd is under {root / 'local'}, in no live lane's worktree"
    if root is not None and cwd.is_relative_to(root):
        return "coordinator", None, "the cwd is at or below the project root"
    return "unknown", None, "not a lane, and the cwd is outside the project root"


def lane_variables(environ: Mapping[str, str]) -> tuple[str, str] | None:
    """The lane this process's environment names, and why, or None: in a lane, steward neither writes to a
    project as its coordinator nor changes the owner's Orca (#124), wherever the lane cds. `$STEWARD_LANE`
    names a plain lane, which steward starts with it. Steward cannot set an Orca lane's environment (#76), but
    Orca sets `$ORCA_WORKTREE_ID` (`<repo id>::<path>`) in each terminal, and everything its agent starts
    inherits it: it names a lane when the path is a lane worktree, `<root>/local/worktrees/<lane>`. Any other
    inherited `ORCA_*` variable, as a coordinator's terminal has them too, never does."""
    if environ.get("STEWARD_LANE"):
        return environ["STEWARD_LANE"], f"STEWARD_LANE={environ['STEWARD_LANE']}"
    path = Path(environ.get("ORCA_WORKTREE_ID", "").partition("::")[2])
    if path.parent.parts[-2:] == ("local", "worktrees") and lanes.NAME.fullmatch(path.name):
        return path.name, f"ORCA_WORKTREE_ID names the lane worktree {path}"
    return None


def in_local(cwd: Path, root: Path) -> bool:
    """Whether the (physical) cwd is under the root's real `local/`: only a lane process is there. `realpath`
    never raises on a symlink loop."""
    return cwd.is_relative_to(os.path.realpath(root / "local"))


def backend(configured: str, terminal: tuple[bool, str]) -> tuple[str, str]:
    """The backend `dispatch.backend` selects, and why. `auto` reads the terminal (`orca.in_terminal`'s
    answer, whose reason it names), never reachability."""
    if configured != "auto":
        return configured, f'dispatch.backend = "{configured}"'
    if terminal[0]:
        return "orca", f"dispatch.backend = auto, in an Orca terminal: {terminal[1]}"
    return "plain", f"dispatch.backend = auto, not in an Orca terminal: {terminal[1]}"
