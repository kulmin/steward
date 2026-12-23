"""`steward heavy -- <command>`: run a heavy command (a build, a test suite, a render) once it has one of this
host's places, which every project on the host shares (DESIGN §2, #826).

A run keeps a ticket in its own project's `local/heavy/`, whose lock it holds while it lives, so one that was
killed, by a kill -9 too, frees its place at once. The line is the tickets of every project on the host, by
when each run asked, read under the lock of lane starts (`startchecks.host_lock`): none is outside a root.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import signal
import subprocess
import sys
import time
import zoneinfo
from collections.abc import Mapping
from pathlib import Path
from typing import NamedTuple

from steward import (
    children,
    clock,
    config,
    environment,
    events,
    lanelive,
    lanerecord,
    locks,
    log,
    now,
    process,
    safefiles,
    shapes,
    startchecks,
)
from steward.commands import AfterDashes
from steward.project import ProjectError, resolve, working_dir
from steward.refusals import Refused, Written, parts

PLACE_CPUS = 6  # the CPUs a host has for each place, while a project sets no `[heavy] places`
LOOK = 1.0  # seconds between a waiting run's looks at the line
SAY = 60.0  # seconds between the lines that say what it waits for
LONGEST = 20 * 86400  # seconds: a longer time_limit counts as this, as the system's own waits end at 24 days
# Exit codes no failed test gives, timeout(1)'s: the time limit ended the command; steward did not run it
LATE, UNABLE = 124, 125
# In the command's environment, its ticket's path, by which a `steward heavy` within it runs on its place, and
# `_clear` tells what a killed run left: the ticket holds it too (`mark`), as another path may lead there
MARK = "STEWARD_HEAVY"
STOPS = (signal.SIGTSTP, signal.SIGTTIN, signal.SIGTTOU)  # by which a terminal stops a whole process group
TICKET = re.compile(rf"[{events.CROCKFORD}]{{26}}\.json")  # a ULID, so they sort by when their runs asked
# What a ticket holds: `began` once the run has its place, then its command's process and that one's start
RECORD = {key: str for key in ("lane", "asked", "mark", "began", "started")}
RECORD |= {"command": shapes.ARGUMENT, "pid": int}


class Ticket(NamedTuple):
    root: Path
    path: Path
    held: bool  # by its run; else that run was killed
    data: dict


def directory(root: Path) -> Path:
    return safefiles.local_dir(root) / "heavy"


def configure(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("argv", nargs=argparse.REMAINDER, action=AfterDashes, metavar="-- <command>")
    parser.set_defaults(unable=UNABLE)  # the command line's own refusals too (`cli`)


def run(args: argparse.Namespace) -> int:
    environ = dict(os.environ)
    try:
        outer, cause = environ.get(MARK), "steward cannot read the lock of the heavy run this one is in"
        if outer and locks.held(Path(outer), top=Path(outer).parent, cause=cause):
            children.become(args.argv, environ)  # in that run's process group, which ends with it
        root = resolve(args.project, environ, working_dir()).root
        return _queued(root, config.load(root), args.argv, environ)
    except Exception as error:  # whatever it is: uncaught it exits 1, a failed test's code
        _say(*parts(error))
        return UNABLE
    except KeyboardInterrupt:  # `children.leave` has ended the command
        return 128 + signal.SIGINT


def _queued(root: Path, project: config.Config, argv: list[str], environ: dict[str, str]) -> int:
    """Take a ticket, wait for its turn, then run the command in a process group of its own, on steward's own
    stdin, stdout and stderr, within the project's time limit. Its exit code, or LATE."""
    so, limit = "it does not run the command", min(project.heavy_time_limit, LONGEST)
    # Ignored, so by each helper steward starts too (ps, vm_stat): none stops while others wait on this run
    old = [signal.signal(number, signal.SIG_IGN) for number in STOPS]
    data = {
        "lane": environment.role(environ, working_dir(), root, lanerecord.records(root))[1],
        "command": " ".join(argv),
    }
    with contextlib.ExitStack() as ticket:
        with startchecks.host_lock(environ, so):  # so no run sees the ticket before its lock is held
            asked = clock.now(environ)
            path = directory(root) / f"{events.ulid(clock.millis(asked))}.json"
            cause = f"steward cannot take a ticket for this host's heavy runs, so {so}"
            held = ticket.enter_context(locks.locked(path, top=safefiles.local_dir(root), cause=cause))
            ticket.callback(path.unlink, missing_ok=True)

            def write(**more: object) -> None:  # in place: the lock is on this very file
                data.update(more)
                os.pwrite(held, json.dumps(data).encode(), 0)

            write(asked=clock.iso(asked), mark=str(path))
        began, said = time.monotonic(), None
        while True:
            with startchecks.host_lock(environ, so):
                if not (why := _waits(root, project, environ, path.name)):
                    write(began=clock.iso(clock.now(environ)))
                    break
            if said is None or time.monotonic() - said >= SAY:
                said = time.monotonic()
                _say(f"waits, so far {clock.span(said - began)}: {why}")
            time.sleep(LOOK)
        environ[MARK] = str(path)
        with children.group(argv, env=environ, preexec_fn=lambda: [*map(signal.signal, STOPS, old)]) as child:
            with contextlib.suppress(OSError):  # a full disk, or a ps that does not answer: the run goes on
                write(pid=child.pid)  # at once, as its start takes a ps on a Mac: a run killed there names it
                write(started=process.start_time(child.pid))
            with contextlib.suppress(subprocess.TimeoutExpired):
                child.wait(limit)
            code = child.returncode  # None past the limit: only then does `group` end what still runs
    if code is None:
        _say(
            f"ended the command, still running after its time limit of {clock.span(limit)}"
            f" ([heavy] time_limit in project.toml): exit {LATE}, no result of the command's"
        )
        return LATE
    return code if code >= 0 else 128 - code  # a signal's as a shell's


def _waits(root: Path, project: config.Config, environ: Mapping[str, str], name: str) -> str | None:
    """Why the run of the ticket named `name` waits, or None: one that asked before it waits too, as many run
    as its own project gives the host places, or memory is low (`_low`). What a killed run left ends first."""
    line = []
    for ticket in tickets(root, environ):
        if ticket.held:
            line.append(ticket)
        else:
            _clear(ticket)
    running = sum("began" in ticket.data for ticket in line)
    ahead = sum("began" not in ticket.data and ticket.path.name < name for ticket in line)
    most = places(project)
    if ahead or running >= most:
        return f"{running} of {most} places for heavy runs on this host in use, {ahead} ahead in the line"
    return _low(environ)


def _low(environ: Mapping[str, str]) -> str | None:
    """Why the host's memory holds the line back, if it does. The floor is the default of lane starts, never a
    project's own (`now.floor`): the first that waits would hold back every other project's runs by it."""
    available, total = now.host_memory(environ)
    least = total // now.FLOOR_PART
    said = f"the host has {available} MiB of memory available, below the floor of {least} MiB for heavy runs"
    return said if available < least else None


def places(project: config.Config) -> int:
    """How many heavy commands this host runs at once: by its CPUs if unset, as project.toml syncs."""
    return project.heavy_places or max(1, (os.cpu_count() or 1) // PLACE_CPUS)


def tickets(own: Path, environ: Mapping[str, str]) -> list[Ticket]:
    """The tickets of every project on this host, `own` the caller's, in the order their runs asked. What a
    lane put in place of a project's tickets is passed over, so it stops no other project's runs."""
    found, cause = [], "steward cannot read the lock of a heavy run's ticket"
    for root in lanelive.host_roots(own, environ):
        top = safefiles.local_dir(root)
        with contextlib.suppress(OSError, Refused):
            for path in filter(lambda path: TICKET.fullmatch(path.name), directory(root).iterdir()):
                held = locks.held(path, top=top, cause=cause)  # before the read: a run that ends removes it
                found.append(Ticket(root, path, held, shapes.stored(path, RECORD, top=top) or {}))
    return sorted(found, key=lambda ticket: ticket.path.name)


def _clear(ticket: Ticket) -> None:
    """End what the killed run of `ticket` left, then drop the ticket. Only a process group steward identifies
    as that run's is signalled (`process.stop_group`), never one that has its number since."""
    if pid := ticket.data.get("pid"):
        try:
            process.stop_group(pid, ticket.data.get("started"), marker=f"{MARK}={ticket.data.get('mark')}")
        except (OSError, ValueError, process.Unidentified, process.Remains):
            _say(
                f"cannot end what a killed heavy run of {ticket.root} left in process group {pid}, or tell "
                "whether it is that run's: end it yourself if it still runs"
            )
    with contextlib.suppress(OSError):  # a sandboxed lane may not write in another project
        ticket.path.unlink()


def view(root: Path, environ: Mapping[str, str], zone: zoneinfo.ZoneInfo) -> list[str]:
    """`steward now`'s heavy runs of the whole host: what runs, who waits, since when, if for memory."""
    try:
        line = [ticket for ticket in tickets(root, environ) if ticket.held]
        first = next((ticket for ticket in line if "began" not in ticket.data), None)
        low = _low(environ) if first else None
    except (ProjectError, Refused) as error:
        return [log.recordable("the heavy runs on this host cannot be told: ", *parts(error))]
    shown = []
    for ticket in line:
        data = ticket.data
        state = "runs" if "began" in data else "waits"
        since = log.local(data.get("began") or data.get("asked"), zone)
        since += f": {low}" if low and ticket is first else ""
        lane, command = (Written(data.get(key) or "-") for key in ("lane", "command"))
        shown.append(log.recordable(f"{state}  since {since}  {ticket.root}  ", lane, ": ", command))
    return shown


def _say(*said: str) -> None:
    line = log.inert(f"steward heavy: {log.recordable(*said)}") + "\n"
    with contextlib.suppress(OSError, AttributeError):  # its reader is gone, or it is closed: the run goes on
        os.write(sys.stderr.fileno(), line.encode())  # no buffer: its flush would fail again at the exit
