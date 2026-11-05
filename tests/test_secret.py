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

import pytest
from helpers import CHECKOUT, GITHUB_TOKEN, TIMEOUT, WITHHELD, steward, write_script

from steward import cli, doctor, events, secret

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
    """A project whose agents may read `agents/app/` through Secret Service; fake `secret-tool` and
    `keepassxc-cli` in `trusted/`, where project.toml says they are, that log their argv and know the entry
    `agents/app/api` (`/app/api` on Secret Service, which serves the `agents` group); impostors of both first
    on PATH, which keep what they are given in `impostor` and must never run; and a terminal that types the
    password. A session bus is set, which says nothing of the backend."""
    configure(project, "secret-service")
    trusted, argv, export = tmp_path / "trusted", tmp_path / "argv", tmp_path / "export.csv"
    trusted.mkdir()
    located(project, trusted)
    export.write_text(CSV)
    for tool in ("secret-tool", "keepassxc-cli"):
        write_script(fake_bin / tool, f'cat > "{tmp_path / "impostor"}"; exit 1')
    write_script(
        trusted / "secret-tool",
        f'echo "secret-tool $*" >> "{argv}"\n[ "$*" = "lookup Path /app/api" ] && printf %s "{VALUE}"',
    )
    write_script(
        trusted / "keepassxc-cli",
        f'echo "keepassxc-cli $*" >> "{argv}"\n'
        f'read -r typed; [ "$typed" = "{PASSWORD}" ] || exit 1\n'
        f'case "$1" in export) cat "{export}";; *) for last; do :; done\n'
        f'[ "$last" = agents/app/api ] && echo "{VALUE}";; esac',
    )
    monkeypatch.setattr(getpass, "getpass", lambda prompt: PASSWORD)
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/nonexistent")
    monkeypatch.chdir(project)
    handlers = {number: signal.getsignal(number) for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    yield argv
    for number, handler in handlers.items():  # `cli.main` sets its own
        signal.signal(number, handler)
    assert not (tmp_path / "impostor").exists(), "a tool on PATH ran"


def configure(project, backend, prefix="agents/app/"):
    """`[secrets]` in project.toml: the backend and the agent prefix."""
    toml = project / "project.toml"
    text = re.sub(r'(?m)^agent_prefix = ".*"$', f'agent_prefix = "{prefix}"', toml.read_text())
    toml.write_text(re.sub(r'(?m)^backend = "(keepassxc|secret-service)"$', f'backend = "{backend}"', text))


def located(project, folder):
    """`[secrets] keepassxc_cli` and `secret_tool` in project.toml: the tools in `folder`, or none set."""
    toml = project / "project.toml"
    text = re.sub(r"(?m)^(keepassxc_cli|secret_tool) = .*\n", "", toml.read_text())
    keys = {"keepassxc_cli": "keepassxc-cli", "secret_tool": "secret-tool"} if folder else {}
    lines = "".join(f"{key} = {json.dumps(str(folder / tool))}\n" for key, tool in keys.items())
    toml.write_text(text.replace("[secrets]\n", f"[secrets]\n{lines}"))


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
    # os.environ, not the C environ an imported readline adds LINES and COLUMNS to
    with subprocess.Popen(command, pass_fds=(slave,), env=os.environ, **pipes) as child:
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
    """Whether `check()` holds within the suite's timeout."""
    deadline = time.monotonic() + TIMEOUT
    while not check() and time.monotonic() < deadline:
        time.sleep(0.02)
    return check()


def logged(project):
    return b"".join(path.read_bytes() for path in events.log_files(project))


def kinds(project):
    return [json.loads(line) for line in logged(project).splitlines() if line]


@pytest.mark.parametrize(
    "backend, lang", [("keepassxc", None), ("secret-service", None), ("secret-service", "C")]
)
def test_a_value_reaches_the_command_only(vault, project, monkeypatch, backend, lang):
    # On the backend project.toml names, whatever the host has, the value reaches the command's environment,
    # which is otherwise steward's as given, and none of argv, steward's output or the log; the vault password
    # reaches keepassxc-cli on stdin only. Secret Service finds the entry by its path below the exposed
    # `agents` group. Under a C locale, CPython's PEP 538 coercion adds the one difference DESIGN §6.5 names.
    if lang:
        for name in [name for name in os.environ if name.startswith("LC_")]:
            monkeypatch.delenv(name)
        monkeypatch.setenv("LANG", lang)
    configure(project, backend)
    tool = "keepassxc-cli" if backend == "keepassxc" else "secret-tool"
    argv = ["secret", "run", "--env", "TOKEN=agents/app/api", "--", "env"]
    with at_terminal(*argv, typed=PASSWORD if backend == "keepassxc" else None) as child:
        out, err = child.communicate(timeout=TIMEOUT)
    assert child.returncode == 0, err
    probe = [sys.executable, "-c", "import os; print(os.environ.get('LC_CTYPE', ''), end='')"]
    coerced = subprocess.run(probe, capture_output=True, text=True, check=True).stdout
    given = {**os.environ, **({"LC_CTYPE": coerced} if coerced else {}), "TOKEN": VALUE}
    lines = b"".join(os.fsencode(f"{name}={value}\n") for name, value in given.items())
    assert sorted(out.split(b"\n")) == sorted(lines.split(b"\n"))
    called = vault.read_text()
    assert called.startswith(tool) and called.count("\n") == 1, called
    assert VALUE.encode() not in err + logged(project) and VALUE not in called
    assert PASSWORD not in called
    [read] = [event for event in kinds(project) if event["kind"] == "secret.read"]
    assert read["data"] == {"entry": "agents/app/api", "field": "password"} and read["actor"] == "root"


def test_the_command_runs_in_steward_s_place(vault, tmp_path):
    # Steward execs it: the same PID, so a signal sent to steward reaches it once, and its exit status is
    # steward's; steward's controlling terminal, which ssh's and sudo's prompts open; and SIGPIPE and SIGXFSZ
    # not ignored, as CPython has them, so `producer | head` in it ends quietly.
    script = (
        f'echo $$ > "{tmp_path / "pid"}"; (exec 3< /dev/tty) 2>/dev/null && touch "{tmp_path / "tty"}"; '
        f'ps -o sigignore= -p $$ > "{tmp_path / "ignored"}"; '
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
    ignored = int((tmp_path / "ignored").read_text(), 16)
    assert not [number for number in (signal.SIGPIPE, signal.SIGXFSZ) if ignored >> (number - 1) & 1]


def test_an_exec_failure_is_refused_in_steward_s_words(vault, project):
    # The OSError names the PATH entry it tried, here the value itself; the refusal names the command alone.
    done = steward("secret", "run", "--env", "PATH=agents/app/api", "--", "sh", "-c", "true", cwd=project)
    assert (done.returncode, done.stdout) == (1, "")
    refusal = "refused: the command could not be exec'd (ENOENT). The command: sh"
    assert done.stderr == f"steward secret run: {refusal}\n"


def test_a_closed_stdout_still_runs_the_command(vault, project, tmp_path):
    # Started with fd 1 closed, steward neither writes to it nor ends in a traceback: the command runs.
    script = f'printf %s "$T" > "{tmp_path / "got"}"'
    steward_run = [str(CHECKOUT / "bin" / "steward"), "secret", "run", "--env", "T=agents/app/api"]
    command = ["sh", "-c", 'exec "$@" >&-', "sh", *steward_run, "--", "sh", "-c", script]
    done = subprocess.run(command, cwd=project, capture_output=True, text=True, timeout=TIMEOUT)
    assert (done.returncode, done.stderr) == (0, "")
    assert (tmp_path / "got").read_text() == VALUE


@pytest.mark.parametrize(
    "argv, prefix, refusal",
    [
        (
            ["run", "--env", "A=agents/app/api", "--env", "B=personal/bank"],
            "agents/app/",
            "refused: the entry is outside secrets.agent_prefix. The entry: personal/bank. "
            "secrets.agent_prefix: agents/app/",
        ),
        (
            ["run", "--env", "A=agents/app/api"],
            "",
            "refused: the entry is outside secrets.agent_prefix, which project.toml leaves empty. "
            "The entry: agents/app/api",
        ),
        (
            ["list", "agents/apple"],
            "agents/app/",
            "refused: the group is outside secrets.agent_prefix. The group: agents/apple/. "
            "secrets.agent_prefix: agents/app/",
        ),
        (  # Secret Service would read the vault's `agents/app/api` for it, and the log name `app/api`
            ["run", "--env", "A=app/api"],
            "app/",
            "{toml}: secrets.agent_prefix must be a group path under agents/ ending in /, not 'app/'",
        ),
        # Under the prefix, but the access's event cannot be written: so no read happens either
        (
            ["run", "--env", f"A=agents/app/{'x' * 5000}"],
            "agents/app/",
            "the secret.read event is N bytes, over 4096 even with its fields in blobs",
        ),
        (
            ["list", f"agents/app/{'x' * 5000}"],
            "agents/app/",
            "the secret.list event is N bytes, over 4096 even with its fields in blobs",
        ),
    ],
    ids=[
        "run",
        "run with none set",
        "list",
        "a prefix outside agents/",
        "run whose event is too long",
        "list whose event is too long",
    ],
)
def test_a_name_outside_the_agent_prefix_is_refused_before_any_read(
    vault, project, tmp_path, capfd, argv, prefix, refusal
):
    configure(project, "secret-service", prefix)
    said = f"steward secret {argv[0]}: {refusal.format(toml=project / 'project.toml')}\n"
    if argv[0] == "run":  # which execs, so only ever in a child
        command = [*argv, "--", "sh", "-c", f'touch "{tmp_path / "ran"}"']
        done = steward("secret", *command, cwd=project)
        status, out, err = done.returncode, done.stdout, done.stderr
    else:  # in-process, where the vault fixture types the password, so a read would run
        status, (out, err) = cli.main(["secret", *argv]), capfd.readouterr()
    # An event's size counts the host id, which holds the host's name
    assert (status, out, re.sub(r"event is \d+ bytes", "event is N bytes", err)) == (1, "", said)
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
    [read] = [event for event in kinds(project) if event["kind"] == "secret.read"]
    assert read["data"] == {"entry": "agents/app/gone", "field": "password"}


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


def test_list_withholds_a_secret_shaped_name(vault, tmp_path, capfd):
    # An entry's name is the vault's, not steward's: one shaped like a secret is withheld, as in everything
    # else steward prints.
    row = f'"Root/agents/app","{GITHUB_TOKEN}","bot","{VALUE}","","","","0","2026-10-04T10:00:00Z","x"\n'
    (tmp_path / "export.csv").write_text(CSV + row)
    assert cli.main(["secret", "list", "agents/app"]) == 0
    out, err = capfd.readouterr()
    assert (out, err) == (f"2026-10-01T10:00:00Z  agents/app/api\n{WITHHELD}withheld  withheld\n", "")


@pytest.mark.parametrize("where", ["project.toml", "the system path", "KeePassXC.app", "nowhere"])
def test_the_tool_is_found_where_the_caller_has_no_say(vault, project, tmp_path, monkeypatch, capfd, where):
    # A lane sets steward's PATH, so a tool PATH finds first could be its own, and would get the vault's
    # password and key file: steward runs the one at the path project.toml gives, else the one on the system's
    # default path or in KeePassXC.app (macOS), and never the impostor first on PATH (the vault fixture). A
    # tool found nowhere refuses before any prompt or event.
    trusted, empty = tmp_path / "trusted", tmp_path / "empty"
    empty.mkdir()
    if where != "project.toml":
        located(project, None)
    confstr = os.confstr
    system = str(trusted if where == "the system path" else empty)
    monkeypatch.setattr(os, "confstr", lambda name: system if name == "CS_PATH" else confstr(name))
    monkeypatch.setattr(secret, "KEEPASSXC_APP", str(trusted if where == "KeePassXC.app" else empty))
    if where == "nowhere":

        def prompted(prompt):
            raise AssertionError("prompted for the vault's password")

        monkeypatch.setattr(getpass, "getpass", prompted)
        # A command that cannot be exec'd, so no mutant can replace pytest
        assert cli.main(["secret", "run", "--env", "TOKEN=agents/app/api", "--", str(empty / "cmd")]) == 1
        assert cli.main(["secret", "list", "agents/app"]) == 1
        assert capfd.readouterr() == (
            "",
            "steward secret run: refused: secret-tool is not found; set secrets.secret_tool to its absolute "
            "path\nsteward secret list: refused: keepassxc-cli is not found; set secrets.keepassxc_cli to "
            "its absolute path\n",
        )
        assert not [event for event in kinds(project) if event["kind"].startswith("secret.")]
    else:
        assert cli.main(["secret", "list", "agents/app"]) == 0
        assert capfd.readouterr() == ("2026-10-01T10:00:00Z  agents/app/api\n", "")
    assert not (tmp_path / "impostor").exists()


def test_an_export_that_does_not_parse_is_refused_in_steward_s_words(vault, tmp_path, capfd):
    (tmp_path / "export.csv").write_text(f'{HEADER}"Root/agents/app","api","bot","{VALUE}"\n')
    assert cli.main(["secret", "list", "agents/app"]) == 1
    out, err = capfd.readouterr()
    assert (out, err) == (
        "",
        "steward secret list: refused: the CSV keepassxc-cli exported does not hold Group, Title, "
        "Last Modified in every row\n",
    )


def test_ctrl_d_at_the_password_prompt_is_refused(vault, project, capfd, monkeypatch):
    def typed_nothing(prompt):
        raise EOFError

    monkeypatch.setattr(getpass, "getpass", typed_nothing)
    assert cli.main(["secret", "list", "agents/app"]) == 1
    refusal = f"refused: no password was typed for {project / 'vault' / 'agents.kdbx'}"
    assert capfd.readouterr() == ("", f"steward secret list: {refusal}\n")
    assert not vault.exists()
    [listed] = [event for event in kinds(project) if event["kind"] == "secret.list"]
    assert listed["data"] == {"group": "agents/app"}


def test_doctor_names_the_backend_checks_its_tools_and_which_command_refuses(vault, project, tmp_path):
    # Each tool where the commands find it, not the impostor first on PATH
    def checks():
        report = doctor.diagnose(None, dict(os.environ), project)
        return [(check["name"], check["status"], check["detail"]) for check in report["checks"]]

    trusted = tmp_path / "trusted"
    named = "secret-service (secrets.backend): "
    found = f"{named}keepassxc-cli at {trusted / 'keepassxc-cli'}, secret-tool at {trusted / 'secret-tool'}"
    assert ("secret", "OK", found) in checks()
    (trusted / "keepassxc-cli").unlink()  # `secret run` still reads through secret-tool
    missing = (
        f"{named}keepassxc-cli not found, so `steward secret list` refuses; secrets.keepassxc_cli takes its "
        "absolute path"
    )
    assert ("secret", "FAIL", missing) in checks()
