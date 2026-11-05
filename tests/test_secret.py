import getpass
import json
import signal
import sys
from pathlib import Path

import pytest
from helpers import write_script

from steward import cli, events

# Made at run time and shaped like no token the scrub knows, so only construction keeps them out of a record.
VALUE = "correct-horse-" + "battery-staple"
PASSWORD = "vault-" + "passphrase"
CSV = (
    '"Group","Title","Username","Password","URL","Notes","TOTP","Icon","Last Modified","Created"\n'
    f'"Root/agents/app","api","bot","{VALUE}","","","","0","2026-10-01T10:00:00Z","2026-09-01T10:00:00Z"\n'
    f'"Root/personal","bank","me","{VALUE}","","","","0","2026-10-02T10:00:00Z","2026-09-01T10:00:00Z"\n'
)


@pytest.fixture
def vault(project, fake_bin, tmp_path, monkeypatch):
    """A project whose agents may read `agents/app/`, fake `secret-tool` and `keepassxc-cli` first on PATH
    that log their argv and know the one entry `agents/app/api`, and a terminal that types the password."""
    toml = project / "project.toml"
    toml.write_text(toml.read_text().replace('agent_prefix = ""', 'agent_prefix = "agents/app/"'))
    argv = tmp_path / "argv"
    write_script(
        fake_bin / "secret-tool",
        f'echo "secret-tool $*" >> "{argv}"\n[ "$*" = "lookup Path agents/app/api" ] && printf %s "{VALUE}"',
    )
    write_script(
        fake_bin / "keepassxc-cli",
        f'echo "keepassxc-cli $*" >> "{argv}"\n'
        f'read -r typed; [ "$typed" = "{PASSWORD}" ] || exit 1\n'
        f"case \"$1\" in export) printf %s '{CSV}';; *) for last; do :; done\n"
        f'[ "$last" = agents/app/api ] && echo "{VALUE}";; esac',
    )
    monkeypatch.setattr(getpass, "getpass", lambda prompt: PASSWORD)
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/nonexistent")
    monkeypatch.chdir(project)
    handlers = {number: signal.getsignal(number) for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    yield argv
    for number, handler in handlers.items():  # `cli.main` sets its own
        signal.signal(number, handler)


def logged(project):
    return b"".join(path.read_bytes() for path in events.log_files(project))


def kinds(project):
    return [json.loads(line) for line in logged(project).splitlines() if line]


@pytest.mark.parametrize("host", ["linux desktop", "headless", "macos"])
def test_a_value_reaches_the_child_only(vault, project, tmp_path, capfd, monkeypatch, host):
    # On each backend the value reaches the child's environment, and none of argv, steward's output or the
    # log; the vault password reaches keepassxc-cli on stdin only. macOS, faked, has no Secret Service.
    tool = "secret-tool" if host == "linux desktop" else "keepassxc-cli"
    if host == "headless":
        monkeypatch.delenv("DBUS_SESSION_BUS_ADDRESS")
    if host == "macos":
        monkeypatch.setattr(sys, "platform", "darwin")
    script = f'printf %s "$TOKEN" > "{tmp_path / "got"}"'
    assert cli.main(["secret", "run", "--env", "TOKEN=agents/app/api", "--", "sh", "-c", script]) == 0
    out, err = capfd.readouterr()
    assert (tmp_path / "got").read_text() == VALUE
    called = vault.read_text()
    assert called.startswith(tool) and called.count("\n") == 1, called
    assert VALUE not in out + err + called + script and PASSWORD not in called
    assert VALUE.encode() not in logged(project)
    if tool == "keepassxc-cli":
        assert f"-k {project}/local/keys/agents.keyx " in called and f"{project}/vault/agents.kdbx" in called
    [read] = [event for event in kinds(project) if event["kind"] == "secret.read"]
    assert read["data"] == {"entry": "agents/app/api", "field": "password"} and read["actor"] == "root"


def test_a_file_holds_the_value_until_the_child_exits(vault, tmp_path):
    script = f'cat "$CERT" > "{tmp_path / "got"}"; ls -ln "$CERT" > "{tmp_path / "mode"}"'
    assert cli.main(["secret", "run", "--file", "CERT=agents/app/api", "--", "sh", "-c", script]) == 0
    assert (tmp_path / "got").read_text() == VALUE
    mode, *_, path = (tmp_path / "mode").read_text().split()
    assert mode == "-rw-------" and not Path(path).exists()


def test_an_entry_outside_the_agent_prefix_is_refused_before_any_read(vault, project, tmp_path, capfd):
    script = f'touch "{tmp_path / "ran"}"'
    argv = [
        "secret",
        "run",
        "--env",
        "A=agents/app/api",
        "--env",
        "B=personal/bank",
        "--",
        "sh",
        "-c",
        script,
    ]
    assert cli.main(argv) == 1
    _, err = capfd.readouterr()
    assert err == (
        "steward secret run: refused: the entry is outside secrets.agent_prefix, which project.toml is "
        "agents/app/. The entry: personal/bank\n"
    )
    assert not vault.exists() and not (tmp_path / "ran").exists()
    assert not any(event["kind"].startswith("secret.") for event in kinds(project))


def test_list_shows_names_and_modified_times_only(vault, project, capfd):
    assert cli.main(["secret", "list", "agents/app"]) == 0
    out, err = capfd.readouterr()
    assert out == "2026-10-01T10:00:00Z  agents/app/api\n" and err == ""
    [listed] = [event for event in kinds(project) if event["kind"] == "secret.list"]
    assert listed["data"] == {"group": "agents/app"}


def test_a_missing_entry_is_refused_by_name(vault, project, tmp_path, capfd):
    script = f'touch "{tmp_path / "ran"}"'
    assert cli.main(["secret", "run", "--env", "A=agents/app/gone", "--", "sh", "-c", script]) == 1
    out, err = capfd.readouterr()
    assert out == "" and err == (
        "steward secret run: refused: secret-tool could not read it (exit 1). The entry: agents/app/gone\n"
    )
    assert not (tmp_path / "ran").exists()
