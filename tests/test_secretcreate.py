"""`steward secret create` (`secretowner.create`): the vault, its key file and its groups made with the
password on stdin alone, every refusal before the prompt, and nothing left after a failure or a signal, so a
rerun makes the vault."""

import errno
import os
import re
import signal
import stat

import pytest
import secretfixtures
from helpers import soon
from secretagentfixtures import nowhere, terminal
from secretfixtures import DEAD, PASSWORD, SEEN, configure, left, owned

from steward import secretagent

# The fixture of secret's tests
vault = secretfixtures.vault


def created(project):
    """The vault and the key file `secret create` makes, both removed: the vault fixture puts fakes there."""
    made = project / "vault" / "agents.kdbx", project / "local" / "keys" / "agents.keyx"
    for path in made:
        path.unlink()
    return made


NEXT = (
    "; `steward secret remember` keeps the vault's password in the OS keyring, or `steward secret unlock` "
    "opens it"
)


@pytest.mark.parametrize("backend", ["keepassxc", "secret-service"])
def test_create_makes_the_vault_its_key_file_and_groups_with_the_password_on_stdin_alone(
    vault, project, tmp_path, backend
):
    # The owner types the new password twice at their own terminal; keepassxc-cli gets it on its stdin alone,
    # never in argv or its environment, and makes the vault and its key file, the owner's alone from their
    # making (umask 077, here over the suite's 022) and the key file mode 600 after; then a group for each
    # level of the prefix. It makes them under names of the run's own, each linked in at its path once whole,
    # and leaves no other name. The next step it names is the backend's: on secret-service, where
    # `remember` and `unlock` refuse, none.
    configure(project, backend)
    kdbx, key = created(project)
    mask = os.umask(0o022)
    try:
        with terminal(project, tmp_path, "secret", "create") as session:
            session.type(PASSWORD, b"New password for ")
            session.type(PASSWORD, b"Repeat the password for ")
            status, out, err = session.done()
    finally:
        os.umask(mask)
    assert (status, err) == (0, "") and out == (
        f"created: the vault at {kdbx}, with the group agents/app/, and its key file at {key}, mode 600, "
        f"which never syncs: copy it to each other machine by hand{NEXT if backend == 'keepassxc' else ''}\n"
    )
    first, *groups = vault.read_text().splitlines()
    staged = re.fullmatch(
        rf"keepassxc-cli db-create -q --set-key-file ({re.escape(str(key.parent))}/\.agents\.keyx\.\w+/agents"
        rf"\.keyx) -p ({re.escape(str(kdbx.parent))}/\.agents\.kdbx\.\w+/agents\.kdbx)",
        first,
    )
    assert staged and groups == [
        f"keepassxc-cli mkdir -q -k {staged[1]} {staged[2]} {g}" for g in ("agents", "agents/app")
    ]
    assert left(kdbx, key) == (["agents.kdbx"], ["agents.keyx"]) and kdbx.read_bytes() == secretagent.KDBX
    assert (tmp_path / "made-mode").read_text() == "600\n" and stat.S_IMODE(key.stat().st_mode) == 0o600
    assert PASSWORD.encode() not in session.shown, "the password was echoed"
    nowhere(tmp_path, out, err)


@pytest.mark.parametrize(
    "case",
    [
        "agent markers",
        "no terminal",
        "no prefix",
        "vault",
        "link",
        "dead folder",
        "secret-service",
        "key file",
    ],
)
def test_create_refuses_before_its_prompt_and_makes_nothing(vault, project, tmp_path, monkeypatch, case):
    # Only the owner, at a terminal of their own, is asked, and never for a refusal: a prefix that names no
    # group, or a vault or a key file already there, a link to nothing included, refuses first. The refusal
    # for a vault names the backend's next step: none on secret-service.
    backend = "secret-service" if case == "secret-service" else "keepassxc"
    configure(project, backend, "" if case == "no prefix" else "agents/app/")
    kdbx, key = project / "vault" / "agents.kdbx", project / "local" / "keys" / "agents.keyx"
    if case not in ("vault", "secret-service"):
        kdbx.unlink()
    if case != "key file":
        key.unlink()
    if case == "link":
        kdbx.symlink_to(tmp_path / "nothing")
    if case == "dead folder":
        kdbx.parent.rmdir()
        kdbx.parent.symlink_to(tmp_path / "nothing")
    if case == "agent markers":
        monkeypatch.setenv("CLAUDECODE", "1")
    there = sorted([*kdbx.parent.glob("*"), *key.parent.iterdir()])
    with terminal(project, tmp_path, "secret", "create", tty=case != "no terminal", prompt=False) as session:
        status, out, err = session.done()
    assert (status, out) == (1, "") and err == "steward secret create: " + {
        "agent markers": owned("steward secret create", SEEN, "CLAUDECODE"),
        "no terminal": owned("steward secret create", "stdin is no terminal"),
        "no prefix": "refused: secrets.agent_prefix is empty, so agents could read no group of the vault; "
        'set it in project.toml first, for example "agents/<project>/"',
        "vault": f"refused: a vault is already at {kdbx}{NEXT}",
        "link": f"refused: a vault is already at {kdbx}{NEXT}",
        "dead folder": DEAD.format(kdbx.parent),
        "secret-service": f"refused: a vault is already at {kdbx}",
        "key file": f"refused: a key file is already at {key}, and a new vault gets a new one; move it away "
        "first",
    }[case] + "\n"
    assert not vault.exists() and sorted([*kdbx.parent.glob("*"), *key.parent.iterdir()]) == there


@pytest.mark.parametrize(
    "case",
    ["passwords differ", "a group fails", "a vault arrives", "a key file arrives", "the vault's link fails"],
)
def test_create_leaves_no_vault_or_key_file_when_it_fails_after_its_prompt(vault, project, tmp_path, case):
    # Two passwords that differ make nothing; a vault whose group fails is never placed. A vault or a key file
    # put at its path during the prompt, by Syncthing or a second create, refuses and stays as it was, never
    # removed, replaced or reused. A vault's link that fails otherwise (EIO) takes back the key file linked
    # before it. Either way no name of the run's is left, so the owner can run it again.
    configure(project, "keepassxc", "agents/bad/" if case == "a group fails" else "agents/app/")
    kdbx, key = created(project)
    planted = {"a vault arrives": kdbx, "a key file arrives": key}.get(case)
    failing = {"unlinked": [str(kdbx), errno.EIO]} if case == "the vault's link fails" else {}
    with terminal(project, tmp_path, "secret", "create", **failing) as session:
        session.type(PASSWORD, b"New password for ")
        session.asked(b"Repeat the password for ")
        if planted:
            planted.write_bytes(b"theirs")
            before = planted.stat()
        session.type(("not-" if case == "passwords differ" else "") + PASSWORD, b"Repeat the password for ")
        status, out, err = session.done()
    arrived = "refused: a {} was put at {} meanwhile, and steward never replaces one; it kept nothing it made"
    assert (status, out) == (1, "") and err == "steward secret create: " + {
        "passwords differ": "refused: the two passwords typed differ; nothing was made",
        "a group fails": "refused: keepassxc-cli could not write it (exit 1). The group: agents/bad",
        "a vault arrives": arrived.format("vault", kdbx),
        "a key file arrives": arrived.format("key file", key),
        "the vault's link fails": f"[Errno 5] Input/output error: '{kdbx}'",
    }[case] + "\n"
    assert left(kdbx, key) == ([kdbx.name] if planted == kdbx else [], [key.name] if planted == key else [])
    if planted:
        after = planted.stat()
        assert planted.read_bytes() == b"theirs" and (after.st_ino, after.st_mode) == (
            before.st_ino,
            before.st_mode,
        )
    assert vault.exists() == (case != "passwords differ")


@pytest.mark.parametrize("number", [signal.SIGTERM, signal.SIGHUP])
def test_create_ended_by_a_signal_while_keepassxc_cli_runs_leaves_nothing_and_a_rerun_makes_the_vault(
    vault, project, tmp_path, number
):
    # A SIGTERM, or the owner's terminal closing (SIGHUP), while db-create runs: steward ends the tool,
    # removes the run's own names and ends by that signal, so neither path holds anything and a rerun makes
    # the vault.
    configure(project, "keepassxc")
    kdbx, key = created(project)
    (tmp_path / "hold").touch()
    with terminal(project, tmp_path, "secret", "create") as session:
        session.type(PASSWORD, b"New password for ")
        session.type(PASSWORD, b"Repeat the password for ")
        soon((tmp_path / "caller").exists, "caller's pid")
        os.kill(int((tmp_path / "caller").read_text()), number)
        assert session.done() == (f"{-number}", "", "")
    assert left(kdbx, key) == ([], [])
    (tmp_path / "hold").unlink()
    with terminal(project, tmp_path, "secret", "create") as session:
        session.type(PASSWORD, b"New password for ")
        session.type(PASSWORD, b"Repeat the password for ")
        assert session.done()[0] == 0
    assert left(kdbx, key) == (["agents.kdbx"], ["agents.keyx"]) and kdbx.read_bytes() == secretagent.KDBX
