"""Process identity (DESIGN §2): a PID counts as a lane's process only while its start time still matches.

A PID is reused once its process ends, so steward records the start time beside it and checks both before
every liveness check and every signal; a reused PID is treated as gone and never signalled. Before a signal it
also checks the command line, so even a PID and start time that match are signalled only while they still run
what steward started, or no program at all, as a leader in its exit window. A group whose leader is gone is
signalled only through a member steward can identify as the lane's (`stop_group`), never by its number alone.

Each child steward waits on that may block (a git on a repository, an Orca CLI call, a tmux call, an
expectation's check) runs in a process group of its own (`group`), which ends with the call however steward
leaves it: an exception, a signal (`leave`), a watcher's stop (`cancel`).
"""

from __future__ import annotations

import calendar
import contextlib
import fcntl
import functools
import os
import re
import select
import selectors
import signal
import subprocess
import sys
import termios
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path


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
    days, _, age = _ps("-o", "etime=", "-p", str(pid)).strip().rpartition("-")
    seconds = int(days or 0) * 86400
    for place, part in enumerate(reversed(age.split(":"))):
        seconds += int(part) * 60**place
    return time.time() - seconds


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
    (`events.within`), by its PID and command line, but this one and the shells that ran it; then the
    processes above this one it looked at to tell those shells (`_launchers`), the same way, so a refusal says
    what it left out. Unlisted, or any other OSError, when the list cannot be made, never "none": every
    process has a working directory, so a list without this one's is no list."""
    from steward.events import within  # which imports this module, through project

    found = cwds()
    if os.getpid() not in found:
        raise Unlisted("the list of working directories does not hold steward's own")
    launchers = _launchers()
    mine = {os.getpid(), *(pid for pid, said in launchers if _shell(said))}
    return [
        (pid, command(pid) or "?")
        for pid, cwd in sorted(found.items())
        if pid not in mine and within(cwd, top)
    ], launchers


def resident(tops: Iterable[str]) -> dict[str, int]:
    """The memory, in MiB, resident in the processes at work in each directory of `tops` that has any: each
    whose working directory is that one or below it, and all it started, wherever those work. A page several
    share counts in each, so it is the most they hold. Unlisted when the processes cannot be listed."""
    from steward.events import within  # which imports this module, through project

    tops, at_work, used = list(tops), cwds(), {}
    rows = (map(int, line.split()) for line in _ps("-A", "-o", "pid=,ppid=,rss=").splitlines())
    listed = {pid: (parent, kib) for pid, parent, kib in rows}

    @functools.cache
    def at(pid: int) -> str | None:
        if pid not in listed:
            return None
        own = (top for top in tops if pid in at_work and within(at_work[pid], top))
        return next(own, None) or at(listed[pid][0])

    for pid, (_, kib) in listed.items():
        if top := at(pid):
            used[top] = used.get(top, 0) + kib
    return {top: kib // 1024 for top, kib in used.items()}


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
    start time, and whose command line holds every part of `runs` or reads empty (a leader in its exit window
    runs no program: its memory is released before it is a zombie, #337); or, its leader gone, one with a
    living member that started no earlier than the recorded start and whose environment holds `marker`, an
    entry steward gave the leader and everything it starts. A group known only by its number, as one whose
    leader is gone and whose number another group took since, is not identified: Unidentified, and nothing is
    signalled. A live PID with a start time other than the recorded one means nothing of the recorded group
    is left: a PID is not handed out again while a group of its number exists. The group is ended only once
    no live process is left in it within REAP_WAIT seconds of the SIGKILL; else Remains. Unlisted when ps
    cannot tell what runs, never "nothing left" or "ended" (#339). PermissionError when killpg refuses, as
    for a group whose every process is another user's.
    """
    leads = alive(pid, started)
    if leads and (shown := command(pid)) and not all(part in shown for part in runs):
        raise Unidentified  # not what steward started there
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


REAP_WAIT = 2.0  # seconds steward waits for a killed group's leader to be reaped
SHELLS = frozenset({"sh", "bash", "dash", "zsh", "ksh", "fish", "tcsh", "csh"})  # by `_shell`'s reading
TICK = 0.05  # seconds at most between `Leader.communicate`'s looks for its leader's exit


class Cancelled(BaseException):
    """What a group did after `cancel` is no result, so nothing records it: a BaseException, as
    KeyboardInterrupt is, so no handler of a failed call takes it for one."""


@contextlib.contextmanager
def group(
    argv: list[str],
    starting: Callable[[], contextlib.AbstractContextManager] = lambda: STARTING,
    **options,
) -> Iterator[subprocess.Popen]:
    """Run `argv` (with Popen's `options`) as the leader of a session and process group of its own for the
    block, started within `starting` alone: `STARTING`, or `dispatch.bounded`, which holds it as it sets the
    limits a git keeps, so no other start, on any thread, keeps them too (a check's beside a watcher's lease
    read, #663). However the block is left (its end, an exception, a signal `leave` takes, `cancel`), the
    group of a call that never finished (a leader the block has not reaped, or one whose `communicate` has not
    returned) is SIGKILLed whole and its leader then reaped within REAP_WAIT seconds, never by draining its
    pipes, which a process that left the group (a transport's `setsid` child) may hold open as long as it
    lives; `leave` and `cancel` kill it at once, and the block's end reaps it. The group of a call that
    finished is not signalled here: `Leader.communicate` has killed it whole if anything still held the call's
    output, or else left it alone (git's credential cache, a daemon that closed that output). After `cancel`,
    whatever the block raised or returned, it raises Cancelled."""
    global _held
    child, main = None, threading.current_thread() is threading.main_thread()  # where `leave` acts
    if main:
        _held = []
    try:
        try:
            with starting():
                child = Leader(argv, start_new_session=True, **options)
            _running.add(child)
        finally:  # a signal that landed while the leader started acts now that `leave` can end it
            if main:
                held, _held = _held, None
                if held:
                    leave(held[0], None)
        if cancelled:
            raise Cancelled
        yield child
    finally:
        if child is not None:
            _kill(child)
            with contextlib.suppress(subprocess.TimeoutExpired):
                child.wait(REAP_WAIT)
            for pipe in (child.stdin, child.stdout, child.stderr):
                if pipe:
                    pipe.close()
            _running.discard(child)
        if cancelled:  # a call `cancel` cut short may still time out or fail: no result either way
            raise Cancelled


class Leader(subprocess.Popen):
    """A group's leader (`group`), whose `communicate` returns once the leader has exited, never waiting for
    its output to close, which a process that left the group (a transport's `setsid` child) may hold as long
    as it lives (#134): an answered call returns its answer, and one `cancel` cut short returns within TICK.
    Each turn looks for the exit before anything else, then reads or writes for at most TICK seconds, and
    only then may its timeout end the try. Once the leader has exited, every byte it wrote is in its pipes (a
    writer cannot exit while its write waits), so it reads what each pipe holds then, all of it and no more,
    whatever the clock says: what comes later is another process's. If a pipe has not reached its end then,
    it SIGKILLs the leader's whole group, a member that closed the output too: its leader is not reaped yet,
    so its number is still its group's, never another's. As Popen's, a retried `communicate` loses no output;
    the output is bytes, or, in text mode, text in its pipe's encoding, its newlines as they are."""

    _said: dict | None = None  # each output pipe's reads so far, kept across a retried `communicate`
    _unfinished = False  # from a `communicate`'s start until it returns: `_kill` ends the group meanwhile

    def communicate(self, input: bytes | None = None, timeout: float | None = None) -> tuple:
        self._unfinished = True
        if self._said is None:
            self._said = {pipe: [] for pipe in (self.stdout, self.stderr) if pipe}
            self._input = memoryview(input or b"")
        deadline = None if timeout is None else time.monotonic() + timeout
        with selectors.DefaultSelector() as selector:
            for pipe in self._said:
                if not pipe.closed:
                    selector.register(pipe, selectors.EVENT_READ)
            if self.stdin and not self.stdin.closed:
                if self._input:
                    selector.register(self.stdin, selectors.EVENT_WRITE)
                else:
                    self.stdin.close()
            late = False
            while selector.get_map():
                exited = self.poll() is not None
                if exited:
                    for key in list(selector.get_map().values()):
                        if key.fileobj is self.stdin:  # nothing reads it now
                            selector.unregister(self.stdin)
                            self.stdin.close()
                            continue
                        self._said[key.fileobj].append(held(key.fd))
                    ready = selector.select(0)  # which pipe is at its end
                elif late:
                    raise subprocess.TimeoutExpired(self.args, timeout)
                else:
                    left = None if deadline is None else deadline - time.monotonic()
                    ready = selector.select(TICK if left is None else min(TICK, left))
                for key, _ in ready:
                    if key.fileobj is self.stdin:
                        try:
                            self._input = self._input[os.write(key.fd, self._input[: select.PIPE_BUF]) :]
                        except BrokenPipeError:  # it reads no more
                            self._input = self._input[:0]
                        if not self._input:
                            selector.unregister(self.stdin)
                            self.stdin.close()
                    elif read := os.read(key.fd, 32768):
                        self._said[key.fileobj].append(read)
                    else:
                        selector.unregister(key.fileobj)
                        key.fileobj.close()
                if exited:
                    break
                late = deadline is not None and time.monotonic() >= deadline
            if selector.get_map():  # the leader has exited, and another process holds its output
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(self.pid, signal.SIGKILL)
        self.wait(None if deadline is None else max(0, deadline - time.monotonic()))
        said = {pipe: b"".join(reads) for pipe, reads in self._said.items()}
        if self.text_mode:
            said = {pipe: read.decode(pipe.encoding, pipe.errors) for pipe, read in said.items()}
        self._unfinished = False
        return said.get(self.stdout), said.get(self.stderr)


def held(fd: int) -> bytes:
    """What the pipe `fd` holds now, all of it and no more: once its writer has exited, every byte that
    writer wrote, whatever the clock says (`Leader.communicate`, and the lane supervisor's tee, #330)."""
    waiting = int.from_bytes(fcntl.ioctl(fd, termios.FIONREAD, bytes(4)), sys.byteorder)
    reads = []
    while waiting > 0 and (read := os.read(fd, waiting)):
        reads.append(read)
        waiting -= len(read)
    return b"".join(reads)


def _kill(child: Leader) -> None:
    """SIGKILL the group `child` leads while its call has not finished: while it is not reaped (Popen records
    each reap it makes), or a `communicate` of it has not returned. Until it is reaped, the leader, a
    zombie too, holds its group's number for it, so the kill never reaches another group, and reaches every
    member however the leader ended. It never waits, so a signal handler that
    interrupted the main thread inside Popen's poll or wait never waits for the lock that thread holds."""
    if child.returncode is None or child._unfinished:
        with contextlib.suppress(ProcessLookupError, PermissionError):  # macOS: a group of zombies is EPERM
            os.killpg(child.pid, signal.SIGKILL)


def leave(number: int, frame: object) -> None:
    """`cli.main`'s handler for SIGINT, SIGTERM and SIGHUP: end every group in flight, then go on as without
    it, a Ctrl-C's KeyboardInterrupt or the signal's default action. One that lands while `group` starts a
    leader on the main thread is held until the leader is in its hands; never one while another thread starts
    one (a watcher's lease read, #663), as only the main thread may act on it."""
    if _held is not None:
        _held.append(number)
        return
    for child in list(_running):
        _kill(child)
    if number == signal.SIGINT:
        raise KeyboardInterrupt
    signal.signal(number, signal.SIG_DFL)
    os.kill(os.getpid(), number)


def cancel() -> None:
    """End every group in flight and make every block of `group` raise Cancelled, for a watcher that stops.
    Safe in a signal handler, which is where a watcher calls it."""
    global cancelled
    cancelled = True
    for child in list(_running):
        _kill(child)


def catch(handler: Callable[[int, object], None], *numbers: int) -> None:
    """Install `handler` for each signal of `numbers` the caller does not ignore: one ignored (nohup's
    SIGHUP, a background job's SIGINT) stays ignored."""
    for number in numbers:
        if signal.getsignal(number) != signal.SIG_IGN:
            signal.signal(number, handler)


_running: set[Leader] = set()  # the groups in flight, which `leave` and `cancel` end
STARTING = threading.Lock()  # held by each start of a group (`group`), and by `dispatch.bounded` throughout
_held: list[int] | None = None  # while `group` starts one on the main thread, the signals `leave` holds
cancelled = False
