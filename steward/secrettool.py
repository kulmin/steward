"""The tools steward runs for the vault and the OS keyring: each found where the caller's PATH has no say
(`located`, `tool_path`), and each called by a deadline, given what it reads on its stdin, never in argv, and
refused in steward's words alone (`called`, `Exited`)."""

from __future__ import annotations

import contextlib
import os
import shutil
import subprocess
import time

from steward import children
from steward.refusals import Marked, Refusal, Written

KEEPASSXC_CLI = "keepassxc-cli"  # the tool, which `located` looks for in KeePassXC.app too
KEEPASSXC_APP = "/Applications/KeePassXC.app/Contents/MacOS"  # where KeePassXC.app keeps its CLI on macOS


def located(name: str, configured: str) -> str | None:
    """The tool `name`: the absolute path its `[secrets]` key gives (`configured`), else the one on the
    system's default path or, for keepassxc-cli, in KeePassXC.app; never on the caller's PATH. A lane sets
    that PATH, so a tool found there could be its own."""
    trusted = [os.confstr("CS_PATH") or "", *([KEEPASSXC_APP] if name == KEEPASSXC_CLI else [])]
    return shutil.which(configured or name, path=os.pathsep.join(trusted))


def tool_path(name: str, key: str, configured: str) -> str:
    """`located`'s tool, or a refusal naming the key that takes its path."""
    found = located(name, configured)
    if not found and configured:
        wrong = f"refused: secrets.{key} names no executable {name}; correct that path"
        raise Refusal(*Marked((wrong,)).marked(f"secrets.{key}", Written(configured)))
    if not found:
        raise Refusal(f"refused: {name} is not found; set secrets.{key} to its absolute path")
    return found


def called(
    tool: str, argv: list[str], given: bytes, what: str, name: str, by: float, verb: str, fds: tuple = ()
) -> bytes:
    """What `argv`, which would `verb` it, printed, `given` on its stdin, never in argv, and the descriptors
    `fds` open in it, by the deadline `by` (time.monotonic's): a call that has not answered by then, as a
    locked item's prompt keeps it, is ended, its whole process group SIGKILLed as `children.group` leaves it,
    and none starts once it has passed. A failure or a timeout names `tool` and the `what` called `name`,
    never what the tool said, part of a value included; a failure keeps the tool's exit code (`Exited`), by
    which the Keychain tells causes apart."""
    said = None
    if (left := by - time.monotonic()) > 0:
        pipes = {"stdin": subprocess.PIPE, "stdout": subprocess.PIPE, "stderr": subprocess.DEVNULL}
        with (
            children.group(argv, pass_fds=fds, **pipes) as child,
            contextlib.suppress(subprocess.TimeoutExpired),
        ):
            said, _ = child.communicate(given, timeout=left)
    if said is None:
        failed = f"refused: {tool} gave no answer in time; it may be locked or waiting on a prompt"
    elif child.returncode:
        failed = Marked((f"refused: {tool} could not {verb} it (exit {child.returncode})",))
        raise Exited(child.returncode, *failed.marked(f"The {what}", Written(name)))
    else:
        return said
    # The step is a part of its own, as `oskeyring.unreached` gives the first alone, before its own remedies
    raise Refusal(*Marked((failed, "; try again")).marked(f"The {what}", Written(name)))


class Exited(Refusal):
    """A tool that exited non-zero (`called`), with its exit code."""

    def __init__(self, code: int, *parts: str):
        super().__init__(*parts)
        self.code = code
