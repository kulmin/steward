"""How a running watcher or the relay goes on with the tool's new code (`Renewal`): once that code changed
(`changed`) and its trial shows that it starts (`starts`), keeping what each watcher keeps (`KEPT`)."""

from __future__ import annotations

import ast
import contextlib
import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path

from steward import cache, children, dispatch, locks, log, safefiles, shapes, watch
from steward.refusals import Refusal, Written

RENEWED = "STEWARD_RENEWED"  # names the lock's descriptor to the process a watcher execs (`Renewal`)
# The arguments a watcher's exec will pass, as JSON, which the trial (`starts`) has the new code's command
# line parse and check (`cli.main`) before it prints its help, so no watcher goes over to code that refuses
# them (#756)
TRIED = "STEWARD_TRIED"
# What `watch --help` says of code that takes a stop held over a watcher's exec (`Renewal.go`), which a
# trial requires (`starts`): code from before would ignore every stop after the exec
HOLDS = "a stop sent meanwhile waits for the new code"
STARTS = 120  # seconds the tool's new code may take to show that it starts, its wait for a merge among them
RETRIED = 300  # seconds after a trial of it until the same code is tried again
# What a watcher keeps as it goes on with the tool's new code (`Renewal`), by name, plain values alone: what
# would else say a line twice to the root or forget a wait. Each module takes its own part here.
KEPT: dict[str, dict] = {}


def _code() -> list[int] | None:
    """When the tool's launcher and each of steward's modules were last written; a name that cannot be read,
    as the link to nowhere an editor locks a file by, counts as absent. None when they cannot be listed (by no
    `glob`, which raises then or finds none, by Python's version)."""
    code, times = os.path.dirname(__file__), []
    try:
        names = sorted(name for name in os.listdir(code) if name.endswith(".py"))
    except OSError:
        return None
    for name in ("../bin/steward", *names):
        with contextlib.suppress(OSError):
            times.append(os.stat(f"{code}/{name}").st_mtime_ns)
    return times


_LOADED = _code()  # as this process loaded them: the launcher holds off a merge meanwhile (`bin/steward`)


def changed() -> list[int] | None:
    """The tool's code now (`_code`), once it is not what this process loaded; also None when a look fails."""
    return code if (code := _code()) != _LOADED else None


class Later(Refusal):
    """What failed for now, which says nothing of the tool's code and the next try may find gone."""


def starts(checkout: Path, given: Sequence[str] = ()) -> str | None:
    """Why no watcher may go over to the steward in `checkout`, as it said, or None once its launcher loaded
    every module a watcher runs on, its command line took the arguments `given` (`TRIED`), when there are
    any, and its help said `HOLDS`, by which it takes a hand-over. Told of no project, Orca or home of this
    host's, it reads none. `Later` unless it ran and ended by itself."""
    argv = [sys.executable, str(checkout / "bin" / "steward"), "watch", "--help"]
    how = {"stdin": subprocess.DEVNULL, "stdout": subprocess.PIPE, "stderr": subprocess.STDOUT}
    how["env"] = {"PATH": os.environ.get("PATH", os.defpath), "HOME": str(checkout)}
    if given:
        how["env"][TRIED] = json.dumps([*given])
    try:
        with children.group(argv, cwd=checkout, **how) as child:
            said = child.communicate(timeout=STARTS)[0].decode(errors="replace").strip()
    except (OSError, subprocess.SubprocessError) as error:
        raise Later("the tool's new code could not be tried: ", Written(str(error))) from None
    if child.returncode < 0:
        raise Later(f"the trial of the tool's new code was ended by signal {-child.returncode}")
    if child.returncode:
        return said.rpartition("\n")[2] or f"exit status {child.returncode}"
    return None if HOLDS in " ".join(said.split()) else "it takes no hand-over from a running watcher"


class Renewal:
    """How a watcher or the relay goes on with the tool's new code (`go`): it execs itself, keeping its PID,
    its session, its stdout and its lock, whose descriptor it hands over (`RENEWED`), so no one finds that
    lock free meanwhile, and what it keeps (`KEPT`), in the lock's file; its `own` too, what a start reads, so
    none of those reads fails again. `ready` raises while the rest of a start would refuse."""

    def __init__(self, handed: str | None = None, ready: Callable[[], object] = bool):
        self.ready = ready
        self.handed = int(handed) if handed else None  # the lock's descriptor, in a process that went on so
        # The code last tried, whether it passed, and when (`time.monotonic`) it is tried again
        self.judged, self.passed, self.again = _LOADED, False, 0.0
        if self.handed is not None:
            os.set_inheritable(self.handed, False)
            said, kept = os.pread(self.handed, os.fstat(self.handed).st_size, 0), {}
            with contextlib.suppress(ValueError, SyntaxError, TypeError):  # another version's, or two relays'
                kept = dict(ast.literal_eval(said.decode()))
            for name, values in kept.items():
                with contextlib.suppress(AttributeError, TypeError, ValueError):  # of no use here: none kept
                    KEPT.setdefault(name, {}).update(values)
            KEPT.setdefault("watcher", {})  # there once it has gone over, whatever was kept
        self.own = own if shapes.fits(own := KEPT.get("watcher"), {**cache.MONITOR, "since": float}) else {}

    def lock(self, root: Path, name: str, cause: str, **how) -> contextlib.AbstractContextManager[int]:
        """The lock of the watcher `name`, taken as `how` says (`locks.locked`), or the one handed over."""
        if self.handed is None:
            return locks.locked(
                watch.lock_file(root, name), top=safefiles.local_dir(root), cause=cause, **how
            )
        return locks.flocked(self.handed, **how)

    def go(self, lock: int, done: Callable[[], bool], rests: Callable[[bool], bool] = bool, **own) -> None:
        """Between two ticks: go over to the tool's code once it is new (`changed`), it passed its trial
        (`starts`), asked here too as a hand may change the checkout, the watcher `rests`, and the code is
        still what was tried, handing over `lock`, `KEPT` and its `own`. Whatever fails on the way, the
        process stays on its code and does all its work: it tries the same code again RETRIED after its last
        trial, and changed code at the next tick. What a failed trial said, it says on stderr, its log: the
        tool's own watcher tries the code with none of this watcher's arguments. A stop meanwhile is held,
        over the exec too, until the code that runs on catches it (`watch.stopped`), so it stops cleanly,
        never by the signal's default action (#749)."""
        code = changed()
        if code and (code != self.judged or time.monotonic() >= self.again):
            self.judged, self.passed = code, False
            with contextlib.suppress(*watch.ERRORS, children.Cancelled):
                said = starts(dispatch.CHECKOUT, sys.argv[1:])  # what its exec passes (#756)
                self.passed = said is None
                if said:
                    why = log.recordable("it stays on its code, as the tool's new code said: ", Written(said))
                    print(log.shown(f"steward watch: {why}"), file=sys.stderr, flush=True)
            self.again = time.monotonic() + RETRIED
        goes = bool(code) and self.passed  # a change undone holds nothing back
        if not (rests(goes) and goes):
            return
        masked = signal.pthread_sigmask(signal.SIG_BLOCK, watch.STOPS)
        try:
            with contextlib.suppress(*watch.ERRORS):
                if not done():
                    self.ready()
                    os.ftruncate(lock, 0)
                    os.pwrite(lock, repr({**KEPT, "watcher": own}).encode(), 0)
                    os.set_inheritable(lock, True)
                    environ = {**os.environ, RENEWED: str(lock)}
                    if changed() == code:  # last, as it was tried a while ago
                        os.execve(sys.executable, [sys.executable, *sys.orig_argv[1:]], environ)
        finally:  # it stays: a stop held meanwhile stops it now
            os.set_inheritable(lock, False)
            signal.pthread_sigmask(signal.SIG_SETMASK, masked)
        self.passed = False  # until `again`, so what `rests` held back goes on
        rests(False)
