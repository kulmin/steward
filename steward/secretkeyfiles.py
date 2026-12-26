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
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from pathlib import Path

from steward import (
    config,
    keepassxc,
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


def drop(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    """Take the key file off each vault of the projects registered on this machine, and of `root`, at the
    owner's own terminal alone, as for `create`. One that fails stays as it was and leaves the others to go
    on; a rerun finds the changed ones done."""
    secretowner.owned(environ, "the vault's password", 0)
    secretagent.stdio()  # an agent may be started below
    secretagent.hardened()
    roots: list[Path] = []
    for each in (root, *project.registered(environ)):
        if _has_vault(each) and not any(samefile.same(each, known) for known in roots):
            roots.append(each)
    _say(f"vaults on this machine: {len(roots)}")
    for each in roots:
        _say(f"  {each / keepassxc.VAULT}")
    ends: list[tuple[str, ...]] = []
    renewed: list[Path] = []  # the roots whose vault has a new password
    failed = False
    try:
        for each in roots:
            kdbx = each / keepassxc.VAULT
            _say(f"now: {kdbx}")
            try:
                end = _dropped(each, environ, renewed)
            except ERRORS as error:
                failed, end = True, ("stays as it was: ", *parts(error))
            ends.append((f"  {kdbx}: ", *end))
    finally:  # at a Ctrl-C too, for the vaults changed before it
        _say("the vaults now:")
        for end in ends:
            _say(*end)
        if renewed:
            _say(
                "on each other machine, once these vaults have synced there, type this, which asks for the "
                "new password; where its OS keyring keeps none, `steward secret unlock` in place of "
                "`remember`:"
            )
        for each in renewed:
            _say(f"  cd {_from_home(each)} && steward secret lock && steward secret remember")
    return int(failed)


def _dropped(root: Path, environ: dict[str, str], renewed: list[Path]) -> tuple[str, ...]:
    """Change the vault of `root` and say how it ended; any refusal leaves it as it was. No agent runs from
    before the copy until the OS keyring keeps a new password (`_agentless`), so no write of a lane's crosses
    the exchange and brings the old vault back; one that ran is then started anew, at this terminal, with the
    password that opens the vault now."""
    settings = config.load(root)
    vault, keyring = keepassxc.KeePassXC(settings), oskeyring.keyring(settings)
    vault.vault = Path(samefile.real(vault.vault))
    secretagent.openable(vault)
    kept = _opened(vault, keyring)
    if not vault.keyed:
        return ("done already: its password alone opens it",)
    password, new = vault.password.removesuffix(b"\n"), b""
    offer = "Type y for a new, strong password, or press Enter to keep the present one, for"
    if secretowner._typed(vault.vault, offer).lower() == "y":
        new = secretowner.strong(vault.vault).encode()
    if _app_runs():
        quit_it = "The KeePassXC app runs and may have it open: quit the app, then press Enter, for"
        secretowner._typed(vault.vault, quit_it)
    with _agentless(root) as ran:
        try:
            said = _changed(settings, vault, new)
        except BaseException:
            if ran:
                secretowner.start(root, password, held=True)
            raise
        if new:
            renewed.append(root)
        try:
            if new and kept:
                keyring.store(new)
                if keyring.read() != new:  # a store's exit proves nothing kept (`oskeyring.Keychain.store`)
                    raise Refusal("the OS keyring did not keep the new password")
            if ran:
                secretowner.start(root, new or password, held=True)
        except ERRORS as error:
            step = (
                "; no agent runs now: `steward secret unlock` in that project starts one, and where the OS "
            )
            step += "keyring keeps the password, `steward secret remember` there keeps the right one"
            return tuple(Marked((said, step)).marked("The cause", *parts(error)))
    return (said,)


@contextlib.contextmanager
def _agentless(root: Path) -> Iterator[bool]:
    """The vault's lock, which an agent holds for its life, held here, so none runs or starts, once the one
    that ran, if any, answered its last request and ended; yields whether one did. A lane's command that waits
    for the vault may start the next before this has the lock: that one is ended too."""
    ran, by = False, _soon()
    while time.monotonic() < by:
        with contextlib.suppress(secretsocket.NoAgent):
            secretclient.asked(root, {"lock": True}, None)
            ran = True
        with locks.locked(
            secretsocket.agent_folder(root) / secretsocket.LOCK,
            top=safefiles.local_dir(root),
            cause="steward cannot take the vault's lock, so it cannot keep an agent from writing",
            timeout=watch.PROBED,
        ) as held:
            if held:
                yield ran
                return
    raise Refusal("the vault's agent did not end, or an unlock is at its prompt; run this again")


def _changed(settings: config.Config, vault: keepassxc.KeePassXC, new: bytes) -> str:
    """The copy made, changed and compared in `local/keys/`, which never syncs, and then exchanged with the
    vault in one step: so a vault that opens is at its path at every moment, and the original ends where the
    copy was. What `drop` says of it."""
    before = vault.vault.read_bytes()
    now = datetime.datetime.now(datetime.UTC).strftime("%Y%m%dT%H%M%S%fZ")
    copy = vault.key_file.with_name(f"agents.{now}.kdbx")
    made = os.open(copy, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)  # never over an earlier original
    try:
        with open(made, "wb") as file:
            file.write(before)
        unseen = _compared(settings, vault, copy, new)
        if _app_runs():
            raise Refusal("the KeePassXC app still runs and may have it open; quit it and run this again")
        changed = copy.read_bytes()
        if vault.vault.read_bytes() != before:
            raise Refusal(MEANWHILE)
    except BaseException:
        copy.unlink(missing_ok=True)
        raise
    try:
        _exchange(copy, vault.vault)
    except OSError:
        copy.unlink()
        raise
    if copy.read_bytes() != before:  # one a sync put there since the look above: back to its place
        _exchange(copy, vault.vault)
        if copy.read_bytes() == changed:
            copy.unlink()
        raise Refusal(MEANWHILE)
    return f"done: its {'new ' if new else ''}password alone opens it; the original is at {copy}{unseen}"


MEANWHILE = "the vault was changed meanwhile, as by a sync, and that version is kept; run this again"


def _opened(vault: keepassxc.KeePassXC, keyring: oskeyring.Keyring | None) -> bool:
    """Whether the OS keyring keeps the vault's password, once that one, or else the one the owner types,
    opened it; `vault.keyed` then says whether it needs its key file."""
    kept = False
    if keyring:
        with contextlib.suppress(Refusal):  # one that does not answer keeps none steward can read
            kept = keyring.look() == "stored"
    typed = keyring.read() if kept else os.fsencode(secretowner._typed(vault.vault))
    vault.password = typed + b"\n"
    try:
        vault.call(["ls"], [], "vault", str(vault.vault), _soon())
    except secrettool.Exited:
        whose = "the OS keyring keeps" if kept else "typed"
        step = "; `steward secret remember` in that project keeps the right one" if kept else ""
        raise Refusal(f"the password {whose} does not open it{vault.keyless()}{step}") from None
    return kept


def _compared(settings: config.Config, vault: keepassxc.KeePassXC, copy: Path, new: bytes) -> str:
    """Take the key file off `copy`, give it the `new` password if any, open it by its password alone, and
    refuse unless it holds all that `vault` does. An export shows every group, entry, attribute and old
    version, but of a KDBX 4 vault no attachment's content, for which the tool's own dry-run merge compares
    each entry and old version of both vaults by its time. That merge warns of the vault against itself too
    where two old versions of one entry were saved in the same second, or an entry has custom data (`_export`)
    and the two vaults were read in different seconds: so the vault is compared with itself first, and as a
    real difference warns every time, the shortest of a few answers counts. What `drop` then says of those
    that still warn, or nothing."""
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
    """Whether the KeePassXC app runs as this user. It leaves no sign of which vaults it has open."""
    listed = process.answer(["ps", "-A", "-o", "uid=,comm="]).decode(errors="replace")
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


def _from_home(root: Path) -> str:
    """`root` as a shell on another machine reads it, from the home folder there."""
    home = Path.home()
    below = root.is_relative_to(home)
    return f"~/{shlex.quote(str(root.relative_to(home)))}" if below else shlex.quote(str(root))


def _soon() -> float:
    return time.monotonic() + secretsocket.WAIT


def _say(*said: str) -> None:
    print(log.inert(log.recordable(*said)), flush=True)
