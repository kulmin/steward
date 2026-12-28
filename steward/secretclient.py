"""A caller's read or write of vault entries: the values of its reads (`values_of`), through the agent
for keepassxc and through Secret Service otherwise (`SecretService`); a request to the agent (`asked`), which
starts one from the OS keyring where none answers (`reached`) and one anew where the agent runs older code
(#664); `steward secret lock` (`lock`); and whether the agent runs other code than this host's (`stale`), for
`steward watch tool` (`renew`) and doctor's `secret.agent` line (`agent`)."""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import socket
import stat
import time
from pathlib import Path

from steward import (
    config,
    events,
    lanes,
    locks,
    oskeyring,
    renewal,
    safefiles,
    secretrequest,
    secretsocket,
    secretstart,
    secrettool,
)
from steward.config import Config
from steward.refusals import Marked, Refusal, Written, parts

STALE = (
    "refused: the vault's agent runs older steward code, which cannot serve this, and the OS keyring cannot "
    f"start a new one with no prompt; `steward secret lock` ends it, then {oskeyring.UNLOCK}"
)


def values_of(
    root: Path, project: Config, environ: dict[str, str], request: dict, held: int | None = None
) -> list[str]:
    """The values of `request`'s reads, whose entries the caller checked against the prefix, after its one
    event (`secretrequest.logged`): for keepassxc, the agent's, which it writes and reads for the caller's
    lane; else steward's, which it writes before it reads through Secret Service, the password alone. The file
    `get` made, open on `held`, is recorded after the event, by the agent or by steward
    (`secretrequest.recorded`). A read marked `fd` gives the path `/dev/fd/<n>` instead, of a file of mode 600
    that holds the value and that no name on disk reaches (`secretrequest.unnamed_file`), open on an
    inheritable descriptor above 0-2, so one of those closed stays closed for the command. The agent makes it
    in `<root>/local/secret/` and sends it over the socket, so a caller in a lane's sandbox, which may not
    write that folder, never does. With Secret Service steward makes it: there for an owner-side run, which no
    lane may touch, and for a lane's own run in its temp dir, which its sandbox lets it write: `$TMPDIR`, else
    /tmp."""
    lane, filed = (
        secretrequest.caller_lane(root, environ),
        [bool(read.get("fd")) for read in request["reads"]],
    )
    if project.secret_backend == "keepassxc":
        answer = asked(root, {**request, "lane": lane}, environ, filed.count(True), held)
        values, fds = answer["values"], answer["files"]
    else:
        backend = SecretService(project)
        for read in request["reads"]:
            if read["field"].lower() != "password":  # all that `secret-tool lookup` reads
                refused = Marked((f"refused: {backend.name} reads an entry's password only",))
                raise Refusal(*refused.marked("The field", Written(read["field"])))
        files = []
        if any(filed):  # only a read that files a value prepares a folder, an owner-side run's local/secret/
            folder = Path(environ.get("TMPDIR") or "/tmp") if lane else secretsocket.agent_folder(root)
            files = [secretrequest.unnamed_file(folder) for _ in range(filed.count(True))]
        kind, data = secretrequest.logged(request)
        events.append(root, kind, actor=lanes.actor(lane), data=data, environ=environ)
        if "file" in request:
            secretrequest.recorded(root, data["file"], held)
        values, made = [], iter(files)
        for read, fd in zip(request["reads"], filed, strict=True):
            said = backend.read(read["entry"])
            if fd:
                secretrequest.filled(next(made), said)
            else:
                values.append(os.fsdecode(said))
        fds = [file.fileno() for file in files]
    given, sent = iter(values), iter(fds)
    # An inheritable copy, sharing the file's offset, above 0-2
    return [f"/dev/fd/{fcntl.fcntl(next(sent), fcntl.F_DUPFD, 3)}" if fd else next(given) for fd in filed]


def lock(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    """Ask the agent to end, then wait for the lock it holds for its life: success means none holds it. The
    agent is asked first, so a folder that cannot be prepared (`secretsocket.agent_folder`) still lets a live
    one end."""
    with contextlib.suppress(secretsocket.NoAgent):  # none answers: none runs, or an unlock is at its prompt
        asked(root, {"lock": True}, None)
    cause = "steward cannot take the vault's lock, so it cannot tell whether the agent ended"
    with locks.locked(
        secretsocket.agent_folder(root) / secretsocket.LOCK,
        top=safefiles.local_dir(root),
        cause=cause,
        timeout=secretsocket.WAIT,
    ) as free:
        if not free:
            raise Refusal(
                "refused: the agent did not end, or an unlock is still at its prompt; ending the session "
                "it was unlocked in ends it"
            )
    return 0


def stale(root: Path) -> bool:
    """Whether the project's agent runs steward code other than this host's now (`renewal._code`), by its
    answer to a version request, which reads nothing, logs nothing and leaves its idle hour as it was: one
    from before #664 refuses it (`Stale`). False when none answers; any other refusal is raised."""
    try:
        return _answered(root, {"version": True}, None)["code"] != renewal._code()
    except secretsocket.NoAgent:
        return False
    except Stale:
        return True


def renew(root: Path, environ: dict[str, str]) -> None:
    """`steward watch tool`'s, at each tick while it runs this host's code (`renewal.changed`), so it never
    starts an agent on older code: once the project's agent runs other code than this host's (`stale`), as
    after an update, end it and start the next on this code from the OS keyring (`_renewed`). One only the
    owner's unlock starts again runs on, which doctor's `secret.agent` line warns of (`agent`)."""
    project = config.load(root)
    if project.secret_backend != "keepassxc" or renewal.changed() is not None or not stale(root):
        return
    with contextlib.suppress(Stale):
        _renewed(root, environ)


def agent(project: Config) -> tuple[str, ...]:
    """Doctor's `secret.agent` line: WARN while the project's agent runs other code than this host's
    (`stale`), naming `steward secret lock`, or when steward cannot ask it."""
    if project.secret_backend != "keepassxc" or not project.agent_prefix:
        return "OK", "unused: only keepassxc has an agent, while secrets.agent_prefix is set"
    try:
        if not stale(project.root):
            return "OK", "no agent of the vault runs other steward code than this host's"
    except Refusal as error:
        return "WARN", "steward cannot ask the vault's agent which code it runs: ", *parts(error)
    return (
        "WARN",
        f"the vault's agent runs other steward code than this host's, as from before an update; `steward "
        f"secret lock` ends it, then {oskeyring.UNLOCK}",
    )


class SecretService:
    """The freedesktop Secret Service through `secret-tool`, which KeePassXC serves the agent vault's `agents`
    group on: an entry by its `Path` attribute, its password only, since that is all `secret-tool lookup`
    reads. KeePassXC writes `Path` from that exposed group down, `/` for the group itself, so `agents/app/api`
    is `/app/api` there. The owner's desktop session unlocks it, never a prompt of steward's: a lookup
    that a locked item's prompt holds is ended at secretsocket.WAIT seconds, as a request's `keepassxc-cli`
    calls are at the agent's deadline for it (`secretagent.serve`)."""

    name = "secret-tool"

    def __init__(self, project: Config):
        self.path = secrettool.tool_path(self.name, "secret_tool", project.secret_tool)

    def read(self, entry: str) -> bytes:
        """The entry's password, as `secret-tool lookup` printed it, from its pipe (`secrettool.called`)."""
        path = "/" + entry.removeprefix(config.SECRET_GROUP)
        argv, by = [self.path, "lookup", "Path", path], time.monotonic() + secretsocket.WAIT
        return secrettool.called(self.name, argv, b"", "entry", entry, by, "read")


class Stale(Refusal):
    """The agent refused a request in a protocol older than the caller's (secretsocket.PROTOCOL): it runs
    older code."""


def reached(root: Path, environ: dict[str, str]) -> socket.socket:
    """A client connected to the agent; with none, after one started from the OS keyring
    (`secretstart.remembered`)."""
    try:
        return secretsocket.connected(root)
    except secretsocket.NoAgent:
        secretstart.remembered(root, *secretstart.preflight(root, environ))
    return secretsocket.connected(root)


def asked(
    root: Path, request: dict, environ: dict[str, str] | None, files: int = 0, held: int | None = None
) -> dict:
    """The agent's answer to `request` (`_answered`). An agent that refuses it as one of older code (`Stale`)
    is ended and started anew, with the caller's `environ`, where this caller can do both (`_renewed`), and
    asked again; else it runs on, and the caller is refused (#664)."""
    try:
        return _answered(root, request, environ, files, held)
    except Stale:
        if environ is None:
            raise
        _renewed(root, environ)
    return _answered(root, request, environ, files, held)


def _renewed(root: Path, environ: dict[str, str]) -> None:
    """End the project's agent, which runs older code, and start the next from the OS keyring with no prompt,
    as one step that only a caller able to do both takes (#664): the start's pre-flight
    (`secretstart.preflight`) comes before the lock, so a caller that cannot start the next, as one in a Codex
    lane's sandbox or one whose project.toml names no keepassxc-cli, refuses there and leaves the agent
    serving every other lane. What follows the lock is the next agent's own process
    (`secretstart.remembered`): the password's read and check, which only that process may hold, and the bind
    of its socket, the one step a pre-flight could try and does not (DESIGN §6.5). Else Stale naming `lock`,
    where the keyring cannot start one; a start that fails after the lock refuses as `secretstart.remembered`
    does."""
    try:
        startable = secretstart.preflight(root, environ)
    except secretsocket.NoAgent:
        raise Stale(STALE) from None
    lock(root, None, None)
    secretstart.remembered(root, *startable)


def _answered(
    root: Path, request: dict, environ: dict[str, str] | None, files: int = 0, held: int | None = None
) -> dict:
    """The agent's answer to `request`, sent with the descriptor `held` of the file `get` made, or its refusal
    raised; Stale for one in a protocol older than secretsocket.PROTOCOL; NoAgent when none answers and, with
    the caller's `environ`, none starts from the OS keyring (`reached`); a lock's, without, never starts one.
    Never a prompt. Its `files` holds the descriptors the agent sent with it, closed at exec, which must be
    `files` regular files that no name on disk reaches: an agent unlocked before #377 sends none."""
    with secretsocket.connected(root) if environ is None else reached(root, environ) as client:
        fds = []
        try:
            # Which the agent works to, so it answers in time (`secretagent.serve`)
            deadline = time.monotonic() + secretsocket.WAIT
            # A lock goes without them: an agent unlocked before #410 ends only on exactly this request
            sent = (
                request
                if request == {"lock": True}
                else {**request, "by": deadline, "protocol": secretsocket.PROTOCOL}
            )
            step = "send"
            said = json.dumps(sent).encode()
            client.sendall(said[socket.send_fds(client, [said], [held]) if held is not None else 0 :])
            client.shutdown(socket.SHUT_WR)
            step = "receive"
            said, fds = secretsocket.received(client, deadline, files)
        except TimeoutError:  # it answers by `by`, unless it is stopped or was unlocked before #410
            raise Refusal(
                "refused: the agent gave no whole answer in time, as when it is stopped or this machine is "
                "overloaded; try again once that is over"
            ) from None
        except OSError as error:
            # Its line of secretsocket.CAUSES: a peer that closed unread, as for another uid, or none
            raise secretsocket.refusal(root / "local" / "secret", step, error) from None
    if not said:
        raise Refusal(secretsocket.UNANSWERED)
    try:
        answer = json.loads(said)
    except ValueError:  # it ended, or its send timed out, between the descriptors' first bytes and the rest
        raise Refusal("refused: the agent's answer ended before it was whole; try again") from None
    spoken = answer.pop("protocol", 0)
    if "refused" in answer and spoken < secretsocket.PROTOCOL:  # its words may be a bare KeyError's
        raise Stale(STALE)
    if "refused" in answer:  # its parts, each marked as steward's or not
        raise Refusal(*(Written(text) if written else text for written, text in answer["refused"]))
    held = [os.fstat(fd) for fd in fds]
    if len(fds) != files or any(not stat.S_ISREG(each.st_mode) or each.st_nlink for each in held):
        raise Refusal(
            "refused: the agent's answer did not hold, for each --file, a file that no name on disk reaches; "
            "one unlocked before #377 sends none, so lock and unlock again"
        )
    return {**answer, "files": fds}
