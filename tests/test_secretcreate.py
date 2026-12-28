"""`steward secret create` (`secretowner.create`): the vault and its groups made with the password on stdin
alone, every refusal before the prompt, and nothing left after a failure or a signal, so a rerun makes the
vault."""

import errno
import os
import re
import signal

import pytest
import secretfixtures
from helpers import soon
from secretagentfixtures import nowhere, terminal
from secretfixtures import DEAD, PASSWORD, SEEN, configure, owned

from steward import secretagent

# The fixture of secret's tests
vault = secretfixtures.vault


def created(project):
    """The path of the vault `secret create` makes, removed: the vault fixture puts a fake there."""
    kdbx = project / "vault" / "agents.kdbx"
    kdbx.unlink()
    return kdbx


NEXT = (
    "; `steward secret remember` keeps the vault's password in the OS keyring, or `steward secret unlock` "
    "opens it"
)


@pytest.mark.parametrize("backend", ["keepassxc", "secret-service"])
def test_create_makes_a_vault_its_password_alone_opens_with_the_password_on_stdin_alone(
    vault, project, tmp_path, backend
):
    # The owner types the new password twice at their own terminal; keepassxc-cli gets it on its stdin alone,
    # never in argv or its environment, and makes the vault, the owner's alone from its making (umask 077,
    # here over the suite's 022), then a group for each level of the prefix. It makes them under a name of
    # the run's own, linked in at its path once whole, and leaves no other name. The next step it names is
    # the backend's: on secret-service, where `remember` and `unlock` refuse, none.
    configure(project, backend)
    kdbx = created(project)
    mask = os.umask(0o022)
    try:
        with terminal(project, tmp_path, "secret", "create") as session:
            session.type(PASSWORD, b"New password for ")
            session.type(PASSWORD, b"Repeat the password for ")
            status, out, err = session.done()
    finally:
        os.umask(mask)
    assert (status, err) == (0, "") and out == (
        f"created: the vault at {kdbx}, with the group agents/app/, which its password alone opens"
        f"{NEXT if backend == 'keepassxc' else ''}\n"
    )
    first, *groups = vault.read_text().splitlines()
    staged = re.fullmatch(
        rf"keepassxc-cli db-create -q -p ({re.escape(str(kdbx.parent))}/\.agents\.kdbx\.\w+/agents\.kdbx)",
        first,
    )
    assert staged and groups == [f"keepassxc-cli mkdir -q {staged[1]} {g}" for g in ("agents", "agents/app")]
    assert os.listdir(kdbx.parent) == ["agents.kdbx"] and kdbx.read_bytes() == secretagent.KDBX
    assert kdbx.stat().st_mode & 0o077 == 0
    assert PASSWORD.encode() not in session.shown, "the password was echoed"
    nowhere(tmp_path, out, err)


def test_create_makes_a_strong_password_on_enter_alone_and_uses_it_once_it_was_typed_back(
    vault, project, tmp_path, monkeypatch
):
    # Shown on the terminal's other screen alone, wiped and left before it is asked back, and again only
    # after one typed back that differs.
    configure(project, "keepassxc")
    monkeypatch.setenv("TERM", "xterm")
    kdbx, used = created(project), tmp_path / "any"
    used.touch()
    with terminal(project, tmp_path, "secret", "create") as session:
        session.type("", b"Enter alone makes a strong one. New password for ")
        session.asked(b"press Enter to hide it")
        new = re.findall(rb"\n    ((?:[a-z2-9]{5}-){4}[a-z2-9]{5})\r", session.shown)[0]
        session.type("", b"press Enter to hide it")
        session.type(PASSWORD, b"from where you saved it, for ")
        first, session.shown = session.shown, b""  # so the second showing's prompt is waited for
        session.type("", b"press Enter to hide it")
        session.type(new.decode(), b"That was not it, so it was shown again. Paste or type it from where")
        status, out, err = session.done()
    assert (status, err) == (0, "") and kdbx.read_bytes() == secretagent.KDBX
    assert set(used.read_text().split()) == {new.hex()} and new.decode() not in out
    assert new not in re.sub(
        rb"\x1b\[\?1049h.*?\x1b\[H\x1b\[J\x1b\[\?1049l", b"", first + session.shown, flags=re.DOTALL
    )


@pytest.mark.parametrize("name, value", [("TERM_PROGRAM", "Orca"), ("ORCA_PANE_KEY", "tab:pane")])
def test_no_new_password_is_shown_in_an_orca_terminal_which_keeps_it_in_a_file(
    vault, project, tmp_path, monkeypatch, name, value
):
    configure(project, "keepassxc")
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.setenv(name, value)
    kdbx = created(project)
    with terminal(project, tmp_path, "secret", "create") as session:
        session.type("", b"New password for ")
        assert session.done() == (
            1,
            "",
            "steward secret create: refused: Orca keeps in a file what its terminals show, so none shows a "
            "new password; open a terminal outside Orca, `cd` to the project root and run the same command "
            "there\n",
        )
    assert b"The new password" not in session.shown and not kdbx.exists()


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
    ],
)
def test_create_refuses_before_its_prompt_and_makes_nothing(vault, project, tmp_path, monkeypatch, case):
    # Only the owner, at a terminal of their own, is asked, and never for a refusal: a prefix that names no
    # group, or a vault already there, a link to nothing included, refuses first. The refusal for a vault
    # names the backend's next step: none on secret-service.
    backend = "secret-service" if case == "secret-service" else "keepassxc"
    configure(project, backend, "" if case == "no prefix" else "agents/app/")
    kdbx = project / "vault" / "agents.kdbx"
    if case not in ("vault", "secret-service"):
        kdbx.unlink()
    if case == "link":
        kdbx.symlink_to(tmp_path / "nothing")
    if case == "dead folder":
        kdbx.parent.rmdir()
        kdbx.parent.symlink_to(tmp_path / "nothing")
    if case == "agent markers":
        monkeypatch.setenv("CLAUDECODE", "1")
    there = sorted(kdbx.parent.glob("*"))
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
    }[case] + "\n"
    assert not vault.exists() and sorted(kdbx.parent.glob("*")) == there


@pytest.mark.parametrize(
    "case",
    ["passwords differ", "never typed back", "a group fails", "a vault arrives", "the vault's link fails"],
)
def test_create_leaves_no_vault_when_it_fails_after_its_prompt(vault, project, tmp_path, monkeypatch, case):
    # Two passwords that differ, or a strong one never typed back, make nothing; a vault whose group fails is
    # never placed. A vault put at its path during the prompt, by Syncthing or a second create, refuses and
    # stays as it was, never removed or replaced. A link that fails otherwise (EIO) leaves none. Either way no
    # name of the run's is left, so the owner can run it again.
    configure(project, "keepassxc", "agents/bad/" if case == "a group fails" else "agents/app/")
    kdbx, arrives = created(project), case == "a vault arrives"
    failing = {"unlinked": [str(kdbx), errno.EIO]} if case == "the vault's link fails" else {}
    monkeypatch.setenv("TERM", "xterm")
    with terminal(project, tmp_path, "secret", "create", **failing) as session:
        if case == "never typed back":
            session.type("", b"New password for ")
            session.type("", b"press Enter to hide it")
            session.type("", b"from where you saved it, for ")
        else:
            session.type(PASSWORD, b"New password for ")
            session.asked(b"Repeat the password for ")
            if arrives:
                kdbx.write_bytes(b"theirs")
            again = ("not-" if case == "passwords differ" else "") + PASSWORD
            session.type(again, b"Repeat the password for ")
        status, out, err = session.done()
    assert (status, out) == (1, "") and err == "steward secret create: " + {
        "passwords differ": "refused: the two passwords typed differ; nothing was made",
        "never typed back": "refused: the new password was not typed back",
        "a group fails": "refused: keepassxc-cli could not write it (exit 1). The group: agents/bad",
        "a vault arrives": f"refused: a vault was put at {kdbx} meanwhile, and steward never replaces "
        "one; it kept nothing it made",
        "the vault's link fails": f"[Errno 5] Input/output error: '{kdbx}'",
    }[case] + "\n"
    assert os.listdir(kdbx.parent) == ([kdbx.name] if arrives else [])
    assert not arrives or kdbx.read_bytes() == b"theirs"
    assert vault.exists() == (case not in ("passwords differ", "never typed back"))


@pytest.mark.parametrize("number", [signal.SIGTERM, signal.SIGHUP])
def test_create_ended_by_a_signal_while_keepassxc_cli_runs_leaves_nothing_and_a_rerun_makes_the_vault(
    vault, project, tmp_path, number
):
    # A SIGTERM, or the owner's terminal closing (SIGHUP), while db-create runs: steward ends the tool,
    # removes the run's own folder and ends by that signal, so no vault is there and a rerun makes it.
    configure(project, "keepassxc")
    kdbx = created(project)
    (tmp_path / "hold").touch()
    with terminal(project, tmp_path, "secret", "create") as session:
        session.type(PASSWORD, b"New password for ")
        session.type(PASSWORD, b"Repeat the password for ")
        soon((tmp_path / "caller").exists, "caller's pid")
        os.kill(int((tmp_path / "caller").read_text()), number)
        assert session.done() == (f"{-number}", "", "")
    assert os.listdir(kdbx.parent) == []
    (tmp_path / "hold").unlink()
    with terminal(project, tmp_path, "secret", "create") as session:
        session.type(PASSWORD, b"New password for ")
        session.type(PASSWORD, b"Repeat the password for ")
        assert session.done()[0] == 0
    assert os.listdir(kdbx.parent) == ["agents.kdbx"] and kdbx.read_bytes() == secretagent.KDBX
