"""The agent's socket and the way to it (`secretsocket`): DESIGN's tables are the code's, a folder steward
cannot reach refuses by its cause for every command, a caller the agent's queue or its lock holds off tries
again, and descriptors cut short name the open-file limit only when it is met."""

import contextlib
import errno
import json
import os
import resource
import select
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
import secretfixtures
from helpers import CHECKOUT, TIMEOUT, steward
from secretagentfixtures import unlocked
from secretfixtures import READ, SHAPED, VALUE, configure, kinds, revealed
from systemfixtures import MacSocket, limited

from steward import cli, locks, log, safefiles, secretclient, secretsocket
from steward.refusals import RESTORE, Refusal

# The fixture of secret's tests
vault = secretfixtures.vault


RECEIVED = (
    "refused: not every --file's descriptor reached steward, as its open-file limit (`ulimit -n`) leaves no "
    "room for them; raise that limit or run with fewer descriptors open"
)


@pytest.mark.parametrize(
    "where, refusal",
    [
        (
            "socket.socket.__init__",
            "refused: steward cannot make a socket to reach the agent. The system said: [Errno 24] Too many "
            "open files",
        ),
        (
            "steward.secretsocket.within",
            "refused: steward cannot open the directory it runs in, to come back to it from the agent's "
            "folder. The system said: [Errno 24] Too many open files: '.'",
        ),
        ("socket.recv_fds", RECEIVED),
    ],
    ids=["socket", "cwd", "receive"],
)
def test_at_the_open_file_limit_each_step_to_the_agent_and_back_refuses_as_its_own(
    vault, project, tmp_path, where, refusal
):
    # At the open-file limit, making the socket, opening the working directory to come back to and receiving
    # the agent's descriptors each refuse as their own step, with the system's words (DESIGN §6.5): a refusal
    # imports no module and opens no file to word itself, which the limit would refuse too, since all it
    # needs is loaded before the first step (#417, #425): `socket.recv_fds` imports `array` when called. A
    # fresh `steward`, whose refusals have loaded nothing yet, meets the limit at the step's own call.
    configure(project, "keepassxc")
    run = ["secret", "run", "--file", "T=agents/app/api", "--", "true"]
    with unlocked(project, tmp_path) if where == "socket.recv_fds" else contextlib.nullcontext():
        done = limited("call", where, *run, cwd=project)
    assert (done.returncode, done.stdout, done.stderr) == (1, "", f"steward secret run: {refusal}\n")


def test_design_s_tables_of_the_way_to_the_agent_are_the_ones_the_code_reads():
    # DESIGN §6.5's two tables, of the steps on the way to the agent and of the causes each refuses by, are
    # secretsocket.STEPS and secretsocket.CAUSES, which every refusal on the way reads
    # (`secretsocket.refusal`), so the two cannot drift: a cell of their first columns that differs, or a line
    # more on either side, fails here.
    def rows(header):
        lines = [line.strip() for line in design]
        at = lines.index(header) + 2  # past the header and its rule
        found = []
        while lines[at].startswith("| "):
            found.append(lines[at].removeprefix("| ").removesuffix(" |").split(" | "))
            at += 1
        return found

    def checked(errnos, check):
        named = " or ".join(f"`{each}`" for each in errnos or ()) or "any other errno"
        return check if errnos is None else f"{named}, and {check}" if check else named

    def fixed(fix, said):
        shown = (
            fix if fix == secretsocket.BITS else f"``{fix.format(wait=secretsocket.WAIT)}``" if fix else ""
        )
        return ", then ".join(part for part in (shown, "the system's words" if said else "") if part)

    design = (CHECKOUT / "docs" / "design" / "DESIGN.md").read_text().splitlines()
    words = [
        [name, f"``{said.format(folder='<folder>', socket='<socket>')}``"]
        for name, said in secretsocket.STEPS.items()
    ]
    causes = [
        [
            "every step" if steps == tuple(secretsocket.STEPS) else "; ".join(steps),
            checked(errnos, check),
            fixed(fix, said),
        ]
        for steps, errnos, check, fix, said in secretsocket.CAUSES
    ]
    assert [row[:2] for row in rows("| Step | Its words | What it does |")] == words
    assert [row[:3] for row in rows("| Steps | Checked | Cause and fix | Why they hold | Case |")] == causes


@pytest.mark.parametrize(
    ("argv", "cause"),
    [
        (["run", "--env", "T=agents/app/api", "--", "true"], "a file in its place"),
        (["list", "agents/app"], "a file above it"),
        (["set", "agents/app/api"], "the folder without the owner's bits"),
        (["get", "agents/app/api", "--to-file", "out"], "the folder without the owner's bits"),
        (["show", "agents/app/api", "--reveal"], "a file in its place"),
    ],
    ids=["run", "list", "set", "get", "show"],
)
def test_every_command_that_asks_the_agent_refuses_a_folder_it_cannot_reach_by_its_cause(
    vault, project, argv, cause
):
    # The agent's socket is in `local/secret/`. Where a caller cannot reach that folder, each command that
    # asks the agent refuses by the cause with its fix, as lock and unlock do, before any event and any read,
    # never with the system's error alone: a file in its place or in place of `local/` (ENOTDIR), and the
    # folder's own permission bits (EACCES) in a lock's form, the owner's bits back on `local/`. Each step's
    # every cause is a case of the table row (`test_each_step_to_the_agent_refuses_by_only_the_cause_...`).
    configure(project, "keepassxc")
    local, folder = project / "local", project / "local" / "secret"
    reached = f"refused: steward cannot reach {folder}, the agent's folder"
    refusal = {
        "a file in its place": f"{reached}: it, or a folder above it, is not a directory; move that away, "
        "and steward makes the folder anew",
        "the folder without the owner's bits": f"{reached}; make {local}{RESTORE}. The system said: "
        f"[Errno 13] Permission denied: '{folder}'",
    }
    refusal["a file above it"] = refusal["a file in its place"]
    local.mkdir(exist_ok=True)
    moved = project / "local-moved"
    if cause == "a file in its place":
        folder.write_text("")
    if cause == "a file above it":
        local.rename(moved)
        local.write_text("")
    if cause == "the folder without the owner's bits":
        folder.mkdir(mode=0)
    try:
        if argv[0] == "show":
            status, _, err = revealed(project)
        else:
            done = steward("secret", *argv, cwd=project, stdin=SHAPED)
            status, err = done.returncode, done.stderr
    finally:  # what the row changed, back
        if cause == "a file above it":
            local.unlink()
            moved.rename(local)
        if cause == "the folder without the owner's bits":
            folder.chmod(0o700)
    assert (status, err) == (1, f"steward secret {argv[0]}: {refusal[cause]}\n")
    assert not vault.exists() and not (project / "out").exists()
    assert not any(event["kind"].startswith("secret.") for event in kinds(project))


@pytest.mark.parametrize("cut", ["Linux", "macOS, faked: EMFILE", "macOS, faked: EMSGSIZE", "room, faked"])
def test_descriptors_cut_short_name_the_open_file_limit_only_when_it_is_met(
    vault, project, tmp_path, monkeypatch, capfd, cut
):
    # The system hands over the agent's descriptors only while the caller has room for them: at its open-file
    # limit some never arrive, which the caller is told by that reason, never to lock and unlock again, and
    # each one that came is closed. Linux hands over those that fit and sets MSG_CTRUNC; macOS closes them all
    # and fails the receive, with EMFILE on 27.2.1 or EMSGSIZE (XNU's unp_externalize), faked here. The limit
    # is lowered once the answer waits, to leave room for one file of the two, then to descriptor 0 alone, so
    # one the test process closes meanwhile makes no room (#792). The limit is named only when steward then
    # meets it: descriptors cut short with room for them all, as a security module that refuses them gives
    # (MSG_CTRUNC faked, the limit left as it is), are refused as the receive and its flag, with no cause and
    # no fix. The exec is never reached, so it runs in-process.
    configure(project, "keepassxc")
    received, came = socket.recv_fds, []
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)

    def refused(*args):
        if cut != "room, faked":
            select.select([args[0]], [], [], args[0].gettimeout())
            free = os.dup(2)
            os.close(free)
            resource.setrlimit(resource.RLIMIT_NOFILE, (free + 1, hard))
        try:
            chunk, given, flags, address = received(*args)
        finally:
            if cut != "room, faked":
                resource.setrlimit(resource.RLIMIT_NOFILE, (1, hard))
        came.extend(given)
        if cut == "Linux":
            return chunk, given, flags, address
        for fd in given:
            os.close(fd)
        if cut.startswith("macOS"):
            number = getattr(errno, cut.rpartition(" ")[2])
            raise OSError(number, os.strerror(number))
        return chunk, [], flags | socket.MSG_CTRUNC, address

    monkeypatch.setattr(socket, "recv_fds", refused)
    with unlocked(project, tmp_path):
        try:
            ran = cli.main(
                ["secret", "run", "--file", "K=agents/app/api", "--file", "J=agents/app/api", "--", "x"]
            )
            still = []
            for fd in came:
                with contextlib.suppress(OSError):
                    os.fstat(fd)
                    still.append(fd)
        finally:
            resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
    refusal = (
        "refused: not every --file's descriptor reached steward with the agent's answer (MSG_CTRUNC), though "
        "its open-file limit leaves room for them"
        if cut == "room, faked"
        else RECEIVED
    )
    assert (ran, still) == (1, [])
    assert capfd.readouterr() == ("", f"steward secret run: {refusal}\n")


@contextlib.contextmanager
def held_vault(project):
    """The vault's lock held, as a live agent or an unlock at its prompt holds it, and its folder."""
    folder = secretsocket.agent_folder(project)
    with locks.locked(
        folder / secretsocket.LOCK, top=safefiles.local_dir(project), cause="", timeout=0
    ) as held:
        assert held
        yield folder


def test_a_caller_the_agent_s_full_queue_turns_away_tries_again_for_wait_seconds_then_is_refused(
    vault, project, monkeypatch
):
    # The agent takes one connection at a time. Once its listen queue is full, the system refuses the next
    # connect, Linux with EAGAIN: the caller tries again until WAIT seconds have passed, then is refused by
    # that cause with its fix, never the system's error.
    configure(project, "keepassxc")
    monkeypatch.setattr(secretsocket, "WAIT", 2)
    with (
        held_vault(project) as folder,
        socket.socket(socket.AF_UNIX) as agent,
        contextlib.ExitStack() as stack,
    ):
        with secretsocket.within(folder):
            agent.bind(secretsocket.SOCKET)
            agent.listen(0)  # which one connection never accepted fills, on macOS as many as it lets wait
            queued = []
            with contextlib.suppress(BlockingIOError, ConnectionRefusedError):
                while True:
                    queued.append(stack.enter_context(socket.socket(socket.AF_UNIX)))
                    queued[-1].setblocking(False)
                    queued[-1].connect(secretsocket.SOCKET)
        started = time.monotonic()
        with pytest.raises(Refusal) as refused:
            secretclient.asked(project, READ, None)
        waited = time.monotonic() - started
    assert str(refused.value) == (
        "refused: the agent took no connection in 2 seconds, as other callers' requests fill its queue or an "
        "unlock is still at its prompt; try again once those are done, with fewer callers at once"
    )
    assert 2 <= waited < 2 + 5


def test_a_file_at_the_socket_s_name_while_the_vault_s_lock_is_held_is_never_taken_for_a_full_queue_on_macos(
    vault, project, monkeypatch
):
    # A live agent removes no file put in its socket's place. macOS tells such a file from a socket, which no
    # retry changes: the caller is refused at once, with the system's words and no cause (#614). On Linux the
    # two answer alike.
    configure(project, "keepassxc")
    monkeypatch.setattr(socket, "socket", MacSocket)
    monkeypatch.setattr(secretsocket, "WAIT", 2)
    with held_vault(project) as folder:
        (folder / secretsocket.SOCKET).write_text("")
        started = time.monotonic()
        with pytest.raises(Refusal) as refused:
            secretclient.asked(project, READ, None)
        waited = time.monotonic() - started
    assert log.recordable(*refused.value.args) == (
        f"refused: steward cannot connect to {folder / secretsocket.SOCKET}, the agent's socket. "
        f"The system said: [Errno {errno.ENOTSOCK}] {os.strerror(errno.ENOTSOCK)}"
    )
    assert waited < 2


def test_a_caller_refused_while_the_vault_s_lock_is_held_connects_once_the_agent_listens(
    vault, project, monkeypatch
):
    # A socket nothing listens on refuses a connect (ECONNREFUSED), as a killed agent leaves one behind; so
    # does a full queue on macOS (XNU's `unp_connect`). Only the vault's lock tells them apart: while it is
    # held, by an agent or by an unlock at its prompt yet to replace that socket, the caller tries again, and
    # is answered once the agent listens at the socket's name.
    configure(project, "keepassxc")
    looked, held = threading.Event(), locks.held

    def looking(*args, **kwargs):
        looked.set()
        return held(*args, **kwargs)

    monkeypatch.setattr(locks, "held", looking)
    with held_vault(project) as folder, socket.socket(socket.AF_UNIX) as agent, ThreadPoolExecutor() as pool:
        with secretsocket.within(folder), socket.socket(socket.AF_UNIX) as killed:
            killed.bind(secretsocket.SOCKET)  # closed without a listen, as a killed agent's is
            agent.bind("next.sock")
        agent.listen()
        agent.settimeout(TIMEOUT)

        def started():
            assert looked.wait(TIMEOUT), "the caller never found the lock held"
            os.rename(folder / "next.sock", folder / secretsocket.SOCKET)
            with agent.accept()[0] as connection:
                secretsocket.received(connection, time.monotonic() + TIMEOUT)
                connection.sendall(json.dumps({"values": [VALUE]}).encode())

        served = pool.submit(started)
        assert secretclient.asked(project, READ, None) == {"values": [VALUE], "files": []}
        served.result()
