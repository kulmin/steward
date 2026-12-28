"""`steward secret drop-key-files` (`secretkeyfiles.drop`): the key file off every vault of the machine by a
checked copy, a new password only once it was typed back, and each vault it cannot change left as it was."""

import contextlib
import os
import shutil
import signal
import subprocess

import leasefixtures
import pytest
import secretfixtures
import secretkeyfilesfixtures
from helpers import CHECKOUT, soon, steward
from lanefixtures import hold
from leasefixtures import OTHER, host
from secretagentfixtures import as_kept, nowhere, on_path, os_keyring, unlocked
from secretfixtures import ALONE, PASSWORD, SEEN, owned
from secretkeyfilesfixtures import (
    COMPARED,
    dropping,
    hashed,
    held,
    holding,
    made_password,
    off_screen,
    originals,
    renewed,
    second,
    storing,
)
from systemfixtures import strike_as_handlers_change

from steward import children, secretkeyfiles
from steward.refusals import Refusal

# The fixtures of secret's, this command's and the lease's tests
vault = secretfixtures.vault
old = secretkeyfilesfixtures.old
lab = leasefixtures.lab

KEEP = "; keep any new password an earlier run gave it"
AGAIN = "; type this command here again. What went wrong: "
TOO = "type this command on your other machines too, once these vaults have synced there\n"


def test_each_vault_is_changed_or_left_as_it_was_and_a_rerun_does_what_is_left(old, project, tmp_path):
    # Started in one project, it changes the other's vault too, which has no custom data. One whose password
    # is typed wrong stays as it was, says why and leaves the next to go on; the rerun finds the first done.
    # The key files stay. The other project reads secrets through Secret Service, so no agent serves it.
    other, first = second(project, holding("second", data=())), old.read_bytes()
    secretfixtures.configure(other.parents[1], "secret-service")
    system = str(os_keyring(project, tmp_path))
    with dropping(project, tmp_path, system=system) as session:
        session.type("not-" + PASSWORD, f"Password for {old}".encode())
        session.type(PASSWORD, f"Password for {other}".encode())
        session.type("yes", f"to keep the present one, for {other}".encode())  # neither answer: asked again
        session.type("", b"That was neither. Type y for a new, strong password")
        status, out, err = session.done()
    assert (status, err) == (1, "") and out.startswith(f"vaults on this machine: 2\n  {old}\n  {other}\n")
    assert f"  {old}: stays as it was: the password typed does not open it{KEEP}\n" in out
    assert f"  {other}: done: the password it had alone opens it; the original is at " in out
    assert old.read_bytes() == first and not originals(old)
    assert not held(other)["keyed"] and originals(other) == [holding("second", data=())]
    with dropping(project, tmp_path, system=system) as session:
        session.type(PASSWORD, f"Password for {old}".encode())
        session.type("", f"to keep the present one, for {old}".encode())
        session.type(PASSWORD, f"Password for {other}".encode())
        status, out, err = session.done()
        assert len(secretfixtures.agents(tmp_path)) == 1  # as no keyring starts one
    assert (status, err) == (0, "") and f"  {other}: done already: its password alone opens it{KEEP}\n" in out
    assert not held(old)["keyed"] and originals(old) == [first] and len(originals(other)) == 1
    assert all((kdbx.parents[1] / "local" / "keys" / "agents.keyx").exists() for kdbx in (old, other))
    nowhere(tmp_path, out)


def test_a_new_password_is_used_once_typed_back_and_the_keyring_and_the_running_agent_then_hold_it(
    old, project, tmp_path
):
    # The present password comes from the OS keyring, with no prompt. The new one is shown on the terminal's
    # other screen alone, again after one that differs, and reaches no file, output or argv. A command that
    # needs the vault then goes through the agent, which was started anew with it, and which a Ctrl-C at the
    # terminal as it starts neither ends nor takes back into the command, to say the end a second time.
    system = str(os_keyring(project, tmp_path, "stored"))
    with unlocked(project, tmp_path, system=system) as (_, before):
        with dropping(project, tmp_path, system=system, struck=True) as session:
            session.type("y", b"to keep the present one, for ")
            new = made_password(session)
            session.type("", b"press Enter to hide it")
            session.type(PASSWORD, b"from where you saved it, for ")
            first, session.shown = session.shown, b""  # so the second showing's prompts are waited for
            assert made_password(session) == new
            session.type("", b"press Enter to hide it")
            session.type(new, b"That was not it, so it was shown again. Paste or type it from where")
            status, out, err = session.done()
            shown = first + session.shown
            agents = secretfixtures.agents(tmp_path)
            assert (status, err) == (0, "") and len(agents) == 1 and agents != [before[0]]
            assert out.count("the vaults now:") == 1
            assert steward("secret", "lock", cwd=project).returncode == 0
        assert new.encode() in shown and new.encode() not in off_screen(shown)
    assert "its new password alone opens it" in out
    assert held(old)["password"] == hashed(new) and not held(old)["keyed"]
    assert (tmp_path / "keyring" / "stored").read_text() == as_kept(new)
    nowhere(tmp_path, out)
    assert not [path for path in tmp_path.rglob("*") if path.is_file() and new.encode() in path.read_bytes()]


@pytest.mark.parametrize(
    "case",
    [
        "never typed back",
        "content lost",
        "blank lost",
        "KDBX 4",
        "app open",
        "app opened late",
        "changed late",
    ],
)
def test_a_vault_that_cannot_be_changed_safely_stays_as_it_was(old, project, tmp_path, case):
    # A new password the owner did not type back is never used; a copy that lost something is never placed,
    # nor one while the KeePassXC app may have the vault open, or over a version another put there after the
    # compare. A KDBX 4 vault, whose export lacks what attachments hold, is refused before any question but
    # its password, naming the way in the app. No copy is left behind.
    if case == "blank lost":  # a value of white space alone is content too
        old.write_bytes(holding(" "))
    if case == "KDBX 4":
        old.write_bytes(holding("first", header=ALONE))
    first = old.read_bytes()
    if "lost" in case:
        (tmp_path / "during.py").write_text("lost = {'holds': ''}")
    if case == "app open":
        (tmp_path / "app").touch()
    if case == "app opened late":
        (tmp_path / "during.py").write_text(f"if {COMPARED}: open({str(tmp_path / 'app')!r}, 'w')")
    if case == "changed late":
        first = holding("theirs")
        during = f"if {COMPARED}: open({str(old)!r}, 'wb').write({first!r})"
        (tmp_path / "during.py").write_text(during)
    with dropping(project, tmp_path) as session:
        session.type(PASSWORD)
        if case != "KDBX 4":
            session.type("y" if case == "never typed back" else "", b"to keep the present one, for ")
        if case == "never typed back":
            session.type("", b"press Enter to hide it")
            session.type("", b"from where you saved it, for ")
        if case == "app open":
            session.type("", b"quit the app, then press Enter")
        status, out, err = session.done()
    app = "the KeePassXC app still runs and may have it open; quit it and run this again"
    lost = "the changed copy does not hold exactly what the vault does now; run this again"
    why = {
        "never typed back": "refused: the new password was not typed back; any new password shown for "
        "it is not in use",
        "app open": app,
        "app opened late": app,
        "changed late": secretkeyfiles.MEANWHILE,
        "KDBX 4": "keepassxc-cli does not show all that a vault of its format, KDBX 4, holds",
    }.get(case, lost)
    assert (status, err) == (1, "") and f"  {old}: stays as it was: {why}" in out
    assert ("Database Security, Remove Key File" in out) == (case == "KDBX 4")
    assert old.read_bytes() == first and not originals(old)


@pytest.mark.parametrize("lost", [False, True], ids=["changed", "left as it was"])
def test_a_write_of_the_agent_never_crosses_the_exchange(old, project, tmp_path, lost):
    # The agent is in the middle of a lane's `secret set`, whose keepassxc-cli read the vault before the
    # change and saves it after: the command waits for it and then changes what it wrote. The agent runs again
    # afterwards, also where the vault stayed as it was. Its lock is held meanwhile, so none starts.
    lock = project / "local" / "secret" / "agent.lock"
    looked = f"""
import fcntl
if {COMPARED}:
    try:
        fcntl.flock(open({str(lock)!r}), fcntl.LOCK_EX | fcntl.LOCK_NB)
        open({str(tmp_path / "free")!r}, "w")
    except BlockingIOError:
        pass
"""
    (tmp_path / "during.py").write_text(looked + ("lost = {'holds': ''}" if lost else ""))
    with unlocked(project, tmp_path) as (_, before), dropping(project, tmp_path) as session:
        session.type(PASSWORD)
        session.asked(b"to keep the present one, for ")
        command = [CHECKOUT / "bin" / "steward", "secret", "set", "agents/app/api"]
        with subprocess.Popen(command, cwd=project, stdin=subprocess.PIPE, stderr=subprocess.PIPE) as write:
            write.stdin.write(b"written\n")
            write.stdin.close()
            soon((tmp_path / "opened").exists, "the write's read of the vault")
            session.type("", b"to keep the present one, for ")
            status, _, err = session.done()
            assert (write.wait(), write.stderr.read()) == (0, b"")
        [pid] = secretfixtures.agents(tmp_path)
        assert pid != before[0] and steward("secret", "lock", cwd=project).returncode == 0
    assert (status, err) == (int(lost), "") and held(old)["holds"] == "written"
    assert held(old)["keyed"] == lost and len(originals(old)) == (not lost)
    assert not (tmp_path / "free").exists(), "the vault's lock was free during the compare"


def test_a_version_that_lands_in_the_last_moment_is_put_back(old, project, monkeypatch):
    # No look can rule out a sync's rename right before the exchange: the version that comes out of it goes
    # back to its place, and the copy goes. An agent that gave no answer, as one does whose terminal has just
    # closed, held nothing up, and one is started with the old password.
    exchange, typed, started = secretkeyfiles._exchange, iter([PASSWORD, ""]), []

    def unanswered(*_):
        raise Refusal(secretkeyfiles.secretsocket.UNANSWERED)

    theirs = [holding("theirs")]

    def late(one, other):
        if theirs:
            other.write_bytes(theirs.pop())
        exchange(one, other)

    monkeypatch.setattr(secretkeyfiles, "_exchange", late)
    monkeypatch.setattr(secretkeyfiles.secretowner, "_typed", lambda *_: next(typed))
    monkeypatch.setattr(secretkeyfiles.secretowner, "start", lambda *with_, held: started.append(with_))
    monkeypatch.setattr(secretkeyfiles.secretclient, "asked", unanswered)
    turn = secretkeyfiles.Turn(project)
    with turn.noted():
        secretkeyfiles._dropped(turn, dict(os.environ))
    assert "".join(turn.end()) == f"stays as it was: {secretkeyfiles.MEANWHILE}"
    assert old.read_bytes() == holding("theirs") and not originals(old)
    assert started == [(project, PASSWORD.encode())]


@pytest.mark.parametrize("case", ["not kept", "locked", "stopped"])
def test_the_command_again_gives_the_keyring_a_new_password_it_did_not_keep(old, project, tmp_path, case):
    # A store that says it kept what it did not, a locked keyring, and a Ctrl-C while it stores: the vault is
    # changed and says so, the end is whole, and the agent that ran runs again with the new password. The
    # Ctrl-C stops the command, so the next project's vault, never come to, is said to be as it was; each one
    # after it, until the command has ended, cuts nothing of that. The one step the end names, the same
    # command, then gives the keyring the new password, once that keeps what it is given.
    other = second(project, holding("second")) if case == "stopped" else None
    system = os_keyring(project, tmp_path, "stored", *(["locked"] if case == "locked" else []))
    caller = tmp_path / "caller"
    does = {"not kept": "exit 0", "locked": "exit 1"}.get(
        case, f'echo $PPID > "{caller}.tmp"; mv "{caller}.tmp" "{caller}"; exec sleep 60'
    )
    storing(system, does)
    settings = {"system": str(system)}
    with unlocked(project, tmp_path) as (_, before), dropping(project, tmp_path, **settings) as session:
        if case == "locked":
            session.type(PASSWORD)
        new = renewed(session)
        if case == "stopped":
            soon(caller.exists, "the store in the OS keyring")
            with contextlib.suppress(ProcessLookupError):
                while not (session.folder / "exit").exists():
                    os.kill(int(caller.read_text()), signal.SIGINT)
        status, out, err = session.done()
        [pid] = secretfixtures.agents(tmp_path)
        assert pid != before[0] and steward("secret", "lock", cwd=project).returncode == 0
    wrong = "the command was stopped" if case == "stopped" else "the OS keyring did not keep the password"
    said = f"  {old}: changed: its new password alone opens it; the original is at "
    assert (status, err) == (130 if case == "stopped" else 1, "") and said in out
    assert f"{AGAIN}{wrong}" in out and out.endswith(TOO)
    assert held(old)["password"] == hashed(new) and not held(old)["keyed"]
    assert not other or f"  {other}: stays as it was: the command was stopped{KEEP}\n" in out
    os_keyring(project, tmp_path)
    (tmp_path / "keyring" / "locked").unlink(missing_ok=True)
    with dropping(project, tmp_path, **settings) as session:
        session.type(new, b"The password the OS keyring keeps does not open it. Password for ")
        if other:
            session.type("", f"Password for {other}".encode())
        assert f"  {old}: done already: its password alone opens it{KEEP}\n" in session.done()[1]
    assert (tmp_path / "keyring" / "stored").read_text() == as_kept(new)


@pytest.mark.parametrize("case", ["stopped", "unreadable"])
def test_a_vault_is_said_to_be_changed_from_the_moment_the_exchange_stands(
    old, project, tmp_path, monkeypatch, capsys, case
):
    # A Ctrl-C as the exchange returns, and an original that cannot be read back. A Ctrl-C at each line of the
    # end (second case: none before it) cuts and repeats nothing, and one as it is first ignored says nothing.
    exchange, say, typed = secretkeyfiles._exchange, secretkeyfiles._say, iter(["y"])
    shown, noted = [], []

    def cut(one, other):
        exchange(one, other)
        if case == "stopped":
            signal.raise_signal(signal.SIGINT)
        else:
            one.chmod(0)

    def said(*parts):
        say(*parts)
        shown.extend(parts)
        if "the vaults now:" in shown:
            signal.raise_signal(signal.SIGINT)

    on_path(monkeypatch, os_keyring(project, tmp_path, "stored"))
    monkeypatch.setattr(secretkeyfiles, "_exchange", cut)
    monkeypatch.setattr(secretkeyfiles, "_say", said)
    for name, stub in (("owned", None), ("_typed", lambda *_: next(typed)), ("strong", lambda _: "new")):
        monkeypatch.setattr(secretkeyfiles.secretowner, name, stub or (lambda *_: None))
    monkeypatch.setattr(secretkeyfiles.secretagent, "hardened", lambda: None)
    signal.signal(signal.SIGINT, children.leave)
    monkeypatch.setattr("sys.unraisablehook", noted.append)
    with monkeypatch.context() as patch:  # undone before `isolated_env` sets the handlers back
        strike_as_handlers_change(patch.setattr)
        status = secretkeyfiles.drop(project, None, dict(os.environ))
    [original] = (project / "local" / "keys").glob("agents.2*.kdbx")
    wrong = "the command was stopped" if case == "stopped" else f"[Errno 13] Permission denied: '{original}'"
    end = capsys.readouterr().out.partition("the vaults now:\n")[2]
    assert status == (130 if case == "stopped" else 1) and end == (
        f"  {old}: changed: its new password alone opens it; the original is at {original}"
        f"{AGAIN}{wrong}\n{TOO}"
    )
    assert held(old)["password"] == hashed("new") and not noted


def test_the_first_cause_is_said_where_the_agent_cannot_start_again(old, project, tmp_path):
    # A sync brings a version with another password before the exchange: that is why, not the agent's start,
    # which fails for it. The new password the owner saved is said to be unused.
    theirs = holding("theirs", password="theirs")
    lands = f"atexit.register(lambda: open({str(old)!r}, 'wb').write({theirs!r}))"
    (tmp_path / "during.py").write_text(f"import atexit\nif {COMPARED}: {lands}")
    with unlocked(project, tmp_path), dropping(project, tmp_path) as session:
        session.type(PASSWORD)
        renewed(session)
        status, out, err = session.done()
    unused = "; any new password shown for it is not in use"
    end = f"  {old}: stays as it was: {secretkeyfiles.MEANWHILE}{unused}\n"
    assert (status, err) == (1, "") and end in out
    assert old.read_bytes() == theirs and not originals(old)


@pytest.mark.parametrize("case", ["here", "elsewhere", "keyless", "moved", "never taken", "unread", "synced"])
def test_a_vault_is_changed_only_where_its_projects_lease_is_held(lab, old, project, tmp_path, case):
    # Read before a new password is asked for, and again right before the exchange, as another machine may
    # take it meanwhile. One that lacks the key file is told where to go too, not to copy that. A vault that
    # was changed there needs none here: the keyring, which keeps the old password, is given the new one.
    if case == "synced":
        old.write_bytes(holding("first", keyed=False, password="new"))
    if case == "keyless":
        (project / "local" / "keys" / "agents.keyx").unlink()
    system = os_keyring(project, tmp_path, "stored")
    first = old.read_bytes()
    if case != "never taken":
        hold(lab.origin, host(project) if case in ("here", "moved") else OTHER)
    if case == "moved":
        theirs = hold(lab.origin, OTHER, epoch=2)
        hold(lab.origin, host(project))
        moved = ["git", "-C", str(lab.origin), "update-ref", leasefixtures.lease.REF, theirs]
        moves = f"subprocess.run({moved})"
        (tmp_path / "during.py").write_text(f"import subprocess\nif {COMPARED}: {moves}")
    if case == "unread":
        shutil.rmtree(lab.origin)
    with dropping(project, tmp_path, system=str(system)) as session:
        if case == "synced":
            session.type("new", b"The password the OS keyring keeps does not open it. Password for ")
        if case == "keyless":
            session.type(PASSWORD, b"Password for ")
        if case in ("here", "moved"):
            session.type("", b"to keep the present one, for ")
        status, out, err = session.done()
    there = "; type this on the machine that holds it, and here again once the vault has synced"
    why = {
        "here": "done: the password it had alone opens it",
        "keyless": "stays as it was: the password typed does not open it: it is wrong, or the vault here is ",
        "synced": f"done already: its password alone opens it{KEEP}\n",
        "never taken": "stays as it was: LEASE: no machine holds it",
        "unread": "stays as it was: ",
    }.get(case, f"stays as it was: LEASE: held by {OTHER} since ")
    refused = case not in ("here", "synced")
    assert (status, err) == (int(refused), "") and f"  {old}: {why}" in out, out
    assert (there in out) == (refused and case != "unread") and "copy that" not in out
    assert case != "keyless" or f" LEASE: held by {OTHER} since " in out
    assert (old.read_bytes() == first) == (case != "here") and len(originals(old)) == (case == "here")
    kept = (tmp_path / "keyring" / "stored").read_text()
    assert kept == as_kept("new" if case == "synced" else PASSWORD)


def test_an_old_agent_is_replaced_though_the_keyring_has_the_new_password(old, project, tmp_path):
    # The changed vault synced in under a running agent, which would refuse every lane for its idle hour.
    system = {"system": str(os_keyring(project, tmp_path))}
    with unlocked(project, tmp_path, **system) as (_, before):
        old.write_bytes(holding("first", keyed=False, password="new"))
        os_keyring(project, tmp_path, "stored", password="new")
        with dropping(project, tmp_path, prompt=False, **system) as session:
            status, out, err = session.done()
            [pid] = secretfixtures.agents(tmp_path)
    assert (status, err) == (0, "") and f"  {old}: done already: its password alone opens it{KEEP}\n" in out
    assert pid != before[0]


@pytest.mark.parametrize("moment", ["db-edit", "export"])
def test_a_kill_leaves_a_vault_its_password_opens_and_a_rerun_changes_it(old, project, tmp_path, moment):
    # A SIGKILL while the copy is changed or compared: the vault was not touched yet, and a rerun does it all,
    # with an agent after it, as the first run ended any that ran and no keyring starts one.
    first = old.read_bytes()
    kill = f"import sys\nif sys.argv[1] == {moment!r}: os.kill(os.getppid(), 9)\n"
    (tmp_path / "during.py").write_text(kill)
    for status in (-9, 0):
        with dropping(project, tmp_path) as session:
            session.type(PASSWORD)
            session.type("", b"to keep the present one, for ")
            assert str(session.done()[0]) == str(status)
            assert len(secretfixtures.agents(tmp_path)) == (status == 0)
        assert status == 0 or old.read_bytes() == first
        (tmp_path / "during.py").unlink(missing_ok=True)
    assert not held(old)["keyed"] and first in originals(old)


@pytest.mark.parametrize("case", ["storing", "starting", "no keyring"])
def test_a_rerun_does_what_a_cut_after_the_change_left(old, project, tmp_path, case):
    # A SIGKILL while the OS keyring stores the new password, or as the agent that ran is started again: the
    # owner sees no end. The rerun gives the keyring the password, asked for where it holds the old one, or
    # starts an agent where that holds none.
    system = os_keyring(project, tmp_path, *(["stored"] if case != "no keyring" else []))
    if case == "storing":
        storing(system, "kill -9 $PPID; exit")
    else:
        changed = f"b'\"keyed\": false' in open({str(old)!r}, 'rb').read()"
        (tmp_path / "during.py").write_text(f"if sys.argv[1] == 'ls' and {changed}: os.kill(os.getppid(), 9)")
    asked = b"The password the OS keyring keeps does not open it. " if case == "storing" else b""
    settings = {"system": str(system)}
    with unlocked(project, tmp_path), dropping(project, tmp_path, **settings) as session:
        if case == "no keyring":
            session.type(PASSWORD)
        new = renewed(session)
        assert str(session.done()[0]) == "-9" and not secretfixtures.agents(tmp_path)
    assert held(old)["password"] == hashed(new) and not held(old)["keyed"]
    (tmp_path / "during.py").unlink(missing_ok=True)
    os_keyring(project, tmp_path)
    if case != "starting":
        with dropping(project, tmp_path, **settings) as session:
            session.type(PASSWORD, asked + b"Password for ")
            status, out, _ = session.done()
        assert status == 1 and f"  {old}: stays as it was: the password typed does not open it{KEEP}\n" in out
    with dropping(project, tmp_path, **settings) as session:
        if case != "starting":
            session.type(new, asked + b"Password for ")
        status, out, err = session.done()
        assert len(secretfixtures.agents(tmp_path)) == (case == "no keyring")
    assert (status, err) == (0, "") and f"  {old}: done already: its password alone opens it{KEEP}\n" in out
    assert case == "no keyring" or (tmp_path / "keyring" / "stored").read_text() == as_kept(new)


@pytest.mark.parametrize("marker", ["CLAUDECODE", None])
def test_it_refuses_outside_the_owner_s_own_terminal(old, project, tmp_path, monkeypatch, marker):
    if marker:
        monkeypatch.setenv(marker, "1")
    command, first = "steward secret drop-key-files", old.read_bytes()
    refusal = owned(command, SEEN, marker) if marker else owned(command, "stdin is no terminal")
    with dropping(project, tmp_path, tty=bool(marker), prompt=False) as session:
        assert session.done() == (1, "", f"{command}: {refusal}\n")
    assert old.read_bytes() == first
