"""`steward secret`'s command line and the reads a lane runs (`secret`): `run` and the command it execs,
`header`, `list` and `show`, and the tools found where the caller has no say."""

import contextlib
import json
import os
import signal
import subprocess
import sys

import pytest
import secretfixtures
from helpers import CHECKOUT, TIMEOUT, soon, steward
from secretagentfixtures import keepassxc, unlocked
from secretfixtures import (
    OTHER,
    SEED,
    SHAPED,
    VALUE,
    configure,
    given,
    kinds,
    located,
    logged,
    owned,
    revealed,
    secret_events,
)
from systemfixtures import write_script

from steward import cli

# The fixture of secret's tests
vault = secretfixtures.vault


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


def test_secret_header_prints_an_mcp_server_s_headers_and_no_value_reaches_a_file_or_the_log(
    vault, project, tmp_path
):
    # An http MCP server's header helper runs this at each connection (#389): its stdout alone carries the
    # values, as one JSON object; the log names each entry, never a value. A name no header takes, or one
    # named twice, refuses before any read; a value holding a line break, which would end the header early
    # so a header the server never sent rides on it, refuses after it, naming the header, not the value.
    shown = steward(
        "secret", "header", "Authorization=agents/app/api", "X-Db=agents/app/db/main", cwd=project
    )
    assert shown.returncode == 0 and shown.stderr == "", shown.stderr
    assert json.loads(shown.stdout) == {"Authorization": VALUE, "X-Db": OTHER}
    [read] = [event for event in kinds(project) if event["kind"] == "secret.read"]
    entries = ["agents/app/api", "agents/app/db/main"]
    assert read["data"] == {"reads": [{"entry": entry, "field": "password"} for entry in entries]}
    for name in ("Bad Name=agents/app/api", "X-Db=agents/app/api"):
        refused = steward("secret", "header", "X-Db=agents/app/db/main", name, cwd=project)
        assert (
            refused.returncode == 1
            and refused.stdout == ""
            and "refused: a header is named" in refused.stderr
        )
    given(tmp_path, "Bearer x\r\nX-Forged: 1")
    refused = steward("secret", "header", "Authorization=agents/app/api", cwd=project)
    assert refused.returncode == 1 and refused.stdout == "" and "The header: Authorization" in refused.stderr
    assert "X-Forged" not in refused.stderr
    assert not any(value in logged(project) for value in (VALUE.encode(), OTHER.encode(), b"X-Forged"))


def test_secret_list_prints_names_times_and_totp_marks_only(vault, project, tmp_path):
    # The agent reads the export, values too, and hands back the names under the group with their modified
    # times and, for an entry with a TOTP secret, the word `totp`, never the secret; each line is the vault's
    # words, so a secret-shaped name is withheld (`recordable`). An entry whose title holds a `/`
    # (`app/deploy-key` in `agents`) is left out, though its path would match.
    configure(project, "keepassxc")
    with unlocked(project, tmp_path):
        done = steward("secret", "list", "agents/app/", cwd=project)
    assert (done.returncode, done.stderr) == (0, "")
    withheld = "steward withheld what it did not write, which holds a secret-shaped string (GitHub token)"
    assert done.stdout == (
        "2026-10-01T10:00:00Z  agents/app/api  totp\n"
        "2026-10-01T11:00:00Z  agents/app/bad  totp\n"
        "2026-10-02T10:00:00Z  agents/app/db/main\n"
        f"{withheld}: withheld  withheld\n"
    )
    assert VALUE not in done.stdout + done.stderr and VALUE.encode() not in logged(project)
    assert SEED not in done.stdout and SEED.encode() not in logged(project)
    assert vault.read_text() == keepassxc(project, "ls", "") + keepassxc(project, "export", "-f", "csv", "")
    [listed] = [event for event in kinds(project) if event["kind"] == "secret.list"]
    assert (listed["data"], listed["actor"]) == ({"group": "agents/app"}, "root")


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
        soon(lambda: (tmp_path / "ready").exists(), "start of the command")
        os.kill(child.pid, signal.SIGTERM)
        child.communicate(timeout=TIMEOUT)
    assert child.returncode == 3
    assert (tmp_path / "got").read_text() == "TERM\n" and int((tmp_path / "pid").read_text()) == child.pid
    assert (tmp_path / "tty").exists()
    if sys.platform == "linux":  # macOS's ps tells no ignored signal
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
    # Started with fds 0 and 1 closed, steward neither writes to them nor ends in a traceback: the command
    # runs, and a `--file` value is on a descriptor of its own above 2, never a free fd 0 or 1, so what the
    # command writes to its stdout never lands in it. Only that effect is asserted: GitHub's runner hands the
    # command a /dev/null on a closed fd 1 that no other host does.
    got = tmp_path / "got"
    script = f'printf %s "$T" > "{got}"; echo stdout 2>/dev/null; cat "$F" >> "{got}"'
    steward_run = [str(CHECKOUT / "bin" / "steward"), "secret", "run", "--env", "T=agents/app/api"]
    command = ["sh", "-c", 'exec "$@" <&- >&-', "sh", *steward_run, "--file", "F=agents/app/db/main", "--"]
    done = subprocess.run(
        [*command, "sh", "-c", script], cwd=project, capture_output=True, text=True, timeout=TIMEOUT
    )
    assert (done.returncode, done.stderr) == (0, "")
    assert got.read_text() == VALUE + OTHER


def test_the_command_follows_the_dash_dash_as_given(vault, project, tmp_path):
    # argparse drops the first `--` of a plain positional's values, which would run `git log -- p` as
    # `git log p`: so a command must follow the `--` that ends steward's options, and gets every argument.
    # A usage error, as an entry no event can hold, an empty command name or no binding, comes before any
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
        (["--", *command], "the following arguments are required: --env or --file"),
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


MARKERS = ["CLAUDECODE", "CODEX_THREAD_ID", "CODEX_SESSION_ID"]

SHOW = "steward secret show agents/app/api --reveal"
SHOWN = "a terminal an agent can read would see the entry's password"


@pytest.mark.parametrize(
    "marker, tty_in, tty_out, entry, refusal",
    [
        *((marker, True, True, "agents/app/api", owned(SHOW, SHOWN, marker)) for marker in MARKERS),
        (None, False, True, "agents/app/api", owned(SHOW, "stdin and stdout are not both a terminal")),
        (None, True, False, "agents/app/api", owned(SHOW, "stdin and stdout are not both a terminal")),
        (
            None,
            True,
            True,
            "agents/other/key",
            "refused: the entry is outside secrets.agent_prefix. The entry: agents/other/key. "
            "secrets.agent_prefix: agents/app/",
        ),
    ],
    ids=[*MARKERS, "stdin", "stdout", "outside the prefix"],
)
def test_show_refuses_under_an_agent_s_markers_without_two_terminals_or_outside_the_prefix(
    vault, project, tmp_path, monkeypatch, marker, tty_in, tty_out, entry, refusal
):
    # Before any event and any read.
    given(tmp_path)
    if marker:
        monkeypatch.setenv(marker, "1")
    status, shown, err = revealed(project, entry, tty_in=tty_in, tty_out=tty_out)
    assert (status, err) == (1, f"steward secret show: {refusal}\n")
    assert SHAPED.encode() not in shown
    assert not vault.exists() and not secret_events(project)


@pytest.mark.parametrize("backend", ["secret-service", "keepassxc"])
def test_show_reveals_the_value_at_the_owner_s_terminal_alone(vault, project, tmp_path, monkeypatch, backend):
    # The `secret.reveal` event names the entry, never the value, which only the terminal shows. That terminal
    # is the owner's own in Orca, whose ORCA_* refuse neither `unlock` nor `show` (#536).
    for name in ("ORCA_TERMINAL_HANDLE", "ORCA_PANE_KEY"):
        monkeypatch.setenv(name, "1")
    configure(project, backend)
    given(tmp_path)
    with unlocked(project, tmp_path) if backend == "keepassxc" else contextlib.nullcontext():
        status, shown, err = revealed(project)
    assert (status, shown, err) == (0, f"{SHAPED}\r\n".encode(), "")
    [reveal] = secret_events(project)
    assert (reveal["kind"], reveal["data"]) == (
        "secret.reveal",
        {"reads": [{"entry": "agents/app/api", "field": "password"}]},
    )
    assert SHAPED.encode() not in logged(project)


@pytest.mark.parametrize("read", ["run --env", "get --to-file", "show"])
def test_an_owner_side_read_that_files_nothing_leaves_local_secret_alone(vault, project, read):
    # Only a read that files a value prepares local/secret/: an owner-side Secret Service read without a
    # `--file` never makes or changes it, so it runs where that name is a regular file.
    held = project / "local" / "secret"
    held.write_text("kept")
    if read == "show":
        status, _, err = revealed(project)
    else:
        argv = {"run --env": ["run", "--env", "T=agents/app/api", "--", "true"]}.get(read)
        done = steward("secret", *(argv or ["get", "agents/app/api", "--to-file", "out"]), cwd=project)
        status, err = done.returncode, done.stderr
    assert (status, err, held.read_text()) == (0, "", "kept")
