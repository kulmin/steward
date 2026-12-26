"""`steward secret drop-key-files` (`drop`, #883): the key file taken off every vault of this machine that
still needs one, each by a changed copy that is compared with the original before it takes its place. This
module goes with the support for key files, once no vault needs one."""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import datetime
import os
import shlex
import signal
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from pathlib import Path

from steward import (
    children,
    config,
    keepassxc,
    lease,
    locks,
    log,
    oskeyring,
    process,
    project,
    safefiles,
    samefile,
    secretagent,
    secretclient,
    secretowner,
    secretsocket,
    secrettool,
    watch,
)
from steward.refusals import Marked, Refusal, Refused, parts

ERRORS = (*log.ERRORS, ValueError, ET.ParseError, subprocess.SubprocessError)
# Custom data KeePassXC sets anew: its random filler at a save, its stamp of the last change at a read too
SET_ANEW = ("KPXC_RANDOM_SLUG", "_LAST_MODIFIED")


class Turn:
    """One vault's turn, noted as it goes, from which alone the end says what holds of it (`end`), whatever
    failed or stopped it, and where."""

    def __init__(self, root: Path):
        self.root, self.kdbx = root, root / keepassxc.VAULT
        # What earlier runs left here: the vault as it was, or the copy of one cut before the exchange
        self.originals = sorted((root / "local" / "keys").glob("agents.2*.kdbx"))
        self.keyed: bool | None = None  # whether it needed its key file, once a password opened it
        self.offered = False  # a new password was shown for it, in this run or the one that changed it
        self.original: Path | None = None  # where the original is, from the moment the exchange stands
        self.look = "missing"  # what the OS keyring keeps (`_opened`)
        self.kept = False  # this run gave it the password that opens the vault now
        self.unserved = False  # no agent runs, though one ran or the OS keyring starts none
        self.cause: tuple[str, ...] = ()  # what first went wrong

    @property
    def changed(self) -> bool:
        """Whether its password alone opens it now, by this run or before it."""
        return bool(self.original) or self.keyed is False

    @property
    def unkept(self) -> bool:
        """Whether this machine's OS keyring may hold another password than the one that opens the vault."""
        same = ("missing",) if self.original else ("missing", "stored")
        renewed = self.changed and self.offered
        return not self.kept and (self.look == "differs" or (renewed and self.look not in same))

    @contextlib.contextmanager
    def noted(self) -> Iterator[None]:
        """Note what the block raises, unless something went wrong before; only a stop goes on."""
        try:
            yield
        except ERRORS as error:
            self.cause = self.cause or parts(error)
        except BaseException:
            self.cause = self.cause or STOPPED
            raise

    def end(self) -> tuple[str, ...]:
        # A keyring that keeps the password starts the agent too
        step = "remember" if self.unkept else "unlock" if self.unserved else ""
        left = f"; one step is left on this machine: `{_typed_at(self.root, step)}`" if step else ""
        if not self.changed:
            unused = "; a new password shown for it is not in use" if self.offered else ""
            if self.keyed is None and self.originals:
                unused = "; an earlier run may have changed it: keep the new password that one showed, if any"
            return Marked(("stays as it was: ", *(self.cause or STOPPED))).then(unused + left)
        said = f"{'changed' if self.cause else 'done'}{'' if self.original else ' already'}: its "
        said += f"{'new ' if self.offered else ''}password alone opens it"
        said += f"; the original is at {self.original}" if self.original else ""
        return Marked((said + left,)).marked("What went wrong", *self.cause)


STOPPED = ("the command was stopped",)


def drop(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    """Take the key file off each vault of the projects registered on this machine, and of `root`, at the
    owner's own terminal alone, as for `create`. One that fails leaves the others to go on, a Ctrl-C none; the
    end says of each what holds, whatever Ctrl-C comes after the first or as it is said."""
    secretowner.owned(environ, "the vault's password", 0)
    secretagent.stdio()  # an agent may be started below
    secretagent.hardened()
    turns: list[Turn] = []
    for each in (root, *project.registered(environ)):
        if _has_vault(each) and not any(samefile.same(each, turn.root) for turn in turns):
            turns.append(Turn(each))
    _say(f"vaults on this machine: {len(turns)}")
    for turn in turns:
        _say(f"  {turn.kdbx}")

    def stop(number: int, frame: object) -> None:
        signal.signal(number, signal.SIG_IGN)
        children.leave(number, frame)

    status = 0
    try:
        children.catch(stop, signal.SIGINT)
        for turn in turns:
            _say(f"now: {turn.kdbx}")
            with turn.noted():
                _dropped(turn, environ)
            status = 1 if turn.cause else status
        signal.signal(signal.SIGINT, signal.SIG_IGN)
    except KeyboardInterrupt:
        status = 130  # as a shell gives a command a Ctrl-C ended
        _say()  # past the prompt it may have cut
    finally:
        _say("the vaults now:")
        for turn in turns:
            _say(f"  {turn.kdbx}: ", *turn.end())
        renewed = [turn for turn in turns if turn.changed and turn.offered]
        if renewed:
            _say(
                "on each other machine that does not have the new password yet, once these vaults have "
                "synced there, type this, which asks for it; where its OS keyring keeps none, `steward "
                "secret unlock` in place of `remember`:"
            )
        for turn in renewed:
            _say(f"  {_typed_at(turn.root, 'lock', 'remember')}")
    return status


def _dropped(turn: Turn, environ: dict[str, str]) -> None:
    """Change the vault of `turn`, on the machine that holds its project's lease alone (`_leased`), or finish
    what a run that changed it here left when it was cut. No agent runs from before the copy until the OS
    keyring keeps the password (`_agentless`), so no write of a lane's crosses the exchange and brings the old
    vault back. Then one is started at this terminal, with the password that opens the vault now, where one
    ran or the keyring starts none: a cut run may have ended it."""
    if not turn.originals:  # else it may be changed already, which needs no lease
        _leased(turn.root, environ)  # before any question
    settings = config.load(turn.root)
    vault, keyring = keepassxc.KeePassXC(settings), oskeyring.keyring(settings)
    vault.vault = Path(samefile.real(vault.vault))
    secretagent.openable(vault)
    turn.look = _opened(vault, keyring)
    turn.keyed = vault.keyed
    password, new = vault.password.removesuffix(b"\n"), b""
    if turn.keyed:
        if turn.originals:
            _leased(turn.root, environ)
        _comparable(vault.vault.read_bytes())
        asked = offer = "Type y for a new, strong password, or press Enter to keep the present one, for"
        while (answer := secretowner._typed(vault.vault, asked).lower()) not in ("", "y"):
            asked = f"That was neither. {offer}"
        if answer:
            turn.offered = True
            new = secretowner.strong(vault.vault).encode()
        if _app_runs():
            quit_it = "The KeePassXC app runs and may have it open: quit the app, then press Enter, for"
            secretowner._typed(vault.vault, quit_it)
    else:
        if turn.originals:  # a new password is one that does not open the original
            original = keepassxc.KeePassXC(settings)
            original.vault = turn.originals[-1]
            turn.offered = not _opens(original, password)
        if turn.look == "stored":
            return
    turn.unserved = turn.look not in ("stored", "differs")
    with _agentless(turn):
        try:
            with turn.noted():
                if turn.keyed:
                    _changed(turn, settings, vault, new, environ)
                if turn.unkept:
                    keyring.store(new or password)
                    # A store's exit proves nothing kept (`oskeyring.Keychain.store`)
                    if keyring.look() != "stored" or keyring.read() != (new or password):
                        raise Refusal("the OS keyring did not keep the password; it may be locked")
                    turn.kept = True
        finally:  # at a Ctrl-C too
            if turn.unserved:
                with turn.noted(), children.unstopped():
                    secretowner.start(turn.root, (turn.original and new) or password, held=True)
                    turn.unserved = False


def _leased(root: Path, environ: dict[str, str]) -> None:
    """Refuse unless this machine holds the project's lease, as origin says now, or the project has no repo
    and so no lease (`lease.hold`): two machines that changed one vault would make two versions of it."""
    try:
        lease.hold(root, environ)
    except Refusal as error:  # held elsewhere, by no machine, or not read
        there = (
            "; only the machine that holds the project's lease, as GitHub says it now, changes its vault: "
        )
        raise Refusal(*Marked(parts(error)).then(there + "type this there")) from None


@contextlib.contextmanager
def _agentless(turn: Turn) -> Iterator[None]:
    """The vault's lock, which an agent holds for its life, held here, so none runs or starts, once the one
    that ran, if any, answered its last request and ended, which `turn` notes. A lane's command that waits for
    the vault may start the next before this has the lock: that one is ended too."""
    by = _soon()
    while time.monotonic() < by:
        ran, turn.unserved = turn.unserved, True  # before the ask, which a Ctrl-C may cut
        try:
            secretclient.asked(turn.root, {"lock": True}, None)
        except secretsocket.NoAgent:
            turn.unserved = ran
        except Refusal:  # no answer, as from one that ends with its terminal: the lock tells
            pass
        with locks.locked(
            secretsocket.agent_folder(turn.root) / secretsocket.LOCK,
            top=safefiles.local_dir(turn.root),
            cause="steward cannot take the vault's lock, so it cannot keep an agent from writing",
            timeout=watch.PROBED,
        ) as held:
            if held:
                yield
                return
    raise Refusal("the vault's agent did not end, or an unlock is at its prompt; run this again")


def _changed(
    turn: Turn, settings: config.Config, vault: keepassxc.KeePassXC, new: bytes, environ: dict[str, str]
) -> None:
    """The copy made, changed and compared in `local/keys/`, which never syncs, and then exchanged with the
    vault in one step: so a vault that opens is at its path at every moment, and the original ends where the
    copy was. The lease is read again right before, as the questions take their time."""
    before, changed = vault.vault.read_bytes(), None
    _comparable(before)
    now = datetime.datetime.now(datetime.UTC).strftime("%Y%m%dT%H%M%S%fZ")
    copy = vault.key_file.with_name(f"agents.{now}.kdbx")
    made = os.open(copy, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)  # never over an earlier original
    try:
        with open(made, "wb") as file:
            file.write(before)
        _compared(settings, vault, copy, new)
        _leased(turn.root, environ)
        if _app_runs():
            raise Refusal("the KeePassXC app still runs and may have it open; quit it and run this again")
        changed = copy.read_bytes()
        if vault.vault.read_bytes() != before:
            raise Refusal(MEANWHILE)
        with children.unstopped():  # until `turn` says whether the exchange stands
            _exchange(copy, vault.vault)
            turn.original = copy
            if copy.read_bytes() != before:  # one a sync put there since the look above: back to its place
                _exchange(copy, vault.vault)
                turn.original = None
                raise Refusal(MEANWHILE)
    except BaseException:
        if not turn.original and (changed is None or copy.read_bytes() == changed):
            copy.unlink()
        raise


MEANWHILE = "the vault was changed meanwhile, as by a sync, and that version is kept; run this again"


def _comparable(kdbx: bytes) -> None:
    """Refuse a vault of the format KDBX 4: its export lacks the attachments' content, so no copy of it could
    be compared (`_compared`)."""
    if kdbx[10:11] >= b"\4":  # the format's major version, after KDBX's two signatures and the minor one
        raise Refusal(
            "keepassxc-cli does not show all that a vault of its format, KDBX 4, holds, so steward cannot "
            "check a changed copy of it; take the key file off in the KeePassXC app: open the vault there, "
            "then the menu Database, Database Security, Remove Key File, OK, and save it"
        )


def _opened(vault: keepassxc.KeePassXC, keyring: oskeyring.Keyring | None) -> str:
    """What the OS keyring keeps, once the password it has, or else the one the owner types, opened the
    vault: `stored`, or `differs` for one that does not open it, or its look's word (`missing`, `locked`), or
    `unreached`. `vault.keyed` then says whether the vault needs its key file."""
    look, asked = "missing", "Password for"
    if keyring:
        try:
            look = keyring.look()
            if look == "stored":
                if _opens(vault, keyring.read()):
                    return look
                look, asked = "differs", "The password the OS keyring keeps does not open it. Password for"
        except Refusal:
            look = "unreached"
    if not _opens(vault, os.fsencode(secretowner._typed(vault.vault, asked))):
        raise Refusal(f"the password typed does not open it{vault.keyless()}")
    return look


def _opens(vault: keepassxc.KeePassXC, password: bytes) -> bool:
    vault.password = password + b"\n"
    try:
        vault.call(["ls"], [], "vault", str(vault.vault), _soon())
    except secrettool.Exited:
        return False
    return True


def _compared(settings: config.Config, vault: keepassxc.KeePassXC, copy: Path, new: bytes) -> None:
    """Take the key file off `copy`, give it the `new` password if any, open it by its password alone, and
    refuse unless it holds all that `vault` does: an export shows every group, entry, attribute, attachment
    and old version."""
    path, key, old = str(vault.vault), str(vault.key_file), vault.password
    line = new + b"\n" if new else old
    edit = [vault.path, "db-edit", "-q", "-k", key, "--unset-key-file", *(["-p"] if new else []), str(copy)]
    given = old + line * 2 if new else old
    secrettool.called(vault.name, edit, given, "vault", path, _soon(), "write")
    changed = keepassxc.KeePassXC(settings)
    changed.vault, changed.password, changed.key_file = copy, line, None
    if ET.tostring(_export(vault)) != ET.tostring(_export(changed)):
        raise Refusal("the changed copy does not hold exactly what the vault does now; run this again")


def _export(vault: keepassxc.KeePassXC) -> ET.Element:
    """What the vault holds, without the white space between elements and what a save sets anew (SET_ANEW).
    Custom data, which KeePassXC writes in any order, by key, and none left as none at all."""
    tree = ET.fromstring(vault.call(["export", "-f", "xml"], [], "vault", str(vault.vault), _soon()))
    for each in list(tree.iter()):
        each.tail = (each.tail or "").strip()  # what follows it, never its own text, which is a value
        for dated in each.findall("MasterKeyChanged"):
            each.remove(dated)
        for data in each.findall("CustomData"):
            kept = [item for item in data if item.findtext("Key") not in SET_ANEW]
            data[:] = sorted(kept, key=lambda item: item.findtext("Key") or "")
            if not kept:
                each.remove(data)
    return tree


def _exchange(one: Path, other: Path) -> None:
    """Each file at the other's path, in one step of the system's, so neither path is ever without one."""
    libc, names = ctypes.CDLL(None, use_errno=True), (os.fsencode(one), os.fsencode(other))
    if sys.platform == "darwin":
        failed = libc.renamex_np(*names, 2)  # RENAME_SWAP
    else:
        failed = libc.renameat2(-100, names[0], -100, names[1], 2)  # AT_FDCWD, RENAME_EXCHANGE
    if failed:
        raise OSError(ctypes.get_errno(), os.strerror(ctypes.get_errno()), str(one), None, str(other))


def _app_runs() -> bool:
    """Whether the KeePassXC app runs as this user. It leaves no sign of which vaults it has open. macOS's ps
    names it by its whole path, cut at the terminal's width without `-ww`."""
    listed = process.answer(["ps", "-A", "-ww", "-o", "uid=,comm="]).decode(errors="replace")
    rows = (line.split(None, 1) for line in listed.splitlines())
    return any(
        row[0] == str(os.getuid()) and row[1].strip().rpartition("/")[2].lower() == "keepassxc"
        for row in rows
        if len(row) == 2
    )


def _has_vault(root: Path) -> bool:
    try:
        return not keepassxc.unmade(root)
    except Refused:  # one steward cannot look at, which its own turn then says
        return True


def _typed_at(root: Path, *actions: str) -> str:
    """The line that runs each `steward secret` action at `root`, as a shell on any machine reads it, from
    the home folder there."""
    home = Path.home()
    below = root.is_relative_to(home)
    at = f"~/{shlex.quote(str(root.relative_to(home)))}" if below else shlex.quote(str(root))
    return " && ".join((f"cd {at}", *(f"steward secret {action}" for action in actions)))


def _soon() -> float:
    return time.monotonic() + secretsocket.WAIT


def _say(*said: str) -> None:
    print(log.inert(log.recordable(*said)), flush=True)
