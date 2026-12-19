"""`steward watch <name>`: monitors that print one flushed line per change (DESIGN §2).

A tick writes each change it finds as an event of the watcher (`monitor:<name>`), and then every such event
after the watcher's cursor is printed as `<TAG> <subject> <text>`, the cursor moving past it. The cursor and
a heartbeat live in a machine-local monitor file, written by temporary file and rename, which the cache's
`monitors` table reads. So a watcher killed and re-armed prints at most the line in flight again, with the
same subject, and never loses one, even after `steward cache rebuild`.
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import datetime
import fcntl
import functools
import json
import math
import os
import signal
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import NamedTuple

from steward import blobs, cache, clock, config, dispatch, events, lanecmd, lanes, log, plain, process
from steward.dispatch import Denied, Marked, Refusal, Refused, Written, restorable
from steward.lanes import Lane
from steward.project import resolve, working_dir

ERRORS = (*log.ERRORS, ValueError)
INTERVAL = 10.0  # seconds between ticks
RELAYED = 2.0  # seconds between the relay's reads of the log
STALL = 25 * 60  # seconds a starting or running lane may show no sign of life
UNSENT = 60  # seconds after its dispatch from which the watcher looks for an Orca lane's unsent brief
UNPUSHED = 30 * 60  # seconds a commit may stay unpushed
HELD = 10 * 60  # seconds a leased watcher trusts its last read of the lease here while its reads fail
PROBED = 1.0  # seconds a starting watcher retries its lock, which a `running` probe holds for an instant
RELAY = "relay.cursor"  # the relay's cursor; not `.json`, which names a watcher's file here (`cache`)
LOW = "lanes.low"  # whether `watch lanes` said LOW and no lane may start since (`_memory`); no `.json` either
ROOT = "root.armed"  # this host's last root (`claim`), which the watchers run for and a relay re-arms for
# What that file holds; `adopted`: whether `steward adopt` recorded it, not `steward root`; `home`: the
# agent's directory that holds its files; for Codex `session`: the conversation it resumes, and `version`: the
# one `steward root` started (`restart.Session`)
ARMED = {
    "pid": range(1, 2**31),
    "started": str,
    "agent": str,
    "adopted": bool,
    "session": str,
    "home": Path,
    "version": str,
}
UNHELD = "this machine does not hold the lease: once it does, run `steward adopt`"  # `away`
RENEWED = "STEWARD_RENEWED"  # names the lock's descriptor to the process a watcher execs (`_Renewal`)
STARTS = 120  # seconds the tool's new code may take to show that it starts, its wait for a merge among them
RETRIED = 300  # seconds after a trial of it until the same code is tried again
LINE = "watch.line"  # a line a watcher a Claude root armed gives outside its events (`deliver`)
Armed = tuple[
    str, dict[str, str]
]  # the agent of the root that armed a watcher, and the watcher's environment
_GONE: set[str] = set()  # the lanes `watch lanes` last found gone
_UNCHECKED: set[str] = set()  # and those whose git it last could not run, which it said once
_UNSTARTED: dict[str, str] = {}  # and the failed launch of each whose agent it last said could not start
_HELD: dict[str, str] = {}  # and the message whose blob each one's relaunch last waited for, which it said
_UNRESOLVED: dict[str, str] = {}  # and why tmux last could not say whether each one's supervisor runs, said
_UNTOLD: set[str] = set()  # and those whose agent it last could not tell runs (ps or Orca), which it said
_UNSHOWN: set[str] = set()  # and those whose terminal Orca last could not show, which it said once
_UNREAD: set[str] = set()  # and those whose prompt's draft Orca last could not read, which it said once


class Watcher(NamedTuple):
    help: str
    tags: dict[str, str]  # the kind of each event the watcher writes → the tag of its line
    # Write the events of what changed, given the interval, which a tick that waits for a change scales, what
    # `owns` made of the root, the group and the environment: what one tick leaves to the next, which the
    # watcher closes as it ends however it ends, and the `armed` a line it gives itself goes by (`deliver`).
    tick: Callable[..., None]
    owns: Callable[[Path, str | None, dict[str, str]], contextlib.AbstractContextManager] = lambda *_: (
        contextlib.nullcontext()
    )
    interval: float = INTERVAL  # the default seconds between its ticks
    grouped: bool = False  # one runs per group project.toml declares: `steward watch <name> <group>`
    leased: bool = False  # it acts on shared external state, so it starts only where the lease is held
    # The lines it gives by `deliver` alone, not as events of its own, by key, as this host's own record holds
    # them (`expect`'s owner requests): the only lines of a `LINE` a relay prints, so one a lane logs in that
    # form prints nothing it did not give.
    lines: Callable[[Path], dict[str, str]] = lambda root: {}
    # Whether it may leave for the tool's new code (`_Renewal.go`), as nothing it started runs, given what
    # `owns` made and whether it is to leave, so it starts nothing meanwhile.
    rests: Callable[[object, bool], bool] = lambda owned, leaving: True
    # Whether its next tick starts at once, however soon this one ended, given what `owns` made: which then
    # waits in its stead (the inbox's holder of its Run, #634). Asked only after a tick that ran clean.
    hastens: Callable[[object], bool] = lambda owned: False
    # What a leased one does with what `owns` made as it skips a tick for a lease it knows it lost, and no
    # read in flight may find it here still (`_Lease.renewed`), or stops for it, before `owns` closes
    # (`_holds`): stop what it started, so none of it goes on, nor is judged, beside the holder's (the check
    # runner's runs, #663).
    unheld: Callable[[object], None] = lambda owned: None


# What a watcher keeps as it goes on with the tool's new code (`_Renewal`), by name, plain values alone: what
# would else say a line twice to the root or forget a wait. Each module takes its own part here.
KEPT: dict[str, dict] = {}
# The unstamped wait of each lane `watch lanes` said PROMPT for: its sign of life, its key
_UNSTAMPED: dict[str, tuple[str, str]] = KEPT.setdefault("unstamped", {})
WATCHERS: dict[str, Watcher] = {}  # each watcher's module registers it (`names`); `lanes` is below


def told(root: Path, environ: Mapping[str, str], name: str) -> set[str]:
    """The cause of each `<name>.stuck` this host's watcher `name` logged that still stands: no
    `<name>.cleared` since names it, and no other event of its own, each of which says it works again, came
    since: by the log, so a watcher started again says nothing twice."""
    host = events.host_id(root, environ, create=True)
    with contextlib.closing(cache.refresh(root)) as connection:
        rows = cache.query(connection, kind=name, host=host, actor=f"monitor:{name}")
    causes = set()
    for row in rows:
        cause = lanes.event_data(row).get("cause")
        if row["kind"] == f"{name}.stuck":
            causes.add(cause)
        elif row["kind"] == f"{name}.cleared":
            causes.discard(cause)
        else:
            causes.clear()
    return causes


def names() -> list[str]:
    """Every watcher's name, sorted: the ones `steward watch` takes."""
    from steward import checks, expect, inbox, init, pr, restart, resume  # noqa: F401 - register theirs, import this

    return sorted(WATCHERS)


def instances(root: Path) -> list[str]:
    """Every watcher that wakes the coordinator, as `steward watch` takes it: each one's name, a grouped one's
    with each group project.toml declares (`checks <group>`), in place of its name: the ones doctor, `now`
    and the viewer name."""
    groups = sorted({check.group for check in config.load(root).checks})
    return [
        each
        for name in names()
        for each in ([f"{name} {g}" for g in groups] if WATCHERS[name].grouped else [name])
    ]


def claim(root: Path, agent: str, adopted: int | None = None, **known: str | None) -> dict:
    """Record the root the watchers run for (`ROOT`), by its pid and start time, so a reused pid is never it,
    in place of any other, and return the record: this process, which `steward root` execs its agent in, or
    the session `adopted`, for which this is the one write that makes it the root (`launch.run_adopt`); with
    what is `known` of its conversation (`ARMED`)."""
    pid = adopted or os.getpid()
    last = {"pid": pid, "started": process.start_time(pid), "agent": agent, "adopted": bool(adopted), **known}
    events.replace(cache.monitors_dir(root) / ROOT, json.dumps(last), top=events.local_dir(root))
    return last


def claimed(root: Path, session: list[int]) -> dict | None:
    """The record of this host's last root while it runs (`armed`), when that is the `session`; None while no
    root runs, and refused while another does."""
    if (last := armed(root)) is None or last["pid"] in session:
        return last
    raise Refused(f"another session coordinates {root} and still runs: {last['agent']}, pid {last['pid']}")


def away(root: Path, environ: dict[str, str]) -> str | None:
    """Why no watcher is armed for a root on record (`_rearm`, `steward adopt`) and what ends that, or None:
    `steward handoff` stopped them on purpose, whatever it did with the lease, and nothing took the project up
    here since: `steward resume` (`run.started`), `steward root`, or this host taking the lease, never an
    adoption's start; or the last lease this host's log holds is not this host's, but never before a first
    one, which a root may take, nor in a project that has no lease now (`lease.arbiter`)."""
    from steward import lease  # which imports the cache, which imports this module

    here = events.host_id(root, environ, create=True)
    with contextlib.closing(cache.refresh(root)) as connection:
        last = lease.logged(connection)
        rows = connection.execute(
            "SELECT kind, data FROM events WHERE host = ? AND actor = 'root'"
            " AND kind IN ('handoff', 'run.started', 'root.started', 'lease.taken', 'lease.stolen')"
            " ORDER BY hlc DESC, id DESC",
            (here,),
        )
        turns = (row["kind"] for row in rows if not lanes.event_data(row).get("adopted"))
        if next(turns, None) == "handoff":
            return (
                "`steward handoff` stopped them, and the project was not taken up here since: only if it is"
                " to go on here, run `steward resume`, then `steward adopt`, or start it with `steward root`"
            )
    if last is not None and not lease.holds(last, here) and lease.arbiter(config.load(root)):
        return UNHELD
    return None


def arm(root: Path, environ: dict[str, str], agent: str, pid: int) -> list[str]:
    """Start every watcher that wakes the coordinator and does not run for the root `pid` (`claim`) yet, and
    return the names of all: `steward root` before it execs the root's agent, which keeps its pid, and
    `steward adopt` for the session it runs in. Each runs at the root in a session of its own, so no signal of
    the terminal's, nor the end of a Claude root's Monitor, reaches it, and ends with that root. A Codex
    root's (C5, #519) run with `--wake`, never `inbox`, whose waiter would keep Orca from nudging the root
    (C1); a Claude root's with `--parent`, `inbox` too, their lines printed by the relay its one Monitor runs
    (`relay`, #540), which arms again each one that stopped since (`_rearm`). One that still runs for an
    earlier root ends within a tick, and a new one waits for its lock however long that takes, but for one of
    the same root, armed twice as it started, which leaves (`_watch`)."""
    names = [name for name in instances(root) if not (agent == "codex" and name == "inbox")]
    _start(root, environ, not_running(root, names, pid), "--wake" if agent == "codex" else "--parent", pid)
    return names


def _serves(root: Path, name: str, pid: int) -> bool:
    """Whether the lock of `steward watch <name>` names the root `pid` as the one its last holder ran for."""
    with contextlib.suppress(OSError):
        return events.contents(_lock(root, name), top=events.local_dir(root)) == str(pid).encode()
    return False


def _start(root: Path, environ: dict[str, str], names: list[str], flag: str, pid: int) -> None:
    """Start each watcher of `names` for the root `pid` (`arm`), in a session of its own, its stderr its log
    in `local/monitors/` (`<name>.log`), as nothing of the terminal's is read once the agent draws there. One
    that cannot be started keeps no other from it: refused once each was tried, naming those that failed."""
    launcher = [sys.executable, str(dispatch.CHECKOUT / "bin" / "steward"), "--project", str(root), "watch"]
    failed: list[str] = []
    for name in names:
        log_file = cache.monitors_dir(root) / f"{name}.log"
        try:
            with os.fdopen(events.own_file(log_file, "data", top=events.local_dir(root)), "ab") as stderr:
                subprocess.Popen(
                    [*launcher, *name.split(), flag, str(pid)],
                    cwd=root,
                    env=environ,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=stderr,
                    start_new_session=True,
                )
        except ERRORS as error:
            failed += [f"`steward watch {name}` does not start: ", *dispatch.parts(error), "; "]
    if failed:
        raise Refusal(*failed[:-1])


def configure(parser: argparse.ArgumentParser) -> None:
    every = names()
    parser.epilog = f"A running watcher goes on with the tool's new code by itself, its lock in {RENEWED}."
    relays = "relay: a Claude root's one Monitor, printing every line of the watchers armed for that root"
    parser.add_argument(
        "watcher",
        choices=[*every, "relay"],
        help="; ".join([*(f"{name}: {WATCHERS[name].help}" for name in every), relays]),
    )
    parser.add_argument(
        "group", nargs="?", help="the group of checks `checks` runs, as project.toml names it"
    )
    own = [f"{name}: {WATCHERS[name].interval:g}" for name in every if WATCHERS[name].interval != INTERVAL]
    parser.add_argument(
        "--interval",
        type=_interval,
        metavar="<s>",
        help=f"seconds between ticks ({'; '.join(own)}; the others: {INTERVAL:g})",
    )
    armed = parser.add_mutually_exclusive_group()
    armed.add_argument(
        "--wake",
        type=int,
        metavar="<pid>",
        help="deliver each line to the Codex root on Orca, process <pid>, as an inbox entry, and wake it "
        "through its Orca Run; end once that process ends (`steward root` or `adopt` arms it)",
    )
    armed.add_argument(
        "--parent",
        type=int,
        metavar="<pid>",
        help="run for the Claude root, process <pid>, whose relay prints its lines; end once that process "
        "ends (`steward root`, `steward adopt` and the relay arm it)",
    )


def _interval(text: str) -> float:
    try:
        seconds = float(text)
    except ValueError:
        seconds = math.nan
    if not (math.isfinite(seconds) and seconds > 0):  # 0, a negative or NaN would never sleep
        raise argparse.ArgumentTypeError(f"not a number of seconds above 0: {text}")
    return seconds


def run(args: argparse.Namespace) -> int:
    # `ready` foresees the next start, which reads the cwd anew, so it reads it anew too, never this start's
    # (`working_dir`): a cwd removed since refuses that start (`cli._refusal`), which must not take over.
    renewal = _Renewal(os.environ.pop(RENEWED, None), lambda: resolve(args.project, environ, Path.cwd()))
    environ, watcher, parent = dict(os.environ), WATCHERS.get(args.watcher), args.wake or args.parent
    if watcher is None and (args.group or parent):
        takes = "takes no group, --wake or --parent"
    elif watcher and watcher.grouped != bool(args.group):
        takes = "takes the group of checks it runs" if watcher.grouped else "takes no group"
    else:
        takes = None
    if takes:
        print(f"steward watch: usage error: `steward watch {args.watcher}` {takes}", file=sys.stderr)
        return 2

    ended = process.ends(parent) if parent else None  # the root that armed it has ended
    if ended and ended():
        return 0
    try:
        root = resolve(args.project, environ, working_dir()).root
        if watcher is None:
            return relay(root, environ, args.interval or RELAYED, renewal)
        interval = args.interval or watcher.interval
        agent = "codex" if args.wake else "claude" if args.parent else None
        return _watch(root, args.watcher, args.group, interval, environ, ended, agent, renewal, parent or 0)
    except ERRORS as error:  # a refusal may name what a lane or Orca wrote
        print(
            log.inert(f"steward watch {args.watcher}: {log.recordable(*dispatch.parts(error))}"),
            file=sys.stderr,
        )
        return 1


@contextlib.contextmanager
def locked(
    path: Path,
    *,
    top: Path,
    cause: str,
    timeout: float | None = None,
    shared: bool = False,
    until: Callable[[], bool] = lambda: False,
) -> Iterator[int]:
    """Hold an exclusive lock on `path`, below `top` (`events.own_file`), or a `shared` one, and yield its
    descriptor, never 0 (`flocked`); with a `timeout`, yields 0 when another still holds it after that many
    seconds, or once `until`. Every lock steward takes is taken here, and a lock the system refuses takes the
    one form (`refused`), so every command and watcher that prints it gives steward's `cause` first; a planted
    or linked file's refusal, steward's own, stays the OSError it is."""
    try:
        descriptor = events.own_file(path, "lock", top=top)
    except OSError as error:
        if error.errno is None:
            raise
        raise Refusal(*refused(cause, top, error)) from None
    with flocked(descriptor, timeout=timeout, shared=shared, until=until) as held:
        yield held


@contextlib.contextmanager
def flocked(
    descriptor: int,
    *,
    timeout: float | None = None,
    shared: bool = False,
    until: Callable[[], bool] = lambda: False,
) -> Iterator[int]:
    """`locked`, on the open file or directory `descriptor`, which it closes as the block is left."""
    try:
        if not descriptor:  # stdin is closed, so the file took its number, which would read as not held
            descriptor = os.dup(0)
            os.close(0)
        deadline = time.monotonic() + (timeout or 0)
        while True:
            try:
                mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
                fcntl.flock(descriptor, mode | (0 if timeout is None else fcntl.LOCK_NB))
                break
            except BlockingIOError:
                if time.monotonic() >= deadline or until():
                    yield 0
                    return
                time.sleep(0.02)
        yield descriptor
    finally:
        os.close(descriptor)


def refused(cause: str, top: Path, error: OSError) -> tuple[str, ...]:
    """Why a lock or a file below `top`, the root's `local/` or the registry's directory (`locked`, `held`),
    refused for `error`, in the one form (`Marked`): steward's `cause`, then, when the owner's bits back clear
    it (`restorable`), them as its step (`Denied`), and only then the system's words behind their marker.
    Any other errno, macOS privacy's EPERM too, gets no step, as no bit of the owner's clears it (#440).
    The step names `top`, or, when the system lets steward reach no `top` (one it could not make, or one in a
    directory it cannot search), the nearest directory above it that it can reach, whose bits refused, so
    the step recovers. It names that directory only when the owner owns it: one they do not (`/` for a
    config home below a missing `HOME`) no bits of theirs restore, so the step only asks them to check the
    path's permissions. Each caller passes a refusal of steward's own, which names no errno, as it is."""
    if not restorable(error):
        return Marked((cause,)).marked("The system said", Written(str(error)))
    reached = next(directory for directory in (top, *top.parents) if os.path.exists(directory))
    if os.stat(reached).st_uid != os.geteuid():
        step = "; check the permissions on the path the system names and on each directory above it"
        return Marked((cause, step)).marked("The system said", Written(str(error)))
    return Denied((cause,), str(reached)).marked("The system said", Written(str(error)))


def held(path: Path, *, top: Path, cause: str, exclusive: bool = False) -> bool:
    """Whether a process holds the lock on `path` now (`locked`), which the kernel releases however that
    process ends, a kill -9 too; probed `exclusive`ly, a lock held shared (the relay's) counts too. The probe
    only reads, so it writes nothing, even in a lane that may not write there; it holds the lock for an
    instant, so a starting watcher retries it for PROBED seconds before it refuses. Only a regular file is
    probed: a link, a FIFO, a socket or any other file a lane planted there is held by no watcher, as
    `locked` refuses each (`events.own_file`), so it reads as free, never probed through to another file's
    lock (#225), and `now`, `doctor` and the viewer finish (#206). A regular file is probed whatever other
    names it has: its lock is the same under each, and a name added after a watcher took it (a lane's `ln`,
    the owner's `cp -al`) leaves it held, so no pull runs beside it. Its directory is reached from `top`, so
    a link in place of one on the way refuses (`events.beneath`). A probe the system refuses takes
    `locked`'s form (`refused`), steward's `cause` first."""
    try:
        directory = events.beneath(top, path.parent)
        try:
            with events.named(path):
                found = os.lstat(path.name, dir_fd=directory)
        finally:
            os.close(directory)
        if not stat.S_ISREG(found.st_mode):
            return False
        descriptor = events.regular(path, os.O_RDONLY | os.O_NOFOLLOW, top=top)
    except FileNotFoundError:  # nothing ever took it
        return False
    except OSError as error:
        if error.errno is None:
            raise
        raise Refusal(*refused(cause, top, error)) from None
    try:
        fcntl.flock(descriptor, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        return False
    except BlockingIOError:
        return True
    finally:
        os.close(descriptor)


def running(root: Path, name: str) -> bool:
    """Whether this host's `steward watch <name>` runs (`instances`), by the lock it holds while it runs: the
    one test of a live watcher, as no event can record an end a kill -9 makes (#174)."""
    cause = f"steward cannot read the lock of `steward watch {name}`, so it cannot tell whether it runs"
    return held(_lock(root, name), top=events.local_dir(root), cause=cause)


def not_running(root: Path, names: list[str], pid: int | None = None) -> list[str]:
    """The watchers of `names` that do not run (`running`), or not for the root `pid`, to start each: also one
    whose lock steward cannot read, so it keeps no other from its start, and its own log says why."""

    def runs(name: str) -> bool:
        with contextlib.suppress(*ERRORS):
            return running(root, name) and (pid is None or _serves(root, name, pid))
        return False

    return [name for name in names if not runs(name)]


def relaying(root: Path) -> bool:
    """Whether a relay runs on this host, by the lock each holds shared while it runs (`relay`)."""
    cause = "steward cannot read the relay's lock, so it cannot tell whether one runs"
    return held(_lock(root, "relay"), top=events.local_dir(root), cause=cause, exclusive=True)


def _lock(root: Path, name: str) -> Path:
    return cache.monitors_dir(root) / f"{name}.lock"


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


def starts(checkout: Path) -> str | None:
    """Why no watcher may go over to the steward in `checkout`, as it said, or None once its launcher loaded
    every module a watcher runs on and its help named `RENEWED`, by which it takes a hand-over. Told of no
    project, Orca or home of this host's, it reads none. `Later` unless it ran and ended by itself."""
    argv = [sys.executable, str(checkout / "bin" / "steward"), "watch", "--help"]
    how = {"stdin": subprocess.DEVNULL, "stdout": subprocess.PIPE, "stderr": subprocess.STDOUT}
    how["env"] = {"PATH": os.environ.get("PATH", os.defpath), "HOME": str(checkout)}
    try:
        with process.group(argv, cwd=checkout, **how) as child:
            said = child.communicate(timeout=STARTS)[0].decode(errors="replace").strip()
    except (OSError, subprocess.SubprocessError) as error:
        raise Later("the tool's new code could not be tried: ", Written(str(error))) from None
    if child.returncode < 0:
        raise Later(f"the trial of the tool's new code was ended by signal {-child.returncode}")
    if child.returncode:
        return said.rpartition("\n")[2] or f"exit status {child.returncode}"
    return None if RENEWED in said else "it takes no hand-over from a running watcher"


class _Renewal:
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
        self.own = own if events.fits(own := KEPT.get("watcher"), {**cache.MONITOR, "since": float}) else {}

    def lock(self, root: Path, name: str, cause: str, **how) -> contextlib.AbstractContextManager[int]:
        """The lock of the watcher `name`, taken as `how` says (`locked`), or the one handed over."""
        if self.handed is None:
            return locked(_lock(root, name), top=events.local_dir(root), cause=cause, **how)
        return flocked(self.handed, **how)

    def go(self, lock: int, done: Callable[[], bool], rests: Callable[[bool], bool] = bool, **own) -> None:
        """Between two ticks: go over to the tool's code once it is new (`changed`), it passed its trial
        (`starts`), asked here too as a hand may change the checkout, the watcher `rests`, and the code is
        still what was tried, handing over `lock`, `KEPT` and its `own`. Whatever fails on the way, the
        process stays on its code and does all its work: it tries the same code again RETRIED after its last
        trial, and changed code at the next tick. A stop meanwhile takes the signal's default action."""
        code = changed()
        if code and (code != self.judged or time.monotonic() >= self.again):
            self.judged, self.passed = code, False
            with contextlib.suppress(*ERRORS, process.Cancelled):
                self.passed = starts(dispatch.CHECKOUT) is None
            self.again = time.monotonic() + RETRIED
        goes = bool(code) and self.passed  # a change undone holds nothing back
        if not (rests(goes) and goes):
            return
        handlers = {number: signal.getsignal(number) for number in (signal.SIGTERM, signal.SIGINT)}
        process.catch(signal.SIG_DFL, *handlers)
        with contextlib.suppress(*ERRORS):
            if not done():
                self.ready()
                os.ftruncate(lock, 0)
                os.pwrite(lock, repr({**KEPT, "watcher": own}).encode(), 0)
                os.set_inheritable(lock, True)
                environ = {**os.environ, RENEWED: str(lock)}
                if changed() == code:  # last, as it was tried a while ago
                    os.execve(sys.executable, [sys.executable, *sys.orig_argv[1:]], environ)
        os.set_inheritable(lock, False)
        for number, handler in handlers.items():
            signal.signal(number, handler)
        self.passed = False  # until `again`, so what `rests` held back goes on
        rests(False)


def relay(root: Path, environ: dict[str, str], interval: float, renewal: _Renewal | None = None) -> int:
    """`steward watch relay`, the one Monitor a Claude root arms (#540): print each line the watchers of this
    host wrote since the relay's cursor, as each prints it, moving the cursor past it once it is printed and
    flushed, until it is stopped. It prints no START, so a re-arm wakes the root for nothing, and takes no
    watcher's lock, only its own, shared, which doctor probes (`relaying`): a re-arm never refuses, and two
    relays at once only repeat a line, with its subject. As it starts, it arms each watcher of its root that
    does not run (`_rearm`), so a re-arm brings back one that stopped. It starts after its cursor
    (`_relay_start`), and goes on with the tool's new code once that is here (`_Renewal`), which is no start:
    it arms none then, as `steward handoff` may have stopped them."""
    renewal = renewal or _Renewal()
    local, file = events.local_dir(root), cache.monitors_dir(root) / RELAY
    host = renewal.own.get("host") or events.host_id(root, environ, create=True)
    watchers = {f"monitor:{name}": WATCHERS[name] for name in names()}
    kinds = sorted({LINE, *(kind for watcher in watchers.values() for kind in watcher.tags)})
    cause = "steward cannot take the relay's lock, so it does not run"
    stopped = _stopped()  # the Monitor's end: between a line and its cursor, it would repeat that line
    with renewal.lock(root, "relay", cause, shared=True) as lock:
        if renewal.handed is None:
            _attempt("relay", lambda: _rearm(root, environ))
        if not (cursor := renewal.own.get("cursor")):
            cursor = _relay_start(root, host, events.stored(file, (str, str, str), top=local))

        def tick() -> None:
            nonlocal cursor
            for row in _after(root, host, kinds, cursor):
                if stopped():  # the Monitor has ended, maybe before this tick did: no line reaches it now
                    return
                # An event of a watcher's kind by another actor, which a lane may forge: passed over.
                watcher = watchers.get(row["actor"])
                if watcher and (line := _line(root, watcher, row)):
                    print(log.shown(line), flush=True)
                cursor = [row["hlc"], row["host"], row["id"]]
                events.replace(file, json.dumps(cursor), top=local)

        try:
            while not stopped():
                renewal.go(lock, stopped, host=host, cursor=cursor)
                started = time.monotonic()
                _attempt("relay", tick)
                _rest(started, interval, stopped)
        except BrokenPipeError:  # the reader is gone: the relay ends
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
    return 0


def armed(root: Path) -> dict | None:
    """This host's last root (`claim`), while it runs. None once it ended, and for a session `steward root`
    did not start, as `claude --resume` starts one, until it runs `steward adopt`."""
    last = recorded(root)
    return last if last and process.alive(last["pid"], last["started"]) else None


def recorded(root: Path) -> dict | None:
    """This host's last root (`claim`), whether or not it still runs."""
    return events.stored(cache.monitors_dir(root) / ROOT, ARMED, top=events.local_dir(root))


def claude_root(root: Path) -> dict | None:
    """This host's last root while it runs (`armed`), when it is a Claude one, for which alone a relay arms
    the watchers (`_rearm`)."""
    last = armed(root)
    return last if last and last["agent"] == "claude" else None


def _rearm(root: Path, environ: dict[str, str]) -> None:
    """Start each watcher that does not run for this host's last root, while it runs and is a Claude one
    (`claude_root`): one that crashed or stopped since, or a group of checks added since. Each is
    started from a child that ends at once, so it is in no process tree of the relay's, which the end of its
    Monitor ends, and ends with that root (`--parent`). None while `away` says why."""
    if not (armed := claude_root(root)) or away(root, environ):
        return
    if not (down := not_running(root, instances(root))):
        return
    child = os.fork()
    if child == 0:
        try:
            _attempt("relay", lambda: _start(root, environ, down, "--parent", armed["pid"]))
        finally:
            os._exit(0)
    os.waitpid(child, 0)


def _relay_start(root: Path, host: str, cursor: list[str] | None) -> list[str]:
    """Where a relay starts: at its `cursor`, or later at the `root.started` of the root that followed this
    host's last Codex root, as that one's watchers gave each line until then as an inbox entry (C5), or at the
    log's end while it is the last root; never at a Claude root's start, whose relay may have left lines
    unprinted. With no cursor yet, at this host's last `root.started`, else at the log's end, so the history
    of watchers that printed their own lines is never printed again."""
    connection = cache.refresh(root)
    try:
        later = None  # the start of the root that followed the one at hand
        for row in connection.execute(
            "SELECT * FROM events WHERE host = ? AND kind = 'root.started'"
            " ORDER BY hlc DESC, host DESC, id DESC",
            (host,),
        ):
            at = [row["hlc"], row["host"], row["id"]]
            if not cursor:  # none yet: this host's last root
                return at
            if at <= cursor:
                return cursor
            if lanes.event_data(row).get("agent") == "codex":
                cursor = later
                break
            later = at
        if cursor:
            return cursor
        last = connection.execute(
            "SELECT hlc, host, id FROM events ORDER BY hlc DESC, host DESC, id DESC LIMIT 1"
        )
        found = last.fetchone()
    finally:
        connection.close()
    return list(found) if found else ["", "", ""]


def _watch(
    root: Path,
    kind: str,
    group: str | None,
    interval: float,
    environ: dict[str, str],
    ended: Callable[[], bool] | None = None,
    agent: str | None = None,
    renewal: _Renewal | None = None,
    parent: int = 0,
) -> int:
    """Run `steward watch <kind> [<group>]`, the watcher `name` (`instances`), whose events are its kind's
    (`monitor:<kind>`) and, for a grouped one, of its group alone. With `ended`, whether the root that armed
    it (`arm`, `_rearm`) has ended, it ends once that root does, a kill -9 too, and never stops before: it
    waits for its lock however long another holds it, as one armed by that root's predecessor ends within a
    tick, and a leased one waits for the lease, as the root may take it later or lose it for a while, holding
    its lock meanwhile, so it reads as running (#540). It never waits for one of the same root, its `parent`,
    which the lock's file names: armed twice, it would take over from the first once a handoff stops that.
    With `agent` too, that root's, it gives each line to that root (`deliver`) in place of printing it. Gone
    over to the tool's new code (`_Renewal`), it is the same watcher to every reader: no event, no START, and
    its `started_at`, as `doctor.alarm` reads it."""
    renewal = renewal or _Renewal()
    watcher, directory = WATCHERS[kind], cache.monitors_dir(root)
    name = f"{kind} {group}" if group else kind
    runs = f"steward cannot take the lock of `steward watch {name}`, so it does not run"
    owns = watcher.owns(root, group, environ)  # first, so a group it refuses leaves no lock file behind
    asked = time.monotonic()

    def settled() -> bool:
        if ended() or time.monotonic() < asked + PROBED:  # within it, a probe may be what holds the lock
            return ended()
        return _serves(root, name, parent)

    waits = {"timeout": PROBED} if ended is None else {"timeout": math.inf, "until": settled}
    lock = renewal.lock(root, name, runs, **waits)
    armed = (agent, environ) if agent else None
    with lock as alone, owns as owned:
        if ended and ended():  # while it waited for its lock
            return 0
        if not alone:
            raise Refused(f"another `steward watch {name}` runs for this project on this host")
        os.ftruncate(alone, 0)
        os.pwrite(alone, str(parent).encode(), 0)
        said: list[str] = []  # the line said for the last read of the lease that failed or refused (`_holds`)
        kept = renewal.own  # from the code before
        leased = None
        if watcher.leased:
            read = functools.partial(_holds, root, name, environ, said, ended is not None)
            leased = _Lease(read, kept.get("since"), max(interval, INTERVAL))
        file, actor = directory / f"{name}.json", f"monitor:{kind}"
        host = kept.get("host") or events.host_id(root, environ, create=True)
        # none yet, or one written by hand
        earlier = kept if "cursor" in kept else events.stored(file, cache.MONITOR, top=directory.parent) or {}
        beat = clock.iso(clock.now(environ))
        monitor = {"host": host, "pid": os.getpid()}
        monitor |= {"started_at": kept.get("started_at", beat), "last_beat": beat}
        monitor |= {"last_event": earlier.get("last_event"), "cursor": earlier.get("cursor")}
        _save(root, file, monitor)

        def record(kind: str, **data: object) -> None:
            data = {"watcher": name, **data, "cursor": _cursor(monitor)}
            _attempt(
                name,
                lambda: events.append(
                    root, kind, actor=actor, subject=f"monitor:{name}", data=data, environ=environ
                ),
            )

        if renewal.handed is None:
            record("monitor.started", pid=os.getpid())
        stopped = _stopped()

        def done() -> bool:
            return stopped() or bool(ended and ended())

        def rests(leaving: bool) -> bool:  # and never goes over to new code while it reads the lease
            return not (leased and leased.reading()) and watcher.rests(owned, leaving)

        try:
            if renewal.handed is None:
                print(log.shown(f"START {name} {monitor['last_event'] or '-'}"), flush=True)
            while not done():
                renewal.go(alone, done, rests, **monitor, since=leased and leased.since)
                since, pending = None, False
                if leased:  # before the tick's start, so a read due each interval is begun each interval
                    try:
                        since, pending = leased.renewed()
                    except Refused:  # the LEASE line of one started by hand, which ends its runs unjudged
                        watcher.unheld(owned)
                        raise
                    if since is None and not pending:  # the lease is known lost, not merely read long ago
                        watcher.unheld(owned)
                started, ticks = time.monotonic(), not leased or since is not None
                # only a tick that ran, and ran clean, may skip its rest: a skipped or failed one rests,
                # whatever its pull left (#634)
                hastens = (
                    ticks
                    and _attempt(
                        name,
                        lambda: watcher.tick(root, environ, interval, owned, armed),
                        lambda: _emit(root, watcher, actor, group, monitor, file, done, armed),
                    )
                    and watcher.hastens(owned)
                )
                monitor["last_beat"] = clock.iso(clock.now(environ))
                _save(root, file, monitor)
                if not hastens:  # one skipped beside a read in flight is tried again once it answered, so
                    # an interval past `HELD` acts on that answer and not on one an interval older
                    waits = not ticks and pending
                    _rest(started, interval, lambda waits=waits: done() or (waits and not leased.reading()))
        except BrokenPipeError:  # the reader is gone: nothing more can be printed
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        finally:  # information only: a watcher a signal's default action ends records no stop (`running`)
            if leased and leased.reading():  # the read in flight ends at once, at its root's end as at a
                process.cancel()  # stop, so nothing runs unpoliced, nor the next root's watcher waits on it
            if leased and leased.thread:
                leased.thread.join()
            record("monitor.stopped")
        return 0


def _stopped() -> Callable[[], bool]:
    """Whether a SIGTERM or SIGINT came, for a watcher's or the relay's loop, which reads it between ticks: a
    stop raised mid-tick could land inside a write or a cache transaction, between a line and its cursor, or
    be taken for a failed tick and swallowed. A stop also cancels the tick's process group, an Orca call that
    may wait for minutes (the inbox's pull) or a check, so the tick ends at once and records nothing of it."""
    stops: list[int] = []

    def stop(signum: int, frame: object) -> None:
        stops.append(signum)
        process.cancel()

    process.catch(stop, signal.SIGTERM, signal.SIGINT)
    return lambda: bool(stops)


def _rest(started: float, interval: float, done: Callable[[], bool]) -> None:
    """Sleep until `interval` past `started`, the tick's start, so a tick that waited for a change is not
    followed by a sleep, or until `done`."""
    while not done() and time.monotonic() < started + interval:
        time.sleep(min(0.1, interval))


class _Lease:
    """A leased watcher's reads of the lease (`_holds`): one as it starts, then each in a thread of its own,
    never two at once, begun at most once per `INTERVAL`, or per its interval where that is longer (`github`'s
    minute), but once the last answer that found the lease here lapses at the latest, `HELD` after the read
    that gave it, so each tick acts on the last answer, by the same `HELD` rule, and a holder's answer never
    goes past `HELD` with no read begun, where its ticks hasten (the inbox's), nor after a read that failed.
    A slow or hung read (an https ask that waits for its timeout before ssh answers) then never delays a
    tick, nor what a tick polices: the check runner's, every second, enforces each run's timeout and starts
    each check that is due (#663)."""

    def __init__(self, read: Callable[[float | None], float | None], since: float | None, every: float):
        self.read, self.every, self.asked = read, every, time.monotonic()
        self.since = read(since)
        self.thread: threading.Thread | None = None
        self.refused: Refused | None = None

    def renewed(self) -> tuple[float | None, bool]:
        """The last answer (`_holds`), once the next read is begun where it is due, and None past `HELD` after
        it, as a read in flight that long has found nothing yet (#548); and whether it is pending: a read in
        flight may yet renew an answer that found the lease here, as against one that found it gone or a read
        that failed past `HELD`. Whether a read is in flight is taken before the answer, so a read that ends
        between the two is never taken for none. The LEASE line one started by hand read is raised. A read
        with no thread to be had is a read that failed, tried again once the next is due, and `thread` is only
        ever one that started, which a stop joins."""
        if self.refused:
            raise self.refused
        lapses = math.inf if self.since is None else self.since + HELD
        if not self.reading() and time.monotonic() >= min(self.asked + self.every, lapses):
            self.asked = time.monotonic()
            thread = threading.Thread(target=self._read, name="lease read")
            try:
                thread.start()
            except RuntimeError:  # "can't start new thread"
                pass
            else:
                self.thread = thread
        reading, since = self.reading(), self.since
        held = since is not None and time.monotonic() < since + HELD
        return (since if held else None), reading and since is not None

    def reading(self) -> bool:
        return self.thread is not None and self.thread.is_alive()

    def _read(self) -> None:
        try:
            self.since = self.read(self.since)
        except Refused as error:
            self.refused = error


def _holds(
    root: Path, name: str, environ: dict[str, str], said: list[str], armed: bool, since: float | None
) -> float | None:
    """When (`time.monotonic`) the read that last found the lease held here began, or None to skip the tick:
    read from origin as a leased watcher starts and again on its own clock (`_Lease`). On a host that does
    not hold it, one started by hand refuses, or stops, with the LEASE line (`lease.Unheld`), so it polls
    beside the holder's no longer than until that read (DESIGN §6.2), while one a root `armed` skips the tick
    and waits for it, as no one would start it again before the root's restart (#540). A read that fails
    keeps `since` for `HELD` after it, so a watcher that holds the lease does its own work on through a stall
    (#548), while one that lost it unseen (a steal, its own release, a change read and then a fetch or log
    that failed) polls beside the holder's no longer; past it, or before any read found the lease here, it
    skips the tick. A read a stop cuts short keeps `since` too, as it found nothing. Each line, a failure and
    whether it ticks on or skips, is said on stderr once, until a read succeeds (`said`)."""
    from steward import lease  # which imports the cache, which imports this module

    asked = time.monotonic()
    try:
        lease.hold(root, environ)
    except lease.Unheld as error:
        if not armed:
            raise
        since, failure = None, log.recordable(*dispatch.parts(error))
    except process.Cancelled:  # the watcher stops, which says nothing of the lease: no run of its is unheld
        return since
    except ERRORS as error:
        failure = log.recordable(*dispatch.parts(error))
        since = since if since is not None and time.monotonic() < since + HELD else None
    else:
        said.clear()
        return asked
    what = "skipped a tick" if since is None else "ticks on the lease it last read"
    line = log.shown(f"steward watch {name}: {what}: {failure}")
    if said != [line]:
        print(line, file=sys.stderr, flush=True)
        said[:] = [line]
    return since


def _cursor(monitor: dict) -> str | None:
    """The last event the watcher printed, as its start and stop record it: only an id steward makes
    (`events.ID`), as a hand or a lane may write the watcher's file, a few KB long, and its event would then
    need a blob, whose store a lane may have planted (#291)."""
    last = monitor["last_event"]
    return last if last and events.ID.fullmatch(last) else None


def _attempt(name: str, *steps: Callable[[], object]) -> bool:
    """Run the steps of a start, a tick or a stop: a failure is one line on stderr and the watcher runs on,
    the next tick trying again; one several steps meet (the refresh each runs, failing on the same file) is
    one line too. Returns whether none failed."""
    failures: dict[str, None] = {}
    for step in steps:
        try:
            step()
        except BrokenPipeError:  # the reader is gone: the watcher ends
            raise
        except cache.Busy as error:  # the next tick does all this one could not
            failures[f"skipped a tick: {error}"] = None
            break
        except process.Cancelled:  # the watcher stops
            break
        except ERRORS as error:
            failures[log.recordable(*dispatch.parts(error))] = None
    for failure in failures:
        print(log.shown(f"steward watch {name}: {failure}"), file=sys.stderr, flush=True)
    return not failures


def _emit(
    root: Path,
    watcher: Watcher,
    actor: str,
    group: str | None,
    monitor: dict,
    file: Path,
    done: Callable[[], bool],
    armed: Armed | None = None,
) -> None:
    """Print the watcher's events after its cursor, a grouped one's of its group alone, moving the cursor past
    each once it is printed and flushed, or once it is passed over as another group's, so a tick reads only
    the rows logged since the last; `last_event` stays the last printed. Once `done`, it prints nothing more:
    a Monitor's end may come mid-tick, and a line printed after it would reach no one. `armed` by a Codex
    root, it delivers each line to that root (`deliver`) in place of printing it: once it is its inbox entry,
    whose wake only tries, the cursor moves past it; an entry that cannot be logged leaves the cursor before
    it, for the next tick. `armed` by a Claude root, it gives none, as that root's relay prints each event."""
    for row in _after(root, monitor["host"], list(watcher.tags), monitor["cursor"], actor):
        if done():
            return
        at = [row["hlc"], row["host"], row["id"]]
        # Not SQLite's json_extract, which raises on data nested past its limit, as a lane may forge it:
        # `lanes.event_data` never raises. The tick's own save keeps a cursor moved past a row passed over.
        line = None if group and lanes.event_data(row).get("group") != group else _line(root, watcher, row)
        if line is None:
            monitor["cursor"] = at
            continue
        if not armed or armed[0] == "codex":
            deliver(root, line, armed, event=row["id"], actor=actor)
        monitor["cursor"], monitor["last_event"] = at, row["id"]
        _save(root, file, monitor)


def _after(
    root: Path, host: str, kinds: list[str], cursor: list[str] | None, actor: str | None = None
) -> list[sqlite3.Row]:
    """This host's events of `kinds`, of `actor` alone when given, after `cursor`, in the log's order: what
    the watcher (`_emit`) and the relay print."""
    mine = " AND actor = ?" if actor else ""
    connection = cache.refresh(root)
    try:
        return connection.execute(
            f"SELECT * FROM events WHERE host = ?{mine} AND kind IN ({','.join('?' * len(kinds))})"
            " AND (hlc, host, id) > (?, ?, ?) ORDER BY hlc, host, id",
            (host, *([actor] if actor else []), *kinds, *(cursor or ("", "", ""))),
        ).fetchall()
    finally:
        connection.close()


def _line(root: Path, watcher: Watcher, row: sqlite3.Row) -> str | None:
    """The line of a watcher's event, as the watcher (`_emit`) and the relay print it; of a `LINE`, the one
    this host's record holds under its key (`Watcher.lines`), whatever the event says; else None."""
    ident = row["subject"].partition(":")[2]
    if row["kind"] == LINE:
        return watcher.lines(root).get(ident)
    return f"{watcher.tags[row['kind']]} {ident} {row['text'] or ''}" if row["kind"] in watcher.tags else None


def deliver(root: Path, line: str, armed: Armed | None, *, event: str, actor: str) -> None:
    """Give a watcher's `line`, the line of `event`: print it, or `armed` by a root, which names that root's
    agent and this watcher's environment (`_watch`), log it once (`entry`), as nobody reads this watcher's
    stdout: a Codex root's as its inbox entry, which `inbox.wake` wakes it for (C5), a Claude root's as a
    `LINE`, which its relay prints (`relay`, #540)."""
    if armed is None:
        print(log.shown(line), flush=True)
    elif armed[0] == "codex":
        from steward import inbox  # which imports this module

        inbox.wake(root, armed[1], event=event, line=line, actor=actor)
    else:
        entry(root, armed[1], LINE, event=event, line=line, actor=actor)


def entry(root: Path, environ: Mapping[str, str], kind: str, *, event: str, line: str, actor: str) -> str:
    """The id of the `kind` event holding `line`, the line of `event`, logged here unless it is already, so a
    line is logged once however often it is given (`deliver`)."""
    subject = f"line:{event}"
    connection = cache.refresh(root)
    try:
        logged = cache.query(connection, kind=kind, subject=subject)
    finally:
        connection.close()
    if logged:
        return logged[0]["id"]
    return events.append(root, kind, actor=actor, subject=subject, data={"line": line}, environ=environ)["id"]


def _save(root: Path, file: Path, monitor: dict) -> None:
    events.replace(file, json.dumps(monitor), top=events.local_dir(root))


# `steward watch lanes`: STALL, PROMPT, UNSENT, DEAD, UNDELIVERED, UNPUSHED and LOW, and the relaunch of a
# plain lane nothing runs.


@lanes.once()  # the coordinator check of each Orca call reads the launch records once a tick (#490)
def _tick_lanes(root: Path, environ: dict[str, str]) -> None:
    # First, as the calls to Orca below may take minutes
    _told("memory", lambda: _memory(root, environ), None, _UNTOLD)
    now = clock.now(environ)
    connection = cache.refresh(root)
    try:
        ids = [row["id"] for row in connection.execute("SELECT id FROM lanes WHERE status != 'retired'")]
        histories = {lane: cache.query(connection, subject=lanes.subject(lane)) for lane in ids}
        # the heads of the open PRs `watch github` mirrors, of a snapshot still fresh (`stale_at`), by repo
        fresh = "SELECT repo_id, head FROM prs WHERE state = 'OPEN' AND stale_at > ?"
        pushed = {(row["repo_id"], row["head"]) for row in connection.execute(fresh, (clock.iso(now),))}
    finally:
        connection.close()
    backends: dict[str, dispatch.DispatchBackend] = {}  # one per tick, so Orca's worker list is read once
    for lane, rows in histories.items():
        # Any error is the lane's alone: a synced line is foreign input, and one malformed lane must not stop
        # the watcher judging the others.
        try:
            state = lanes.fold(rows)
            if state is None or not lanes.NAME.fullmatch(lane):  # a lane id of a forged lane.started
                continue
            record = lanes.record(root, lane)  # a lane's own backend may be a forged one too
            name = record["backend"] if record else state.started.get("backend") or "plain"
            if name not in backends:
                backends[name] = lanecmd.BACKENDS[name](root, environ)
            _check_lane(root, environ, now.timestamp(), backends[name], state, rows, pushed)
        except cache.Busy:
            raise  # the cache's, not the lane's: every other lane would wait for it too
        except Exception as error:
            say(lane, error)


def _memory(root: Path, environ: dict[str, str]) -> None:
    """LOW once per episode: the host's available memory fell below the floor lane starts leave free
    (`now.floor`), as running lanes grew or anything else did, before the kernel kills something for it. It
    names the lanes of every project that hold most; steward stops none, and says nothing while none runs. The
    episode ends only once a lane may start again, so memory that stays around the floor says it once, and it
    is on file, so a watcher armed again meanwhile does not say it again."""
    from steward import now  # which imports this module

    project = config.load(root)
    available, total = now.host_memory(environ)
    least, source = now.floor(project, total)
    said, local = cache.monitors_dir(root) / LOW, events.local_dir(root)
    if events.stored(said, bool, top=local):
        if now.memory(project, environ)[1] is None:
            events.replace(said, "false", top=local)
    elif available < least and (host := lanes.on_host(root, environ)).live:
        text = f"{available} MiB available on this host, below the floor of {least} MiB ({source}), so no "
        data = {"text": plain.fitted(f"{text}lane starts; {_largest(host)}")}
        events.append(
            root, "host.low", actor="monitor:lanes", subject="host:memory", data=data, environ=environ
        )
        events.replace(said, "true", top=local)


def _largest(host: lanes.OnHost) -> str:
    """The three lanes live on this host, of any project, whose processes hold the most memory."""
    trees = {}
    for root, lane in host.live:
        if tree := (lanes.record(root, lane) or {}).get("worktree"):
            trees[tree] = f"{lane} of {root}"
    try:
        used = process.resident(trees)
    except OSError as error:
        return f"which lanes hold most cannot be told: {log.recordable(*dispatch.parts(error))}"
    most = [f"{trees[tree]} {used[tree]} MiB" for tree in sorted(used, key=used.get, reverse=True)[:3]]
    others = f" (other projects' cannot be told: {host.unread})" if host.unread else ""
    return f"the lanes that hold most: {', '.join(most) or 'none'}{others}"


def say(subject: str, error: Exception, watcher: str = "lanes") -> None:
    """One line on stderr for what a tick met on one subject, a lane or an expectation: a refusal as it reads,
    any other error with its type."""
    if isinstance(error, ERRORS):
        said = dispatch.parts(error)
    else:  # its type is steward's to name; only its arguments are what the error said
        said = (name := type(error).__name__, dispatch.Written(repr(error).removeprefix(name)))
    text = f"steward watch {watcher}: {subject}: {log.recordable(*said)}"
    print(log.shown(text), file=sys.stderr, flush=True)


def _check_lane(
    root, environ, now: float, backend, state: Lane, rows: list, pushed: set[tuple[str, str]]
) -> None:
    def write(kind: str, text: str, **data) -> None:
        lanes.append(root, state.id, kind, {"text": text, **data}, environ, by="monitor:lanes")

    # Every verdict but STALL, and the relaunch, acts on what steward launched here: a lane with no launch
    # record on this host is only judged STALL, from its events.
    record = lanes.record(root, state.id)
    relaunched = record is not None and state.status not in lanes.TERMINAL and _relaunch(root, environ, state)
    if state.status not in lanes.TERMINAL and not relaunched:
        # Decided and written under the lane's lock, on the lane's events as they are now, never as the
        # snapshot had them: an ask, exit, reply, `lane send` or relaunch since is judged as it left the lane
        # (#351), `lane retire` settles the lane under the lock, and a heartbeat the lane wrote since the
        # snapshot (without the lock) is a sign of life, not a STALL. The watcher never waits for that lock: a
        # lane another holds it for, a retire while Orca removes its tree among them, is checked on a later
        # tick (#127).
        with lanes.locked(root, state.id, wait=0) as free:
            if not free:
                return
            rows = lanes.history(root, state.id)
            current = lanes.fold(rows) or state
            life, since = _life(rows)
            last = str(rows[life]["ts"])  # a synced line's may be missing: a ValueError, reported per lane
            quiet = now - datetime.datetime.fromisoformat(last).timestamp()
            record = lanes.record(root, state.id)
            launched = record and record.get("dispatch" if backend.name == "orca" else "supervisor")
            live = current.status in ("starting", "running", "exited")
            # The unread messages no relaunch delivers any more, as each is said once (UNDELIVERED, below).
            told = {
                key
                for row in rows
                if row["kind"] == "lane.undelivered"
                for key in lanes.event_data(row).get("messages") or []  # a list of strs (`events.SHAPES`)
            }
            spent = [
                key
                for message in current.unread()
                if current.deliveries.get(key := message["id"], 0) >= lanes.MAX_DELIVERIES and key not in told
            ][: lanes.BATCH]
            # Whether nothing runs the agent, by the backend's read, never the status: an `asked` lane's agent
            # may run on, and a `running` one's supervisor may have been killed.
            stopped = (
                (live or spent)
                and launched
                and not _told(state.id, lambda: backend.alive(state.id), True, _UNTOLD)
            )
            gone = live and stopped
            # A lane still starting is DEAD only once a later tick finds it gone again (#27).
            judged = gone and (current.status != "starting" or state.id in _GONE)
            (_GONE.add if gone else _GONE.discard)(state.id)
            # A lane may forge its exit's error, or its phase, a few KB long: cut to fit, with no blob, whose
            # store a lane may have planted (#291).
            what = "its Orca worker no longer runs" if backend.name == "orca" else "no process runs it"
            # A plain lane left a reply or message to deliver is relaunched on the next tick, not DEAD first.
            if judged and not _due(record, current) and "lane.dead" not in since:
                write("lane.dead", plain.fitted(f"{what} (", Written(current.exited or current.status), ")"))
            elif not gone and live and quiet >= STALL and "lane.stall" not in since:
                stalled = f"no heartbeat or phase change for {clock.span(quiet)} (phase "
                write("lane.stall", plain.fitted(stalled, Written(current.phase or "-"), ")"))
            # UNDELIVERED once per unread message past MAX_DELIVERIES while nothing runs the agent: no
            # relaunch delivers it any more, refused or unread, so the coordinator is told what to do (#488),
            # and why: the last launch's exit, or that nothing runs it, for one that recorded none.
            if spent and stopped:
                given = f"no relaunch is left to deliver message {', '.join(spent)} ("
                step = f"): fix the cause, then `steward lane send {state.id}` it again, or retire the lane"
                why = Written(current.exited or what)
                write("lane.undelivered", plain.fitted(given, why, step), messages=spent)
            # PROMPT once per wait on an input prompt: an agent that waits sends no sign of life, so STALL
            # alone would say only that, 25 minutes on, and a lane that asked may wait on one too (#332).
            # - A read that finds no wait (False) ends the wait, stamped or not. One that cannot tell (None:
            #   no `agentWait`, a refusal, no answer, a terminal that no longer runs) ends none.
            # - A wait Orca stamps is the one its stamp (`since`) names. One it stamps none for is the one
            #   since the last read that found no wait or a stamped one, or since the lane's last sign of
            #   life. Its key is minted in memory at the first read of it, so a restart during it says it
            #   once more, never not at all.
            # - One PROMPT per wait: the lane's events hold each said wait's key, after a restart too.
            if current.status not in lanes.TERMINAL and launched and not gone:
                shown = _told(state.id, lambda: backend.prompt(state.id), None, _UNSHOWN)
                if shown is False or (shown and shown[0] is not None):
                    _UNSTAMPED.pop(state.id, None)
                if shown:
                    stamp, screen = shown
                    wait = stamp
                    if stamp is None:
                        if _UNSTAMPED.get(state.id, (None,))[0] != rows[life]["id"]:
                            _UNSTAMPED[state.id] = (rows[life]["id"], events.ulid(int(now * 1000)))
                        wait = _UNSTAMPED[state.id][1]
                    said = [lanes.event_data(row).get("wait") for row in rows if row["kind"] == "lane.prompt"]
                    if wait not in said:
                        waits = "its agent waits on an input prompt; its terminal shows: "
                        write("lane.prompt", plain.fitted(waits, screen), wait=wait)
            # UNSENT once: an Orca lane whose prompt holds the brief Orca typed there and never submitted,
            # which only STALL would say, 25 minutes on (#562). Steward presses Enter there once, and only on
            # that draft, never on silence: other text there (an agent slow to its first event, the owner
            # typing) is never pressed. It looks UNSENT seconds after the dispatch, while Orca may still
            # submit it, and until the agent writes, which shows its turn started.
            dispatched = [row["ts"] for row in rows if row["kind"] == "lane.dispatched"][-1:]
            waited = (
                now - datetime.datetime.fromisoformat(str(dispatched[0])).timestamp() if dispatched else 0
            )
            if (
                backend.name == "orca"
                and launched
                and not gone
                and waited >= UNSENT
                and not {row["kind"] for row in rows} & {*lanes.AGENT_KINDS, "lane.unsent"}
                and (draft := _told(state.id, lambda: backend.unsent(state.id), None, _UNREAD))
            ):
                stayed = f"its brief sat unsent in its prompt {clock.span(waited)} after dispatch; steward "
                try:
                    backend.submit(state.id)
                    did, then = ("pressed Enter there once; should no heartbeat follow, read",), "and"
                except Refused as error:
                    did = ("could not press Enter there (", *dispatch.parts(error), "): press it in")
                    then = "or"
                retire = f" {then} retire it (`steward lane retire {state.id}`), then start a new lane. "
                terminal = Written(record["terminal"])
                write(
                    "lane.unsent",
                    plain.fitted(stayed, *did, " terminal ", terminal, retire, "It held: ", draft),
                )
    if record is not None:
        # A git directory git cannot read, a lane's link or one past the walk's bounds (`followed`), which
        # `lane retire` names: said once while it lasts, by the tick, which goes on to the other lanes.
        try:
            _unpushed(root, now, record, rows, write, pushed)
        except Refused:
            if state.id in _UNCHECKED:
                return
            _UNCHECKED.add(state.id)
            raise
        _UNCHECKED.discard(state.id)


def _life(rows: list) -> tuple[int, set[str]]:
    """The index of the lane's last sign of life (the last event of the lane, its supervisor or root, but a
    message to it), and the kinds this watcher wrote since then."""
    life = max(
        (
            index
            for index, row in enumerate(rows)
            if not (row["actor"] or "").startswith("monitor:") and row["kind"] != "lane.message"
        ),
        default=0,
    )
    return life, {row["kind"] for row in rows[life + 1 :]}


def _due(record: dict, state: Lane) -> bool:
    """Whether the watcher relaunches the lane once nothing runs it: it has a reply or message to deliver and
    a session to resume, which only a plain lane's launch record holds."""
    return plain.resumable(record.get("session")) and bool(state.deliverable())


def _relaunch(root: Path, environ: dict[str, str], state: Lane) -> bool:
    """Relaunch a plain lane no supervisor runs that has an unread reply or message (DESIGN §2), so a killed
    supervisor loses nothing. The agent it may have orphaned is ended first: never two writers in one tree.
    What runs, what is stopped and which session resumes are this host's launch record's, never the log's.
    True also while another holds the lane's lock, while the first message to deliver names a blob not here
    yet, or while a supervisor whose new-session timed out may run, until a tick finds out (`plain.resolve`),
    so the lane is left, unjudged, to a later tick. Why it cannot find out is said once while it lasts."""
    record = lanes.record(root, state.id)
    if record is None or record.get("backend") != "plain":
        return False
    if plain.unresolved(record):  # a timed-out new-session's supervisor may run: found out first (#231)
        with lanes.locked(root, state.id, wait=0) as free:
            if free:
                try:
                    plain.resolve(root, state.id, environ)
                except Refused as error:
                    if _UNRESOLVED.get(state.id) != (said := str(error)):
                        _UNRESOLVED[state.id] = said
                        say(state.id, error)
                else:
                    _UNRESOLVED.pop(state.id, None)
        return True
    _say_unstarted(state)
    if not state.deliverable() or _told(state.id, lambda: plain.running(record), True, _UNTOLD):
        return False
    with lanes.locked(root, state.id, wait=0) as free:  # as `lane reply`: decided under the lock
        if not free:
            return True
        state, record = lanes.read(root, state.id), lanes.owned(root, state.id)
        if (
            state.status in lanes.TERMINAL
            or not _due(record, state)
            or _told(state.id, lambda: plain.running(record), True, _UNTOLD)
        ):
            return False
        if state.relaunching:
            # The last relaunch's supervisor ended before it recorded anything (#251): a tmux pane that could
            # not exec it, as for a steward venv or checkout that moved, or a steward that exited or raised
            # first, on either backend. It counts as a relaunch whose spawn refused.
            said = ("the lane's supervisor ended before it recorded anything; the lane's log may say why",)
            if not (state := _unstarted(root, environ, state, said)).deliverable():
                return False
        first = state.deliverable()[0]
        try:
            plain.text_of(root, first["data"].get("text"))
        except blobs.Missing as error:  # it syncs apart from its event (DESIGN §2): held, counting nothing
            if _HELD.get(state.id) != first["id"]:
                _HELD[state.id] = first["id"]
                waits = "its relaunch waits, however long, for message "
                remedy = "'s blob to sync here (retire the lane should it never arrive): "
                say(state.id, Refusal(waits, dispatch.Written(first["id"]), remedy, *dispatch.parts(error)))
            return True
        except (blobs.BlobError, OSError):  # refused: a failed relaunch, which its supervisor counts
            pass
        try:
            plain.spawn(root, state.id, environ, relaunch=True)
        except plain.Unanswered as error:  # a supervisor may still start or run: counted as nothing, found
            say(state.id, error)  # out next tick, and the lane's other checks go on
        except Refused as error:
            # What spawn refuses (on both backends a NUL in the argv of a record main wrote or a log it cannot
            # open; a last supervisor's group it cannot end; in tmux a failed new-session; in the background
            # a supervisor Popen cannot start, as in a worktree that is gone) is a relaunch whose agent could
            # not start, as one whose supervisor could not start it.
            return bool(_unstarted(root, environ, state, dispatch.parts(error)).deliverable())
    return True


def _told(lane: str, check: Callable, unknown, failing: set[str]):
    """`check()`, what one of the lane's checks tells, or `unknown` while it cannot tell: ps fails (#339), or
    Orca refuses, times out or answers what steward does not read (`OrcaBackend._orca`). That is said once
    while it lasts, never on its text, which Orca makes new for each refusal, and the lane's other judgements
    go on: a lane whose agent cannot be told to run is taken to run, neither DEAD nor relaunched, and still
    judged STALL, PROMPT, UNSENT and UNPUSHED."""
    try:
        told = check()
    except (process.Unlisted, Refused, config.ConfigError) as error:
        if lane not in failing:
            failing.add(lane)
            say(lane, error)
        return unknown
    failing.discard(lane)
    return told


def _unstarted(root: Path, environ: dict[str, str], state: Lane, said: tuple[str, ...]) -> Lane:
    """Under the lane lock: write the exit of a relaunch whose agent could not start, which counts toward
    MAX_DELIVERIES, the lane being judged once none is left, and say it once. The lane as it is then."""
    delivered = [message["id"] for message in state.deliverable()[: lanes.BATCH]]
    plain.unstarted(root, state.id, said, environ, by="monitor:lanes", delivered=delivered)
    state = lanes.read(root, state.id)
    _say_unstarted(state)
    return state


def _say_unstarted(state: Lane) -> None:
    """Say once per failed launch, until the lane's next launch, that its agent could not start: on a spawn
    the watcher's relaunch refused, or in a supervisor either backend started (`plain.unstarted`)."""
    if state.unstarted and _UNSTARTED.get(state.id) != state.unstarted[0]:
        _UNSTARTED[state.id], error = state.unstarted
        say(state.id, Refused(error))  # as the lane's events hold it: `Written`


def _unpushed(root: Path, now: float, record: dict, rows: list, write, pushed: set[tuple[str, str]]) -> None:
    """UNPUSHED once per head: the lane's commits no remote has (`dispatch.unpushed`), nor a head of an open
    PR of its repo in a fresh snapshot of `watch github`'s mirror (`pushed`), the oldest past UNPUSHED: a lane
    that pushed by URL leaves its remote-tracking ref behind (#407). Read from those refs and the mirror,
    which a tick can afford, never asking origin: a lane that forges a ref, or points its `commondir` at refs
    of its own (`lane_git`), hides only this alert, never work from a retire, which asks origin, refuses a
    `commondir` that leads elsewhere and counts a ref planted in the git directory."""
    worktree = Path(record["worktree"])
    if not worktree.is_dir():
        return
    # ended with `--`, so a top-level entry named HEAD (`head` where names fold) is never ambiguous (#369)
    revisions = [*dispatch.unpushed(record), "--not", "--remotes", "--"]
    # The mirrored heads go on stdin, each one revision; one this clone does not hold is left out
    # (`--ignore-missing`), never fetched (`lane_git`), so its commits count as not pushed.
    heads = "\n".join(f"^{head}" for repo, head in pushed if repo == record["repo"])
    log = dispatch.lane_git(
        root / "src" / record["repo"],
        record,
        *("log", "--format=%H %ct", "--ignore-missing", "--stdin", *revisions),
        stdin=heads,
    )
    commits = [line.split() for line in log.splitlines()]
    if not commits:
        return
    head, oldest = commits[0][0], min(int(seconds) for _, seconds in commits)
    flagged = {lanes.event_data(row).get("head") for row in rows if row["kind"] == "lane.unpushed"}
    if now - oldest >= UNPUSHED and head not in flagged:
        write(
            "lane.unpushed",
            f"{len(commits)} commits not pushed, the oldest for {clock.span(now - oldest)}",
            head=head,
        )


WATCHERS["lanes"] = Watcher(
    "STALL, PROMPT, UNSENT, DEAD, UNDELIVERED and UNPUSHED lanes, and LOW memory on the host; relaunches a "
    "plain lane with an unread reply that nothing runs",
    {
        "lane.stall": "STALL",
        "lane.prompt": "PROMPT",
        "lane.unsent": "UNSENT",
        "lane.dead": "DEAD",
        "lane.undelivered": "UNDELIVERED",
        "lane.unpushed": "UNPUSHED",
        "host.low": "LOW",
    },
    lambda root, environ, *_: _tick_lanes(root, environ),
)
