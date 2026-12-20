"""The OS keyring, which keeps the vault's password so that an agent starts with no prompt (#447): Secret
Service's provider on Linux and others (`SecretServiceKeyring`), the Keychain on macOS (`Keychain`), the one
here (`keyring`), and the refusal when steward starts no agent from it (`unremembered`)."""

from __future__ import annotations

import contextlib
import re
import sys
import time
from pathlib import Path

from steward import keepassxc, secretsocket, secrettool
from steward.config import Config
from steward.refusals import Refusal, parts

SERVICE = "steward"  # the OS keyring entry's service; the vault's path tells one project's from another's

# Each refusal of a command that needs the vault, finds no agent and starts none from the OS keyring (#447):
# the vault is locked, the keyring's cause, then both remedies where the keyring has one (`unremembered`)
UNLOCK = "the owner unlocks it with `steward secret unlock` at their own terminal"
NO_LOGIN = (
    "steward sees no login of the owner's here to end an agent with (no XDG_RUNTIME_DIR, or on macOS a "
    "/dev/console that is not theirs), so it starts none from the OS keyring"
)
NO_KEYRING = (
    "this host has no OS keyring steward reads (Secret Service through secret-tool and gdbus, or on macOS "
    "the Keychain through security)"
)
KEPT = {  # what the keyring's look found but a password steward can read: its cause, and its remedy
    "missing": (
        "the OS keyring holds no password for it",
        "keeps its password there with `steward secret remember` at that terminal, so that steward "
        "unlocks it with no prompt",
    ),
    "locked": (
        "the OS keyring that holds its password is locked",
        "unlocks the OS keyring, as logging in does",
    ),
}
UNREACHED = "runs this where the OS keyring answers, as in their desktop session"


def unremembered(cause: str, remedy: str = "") -> secretsocket.NoAgent:
    """The vault is locked and steward starts no agent from the OS keyring for `cause`: the terminal's unlock,
    then the keyring's `remedy` where it has one."""
    return secretsocket.NoAgent(
        f"refused: the vault is locked, and {cause}; {UNLOCK}" + (f", or {remedy}" if remedy else "")
    )


def unreached(error: Refusal, verb: str) -> str:
    """Why steward cannot `verb` the OS keyring, in the words of `secrettool.called`'s refusal: the tool and
    its exit, never what it said."""
    return f"steward cannot {verb} the OS keyring: {parts(error)[0].removeprefix('refused: ')}"


class SecretServiceKeyring:
    """Linux and others: the desktop's own Secret Service provider (gnome-keyring), never KeePassXC (#447),
    the password in an item whose attributes are `service steward` and `vault <the vault's path>`. `gdbus`
    looks for it with SearchItems, which gives object paths alone, unlocked and locked apart, so the look
    reads no secret and shows no prompt; `secret-tool` stores the password from its stdin, prints it to its
    stdout as it is, and clears it."""

    def __init__(self, vault: Path, secret_tool: str, gdbus: str):
        self.secret_tool, self.gdbus, self.vault = secret_tool, gdbus, str(vault)
        self.attributes = ["service", SERVICE, "vault", self.vault]

    def look(self) -> str:
        """`stored`, `missing` or `locked`; a keyring that does not answer refuses (`secrettool.called`)."""
        pairs = zip(self.attributes[::2], self.attributes[1::2], strict=True)
        query = "{" + ", ".join(f"{_variant(key)}: {_variant(value)}" for key, value in pairs) + "}"
        argv = [self.gdbus, "call", "--session", "--dest", "org.freedesktop.secrets"]
        argv += [
            "--object-path",
            "/org/freedesktop/secrets",
            "--method",
            "org.freedesktop.Secret.Service.SearchItems",
        ]
        said = secrettool.called(
            "gdbus",
            [*argv, query],
            b"",
            "vault",
            self.vault,
            time.monotonic() + secretsocket.WAIT,
            "look for",
        )
        found = re.fullmatch(r"\((?:@ao )?\[(.*?)\], (?:@ao )?\[(.*)\]\)\s*", said.decode(errors="replace"))
        if not found:
            raise Refusal("refused: gdbus could not look for it (an answer steward does not read)")
        unlocked, locked = found.groups()
        return "stored" if unlocked else "locked" if locked else "missing"

    def read(self) -> bytes:
        try:
            return self._called("lookup", b"", "read")
        except Refusal as error:
            raise unremembered(unreached(error, "read"), UNREACHED) from None

    def store(self, password: bytes) -> None:
        self._called("store", password, "write", f"--label=steward: the password of {self.vault}")

    def remove(self) -> None:
        with contextlib.suppress(secrettool.Exited):  # as for no item
            self._called("clear", b"", "remove")

    def _called(self, action: str, given: bytes, verb: str, *options: str) -> bytes:
        argv = [self.secret_tool, action, *options, *self.attributes]
        return secrettool.called(
            "secret-tool", argv, given, "vault", self.vault, time.monotonic() + secretsocket.WAIT, verb
        )


def _variant(text: str) -> str:
    """`text` as a GVariant string literal, as `gdbus call` reads its arguments."""
    return "'" + text.replace("\\", "\\\\").replace("'", "\\'") + "'"


class Keychain:
    """macOS: the login Keychain through `security`, the password in a generic password item of service
    `steward` and account the vault's path, kept as hex: `security -w` prints data it cannot print as hex
    itself, so hex reads every password back one way. `store` gives `security -i` its command on stdin, never
    in argv; `find-generic-password` without `-w` reads no secret. Its exits: 44 for no item
    (errSecItemNotFound), 36 for a locked keychain that may show no prompt (errSecInteractionNotAllowed) and
    51 for a prompt refused (errSecAuthFailed). 44 and each call's success were seen on macOS 27.2.1, over SSH
    and on a keychain file named in each call, never the login one; 36 and 51 are read in Apple's
    documentation, unverified on a macOS host."""

    def __init__(self, vault: Path, security: str):
        self.security, self.vault = security, str(vault)

    def look(self) -> str:
        """`stored`, `missing` or `locked`; any other exit refuses (`secrettool.called`)."""
        try:
            self._called(["find-generic-password", "-s", SERVICE, "-a", self.vault], b"", "look for")
        except secrettool.Exited as error:
            if error.code not in (36, 44, 51):
                raise
            return "missing" if error.code == 44 else "locked"
        return "stored"

    def read(self) -> bytes:
        try:
            said = self._called(["find-generic-password", "-s", SERVICE, "-a", self.vault, "-w"], b"", "read")
        except secrettool.Exited as error:
            if error.code in (36, 51):
                raise unremembered(*KEPT["locked"]) from None
            raise unremembered(unreached(error, "read"), UNREACHED) from None
        return bytes.fromhex(said.decode())

    def store(self, password: bytes) -> None:
        if any(character in self.vault for character in '"\\') or not self.vault.isprintable():
            raise Refusal(
                "refused: `security -i` takes no path with a quote, a backslash or a control character"
            )
        line = f'add-generic-password -U -s {SERVICE} -a "{self.vault}" -w {password.hex()}\n'
        self._called(["-i"], line.encode(), "write")  # its exit proves nothing kept: `remember` looks again

    def remove(self) -> None:
        with contextlib.suppress(secrettool.Exited):  # as for no item
            self._called(["delete-generic-password", "-s", SERVICE, "-a", self.vault], b"", "remove")

    def _called(self, argv: list[str], given: bytes, verb: str) -> bytes:
        by = time.monotonic() + secretsocket.WAIT
        return secrettool.called("security", [self.security, *argv], given, "vault", self.vault, by, verb)


Keyring = SecretServiceKeyring | Keychain


def keyring(project: Config) -> Keyring | None:
    """The OS keyring here, with its tools found where the caller has no say (`secrettool.located`), or None:
    the Keychain on macOS, else Secret Service. Never a file."""
    vault = project.root / keepassxc.VAULT
    if sys.platform == "darwin":
        return Keychain(vault, security) if (security := secrettool.located("security", "")) else None
    tools = [secrettool.located(name, "") for name in ("secret-tool", "gdbus")]
    return SecretServiceKeyring(vault, *tools) if all(tools) else None
