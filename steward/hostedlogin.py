"""`steward hosted`: what sshd runs for the login key of a machine that sends lanes here, whatever that login
asks for (a forced command, DESIGN §6.2). It takes the command from `$SSH_ORIGINAL_COMMAND` without a shell,
runs the lane commands a home sends and refuses all else. After each start it updates steward here
(`_update`)."""

from __future__ import annotations

import argparse
import contextlib
import os
import shlex
import subprocess
import sys
from pathlib import Path

from steward import (
    cli,
    laneaction,
    lanerecord,
    lease,
    locks,
    log,
    plainrelaunch,
    plainspawn,
    safefiles,
    toolwatch,
)
from steward.project import resolve, working_dir
from steward.refusals import parts

ACTIONS = ("start", "list", "show", "reply", "send", "retire")
AGENT = "SSH_AUTH_SOCK"
ANSWER = 5  # seconds the user manager may take to name its agent


def run(args: argparse.Namespace) -> int:
    asked = os.environ.get("SSH_ORIGINAL_COMMAND", "")
    _own_environment()
    try:
        words = shlex.split(asked)
    except ValueError:  # an open quote
        words = []
    try:
        command = cli._parsed(words[1:]) if words[:2] == ["steward", "lane"] else None
    except SystemExit:  # a usage error: a newer home's start, say, which only the code it runs takes
        if words[2:3] + words[4:5] == ["--project", "start"]:
            _update(words[3])
        raise
    if command is None or not _sent_by_a_home(command):
        # Not what it sent, which only a usage error quotes, as everywhere (`cli.Dispatched`)
        said = f"`steward lane --project <root>` {', '.join(ACTIONS)}, as a home sends them"
        print(f"steward hosted: refused: this login runs only {said}", file=sys.stderr)
        return 2
    try:
        root = resolve(command.project, {}, working_dir()).root
        os.chdir(root)  # where the coordinator's role is, which each of them but `list` and `show` needs
        words += ["--project", str(root)]  # the last one wins: a relative path would now name another
        if command.action in ("reply", "send", "retire"):  # a start reads it itself
            _raise_epoch(root)
    except (*log.ERRORS, ValueError) as error:  # origin did not answer, say: home would drop what it writes
        said = log.recordable("nothing is done, so send it again: ", *parts(error))
        print(log.inert(f"steward hosted: {said}"), file=sys.stderr)
        return 1
    code = cli.main(words[1:])
    if command.action in ("reply", "send"):
        _relaunched(root, lanerecord.resolve(root, command.lane))
    elif command.action == "start":
        _update(str(root))
    return code


def _raise_epoch(root: Path) -> None:
    """Raise this machine's epoch to the lease's, so home counts what is written here from now on, also before
    the sync brings its new lease; this machine holds none, which is no matter here."""
    with contextlib.suppress(lease.Unheld):
        lease.hold(root, dict(os.environ))


def _update(project: str) -> None:
    """Update steward here, as no `steward watch tool` runs here (#803): one try (`toolwatch.attempt`), in a
    process of its own that outlives the login, so the start's answer never waits for it. Why it fails goes to
    the log, which the sync brings home. One at a time, so two starts at once say a cause once."""
    try:
        if os.fork():
            return
    except OSError:  # no room for a process: the next start tries
        return
    try:
        nowhere = os.open(os.devnull, os.O_RDWR)
        for stream in range(3):  # the login ends once nothing holds its own
            os.dup2(nowhere, stream)
        root = resolve(project, {}, working_dir()).root
        local, cause = safefiles.local_dir(root), "steward cannot take the lock of its update"
        with locks.locked(local / "hosted-update.lock", top=local, cause=cause):
            # Whatever stops that read, a `project.toml` only newer code takes, say, the update may clear it
            with contextlib.suppress(*log.ERRORS, ValueError):
                _raise_epoch(root)
            toolwatch.attempt(root, dict(os.environ))
    finally:
        os._exit(0)


def _sent_by_a_home(command: argparse.Namespace) -> bool:
    """Whether a home sends the parsed `command`: a hosted start, never one of this machine's own, no value
    read from a file here, and no message without the id that tells a whole one."""
    if command.action not in ACTIONS or not command.project:
        return False
    if command.action == "start":
        return bool(command.hosted) and command.spec == "-"
    return command.action not in ("send", "reply") or (command.body == "-" and bool(command.given))


def _relaunched(root: Path, lane: str) -> None:
    """Do for a lane its home sent a message what a tick of `steward watch lanes` does at home, as none runs
    here: relaunch it for what it has not read, should its supervisor be gone, as after a restart of this
    machine. Then say what only this machine knows, whether a supervisor runs it."""
    try:
        # Waits for the lane's lock, as no later tick comes here
        plainrelaunch.relaunch(root, dict(os.environ), laneaction.state(root, lane), wait=None)
        state, said = laneaction.state(root, lane), "a supervisor runs it, or may"
        if not plainspawn.running(lanerecord.owned(root, lane)):
            last, unread = state.exited or state.status, len(state.unread())
            said = f"no supervisor runs it; messages it has not read: {unread}; its last state: {last}"
    except (*log.ERRORS, ValueError) as error:
        said = log.recordable("whether a supervisor runs it cannot be told: ", *parts(error))
    print(log.inert(f"steward hosted: {lane}: {said}"), file=sys.stderr)


def _own_environment() -> None:
    """Drop the login's `SSH_*` variables, as what they name ends with it, a lane it started not, and take the
    ssh agent of this machine's own user from its user manager, when that names one: what signs a lane's
    commits, and reaches origin for it and for its retire."""
    for name in [name for name in os.environ if name.startswith("SSH_")]:
        del os.environ[name]
    mac = sys.platform == "darwin"
    manager = ["launchctl", "getenv", AGENT] if mac else ["systemctl", "--user", "show-environment"]
    with contextlib.suppress(OSError, subprocess.TimeoutExpired):
        said = subprocess.run(manager, stdin=subprocess.DEVNULL, capture_output=True, timeout=ANSWER).stdout
        lines = os.fsdecode(said).splitlines()
        named = lines if mac else [line[len(AGENT) + 1 :] for line in lines if line.startswith(f"{AGENT}=")]
        if named and named[0]:
            os.environ[AGENT] = named[0]
