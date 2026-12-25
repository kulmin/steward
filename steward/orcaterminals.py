"""Orca's terminals: the one a lane's agent runs in, created, shown, read, typed into and closed, and the
handles of every live one."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from steward import orca, samefile
from steward.refusals import Written

LISTED = 10000  # terminals a `terminal list` asks for at most, as Orca's own callers ask
# The line Orca types before the brief it pastes into a dispatch's agent, when that agent is Claude or one it
# does not know (never Codex), and with no other input of its own (orca-ide 1.4.305's source: the dispatch
# preamble's `leadLine`): a draft that starts with it is a brief Orca never submitted.
LEAD = "Please carry out this task from my Orca coordinator by following the brief I pasted below."


def create_terminal(environ: Mapping[str, str], worktree: Path, title: str, command: str) -> str:
    """The handle of a new terminal at the worktree, which runs `command` typed into its login shell. Its
    answer follows orca-ide 1.4.256's source (`terminal.create`), not a recording, since recording it would
    open a terminal in the owner's Orca: `{"terminal": {"handle": …, …}}`."""
    result = orca.call(
        environ,
        "terminal",
        "create",
        "--worktree",
        f"path:{worktree}",
        "--title",
        title,
        "--command",
        command,
    )
    return orca.get(result, "terminal.handle", str, "terminal create")


def _running_terminal(environ: Mapping[str, str], terminal: str) -> dict | None:
    """What `terminal show` answers for the terminal, or None once it no longer runs: Orca answers a handle it
    forgot `terminal_handle_stale` (recorded: `terminal-show-stale.json`), and still shows one the operator
    closed, with its `exitCause` (`terminal-show-exited.json`); a live one may be `orphaned` too, as
    orca-ide 1.4.256 showed a live worker's terminal. Any other failure is OrcaError, as it tells nothing."""
    try:
        shown = orca.call(environ, "terminal", "show", "--terminal", terminal)
    except orca.OrcaError as error:
        if error.code == orca.STALE:
            return None
        raise
    if orca.get(shown, "terminal.exitCause", dict, "terminal show", optional=True) is not None:
        return None
    return shown


def terminal_worktree(environ: Mapping[str, str], terminal: str) -> str | None:
    """The worktree path the terminal runs at (blank when Orca names none), or None once it no longer runs
    (`_running_terminal`)."""
    if (shown := _running_terminal(environ, terminal)) is None:
        return None
    return orca.get(shown, "terminal.worktreePath", str, "terminal show", optional=True) or ""


def terminal_agent(environ: Mapping[str, str], terminal: str) -> str | None:
    """The agent Orca names the terminal's (`agentIdentity`), blank when it names none, or None once the
    terminal no longer runs (`_running_terminal`). Orca-ide 1.4.256 names an interactive Codex `codex` at
    its prompt and none while its trust dialog shows (C1, #512)."""
    if (shown := _running_terminal(environ, terminal)) is None:
        return None
    return orca.get(shown, "terminal.agentIdentity", str, "terminal show", optional=True) or ""


def terminals(environ: Mapping[str, str]) -> set[str]:
    """The handle of every terminal Orca lists live, in one call, however many lanes are on record."""
    return {orca.get(each, "handle", str, "terminal list") for each in _listed(environ)}


def running_at(environ: Mapping[str, str], worktree: Path) -> list[Written]:
    """The handles of the terminals that run at `worktree` (`connected`), by the path in the worktree id Orca
    opened each under (`<repo id>::<path>`): once git no longer lists the tree, Orca leaves `worktreePath`
    blank (orca-ide 1.4.322's source)."""
    return [
        Written(orca.get(each, "handle", str, "terminal list"))
        for each in _listed(environ)
        if orca.get(each, "connected", bool, "terminal list")
        and samefile.same(orca.get(each, "worktreeId", str, "terminal list").partition("::")[2], worktree)
    ]


def _listed(environ: Mapping[str, str]) -> list[dict]:
    """Every terminal of `terminal list` (recorded: `terminal-list.json`); `orca.ContractError` when it lists
    only some of them (`truncated`)."""
    listed = orca.call(environ, "terminal", "list", "--limit", str(LISTED))
    if orca.get(listed, "truncated", bool, "terminal list"):
        raise orca.ContractError(f"terminal list: Orca lists more than {LISTED} terminals, so not each one")
    return orca.get(listed, "terminals", list, "terminal list")


def terminal_prompt(
    environ: Mapping[str, str], terminal: str
) -> tuple[int | float | None, Written] | bool | None:
    """While Orca shows the terminal's agent waiting on an input prompt (`agentWait`, which Orca reads from
    the screen, the terminal's title or the agent's hook): when that wait began, as Orca stamps it (`since`;
    none for a wait read from the title, or from the screen before Orca stamps it), and the terminal's last
    lines as Orca shows them (`preview`: its last six lines with text, at most 300 characters). False when
    Orca finds no wait (`agentWait` null, `terminal-show.json`); None when it cannot tell: it leaves
    `agentWait` out, or the terminal no longer runs (`_running_terminal`)."""
    shown = _running_terminal(environ, terminal)
    if shown is None or "agentWait" not in orca.get(shown, "terminal", dict, "terminal show"):
        return None
    if orca.get(shown, "terminal.agentWait", dict, "terminal show", optional=True) is None:
        return False
    since = orca.get(shown, "terminal.agentWait.since", (int, float), "terminal show", optional=True)
    return since, Written(orca.get(shown, "terminal.preview", str, "terminal show"))


def unsent_brief(environ: Mapping[str, str], terminal: str) -> Written | None:
    """The brief Orca typed into the terminal's agent and left unsubmitted in its prompt, as Orca reads the
    prompt from the rendered screen (`draft` of `terminal read --screen`, composer text and never output,
    orca-ide 1.4.305's source): that draft when it starts with Orca's LEAD, its wrapped rows joined; else
    None, as for other text there, an empty prompt or a terminal Orca forgot (`orca.STALE`)."""
    try:
        shown = orca.call(environ, "terminal", "read", "--terminal", terminal, "--screen")
    except orca.OrcaError as error:
        if error.code == orca.STALE:
            return None
        raise
    draft = orca.get(shown, "terminal.draft", str, "terminal read", optional=True) or ""
    return Written(draft) if " ".join(draft.split()).startswith(LEAD) else None


def press_enter(environ: Mapping[str, str], terminal: str, text: str = "") -> None:
    """Type `text` into the terminal and press Enter: `terminal send --enter` with no text writes a carriage
    return alone (orca-ide 1.4.305's source), which submits what its agent's prompt holds (`unsent_brief`).
    OrcaError when Orca does not accept it (`send.accepted` false)."""
    typed = ["--text", text] if text else []
    sent = orca.call(environ, "terminal", "send", "--terminal", terminal, *typed, "--enter")
    if not orca.get(sent, "send.accepted", bool, "terminal send"):
        raise orca.OrcaError("terminal send: Orca did not accept the input")


def close_terminal(environ: Mapping[str, str], terminal: str) -> None:
    """Ask Orca to close that one terminal and stop its process. Orca fails a close whose process it cannot
    confirm stopped (`terminal_stop_live`, `terminal_stop_unverifiable`), but also answers ok on `ptyKilled:
    false` with no `ptyStopVerdict`, while the process may still run: a caller confirms with
    `terminal_worktree`."""
    orca.call(environ, "terminal", "close", "--terminal", terminal)
