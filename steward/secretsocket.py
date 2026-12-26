"""The vault's agent's socket in `<root>/local/secret/` and the way to it: the folder (`agent_folder`), a
caller's connection (`connected`), each step on the way and the refusal its cause gives (DESIGN §6.5's table:
STEPS, CAUSES and `refusal`), and a message received on the socket at either end (`received`)."""

from __future__ import annotations

import array  # noqa: F401 - socket.recv_fds and send_fds import it late; here, before any step
import contextlib
import errno
import functools
import os
import socket
import stat
import time
from pathlib import Path

# `locks` loads here, before any step: a lock's refusal at the open-file limit (`locks.refused`) can load no
# module to word itself (#417)
from steward import locks, safefiles
from steward.refusals import Marked, Refusal, Written

# What a `keepassxc` read says, before any event and any prompt, when no agent holds the vault
LOCKED = (
    "refused: the vault is locked; the owner unlocks it with `steward secret unlock` at their own terminal"
)

WAIT = 60  # seconds a caller waits for the agent or its lock, and a Secret Service lookup or unlock's check

LIMIT = 1 << 20  # bytes at most of a request or an answer: more than any environment can hold

SOCKET = "agent.sock"  # in <root>/local/secret/
LOCK = "agent.lock"  # beside it, whose flock the agent holds for its life

# DESIGN §6.5's table, the one source of every refusal on the way to the agent (#417). A refusal opens with
# its step's words (STEPS); then come the cause and fix of the first line of CAUSES that holds for the step,
# the errno (None: before the step) and the line's check, then the system's words where the line says so. A
# fix that opens with "refused:" stands alone; LOCKED is no agent; BITS is `locks.refused`'s form; `{wait}` is
# WAIT as it is at the refusal.
STEPS = {
    "socket": "refused: steward cannot make a socket to reach the agent",
    "prepare": "refused: steward cannot make {folder} a folder of mode 700",
    "cwd": "refused: steward cannot open the directory it runs in, to come back to it from the agent's "
    "folder",
    "chdir": "refused: steward cannot reach {folder}, the agent's folder",
    "connect": "refused: steward cannot connect to {socket}, the agent's socket",
    "come back": "refused: steward cannot come back from the agent's folder to the directory it runs in",
    "send": "refused: steward cannot send its request to the agent",
    "receive": "refused: steward cannot receive the agent's answer",
}
LINKED = "`readlink` finds a link there, which the step would read through"
OWNED = "`lstat` shows a directory whose `st_uid` is not steward's"
FREE, HELD = "the vault's lock is free", f"the vault's lock is held once {WAIT} seconds of tries have passed"
BITS = (
    "`locks.refused`'s form: the owner's bits back on `local/`, or the nearest directory of theirs above it, "
    "or, where another user owns that one, the permissions on the path to check"
)
OWNERS = ": another user owns it; give it back to yours (`chown`), or remove it, and steward makes it anew"
UNANSWERED = (
    "refused: the agent gave no answer, as when it ended or another user started it; try again as the user "
    "who unlocked the vault"
)

# What a request and an answer hold, which the agent states in every answer: raised with every change to them,
# so an agent and a caller of two versions never take each other's words for their own. An agent from before
# #664 states none, and a version request reaches it as a read without its lane, which it refuses
PROTOCOL = 1

CAUSES = (  # (steps, errnos or None, check, cause and fix, whether the system's words follow)
    (
        ("prepare", "chdir"),
        None,
        LINKED,
        f": it is a link, so steward does not use it: {safefiles.REMEDY}",
        False,
    ),
    (
        ("prepare",),
        ("EROFS",),
        None,
        ": its file system is read-only here, as a Codex lane's sandbox makes it; run this where it can be "
        "written, as at the owner's own terminal",
        False,
    ),
    (
        ("prepare", "chdir"),
        ("EEXIST", "ENOTDIR"),
        None,
        ": it, or a folder above it, is not a directory; move that away, and steward makes the folder anew",
        False,
    ),
    (("prepare",), ("EACCES", "EPERM"), OWNED, OWNERS, False),
    (("chdir",), ("EACCES",), OWNED, OWNERS, False),
    (
        ("chdir", "connect"),
        ("EPERM",),
        None,
        ": the system does not permit it (EPERM), which no permission bit or flag gives here, as a sandbox "
        "such as a Codex lane's refuses it; run this outside one, as at the owner's own terminal",
        True,
    ),
    (("prepare",), ("EPERM",), None, ": the system does not permit it (EPERM)", True),
    (("prepare", "chdir"), ("EACCES",), None, BITS, True),
    (("cwd", "come back"), ("EACCES",), None, "; run this from a directory it can read and search", True),
    (("chdir", "connect"), ("ENOENT",), None, LOCKED, False),
    (("connect",), ("ECONNREFUSED", "EAGAIN", "ENOTSOCK"), FREE, LOCKED, False),
    (
        ("connect",),
        ("ECONNREFUSED", "EAGAIN"),
        HELD,
        "refused: the agent took no connection in {wait} seconds, as other callers' requests fill its queue "
        "or an unlock is still at its prompt; try again once those are done, with fewer callers at once",
        False,
    ),
    (("send", "receive"), ("ECONNRESET", "EPIPE"), None, UNANSWERED, False),
    (tuple(STEPS), (), None, "", True),  # any other errno, of any step
)


class NoAgent(Refusal):
    """No agent answers at the socket, and none started from the OS keyring: the vault is locked."""


def connected(root: Path) -> socket.socket:
    """A client connected to the agent's socket; NoAgent when none answers. A connection the system refuses
    while the vault's lock is held finds an agent busy, or an unlock at its prompt over a killed agent's
    socket: a full queue of callers refuses with EAGAIN on Linux and, on macOS (XNU's `unp_connect`), with
    ECONNREFUSED, as a socket nothing listens on does, so only the lock tells the two apart. That connection
    is tried again until WAIT seconds have passed (#419). A file of another kind at the socket's name refuses
    the same way on Linux, and on macOS with ENOTSOCK, which no queue gives, so it is never tried again
    (#614). Each step, the socket's making, the chdir that reaches the folder and the connect, refuses by its
    line of CAUSES (`refusal`)."""
    folder, by = root / "local" / "secret", time.monotonic() + WAIT
    while True:
        try:
            client = socket.socket(socket.AF_UNIX)
        except OSError as error:
            raise refusal(folder, "socket", error) from None
        client.settimeout(WAIT)
        try:
            _unlinked(folder, "chdir")
            with within(folder):
                client.connect(SOCKET)
            return client
        except OSError as error:
            refused = error
        except BaseException:
            client.close()
            raise
        client.close()
        line = _cause(folder, "connect", refused)  # one look at the lock per try, which its refusal names
        if line[2] != HELD or time.monotonic() >= by:
            raise refusal(folder, "connect", refused, line=line)
        time.sleep(0.05)


def _cause(folder: Path, step: str, error: OSError | None) -> tuple:
    """The first line of CAUSES that holds for `step` and `error` (None: a link found before the step), its
    check of `folder` made only when the line is reached."""
    name = None if error is None else errno.errorcode.get(error.errno, "")
    looked = "steward cannot look at the vault's lock, so it cannot tell whether the agent runs"
    held = functools.cache(lambda: locks.held(folder / LOCK, top=folder.parent, cause=looked))
    checks = {
        None: lambda: True,
        LINKED: lambda: True,  # which `_unlinked` found
        OWNED: lambda: _foreign(folder),
        FREE: lambda: not held(),
        HELD: held,
    }
    return next(  # the last line holds for every errno of every step
        line
        for line in CAUSES
        if step in line[0]
        and (line[1] is None) == (name is None)
        and (not line[1] or name in line[1])
        and checks[line[2]]()
    )


def _foreign(folder: Path) -> bool:
    """Whether `folder` is a directory another user owns, by `lstat`: never a link's, which `chown`
    follows."""
    with contextlib.suppress(OSError):  # one absent, or out of reach, shows no other owner
        found = os.lstat(folder)
        return stat.S_ISDIR(found.st_mode) and found.st_uid != os.geteuid()
    return False


def refusal(
    folder: Path, step: str, error: OSError | None, target: str = "", line: tuple | None = None
) -> Refusal:
    """`step`'s refusal for `error`, or for the link to `target` found before it, by its `line` of CAUSES
    (DESIGN §6.5's table), found here unless given, on Linux and macOS alike: the step's words, then the
    line's cause and fix, then the system's words where the line says so; NoAgent where it says no agent
    runs."""
    *_, fix, said = line or _cause(folder, step, error)
    if fix == LOCKED:
        return NoAgent(LOCKED)
    words = STEPS[step].format(folder=folder, socket=folder / SOCKET)
    if fix == BITS:
        return Refusal(*locks.refused(words, folder.parent, error))
    fix = fix.format(wait=WAIT)
    refused = Marked((fix if fix.startswith("refused:") else words + fix,))
    refused = refused.marked("It leads to", *((Written(target),) if target else ()))
    return Refusal(*(refused.marked("The system said", Written(str(error))) if said else refused))


def _unlinked(folder: Path, step: str) -> None:
    """Refused (`refusal`) where `folder` is a link, which steward never uses, before `step` reads through
    it: by `readlink`, which never follows it, so on every Python and every target alike."""
    try:
        target = os.readlink(folder)
    except OSError:  # none there, or no link: the step's own errno, if any, refuses
        return
    raise refusal(folder, step, None, target)


def received(connection: socket.socket, deadline: float, files: int = 0) -> tuple[bytes, list[int]]:
    """What the peer sent until it shut its end, up to LIMIT bytes, by `deadline` (time.monotonic's), and the
    descriptors that came with it, `files` at most, each closed at exec: the system drops any more, and any at
    all where `files` is 0. Descriptors the system could not all hand over refuse, those that came closed:
    Linux delivers fewer and sets MSG_CTRUNC, macOS fails the receive (EMFILE, EMSGSIZE; DESIGN §6.5). The
    open-file limit is named as the cause only when `files` descriptors then meet it (EMFILE)."""
    said, fds = b"", []
    try:
        while True:
            if (left := deadline - time.monotonic()) <= 0:
                raise TimeoutError("no whole message came on the agent's socket in time")
            connection.settimeout(left)
            if files > len(fds):
                cut = "MSG_CTRUNC"
                try:
                    chunk, given, flags, _ = socket.recv_fds(connection, 65536, files - len(fds))
                # macOS's way: it delivers none and fails the receive, never MSG_CTRUNC; with EMFILE at the
                # open-file limit, seen on 27.2.1 (#614)
                except OSError as error:
                    if error.errno not in (errno.EMSGSIZE, errno.EMFILE):
                        raise
                    chunk, given, flags, cut = b"", [], socket.MSG_CTRUNC, errno.errorcode[error.errno]
                for fd in given:
                    os.set_inheritable(fd, False)
                fds += given
                if flags & socket.MSG_CTRUNC:
                    for fd in fds:
                        os.close(fd)
                    fds.clear()
                    tried = []
                    try:  # whether the limit leaves room for them all now: any other errno is the receive's
                        while len(tried) < files:
                            tried.append(os.dup(connection.fileno()))
                    except OSError as error:
                        if error.errno != errno.EMFILE:
                            raise
                        raise Refusal(
                            "refused: not every --file's descriptor reached steward, as its open-file limit "
                            "(`ulimit -n`) leaves no room for them; raise that limit or run with fewer "
                            "descriptors open"
                        ) from None
                    finally:
                        for fd in tried:
                            os.close(fd)
                    raise Refusal(
                        f"refused: not every --file's descriptor reached steward with the agent's answer "
                        f"({cut}), though its open-file limit leaves room for them"
                    )
            else:
                chunk = connection.recv(65536)
            if not chunk:
                return said, fds
            said += chunk
            if len(said) > LIMIT:
                raise ValueError(f"over {LIMIT} bytes came on the agent's socket")
    except BaseException:  # a peer's descriptors close with any failure, which the agent outlives
        for fd in fds:
            os.close(fd)
        raise


@contextlib.contextmanager
def within(folder: Path):
    """In `folder` for the block, then back: a unix socket's path holds about 100 bytes at most, which a root
    may pass, so the socket is named relative to its folder. Opening the working directory to come back to,
    the chdir and coming back each refuse as their step (`refusal`)."""
    try:
        back = os.open(".", os.O_RDONLY)
    except OSError as error:
        raise refusal(folder, "cwd", error) from None
    try:
        try:
            os.chdir(folder)
        except OSError as error:
            raise refusal(folder, "chdir", error) from None
        yield
    finally:
        try:
            os.fchdir(back)
        except OSError as error:
            raise refusal(folder, "come back", error) from None
        finally:
            os.close(back)


def agent_folder(root: Path) -> Path:
    """`<root>/local/secret/`, mode 700, one made before by anyone of the owner's uid as well; else refused by
    its line of CAUSES (`refusal`), a link there before the mkdir and the chmod read through it."""
    folder = root / "local" / "secret"
    _unlinked(folder, "prepare")
    try:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(folder, 0o700)
    except OSError as error:
        raise refusal(folder, "prepare", error) from None
    return folder
