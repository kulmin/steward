"""Process identity (DESIGN §2): a PID counts as a lane's process only while its start time still matches.

A PID is reused once its process ends, so steward records the start time beside it and checks both before
every liveness check and every signal; a reused PID is treated as gone and never signalled. Before a signal it
also checks the command line, so even a PID and start time that match are signalled only while they still run
what steward started, or no program at all, as a leader in its exit window. A group whose leader is gone is
signalled only through a member steward can identify as the lane's (`stop_group`), never by its number alone.
"""

from __future__ import annotations

import calendar
import contextlib
import functools
import os
import re
import select
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Collection, Iterable, Iterator
from pathlib import Path

from steward import samefile


def start_time(pid: int) -> str | None:
    """The process's start time, or None when no such process exists: on Linux as the OS reports it, elsewhere
    in seconds since the epoch, read through ps (`_lstart`), Unlisted when ps cannot tell (`_ps`)."""
    if pid <= 0:
        return None
    if sys.platform.startswith("linux"):
        try:
            with open(f"/proc/{pid}/stat", "rb") as file:
                stat = file.read()
        except OSError:
            return None
        # The command name in field 2 may hold spaces and parentheses; the fields after its last `)` do not.
        fields = stat[stat.rfind(b")") + 2 :].split()
        if fields[0] in (b"Z", b"X"):  # field 3, state: ended, not reaped yet (Z) or being reaped (X)
            return None
        return fields[19].decode()  # field 22, starttime: clock ticks after boot
    state = _ps("-o", "stat=", "-p", str(pid)).strip()
    if not state or state.startswith("Z"):
        return None
    at = _lstart(pid)
    return None if at is None else str(at)


def _lstart(pid: int) -> int | None:
    """When the process started, as `time.time` counts, cut to the whole second, or None when no such process
    exists: from ps in the C locale and in UTC, so neither the caller's locale nor its zone changes it."""
    said = _ps("-o", "lstart=", "-p", str(pid), LC_ALL="C", TZ="UTC0").strip()
    return calendar.timegm(time.strptime(said, "%a %b %d %H:%M:%S %Y")) if said else None


def begun(pid: int) -> float:
    """When the running process started, as `time.time` counts, at most a second late and never early: on
    Linux by its age, which ps cuts to whole seconds (`[[days-]hours:]minutes:seconds`); elsewhere by its
    start, which ps cuts too, where macOS's rounds the age, up as well (#614)."""
    if not sys.platform.startswith("linux"):
        if (at := _lstart(pid)) is None:
            raise Unlisted(f"process {pid} has ended")
        return at + 1
    return time.time() - _seconds(_ps("-o", "etime=", "-p", str(pid)).strip())


def _seconds(said: str) -> float:
    """A time as ps writes it, `[[days-]hours:]minutes:seconds`, macOS's CPU time to the hundredth."""
    days, _, rest = said.rpartition("-")
    parts = enumerate(reversed(rest.split(":")))
    return int(days or 0) * 86400 + sum(float(part) * 60**place for place, part in parts)


def command(pid: int) -> str | None:
    """The process's command line, its arguments joined by spaces, or None when no such process exists; off
    Linux, read through ps, Unlisted when ps cannot tell (`_ps`)."""
    if sys.platform.startswith("linux"):
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as file:
                return file.read().replace(b"\0", b" ").decode(errors="replace").strip()
        except OSError:
            return None
    return _ps("-ww", "-o", "command=", "-p", str(pid)).strip() or None  # whole, past the terminal's width


def usage(pids: Collection[int]) -> dict[int, tuple[str, int, str]]:
    """The age of each process of `pids` that still runs, as ps writes it (`[[days-]hours:]minutes:seconds`),
    its memory in MiB and its program's name, as the system cuts it, `?` for a blank one."""
    listed = _ps("-o", "pid=,etime=,rss=,ucomm=", "-p", ",".join(map(str, pids))) if pids else ""
    rows = (line.split(None, 3) for line in listed.splitlines())
    return {
        int(pid): (age, int(kib) // 1024, "".join(program).strip() or "?") for pid, age, kib, *program in rows
    }


def locking(path: Path) -> tuple[int, str] | None:
    """The process that holds the exclusive `flock` on `path`, by its PID and command line, as Linux lists it;
    None where that cannot be told: no such list (macOS), no such lock, or a filesystem whose device the list
    names otherwise (btrfs)."""
    try:
        at, listed = os.stat(path), Path("/proc/locks").read_text()
    except OSError:
        return None
    where = f"{os.major(at.st_dev):02x}:{os.minor(at.st_dev):02x}:{at.st_ino}"
    found = re.search(rf"(?m)^\d+: FLOCK +ADVISORY +WRITE +(\d+) {where} ", listed)
    said = command(int(found[1])) if found else None
    return (int(found[1]), said) if said else None


def inside(top: str) -> tuple[list[tuple[int, str]], list[tuple[int, str]]]:
    """Each process of this user's whose working directory is `top` or below it, by identity
    (`samefile.within`), by its PID and command line, but this one and the shells that ran it; then the
    processes above this one it looked at to tell those shells (`_launchers`), the same way, so a refusal says
    what it left out. Unlisted, or any other OSError, when the list cannot be made, never "none": every
    process has a working directory, so a list without this one's is no list."""
    found = cwds()
    if os.getpid() not in found:
        raise Unlisted("the list of working directories does not hold steward's own")
    launchers = _launchers()
    mine = {os.getpid(), *(pid for pid, said in launchers if _shell(said))}
    return [
        (pid, command(pid) or "?")
        for pid, cwd in sorted(found.items())
        if pid not in mine and samefile.within(cwd, top)
    ], launchers


def resident(tops: Iterable[str]) -> dict[str, int]:
    """The memory, in MiB, resident in the processes at work in each directory of `tops` that has any: each
    whose working directory is that one or below it, and all it started, wherever those work. A page several
    share counts in each, so it is the most they hold. Unlisted when the processes cannot be listed."""
    used: dict[str, int] = {}
    for top, _, kib in _at_work(tops, "rss=").values():
        used[top] = used.get(top, 0) + int(kib)
    return {top: kib // 1024 for top, kib in used.items()}


def started(top: str, agent: str) -> dict[int, float]:
    """The CPU seconds used by each process `agent` started, by PID: every one at work in the directory `top`
    (`_at_work`) but the agent itself, the one run as `agent` with none so run above it."""
    listed = _at_work([top], "time=")
    named = {pid for pid in listed if os.path.basename(((command(pid) or "").split() or [""])[0]) == agent}

    def below(pid: int) -> bool:
        return pid in listed and (pid in named or below(listed[pid][1]))

    return {
        pid: _seconds(cpu) for pid, (_, parent, cpu) in listed.items() if pid not in named or below(parent)
    }


def _at_work(tops: Iterable[str], column: str) -> dict[int, tuple[str, int, str]]:
    """Each process at work in a directory of `tops`, whose working directory is that one or below it, and all
    it started, wherever those work, by PID: that directory, its parent and what ps says in `column`."""
    tops, at_work = list(tops), cwds()
    rows = (line.split(None, 2) for line in _ps("-A", "-o", f"pid=,ppid=,{column}").splitlines())
    listed = {int(pid): (int(parent), said) for pid, parent, said in rows}

    @functools.cache
    def at(pid: int) -> str | None:
        if pid not in listed:
            return None
        own = (top for top in tops if pid in at_work and samefile.within(at_work[pid], top))
        return next(own, None) or at(listed[pid][0])

    return {pid: (top, *each) for pid, each in listed.items() if (top := at(pid))}


def cwds() -> dict[int, str]:
    """Each visible process's working directory by its PID: through Linux's /proc, elsewhere through lsof, as
    macOS has no /proc."""
    found: dict[int, str] = {}
    if sys.platform.startswith("linux"):
        for name in os.listdir("/proc"):
            if name.isdigit():
                with contextlib.suppress(OSError):  # gone since, or another user's
                    found[int(name)] = os.readlink(f"/proc/{name}/cwd")
        return found
    try:  # from `/`, as lsof lists itself too, with the working directory it inherits
        listed = subprocess.run(["lsof", "-d", "cwd", "-Fn"], capture_output=True, cwd="/")
    except OSError as error:
        raise Unlisted(f"lsof cannot run: {error}") from None
    if listed.returncode:
        raise Unlisted(
            listed.stderr.decode(errors="replace").strip() or f"lsof exited with status {listed.returncode}"
        )
    pid = None
    for line in listed.stdout.split(b"\n"):
        if line[:1] == b"p":
            pid = int(line[1:])
        elif line[:1] == b"n" and pid is not None:  # lsof escapes a byte its locale does not print, and `\`
            found[pid] = os.fsdecode(
                re.sub(
                    rb"\\(?:x([0-9a-f]{2})|\\)",
                    lambda escape: bytes.fromhex(escape[1].decode()) if escape[1] else b"\\",
                    line[1:],
                )
            )
    return found


def _launchers() -> list[tuple[int, str]]:
    """The processes above this one that it looks at, its parent first, each by PID and command line: each
    shell directly above it, which ran it and holds no session of its own, then the first ancestor that is no
    shell, where it stops. Neither that one nor any above it is this one's, so a Claude session that runs
    steward through its Bash tool counts as any other process in the root."""
    found = []
    for pid in above():
        found.append((pid, command(pid) or "?"))
        if not _shell(found[-1][1]):
            break
    return found


def _shell(said: str) -> bool:
    """Whether the command line `said` runs a shell, a login shell's leading `-` too."""
    return said.split()[0].rsplit("/", 1)[-1].lstrip("-") in SHELLS


def above() -> Iterator[int]:
    """Each process above this one, its parent first, but for init."""
    pid = os.getppid()
    while pid > 1:
        yield pid
        pid = int(_ps("-o", "ppid=", "-p", str(pid)).strip() or 0)


def below(pid: int, apart: Callable[[int], bool] = lambda pid: False) -> list[int]:
    """Each process below process `pid`, its children first, by the parents ps lists: what it started that
    runs on, its own sessions and groups too; but none at or below a process `apart` holds for."""
    children: dict[int, list[int]] = {}
    for line in _ps("-A", "-o", "pid=,ppid=").splitlines():
        child, parent = map(int, line.split())
        children.setdefault(parent, []).append(child)
    found = [pid]
    for each in found:
        found += [child for child in children.get(each, []) if not apart(child)]
    return found[1:]


def ends(pid: int) -> Callable[[], bool]:
    """A test of whether process `pid`, as it is now, has ended, a kill -9 too: through a pidfd on Linux, a
    kqueue elsewhere, held from now on, so a later process under its reused PID never passes for it, and
    read with no /proc read or ps, so a watcher may ask ten times a second (#540)."""
    try:
        if sys.platform.startswith("linux"):
            descriptor = os.pidfd_open(pid)
            return lambda: bool(select.select([descriptor], [], [], 0)[0])
        queue = select.kqueue()
        queue.control([select.kevent(pid, select.KQ_FILTER_PROC, select.KQ_EV_ADD, select.KQ_NOTE_EXIT)], 0)
    except ProcessLookupError:
        return lambda: True
    seen: list[object] = []  # the kqueue reports the exit once

    def ended() -> bool:
        seen.extend(() if seen else queue.control(None, 1, 0))
        return bool(seen)

    return ended


def alive(pid: int | None, started: str | None) -> bool:
    """Whether the process recorded as (`pid`, `started`) still runs: same PID and same start time. Off Linux,
    a record from before #624 holds the start as ps wrote it in its recorder's locale and zone, so it is
    compared with what ps writes in the caller's, as it was then."""
    if not (pid and started):
        return False
    now = start_time(pid)
    if now and not sys.platform.startswith("linux") and not started.isdigit():
        now = _ps("-o", "lstart=", "-p", str(pid)).strip()
    return now == started


class Unidentified(Exception):
    """A group of the recorded number exists, but steward cannot identify it as the recorded process's: it was
    not signalled."""


class Remains(Exception):
    """A group still holds live processes after steward's signals (one steward may not signal, as another
    user's): their PIDs."""


class Unlisted(OSError):
    """steward cannot list a group's processes, or off Linux read a process's start time or command line, as
    ps is missing or failed: what the system or ps said. An OSError, as a ps that could not run raised before
    #339, so every caller's handler of one still takes it."""


def stop_group(
    pid: int, started: str | None, grace: float = 5.0, *, runs: tuple[str, ...] = (), marker: str = ""
) -> bool:
    """End the process group the recorded process (`pid`, `started`) leads: SIGTERM, then, once the leader has
    ended or `grace` seconds passed, SIGKILL for whatever is left of the group. True once the group is
    ended, False when nothing of it was left to end.

    It signals only a group it identifies as the recorded one's: one the recorded leader still leads, with its
    start time, and whose command line holds every part of `runs` within EXEC_WAIT seconds (one just started
    shows its forker's at first, #814) or reads empty (a leader in its exit window runs no program: its memory
    is released before it is a zombie, #337); or, its leader gone, one with a living member that started no
    earlier than the recorded start and whose environment holds `marker`, an entry steward gave the leader and
    everything it starts. A group known only by its number, as one whose leader is gone and whose number
    another group took since, is not identified: Unidentified, and nothing is
    signalled. A live PID with a start time other than the recorded one means nothing of the recorded group
    is left: a PID is not handed out again while a group of its number exists. The group is ended only once
    no live process is left in it within REAP_WAIT seconds of the SIGKILL; else Remains. Unlisted when ps
    cannot tell what runs, never "nothing left" or "ended" (#339). PermissionError when killpg refuses, as
    for a group whose every process is another user's.
    """
    deadline = time.monotonic() + EXEC_WAIT
    while (leads := alive(pid, started)) and (shown := command(pid)) and not all(p in shown for p in runs):
        if time.monotonic() > deadline:
            raise Unidentified  # not what steward started there
        time.sleep(0.05)
    if not leads:
        if (started and start_time(pid) is not None) or not _members(pid):
            return False  # the PID is another process's now, or nothing of the group is left
        if not _marked(pid, started, marker):
            raise Unidentified
    if not _signalled(pid, signal.SIGTERM):
        return False
    deadline = time.monotonic() + grace
    while alive(pid, started) and time.monotonic() < deadline:
        time.sleep(0.05)
    _signalled(pid, signal.SIGKILL)
    if left := _left(pid):
        raise Remains(left)
    return True


def _signalled(pgid: int, number: int) -> bool:
    """Signal the process group: False when no live process is left in it. EPERM says that every process left
    is another user's, for which it raises: on Linux always, where ps may list none of them (`hidepid`); macOS
    answers it too once each has ended or is exiting (#614), so there only while one is left (`_left`)."""
    try:
        os.killpg(pgid, number)
    except ProcessLookupError:
        return False
    except PermissionError:
        if sys.platform.startswith("linux") or _left(pgid):
            raise
        return False
    return True


def _left(pgid: int) -> list[int]:
    """The group's live processes (`_members`) still there after REAP_WAIT seconds; none once none is."""
    deadline = time.monotonic() + REAP_WAIT
    while (left := _members(pgid)) and time.monotonic() < deadline:
        time.sleep(0.05)
    return left


def _members(pgid: int) -> list[int]:
    """The PIDs of the live processes in the process group, those ended but not reaped yet (Z) aside."""
    rows = (line.split() for line in _ps("-A", "-o", "pid=,pgid=,stat=").splitlines())
    return [int(row[0]) for row in rows if int(row[1]) == pgid and not row[2].startswith("Z")]


def _ps(*options: str, **environ: str) -> str:
    """What ps prints with `options`, run with `environ` beside steward's own, decoded with replacements, as a
    `/proc` read is: under a locale that is not UTF-8, its lstart's month names may not be, and a command line
    or ps's own message may be any bytes.
    Unlisted when ps is missing, cannot run or exits with an error, as its empty output would read as no
    process at all (#339); only a `-p` query's status 1 with nothing on stderr, no such process, reads as its
    empty output: procps and BSD ps exit 1 for their errors too, with a message."""
    try:
        listed = subprocess.run(
            ["ps", *options], env={**os.environ, **environ}, capture_output=True, text=True, errors="replace"
        )
    except OSError as error:
        raise Unlisted(str(error)) from None
    if listed.returncode and not (listed.returncode == 1 and "-p" in options and not listed.stderr.strip()):
        raise Unlisted(listed.stderr.strip() or f"ps exited with status {listed.returncode}")
    return listed.stdout


def _marked(pgid: int, started: str | None, marker: str) -> bool:
    """Whether a live member of the group started no earlier than `started` and holds `marker` in its
    environment. Read through /proc, so never on another system: there steward identifies no leaderless
    group."""
    if not (started and marker and sys.platform.startswith("linux")):
        return False
    for member in _members(pgid):
        try:
            with open(f"/proc/{member}/environ", "rb") as file:
                environ = file.read().split(b"\0")
        except OSError:  # gone since, or another user's
            continue
        begun = start_time(member)
        if begun is not None and int(begun) >= int(started) and os.fsencode(marker) in environ:
            return True
    return False


EXEC_WAIT = 2.0  # seconds steward waits for a process just started to show its own command line
REAP_WAIT = 2.0  # seconds steward waits for a killed group's leader to be reaped
SHELLS = frozenset({"sh", "bash", "dash", "zsh", "ksh", "fish", "tcsh", "csh"})  # by `_shell`'s reading
