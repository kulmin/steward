"""Each step on the way to the agent refuses by only the cause its check shows (`secretsocket.CAUSES`), as on
Linux and on macOS."""

import errno
import os
import socket
import stat
from pathlib import Path

import pytest
import secretfixtures
from secretagentfixtures import terminal
from secretfixtures import READ_ONLY, configure, refused_on

from steward import cli, safefiles, secretsocket
from steward.refusals import RESTORE

# The fixture of secret's tests
vault = secretfixtures.vault


STEPS = [
    ("run", "prepare: a link"),
    ("run", "prepare: a link, as Python 3.11 reads it"),
    ("lock", "prepare: read-only"),
    ("unlock", "prepare: a file in its place"),
    ("unlock", "prepare: a file above it"),
    ("lock", "prepare: another user's"),
    ("lock", "prepare: EPERM on the owner's own"),
    ("lock", "prepare: a parent without the owner's bits"),
    ("lock", "prepare: another errno"),
    ("lock", "cwd: unreadable"),
    ("lock", "chdir: absent"),
    ("lock", "chdir: a file in its place"),
    ("lock", "chdir: EPERM"),
    ("lock", "chdir: another user's"),
    ("lock", "chdir: a link"),
    ("lock", "chdir: the folder without the owner's bits"),
    ("lock", "chdir: another errno"),
    ("lock", "connect: absent"),
    ("lock", "connect: EPERM"),
    ("lock", "connect: another errno"),
    ("lock", "come back: unsearchable"),
    ("lock", "come back: another errno"),
    ("lock", "send: another errno"),
    ("lock", "receive: another errno"),
]


def is_dir_311(path):
    """Python 3.11's `Path.is_dir`: an OSError but ENOENT, ENOTDIR, EBADF and ELOOP raises, where 3.14's
    returns False, so a mkdir with `exist_ok` over a link into a folder it cannot search raises EACCES."""
    try:
        return stat.S_ISDIR(path.stat().st_mode)
    except OSError as error:
        if error.errno not in (errno.ENOENT, errno.ENOTDIR, errno.EBADF, errno.ELOOP):
            raise
        return False


@pytest.mark.parametrize(("command", "case"), STEPS, ids=[case for _, case in STEPS])
def test_each_step_to_the_agent_refuses_by_only_the_cause_its_check_shows(
    vault, project, tmp_path, monkeypatch, capfd, command, case
):
    # DESIGN §6.5's table, a case per line: each step on the way to the agent (preparing `local/secret/`,
    # opening the working directory to come back to, the chdir into the folder, the connect, coming back,
    # the send and the receive) refuses by the step and only the cause the code checks, an errno, a link or
    # an owner's uid, with a fix that is safe wherever it is given, never with the system's error alone. An
    # errno the code does not tell apart gives the step and the system's words, no cause and no fix; making
    # the socket and opening the working directory meet one at a real open-file limit
    # (`test_at_the_open_file_limit_...`). Lock meets every step but preparing first, through its ask;
    # unlock prepares before any connect, so it shows the file causes of preparing, and an owner-side
    # `run --file` on Secret Service, in-process, the link's, on this Python and as 3.11's `Path.is_dir`
    # reads it (an EACCES raised where 3.14's gives False). What needs root or a sandbox, or a fault, is
    # faked: an errno (`refused_on`, a socket class), and another user's uid as steward's own; the rest are
    # real.
    configure(project, "secret-service" if command == "run" else "keepassxc")
    local, folder, cwd = project / "local", project / "local" / "secret", project / "dark"
    sock, moved, elsewhere = folder / secretsocket.SOCKET, project / "local-moved", project / "elsewhere"
    chmod = os.chmod  # the row's own, as it may fake the system's
    made = f"refused: steward cannot make {folder} a folder of mode 700"
    reach = f"refused: steward cannot reach {folder}, the agent's folder"
    connect = f"refused: steward cannot connect to {sock}, the agent's socket"
    opened = (
        "refused: steward cannot open the directory it runs in, to come back to it from the agent's folder"
    )
    back = "refused: steward cannot come back from the agent's folder to the directory it runs in"
    searched = "; run this from a directory it can read and search"
    other = ": another user owns it; give it back to yours (`chown`), or remove it, and steward makes it anew"
    file = ": it, or a folder above it, is not a directory; move that away, and steward makes the folder anew"
    denied = f"; make {local}{RESTORE}. The system said: [Errno 13] Permission denied: '{folder}'"
    linked = f": it is a link, so steward does not use it: {safefiles.REMEDY}. It leads to: "
    inner = elsewhere / "inner"
    ruled = (
        ": the system does not permit it (EPERM), which no permission bit or flag gives here, as a sandbox "
        "such as a Codex lane's refuses it; run this outside one, as at the owner's own terminal. The system "
        "said: [Errno 1] Operation not permitted"
    )
    refusals = {
        "prepare: a link": f"{made}{linked}{inner}",
        "prepare: a link, as Python 3.11 reads it": f"{made}{linked}{inner}",
        "prepare: read-only": f"{made}{READ_ONLY}",
        "prepare: a file in its place": f"{made}{file}",
        "prepare: a file above it": f"{made}{file}",
        "prepare: another user's": f"{made}{other}",
        "prepare: EPERM on the owner's own": f"{made}: the system does not permit it (EPERM). The system "
        f"said: [Errno 1] Operation not permitted: '{folder}'",
        "prepare: a parent without the owner's bits": f"{made}{denied}",
        "prepare: another errno": f"{made}. The system said: [Errno 5] Input/output error: '{folder}'",
        "cwd: unreadable": f"{opened}{searched}. The system said: [Errno 13] Permission denied: '.'",
        "chdir: a file in its place": f"{reach}{file}",
        "chdir: EPERM": f"{reach}{ruled}: '{folder}'",
        "chdir: another user's": f"{reach}{other}",
        "chdir: a link": f"{reach}{linked}{elsewhere}",
        "chdir: the folder without the owner's bits": f"{reach}{denied}",
        "chdir: another errno": f"{reach}. The system said: [Errno 5] Input/output error: '{folder}'",
        "connect: EPERM": f"{connect}{ruled}",
        "connect: another errno": f"{connect}. The system said: [Errno 13] Permission denied",
        "come back: unsearchable": f"{back}{searched}. The system said: [Errno 13] Permission denied",
        "come back: another errno": f"{back}. The system said: [Errno 5] Input/output error",
        "send: another errno": "refused: steward cannot send its request to the agent. The system said: "
        f"[Errno {errno.ENOBUFS}] {os.strerror(errno.ENOBUFS)}",
        "receive: another errno": "refused: steward cannot receive the agent's answer. The system said: "
        "[Errno 5] Input/output error",
    }
    local.mkdir(exist_ok=True)
    mode = stat.S_IMODE(local.stat().st_mode)
    step, _, cause = case.partition(": ")
    if step in ("connect", "come back", "send", "receive"):
        folder.mkdir(mode=0o700)
    listener = socket.socket(socket.AF_UNIX)
    if step in ("send", "receive"):  # one that queues the connect, never accepts it
        with secretsocket.within(folder):
            listener.bind(secretsocket.SOCKET)
        listener.listen()

    class Faulty(socket.socket):
        def connect(self, address):
            if case == "connect: EPERM":
                raise PermissionError(errno.EPERM, os.strerror(errno.EPERM))
            super().connect(address)

        def sendall(self, data, *flags):
            if step == "send":
                raise OSError(errno.ENOBUFS, os.strerror(errno.ENOBUFS))
            super().sendall(data, *flags)

        def recv(self, size, *flags):
            if step == "receive":
                raise OSError(errno.EIO, os.strerror(errno.EIO))
            return super().recv(size, *flags)

    chmods = {
        "prepare: read-only": errno.EROFS,
        "prepare: another user's": errno.EPERM,
        "prepare: EPERM on the owner's own": errno.EPERM,
        "prepare: another errno": errno.EIO,
    }
    if case in chmods:
        refused_on(monkeypatch, "chmod", folder, chmods[case])
    if case == "prepare: another user's":
        uid = os.geteuid() + 1
        monkeypatch.setattr(os, "geteuid", lambda: uid)
    if case == "chdir: another user's":  # its owner, as root made it
        lstat = os.lstat

        def foreign(path, *args, **flags):
            found = lstat(path, *args, **flags)
            if str(path) != str(folder):
                return found
            return os.stat_result((*found[:4], found.st_uid + 1, *found[5:10]))

        monkeypatch.setattr(os, "lstat", foreign)
    if cause == "a file in its place":
        folder.write_text("")
    if cause == "a file above it":
        local.rename(moved)
        local.write_text("")
    if cause == "a parent without the owner's bits":
        local.chmod(0o500)
    if case == "cwd: unreadable":
        monkeypatch.setenv("STEWARD_PROJECT", str(project))
        cwd.mkdir(mode=0o300)
        monkeypatch.chdir(cwd)
    if step == "come back":  # its bits taken after the open, which needs them too, or a fault
        refused_on(monkeypatch, "fchdir", None, errno.EACCES if cause == "unsearchable" else errno.EIO)
    if case == "chdir: EPERM":
        refused_on(monkeypatch, "chdir", folder, errno.EPERM)
    if case in ("chdir: another user's", "chdir: the folder without the owner's bits"):
        folder.mkdir(mode=0)
    if case == "chdir: a link":  # to a folder of the owner's that steward cannot search
        elsewhere.mkdir(mode=0)
        folder.symlink_to(elsewhere)
    if step == "prepare" and cause.startswith("a link"):  # into one, which 3.14's `is_dir` reads as none
        inner.mkdir(parents=True)
        elsewhere.chmod(0)
        folder.symlink_to(inner)
    if cause == "a link, as Python 3.11 reads it":
        monkeypatch.setattr(Path, "is_dir", is_dir_311)
    if case == "chdir: another errno":
        refused_on(monkeypatch, "chdir", folder, errno.EIO)
    if case == "connect: another errno":
        with secretsocket.within(folder), socket.socket(socket.AF_UNIX) as killed:
            killed.bind(secretsocket.SOCKET)
        sock.chmod(0)
    monkeypatch.setattr(socket, "socket", Faulty)
    try:
        if command == "unlock":
            with terminal(project, tmp_path, "secret", "unlock", prompt=False) as session:
                assert session.done() == (1, "", f"steward secret unlock: {refusals[case]}\n")
        elif command == "run":
            assert (
                cli.main(["secret", "run", "--file", "K=agents/app/api", "--", "true"]),
                capfd.readouterr(),
            ) == (
                1,
                ("", f"steward secret run: {refusals[case]}\n"),
            )
        elif case in refusals:
            assert (cli.main(["secret", "lock"]), capfd.readouterr()) == (
                1,
                ("", f"steward secret lock: {refusals[case]}\n"),
            )
        else:  # an absent folder or socket holds no agent: none to end
            assert (cli.main(["secret", "lock"]), capfd.readouterr()) == (0, ("", ""))
    finally:  # what the row changed, back
        listener.close()
        if cause == "a file above it":
            local.unlink()
            moved.rename(local)
        chmod(local, mode)
        for each in (elsewhere, folder, cwd):  # what a link leads into first; never through `is_dir`, faked
            if os.path.isdir(each) and not each.is_symlink():
                chmod(each, 0o700)
