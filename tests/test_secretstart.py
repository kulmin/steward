"""An agent started from the OS keyring with no prompt (`secretstart`), the keyrings it reads (`oskeyring`),
and doctor's line that says whether it does."""

import contextlib
import fcntl
import getpass
import os
import signal
import sys

import pytest
import secretfixtures
from helpers import soon
from secretagentfixtures import LOOKS, keepassxc, looked, nowhere, on_path, os_keyring, terminal
from secretfixtures import DEAD, PASSWORD, READ, UNLOCKED, VALUE, agents, configure, keyfile, secret_events
from wording import keyless

from steward import (
    cli,
    config,
    doctor,
    locks,
    oskeyring,
    process,
    secretagent,
    secretclient,
    secretsocket,
    secretstart,
)
from steward.keepassxc import UNMADE

# The fixture of secret's tests
vault = secretfixtures.vault


REMEMBERED = (
    "remembered: a command that needs the vault starts the agent from the OS keyring with no prompt, until "
    "`steward secret forget`\n"
)


@pytest.mark.parametrize("ending", ["lock", "logout"])
def test_a_command_that_needs_the_vault_starts_the_agent_from_the_os_keyring_with_no_prompt(
    vault, project, tmp_path, monkeypatch, ending
):
    # The owner keeps the password in the OS keyring once, at their terminal, where it is checked first; then
    # a command in a fresh shell, with no terminal, finds no agent and starts one from the keyring with no
    # prompt. The agent is tied to no terminal: it outlives that command's session and serves the next
    # caller, until a lock or the end of the owner's login (their runtime directory gone). The password went
    # only through the tools' stdin and stdout: never argv, an environment, a log, an event or any output;
    # and only the agent, not dumpable, read it from the keyring, never the command that started it.
    if ending == "logout" and LOOKS == "security":
        pytest.skip("macOS's login is the screen's, which no row ends")
    configure(project, "keepassxc")
    system, runtime = os_keyring(project, tmp_path), tmp_path / "run"
    runtime.mkdir(mode=0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    with terminal(project, tmp_path, "secret", "remember", system=str(system)) as session:
        session.type(PASSWORD)
        assert session.done() == (0, REMEMBERED, "")
    assert PASSWORD.encode() not in session.shown, "the password was echoed"
    script = f'printf %s "$T" > "{tmp_path / "got"}"'
    argv = ["secret", "run", "--env", "T=agents/app/api", "--", "sh", "-c", script]
    with terminal(project, tmp_path, *argv, tty=False, prompt=False, system=str(system)) as session:
        said = session.done()
    assert said == (0, "", "") and (tmp_path / "got").read_text() == VALUE
    assert LOOKS == "security" or (tmp_path / "keyring" / "reader").read_text() == "0\n"
    [pid] = agents(tmp_path)
    running = pid, process.start_time(pid)
    try:
        assert secretclient.asked(project, READ, None) == {"values": [VALUE], "files": []}
        if ending == "lock":
            assert cli.main(["secret", "lock"]) == 0
        else:
            runtime.rmdir()
        soon(lambda: not process.alive(*running), "end of the agent")
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)
    look, ls = looked(project), keepassxc(project, "ls", "")
    kept = project / "vault" / "agents.kdbx"
    attributes = f"service steward vault {kept}"
    store = f"secret-tool store --label=steward: the password of {kept} {attributes}"
    read = f"secret-tool lookup {attributes}"
    if LOOKS == "security":
        store, read = "security -i", f"{look[:-1]} -w"
    assert (tmp_path / "keyring-argv").read_text() == f"{look}{store}\n{look}{look}{read}\n"
    show = keepassxc(project, "show", "-s", "-a", "password", "agents/app/api")
    assert vault.read_text() == ls + ls + show + show
    nowhere(tmp_path, *said[1:])


@pytest.mark.parametrize(
    "state, refusal, calls",
    [
        (
            (),
            "the OS keyring holds no password for it; the owner unlocks it with `steward secret unlock` at "
            "their own terminal, or keeps its password there with `steward secret remember` at that "
            "terminal, so that steward unlocks it with no prompt",
            "gdbus",
        ),
        (
            ("stored", "locked"),
            "the OS keyring that holds its password is locked; the owner unlocks it with `steward secret "
            "unlock` at their own terminal, or unlocks the OS keyring, as logging in does",
            "gdbus",
        ),
        (
            ("stored", "unreachable"),
            f"steward cannot look into the OS keyring: {LOOKS} could not look for it (exit 1); the owner "
            "unlocks it with `steward secret unlock` at their own terminal, or runs this where the OS "
            "keyring answers, as in their desktop session",
            "gdbus",
        ),
        (
            None,
            "this host has no OS keyring steward reads (Secret Service through secret-tool and gdbus, or on "
            "macOS the Keychain through security); the owner unlocks it with `steward secret unlock` at "
            "their own terminal",
            "",
        ),
    ],
    ids=["missing", "locked keyring", "unreachable", "no backend"],
)
def test_with_no_agent_and_no_password_from_the_os_keyring_a_read_refuses_naming_both_remedies(
    vault, project, tmp_path, monkeypatch, capfd, state, refusal, calls
):
    # A keyring with no entry, a locked one and one that does not answer each refuse, before any prompt
    # (the vault fixture's raises), any agent and any event; the look reads no secret, so a locked keyring
    # shows no prompt of its own; a host with no keyring tool names the terminal's unlock alone.
    configure(project, "keepassxc")
    system = os_keyring(project, tmp_path, *(state or ()))
    if state is None:
        for tool in ("secret-tool", "gdbus", "security"):
            (system / tool).unlink()
    on_path(monkeypatch, system)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    argv = ["secret", "run", "--env", "T=agents/app/api", "--", str(tmp_path / "cmd")]
    assert cli.main(argv) == 1
    assert capfd.readouterr() == ("", f"steward secret run: refused: the vault is locked, and {refusal}\n")
    logged = (tmp_path / "keyring-argv").read_text() if calls else ""
    assert logged == (looked(project) if calls else "")
    assert not vault.exists() and not agents(tmp_path) and not secret_events(project)


@pytest.mark.parametrize("key", ["here", "absent"])
def test_a_password_the_os_keyring_holds_that_no_longer_opens_the_vault_names_remember_and_forget(
    vault, project, tmp_path, monkeypatch, key
):
    # The owner changed the vault's password on another machine and the vault synced: the agent the keyring
    # starts checks the old one, keepassxc-cli refuses it, and the command refuses naming the keyring's
    # remedies; no agent stays. With no key file here, the vault may be an old one that needs it, as on a new
    # machine whose keyring holds the right password: the refusal names that step too.
    configure(project, "keepassxc")
    if key == "here":
        keyfile(project)
    system = os_keyring(project, tmp_path, "stored", password="old-" + PASSWORD)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    argv = ["secret", "run", "--env", "T=agents/app/api", "--", "true"]
    either = "" if key == "here" else keyless(project)
    with terminal(project, tmp_path, *argv, tty=False, prompt=False, system=str(system)) as session:
        assert session.done() == (
            1,
            "",
            "steward secret run: refused: the vault is locked, and the password the OS keyring holds does "
            f"not open it, as when it was changed on another machine (keepassxc-cli exit 1){either}; the "
            "owner unlocks it with `steward secret unlock` at their own terminal, or keeps the new one there "
            "with `steward secret remember` at that terminal, or removes the old one with `steward secret "
            "forget`\n",
        )
    assert not agents(tmp_path)


@pytest.mark.parametrize("start", ["keyring", "unlock"])
def test_an_agent_holds_no_descriptor_of_its_starter_s_caller_and_starts_with_0_to_2_closed(
    vault, project, tmp_path, monkeypatch, start
):
    # A command run as cron runs one under flock(1): a lock of its caller's on a descriptor above 2 and,
    # for the keyring's start, fds 0-2 closed (unlock reads its terminal on 0). The agent starts and holds
    # the vault's lock; the caller's lock is free once the command ended, though the agent runs on.
    configure(project, "keepassxc")
    job, folder = tmp_path / "job.lock", project / "local" / "secret"
    if start == "keyring":
        system = os_keyring(project, tmp_path, "stored")
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
        got = tmp_path / "got"
        script = f'printf %s "$T" > "{got}"'
        argv = ["secret", "run", "--env", "T=agents/app/api", "--", "sh", "-c", script]
        settings = {"system": str(system), "closed": [0, 1, 2], "flocked": str(job)}
        with terminal(project, tmp_path, *argv, tty=False, prompt=False, **settings) as session:
            assert session.done() == (0, "", "")
        assert got.read_text() == VALUE
    else:
        with terminal(project, tmp_path, "secret", "unlock", flocked=str(job)) as session:
            session.type(PASSWORD)
            assert session.done() == (0, UNLOCKED, "")
    [pid] = agents(tmp_path)
    running = pid, process.start_time(pid)
    try:
        assert locks.held(folder / secretsocket.LOCK, top=folder.parent, cause="")

        def free():
            with open(job, "rb") as file:
                try:
                    fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return False
            return True

        soon(free, "release of its starter's caller's lock by the agent")
        assert process.alive(*running)
    finally:
        os.kill(pid, signal.SIGKILL)
        soon(lambda: not process.alive(*running), "end of the agent at a SIGKILL")


def test_on_macos_the_keychain_keeps_reads_and_forgets_the_password_off_argv(
    vault, project, tmp_path, monkeypatch, capfd
):
    # On macOS the Keychain, through `security`: remember gives `security -i` its command on stdin, never in
    # argv; the item holds the password's hex, which a read turns back; a look reads no secret; exit 44 is no
    # item and 36 a locked keychain, each refused naming both remedies; forget deletes the item. An agent the
    # keychain starts sees a login while /dev/console is the owner's, and its end once it is not. Faked: CI
    # runs Linux alone.
    configure(project, "keepassxc")
    on_path(monkeypatch, os_keyring(project, tmp_path))
    console, stat = [os.getuid() + 1], os.stat
    with monkeypatch.context() as mac:  # the fixture's look for agents after the row reads Linux's /proc
        mac.setattr(sys, "platform", "darwin")
        mac.setattr(secretagent, "hardened", lambda: None)  # this process's core limit and ptrace stay
        mac.setattr(getpass, "getpass", lambda prompt: PASSWORD)
        mac.setattr(os, "isatty", lambda fd: True)
        assert cli.main(["secret", "remember"]) == 0
        assert capfd.readouterr() == (REMEMBERED, "")
        found, vault_path = oskeyring.keyring(config.load(project)), project / "vault" / "agents.kdbx"
        assert isinstance(found, oskeyring.Keychain)
        assert (found.look(), found.read()) == ("stored", PASSWORD.encode())
        (tmp_path / "keyring" / "locked").touch()
        assert found.look() == "locked"
        with pytest.raises(secretsocket.NoAgent) as locked:
            found.read()
        assert str(locked.value).startswith(
            "refused: the vault is locked, and the OS keyring that holds its password is locked; "
        )
        (tmp_path / "keyring" / "locked").unlink()
        assert cli.main(["secret", "forget"]) == 0 and found.look() == "missing"
        owned = os.stat_result((0o20620, 0, 0, 1, 0, 0, 0, 0, 0, 0))
        mac.setattr(
            os,
            "stat",
            lambda path, *args, **kwargs: (
                os.stat_result((*owned[:4], console[0], *owned[5:]))
                if path == "/dev/console"
                else stat(path, *args, **kwargs)
            ),
        )
        assert secretstart._login({}) is None  # another's, as at macOS's login window
        console[0] = os.getuid()
        present = secretstart._login({})
        assert present()
        console[0] += 1  # the owner logged out
        assert not present()
    find = f"security find-generic-password -s steward -a {vault_path}"
    assert (tmp_path / "keyring-argv").read_text() == (
        f"{find}\nsecurity -i\n{find}\n{find}\n{find} -w\n{find}\n{find} -w\n"
        f"security delete-generic-password -s steward -a {vault_path}\n{find}\n{find}\n"
    )
    nowhere(tmp_path)


def test_doctor_shows_whether_the_agent_starts_from_the_os_keyring_without_reading_it(
    vault, project, tmp_path, monkeypatch
):
    # The `secret.keyring` line, by the login and the look alone: no secret-tool runs, so no password is
    # read; with no login, never `on`, as no command starts the agent then.
    configure(project, "keepassxc")
    system = os_keyring(project, tmp_path)
    on_path(monkeypatch, system)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))

    def line():
        report = doctor.diagnose(None, dict(os.environ), project)
        [found] = [(c["status"], c["detail"]) for c in report["checks"] if c["name"] == "secret.keyring"]
        return found

    assert line() == (
        "OK",
        "off: the OS keyring holds no password for the vault; `steward secret remember` keeps it",
    )
    (tmp_path / "keyring" / "stored").write_text("\\160")
    assert line() == (
        "OK",
        "on: the OS keyring holds the vault's password, so the agent starts with no prompt",
    )
    if LOOKS == "gdbus":  # on macOS the login is the screen's
        monkeypatch.delenv("XDG_RUNTIME_DIR")
        assert line() == ("OK", f"off: {oskeyring.NO_LOGIN}")
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    (tmp_path / "keyring" / "locked").touch()
    assert line() == (
        "WARN",
        "the vault's password is in the OS keyring, but the OS keyring that holds its password is locked: "
        "unlock it",
    )
    (tmp_path / "keyring" / "unreachable").touch()
    assert line() == (
        "OK",
        f"off: steward cannot look into the OS keyring: {LOOKS} could not look for it (exit 1)",
    )
    vault_path = project / "vault" / "agents.kdbx"
    vault_path.parent.chmod(0)  # never read as no vault, which would name `create`
    try:
        status, said = line()
    finally:
        vault_path.parent.chmod(0o700)
    assert status == "WARN" and said.startswith(
        f"off: steward cannot look at {vault_path} (Permission denied)"
    )
    vault_path.unlink()  # a project whose vault is still to be made (#584), whatever the keyring holds
    assert line() == ("WARN", f"off: {UNMADE}")
    vault_path.symlink_to(tmp_path / "nothing")  # a link to nothing is never read as no vault: the file's
    assert UNMADE not in line()[1]
    vault_path.unlink()
    vault_path.parent.rmdir()
    vault_path.parent.symlink_to(tmp_path / "nothing")  # and the folder's
    assert line() == ("WARN", f"off: {DEAD.format(vault_path.parent)}")
    assert "secret-tool" not in (tmp_path / "keyring-argv").read_text()
