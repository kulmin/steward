"""`steward secret drop-key-files` (`secretkeyfiles.drop`): the key file off every vault of the machine by a
checked copy, a new password only once it was typed back, and each vault it cannot change left as it was."""

import hashlib
import os
import re
import shutil
import signal
import subprocess
import sys

import leasefixtures
import pytest
import secretfixtures
import secretkeyfilesfixtures
from helpers import CHECKOUT, soon, steward
from lanefixtures import hold
from leasefixtures import OTHER, host
from secretagentfixtures import nowhere, on_path, os_keyring, unlocked
from secretfixtures import PASSWORD, SEEN, owned
from secretkeyfilesfixtures import dropping, held, holding, made_password, originals, second

from steward import secretkeyfiles

# The fixtures of secret's, this command's and the lease's tests
vault = secretfixtures.vault
old = secretkeyfilesfixtures.old
lab = leasefixtures.lab


def test_each_vault_of_the_machine_is_changed_or_left_as_it_was_and_a_rerun_does_what_is_left(
    old, project, tmp_path
):
    # Started in one project, it changes the other's vault too. One whose password is typed wrong stays as it
    # was, says why and leaves the next to go on; the rerun finds the first done. The key files stay.
    other, first = second(project, holding("second")), old.read_bytes()
    with dropping(project, tmp_path) as session:
        session.type("not-" + PASSWORD, f"Password for {old}".encode())
        session.type(PASSWORD, f"Password for {other}".encode())
        session.type("yes", f"to keep the present one, for {other}".encode())  # neither answer: asked again
        session.type("", b"That was neither. Type y for a new, strong password")
        status, out, err = session.done()
    assert (status, err) == (1, "") and out.startswith(f"vaults on this machine: 2\n  {old}\n  {other}\n")
    assert f"  {old}: stays as it was: the password typed does not open it\n" in out
    assert f"  {other}: done: its password alone opens it; the original is at {other.parents[1]}" in out
    assert old.read_bytes() == first and not originals(old)
    assert not held(other)["keyed"] and originals(other) == [holding("second")]
    with dropping(project, tmp_path) as session:
        session.type(PASSWORD, f"Password for {old}".encode())
        session.type("", f"to keep the present one, for {old}".encode())
        session.type(PASSWORD, f"Password for {other}".encode())
        status, out, err = session.done()
    assert (status, err) == (0, "") and f"  {other}: done already: its password alone opens it\n" in out
    assert not held(old)["keyed"] and originals(old) == [first] and len(originals(other)) == 1
    assert all((kdbx.parents[1] / "local" / "keys" / "agents.keyx").exists() for kdbx in (old, other))
    nowhere(tmp_path, out)


def off_screen(shown):
    """What the terminal keeps of `shown` once the screen that shows a password is left."""
    return re.sub(rb"\x1b\[\?1049h.*?\x1b\[\?1049l", b"", shown, flags=re.DOTALL)


def test_a_new_password_is_used_once_typed_back_and_the_keyring_and_the_running_agent_then_hold_it(
    old, project, tmp_path
):
    # The present password comes from the OS keyring, with no prompt. The new one is shown on the terminal's
    # other screen alone, again after one that differs, and reaches no file, output or argv. A command that
    # needs the vault then goes through the agent, which was started anew with it.
    system = str(os_keyring(project, tmp_path, "stored"))
    with unlocked(project, tmp_path, system=system) as (_, before):
        with dropping(project, tmp_path, system=system) as session:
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
            assert steward("secret", "lock", cwd=project).returncode == 0
        assert new.encode() in shown and new.encode() not in off_screen(shown)
    assert (
        "its new password alone opens it" in out and "steward secret lock && steward secret remember" in out
    )
    assert held(old)["password"] == hashlib.sha256(new.encode()).hexdigest() and not held(old)["keyed"]
    kept = (tmp_path / "keyring" / "stored").read_text()
    octal = "".join(f"\\{byte:03o}" for byte in new.encode())
    assert kept == (new.encode().hex() if sys.platform == "darwin" else octal)
    nowhere(tmp_path, out)
    assert not [path for path in tmp_path.rglob("*") if path.is_file() and new.encode() in path.read_bytes()]


@pytest.mark.parametrize(
    "case",
    [
        "never typed back",
        "content lost",
        "blank lost",
        "attachment lost",
        "lost as the second turned",
        "app open",
        "app opened late",
        "changed late",
    ],
)
def test_a_vault_that_cannot_be_changed_safely_stays_as_it_was(old, project, tmp_path, case):
    # A new password the owner did not type back is never used; a copy that lost something, one only the
    # tool's own compare shows included, is never placed; nor is one while the KeePassXC app may have the
    # vault open, or over a version another put there after the compare. No copy is left behind.
    if case == "blank lost":  # a value of white space alone is content too
        old.write_bytes(holding(" "))
    first = old.read_bytes()
    if "lost" in case:
        lost = {"holds": ""} if case in ("content lost", "blank lost") else {"unseen": ""}
        during = f"lost = {lost}\n"
        if case == "lost as the second turned":  # the vault's own merge with itself warns, though only once
            during += (
                f"turned = {str(tmp_path / 'turned')!r}\n"
                "if 'merge' in sys.argv and not os.path.exists(turned):\n"
                "    open(turned, 'w')\n"
                "    print('Entry of api[1] contains conflicting changes', file=sys.stderr)\n"
            )
        (tmp_path / "during.py").write_text(during)
    if case == "app open":
        (tmp_path / "app").touch()
    if case == "app opened late":
        (tmp_path / "during.py").write_text(f"if 'merge' in sys.argv: open({str(tmp_path / 'app')!r}, 'w')")
    if case == "changed late":
        first = holding("theirs")
        during = f"if 'merge' in sys.argv: open({str(old)!r}, 'wb').write({first!r})"
        (tmp_path / "during.py").write_text(during)
    with dropping(project, tmp_path) as session:
        session.type(PASSWORD)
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
        "never typed back": "refused: the new password was not typed back; a new password shown for it "
        "is not in use",
        "app open": app,
        "app opened late": app,
        "changed late": secretkeyfiles.MEANWHILE,
    }.get(case, lost)
    assert (status, err) == (1, "") and f"  {old}: stays as it was: {why}\n" in out
    assert old.read_bytes() == first and not originals(old)


@pytest.mark.parametrize("lost", [False, True], ids=["changed", "left as it was"])
def test_a_write_of_the_agent_never_crosses_the_exchange(old, project, tmp_path, lost):
    # The agent is in the middle of a lane's `secret set`, whose keepassxc-cli read the vault before the
    # change and saves it after: the command waits for it and then changes what it wrote. The agent runs again
    # afterwards, also where the vault stayed as it was. Its lock is held meanwhile, so none starts.
    lock = project / "local" / "secret" / "agent.lock"
    looked = f"""
import fcntl
if "merge" in sys.argv:
    try:
        fcntl.flock(open({str(lock)!r}), fcntl.LOCK_EX | fcntl.LOCK_NB)
        open({str(tmp_path / "free")!r}, "w")
    except BlockingIOError:
        pass
"""
    (tmp_path / "during.py").write_text(looked + ("lost = {'unseen': ''}" if lost else ""))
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


def test_the_line_for_another_machine_is_one_a_shell_reads(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    for root, at in ((tmp_path, "~/'client app'"), (tmp_path.parent, f"'{tmp_path.parent}/client app'")):
        line = secretkeyfiles._typed_at(root / "client app", "lock", "remember")
        assert line == f"cd {at} && steward secret lock && steward secret remember"


def test_a_version_that_lands_in_the_last_moment_is_put_back(old, project, monkeypatch):
    # No look can rule out a sync's rename right before the exchange: the version that comes out of it goes
    # back to its place, and the copy goes.
    exchange, typed = secretkeyfiles._exchange, iter([PASSWORD, ""])
    theirs = [holding("theirs")]

    def late(one, other):
        if theirs:
            other.write_bytes(theirs.pop())
        exchange(one, other)

    monkeypatch.setattr(secretkeyfiles, "_exchange", late)
    monkeypatch.setattr(secretkeyfiles.secretowner, "_typed", lambda *_: next(typed))
    turn = secretkeyfiles.Turn(project)
    with turn.noted():
        secretkeyfiles._dropped(turn, dict(os.environ))
    assert "".join(turn.end()) == f"stays as it was: {secretkeyfiles.MEANWHILE}"
    assert old.read_bytes() == holding("theirs") and not originals(old)


def at(project, action):
    """The end's words for the one step left at the root of `project`, here one outside the home folder."""
    return f"; one step is left on this machine: `cd {project} && steward secret {action}`"


@pytest.mark.parametrize("case", ["not kept", "locked", "stopped"])
def test_the_end_names_what_is_left_where_the_os_keyring_does_not_keep_a_new_password(
    old, project, tmp_path, case
):
    # A store that says it kept what it did not, a locked keyring, and a Ctrl-C while it stores: the vault is
    # changed and says so, `remember` is named, and the agent that ran runs again with the new password. The
    # Ctrl-C stops the command, so the next project's vault, never come to, is said to be as it was.
    other = second(project, holding("second")) if case == "stopped" else None
    system = os_keyring(project, tmp_path, "stored", *(["locked"] if case == "locked" else []))
    caller = tmp_path / "caller"
    does = {"not kept": "exit 0", "locked": "exit 1"}.get(
        case, f'echo $PPID > "{caller}.tmp"; mv "{caller}.tmp" "{caller}"; exec sleep 60'
    )
    for tool in ("secret-tool", "security"):
        first, _, rest = (system / tool).read_text().partition("\n")
        (system / tool).write_text(f'{first}\ncase "$1" in store|-i) {does};; esac\n{rest}')
    settings = {"system": str(system)}
    with unlocked(project, tmp_path) as (_, before), dropping(project, tmp_path, **settings) as session:
        if case == "locked":
            session.type(PASSWORD)
        session.type("y", b"to keep the present one, for ")
        new = made_password(session)
        session.type("", b"press Enter to hide it")
        session.type(new, b"from where you saved it, for ")
        if case == "stopped":
            soon(caller.exists, "the store in the OS keyring")
            os.kill(int(caller.read_text()), signal.SIGINT)
        status, out, err = session.done()
        [pid] = secretfixtures.agents(tmp_path)
        assert pid != before[0] and steward("secret", "lock", cwd=project).returncode == 0
    wrong = {"stopped": "the command was stopped", "locked": "refused: "}.get(
        case, "the OS keyring did not keep the new password"
    )
    said = f"  {old}: changed: its new password alone opens it; the original is at "
    assert (status, err) == (130 if case == "stopped" else 1, "") and said in out
    assert f"{at(project, 'remember')}. What went wrong: {wrong}" in out
    assert held(old)["password"] == hashlib.sha256(new.encode()).hexdigest() and not held(old)["keyed"]
    assert not other or f"  {other}: stays as it was: the command was stopped\n" in out


@pytest.mark.parametrize("case", ["stopped", "unreadable"])
def test_a_vault_is_said_to_be_changed_from_the_moment_the_exchange_stands(
    old, project, tmp_path, monkeypatch, case
):
    # A Ctrl-C as the exchange returns, and an original that cannot be read back.
    exchange, typed = secretkeyfiles._exchange, iter(["y"])

    def cut(one, other):
        exchange(one, other)
        if case == "stopped":
            signal.raise_signal(signal.SIGINT)
        else:
            one.chmod(0)

    on_path(monkeypatch, os_keyring(project, tmp_path, "stored"))
    monkeypatch.setattr(secretkeyfiles, "_exchange", cut)
    monkeypatch.setattr(secretkeyfiles.secretowner, "_typed", lambda *_: next(typed))
    monkeypatch.setattr(secretkeyfiles.secretowner, "strong", lambda _: "new")
    turn, stopped = secretkeyfiles.Turn(project), False
    try:
        with turn.noted():
            secretkeyfiles._dropped(turn, dict(os.environ))
    except KeyboardInterrupt:
        stopped = True
    [original] = (project / "local" / "keys").glob("agents.2*.kdbx")
    wrong = "the command was stopped" if stopped else f"[Errno 13] Permission denied: '{original}'"
    assert stopped == (case == "stopped") and "".join(turn.end()) == (
        f"changed: its new password alone opens it; the original is at {original}{at(project, 'remember')}. "
        f"What went wrong: {wrong}"
    )
    assert held(old)["password"] == hashlib.sha256(b"new").hexdigest()


def test_the_first_cause_is_said_where_the_agent_cannot_start_again(old, project, tmp_path):
    # A sync brings a version with another password before the exchange: that is why, not the agent's start,
    # which fails for it. The new password the owner saved is said to be unused.
    theirs = holding("theirs", password="theirs")
    lands = f"atexit.register(lambda: open({str(old)!r}, 'wb').write({theirs!r}))"
    last = "'merge' in sys.argv and '--key-file-from' not in sys.argv"  # the compare's last read of the vault
    (tmp_path / "during.py").write_text(f"import atexit\nif {last}: {lands}")
    with unlocked(project, tmp_path), dropping(project, tmp_path) as session:
        session.type(PASSWORD)
        session.type("y", b"to keep the present one, for ")
        new = made_password(session)
        session.type("", b"press Enter to hide it")
        session.type(new, b"from where you saved it, for ")
        status, out, err = session.done()
    unused = "; a new password shown for it is not in use"
    end = f"  {old}: stays as it was: {secretkeyfiles.MEANWHILE}{unused}{at(project, 'unlock')}\n"
    assert (status, err) == (1, "") and end in out
    assert old.read_bytes() == theirs and not originals(old)


@pytest.mark.parametrize("case", ["here", "elsewhere", "moved", "never taken", "unreadable"])
def test_a_vault_is_changed_only_on_the_machine_that_holds_its_projects_lease(
    lab, old, project, tmp_path, case
):
    # Read before any question, and again right before the exchange, as another machine may take it meanwhile.
    first = old.read_bytes()
    asked = case in ("here", "moved")
    if case != "never taken":
        hold(lab.origin, host(project) if asked else OTHER)
    if case == "moved":
        theirs = hold(lab.origin, OTHER, epoch=2)
        hold(lab.origin, host(project))
        moved = ["git", "-C", str(lab.origin), "update-ref", leasefixtures.lease.REF, theirs]
        moves = f"subprocess.run({moved})"
        (tmp_path / "during.py").write_text(f"import subprocess\nif 'merge' in sys.argv: {moves}")
    if case == "unreadable":
        shutil.rmtree(lab.origin)
    with dropping(project, tmp_path, prompt=asked) as session:
        if asked:
            session.type(PASSWORD)
            session.type("", b"to keep the present one, for ")
        status, out, err = session.done()
    there = "; only the machine that holds the project's lease, as GitHub says it now, changes its vault: "
    why = {
        "here": "done: its password alone opens it",
        "never taken": "stays as it was: LEASE: no machine holds it",
        "unreadable": "stays as it was: ",
    }.get(case, f"stays as it was: LEASE: held by {OTHER} since ")
    assert (status, err) == (int(case != "here"), "") and f"  {old}: {why}" in out, out
    assert (f"{there}type this there" in out) == (case != "here")
    assert (old.read_bytes() == first) == (case != "here") and len(originals(old)) == (case == "here")


@pytest.mark.parametrize("moment", ["db-edit", "merge"])
def test_a_kill_leaves_a_vault_its_password_opens_and_a_rerun_changes_it(old, project, tmp_path, moment):
    # A SIGKILL while the copy is changed or compared: the vault was not touched yet, and a rerun does it all.
    first = old.read_bytes()
    kill = f"import sys\nif sys.argv[1] == {moment!r}: os.kill(os.getppid(), 9)\n"
    (tmp_path / "during.py").write_text(kill)
    for status in (-9, 0):
        with dropping(project, tmp_path) as session:
            session.type(PASSWORD)
            session.type("", b"to keep the present one, for ")
            assert str(session.done()[0]) == str(status)
        assert status == 0 or old.read_bytes() == first
        (tmp_path / "during.py").unlink(missing_ok=True)
    assert not held(old)["keyed"] and first in originals(old)


@pytest.mark.parametrize("marker", ["CLAUDECODE", None])
def test_it_refuses_outside_the_owner_s_own_terminal(old, project, tmp_path, monkeypatch, marker):
    if marker:
        monkeypatch.setenv(marker, "1")
    command, first = "steward secret drop-key-files", old.read_bytes()
    refusal = owned(command, SEEN, marker) if marker else owned(command, "stdin is no terminal")
    with dropping(project, tmp_path, tty=bool(marker), prompt=False) as session:
        assert session.done() == (1, "", f"{command}: {refusal}\n")
    assert old.read_bytes() == first
