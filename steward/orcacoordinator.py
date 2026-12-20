"""Whether this process runs in a live Orca terminal, and whether it is the coordinator's at its project root:
the evidence `orca.call` reads before it runs a command that may change the owner's Orca (#124)."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from steward import environment, lanerecord, samefile
from steward.project import working_dir
from steward.refusals import Written

# The variable each multiplexer sets in every session it serves.
MULTIPLEXERS = {"TMUX": "tmux", "STY": "screen", "ZELLIJ": "zellij"}


def in_terminal(environ: Mapping[str, str], at: Path | None) -> tuple[bool, tuple[str, ...]]:
    """Whether this process runs in a live Orca terminal at `at` (the project root, or a lane's recorded
    worktree), and why (a refusal's parts, what `ORCA_*` say `Written`). Everything an Orca terminal starts
    inherits its `ORCA_*` variables, a multiplexer's server too, which hands them to every later session; so
    they count only outside a multiplexer and when `ORCA_WORKTREE_ID` (`<repo id>::<path>`, which Orca sets in
    each terminal) names `at`."""
    handle = environ.get("ORCA_TERMINAL_HANDLE")
    if not (handle and environ.get("ORCA_PANE_KEY")):
        return False, ("ORCA_TERMINAL_HANDLE and ORCA_PANE_KEY are not set",)
    path = environ.get("ORCA_WORKTREE_ID", "").partition("::")[2]
    named = (Written(handle), " at ", Written(path) if path else "no worktree")
    for variable, multiplexer in MULTIPLEXERS.items():
        if environ.get(variable):
            return False, (f"ORCA_* inherited through {multiplexer} (${variable} is set); they name ", *named)
    if at is None:
        return False, ("no project or lane worktree to compare ORCA_* with; they name ", *named)
    if not path or not samefile.same(path, at):
        return False, (f"ORCA_* are not for {at}; they name ", *named)
    return True, named


def coordinator(environ: Mapping[str, str], pull: bool = False) -> tuple[Path | None, tuple[str, ...]]:
    """The project root this process is the coordinator of, and why, or None and why not: the positive
    evidence steward needs before it registers, creates, changes or removes anything in the owner's Orca,
    which a lane reaches too (#124). It is the coordinator's Orca terminal at its root as steward defines it
    elsewhere: `ORCA_WORKTREE_ID` names a project root, a project.toml in a repository of its own (the `.git`
    of a worktree, a lane's or one Orca made of the root's repository, is a file), `in_terminal` holds there,
    and the role rule (`environment.role`) says coordinator: no variable names a lane, and the physical cwd
    is at or below the root, outside its `local/`. A new session on a multiplexer server that the
    coordinator's terminal started gets the server's environment, not its client's, so a lane's session
    there carries no lane variable and the coordinator's ORCA_*: nothing tells it from the coordinator's.
    Only a `pull`, the coordinator's read of its own Run (its mailbox, its id, its workers), which changes
    nothing in Orca but that Run's read state, drops the multiplexer clause, so a tmux started in its
    terminal still pulls and watches its lanes (#81)."""
    path = environ.get("ORCA_WORKTREE_ID", "").partition("::")[2]
    if not path:
        return None, ("ORCA_WORKTREE_ID is not set",)
    root = Path(samefile.real(path))
    if not ((root / "project.toml").is_file() and (root / ".git").is_dir()):
        return None, ("ORCA_WORKTREE_ID names ", Written(str(root)), ", which is no project root")
    served = {name: value for name, value in environ.items() if not (pull and name in MULTIPLEXERS)}
    terminal, why = in_terminal(served, root)
    if not terminal:
        return None, why
    try:
        cwd = working_dir()
    except FileNotFoundError:
        return None, ("the cwd no longer exists",)
    role, _, reason = environment.role(environ, cwd, root, lanerecord.records(root))
    if role != "coordinator":
        return None, (f"the role here is {role} (", *reason, ")")
    return root, why
