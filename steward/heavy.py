"""`steward heavy -- <command>`: run a heavy command (a build, a test suite, a render) once it has one of this
host's places, which every project on the host shares (DESIGN §2, #826).

A run keeps a ticket in its own project's `local/heavy/`, whose lock it holds for as long as it lives, so one
that was killed frees its place at once, a kill -9 too, whatever its command still does. The line is the
tickets of every project on the host, by when each run asked, read under the lock lane starts take
(`startchecks.host_lock`): nothing of it lies outside a project root.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import operator
import os
import re
import signal
import sys
import time
import zoneinfo
from collections.abc import Iterator, Mapping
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
# Exit codes no failed test gives, timeout(1)'s: the time limit ended the command; steward did not run it
LATE, UNABLE = 124, 125
# In the command's environment, its ticket's path: a `steward heavy` within it runs on its place, as it would
# wait for itself on a host with one; and it tells a killed run's processes (`process.stop_group`)
MARK = "STEWARD_HEAVY"
TICKET = re.compile(rf"([{events.CROCKFORD}]{{26}})\.json")
# What a ticket holds: `began` once the run has its place, then its command's process and that one's start
RECORD = {"lane": str, "command": shapes.ARGUMENT, "asked": str, "began": str, "pid": int, "started": str}


class Ticket(NamedTuple):
    root: Path
    id: str  # a ULID, so tickets sort by when their runs asked
    path: Path
    held: bool  # by its run; else that run was killed
    data: dict


def directory(root: Path) -> Path:
    return safefiles.local_dir(root) / "heavy"


def configure(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("argv", nargs=argparse.REMAINDER, action=AfterDashes, metavar="-- <command>")
    parser.set_defaults(unable=UNABLE)  # the command line's own refusals too (`cli`)


def run(args: argparse.Namespace) -> int:
    # Ctrl-Z stops neither the line nor the time limit; a handler, as the command would inherit SIG_IGN
    children.catch(lambda number, frame: None, signal.SIGTSTP)
    environ = dict(os.environ)
    try:
        outer, cause = environ.get(MARK), "steward cannot read the lock of the heavy run this one is in"
        if outer and locks.held(Path(outer), top=Path(outer).parent, cause=cause):
            children.become(args.argv, environ)  # in that run's process group, which ends with it
        root = resolve(args.project, environ, working_dir()).root
        return _queued(root, config.load(root), args.argv, environ)
    except (*log.ERRORS, ValueError) as error:
        _say(*parts(error))
        return UNABLE
    except KeyboardInterrupt:  # `children.leave` has ended the command
        return 128 + signal.SIGINT


def _queued(root: Path, project: config.Config, argv: list[str], environ: dict[str, str]) -> int:
    """Take a ticket, wait for its turn, then run the command in a process group of its own, on steward's own
    stdin, stdout and stderr, within the project's time limit. Its exit code, or LATE."""
    so = "it does not run the command"
    data = {
        "lane": environment.role(environ, working_dir(), root, lanerecord.records(root))[1],
        "command": " ".join(argv),
    }
    with contextlib.ExitStack() as ticket:
        with startchecks.host_lock(environ, so):  # so no run sees the ticket before its lock is held
            asked = clock.now(environ)
            ident = events.ulid(clock.millis(asked))
            path = directory(root) / f"{ident}.json"
            cause = f"steward cannot take a ticket for this host's heavy runs, so {so}"
            held = ticket.enter_context(locks.locked(path, top=safefiles.local_dir(root), cause=cause))
            ticket.callback(path.unlink, missing_ok=True)

            def write(**more: object) -> None:  # in place: the lock is on this very file
                data.update(more)
                os.pwrite(held, json.dumps(data).encode(), 0)

            write(asked=clock.iso(asked))
        began, said = time.monotonic(), None
        while True:
            with startchecks.host_lock(environ, so):
                if not (why := _waits(root, project, environ, ident)):
                    write(began=clock.iso(clock.now(environ)))
                    break
            if said is None or time.monotonic() - said >= SAY:
                said = time.monotonic()
                _say(f"waits, so far {clock.span(said - began)}: {why}")
            time.sleep(LOOK)
        with children.group(argv, env={**environ, MARK: str(path)}) as child:
            write(pid=child.pid)  # at once: its start takes ps on a Mac, and a run killed meanwhile names it
            write(started=process.start_time(child.pid))
            # The command is not reaped here, so `group` kills what it left in its group too, however it ends
            ended = process.ends(child.pid)(project.heavy_time_limit)
    if not ended:
        _say(
            f"ended the command, still running after its time limit of {clock.span(project.heavy_time_limit)}"
            f" ([heavy] time_limit in project.toml): exit {LATE}, no result of the command's"
        )
        return LATE
    return child.returncode if child.returncode >= 0 else 128 - child.returncode  # a signal's as a shell's


def _waits(root: Path, project: config.Config, environ: Mapping[str, str], ident: str) -> str | None:
    """Why the run of the ticket `ident` waits, or None: a run that asked before it waits too, as many run as
    its own project gives the host places, or memory is low (`_low`). What a killed run left ends first."""
    line = []
    for ticket in tickets(root, environ):
        if ticket.held:
            line.append(ticket)
        else:
            _clear(ticket)
    running = sum("began" in ticket.data for ticket in line)
    ahead = sum("began" not in ticket.data and ticket.id < ident for ticket in line)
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
    """How many heavy commands this host runs at once; the default is worked out on each host, as project.toml
    syncs between them."""
    return project.heavy_places or max(1, (os.cpu_count() or 1) // PLACE_CPUS)


def tickets(own: Path, environ: Mapping[str, str]) -> list[Ticket]:
    """The tickets of every project on this host, `own` the caller's, in the order their runs asked. What a
    lane put in place of a project's tickets is passed over, so it stops no other project's runs."""
    found = [ticket for root in lanelive.host_roots(own, environ) for ticket in _of(root)]
    return sorted(found, key=operator.attrgetter("id"))


def _of(root: Path) -> Iterator[Ticket]:
    top, cause = safefiles.local_dir(root), "steward cannot read the lock of a heavy run's ticket"
    with contextlib.suppress(OSError, Refused):
        for name in os.listdir(directory(root)):
            if found := TICKET.fullmatch(name):
                path = directory(root) / name
                held = locks.held(path, top=top, cause=cause)  # before the read: a run that ends removes it
                yield Ticket(root, found[1], path, held, shapes.stored(path, RECORD, top=top) or {})


def _clear(ticket: Ticket) -> None:
    """End what the killed run of `ticket` left, then drop the ticket. Only a process group steward identifies
    as that run's is signalled (`process.stop_group`), never one that has its number since."""
    if pid := ticket.data.get("pid"):
        try:
            process.stop_group(pid, ticket.data.get("started"), marker=f"{MARK}={ticket.path}")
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
    print(log.inert(f"steward heavy: {log.recordable(*said)}"), file=sys.stderr, flush=True)
