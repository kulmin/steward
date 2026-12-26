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
# `merge --dry-run` tells two versions of an entry that differ, attachments included, by a Qt warning alone,
# which Qt sends to the system's log where stderr is no terminal, unless told otherwise
WARNED = {"QT_FORCE_STDERR_LOGGING": "1", "QT_LOGGING_RULES": "default.warning=true"}
DIFFERING = b"conflicting changes"  # in each such warning


class Turn:
    """One vault's turn, noted as it goes, from which alone the end says what holds of it (`end`), whatever
    failed or stopped it, and where."""

    def __init__(self, root: Path):
        self.root, self.kdbx = root, root / keepassxc.VAULT
        self.already = False  # its password alone opened it before
        self.offered = False  # the owner asked for a new password, and may have saved it
        self.original: Path | None = None  # where the original is, from the moment the exchange stands
        self.unseen = ""  # what was not compared
        self.unkept = False  # this machine's OS keyring may hold the old password
        self.unserved = False  # the agent that ran has ended
        self.cause: tuple[str, ...] = ()  # what first went wrong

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
        if self.already:
            return ("done already: its password alone opens it",)
        # A keyring that keeps the password starts the agent too
        step = "remember" if self.original and self.unkept else "unlock" if self.unserved else ""
        left = f"; one step is left on this machine: `{_typed_at(self.root, step)}`" if step else ""
        if not self.original:
            unused = "; a new password shown for it is not in use" if self.offered else ""
            return Marked(("stays as it was: ", *(self.cause or STOPPED))).then(unused + left)
        said = f"{'changed' if self.cause else 'done'}: its {'new ' if self.offered else ''}password alone "
        said += f"opens it; the original is at {self.original}{self.unseen}{left}"
        return Marked((said,)).marked("What went wrong", *self.cause)


STOPPED = ("the command was stopped",)


def drop(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    """Take the key file off each vault of the projects registered on this machine, and of `root`, at the
    owner's own terminal alone, as for `create`. One that fails leaves the others to go on, a Ctrl-C none; the
    end says of each what holds, and a rerun finds the changed ones done."""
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
    status = 0
    try:
        for turn in turns:
            _say(f"now: {turn.kdbx}")
            with turn.noted():
                _dropped(turn, environ)
            status = 1 if turn.cause else status
    except KeyboardInterrupt:
        status = 130  # as a shell gives a command a Ctrl-C ended
        _say()  # past the prompt it may have cut
    finally:
        _say("the vaults now:")
        for turn in turns:
            _say(f"  {turn.kdbx}: ", *turn.end())
        renewed = [turn for turn in turns if turn.original and turn.offered]
        if renewed:
            _say(
                "on each other machine, once these vaults have synced there, type this, which asks for the "
                "new password; where its OS keyring keeps none, `steward secret unlock` in place of "
                "`remember`:"
            )
        for turn in renewed:
            _say(f"  {_typed_at(turn.root, 'lock', 'remember')}")
    return status


def _dropped(turn: Turn, environ: dict[str, str]) -> None:
    """Change the vault of `turn`, on the machine that holds its project's lease alone (`_leased`). No agent
    runs from before the copy until the OS keyring keeps a new password (`_agentless`), so no write of a
    lane's crosses the exchange and brings the old vault back; one that ran is then started anew, at this
    terminal, with the password that opens the vault now."""
    _leased(turn.root, environ)  # before any question
    settings = config.load(turn.root)
    vault, keyring = keepassxc.KeePassXC(settings), oskeyring.keyring(settings)
    vault.vault = Path(samefile.real(vault.vault))
    secretagent.openable(vault)
    look = _opened(vault, keyring)
    if not vault.keyed:
        turn.already = True
        return
    password, new = vault.password.removesuffix(b"\n"), b""
    asked = offer = "Type y for a new, strong password, or press Enter to keep the present one, for"
    while (answer := secretowner._typed(vault.vault, asked).lower()) not in ("", "y"):
        asked = f"That was neither. {offer}"
    if answer:
        turn.offered, turn.unkept = True, look != "missing"
        new = secretowner.strong(vault.vault).encode()
    if _app_runs():
        quit_it = "The KeePassXC app runs and may have it open: quit the app, then press Enter, for"
        secretowner._typed(vault.vault, quit_it)
    with _agentless(turn):
        try:
            with turn.noted():
                _changed(turn, settings, vault, new, environ)
                if turn.unkept:
                    keyring.store(new)
                    # A store's exit proves nothing kept (`oskeyring.Keychain.store`)
                    if keyring.look() != "stored" or keyring.read() != new:
                        raise Refusal("the OS keyring did not keep the new password; it may be locked")
                    turn.unkept = False
        finally:  # at a Ctrl-C too
            if turn.unserved:
                with turn.noted():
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
    copy was. The lease is read again right before, as the questions take their time; a handoff waits for the
    vault's lock."""
    before = vault.vault.read_bytes()
    now = datetime.datetime.now(datetime.UTC).strftime("%Y%m%dT%H%M%S%fZ")
    copy = vault.key_file.with_name(f"agents.{now}.kdbx")
    made = os.open(copy, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)  # never over an earlier original
    try:
        with open(made, "wb") as file:
            file.write(before)
        turn.unseen = _compared(settings, vault, copy, new)
        _leased(turn.root, environ)
        if _app_runs():
            raise Refusal("the KeePassXC app still runs and may have it open; quit it and run this again")
        changed = copy.read_bytes()
        if vault.vault.read_bytes() != before:
            raise Refusal(MEANWHILE)
    except BaseException:
        copy.unlink(missing_ok=True)
        raise
    # A stop waits until `turn` says whether the exchange stands
    masked = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT, signal.SIGTERM, signal.SIGHUP})
    try:
        _exchange(copy, vault.vault)
        turn.original = copy
        if copy.read_bytes() != before:  # one a sync put there since the look above: back to its place
            _exchange(copy, vault.vault)
            turn.original = None
            raise Refusal(MEANWHILE)
    except BaseException:
        if not turn.original and copy.read_bytes() == changed:
            copy.unlink()
        raise
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, masked)


MEANWHILE = "the vault was changed meanwhile, as by a sync, and that version is kept; run this again"


def _opened(vault: keepassxc.KeePassXC, keyring: oskeyring.Keyring | None) -> str:
    """What the OS keyring's look found, once the password it keeps, or else the one the owner types, opened
    the vault; `vault.keyed` then says whether it needs its key file."""
    look = "missing"
    if keyring:
        try:
            look = keyring.look()
        except Refusal:
            look = "unreached"
    kept = look == "stored"
    typed = keyring.read() if kept else os.fsencode(secretowner._typed(vault.vault))
    vault.password = typed + b"\n"
    try:
        vault.call(["ls"], [], "vault", str(vault.vault), _soon())
    except secrettool.Exited:
        whose = "the OS keyring keeps" if kept else "typed"
        step = "; `steward secret remember` in that project keeps the right one" if kept else ""
        raise Refusal(f"the password {whose} does not open it{vault.keyless()}{step}") from None
    return look


def _compared(settings: config.Config, vault: keepassxc.KeePassXC, copy: Path, new: bytes) -> str:
    """Take the key file off `copy`, give it the `new` password if any, open it by its password alone, and
    refuse unless it holds all that `vault` does. An export shows every group, entry, attribute and old
    version, but of a KDBX 4 vault no attachment's content, for which the tool's own dry-run merge compares
    each entry and old version of both vaults by its time. That merge warns of the vault against itself too
    where two old versions of one entry were saved in the same second, or an entry has custom data (`_export`)
    and the two vaults were read in different seconds: so the vault is compared with itself first, and as a
    real difference warns every time, the shortest of a few answers counts. What the end then says of
    those that still warn, or nothing."""
    path, key, old = str(vault.vault), str(vault.key_file), vault.password
    line = new + b"\n" if new else old
    edit = [vault.path, "db-edit", "-q", "-k", key, "--unset-key-file", *(["-p"] if new else []), str(copy)]
    given = old + line * 2 if new else old
    secrettool.called(vault.name, edit, given, "vault", path, _soon(), "write")
    changed = keepassxc.KeePassXC(settings)
    changed.vault, changed.password, changed.key_file = copy, line, None
    exported = _export(vault)

    def warned(other: str, password: bytes, *options: str) -> bytes:
        merge = [vault.path, "merge", "-q", "--dry-run", "-k", key, *options, path, other]
        told = {"stderr": subprocess.STDOUT, "env": {**os.environ, **WARNED}}
        said = b""
        for _ in range(5):
            one = secrettool.called(vault.name, merge, old + password, "vault", path, _soon(), "read", **told)
            said = min(said or one, one, key=len)
            if DIFFERING not in said:
                break
        return said

    differs = Refusal("the changed copy does not hold exactly what the vault does now; run this again")
    if ET.tostring(_export(changed)) != ET.tostring(exported):
        raise differs
    if exported.find("Meta/Binaries") is not None:  # KDBX 3.1, whose export has the attachments' content
        return ""
    itself = warned(path, old, "--key-file-from", key)
    if warned(str(copy), line) != itself:
        raise differs
    if DIFFERING not in itself:
        return ""
    return (
        "; not compared, as keepassxc-cli cannot show them: the attachments of some entries, those with "
        "custom data or with old versions saved in the same second"
    )


def _export(vault: keepassxc.KeePassXC) -> ET.Element:
    """What the vault holds, without the white space between elements, what a save sets anew (SET_ANEW), and
    the times of custom data: KeePassXC sets `_LAST_MODIFIED`, and a time the vault has none for, to now as it
    reads the vault. Custom data, which it writes in any order, by key, and none left as none at all."""
    tree = ET.fromstring(vault.call(["export", "-f", "xml"], [], "vault", str(vault.vault), _soon()))
    for each in list(tree.iter()):
        each.tail = (each.tail or "").strip()  # what follows it, never its own text, which is a value
        for dated in each.findall("MasterKeyChanged"):
            each.remove(dated)
        for data in each.findall("CustomData"):
            kept = [item for item in data if item.findtext("Key") not in SET_ANEW]
            for item in kept:
                for dated in item.findall("LastModificationTime"):
                    item.remove(dated)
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
