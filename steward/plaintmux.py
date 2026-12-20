"""Steward's own tmux server for a project (DESIGN §2), where each plain lane's supervisor runs in a session
`steward-<lane>`: its socket (`server`, `socket`), whether it can listen there (`unlistenable`), tmux's path
(`tmux`), and a tmux call on it, refused in one line once it gives no answer (`run_tmux`, `Unanswered`)."""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
from collections.abc import Mapping
from pathlib import Path

from steward import children, project, refusals
from steward.dispatch import OWNER_CODEX_HOME
from steward.refusals import Marked, Refusal

TMUX_WAIT = 30  # seconds a tmux call of steward's may take (`run_tmux`)
# And its remedy, in words, which acts only on steward's own server (`socket`): that server may be stopped or
# busy, or a lane outside a sandbox may plant a socket at its path that accepts and never answers, or hold its
# lock while no socket is there (#231).
TMUX_FIX = (
    ": nothing answered at {path}, the socket of steward's own tmux server for this project, never yours. "
    "If a tmux server listens there, it is that one, stopped or busy: resume it or wait for it, or end it, "
    "which ends this project's lane sessions. If another process listens there, or nothing does and a "
    "process holds {path}.lock, a lane may have planted it: stop that process, delete the socket and its "
    "lock: the next tmux call starts steward's server anew"
)
# How the remedy ends: a new-session's outcome is unknown, so asking again could start a second (#231).
TMUX_AGAIN = {
    "new-session": "; do not try again: the session it asked for may still start once a server answers, so "
    "steward takes it to run until tmux names it or answers without it",
}
SOCKET_NAME = 16  # hex digits of the root's hash in the name of an earlier steward's tmux socket (`socket`)
SOCKET_MOST = 104 - 1  # the most bytes of a socket's path: macOS's AF_UNIX path, with its NUL (Linux's, 108)


def tmux(environ: Mapping[str, str]) -> str | None:
    """tmux's path, or None to run lanes in the background. `STEWARD_TMUX` names another command (tests)."""
    return shutil.which(environ.get("STEWARD_TMUX") or "tmux", path=environ.get("PATH"))


def server(root: Path) -> Path:
    """The socket of steward's own tmux server for the project at `root`, so no lane session runs on the
    owner's server, nor a remedy of steward's acts on it: `local/tmux/steward` under the root's real path,
    which no other project shares and no caller's TMUX_TMPDIR moves, so every tmux call of steward's reaches
    the one server whose directory every Codex lane's profile denies (#449). `lane start` records it
    (`server`), and `steward lane show <lane>` prints it, for `tmux -S <server> attach -t steward-<lane>`."""
    return Path(os.path.realpath(root), "local", "tmux", "steward")


def unlistenable(path: Path) -> str | None:
    """Why steward's tmux server cannot listen at `path` (`server`), which `plainspawn.spawn` refuses before
    tmux would and `doctor` names: a path longer than a socket's may be (SOCKET_MOST). None when it can."""
    size = len(os.fsencode(path))
    if size <= SOCKET_MOST:
        return None
    most = SOCKET_MOST - size + len(os.fsencode(path.parents[2]))
    return (
        f"steward's tmux server for this project cannot listen at {path}: a socket's path takes at most "
        f"{SOCKET_MOST} bytes, and that one is {size}; move the project to a root of at most {most} bytes"
    )


def socket(record: dict, environ: Mapping[str, str]) -> Path:
    """The socket of steward's tmux server for the lane of the launch `record`: the one its start recorded
    (`server`). A record from before #449 names none: its lane's server is `steward-` and the first
    SOCKET_NAME hex digits of the SHA-256 of the root's real path, in tmux's directory as `environ`'s
    TMUX_TMPDIR names it, where `run_tmux` keeps reaching it (`-L`) until no such lane is live (#228)."""
    if record.get("server"):
        return Path(record["server"])
    root = Path(record["worktree"]).parents[2]
    digest = hashlib.sha256(os.fsencode(os.path.realpath(root))).hexdigest()
    directory = Path(
        os.path.realpath(project.working_dir() / (environ.get("TMUX_TMPDIR") or "/tmp")),
        f"tmux-{os.getuid()}",
    )
    return directory / ("steward-" + digest[:SOCKET_NAME])


class Unanswered(Refusal):
    """A refusal after which what was asked for may still happen or run: a tmux call cut off at its bound, as
    the server goes on with a command it was sent once it answers again (#231), or a spawn's supervisor that
    its launch record could not name and steward could not end (#489)."""


def run_tmux(record: dict, environ: Mapping[str, str], *command: str) -> tuple[int, bytes, bytes]:
    """Run the tmux `command` on steward's server for the lane (`socket`) as `gitrun.git` runs git: in a
    process group of its own that ends with the call (`children.group`), refused in one line once TMUX_WAIT
    seconds pass (`Unanswered`) or when it cannot run. Returns its exit code, stdout and stderr. A server it
    starts keeps its environment as the global one every session inherits, but never the owner's Codex home
    in either name: a session's comes from the command that starts it (`plainspawn.spawn`'s `-e`, #517)."""
    path = socket(record, environ)
    argv = [tmux(environ) or "tmux", *(("-S", str(path)) if record.get("server") else ("-L", path.name))]
    argv += command
    env = {name: value for name, value in environ.items() if name not in ("CODEX_HOME", OWNER_CODEX_HOME)}
    try:
        with children.group(
            argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env
        ) as child:
            try:
                out, err = child.communicate(timeout=TMUX_WAIT)
            except subprocess.TimeoutExpired:
                again = TMUX_AGAIN.get(command[0], "; then try again")
                said = f"tmux {command[0]} gave no answer in {TMUX_WAIT} s{TMUX_FIX.format(path=path)}{again}"
                raise Unanswered(said) from None
    except OSError as error:  # tmux cannot run, so nothing started
        refusal = Marked((f"tmux {command[0]} could not run",))
        raise Refusal(*refusal.marked("The system said", *refusals.parts(error))) from None
    return child.returncode, out, err
