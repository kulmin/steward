"""The vault's agent: the process that holds the vault's password and answers each request on its socket
(`serve`), and the steps of its start, by the owner's unlock or from the OS keyring: the checks before any
password (`stdio`, `unplanted`, `openable`), a process no other can read (`hardened`), the socket bound
(`listening`) and its starter's descriptors closed (`unheld`)."""

from __future__ import annotations

import contextlib
import ctypes
import errno
import io
import json
import os
import resource
import select
import signal
import socket
import stat
import struct
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import NoReturn

from steward import keepassxc, renewal, safefiles, secretsocket
from steward.events import EventError
from steward.refusals import Marked, Refusal, Refused, Written, parts

IDLE = 3600  # seconds without an answered request after which the agent ends, suspended time included
WATCH = 2.0  # seconds at most between the agent's looks at its session and its idle time, and for a request

# Seconds before the deadline its caller sends by which the agent ends a request's keepassxc-cli calls, so
# their refusal reaches a caller still waiting: more than a killed group's reap (process.REAP_WAIT) and a send
MARGIN = 5

KDBX = bytes.fromhex("03d9a29a67fb4bb5")  # every KDBX file's first bytes, a public signature

# The idle clock, which counts suspended time: macOS's monotonic clocks stop in sleep, so the wall clock there
_now = (lambda: time.clock_gettime(time.CLOCK_BOOTTIME)) if sys.platform.startswith("linux") else time.time

UNSTARTED = "steward cannot take the vault's lock, so it starts no agent"  # the cause of an agent's start


def stdio() -> None:
    """/dev/null on each closed descriptor of 0-2, before an agent's start opens the vault's lock, its socket
    and a pipe: one of them there, the agent's dup2 onto 0-2 (`serve`) would close."""
    while (null := os.open(os.devnull, os.O_RDWR)) <= 2:
        pass
    os.close(null)


def unheld(*kept: int) -> None:
    """In an agent just forked, in its folder: each descriptor above 2 closed but `kept` and the vault's lock
    (found by its file), so no lock, pipe or file its starter's caller holds, a flock(1) wrapper's lock or a
    watcher's pipe, stays held for the agent's life. `/dev/fd` lists them on Linux and macOS alike."""
    lock = os.stat(secretsocket.LOCK)
    for fd in map(int, os.listdir("/dev/fd")):
        with contextlib.suppress(OSError):  # the listing's own descriptor, closed by now
            if fd > 2 and fd not in kept and not os.path.samestat(os.fstat(fd), lock):
                os.close(fd)


def unplanted(folder: Path) -> None:
    """In the agent's `folder`: refused for anything but a socket at the socket's name, by `lstat` alone
    (`safefiles.planted`), never a bind, so a `lock` meanwhile still finds no socket or a killed agent's."""
    with contextlib.suppress(FileNotFoundError):  # a killed agent's socket goes at the bind
        if not stat.S_ISSOCK(os.lstat(secretsocket.SOCKET).st_mode):
            raise safefiles.planted(folder / secretsocket.SOCKET)


def openable(vault: keepassxc.KeePassXC) -> None:
    """Refused before any password is read for what only keepassxc-cli's exit 1 would show after it, as for a
    wrong password (#423): the vault (`_readable`) and its KDBX signature, then its key file (`_readable`) and
    its size. So a vault without the signature refuses whatever is at the key file's path."""
    fix = "put the vault there"
    with _readable(vault.vault, "vault", fix) as kdbx:
        if kdbx.read(len(KDBX)) != KDBX:  # those bytes alone, never more of the vault
            raise Refusal(f"refused: the vault at {vault.vault} is not a KeePass database; {fix}")
    fix = "copy this machine's key file there, mode 600"
    with _readable(vault.key_file, "key file", fix) as key:
        if not os.fstat(key.fileno()).st_size:  # never a read: the key file is a secret
            raise Refusal(f"refused: the key file at {vault.key_file} is empty; {fix}")


def listening(listener: socket.socket, vault: keepassxc.KeePassXC) -> os.stat_result:
    """In the agent's folder, with the password `vault` holds: its check (`keepassxc-cli ls`, which refuses
    a wrong one, a vault damaged past its signature and a key file that does not load), then a killed agent's
    socket removed and `listener` bound there, mode 600 from the start, and listening. Its stat, by which the
    agent's exit removes that socket and never one put in its place."""
    # A wrong one refuses
    vault.call(["ls"], [], "vault", str(vault.vault), time.monotonic() + secretsocket.WAIT)
    with contextlib.suppress(FileNotFoundError):  # a killed agent's: a live one holds the lock
        os.unlink(secretsocket.SOCKET)
    mask = os.umask(0o177)  # so the socket is mode 600 from the start
    try:
        listener.bind(secretsocket.SOCKET)
    finally:
        os.umask(mask)
    listener.listen()
    return os.stat(secretsocket.SOCKET)


def _readable(path: Path, what: str, fix: str) -> io.FileIO:
    """The vault or its key file at `path`, open unbuffered, so a read takes no more than it asks; else
    refused by its cause where only keepassxc-cli's exit 1 after the prompt would show it, as for a wrong
    password (#423): absent, or no regular file steward can open (`safefiles.regular`), with the system's
    words."""
    try:
        return os.fdopen(safefiles.regular(path, os.O_RDONLY), "rb", buffering=0)
    except FileNotFoundError:
        raise Refusal(f"refused: there is no {what} at {path}; {fix}, then unlock again") from None
    except OSError as error:
        refused = Marked((f"refused: steward cannot open the {what} at {path}",))
        raise Refusal(*refused.marked("The system said", Written(str(error)))) from None


def hardened() -> None:
    """No core dump of this process or the agent, and on Linux no ptrace or /proc/<pid>/mem read of either by
    another process of the owner's uid, such as a lane's: either would hand it the password."""
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    if sys.platform.startswith("linux") and ctypes.CDLL(None, use_errno=True).prctl(4, 0, 0, 0, 0):
        raise OSError(ctypes.get_errno(), "prctl(PR_SET_DUMPABLE, 0) failed")


def serve(
    listener: socket.socket, vault: keepassxc.KeePassXC, bound: os.stat_result, present: Callable[[], bool]
) -> NoReturn:
    """The agent, in its socket's folder: one request at a time until a lock, IDLE seconds without an answered
    request, or `present()` failing: for an unlocked agent, the end of the session it was unlocked in, whose
    leader it watches (a closed terminal or a logout ends it), and for one the OS keyring started, the end of
    the owner's login (`secretstart._login`). Each request has WATCH seconds to arrive whole, and those bounds
    are looked at again before it is read, before each keepassxc-cli read for it, and before it is answered.
    Its keepassxc-cli calls end MARGIN seconds before the deadline its caller sends with it, secretsocket.WAIT
    after the send, or after the accept if that is sooner, so their refusal reaches the caller; a request
    queued behind others until then is refused with no event and no read. One request's failure drops it; any
    other end, a signal's included, goes through one exit, which removes the socket it bound, never one put in
    its place, and takes the password with the process."""
    try:
        for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(number, signal.default_int_handler)
        os.setsid()
        null = os.open(os.devnull, os.O_RDWR)
        for fd in (0, 1, 2):
            os.dup2(null, fd)
        idle = _now() + IDLE

        def live() -> bool:
            return _now() < idle and present()

        while live():
            if not select.select([listener], [], [], WATCH)[0]:
                continue
            try:
                with listener.accept()[0] as connection, contextlib.ExitStack() as held:
                    accepted = time.monotonic()  # the system's clock, as the caller's deadline is
                    if _peer_uid(connection) != os.getuid():
                        continue
                    # With the descriptor of the file `get` made, if any, which the agent closes after it
                    said, given = secretsocket.received(connection, time.monotonic() + WATCH, 1)
                    for fd in given:
                        held.callback(os.close, fd)
                    request = json.loads(said)
                    # Never later than secretsocket.WAIT from the accept: min keeps its first against a NaN
                    # too. A request without a deadline, a lock or one sent before #410, has that bound alone
                    by = (
                        min(
                            accepted + secretsocket.WAIT,
                            float(request.pop("by", accepted + secretsocket.WAIT)),
                        )
                        - MARGIN
                    )
                    if not live():  # its session or idle time ended while the request came
                        break
                    locking = request == {"lock": True}
                    answer = {} if locking else _answer(vault, request, live, by, next(iter(given), None))
                    if not live():  # or during a read, after which none more ran
                        break
                    # Each file's descriptor goes with the answer's first bytes; the agent then closes its own
                    files = answer.pop("files", [])
                    said = json.dumps({**answer, "protocol": secretsocket.PROTOCOL}).encode()
                    fds = [file.fileno() for file in files]
                    connection.settimeout(WATCH)
                    try:
                        sent = socket.send_fds(connection, [said], fds) if fds else 0
                    except OSError as error:  # none of it went: it refuses by the system's reason, if read
                        why = errno.errorcode.get(error.errno, error.errno)
                        refused = f"refused: the agent could not send the files ({why})"
                        answer = {"refused": [(False, refused)]}
                        said, sent = json.dumps({**answer, "protocol": secretsocket.PROTOCOL}).encode(), 0
                    with contextlib.suppress(OSError):  # a peer that left
                        connection.sendall(said[sent:])
                    for file in files:
                        file.close()
                    if locking:
                        break
                    if "refused" not in answer and "version" not in request:  # a look keeps no agent alive
                        idle = _now() + IDLE
            except Exception:  # dropped: accept's failure, a request not whole in time, too long or malformed
                continue
    finally:
        with contextlib.suppress(OSError):
            if os.path.samestat(os.stat(secretsocket.SOCKET), bound):
                os.unlink(secretsocket.SOCKET)
        os._exit(0)


def _answer(
    vault: keepassxc.KeePassXC, request: dict, live: Callable[[], bool], by: float, held: int | None
) -> dict:
    """The vault's answer to `request`, which came with the descriptor `held`, or its refusal: first for a
    protocol other than the agent's (secretsocket.PROTOCOL), as from a steward older than the agent, and
    naming any part it lacks, never in a bare KeyError's words (#664). A version request's is the code the
    agent runs (`renewal._LOADED`). Any other error drops the request (`serve`)."""
    try:
        if request.pop("protocol", None) != secretsocket.PROTOCOL:
            raise Refusal("refused: this steward is older than the vault's agent; run the installed one")
        if time.monotonic() >= by:  # all but its caller's whole wait went on requests it was queued behind
            raise Refusal(
                f"refused: {vault.name} was busy with an earlier request until this one's time ran out; it "
                "may be locked or waiting on a prompt"
            )
        return {"code": renewal._LOADED} if "version" in request else vault.answer(request, live, by, held)
    except (
        Refused,
        EventError,
        OSError,
        ValueError,
        KeyError,
        TypeError,
        subprocess.SubprocessError,
    ) as error:
        said = parts(error)
        if isinstance(error, KeyError):
            said = Marked(("refused: the request lacks a part the agent reads",)).marked(
                "It lacks", Written(str(error.args[0]))
            )
        return {"refused": [(isinstance(part, Written), part) for part in said]}


def _peer_uid(connection: socket.socket) -> int:
    """The uid of the process at the socket's other end, as the kernel tells it."""
    if hasattr(socket, "SO_PEERCRED"):  # Linux: struct ucred {pid, uid, gid}
        return struct.unpack("3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[1]
    # macOS: SOL_LOCAL, LOCAL_PEERCRED: struct xucred {version, uid, ...}
    return struct.unpack_from("2I", connection.getsockopt(0, 1, 76))[1]
