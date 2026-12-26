"""An agent started from the OS keyring with no prompt, for a command that needs the vault and finds none
(#447): its pre-flight (`preflight`), the start itself (`remembered`), the owner's login it ends with
(`_login`), and doctor's `secret.keyring` line (`autonomy`)."""

from __future__ import annotations

import contextlib
import json
import os
import socket
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import NoReturn

from steward import (
    config,
    keepassxc,
    locks,
    oskeyring,
    safefiles,
    secretagent,
    secretsocket,
    secrettool,
    watch,
)
from steward.config import Config
from steward.refusals import Marked, Refusal, Refused, Written, parts


def autonomy(project: Config, environ: dict[str, str]) -> tuple[str, ...]:
    """Doctor's `secret.keyring` line: whether a command that needs the vault starts the agent from the OS
    keyring with no prompt (#447): a vault to unlock first (`keepassxc.unmade`), then, as `remembered`
    decides, the owner's login in `environ` and the keyring's look, which reads no password."""
    if project.secret_backend != "keepassxc" or not project.agent_prefix:
        return "OK", "unused: only keepassxc's agent unlocks from it, while secrets.agent_prefix is set"
    try:
        if keepassxc.unmade(project.root):
            return "WARN", f"off: {keepassxc.UNMADE}"
    except Refused as error:
        return "WARN", "off: ", *parts(error)
    if _login(environ) is None:
        return "OK", f"off: {oskeyring.NO_LOGIN}"
    found = oskeyring.keyring(project)
    if found is None:
        return "OK", f"off: {oskeyring.NO_KEYRING}"
    try:
        state = found.look()
    except Refusal as error:
        return "OK", f"off: {oskeyring.unreached(error, 'look into')}"
    return {
        "stored": ("OK", "on: the OS keyring holds the vault's password, so the agent starts with no prompt"),
        "missing": (
            "OK",
            "off: the OS keyring holds no password for the vault; `steward secret remember` keeps it",
        ),
        "locked": (
            "WARN",
            f"the vault's password is in the OS keyring, but {oskeyring.KEPT['locked'][0]}: unlock it",
        ),
    }[state]


def preflight(
    root: Path, environ: dict[str, str]
) -> tuple[keepassxc.KeePassXC, Path, Callable[[], bool], oskeyring.Keyring]:
    """The pre-flight of an agent's start from the OS keyring (#447): every step of it that can refuse before
    the next agent's own process and reads no secret, so a caller that cannot start one refuses before any
    agent is ended (`secretclient._renewed`, #664): /dev/null on a closed descriptor of 0-2
    (`secretagent.stdio`); the owner's login the agent ends with (`_login`), the keyring's tools
    (`oskeyring.keyring`) and its look (`_keyed`); keepassxc-cli (`keepassxc.KeePassXC`); the folder
    (`secretsocket.agent_folder`); the open of the vault's lock for writing, as the start opens it, never
    waiting on the flock a live agent holds for its life; an AF_UNIX socket made, never bound; the working
    directory and the chdir into the folder (`secretsocket.within`); anything but a socket at the socket's
    name (`secretagent.unplanted`); the vault (`secretagent.openable`, #423). So a caller in
    a Codex lane's sandbox, which may not write the folder, refuses here by the open's cause under Landlock,
    which governs no chmod, or by the folder's on a read-only mount. The `keepassxc.KeePassXC`, folder, login
    and keyring the start (`remembered`) takes."""
    secretagent.stdio()
    project = config.load(root)
    present, found = _keyed(project, environ)
    vault, folder = keepassxc.KeePassXC(project), secretsocket.agent_folder(root)
    try:
        with (
            locks.locked(
                folder / secretsocket.LOCK,
                top=safefiles.local_dir(root),
                cause=secretagent.UNSTARTED,
                timeout=0,
            ),
            socket.socket(socket.AF_UNIX),
            secretsocket.within(folder),
        ):
            secretagent.unplanted(folder)
            secretagent.openable(vault)
    except OSError as error:
        raise _unstarted(error) from None
    return vault, folder, present, found


def remembered(
    root: Path,
    vault: keepassxc.KeePassXC,
    folder: Path,
    present: Callable[[], bool],
    found: oskeyring.Keyring,
) -> None:
    """Start the agent with the vault's password from the OS keyring, with no prompt, for a command that needs
    the vault and found no agent (#447), once its pre-flight (`preflight`) passed; else NoAgent, naming both
    remedies (`oskeyring.unremembered`). After it come only the hold of the vault's lock, a pipe and two
    forks, which the system refuses only at a limit it has met, then the agent's own process (`_agent`): the
    password read from the keyring and checked by keepassxc-cli, and the socket's bind. The password is read
    only there, in a grandchild whose word this one waits for, so no command steward execs has it as a child
    to reap. While another holds the vault's lock, an agent starting or an unlock at its prompt, it waits
    secretsocket.WAIT seconds at most for an agent to listen. Every failure is a refusal with its remedy, so
    resume's step 5 warns: a file planted at the lock's or the socket's name with its own
    (`safefiles.planted`); a pipe or a fork the system refuses, or a word cut short, with the terminal's
    unlock."""
    by = time.monotonic() + secretsocket.WAIT
    try:
        while True:
            with (
                locks.locked(
                    folder / secretsocket.LOCK,
                    top=safefiles.local_dir(root),
                    cause=secretagent.UNSTARTED,
                    timeout=watch.PROBED,
                ) as held,
                socket.socket(socket.AF_UNIX) as listener,
            ):
                if held:
                    with secretsocket.within(folder):
                        reading, writing = os.pipe()
                        if not (child := os.fork()):
                            try:
                                os.close(reading)
                                if not os.fork():
                                    _agent(listener, vault, found, present, writing)
                            finally:
                                os._exit(0)
                        os.close(writing)
                        os.waitpid(child, 0)
                        with open(reading, "rb") as word:
                            said = word.read()
                    if said != b"{}":  # its refusal, or nothing from an agent that ended first
                        ended = [(False, "refused: the agent ended; try again")]
                        refused = json.loads(said)["refused"] if said else ended
                        raise secretsocket.NoAgent(
                            *(Written(text) if written else text for written, text in refused)
                        )
                    return
            with contextlib.suppress(secretsocket.NoAgent):
                secretsocket.connected(root).close()
                return
            if time.monotonic() >= by:
                raise secretsocket.NoAgent(secretsocket.LOCKED)
    except (OSError, ValueError, KeyError) as error:
        raise _unstarted(error) from None


def _unstarted(error: Exception) -> Refusal:
    """A start's failure (`preflight`, `remembered`) as its refusal: steward's own, a planted file's
    (`safefiles.planted`), as it is; any other with the system's words and both remedies
    (`oskeyring.unremembered`)."""
    if isinstance(error, OSError) and error.errno is None:
        return Refusal(*parts(error))
    refused = Marked(parts(oskeyring.unremembered("steward could not start the agent")))
    return secretsocket.NoAgent(*refused.marked("The system said", Written(str(error))))


def _keyed(project: Config, environ: dict[str, str]) -> tuple[Callable[[], bool], oskeyring.Keyring]:
    """The owner's login an agent the OS keyring starts ends with (`_login`) and that keyring, once its look,
    which reads no secret, finds the vault's password there and unlocked: so an agent starts with no prompt;
    else NoAgent, naming both remedies (`oskeyring.unremembered`)."""
    present, found = _login(environ), oskeyring.keyring(project)
    if present is None:
        raise oskeyring.unremembered(oskeyring.NO_LOGIN)
    if found is None:
        raise oskeyring.unremembered(oskeyring.NO_KEYRING)
    try:
        state = found.look()
    except Refusal as error:
        raise oskeyring.unremembered(oskeyring.unreached(error, "look into"), oskeyring.UNREACHED) from None
    if state != "stored":
        raise oskeyring.unremembered(*oskeyring.KEPT[state])
    return present, found


def _agent(
    listener: socket.socket,
    vault: keepassxc.KeePassXC,
    found: oskeyring.Keyring,
    present: Callable[[], bool],
    word: int,
) -> NoReturn:
    """The agent the OS keyring starts, in a process of its own: not dumpable (`secretagent.hardened`),
    holding none of its starter's descriptors (`secretagent.unheld`), the password read from the keyring and
    checked, the socket bound and listening (`secretagent.listening`), then its `word` to its starter, `{}` or
    its refusal's parts, and its loop until the owner's logout (`present`), a lock or the idle hour
    (`secretagent.serve`). A password keepassxc-cli does not open the vault with, as when the owner changed it
    on another machine, refuses naming the keyring's remedies."""
    try:
        secretagent.hardened()
        secretagent.unheld(listener.fileno(), word)
        vault.password = found.read() + b"\n"
        try:
            bound = secretagent.listening(listener, vault)
        except secrettool.Exited as error:
            raise oskeyring.unremembered(
                "the password the OS keyring holds does not open it, as when it was changed on another "
                f"machine (keepassxc-cli exit {error.code}){keepassxc.SHUT}",
                "keeps the new one there with `steward secret remember` at that terminal, or removes the old "
                "one with `steward secret forget`",
            ) from None
    except Exception as error:  # its starter refuses with it
        os.write(
            word,
            json.dumps({"refused": [(isinstance(part, Written), part) for part in parts(error)]}).encode(),
        )
        os._exit(1)
    os.write(word, b"{}")
    os.close(word)
    secretagent.serve(listener, vault, bound, present)


def _login(environ: dict[str, str]) -> Callable[[], bool] | None:
    """Whether the owner's login an agent the OS keyring starts began in goes on, which it watches as an
    unlocked one watches its terminal's session (`secretagent.serve`): on macOS, while `/dev/console`, which
    macOS gives the user logged in at the screen, is theirs; elsewhere, while their runtime directory
    (`XDG_RUNTIME_DIR`), which logind makes at their first login and removes at their last logout, is the one
    there at the start. None where neither shows a login now."""
    if sys.platform == "darwin":

        def theirs() -> bool:
            with contextlib.suppress(OSError):
                return os.stat("/dev/console").st_uid == os.getuid()
            return False

        return theirs if theirs() else None
    runtime = environ.get("XDG_RUNTIME_DIR", "")
    try:
        found = os.stat(runtime)
    except (OSError, ValueError):  # none set, or none there
        return None

    def same() -> bool:
        with contextlib.suppress(OSError):
            return os.path.samestat(os.stat(runtime), found)
        return False

    return same
