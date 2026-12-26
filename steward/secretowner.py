"""The `steward secret` actions that write, which the owner runs at the root: `set` writes an entry's field
through the agent, `create` makes the vault, `unlock` starts the agent, and `remember` and `forget` keep and
remove the vault's password in the OS keyring, the last four at the owner's own terminal alone (`owned`)."""

from __future__ import annotations

import argparse
import contextlib
import getpass
import os
import secrets
import shlex
import signal
import socket
import sys
import tempfile
import time
import warnings
from pathlib import Path

from steward import (
    children,
    config,
    keepassxc,
    lease,
    locks,
    oskeyring,
    process,
    safefiles,
    secretagent,
    secretclient,
    secretrequest,
    secretsocket,
    secrettool,
    watch,
)
from steward.dispatch import SCRUBBED_NAMES
from steward.refusals import Marked, Refusal, Written

# Bytes at most of a value `set` writes: its request, however JSON escapes it, is under secretsocket.LIMIT
VALUE = 1 << 16
# What a password steward makes is of (`strong`): 32 signs, none easily read as another
SIGNS = "abcdefghijkmnpqrstuvwxyz23456789"


def set_entry(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    """Make the entry's password, or its TOTP secret or URL (`keepassxc.KeePassXC._attribute`), the value on
    stdin (`_given`), through the agent alone, which writes the `secret.write` event first: steward writes no
    other field (keepassxc.WRITTEN), and writes through Secret Service are unverified (DESIGN §6.5). Every
    refusal that needs no value comes before stdin is read, a host's that does not hold the lease (§6.2) and a
    locked vault's too; only the agent's own checks, of the prefix it was unlocked with and of a TOTP secret's
    form, come after."""
    project = config.load(root)
    secretrequest.allowed(project.agent_prefix, args.entry, "entry")
    if project.secret_backend != "keepassxc":
        raise Refusal(
            "refused: `steward secret set` writes through keepassxc-cli; writes through Secret Service are "
            "unverified"
        )
    field = args.field.lower()
    if field not in keepassxc.WRITTEN:
        refused = Marked(
            (f"refused: {keepassxc.KeePassXC.name} writes an entry's password, TOTP secret or URL only",)
        )
        raise Refusal(*refused.marked("The field", Written(args.field)))
    lease.hold(root, environ)  # only the holder writes the vault: re-read from origin each time
    with secretclient.reached(root, environ):  # a locked vault refuses before the value is read
        pass
    # A field but the password goes under its own key, which an agent unlocked before it was written (#532,
    # #661) refuses, never writing it as the password
    request = {"write": args.entry, ("value" if field == "password" else field): _given()}
    secretclient.asked(root, {**request, "lane": secretrequest.caller_lane(root, environ)}, environ)
    return 0


def _given() -> str:
    """The value on stdin, never quoted: typed without echo at a terminal, else piped, its one line break at
    the end dropped. keepassxc-cli reads it as one line, so a value that is empty, holds a line break or a
    NUL, is not UTF-8 or is over VALUE bytes refuses."""
    from steward.cli import stdin

    if os.isatty(0):
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)  # its fallback reads with echo on
            try:
                value = getpass.getpass("Value: ")
            except (getpass.GetPassWarning, EOFError):
                raise Refusal("refused: no value was typed without echo at the terminal") from None
    else:
        piped = stdin("pipe the value or type it at a terminal", VALUE + 2)
        value = piped.decode(errors="surrogateescape").removesuffix("\n")
    try:
        size = len(value.encode())
    except UnicodeEncodeError:
        raise Refusal("refused: the value is not UTF-8") from None
    if not value or size > VALUE or any(character in value for character in "\n\r\0"):
        raise Refusal(f"refused: the value must be one line of 1 to {VALUE} bytes, without a NUL")
    return value


def owned(environ: dict[str, str], seen: str, *streams: int) -> None:
    """Refuse unless the owner runs this at a terminal of their own: under an agent's markers in `environ`,
    where a terminal it reads would see `seen`, or when one of `streams` is no terminal. Orca's `ORCA_*` are
    no marker: the owner's own Orca terminal will do (#536), but for a new password shown (`strong`). The
    refusal leads with the fix, says why in one clause, then names the command as typed and only the first
    marker, never all of them (#534)."""
    markers = sorted(name for name in environ if name in SCRUBBED_NAMES)
    if markers:
        why = f"a terminal an agent can read would see {seen}"
    elif not all(map(os.isatty, streams)):
        why = "stdin is no terminal" if streams == (0,) else "stdin and stdout are not both a terminal"
    else:
        return
    fix = "open a terminal outside any agent, `cd` to the project root and run the same command there"
    typed = Written(shlex.join(["steward", *sys.argv[1:]]))
    refused = Marked((f"refused: {fix}; {why}",)).marked("The command", typed)
    raise Refusal(*refused.marked("The first agent marker", *map(Written, markers[:1])))


def create(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    """Make the project's vault with `keepassxc-cli db-create`, opened by a password the owner types twice at
    their own terminal, or one steward makes (`strong`), and nothing else, then a group for each level of
    `secrets.agent_prefix` (#466, #883). As for `unlock`, a lane's process never asks: agent markers or no
    terminal refuse; and every check that needs no password comes before the prompt: the tool, the prefix, and
    no vault already there, a link included. The password goes onto the tool's stdin alone. What it makes is
    the owner's alone from the start (umask 077). The tool never writes at the vault's path: the vault is
    made, groups included, in a folder of this run's own beside it, then linked in, as a link never replaces a
    name. So a vault put there meanwhile, by Syncthing or a second create, refuses and stays as it was. A
    failure, or a SIGINT, SIGTERM or SIGHUP while the tool runs, which ends the tool, then removes this run's
    folder and only then acts, leaves no vault, so a rerun goes ahead; one after the last call lets it be
    linked in first. Only a signal steward does not catch, as SIGKILL or SIGQUIT, or a power loss leaves this
    run's folder, under a dot-name no rerun reads."""
    owned(environ, "the vault's password", 0)
    project = config.load(root)
    vault = keepassxc.KeePassXC(project)
    if not project.agent_prefix:
        raise Refusal(
            "refused: secrets.agent_prefix is empty, so agents could read no group of the vault; set it in "
            'project.toml first, for example "agents/<project>/"'
        )
    then = (  # the next step: none on secret-service, where remember and unlock refuse
        "; `steward secret remember` keeps the vault's password in the OS keyring, or `steward secret "
        "unlock` opens it"
        if project.secret_backend == "keepassxc"
        else ""
    )
    kdbx, vault.key_file = vault.vault, None  # an old key file at its path is never used
    if not keepassxc.unmade(root):
        raise Refusal(f"refused: a vault is already at {kdbx}{then}")
    mask = os.umask(0o077)
    try:
        kdbx.parent.mkdir(exist_ok=True)
        secretagent.hardened()
        typed = _typed(kdbx, "Enter alone makes a strong one. New password for")
        if not typed:
            typed = strong(kdbx)
        elif _typed(kdbx, "Repeat the password for") != typed:
            raise Refusal("refused: the two passwords typed differ; nothing was made")
        vault.password = os.fsencode(typed) + b"\n"
        stops: list[int] = []

        def stop(number: int, frame: object) -> None:  # the run's folder goes first, then the signal acts
            stops.append(number)
            children.cancel()

        signals = {
            number: signal.getsignal(number) for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
        }
        children.catch(stop, *signals)
        try:
            with tempfile.TemporaryDirectory(prefix=f".{kdbx.name}.", dir=kdbx.parent) as folder:
                vault.vault = Path(folder, kdbx.name)
                made = [vault.path, "db-create", "-q", "-p", str(vault.vault)]
                by, levels = time.monotonic() + secretsocket.WAIT, project.agent_prefix.rstrip("/").split("/")
                # db-create reads the password twice, as typed and repeated
                secrettool.called(vault.name, made, vault.password * 2, "vault", str(kdbx), by, "write")
                for depth in range(1, len(levels) + 1):
                    group = "/".join(levels[:depth])
                    vault.call(["mkdir"], [group], "group", group, by)
                try:
                    os.link(vault.vault, kdbx)
                except FileExistsError:
                    raise Refusal(
                        f"refused: a vault was put at {kdbx} meanwhile, and steward never replaces one; it "
                        "kept nothing it made"
                    ) from None
        finally:
            for number, handler in signals.items():
                signal.signal(number, handler)
            if stops:
                children.leave(stops[0], None)
    finally:
        os.umask(mask)
    print(
        f"created: the vault at {kdbx}, with the group {project.agent_prefix}, which its password alone "
        f"opens{then}"
    )
    return 0


def remember(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    """Keep the vault's password in the OS keyring, typed at the owner's own terminal and checked with
    `keepassxc-cli ls` first, so a command that needs the vault starts the agent from it with no prompt
    (#447). As for `unlock`, a lane's process never asks: agent markers or no terminal refuse; and every check
    that needs no password comes before the prompt: the backend, the tool, the keyring's tools and its look,
    and the vault. The password goes to the keyring's tool on stdin alone."""
    owned(environ, "the vault's password", 0)
    project = config.load(root)
    if project.secret_backend != "keepassxc":
        raise Refusal("refused: secrets.backend is secret-service, which has no agent to unlock")
    vault, found = keepassxc.KeePassXC(project), oskeyring.keyring(project)
    if found is None:
        unlock = "the owner unlocks the vault with `steward secret unlock` at their own terminal"
        raise Refusal(f"refused: {oskeyring.NO_KEYRING}; {unlock}")
    found.look()  # one it cannot reach refuses before the prompt
    secretagent.openable(vault)
    secretagent.hardened()
    typed = os.fsencode(_typed(vault.vault))
    vault.password = typed + b"\n"
    # A wrong one is kept nowhere
    vault.call(["ls"], [], "vault", str(vault.vault), time.monotonic() + secretsocket.WAIT)
    found.store(typed)
    if found.look() != "stored":
        raise Refusal("refused: the OS keyring does not show the password steward gave it; it may be locked")
    print(
        "remembered: a command that needs the vault starts the agent from the OS keyring with no prompt, "
        "until `steward secret forget`"
    )
    return 0


def forget(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    """Remove the vault's password from the OS keyring, so no command starts the agent from it again. An agent
    it started keeps the password until it ends (`lock`). Its tool's exit, non-zero where there is none,
    tells nothing: the look after it does."""
    found = oskeyring.keyring(config.load(root))
    if found is None:
        raise Refusal(f"refused: {oskeyring.NO_KEYRING}")
    found.remove()
    if found.look() != "missing":
        raise Refusal(
            "refused: the OS keyring still holds the vault's password, as it is locked; unlock it first"
        )
    return 0


def unlock(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    """Ask once for the vault's password, at the owner's own terminal, and fork the agent that holds it. Every
    refusal but the password's own comes before the prompt (#423): an agent's environment (its markers) or no
    terminal on stdin, since a lane can start this too and show its prompt; an unlock that leads its own
    session, whose end would end the agent at once; a backend other than keepassxc; no keepassxc-cli where
    the caller has no say; the folder; an agent or another unlock holding the lock; the working directory and
    the chdir into the folder, each as its step (`secretsocket.within`); anything but a socket at the socket's
    name, by `lstat` alone (`safefiles.planted`), so a `lock` during the prompt still finds no socket or a
    killed agent's; the vault and its KDBX signature (`secretagent.openable`). After it come only the
    password's check, which refuses too for a vault damaged past its signature, as it is read no further here,
    or one whose key file is not here, as only a try tells (`keepassxc.KeePassXC.call`); then
    the socket's and the agent's making, which refuse there only for what no look before can foresee: a name
    planted at the socket's during the prompt, or a system's limit met. The agent then holds
    `keepassxc.KeePassXC`, made here: so the prefix, the tool and the vault it uses are those of now, whatever
    project.toml says later; and the lock, as the child never leaves the block it was forked in."""
    owned(environ, "the vault's password", 0)
    start(root)
    print(
        "unlocked: the agent holds the vault until `steward secret lock`, an hour without a request, or the "
        "end of this terminal's session"
    )
    return 0


def start(root: Path, password: bytes = b"", held: bool = False) -> None:
    """Fork the agent as `unlock` does, with the vault's `password`, or else the one it asks for; it keeps the
    vault's lock where the caller has it `held`."""
    if os.getsid(0) == os.getpid():  # as `ssh -t host steward secret unlock` runs it
        raise Refusal(
            "refused: unlock leads its own session, which ends when it exits, and the agent with it; run it "
            "from a shell at that terminal (`ssh -t host`, then `steward secret unlock`)"
        )
    project = config.load(root)
    if project.secret_backend != "keepassxc":
        raise Refusal("refused: secrets.backend is secret-service, which the desktop session unlocks")
    vault, folder = keepassxc.KeePassXC(project), secretsocket.agent_folder(root)
    secretagent.stdio()
    lock = locks.locked(  # retried as long as a caller's look at it (`secretsocket.connected`) holds it
        folder / secretsocket.LOCK,
        top=safefiles.local_dir(root),
        cause=secretagent.UNSTARTED,
        timeout=watch.PROBED,
    )
    with (
        contextlib.nullcontext(held) if held else lock as held,
        socket.socket(socket.AF_UNIX) as listener,
    ):
        if not held:
            raise Refusal(
                "refused: an agent holds the vault already, or another unlock is at its prompt; "
                "`steward secret lock` ends the agent"
            )
        secretagent.hardened()
        with secretsocket.within(folder):  # its steps before the prompt (#423)
            secretagent.unplanted(folder)
            secretagent.openable(vault)
            vault.password = (password or os.fsencode(_typed(vault.vault))) + b"\n"
            bound = secretagent.listening(listener, vault)
            leader = os.getsid(0)  # the terminal's shell, whose session's end ends the agent
            started = process.start_time(leader)
            with children.unstopped():  # so no stop takes the agent back into its starter's code
                if not os.fork():
                    with contextlib.suppress(OSError):  # it serves as well with one it could not close
                        secretagent.unheld(listener.fileno())
                    secretagent.serve(listener, vault, bound, lambda: process.alive(leader, started))


def strong(vault: Path) -> str:
    """A new password for `vault`, 125 bits from the system's random source, once the owner has typed it back
    from where they saved it: each showing (`_shown`) is over before that, so one never saved is never used.
    Shown again until it matches; Enter alone gives up, which refuses. Never shown in an Orca terminal, as
    Orca writes all that one shows to a file (1.4.305's `terminal-history-session-writer.ts`); an ssh session
    in one looks like any other."""
    if os.environ.get("TERM_PROGRAM") == "Orca" or "ORCA_PANE_KEY" in os.environ:  # a tmux has the second
        raise Refusal(
            "refused: Orca keeps in a file what its terminals show, so none shows a new password; open a "
            "terminal outside Orca, `cd` to the project root and run the same command there"
        )
    if os.environ.get("TERM", "dumb") == "dumb":
        raise Refusal("refused: this terminal cannot hide a password again once it is shown; use another")
    password = "-".join("".join(secrets.choice(SIGNS) for _ in range(5)) for _ in range(5))
    asked = "Paste or type the new password from where you saved it, for"
    while True:
        _shown(vault, password)
        typed = _typed(vault, asked)
        if typed == password:
            return password
        if not typed:
            raise Refusal("refused: the new password was not typed back")
        asked = "That was not it, so it was shown again. Paste or type it from where you saved it, for"


def _shown(vault: Path, password: str) -> None:
    """`password` on the terminal's other screen, which has no scrollback, until Enter; however that ends, a
    SIGTERM's or SIGHUP's end of steward too, the screen is wiped and left. A Ctrl-Z would leave it shown."""

    def ended(number: int, frame: object) -> None:
        sys.exit(128 + number)

    handlers = {
        number: signal.getsignal(number) for number in (signal.SIGTERM, signal.SIGHUP, signal.SIGTSTP)
    }
    children.catch(ended, signal.SIGTERM, signal.SIGHUP)
    signal.signal(signal.SIGTSTP, signal.SIG_IGN)
    try:
        with open("/dev/tty", "w") as terminal:
            try:
                terminal.write(f"\x1b[?1049h\x1b[H\x1b[JThe new password:\n\n    {password}\n\n")
                terminal.flush()
                _typed(vault, "Save it in your password manager, then press Enter to hide it. It is for")
            finally:
                terminal.write("\x1b[H\x1b[J\x1b[?1049l")
    finally:
        for number, handler in handlers.items():
            signal.signal(number, handler)


def _typed(vault: Path, asked: str = "Password for") -> str:
    """The vault's password, typed at the terminal without echo after `asked`; refused where there is none."""
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            return getpass.getpass(f"{asked} {vault}: ")
        except getpass.GetPassWarning:
            raise Refusal("refused: the password is typed at a terminal, and there is none") from None
        except EOFError:  # Ctrl-D at the prompt
            raise Refusal(f"refused: no password was typed for {vault}") from None
