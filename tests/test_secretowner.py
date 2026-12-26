"""The actions the owner runs at the root (`secretowner`): `unlock` and `remember`, each refused before its
prompt but for the password, `forget`, and `set`, which writes a value from stdin alone through the agent."""

import contextlib
import os
import subprocess
import sys

import pytest
import secretfixtures
from helpers import CHECKOUT, TIMEOUT, steward
from secretagentfixtures import LOOKS, keepassxc, nowhere, on_path, os_keyring, terminal, unlocked
from secretfixtures import KEYED, PASSWORD, SEEN, SHAPED, configure, keyfile, logged, owned, secret_events
from wording import LOCKED, keyless

from steward import cli, safefiles, secretsocket

# The fixture of secret's tests
vault = secretfixtures.vault


@pytest.mark.parametrize(
    "markers",
    [
        ("CLAUDECODE",),
        ("CODEX_THREAD_ID",),
        ("CODEX_SESSION_ID",),
        ("CODEX_THREAD_ID", "CODEX_SESSION_ID", "CLAUDECODE"),
        (),
    ],
    ids=["CLAUDECODE", "CODEX_THREAD_ID", "CODEX_SESSION_ID", "several", "none"],
)
def test_unlock_refuses_under_an_agent_s_markers_or_without_a_terminal(
    vault, project, tmp_path, monkeypatch, markers
):
    # A lane can start `unlock` too, and show its prompt: under an agent's markers, or with no terminal on
    # stdin, it refuses before any prompt (OWNER's raises), any tool and any socket. It leads with the fix and
    # names the first marker alone, however many are set (#534).
    configure(project, "keepassxc")
    for marker in markers:
        monkeypatch.setenv(marker, "1")
    command = "steward secret unlock"
    refusal = owned(command, SEEN, min(markers)) if markers else owned(command, "stdin is no terminal")
    with terminal(project, tmp_path, "secret", "unlock", tty=bool(markers), prompt=False) as session:
        assert session.done() == (1, "", f"steward secret unlock: {refusal}\n")
    assert not vault.exists() and not (project / "local" / "secret").exists()


def test_unlock_that_leads_its_own_session_refuses_before_the_prompt(vault, project, tmp_path):
    # As `ssh -t host steward secret unlock` runs it: the session ends when unlock exits, which would end the
    # agent at once.
    configure(project, "keepassxc")
    leads = (
        "refused: unlock leads its own session, which ends when it exits, and the agent with it; run it "
        "from a shell at that terminal (`ssh -t host`, then `steward secret unlock`)"
    )
    with terminal(project, tmp_path, "secret", "unlock", prompt=False, lead=True) as session:
        assert session.done() == (1, "", f"steward secret unlock: {leads}\n")
    assert not vault.exists() and not (project / "local" / "secret").exists()


@pytest.mark.parametrize(
    "check",
    [
        "cwd: unreadable",
        "chdir: EPERM",
        "socket: a directory",
        "socket: a link",
        "vault: absent",
        "vault: a FIFO",
        "vault: empty",
        "vault: KeePass 1",
        "vault: the signature's first 4 bytes alone",
    ],
)
def test_unlock_refuses_every_check_but_the_password_s_before_its_prompt(vault, project, tmp_path, check):
    # Every check of unlock's that needs no password comes before its prompt (#423), so the owner never types
    # it for a refusal: after its markers, terminal and session (the rows above), its folder
    # (`test_each_step_..._shows[unlock-...]`) and its lock (`test_one_agent_holds_...`), the working
    # directory it opens to come back to and the chdir into the folder, each refusing as its step of DESIGN
    # §6.5's table; then anything but a socket at the socket's name, a link by `lstat` and never through it;
    # and the vault by its cause, where only keepassxc-cli's exit 1 after the prompt showed it, whatever the
    # password: absent, unopenable or no regular file (a FIFO, opened without blocking), or without KDBX's
    # 8-byte signature (an empty one, a KeePass 1 database's, which differs in its fifth byte, and a file of
    # the first 4 alone). No prompt shows
    # (OWNER's raises) and no keepassxc-cli runs. A chdir a sandbox's rule refuses is faked (EPERM); the rest
    # is real.
    configure(project, "keepassxc")
    folder, cwd = project / "local" / "secret", project / "dark"
    kdbx, sock = project / "vault" / "agents.kdbx", folder / secretsocket.SOCKET
    headers = {
        "vault: empty": b"",
        "vault: KeePass 1": bytes.fromhex("03d9a29a65fb4bb5"),
        "vault: the signature's first 4 bytes alone": bytes.fromhex("03d9a29a"),
    }
    refusals = {
        "cwd: unreadable": "refused: steward cannot open the directory it runs in, to come back to it from "
        "the agent's folder; run this from a directory it can read and search. The system said: [Errno 13] "
        "Permission denied: '.'",
        "chdir: EPERM": f"refused: steward cannot reach {folder}, the agent's folder: the system does not "
        "permit it (EPERM), which no permission bit or flag gives here, as a sandbox such as a Codex lane's "
        "refuses it; run this outside one, as at the owner's own terminal. The system said: [Errno 1] "
        f"Operation not permitted: '{folder}'",
        "socket: a directory": f"{sock} is a link, a FIFO or another file steward did not make: remove it, "
        "and steward makes it anew",
        "socket: a link": f"{sock} is a link, so steward does not use it: {safefiles.REMEDY}. It leads to: "
        "elsewhere",
        "vault: absent": f"refused: there is no vault at {kdbx}; put the vault there, then unlock again",
        "vault: a FIFO": f"refused: steward cannot open the vault at {kdbx}. The system said: [Errno 22] not "
        f"a regular file: '{kdbx}'",
        **dict.fromkeys(
            headers, f"refused: the vault at {kdbx} is not a KeePass database; put the vault there"
        ),
    }
    settings = {"unreached": str(folder)} if check == "chdir: EPERM" else {}
    if check == "cwd: unreadable":
        cwd.mkdir(mode=0o300)
        settings = {"cwd": str(cwd)}
    elif check == "socket: a directory":
        folder.mkdir()
        sock.mkdir()
    elif check == "socket: a link":  # dangling, which a stat through it takes for no socket at all
        folder.mkdir()
        sock.symlink_to("elsewhere")
    elif check == "vault: absent":
        kdbx.unlink()
    elif check == "vault: a FIFO":
        kdbx.unlink()
        os.mkfifo(kdbx)
    elif check in headers:
        kdbx.write_bytes(headers[check])
    try:
        with terminal(project, tmp_path, "secret", "unlock", prompt=False, **settings) as session:
            assert session.done() == (1, "", f"steward secret unlock: {refusals[check]}\n")
    finally:
        if cwd.exists():
            cwd.chmod(0o700)
    assert not vault.exists()


@pytest.mark.parametrize("key", ["here", "absent", "empty", "unreadable", "a FIFO"])
def test_a_vault_that_does_not_open_names_its_key_file_only_where_none_is_here(vault, project, tmp_path, key):
    # keepassxc-cli exits 1 for a wrong password and for a key file it was not given alike. With a key file
    # here, a wrong password takes one try of each kind and no more; with none it could use, the password may
    # as well be right and the vault an old one, so the refusal names each cause and that step, after one try.
    configure(project, "keepassxc")
    (project / "vault" / "agents.kdbx").write_bytes(KEYED)
    path = keyfile(project, b"" if key == "empty" else b"key")
    if key in ("absent", "a FIFO"):
        path.unlink()
    if key == "a FIFO":  # which keepassxc-cli would wait on until its deadline
        os.mkfifo(path)
    if key == "unreadable":
        path.chmod(0)
    with terminal(
        project, tmp_path, "secret", "unlock", system=str(os_keyring(project, tmp_path))
    ) as session:
        session.type("not-" + PASSWORD if key == "here" else PASSWORD)
        said = session.done()
    either = "" if key == "here" else keyless(project)
    refused = f"refused: keepassxc-cli could not read it (exit 1){either}. The vault: "
    assert said == (1, "", f"steward secret unlock: {refused}{project / 'vault' / 'agents.kdbx'}\n")
    keyed = keepassxc(project, "ls", "", keyed=True) if key == "here" else ""
    assert vault.read_text() == keepassxc(project, "ls", "") + keyed


@pytest.mark.parametrize("case", ["agent markers", "no terminal", "unreachable", "wrong password"])
def test_remember_keeps_only_a_password_that_opens_the_vault(vault, project, tmp_path, monkeypatch, case):
    # Only the owner, at a terminal of their own, is asked; a keyring that does not answer refuses before the
    # prompt; a password keepassxc-cli does not open the vault with is kept nowhere.
    configure(project, "keepassxc")
    system = os_keyring(project, tmp_path, *(["unreachable"] if case == "unreachable" else []))
    if case == "agent markers":
        monkeypatch.setenv("CLAUDECODE", "1")
    asks = case == "wrong password"
    with terminal(
        project, tmp_path, "secret", "remember", tty=case != "no terminal", prompt=asks, system=str(system)
    ) as session:
        if asks:
            session.type("not-" + PASSWORD)
        status, out, err = session.done()
    vault_path = project / "vault" / "agents.kdbx"
    assert (status, out) == (1, "") and err == "steward secret remember: " + {
        "agent markers": owned("steward secret remember", SEEN, "CLAUDECODE"),
        "no terminal": owned("steward secret remember", "stdin is no terminal"),
        "unreachable": f"refused: {LOOKS} could not look for it (exit 1). The vault: {vault_path}",
        "wrong password": f"refused: keepassxc-cli could not read it (exit 1){keyless(project)}. The vault: "
        f"{vault_path}",
    }[case] + "\n"
    assert not (tmp_path / "keyring" / "stored").exists()


def test_forget_removes_the_password_and_a_locked_keyring_keeps_it(
    vault, project, tmp_path, monkeypatch, capfd
):
    # forget clears the entry, and again with none; a locked keyring keeps it, which forget says.
    system = os_keyring(project, tmp_path, "stored", "locked")
    on_path(monkeypatch, system)
    assert cli.main(["secret", "forget"]) == 1
    assert capfd.readouterr().err == (
        "steward secret forget: refused: the OS keyring still holds the vault's password, as it is locked; "
        "unlock it first\n"
    )
    (tmp_path / "keyring" / "locked").unlink()
    assert cli.main(["secret", "forget"]) == 0 and cli.main(["secret", "forget"]) == 0
    assert capfd.readouterr() == ("", "")
    assert not (tmp_path / "keyring" / "stored").exists()


@pytest.mark.parametrize(
    "argv, error",
    [
        (
            ["secret", "set", "agents/app/api", SHAPED],
            "unrecognized arguments (1), which steward does not repeat: one may be a secret",
        ),
        (
            ["secret", SHAPED],
            "steward withheld what it did not write, which holds a secret-shaped string (GitHub token): "
            "withheld",
        ),
    ],
    ids=["a value to set", "a usage error"],
)
def test_a_value_given_as_an_argument_is_refused_and_never_repeated(vault, project, argv, error):
    # `secret set` takes its value on stdin alone: one given as an argument is refused before anything runs,
    # and no usage error repeats what it was given when that may be a secret.
    done = steward(*argv, cwd=project)
    assert (done.returncode, done.stdout) == (2, "")
    assert done.stderr.endswith(f": error: {error}\n") and SHAPED not in done.stderr
    assert not vault.exists() and not secret_events(project)


@pytest.mark.parametrize(
    "entry, calls",
    [("agents/app/api", ["edit"]), ("agents/app/new", ["edit", "ls", "add"])],
    ids=["edit", "add"],
)
def test_set_writes_a_piped_value_through_the_agent_alone(vault, project, tmp_path, entry, calls):
    # The owner pipes the value. The agent logs the write by name, then hands the value to keepassxc-cli on
    # its stdin, after the vault's password: `edit -p` replaces the entry's password, keeping the old one in
    # its history; an entry it cannot edit, as there is none, `add -p` makes, once `ls` shows that the vault
    # opens. Neither the value nor the password reaches argv, steward's output or the log.
    configure(project, "keepassxc")
    with unlocked(project, tmp_path):
        done = steward("secret", "set", entry, cwd=project, stdin=f"{SHAPED}\n")
    assert (done.returncode, done.stdout, done.stderr) == (0, "", "")
    assert (tmp_path / "written").read_text() == SHAPED
    ls = keepassxc(project, "ls", "")
    tried = [ls if call == "ls" else keepassxc(project, call, "-p", entry) for call in calls]
    assert vault.read_text() == ls + "".join(tried)
    [written] = secret_events(project)
    data = {"entry": entry, "field": "password"}
    assert (written["kind"], written["data"], written["actor"]) == ("secret.write", data, "root")
    assert SHAPED.encode() not in logged(project)
    nowhere(tmp_path, done.stdout, done.stderr)


def test_set_takes_a_value_typed_at_a_terminal_without_echo(vault, project, tmp_path):
    configure(project, "keepassxc")
    with unlocked(project, tmp_path), terminal(project, tmp_path, "secret", "set", "agents/app/api") as typed:
        typed.type(SHAPED, prompt=b"Value: ")
        assert typed.done() == (0, "", "")
    assert (tmp_path / "written").read_text() == SHAPED
    assert SHAPED.encode() not in typed.shown, "the value was echoed"


ONE_LINE = "refused: the value must be one line of 1 to 65536 bytes, without a NUL"
EMPTY = (
    "stdin is empty or only whitespace, so there is nothing to read: pipe the value or type it at a terminal"
)
# Refused once stdin is read, with the vault unlocked
READ = (EMPTY, ONE_LINE)


@pytest.mark.parametrize(
    "backend, argv, stdin, refusal",
    [
        (
            "secret-service",
            ["agents/app/api"],
            SHAPED,
            "refused: `steward secret set` writes through keepassxc-cli; writes through Secret Service are "
            "unverified",
        ),
        (
            "keepassxc",
            ["agents/app/api", "--field", "notes"],
            SHAPED,
            "refused: keepassxc-cli writes an entry's password, TOTP secret or URL only. The field: notes",
        ),
        ("keepassxc", ["agents/app/api"], SHAPED, LOCKED),
        ("keepassxc", ["agents/app/api"], "", EMPTY),
        ("keepassxc", ["agents/app/api"], " \n", EMPTY),
        ("keepassxc", ["agents/app/api"], f"{SHAPED}\nmore\n", ONE_LINE),
        ("keepassxc", ["agents/app/api"], "a" * 65537, ONE_LINE),
    ],
    ids=[
        "secret-service",
        "another field",
        "a locked vault",
        "empty",
        "blank",
        "two lines",
        "too long",
    ],
)
def test_set_refuses_before_it_asks_the_agent(vault, project, tmp_path, backend, argv, stdin, refusal):
    # Secret Service, which steward does not write through; a field keepassxc-cli cannot write; a locked
    # vault, each before stdin is read, so its offset is unmoved; and then, with the vault unlocked, an empty
    # stdin or a value keepassxc-cli cannot take as one line. None reaches the agent: the vault is unchanged.
    configure(project, backend)
    (tmp_path / "stdin").write_text(stdin)
    agent = unlocked(project, tmp_path) if refusal in READ else contextlib.nullcontext()
    with agent, (tmp_path / "stdin").open("rb") as piped:
        command = [CHECKOUT / "bin" / "steward", "secret", "set", *argv]
        done = subprocess.run(
            command, cwd=project, stdin=piped, capture_output=True, text=True, timeout=TIMEOUT
        )
        offset = os.lseek(piped.fileno(), 0, os.SEEK_CUR)
    assert (done.returncode, done.stdout, done.stderr) == (1, "", f"steward secret set: {refusal}\n")
    assert refusal in READ or offset == 0, "stdin was read"
    calls = vault.read_text() if vault.exists() else ""
    assert calls == (keepassxc(project, "ls", "") if refusal in READ else "") and not secret_events(project)


def test_set_refuses_a_closed_stdin_whatever_file_took_its_descriptor(vault, project, tmp_path):
    # With stdin closed, the next file opened takes descriptor 0: here one holding a value-shaped line, which
    # must never reach the vault as the value. Python itself, in UTF-8 mode so the launcher never execs again,
    # opens it, then runs the launcher.
    configure(project, "keepassxc")
    (tmp_path / "stray").write_text(f"{SHAPED}\n")
    stray = "import os, runpy, sys; assert os.open(sys.argv[1], os.O_RDONLY) == 0; sys.argv[:2] = []; "
    stray += "runpy.run_path(sys.argv[0])"
    command = [sys.executable, "-X", "utf8", "-c", stray, tmp_path / "stray", CHECKOUT / "bin" / "steward"]
    with unlocked(project, tmp_path):
        done = subprocess.run(
            ["sh", "-c", 'exec "$0" "$@" <&-', *command, "secret", "set", "agents/app/api"],
            cwd=project,
            capture_output=True,
            text=True,
            timeout=TIMEOUT,
        )
    closed = "stdin is closed, so there is nothing to read: pipe the value or type it at a terminal"
    assert (done.returncode, done.stdout, done.stderr) == (1, "", f"steward secret set: {closed}\n")
    assert vault.read_text() == keepassxc(project, "ls", "") and not secret_events(project)
