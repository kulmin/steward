import contextlib
import getpass
import json
import os
import re
import signal
import subprocess
import sys
import time

import pytest
from helpers import CHECKOUT, TIMEOUT, steward, write_script

from steward import cli, doctor, events

# Made at run time and shaped like no token the scrub knows, so only construction keeps it out of a record.
VALUE = "correct-horse-" + "battery-staple"


@pytest.fixture
def vault(project, fake_bin, tmp_path, monkeypatch):
    """A project whose agents may read `agents/app/` through Secret Service; fakes of `secret-tool` and
    `keepassxc-cli` in `trusted/`, where project.toml names `secret-tool`, that log their argv, the first
    knowing `/app/api` (the entry `agents/app/api`, as Secret Service serves the `agents` group); impostors of
    both first on PATH, which keep what they are given in `impostor` and must never run; and a password
    prompt that fails the row if steward asks. A session bus is set, which says nothing of the backend."""
    configure(project, "secret-service")
    trusted, argv = tmp_path / "trusted", tmp_path / "argv"
    trusted.mkdir()
    located(project, trusted)
    for tool in ("secret-tool", "keepassxc-cli"):
        write_script(fake_bin / tool, f'cat > "{tmp_path / "impostor"}"; exit 1')
    write_script(
        trusted / "secret-tool",
        f'echo "secret-tool $*" >> "{argv}"\n[ "$*" = "lookup Path /app/api" ] && printf %s "{VALUE}"',
    )
    write_script(trusted / "keepassxc-cli", f'echo "keepassxc-cli $*" >> "{argv}"; echo "{VALUE}"')

    def prompted(prompt):
        raise AssertionError("prompted for the vault's password")

    monkeypatch.setattr(getpass, "getpass", prompted)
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
    """`[secrets] secret_tool` in project.toml: the one in `folder`, or none set."""
    toml = project / "project.toml"
    text = re.sub(r"(?m)^secret_tool = .*\n", "", toml.read_text())
    line = f"secret_tool = {json.dumps(str(folder / 'secret-tool'))}\n" if folder else ""
    toml.write_text(text.replace("[secrets]\n", f"[secrets]\n{line}"))


@contextlib.contextmanager
def at_terminal(*args):
    """`steward *args` run from the project as the leader of a session whose controlling terminal is a new
    pseudo-terminal, as at a terminal. Its stdout and stderr are pipes. A `secret run` that reaches the exec
    runs in a child, never in-process: it would replace pytest."""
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


@pytest.mark.parametrize("lang", [None, "C"], ids=["secret-service", "secret-service under LANG=C"])
def test_a_value_reaches_the_command_only(vault, project, monkeypatch, lang):
    # The value reaches the command's environment, which is otherwise steward's as given, and none of argv,
    # steward's output or the log. Secret Service finds the entry by its path below the exposed `agents`
    # group. Under a C locale, CPython's PEP 538 coercion adds the one difference DESIGN §6.5 names.
    if lang:
        for name in [name for name in os.environ if name.startswith("LC_")]:
            monkeypatch.delenv(name)
        monkeypatch.setenv("LANG", lang)
    with at_terminal("secret", "run", "--env", "TOKEN=agents/app/api", "--", "env") as child:
        out, err = child.communicate(timeout=TIMEOUT)
    assert child.returncode == 0, err
    probe = [sys.executable, "-c", "import os; print(os.environ.get('LC_CTYPE', ''), end='')"]
    coerced = subprocess.run(probe, capture_output=True, text=True, check=True).stdout
    given = {**os.environ, **({"LC_CTYPE": coerced} if coerced else {}), "TOKEN": VALUE}
    lines = b"".join(os.fsencode(f"{name}={value}\n") for name, value in given.items())
    assert sorted(out.split(b"\n")) == sorted(lines.split(b"\n"))
    called = vault.read_text()
    assert called == "secret-tool lookup Path /app/api\n"
    assert VALUE.encode() not in err + logged(project)
    [read] = [event for event in kinds(project) if event["kind"] == "secret.read"]
    assert read["data"] == {"reads": [{"entry": "agents/app/api", "field": "password"}]}
    assert read["actor"] == "root"


def test_a_keepassxc_read_refuses_before_any_prompt(vault, project, tmp_path, monkeypatch, capfd):
    # A lane chooses the PATH, the python and the LD_PRELOAD of every steward it starts, so a password prompt
    # there could be its own: until #373's broker reads the vault, a keepassxc read refuses in fixed words,
    # before any prompt (the vault fixture's raises), any event and any tool, the fakes in `trusted/` too.
    configure(project, "keepassxc")
    confstr, trusted = os.confstr, str(tmp_path / "trusted")
    monkeypatch.setattr(os, "confstr", lambda name: trusted if name == "CS_PATH" else confstr(name))
    # A command that cannot be exec'd, so no mutant can replace pytest
    assert cli.main(["secret", "run", "--env", "TOKEN=agents/app/api", "--", str(tmp_path / "cmd")]) == 1
    refusal = "refused: the vault is locked; unlock comes with `steward secret unlock` (#373)"
    assert capfd.readouterr() == ("", f"steward secret run: {refusal}\n")
    assert not vault.exists()
    assert not [event for event in kinds(project) if event["kind"].startswith("secret.")]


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


@pytest.mark.parametrize(
    "lookup, name, failed",
    [
        (None, "PATH", "the command could not be exec'd (ENOENT)"),
        ("printf 'a\\0b'", "T", "the command's arguments or environment could not be passed to it"),
    ],
    ids=["PATH", "NUL"],
)
def test_an_exec_failure_is_refused_in_steward_s_words(vault, project, tmp_path, lookup, name, failed):
    # The OSError names the PATH entry it tried, here the value itself, and a NUL byte in a value fails as a
    # ValueError in Python's words; the refusal names the command alone.
    if lookup:
        write_script(tmp_path / "trusted" / "secret-tool", lookup)
    script = f'touch "{tmp_path / "ran"}"'
    done = steward("secret", "run", "--env", f"{name}=agents/app/api", "--", "sh", "-c", script, cwd=project)
    assert (done.returncode, done.stdout) == (1, "")
    refusal = f"refused: {failed}. The command: sh"
    assert done.stderr == f"steward secret run: {refusal}\n"
    assert not (tmp_path / "ran").exists()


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
        (  # Secret Service would read the vault's `agents/app/api` for it, and the log name `app/api`
            ["run", "--env", "A=app/api"],
            "app/",
            "{toml}: secrets.agent_prefix must be a group path under agents/ ending in /, not 'app/'",
        ),
        # Under the prefix, but the run's event cannot be written: so no entry is read, an earlier one neither
        (
            ["run", "--env", "A=agents/app/api", "--env", "B=agents/app/ghp_" + "A1b2" * 9],
            "agents/app/",
            "refused: the content holds a secret-shaped string (GitHub token)",
        ),
    ],
    ids=[
        "run",
        "run with none set",
        "a prefix outside agents/",
        "run whose event the log refuses",
    ],
)
def test_a_name_outside_the_agent_prefix_is_refused_before_any_read(
    vault, project, tmp_path, argv, prefix, refusal
):
    configure(project, "secret-service", prefix)
    said = f"steward secret run: {refusal.format(toml=project / 'project.toml')}\n"
    done = steward("secret", *argv, "--", "sh", "-c", f'touch "{tmp_path / "ran"}"', cwd=project)
    assert (done.returncode, done.stdout, done.stderr) == (1, "", said)
    assert not vault.exists() and not (tmp_path / "ran").exists()
    assert not any(event["kind"].startswith("secret.") for event in kinds(project))


def test_secret_service_refuses_a_field_but_the_password(vault, project, tmp_path):
    # `secret-tool lookup` returns the password alone, which must never reach a name the caller asked to
    # hold another field. The refusal comes before any event and any read, an earlier binding's too.
    script = f'touch "{tmp_path / "ran"}"'
    bindings = ["--env", "A=agents/app/api", "--env", "U=agents/app/api:username"]
    done = steward("secret", "run", *bindings, "--", "sh", "-c", script, cwd=project)
    assert (done.returncode, done.stdout) == (1, "")
    assert done.stderr == (
        "steward secret run: refused: secret-tool reads an entry's password only. The field: username\n"
    )
    assert not vault.exists() and not (tmp_path / "ran").exists()
    assert not any(event["kind"].startswith("secret.") for event in kinds(project))


def test_the_command_follows_the_dash_dash_as_given(vault, project, tmp_path):
    # argparse drops the first `--` of a plain positional's values, which would run `git log -- p` as
    # `git log p`: so a command must follow the `--` that ends steward's options, and gets every argument.
    # A usage error, as an entry no event can hold, an empty command name or no `--env`, comes before any
    # event and any read.
    write_script(tmp_path / "show", f'printf "%s\\n" "$@" > "{tmp_path / "got"}"')
    command = [str(tmp_path / "show"), "log", "--", "p"]
    follow = "the command must follow --, which ends steward's options"
    bound = ["--env", "T=agents/app/api"]
    for argv, error in [
        ([*bound, *command], follow),
        ([*bound, "--"], follow),
        (
            [*bound, "--env", os.fsdecode(b"U=agents/app/\xff"), "--", *command],
            "argument --env: takes an <entry>[:field] in UTF-8",
        ),
        ([*bound, "--", ""], "the command's name is empty"),
        (["--", *command], "the following arguments are required: --env"),
    ]:
        done = steward("secret", "run", *argv, cwd=project)
        assert (done.returncode, done.stdout) == (2, "")
        assert done.stderr.endswith(f"steward secret run: error: {error}\n")
        assert not vault.exists() and not (tmp_path / "got").exists()
        assert not any(event["kind"].startswith("secret.") for event in kinds(project))
    done = steward("secret", "run", *bound, "--", *command, cwd=project)
    assert (done.returncode, done.stderr) == (0, "")
    assert (tmp_path / "got").read_text() == "log\n--\np\n"


def test_a_missing_entry_is_refused_by_name(vault, project, tmp_path):
    script = f'touch "{tmp_path / "ran"}"'
    done = steward("secret", "run", "--env", "A=agents/app/gone", "--", "sh", "-c", script, cwd=project)
    assert (done.returncode, done.stdout) == (1, "")
    assert done.stderr == (
        "steward secret run: refused: secret-tool could not read it (exit 1). The entry: agents/app/gone\n"
    )
    assert not (tmp_path / "ran").exists()
    [read] = [event for event in kinds(project) if event["kind"] == "secret.read"]
    assert read["data"] == {"reads": [{"entry": "agents/app/gone", "field": "password"}]}


@pytest.mark.parametrize("where", ["project.toml", "the system path", "nowhere", "a wrong project.toml"])
def test_the_tool_is_found_where_the_caller_has_no_say(vault, project, tmp_path, monkeypatch, capfd, where):
    # A lane sets steward's PATH, so a tool PATH finds first could be its own: steward runs the one at the
    # path project.toml gives, else the one on the system's default path, and never the impostor first on
    # PATH (the vault fixture). A tool found nowhere refuses before any event, naming the path project.toml
    # gives when it gives one.
    trusted, empty = tmp_path / "trusted", tmp_path / "empty"
    empty.mkdir()
    refusals = {
        "nowhere": "refused: secret-tool is not found; set secrets.secret_tool to its absolute path",
        "a wrong project.toml": "refused: secrets.secret_tool names no executable secret-tool; correct that "
        f"path. secrets.secret_tool: {trusted / 'secret-tool'}",
    }
    if where in ("the system path", "nowhere"):
        located(project, None)
    if where == "a wrong project.toml":
        (trusted / "secret-tool").unlink()
    confstr = os.confstr
    system = str(trusted if where == "the system path" else empty)
    monkeypatch.setattr(os, "confstr", lambda name: system if name == "CS_PATH" else confstr(name))
    # A command that cannot be exec'd, so no mutant can replace pytest
    assert cli.main(["secret", "run", "--env", "TOKEN=agents/app/api", "--", str(empty / "cmd")]) == 1
    if where in refusals:
        assert capfd.readouterr() == ("", f"steward secret run: {refusals[where]}\n")
        assert not vault.exists()
        assert not [event for event in kinds(project) if event["kind"].startswith("secret.")]
    else:
        refusal = f"refused: the command could not be exec'd (ENOENT). The command: {empty / 'cmd'}"
        assert capfd.readouterr() == ("", f"steward secret run: {refusal}\n")
        assert vault.read_text() == "secret-tool lookup Path /app/api\n"


def test_doctor_names_the_backend_and_where_it_finds_secret_tool(vault, project, tmp_path, monkeypatch):
    # secret-tool where `secret run` finds it, not the impostor first on PATH; a missing one, naming the path
    # project.toml gives when it gives one; and keepassxc locked
    def checks():
        report = doctor.diagnose(None, dict(os.environ), project)
        return [(check["name"], check["status"], check["detail"]) for check in report["checks"]]

    named, tool = "secret-service (secrets.backend): ", tmp_path / "trusted" / "secret-tool"
    assert ("secret", "OK", f"{named}secret-tool at {tool}") in checks()
    tool.unlink()
    wrong = "secrets.secret_tool names no executable secret-tool, so `steward secret run` refuses; correct"
    wrong += f" that path: {tool}"
    assert ("secret", "FAIL", named + wrong) in checks()
    located(project, None)
    confstr, empty = os.confstr, str(tool.parent)
    monkeypatch.setattr(os, "confstr", lambda name: empty if name == "CS_PATH" else confstr(name))
    missing = (
        "secret-tool not found, so `steward secret run` refuses; secrets.secret_tool takes its absolute path"
    )
    assert ("secret", "FAIL", named + missing) in checks()
    configure(project, "keepassxc")
    locked = "the vault is locked until `steward secret unlock` (#373), so `steward secret run` refuses"
    assert ("secret", "WARN", f"keepassxc (secrets.backend): {locked}") in checks()
