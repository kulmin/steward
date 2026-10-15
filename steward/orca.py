"""The one module that calls the Orca CLI (DESIGN §2), so Orca's version drift can break only here."""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
from collections.abc import Mapping

REACH_TIMEOUT = 5.0


def cli(environ: Mapping[str, str]) -> str | None:
    """The Orca CLI's path: `$ORCA_CLI_COMMAND`, else `orca-ide`; never bare `orca` (Linux screen reader)."""
    return shutil.which(environ.get("ORCA_CLI_COMMAND") or "orca-ide", path=environ.get("PATH"))


def in_terminal(environ: Mapping[str, str]) -> bool:
    return bool(environ.get("ORCA_TERMINAL_HANDLE") and environ.get("ORCA_PANE_KEY"))


def reachable(command: str, environ: Mapping[str, str]) -> bool:
    """Whether a read-only `worker-list` answers within the timeout; a hanging CLI is killed with its group.

    `STEWARD_ORCA_TIMEOUT` (seconds) shortens the timeout for tests.
    """
    timeout = float(environ.get("STEWARD_ORCA_TIMEOUT") or REACH_TIMEOUT)
    try:
        process = subprocess.Popen(
            [command, "orchestration", "worker-list", "--json", "--limit", "1"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=dict(environ),
            start_new_session=True,
        )
    except OSError:
        return False
    try:
        return process.wait(timeout) == 0
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        process.wait()
        return False
