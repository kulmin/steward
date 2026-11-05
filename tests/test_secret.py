import contextlib
import getpass
import json
import os
import re
import select
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
from helpers import CHECKOUT, TIMEOUT, steward, write_script

from steward import cli, doctor, events

# Made at run time and shaped like no token the scrub knows, so only construction keeps them out of a record.
VALUE = "correct-horse-" + "battery-staple"
PASSWORD = "vault-" + "passphrase"
HEADER = '"Group","Title","Username","Password","URL","Notes","TOTP","Icon","Last Modified","Created"\n'
CSV = (
    HEADER
    + f'"Root/agents/app","api","bot","{VALUE}","","","","0","2026-10-01T10:00:00Z","2026-09-01T10:00:00Z"\n'
    + f'"Root/agents/apple","x","bot","{VALUE}","","","","0","2026-10-03T10:00:00Z","2026-09-01T10:00:00Z"\n'
    # Notes past the csv module's default field limit (128 KiB), as a PEM bundle or a kubeconfig may be
    + f'"Root/personal","bank","me","{VALUE}","","{"n" * 200_000}","","0","2026-10-02T10:00:00Z","x"\n'
)


@pytest.fixture
def vault(project, fake_bin, tmp_path, monkeypatch):
    """A project whose agents may read `agents/app/` through Secret Service, fake `secret-tool` and
    `keepassxc-cli` first on PATH that log their argv and know the entry `agents/app/api` (`/app/api` on
    Secret Service, which serves the `agents` group), and `agents/app/slow`, whose read waits, and a terminal
    that types the password. A session bus is set, which says nothing of the backend."""
    configure(project, "secret-service")
    argv, export = tmp_path / "argv", tmp_path / "export.csv"
    export.write_text(CSV)
    reading = tmp_path / "reading"
    write_script(
        fake_bin / "secret-tool",
        f'echo "secret-tool $*" >> "{argv}"\ncase "$*" in "lookup Path /app/api") printf %s "{VALUE}";;\n'
        f'"lookup Path /app/slow") touch "{reading}"; exec sleep 30;; *) exit 1;; esac',
    )
    write_script(
        fake_bin / "keepassxc-cli",
        f'echo "keepassxc-cli $*" >> "{argv}"\n'
        f'read -r typed; [ "$typed" = "{PASSWORD}" ] || exit 1\n'
        f'case "$1" in export) cat "{export}";; *) for last; do :; done\n'
        f'[ "$last" = agents/app/api ] && echo "{VALUE}";; esac',
    )
    monkeypatch.setattr(getpass, "getpass", lambda prompt: PASSWORD)
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/nonexistent")
    (tmp_path / "tmp").mkdir()
    monkeypatch.setenv("TMPDIR", str(tmp_path / "tmp"))
    monkeypatch.chdir(project)
    handlers = {number: signal.getsignal(number) for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    yield argv
    for number, handler in handlers.items():  # `cli.main` sets its own
        signal.signal(number, handler)


def configure(project, backend, prefix="agents/app/"):
    """`[secrets]` in project.toml: the backend and the agent prefix."""
    toml = project / "project.toml"
    text = re.sub(r'(?m)^agent_prefix = ".*"$', f'agent_prefix = "{prefix}"', toml.read_text())
    toml.write_text(re.sub(r'(?m)^backend = "(keepassxc|secret-service)"$', f'backend = "{backend}"', text))


@contextlib.contextmanager
def at_terminal(*args, typed=None):
    """`steward *args` run from the project as the leader of a session whose controlling terminal is a new
    pseudo-terminal, as at a terminal: `typed` goes there once steward asks for the vault's password. Its
    stdout and stderr are pipes. A `secret run` always runs this way, never in-process: it execs."""
    master, slave = os.openpty()
    claim = (
        f"import fcntl, os, sys, termios; os.setsid(); fcntl.ioctl({slave}, termios.TIOCSCTTY, 0); "
        "os.execv(sys.argv[1], sys.argv[1:])"
    )
    command = [sys.executable, "-c", claim, sys.executable, str(CHECKOUT / "bin" / "steward"), *args]
    pipes = {"stdin": subprocess.DEVNULL, "stdout": subprocess.PIPE, "stderr": subprocess.PIPE}
    with subprocess.Popen(command, pass_fds=(slave,), **pipes) as child:
        os.close(slave)
        try:
            said = b""
            while typed and b"Password for" not in said:
                assert select.select([master], [], [], TIMEOUT)[0], said
                try:
                    said += os.read(master, 1024)
                except OSError:  # EIO: the terminal closed, as steward ended without asking
                    break
            if typed and b"Password for" in said:
                os.write(master, typed.encode() + b"\n")
            yield child
        finally:
            if child.poll() is None:
                child.kill()
            os.close(master)


def soon(check):
    """Whether `check()` holds within two seconds: a sentinel removes a run's files about 50 ms after it."""
    deadline = time.monotonic() + 2
    while not check() and time.monotonic() < deadline:
        time.sleep(0.02)
    return check()


def holding_the_value(project, tmp_path):
    """Every file under the root or TMPDIR that holds the value."""
    files = (path for top in (project, tmp_path / "tmp") for path in top.rglob("*") if path.is_file())
    return [path for path in files if VALUE.encode() in path.read_bytes()]


def logged(project):
    return b"".join(path.read_bytes() for path in events.log_files(project))


def kinds(project):
    return [json.loads(line) for line in logged(project).splitlines() if line]


@pytest.mark.parametrize("backend", ["keepassxc", "secret-service"])
def test_a_value_reaches_the_command_only(vault, project, tmp_path, backend):
    # On the backend project.toml names, whatever the host has, the value reaches the command's environment,
    # and none of argv, steward's output or the log; the vault password reaches keepassxc-cli on stdin only.
    # Secret Service finds the entry by its path below the exposed `agents` group.
    configure(project, backend)
    tool = "keepassxc-cli" if backend == "keepassxc" else "secret-tool"
    script = f'printf %s "$TOKEN" > "{tmp_path / "got"}"'
    argv = ["secret", "run", "--env", "TOKEN=agents/app/api", "--", "sh", "-c", script]
    with at_terminal(*argv, typed=PASSWORD if backend == "keepassxc" else None) as child:
        out, err = child.communicate(timeout=TIMEOUT)
    assert child.returncode == 0, err
    assert (tmp_path / "got").read_text() == VALUE
    called = vault.read_text()
    assert called.startswith(tool) and called.count("\n") == 1, called
    assert VALUE.encode() not in out + err + logged(project) and VALUE not in called + script
    assert PASSWORD not in called
    [read] = [event for event in kinds(project) if event["kind"] == "secret.read"]
    assert read["data"] == {"entry": "agents/app/api", "field": "password"} and read["actor"] == "root"


def test_a_file_holds_the_value_under_the_root_until_the_command_exits(vault, project, tmp_path):
    got, path, modes = (tmp_path / name for name in ("got", "path", "modes"))
    script = f'cat "$CERT" > "{got}"; echo "$CERT" > "{path}"; ls -lnd "${{CERT%/*}}" "$CERT" > "{modes}"'
    with at_terminal("secret", "run", "--file", "CERT=agents/app/api", "--", "sh", "-c", script) as child:
        _, err = child.communicate(timeout=TIMEOUT)
    assert child.returncode == 0, err
    assert got.read_text() == VALUE
    held = Path(path.read_text().strip())
    assert held.parent.parent == project / "local" / "secrets"
    assert [line.split()[0] for line in modes.read_text().splitlines()] == ["drwx------", "-rw-------"]
    assert soon(lambda: not held.parent.exists())


@pytest.mark.parametrize(
    "moment, number",
    [("a later read", signal.SIGTERM), ("the command", signal.SIGTERM), ("the command", signal.SIGKILL)],
    ids=["TERM during a later read", "TERM during the command", "KILL during the command"],
)
def test_no_file_outlives_the_command_however_steward_ends(vault, project, tmp_path, moment, number):
    # A signal to steward's whole group, as a Ctrl-C or a lane's stop (TERM, then KILL) sends, and a TERM to
    # the sentinel too, as `pkill -f steward` sends it: once the run has ended, no file holds the value,
    # wherever steward was.
    late = "agents/app/slow" if moment == "a later read" else "agents/app/api"
    script = f'touch "{tmp_path / "reading"}"; exec sleep 30'
    argv = ["secret", "run", "--file", "A=agents/app/api", "--file", f"B={late}", "--", "sh", "-c", script]
    with at_terminal(*argv) as child:
        assert soon(lambda: (tmp_path / "reading").exists()), "neither the slow read nor the command started"
        os.killpg(child.pid, number)
        for sentinel in (project / "local" / "secrets").glob("*") if number == signal.SIGTERM else ():
            os.kill(int(sentinel.name), signal.SIGTERM)
        child.communicate(timeout=TIMEOUT)
    assert child.returncode == -number
    assert soon(lambda: not holding_the_value(project, tmp_path)), holding_the_value(project, tmp_path)


def test_the_command_runs_in_steward_s_place(vault, tmp_path):
    # Steward execs it: the same PID, so a signal sent to steward reaches it once, and its exit status is
    # steward's; and steward's controlling terminal, which ssh's and sudo's prompts open.
    script = (
        f'echo $$ > "{tmp_path / "pid"}"; (exec 3< /dev/tty) 2>/dev/null && touch "{tmp_path / "tty"}"; '
        f'trap \'echo TERM >> "{tmp_path / "got"}"; exit 3\' TERM; touch "{tmp_path / "ready"}"; '
        "while :; do sleep 0.05; done"
    )
    with at_terminal("secret", "run", "--env", "T=agents/app/api", "--", "sh", "-c", script) as child:
        assert soon(lambda: (tmp_path / "ready").exists()), "the command did not start"
        os.kill(child.pid, signal.SIGTERM)
        child.communicate(timeout=TIMEOUT)
    assert child.returncode == 3
    assert (tmp_path / "got").read_text() == "TERM\n" and int((tmp_path / "pid").read_text()) == child.pid
    assert (tmp_path / "tty").exists()


@pytest.mark.parametrize(
    "argv, prefix, refusal",
    [
        (
            ["run", "--env", "A=agents/app/api", "--env", "B=personal/bank"],
            "agents/app/",
            "the entry is outside secrets.agent_prefix. The entry: personal/bank. "
            "secrets.agent_prefix: agents/app/",
        ),
        (
            ["run", "--env", "A=agents/app/api"],
            "",
            "the entry is outside secrets.agent_prefix, which project.toml leaves empty. "
            "The entry: agents/app/api",
        ),
        (
            ["list", "agents/apple"],
            "agents/app/",
            "the group is outside secrets.agent_prefix. The group: agents/apple/. "
            "secrets.agent_prefix: agents/app/",
        ),
    ],
    ids=["run", "run with none set", "list"],
)
def test_a_name_outside_the_agent_prefix_is_refused_before_any_read(
    vault, project, tmp_path, argv, prefix, refusal
):
    configure(project, "secret-service", prefix)
    command = [*argv, "--", "sh", "-c", f'touch "{tmp_path / "ran"}"'] if argv[0] == "run" else argv
    done = steward("secret", *command, cwd=project)
    said = f"steward secret {argv[0]}: refused: {refusal}\n"
    assert (done.returncode, done.stdout, done.stderr) == (1, "", said)
    assert not vault.exists() and not (tmp_path / "ran").exists()
    assert not any(event["kind"].startswith("secret.") for event in kinds(project))


def test_secret_service_refuses_a_field_but_the_password(vault, project, tmp_path):
    # `secret-tool lookup` returns the password alone, which must never reach a name the caller asked to
    # hold another field.
    script = f'touch "{tmp_path / "ran"}"'
    argv = ["secret", "run", "--env", "U=agents/app/api:username", "--", "sh", "-c", script]
    done = steward(*argv, cwd=project)
    assert (done.returncode, done.stdout) == (1, "")
    assert done.stderr == (
        "steward secret run: refused: secret-tool reads an entry's password only. The field: username\n"
    )
    assert not vault.exists() and not (tmp_path / "ran").exists()


def test_a_missing_entry_is_refused_by_name(vault, project, tmp_path):
    script = f'touch "{tmp_path / "ran"}"'
    done = steward("secret", "run", "--env", "A=agents/app/gone", "--", "sh", "-c", script, cwd=project)
    assert (done.returncode, done.stdout) == (1, "")
    assert done.stderr == (
        "steward secret run: refused: secret-tool could not read it (exit 1). The entry: agents/app/gone\n"
    )
    assert not (tmp_path / "ran").exists()


def test_list_shows_names_and_modified_times_only(vault, project, capfd):
    # Only the group's own entries, never `agents/apple/`, whatever an export's field holds; the password on
    # keepassxc-cli's stdin, and the vault and key file under the root.
    assert cli.main(["secret", "list", "agents/app"]) == 0
    out, err = capfd.readouterr()
    assert out == "2026-10-01T10:00:00Z  agents/app/api\n" and err == ""
    [listed] = [event for event in kinds(project) if event["kind"] == "secret.list"]
    assert listed["data"] == {"group": "agents/app"}
    called = vault.read_text()
    assert PASSWORD not in called
    assert f"-k {project}/local/keys/agents.keyx " in called and f"{project}/vault/agents.kdbx" in called


def test_an_export_that_does_not_parse_is_refused_in_steward_s_words(vault, tmp_path, capfd):
    (tmp_path / "export.csv").write_text(f'{HEADER}"Root/agents/app","api","bot","{VALUE}"\n')
    assert cli.main(["secret", "list", "agents/app"]) == 1
    out, err = capfd.readouterr()
    assert (out, err) == (
        "",
        "steward secret list: refused: the CSV keepassxc-cli exported does not hold Group, Title, "
        "Last Modified in every row\n",
    )


def test_doctor_names_the_backend_checks_its_tools_and_finds_a_leftover(vault, project, fake_bin):
    secrets = project / "local" / "secrets"
    (secrets / "999999999").mkdir(parents=True)  # above every PID limit: no sentinel runs there
    (secrets / str(os.getpid())).mkdir()  # a live one's

    def checks():
        report = doctor.diagnose(None, {**os.environ, "PATH": str(fake_bin)}, project)  # the fakes alone
        return [(check["name"], check["status"], check["detail"]) for check in report["checks"]]

    line = ("secret", "OK", "secret-service (secrets.backend): keepassxc-cli, secret-tool on PATH")
    leftover = (
        "secret.leftover",
        "WARN",
        "a `secret run --file` directory whose sentinel is gone, as a SIGKILL or power loss leaves it; "
        f"delete it. The directory: {secrets / '999999999'}",
    )
    found = checks()
    assert line in found and [check for check in found if check[0] == "secret.leftover"] == [leftover]
    (fake_bin / "keepassxc-cli").unlink()
    missing = "secret-service (secrets.backend): keepassxc-cli not on PATH, so `steward secret` refuses"
    assert ("secret", "FAIL", missing) in checks()
