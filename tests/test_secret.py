import base64
import contextlib
import ctypes
import datetime
import errno
import fcntl
import getpass
import json
import os
import re
import resource
import select
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from helpers import (
    CHECKOUT,
    LOCKED,
    TIMEOUT,
    MacSocket,
    limited,
    needs,
    old_host_id,
    soon,
    steward,
    write_script,
)
from lanefixtures import build

from steward import (
    cli,
    config,
    doctor,
    doctorsecrets,
    events,
    lanes,
    locks,
    log,
    process,
    renewal,
    scrub,
    secret,
)
from steward.refusals import RESTORE, Refusal
from steward.scrub import SecretError

# Made at run time and shaped like no token the scrub knows, so only construction keeps it out of a record.
VALUE = "correct-horse-" + "battery-staple"
OTHER = "staple-battery-" + "horse-correct"  # the value of the fake vault's second entry, agents/app/db/main
PASSWORD = "tr0ub4dor-" + "and-three"  # the fake vault's, which the fake keepassxc-cli knows by its hex alone
MODE = "stat -f %Lp" if sys.platform == "darwin" else "stat -c %a"  # prints a file's mode in octal
UNLOCKED = (
    "unlocked: the agent holds the vault until `steward secret lock`, an hour without a request, or the "
    "end of this terminal's session\n"
)
# Why an action at the owner's own terminal refuses under an agent's markers (`secret._owned`)
SEEN = "a terminal an agent can read would see the vault's password"


def owned(command, why, marker=None):
    """The refusal of `command`, as typed, outside the owner's own terminal: the fix, `why`, and `marker`."""
    fix = "open a terminal outside any agent, `cd` to the project root and run the same command there"
    named = f". The first agent marker: {marker}" if marker else ""
    return f"refused: {fix}; {why}. The command: {command}{named}"


# A token-shaped name, which no event may hold
TOKEN = "ghp_" + "A1b2" * 9
# The value a row of `set`, `get` or `show` gives the fake tools (`given`): token-shaped too, so the scrub
# refuses any record it would reach
SHAPED = "ghp_" + "S3cr" * 9
# The agent's request for the entry the fake vault knows, as `secret run --env T=agents/app/api` sends it
READ = {"reads": [{"entry": "agents/app/api", "field": "password"}], "lane": None}
SPOKEN = {"protocol": secret.PROTOCOL}  # what a request a row sends by hand and each answer of the agent hold
# RFC 6238's SHA1 test key in base32, and agents/app/api's TOTP secret as KeePassXC exports it: an otpauth
# URI, here with a period that keeps the count at 0 until 2033, so its code is RFC 4226's for count 0
SEED = base64.b32encode(b"12345678901234567890").decode()
OTP = f"otpauth://totp/api?secret={SEED}&period=2000000000"
# The fake vault's entries (group, title, modified, notes, TOTP secret), each holding VALUE as its password;
# and its export as `keepassxc-cli export -f csv` prints it, its root group's name first in each group path
ENTRIES = [
    ("agents/app", "api", "2026-10-01T10:00:00Z", "", OTP),
    ("agents/app", "bad", "2026-10-01T11:00:00Z", "", f"{OTP}&digits=11"),
    ("agents/app/db", "main", "2026-10-02T10:00:00Z", "a\nnote", ""),
    ("agents/app", TOKEN, "2026-10-03T10:00:00Z", "", ""),
    ("agents/apple", "x", "2026-10-04T10:00:00Z", "", ""),
    ("agents/other", "key", "2026-10-05T10:00:00Z", "", ""),
    ("agents", "app/deploy-key", "2026-10-06T10:00:00Z", "", ""),
]
EXPORT = (
    '"Group","Title","Username","Password","URL","Notes","TOTP","Icon","Last Modified","Created"\n'
    + "".join(
        f'"Root/{group}","{title}","u","{VALUE}","","{notes}","{totp}","0","{modified}","2026-09-01T10:00:00Z"\n'
        for group, title, modified, notes, totp in ENTRIES
    )
)

# The fake vault's export as `keepassxc-cli export -f xml` prints it: agents/app/api alone, with a Notes
# field more than a pipe holds (64 KiB), so an import that reads none of it leaves the pipe's writer blocked
PIPEFUL = (
    "<KeePassFile><Root><Group><Name>Root</Name><Group><Name>agents</Name><Group><Name>app</Name><Entry>"
    f"<String><Key>Title</Key><Value>api</Value></String><String><Key>Notes</Key><Value>{'n' * 200000}"
    "</Value></String><Times><LastModificationTime>2026-10-01T10:00:00Z</LastModificationTime></Times>"
    "</Entry></Group></Group></Group></Root></KeePassFile>"
)


@pytest.fixture
def vault(project, fake_bin, tmp_path, monkeypatch):
    """A project whose agents may read `agents/app/` through Secret Service; fakes of `secret-tool` and
    `keepassxc-cli` in `trusted/`, where project.toml names them, that log their argv: the first knowing
    `/app/api` (the entry `agents/app/api`, as Secret Service serves the `agents` group), the second, which
    keeps its environment in `keepassxc-env`, reading only with PASSWORD on its stdin and knowing
    `agents/app/api`, `agents/other/key`, `agents/app/held` (once a row writes the FIFO `held`) and the
    export, each entry's value VALUE or the one a row gives (`given`); both know `agents/app/db/main`,
    whose value is OTHER; it edits `agents/app/api` and adds
    `agents/app/new`, keeping the line after the password in `written`; it exports `export.<format>`; on
    `import`, with the password repeated on the next line, it runs a row's `importing` script first, then
    keeps the XML it reads, from a pipe alone, in `imported.xml` and makes the vault it names, which `merge`
    must find; on `db-create`, with the password
    repeated on the next line, as keepassxc-cli 2.8 does, it refuses a vault already there and keeps a key
    file already there, else makes one, keeping its mode at its making in `made-mode` and then leaving it
    400, then makes a vault with KDBX's signature; and then, while a file `hold` is there, writes its
    caller's PID to `caller` and waits; it makes any group but `agents/bad`; impostors of both first on PATH,
    which keep what they are given in `impostor` and must never run;
    and a password prompt that fails the row if steward asks in-process; a vault with KDBX's signature and a
    key file, neither a real one, where unlock looks for them. A session bus is set, which says nothing of
    the backend. No agent outlives the row."""
    configure(project, "secret-service")
    trusted, argv, value, written = (
        tmp_path / "trusted",
        tmp_path / "argv",
        tmp_path / "value",
        tmp_path / "written",
    )
    trusted.mkdir()
    given(tmp_path, VALUE)
    located(project, trusted)
    for tool in ("secret-tool", "keepassxc-cli"):
        write_script(fake_bin / tool, f'cat > "{tmp_path / "impostor"}"; exit 1')
    write_script(
        trusted / "secret-tool",
        f'echo "secret-tool $*" >> "{argv}"; case "$*" in\n"lookup Path /app/api") cat "{value}";;\n'
        f'"lookup Path /app/db/main") printf %s {OTHER};; *) exit 1;; esac',
    )
    (tmp_path / "export.csv").write_text(EXPORT)
    for path, data in (
        (project / "vault" / "agents.kdbx", bytes.fromhex("03d9a29a67fb4bb5 01000400")),  # KDBX 4.1's header
        (project / "local" / "keys" / "agents.keyx", b"key"),
    ):
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(data)
    write_script(
        trusted / "keepassxc-cli",
        f'echo "keepassxc-cli $*" >> "{argv}"; env > "{tmp_path / "keepassxc-env"}"; IFS= read -r typed\n'
        f'[ "$(printf %s "$typed" | od -An -tx1 | tr -d " \\n")" = "{PASSWORD.encode().hex()}" ] || exit 1\n'
        'for last; do :; done; case "$1 $last" in\n'
        f'"show agents/app/api"|"show agents/other/key") cat "{value}"; echo;;\n'
        f'"show agents/app/held") cat "{tmp_path / "held"}" > /dev/null; cat "{value}"; echo;;\n'
        f'"show agents/app/db/main") echo {OTHER};;\n'
        f'"edit agents/app/api"|"add agents/app/new") IFS= read -r line; printf %s "$line" > "{written}";;\n'
        f'show*|edit*|add*) exit 1;; export*) cat "{tmp_path}/export.$6";;\n'
        'import*) IFS= read -r again; [ "$again" = "$typed" ] || exit 1\n'
        f'[ -e "{tmp_path / "importing"}" ] && . "{tmp_path / "importing"}"\n'
        f'[ -p "$6" ] || exit 1; cat "$6" > "{tmp_path / "imported.xml"}"; : > "$last";;\n'
        'merge*) [ -e "$last" ] || exit 1;;\n'
        f'db-create*) IFS= read -r again; [ "$again" = "$typed" ] && [ ! -e "$last" ] || exit 1\n'
        f'[ -e "$4" ] || {{ printf key > "$4"; {MODE} "$4" > "{tmp_path / "made-mode"}"\n'
        'chmod 400 "$4"; }\n'
        "printf '\\003\\331\\242\\232\\147\\373\\113\\265' > \"$last\"\n"
        f'if [ -e "{tmp_path / "hold"}" ]; then echo $PPID > "{tmp_path / "caller.tmp"}"\n'
        f'mv "{tmp_path / "caller.tmp"}" "{tmp_path / "caller"}"; sleep 60; fi;;\n'
        '"mkdir agents/bad") exit 1;; esac',
    )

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
    # An agent cannot be seen by conftest's leak check, which reads environments that it makes unreadable
    left = agents(tmp_path)
    for pid in left:
        os.kill(pid, signal.SIGKILL)
    assert not left, "an agent outlived its row"


def given(tmp_path, value=SHAPED):
    """`value` as the fake tools' value of each entry they know, from now on."""
    (tmp_path / "value").write_text(value)


def ended(call):
    """What `call()` returned or raised, in a thread the row waits 20 seconds for, so a call that hangs fails
    the row then, not at the suite's timeout."""
    done = []

    def run():
        try:
            done.append(call())
        except Exception as error:
            done.append(error)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(20)
    assert done, "the call still runs after 20 seconds"
    return done[0]


def configure(project, backend, prefix="agents/app/"):
    """`[secrets]` in project.toml: the backend and the agent prefix."""
    toml = project / "project.toml"
    text = re.sub(r'(?m)^agent_prefix = ".*"$', f'agent_prefix = "{prefix}"', toml.read_text())
    toml.write_text(re.sub(r'(?m)^backend = "(keepassxc|secret-service)"$', f'backend = "{backend}"', text))


def located(project, folder):
    """`[secrets] secret_tool` and `keepassxc_cli` in project.toml: the tools in `folder`, or none set."""
    toml = project / "project.toml"
    text = re.sub(r"(?m)^(secret_tool|keepassxc_cli) = .*\n", "", toml.read_text())
    keys = {"secret_tool": "secret-tool", "keepassxc_cli": "keepassxc-cli"} if folder else {}
    lines = "".join(f"{key} = {json.dumps(str(folder / tool))}\n" for key, tool in keys.items())
    toml.write_text(text.replace("[secrets]\n", f"[secrets]\n{lines}"))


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


# The leader of a new session on a pseudo-terminal, as the owner's shell at their terminal is: it runs
# `steward <args>` (OWNER) there, with that terminal or nothing as stdin, keeps its output and exit status in
# files, then waits to be ended, as at a logout.
LEADER = """
import fcntl, os, signal, subprocess, sys, termios
slave, tty, folder, owner, settings, *args = sys.argv[1:]
os.setsid()
fcntl.ioctl(int(slave), termios.TIOCSCTTY, 0)
stdin = int(slave) if tty == "1" else subprocess.DEVNULL
with open(f"{folder}/out", "wb") as out, open(f"{folder}/err", "wb") as err:
    command = [sys.executable, "-X", "utf8", "-c", owner, settings, *args]
    done = subprocess.run(command, stdin=stdin, stdout=out, stderr=err)
with open(f"{folder}/exit.tmp", "w") as file:  # renamed whole, so no row reads it empty
    file.write(str(done.returncode))
os.replace(f"{folder}/exit.tmp", f"{folder}/exit")
signal.pause()
"""
# A Codex lane's sandbox, as Landlock makes one: the process and all it starts write no file and make or
# remove nothing (ABI 1's rights but those to run and to read) but beneath the `writable` folders and
# /dev/null, as Codex's sandbox lets them; and read as before
LANDLOCK = """
import ctypes, os, struct, sys
def landlocked(writable):
    libc = ctypes.CDLL(None, use_errno=True)
    rights = 1 << 1 | sum(1 << bit for bit in range(4, 13))
    ruleset = libc.syscall(444, struct.pack("Q", rights), 8, 0)  # landlock_create_ruleset
    for folder in ["/dev/null", *writable]:  # landlock_add_rule, PATH_BENEATH
        granted = rights if os.path.isdir(folder) else 1 << 1  # a file's: to write it
        beneath = struct.pack("=Qi", granted, os.open(folder, os.O_PATH))
        if ruleset < 0 or libc.syscall(445, ruleset, 1, beneath, 0):
            raise OSError(ctypes.get_errno(), "Landlock refused a folder")
    if ruleset < 0 or libc.prctl(38, 1, 0, 0, 0) or libc.syscall(446, ruleset, 0):  # NO_NEW_PRIVS, restrict
        raise OSError(ctypes.get_errno(), "Landlock refused the sandbox")
"""
# `steward` as bin/steward runs it, with the row's settings: a shorter IDLE, WAIT or MARGIN, another uid for
# the agent's own, a prompt that fails the row, steward leading a session of its own (no terminal's then),
# a lock of the caller's held on a descriptor above 2 (as flock(1) holds one), closed descriptors, a working
# directory of the row's, the system's default path (the OS keyring's fakes), a
# send of descriptors that the system refuses with the errno given or that meets the open-file limit, lowered
# at its call to the descriptors open then, a chdir into the path given that a sandbox's rule refuses
# (EPERM), a link made at the path given that fails with the errno given, the code this host has
# (`renewal._code`) as given and loaded, a Codex lane's sandbox (LANDLOCK) that lets it write beneath the
# folders given alone, or, in place of a command, `secret.renew` as `steward watch tool` runs it at a tick.
# Its argv holds the row's tmp_path, by which the vault fixture finds an agent.
OWNER = (
    LANDLOCK
    + """
import getpass, json, pathlib
settings = json.loads(sys.argv.pop(1))
sys.path.insert(0, settings["checkout"])
from steward import cli, renewal, secret
secret.IDLE = settings.get("idle", secret.IDLE)
secret.WAIT = settings.get("wait", secret.WAIT)
secret.MARGIN = settings.get("margin", secret.MARGIN)
if "uid" in settings:
    os.getuid = lambda: settings["uid"]
if not settings.get("prompt", True):
    def prompted(prompt):
        raise AssertionError("prompted for the vault's password")
    getpass.getpass = prompted
if settings.get("lead"):
    os.setsid()
if "flocked" in settings:
    import fcntl
    fcntl.flock(os.open(settings["flocked"], os.O_RDWR | os.O_CREAT), fcntl.LOCK_EX)
for fd in settings.get("closed", []):
    os.close(fd)
if "unsent" in settings:
    import socket
    def unsent(*args):
        raise OSError(settings["unsent"], os.strerror(settings["unsent"]))
    socket.send_fds = unsent
if settings.get("full"):
    import resource, socket
    def full(*args, send=socket.send_fds):
        free = os.dup(2)
        os.close(free)
        resource.setrlimit(resource.RLIMIT_NOFILE, (free, resource.getrlimit(resource.RLIMIT_NOFILE)[1]))
        return send(*args)
    socket.send_fds = full
if "cwd" in settings:
    os.chdir(settings["cwd"])
if "system" in settings:
    confstr = os.confstr
    os.confstr = lambda name: settings["system"] if name == "CS_PATH" else confstr(name)
if "unreached" in settings:
    chdir = os.chdir
    def unreached(path):
        if str(path) == settings["unreached"]:
            raise PermissionError(1, os.strerror(1), str(path))
        chdir(path)
    os.chdir = unreached
if "unlinked" in settings:
    link, (at, number) = os.link, settings["unlinked"]
    def unlinked(source, path):
        if str(path) == at:
            raise OSError(number, os.strerror(number), str(path))
        link(source, path)
    os.link = unlinked
if "code" in settings:
    renewal._code = lambda: settings["code"]
    renewal._LOADED = settings["code"]
if "landlocked" in settings:
    landlocked(settings["landlocked"])
if settings.get("renew"):
    sys.exit(secret.renew(pathlib.Path.cwd(), dict(os.environ)))
sys.exit(cli.main(sys.argv[1:]))
"""
)


class Terminal:
    """`steward *args` run by the owner at a terminal of their own (LEADER), from the project."""

    def __init__(self, project, tmp_path, args, tty, settings):
        self.folder = Path(tempfile.mkdtemp(dir=tmp_path))
        self.master, slave = os.openpty()
        settings = json.dumps({"checkout": str(CHECKOUT), "row": str(tmp_path), **settings})
        command = [sys.executable, "-c", LEADER, str(slave), str(int(tty)), str(self.folder), OWNER, settings]
        devnull = subprocess.DEVNULL
        self.leader = subprocess.Popen(
            [*command, *args], cwd=project, pass_fds=(slave,), stdin=devnull, stdout=devnull, stderr=devnull
        )
        os.close(slave)
        self.shown = b""

    def asked(self, prompt=b"Password for "):
        """Wait until the `prompt` shows, which getpass prints once echo is off."""
        deadline = time.monotonic() + TIMEOUT
        while prompt not in self.shown and time.monotonic() < deadline:
            if select.select([self.master], [], [], 0.05)[0]:
                self.shown += os.read(self.master, 4096)
            elif (self.folder / "exit").exists():
                break
        assert prompt in self.shown, self.done()

    def type(self, text, prompt=b"Password for "):
        """Type `text` and Enter once the `prompt` shows."""
        self.asked(prompt)
        os.write(self.master, text.encode() + b"\n")

    def done(self):
        """steward's exit status, stdout and stderr, once it has exited."""
        soon(lambda: (self.folder / "exit").exists(), "exit of steward")
        said = (self.folder / name for name in ("exit", "out", "err"))
        return tuple(int(text) if text.isdigit() else text for text in (path.read_text() for path in said))

    def close(self):
        """End the session, as a closed terminal or a logout does; again does nothing."""
        if self.master is None:
            return
        self.leader.kill()
        with contextlib.suppress(OSError):
            self.shown += os.read(self.master, 65536) if select.select([self.master], [], [], 0)[0] else b""
        os.close(self.master)  # before the wait: on macOS a leader does not end while its output waits unread
        self.master = None
        self.leader.wait()


@contextlib.contextmanager
def terminal(project, tmp_path, *args, tty=True, **settings):
    session = Terminal(project, tmp_path, args, tty, settings)
    try:
        yield session
    finally:
        session.close()


def agents(tmp_path):
    """The row's live agents, by the tmp_path in their argv (OWNER's), their leaders aside."""
    listed = subprocess.run(["ps", "-A", "-ww", "-o", "pid=,command="], capture_output=True, check=True)
    rows = (line.split(None, 1) for line in listed.stdout.decode(errors="replace").splitlines())
    shown = [row for row in rows if len(row) == 2 and str(tmp_path) in row[1] and "TIOCSCTTY" not in row[1]]
    return [int(pid) for pid, _ in shown if process.start_time(int(pid)) is not None]


@contextlib.contextmanager
def unlocked(project, tmp_path, **settings):
    """The vault unlocked by the owner at their terminal (`terminal`), the agent's PID and start time; ended
    afterwards, by a SIGTERM or else a SIGKILL: a lock waits for an agent that drops every request."""
    with terminal(project, tmp_path, "secret", "unlock", **settings) as session:
        session.type(PASSWORD)
        assert session.done() == (0, UNLOCKED, "")
        [pid] = agents(tmp_path)
        running = pid, process.start_time(pid)
        try:
            yield session, running
        finally:
            with contextlib.suppress(ProcessLookupError):
                os.kill(running[0], signal.SIGTERM)
            try:
                soon(lambda: not process.alive(*running), "end of the agent at its SIGTERM")
            except AssertionError:  # one that ignores it
                os.kill(running[0], signal.SIGKILL)
    assert PASSWORD.encode() not in session.shown, "the password was echoed"


def nowhere(tmp_path, *said):
    """PASSWORD is in none of `said` and no file of the row: its root, its HOME, the tools' argv and
    environment, the outputs steward and the fakes kept."""
    assert not [text for text in said if PASSWORD in text]
    files = [path for path in tmp_path.rglob("*") if path.is_file() and not path.is_symlink()]
    assert not [path for path in files if PASSWORD.encode() in path.read_bytes()]


def connected(project):
    """A connection to the agent's socket, or None once nothing listens there."""
    client = socket.socket(socket.AF_UNIX)
    client.settimeout(TIMEOUT)
    try:
        with secret._within(project / "local" / "secret"):
            client.connect(secret.SOCKET)
    except OSError:
        client.close()
        return None
    return client


def pestered(project, running, seconds, fed=b""):
    """Whether the agent still runs after `seconds` of a connection every 0.1 s that sends nothing and closes;
    or, with `fed`, of one connection kept open and fed it a byte at a time, a new one once the agent drops
    it."""
    client, deadline = None, time.monotonic() + seconds
    while time.monotonic() < deadline and process.alive(*running):
        client = client or connected(project)
        if client and fed:
            try:
                client.send(fed)
            except OSError:  # dropped
                client.close()
                client = None
        elif client:
            client.close()
            client = None
        time.sleep(0.1)
    if client:
        client.close()
    return process.alive(*running)


def answered(client):
    """What the agent said on `client` until it closed, nothing when it dropped it."""
    said = b""
    with contextlib.suppress(ConnectionResetError):
        while chunk := client.recv(65536):
            said += chunk
    client.close()
    return said


def keepassxc(project, *argv):
    """What the fake keepassxc-cli logs for `argv`: the vault and the key file around it."""
    kdbx, key = project / "vault" / "agents.kdbx", project / "local" / "keys" / "agents.keyx"
    return f"keepassxc-cli {argv[0]} -q -k {key} {' '.join([*argv[1:-1], str(kdbx), argv[-1]]).strip()}\n"


def test_unlock_then_a_keepassxc_read_delivers_the_value_and_never_the_password(vault, project, tmp_path):
    # The owner types the password once into `unlock` at their terminal, which checks it and forks the agent.
    # The agent runs the keepassxc-cli it was unlocked with, the password on its stdin, even after
    # project.toml names the impostors; `secret run` gets the value alone, and the agent logs the read by
    # name. The password is in no file, argv, environment or output, and was never echoed.
    configure(project, "keepassxc")
    with unlocked(project, tmp_path):
        located(project, tmp_path / "bin")
        script = f'printf %s "$T" > "{tmp_path / "got"}"'
        done = steward("secret", "run", "--env", "T=agents/app/api", "--", "sh", "-c", script, cwd=project)
        assert (done.returncode, done.stdout, done.stderr) == (0, "", "")
    assert (tmp_path / "got").read_text() == VALUE
    assert vault.read_text() == keepassxc(project, "ls", "") + keepassxc(
        project, "show", "-s", "-a", "password", "agents/app/api"
    )
    [read] = [event for event in kinds(project) if event["kind"] == "secret.read"]
    assert read["data"] == {"reads": [{"entry": "agents/app/api", "field": "password"}]}
    assert read["actor"] == "root"
    nowhere(tmp_path, done.stdout, done.stderr)


@pytest.mark.parametrize(
    "argv, refusal",
    [
        (
            ["run", "--env", "K=agents/other/key", "--", "sh", "-c", "touch ran"],
            "refused: the entry is outside secrets.agent_prefix. The entry: agents/other/key. "
            "secrets.agent_prefix: agents/app/",
        ),
        (
            ["list", "agents/other"],
            "refused: the group is outside secrets.agent_prefix. The group: agents/other/. "
            "secrets.agent_prefix: agents/app/",
        ),
        (
            ["set", "agents/other/key"],
            "refused: the entry is outside secrets.agent_prefix. The entry: agents/other/key. "
            "secrets.agent_prefix: agents/app/",
        ),
    ],
    ids=["run", "list", "set"],
)
def test_the_agent_refuses_an_entry_outside_the_prefix_it_was_unlocked_with(
    vault, project, tmp_path, argv, refusal
):
    # A lane may widen agent_prefix in project.toml, which the caller checks: the agent checks the one it was
    # unlocked with, before any event and any read.
    configure(project, "keepassxc")
    with unlocked(project, tmp_path):
        configure(project, "keepassxc", "agents/")
        done = steward("secret", *argv, cwd=project, stdin=SHAPED)
    assert (done.returncode, done.stdout, done.stderr) == (1, "", f"steward secret {argv[0]}: {refusal}\n")
    assert vault.read_text() == keepassxc(project, "ls", "") and not (tmp_path / "written").exists()
    assert not (project / "ran").exists()
    assert not any(event["kind"].startswith("secret.") for event in kinds(project))


@pytest.mark.parametrize("ending", ["lock", "a lock its caller left", "logout", "idle", "killed"])
def test_a_lock_a_logout_an_idle_agent_and_a_kill_each_clear_the_vault(vault, project, tmp_path, ending):
    # `steward secret lock`, the end of the session the owner unlocked in (its leader ended), and IDLE
    # seconds without a request each end the agent and remove its socket: a read refuses again, as locked. A
    # version request, which `steward watch tool` sends at each tick, leaves the idle time as it was.
    # A lock whose caller left before its answer, as at a Ctrl-C, ends it too, though that answer's send
    # fails (EPIPE). A killed agent leaves its socket, which refuses every connection, so the vault is locked
    # then too, and the next unlock removes it and starts.
    configure(project, "keepassxc")
    with unlocked(project, tmp_path, **({"idle": 1} if ending == "idle" else {})) as (session, running):
        if ending == "lock":
            assert steward("secret", "lock", cwd=project).returncode == 0
        if ending == "a lock its caller left":
            client = connected(project)
            client.sendall(json.dumps({"lock": True}).encode())
            client.close()  # before the agent reads to its end, so it answers no one
        if ending == "logout":
            session.close()
        if ending == "killed":
            os.kill(running[0], signal.SIGKILL)

        def ended():
            if ending == "idle":  # asked its code before each look, more often than its idle time
                with contextlib.suppress(Refusal):  # unanswered, as taken when its idle time ran out
                    assert not secret.stale(project)
            return not process.alive(*running)

        soon(ended, "end of the agent")
        assert (project / "local" / "secret" / "agent.sock").exists() == (ending == "killed")
        done = steward("secret", "run", "--env", "T=agents/app/api", "--", "true", cwd=project)
        assert (done.returncode, done.stderr) == (1, f"steward secret run: {LOCKED}\n")
        locked = steward("secret", "lock", cwd=project)  # with none to end
        assert (locked.returncode, locked.stdout, locked.stderr) == (0, "", "")
    if ending == "killed":
        with unlocked(project, tmp_path):
            assert secret._asked(project, READ, None) == {"values": [VALUE], "files": []}


@pytest.mark.parametrize(
    "connections",
    ["empty", "trickled", "open at the logout", "a logout in a read", "a logout in the first read"],
)
def test_only_a_whole_request_in_time_keeps_the_agent_and_none_is_answered_after_its_end(
    vault, project, tmp_path, connections
):
    # A connection that sends nothing, or a request a byte at a time, never renews the idle time, and the
    # trickle is dropped (WATCH seconds for a whole request), so the agent still ends; an answered read does
    # renew it. A request that comes whole after the session's end gets no answer and no read; one whose
    # session ends during a read gets no answer, and no read after that one.
    configure(project, "keepassxc")
    idle = {"empty": {"idle": 4}, "trickled": {"idle": 2}}.get(connections, {})
    with unlocked(project, tmp_path, **idle) as (session, running):
        if connections == "empty":
            assert pestered(project, running, 2)
            assert secret._asked(project, READ, None) == {"values": [VALUE], "files": []}
            assert pestered(project, running, 3), "an answered read did not renew the idle time"
            assert not pestered(project, running, TIMEOUT), "empty connections kept the agent"
        if connections == "trickled":
            assert not pestered(project, running, TIMEOUT, fed=b" "), "a trickled request kept the agent"
        if connections == "open at the logout":
            client = connected(project)
            client.sendall(json.dumps({**READ, "by": time.monotonic() + secret.WAIT, **SPOKEN}).encode())
            session.close()
            client.shutdown(socket.SHUT_WR)
            assert answered(client) == b""
            soon(lambda: not process.alive(*running), "end of the agent with its session")
            assert vault.read_text() == keepassxc(project, "ls", "")
        if connections.startswith("a logout in"):
            os.mkfifo(tmp_path / "held")
            held = keepassxc(project, "show", "-s", "-a", "password", "agents/app/held")
            entries = ["agents/app/held", *(["agents/app/api"] if connections.endswith("first read") else [])]
            client = connected(project)
            reads = [{"entry": entry, "field": "password"} for entry in entries]
            client.sendall(
                json.dumps({**READ, "reads": reads, "by": time.monotonic() + secret.WAIT, **SPOKEN}).encode()
            )
            client.shutdown(socket.SHUT_WR)
            soon(lambda: vault.read_text().endswith(held), "start of the read")
            session.close()
            (tmp_path / "held").write_text("")  # which lets the read end
            assert answered(client) == b""
            soon(lambda: not process.alive(*running), "end of the agent with its session")
            assert vault.read_text() == keepassxc(project, "ls", "") + held


def test_one_agent_holds_the_vault_and_lock_says_whether_it_ended(
    vault, project, tmp_path, monkeypatch, capfd
):
    # `unlock` takes the vault's lock before its prompt, and the agent holds it for its life, though unlock
    # ran with stdout and stderr closed: another unlock, while one prompts or an agent runs, refuses before
    # any prompt (OWNER's raises). `lock` succeeds only once no agent holds it, so it fails while an unlock
    # prompts.
    configure(project, "keepassxc")
    held = (
        "steward secret unlock: refused: an agent holds the vault already, or another unlock is at its "
        "prompt; `steward secret lock` ends the agent\n"
    )
    with terminal(project, tmp_path, "secret", "unlock", closed=[1, 2]) as first:
        first.asked()
        with terminal(project, tmp_path, "secret", "unlock", prompt=False) as second:
            assert second.done() == (1, "", held)
        with monkeypatch.context() as patched:  # the lock's wait, not the agent's for a read
            patched.setattr(secret, "WAIT", 1)
            assert cli.main(["secret", "lock"]) == 1
        assert capfd.readouterr() == (
            "",
            "steward secret lock: refused: the agent did not end, or an unlock is still at its prompt; "
            "ending the session it was unlocked in ends it\n",
        )
        first.type(PASSWORD)
        assert first.done() == (0, "", "")
        [pid] = agents(tmp_path)
        running = pid, process.start_time(pid)
        with terminal(project, tmp_path, "secret", "unlock", prompt=False) as third:
            assert third.done() == (1, "", held)
        assert secret._asked(project, READ, None) == {"values": [VALUE], "files": []}
        assert cli.main(["secret", "lock"]) == 0
        soon(lambda: not process.alive(*running), "end of the agent at a lock that succeeded")


@pytest.mark.parametrize("folder", ["writable", "read-only"])
def test_a_lock_ends_an_agent_unlocked_before_requests_carried_a_deadline(
    vault, project, monkeypatch, capfd, folder
):
    # An agent keeps running the code it was unlocked with when steward's checkout is updated: one from
    # before #410, whose parser this stands in for, ends only on a request that is exactly {"lock": true}
    # and answers any other as a read, refused for want of a lane. So `lock` sends exactly that, first: a
    # folder it then cannot make mode 700 to wait for the agent's end, as on a read-only file system, still
    # lets the agent end, and lock refuses by that cause.
    with socket.socket(socket.AF_UNIX) as listener, ThreadPoolExecutor() as pool:
        with secret._within(secret._folder(project)):
            listener.bind(secret.SOCKET)
        listener.listen()
        listener.settimeout(TIMEOUT)
        if folder == "read-only":
            refused_on(monkeypatch, "chmod", project / "local" / "secret", errno.EROFS)

        def old_agent():
            with listener.accept()[0] as connection:
                request = json.loads(secret._received(connection, time.monotonic() + TIMEOUT)[0])
                answer = {} if request == {"lock": True} else {"refused": [[False, "'lane'"]]}
                connection.sendall(json.dumps(answer).encode())

        served = pool.submit(old_agent)
        status = cli.main(["secret", "lock"])
        served.result()
    if folder == "writable":
        assert (status, capfd.readouterr()) == (0, ("", ""))
    else:
        refused = f"refused: steward cannot make {project / 'local' / 'secret'} a folder of mode 700"
        assert (status, capfd.readouterr()) == (1, ("", f"steward secret lock: {refused}{READ_ONLY}\n"))


@contextlib.contextmanager
def old_agent(project, answer=None):
    """An agent unlocked before #664, in a thread: it holds the vault's lock and its socket, states no
    protocol, and refuses every request but a lock as its parser's bare KeyError (`'value'`, as #661's
    `set --field url` met one), or gives every such request `answer`; a lock ends it, its socket and lock
    freed. Yields each request it took."""
    took, stop, folder = [], threading.Event(), secret._folder(project)
    lock = os.open(folder / secret.LOCK, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(lock, fcntl.LOCK_EX)
    listener = socket.socket(socket.AF_UNIX)
    with secret._within(folder):
        listener.bind(secret.SOCKET)
    listener.listen()
    listener.settimeout(0.1)

    def serve():
        try:
            while not stop.is_set():
                try:
                    connection = listener.accept()[0]
                except TimeoutError:
                    continue
                with connection:
                    took.append(json.loads(secret._received(connection, time.monotonic() + TIMEOUT)[0]))
                    locking = took[-1] == {"lock": True}
                    connection.sendall(
                        json.dumps({} if locking else answer or {"refused": [[False, "'value'"]]}).encode()
                    )
                if locking:
                    return
        finally:
            (folder / secret.SOCKET).unlink()
            listener.close()
            os.close(lock)

    with ThreadPoolExecutor(1) as pool:
        served = pool.submit(serve)
        try:
            yield took
        finally:
            stop.set()
            served.result()


@pytest.mark.parametrize(
    "keyring", ["stored", "missing", "stored, the caller Landlocked", "stored, no keepassxc-cli"]
)
def test_a_command_never_gets_a_raw_error_from_an_agent_older_than_itself(
    vault, project, tmp_path, monkeypatch, keyring
):
    # An agent unlocked before #664 runs its old code after an update and refuses a request it does not
    # know with a bare KeyError, stating no protocol. Where the OS keyring starts an agent with no prompt
    # and the start's pre-flight passes, the command ends the old one and the one it starts answers; else
    # it refuses, in one line naming `steward secret lock`, by the lock's cause in a Codex lane's sandbox
    # (Landlock, which governs no chmod), or naming secrets.keepassxc_cli where it names no executable since
    # the old agent's unlock, and the old agent runs on.
    configure(project, "keepassxc")
    system = os_keyring(project, tmp_path, *(["stored"] if keyring.startswith("stored") else []))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    landlocked = {"landlocked": []} if keyring.endswith("Landlocked") else {}
    if landlocked:
        needs("Landlock")
    script = f'printf %s "$T" > "{tmp_path / "got"}"'
    argv = ["secret", "run", "--env", "T=agents/app/api", "--", "sh", "-c", script]
    with old_agent(project) as took:
        if keyring.endswith("keepassxc-cli"):
            located(project, tmp_path / "nowhere")
        with terminal(
            project, tmp_path, *argv, tty=False, prompt=False, system=str(system), **landlocked
        ) as session:
            said = session.done()
        locks = [request == {"lock": True} for request in took]
    if keyring != "stored":
        local = project / "local"
        unopened = f"; make {local}{RESTORE}. The system said: [Errno 13] Permission denied: "
        unopened = f"{secret.UNSTARTED}{unopened}'{local / 'secret' / secret.LOCK}'"
        untooled = "refused: secrets.keepassxc_cli names no executable keepassxc-cli; correct that path. "
        untooled = f"{untooled}secrets.keepassxc_cli: {tmp_path / 'nowhere' / 'keepassxc-cli'}"
        refused = {"missing": secret.STALE, "stored, the caller Landlocked": unopened}.get(keyring, untooled)
        assert said == (1, "", f"steward secret run: {refused}\n") and locks == [False]
        assert not (tmp_path / "got").exists() and not agents(tmp_path)
        return
    [pid] = agents(tmp_path)
    try:
        assert said == (0, "", "") and (tmp_path / "got").read_text() == VALUE
        assert locks == [False, True]
    finally:
        os.kill(pid, signal.SIGKILL)


def test_a_request_the_agent_does_not_know_refuses_by_name(vault, project, tmp_path):
    # A kind the agent does not serve, a part its kind does not hold and one it lacks each refuse by name,
    # never as a bare KeyError, before any event and any read; a request in no protocol or another, as from
    # a steward older than the agent, refuses before all of them. Each refusal states the agent's protocol,
    # so the caller takes none for an older agent's.
    configure(project, "keepassxc")
    unknown = "refused: the vault's agent serves no request of these names. The request names: "
    requests = [
        ({"frob": True, "lane": None}, f"{unknown}frob"),
        ({"write": "agents/app/api", "value": VALUE, "notes": VALUE, "lane": None}, f"{unknown}notes"),
        (
            {"reads": [{"entry": "agents/app/api"}], "lane": None},
            "refused: the request lacks a part the agent reads. It lacks: field",
        ),
    ]
    with unlocked(project, tmp_path):
        for request, refusal in requests:
            with pytest.raises(Refusal) as refused:
                secret._asked(project, request, None)
            assert type(refused.value) is Refusal and str(refused.value) == refusal
        client = connected(project)
        client.sendall(json.dumps({**READ, "by": time.monotonic() + secret.WAIT}).encode())
        client.shutdown(socket.SHUT_WR)
        assert json.loads(answered(client)) == {"refused": [[False, OLDER]], **SPOKEN}
    assert vault.read_text() == keepassxc(project, "ls", "")
    assert not any(event["kind"].startswith("secret.") for event in kinds(project))


OLDER = "refused: this steward is older than the vault's agent; run the installed one"
STALE_AGENT = (
    "the vault's agent runs other steward code than this host's, as from before an update; `steward secret "
    "lock` ends it, then the owner unlocks it with `steward secret unlock` at their own terminal"
)


@pytest.mark.parametrize(
    "agent, keyring",
    [
        ("before #664", "stored"),
        ("before #664", "missing"),
        ("before #664", "stored, its folder read-only"),
        ("of a newer protocol", "stored"),
        ("older code", "stored"),
        ("this code", "stored"),
    ],
)
def test_the_update_path_ends_a_stale_agent_the_os_keyring_restarts_and_doctor_warns_of_any_other(
    vault, project, tmp_path, monkeypatch, agent, keyring
):
    # After an update, `steward watch tool`, once it runs this host's code, ends the agent that runs code
    # other than this host's, one from before #664 included, and starts the next on this code from the OS
    # keyring, as one step that only a caller able to do both takes: one only the owner's unlock starts
    # again runs on, as does one whose folder the caller cannot prepare (as in a Codex lane's sandbox), for a
    # command as for the watcher. Doctor warns of each, naming `steward secret lock`, and of an agent it
    # cannot ask.
    configure(project, "keepassxc")
    system = os_keyring(project, tmp_path, *([] if keyring == "missing" else ["stored"]))
    on_path(monkeypatch, system)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    code = {"code": [0]} if agent == "older code" else {}
    if code:  # the files this host has now, which this process did not load
        monkeypatch.setattr(renewal, "_code", lambda: [0])

    def renewed():  # by a watcher on this host's code, in a process of its own, which the agent forks from
        with terminal(
            project, tmp_path, tty=False, prompt=False, system=str(system), renew=True, **code
        ) as run:
            assert run.done() == (0, "", "")

    def line():
        report = doctor.diagnose(None, dict(os.environ), project)
        [found] = [(c["status"], c["detail"]) for c in report["checks"] if c["name"] == "secret.agent"]
        return found

    current = ("OK", "no agent of the vault runs other steward code than this host's")
    if agent != "older code" and agent != "this code":
        newer = {"refused": [[False, OLDER]], "protocol": secret.PROTOCOL + 1}
        with old_agent(project, newer if agent == "of a newer protocol" else None) as took:
            if keyring.endswith("read-only"):
                refused_on(monkeypatch, "chmod", project / "local" / "secret", errno.EROFS)
                environ = dict(os.environ)
                for caller in (secret.renew, lambda root, environ: secret._asked(root, READ, environ)):
                    with pytest.raises(Refusal) as refused:
                        caller(project, environ)
                    assert str(refused.value).endswith(READ_ONLY)
            elif agent == "before #664":
                renewed()
            left = line()
        locks = [request == {"lock": True} for request in took]
        if agent == "of a newer protocol":
            assert (locks, left) == (
                [False],
                ("WARN", f"steward cannot ask the vault's agent which code it runs: {OLDER}"),
            )
        elif keyring != "stored":  # the watcher's look, the command's read if any, then doctor's
            assert (locks, left) == ([False] * (2 + keyring.endswith("read-only")), ("WARN", STALE_AGENT))
        else:
            [pid] = agents(tmp_path)
            try:
                assert (locks, left) == ([False, True], current)
                assert secret._asked(project, READ, None) == {"values": [VALUE], "files": []}
            finally:
                os.kill(pid, signal.SIGKILL)
        if keyring != "stored":
            assert not agents(tmp_path)
        return
    with unlocked(project, tmp_path) as (_, running):
        secret.renew(project, dict(os.environ))  # by a watcher still on the code it loaded before the update
        assert process.alive(*running)
        renewed()
        assert process.alive(*running) == (agent == "this code")
        [pid] = agents(tmp_path)
        try:
            assert line() == current
            assert secret._asked(project, READ, None) == {"values": [VALUE], "files": []}
        finally:
            if pid != running[0]:
                os.kill(pid, signal.SIGKILL)


def refused_on(monkeypatch, call, path, code):
    """os.`call` refused with `code` for `path`, or for any argument where `path` is None, as no row makes a
    read-only file system, another user's folder, a sandbox's rule or an I/O error without root; every other
    call as it is."""
    real = getattr(os, call)

    def refused(target, *args, **flags):
        if path is None or str(target) == str(path):
            raise OSError(code, os.strerror(code), *(() if path is None else (str(target),)))
        return real(target, *args, **flags)

    monkeypatch.setattr(os, call, refused)


READ_ONLY = (
    ": its file system is read-only here, as a Codex lane's sandbox makes it; run this where it can be "
    "written, as at the owner's own terminal"
)
STEPS = [
    ("run", "prepare: a link"),
    ("run", "prepare: a link, as Python 3.11 reads it"),
    ("lock", "prepare: read-only"),
    ("unlock", "prepare: a file in its place"),
    ("unlock", "prepare: a file above it"),
    ("lock", "prepare: another user's"),
    ("lock", "prepare: EPERM on the owner's own"),
    ("lock", "prepare: a parent without the owner's bits"),
    ("lock", "prepare: another errno"),
    ("lock", "cwd: unreadable"),
    ("lock", "chdir: absent"),
    ("lock", "chdir: a file in its place"),
    ("lock", "chdir: EPERM"),
    ("lock", "chdir: another user's"),
    ("lock", "chdir: a link"),
    ("lock", "chdir: the folder without the owner's bits"),
    ("lock", "chdir: another errno"),
    ("lock", "connect: absent"),
    ("lock", "connect: EPERM"),
    ("lock", "connect: another errno"),
    ("lock", "come back: unsearchable"),
    ("lock", "come back: another errno"),
    ("lock", "send: another errno"),
    ("lock", "receive: another errno"),
]


def is_dir_311(path):
    """Python 3.11's `Path.is_dir`: an OSError but ENOENT, ENOTDIR, EBADF and ELOOP raises, where 3.14's
    returns False, so a mkdir with `exist_ok` over a link into a folder it cannot search raises EACCES."""
    try:
        return stat.S_ISDIR(path.stat().st_mode)
    except OSError as error:
        if error.errno not in (errno.ENOENT, errno.ENOTDIR, errno.EBADF, errno.ELOOP):
            raise
        return False


@pytest.mark.parametrize(("command", "case"), STEPS, ids=[case for _, case in STEPS])
def test_each_step_to_the_agent_refuses_by_only_the_cause_its_check_shows(
    vault, project, tmp_path, monkeypatch, capfd, command, case
):
    # DESIGN §6.5's table, a case per line: each step on the way to the agent (preparing `local/secret/`,
    # opening the working directory to come back to, the chdir into the folder, the connect, coming back,
    # the send and the receive) refuses by the step and only the cause the code checks, an errno, a link or
    # an owner's uid, with a fix that is safe wherever it is given, never with the system's error alone. An
    # errno the code does not tell apart gives the step and the system's words, no cause and no fix; making
    # the socket and opening the working directory meet one at a real open-file limit
    # (`test_at_the_open_file_limit_...`). Lock meets every step but preparing first, through its ask;
    # unlock prepares before any connect, so it shows the file causes of preparing, and an owner-side
    # `run --file` on Secret Service, in-process, the link's, on this Python and as 3.11's `Path.is_dir`
    # reads it (an EACCES raised where 3.14's gives False). What needs root or a sandbox, or a fault, is
    # faked: an errno (`refused_on`, a socket class), and another user's uid as steward's own; the rest are
    # real.
    configure(project, "secret-service" if command == "run" else "keepassxc")
    local, folder, cwd = project / "local", project / "local" / "secret", project / "dark"
    sock, moved, elsewhere = folder / secret.SOCKET, project / "local-moved", project / "elsewhere"
    chmod = os.chmod  # the row's own, as it may fake the system's
    made = f"refused: steward cannot make {folder} a folder of mode 700"
    reach = f"refused: steward cannot reach {folder}, the agent's folder"
    connect = f"refused: steward cannot connect to {sock}, the agent's socket"
    opened = (
        "refused: steward cannot open the directory it runs in, to come back to it from the agent's folder"
    )
    back = "refused: steward cannot come back from the agent's folder to the directory it runs in"
    searched = "; run this from a directory it can read and search"
    other = ": another user owns it; give it back to yours (`chown`), or remove it, and steward makes it anew"
    file = ": it, or a folder above it, is not a directory; move that away, and steward makes the folder anew"
    denied = f"; make {local}{RESTORE}. The system said: [Errno 13] Permission denied: '{folder}'"
    linked = f": it is a link, so steward does not use it: {events.REMEDY}. It leads to: "
    inner = elsewhere / "inner"
    ruled = (
        ": the system does not permit it (EPERM), which no permission bit or flag gives here, as a sandbox "
        "such as a Codex lane's refuses it; run this outside one, as at the owner's own terminal. The system "
        "said: [Errno 1] Operation not permitted"
    )
    refusals = {
        "prepare: a link": f"{made}{linked}{inner}",
        "prepare: a link, as Python 3.11 reads it": f"{made}{linked}{inner}",
        "prepare: read-only": f"{made}{READ_ONLY}",
        "prepare: a file in its place": f"{made}{file}",
        "prepare: a file above it": f"{made}{file}",
        "prepare: another user's": f"{made}{other}",
        "prepare: EPERM on the owner's own": f"{made}: the system does not permit it (EPERM). The system "
        f"said: [Errno 1] Operation not permitted: '{folder}'",
        "prepare: a parent without the owner's bits": f"{made}{denied}",
        "prepare: another errno": f"{made}. The system said: [Errno 5] Input/output error: '{folder}'",
        "cwd: unreadable": f"{opened}{searched}. The system said: [Errno 13] Permission denied: '.'",
        "chdir: a file in its place": f"{reach}{file}",
        "chdir: EPERM": f"{reach}{ruled}: '{folder}'",
        "chdir: another user's": f"{reach}{other}",
        "chdir: a link": f"{reach}{linked}{elsewhere}",
        "chdir: the folder without the owner's bits": f"{reach}{denied}",
        "chdir: another errno": f"{reach}. The system said: [Errno 5] Input/output error: '{folder}'",
        "connect: EPERM": f"{connect}{ruled}",
        "connect: another errno": f"{connect}. The system said: [Errno 13] Permission denied",
        "come back: unsearchable": f"{back}{searched}. The system said: [Errno 13] Permission denied",
        "come back: another errno": f"{back}. The system said: [Errno 5] Input/output error",
        "send: another errno": "refused: steward cannot send its request to the agent. The system said: "
        f"[Errno {errno.ENOBUFS}] {os.strerror(errno.ENOBUFS)}",
        "receive: another errno": "refused: steward cannot receive the agent's answer. The system said: "
        "[Errno 5] Input/output error",
    }
    local.mkdir(exist_ok=True)
    mode = stat.S_IMODE(local.stat().st_mode)
    step, _, cause = case.partition(": ")
    if step in ("connect", "come back", "send", "receive"):
        folder.mkdir(mode=0o700)
    listener = socket.socket(socket.AF_UNIX)
    if step in ("send", "receive"):  # one that queues the connect, never accepts it
        with secret._within(folder):
            listener.bind(secret.SOCKET)
        listener.listen()

    class Faulty(socket.socket):
        def connect(self, address):
            if case == "connect: EPERM":
                raise PermissionError(errno.EPERM, os.strerror(errno.EPERM))
            super().connect(address)

        def sendall(self, data, *flags):
            if step == "send":
                raise OSError(errno.ENOBUFS, os.strerror(errno.ENOBUFS))
            super().sendall(data, *flags)

        def recv(self, size, *flags):
            if step == "receive":
                raise OSError(errno.EIO, os.strerror(errno.EIO))
            return super().recv(size, *flags)

    chmods = {
        "prepare: read-only": errno.EROFS,
        "prepare: another user's": errno.EPERM,
        "prepare: EPERM on the owner's own": errno.EPERM,
        "prepare: another errno": errno.EIO,
    }
    if case in chmods:
        refused_on(monkeypatch, "chmod", folder, chmods[case])
    if case == "prepare: another user's":
        uid = os.geteuid() + 1
        monkeypatch.setattr(os, "geteuid", lambda: uid)
    if case == "chdir: another user's":  # its owner, as root made it
        lstat = os.lstat

        def foreign(path, *args, **flags):
            found = lstat(path, *args, **flags)
            if str(path) != str(folder):
                return found
            return os.stat_result((*found[:4], found.st_uid + 1, *found[5:10]))

        monkeypatch.setattr(os, "lstat", foreign)
    if cause == "a file in its place":
        folder.write_text("")
    if cause == "a file above it":
        local.rename(moved)
        local.write_text("")
    if cause == "a parent without the owner's bits":
        local.chmod(0o500)
    if case == "cwd: unreadable":
        monkeypatch.setenv("STEWARD_PROJECT", str(project))
        cwd.mkdir(mode=0o300)
        monkeypatch.chdir(cwd)
    if step == "come back":  # its bits taken after the open, which needs them too, or a fault
        refused_on(monkeypatch, "fchdir", None, errno.EACCES if cause == "unsearchable" else errno.EIO)
    if case == "chdir: EPERM":
        refused_on(monkeypatch, "chdir", folder, errno.EPERM)
    if case in ("chdir: another user's", "chdir: the folder without the owner's bits"):
        folder.mkdir(mode=0)
    if case == "chdir: a link":  # to a folder of the owner's that steward cannot search
        elsewhere.mkdir(mode=0)
        folder.symlink_to(elsewhere)
    if step == "prepare" and cause.startswith("a link"):  # into one, which 3.14's `is_dir` reads as none
        inner.mkdir(parents=True)
        elsewhere.chmod(0)
        folder.symlink_to(inner)
    if cause == "a link, as Python 3.11 reads it":
        monkeypatch.setattr(Path, "is_dir", is_dir_311)
    if case == "chdir: another errno":
        refused_on(monkeypatch, "chdir", folder, errno.EIO)
    if case == "connect: another errno":
        with secret._within(folder), socket.socket(socket.AF_UNIX) as killed:
            killed.bind(secret.SOCKET)
        sock.chmod(0)
    monkeypatch.setattr(socket, "socket", Faulty)
    try:
        if command == "unlock":
            with terminal(project, tmp_path, "secret", "unlock", prompt=False) as session:
                assert session.done() == (1, "", f"steward secret unlock: {refusals[case]}\n")
        elif command == "run":
            assert (
                cli.main(["secret", "run", "--file", "K=agents/app/api", "--", "true"]),
                capfd.readouterr(),
            ) == (
                1,
                ("", f"steward secret run: {refusals[case]}\n"),
            )
        elif case in refusals:
            assert (cli.main(["secret", "lock"]), capfd.readouterr()) == (
                1,
                ("", f"steward secret lock: {refusals[case]}\n"),
            )
        else:  # an absent folder or socket holds no agent: none to end
            assert (cli.main(["secret", "lock"]), capfd.readouterr()) == (0, ("", ""))
    finally:  # what the row changed, back
        listener.close()
        if cause == "a file above it":
            local.unlink()
            moved.rename(local)
        chmod(local, mode)
        for each in (elsewhere, folder, cwd):  # what a link leads into first; never through `is_dir`, faked
            if os.path.isdir(each) and not each.is_symlink():
                chmod(each, 0o700)


RECEIVED = (
    "refused: not every --file's descriptor reached steward, as its open-file limit (`ulimit -n`) leaves no "
    "room for them; raise that limit or run with fewer descriptors open"
)


@pytest.mark.parametrize(
    "where, refusal",
    [
        (
            "socket.socket.__init__",
            "refused: steward cannot make a socket to reach the agent. The system said: [Errno 24] Too many "
            "open files",
        ),
        (
            "steward.secret._within",
            "refused: steward cannot open the directory it runs in, to come back to it from the agent's "
            "folder. The system said: [Errno 24] Too many open files: '.'",
        ),
        ("socket.recv_fds", RECEIVED),
    ],
    ids=["socket", "cwd", "receive"],
)
def test_at_the_open_file_limit_each_step_to_the_agent_and_back_refuses_as_its_own(
    vault, project, tmp_path, where, refusal
):
    # At the open-file limit, making the socket, opening the working directory to come back to and receiving
    # the agent's descriptors each refuse as their own step, with the system's words (DESIGN §6.5): a refusal
    # imports no module and opens no file to word itself, which the limit would refuse too, since all it
    # needs is loaded before the first step (#417, #425): `socket.recv_fds` imports `array` when called. A
    # fresh `steward`, whose refusals have loaded nothing yet, meets the limit at the step's own call.
    configure(project, "keepassxc")
    run = ["secret", "run", "--file", "T=agents/app/api", "--", "true"]
    with unlocked(project, tmp_path) if where == "socket.recv_fds" else contextlib.nullcontext():
        done = limited("call", where, *run, cwd=project)
    assert (done.returncode, done.stdout, done.stderr) == (1, "", f"steward secret run: {refusal}\n")


def test_design_s_tables_of_the_way_to_the_agent_are_the_ones_the_code_reads():
    # DESIGN §6.5's two tables, of the steps on the way to the agent and of the causes each refuses by, are
    # secret.STEPS and secret.CAUSES, which every refusal on the way reads (`secret._refusal`), so the two
    # cannot drift: a cell of their first columns that differs, or a line more on either side, fails here.
    def rows(header):
        lines = [line.strip() for line in design]
        at = lines.index(header) + 2  # past the header and its rule
        found = []
        while lines[at].startswith("| "):
            found.append(lines[at].removeprefix("| ").removesuffix(" |").split(" | "))
            at += 1
        return found

    def checked(errnos, check):
        named = " or ".join(f"`{each}`" for each in errnos or ()) or "any other errno"
        return check if errnos is None else f"{named}, and {check}" if check else named

    def fixed(fix, said):
        shown = fix if fix == secret.BITS else f"``{fix.format(wait=secret.WAIT)}``" if fix else ""
        return ", then ".join(part for part in (shown, "the system's words" if said else "") if part)

    design = (CHECKOUT / "docs" / "design" / "DESIGN.md").read_text().splitlines()
    words = [
        [name, f"``{said.format(folder='<folder>', socket='<socket>')}``"]
        for name, said in secret.STEPS.items()
    ]
    causes = [
        [
            "every step" if steps == tuple(secret.STEPS) else "; ".join(steps),
            checked(errnos, check),
            fixed(fix, said),
        ]
        for steps, errnos, check, fix, said in secret.CAUSES
    ]
    assert [row[:2] for row in rows("| Step | Its words | What it does |")] == words
    assert [row[:3] for row in rows("| Steps | Checked | Cause and fix | Why they hold | Case |")] == causes


@pytest.mark.parametrize(
    ("argv", "cause"),
    [
        (["run", "--env", "T=agents/app/api", "--", "true"], "a file in its place"),
        (["list", "agents/app"], "a file above it"),
        (["set", "agents/app/api"], "the folder without the owner's bits"),
        (["get", "agents/app/api", "--to-file", "out"], "the folder without the owner's bits"),
        (["show", "agents/app/api", "--reveal"], "a file in its place"),
    ],
    ids=["run", "list", "set", "get", "show"],
)
def test_every_command_that_asks_the_agent_refuses_a_folder_it_cannot_reach_by_its_cause(
    vault, project, argv, cause
):
    # The agent's socket is in `local/secret/`. Where a caller cannot reach that folder, each command that
    # asks the agent refuses by the cause with its fix, as lock and unlock do, before any event and any read,
    # never with the system's error alone: a file in its place or in place of `local/` (ENOTDIR), and the
    # folder's own permission bits (EACCES) in a lock's form, the owner's bits back on `local/`. Each step's
    # every cause is a case of the table row (`test_each_step_to_the_agent_refuses_by_only_the_cause_...`).
    configure(project, "keepassxc")
    local, folder = project / "local", project / "local" / "secret"
    reached = f"refused: steward cannot reach {folder}, the agent's folder"
    refusal = {
        "a file in its place": f"{reached}: it, or a folder above it, is not a directory; move that away, "
        "and steward makes the folder anew",
        "the folder without the owner's bits": f"{reached}; make {local}{RESTORE}. The system said: "
        f"[Errno 13] Permission denied: '{folder}'",
    }
    refusal["a file above it"] = refusal["a file in its place"]
    local.mkdir(exist_ok=True)
    moved = project / "local-moved"
    if cause == "a file in its place":
        folder.write_text("")
    if cause == "a file above it":
        local.rename(moved)
        local.write_text("")
    if cause == "the folder without the owner's bits":
        folder.mkdir(mode=0)
    try:
        if argv[0] == "show":
            status, _, err = revealed(project)
        else:
            done = steward("secret", *argv, cwd=project, stdin=SHAPED)
            status, err = done.returncode, done.stderr
    finally:  # what the row changed, back
        if cause == "a file above it":
            local.unlink()
            moved.rename(local)
        if cause == "the folder without the owner's bits":
            folder.chmod(0o700)
    assert (status, err) == (1, f"steward secret {argv[0]}: {refusal[cause]}\n")
    assert not vault.exists() and not (project / "out").exists()
    assert not any(event["kind"].startswith("secret.") for event in kinds(project))


def test_a_request_that_fails_is_dropped_and_the_agent_serves_the_next(vault, project, tmp_path):
    # One request's failure, such as JSON nested past Python's recursion limit, drops that request alone; a
    # SIGTERM ends the agent through its one exit, which removes its socket.
    configure(project, "keepassxc")
    with unlocked(project, tmp_path) as (_, running):
        client = connected(project)
        client.sendall(b"[" * 1_000_000)  # within `secret.LIMIT`
        client.shutdown(socket.SHUT_WR)
        assert answered(client) == b""
        assert secret._asked(project, READ, None) == {"values": [VALUE], "files": []}
        os.kill(running[0], signal.SIGTERM)
        soon(lambda: not process.alive(*running), "end of the agent at a SIGTERM")
        assert not (project / "local" / "secret" / "agent.sock").exists()


@pytest.mark.parametrize(
    "request_",
    [
        {"reads": [{"entry": f"agents/app/{TOKEN}", "field": "password"}], "lane": None},
        {"list": f"agents/app/{TOKEN}", "lane": None},
        {"write": f"agents/app/{TOKEN}", "value": VALUE, "lane": None},
    ],
    ids=["run", "list", "set"],
)
def test_the_agent_reads_nothing_when_the_log_refuses_the_event(vault, project, request_):
    # The agent writes each request's event before any read or write: a name under the prefix that no event
    # may hold refuses, and nothing is read or written, the export neither.
    configure(project, "keepassxc")
    with pytest.raises(SecretError):
        secret.KeePassXC(config.load(project)).answer(request_, lambda: True, time.monotonic() + secret.WAIT)
    assert not vault.exists()


@pytest.mark.parametrize(
    "request_, lives, calls",
    [
        ({"write": "agents/app/new", "value": VALUE}, 1, ["edit"]),
        ({"write": "agents/app/api", "totp": SEED}, 1, ["export"]),
        ({"write": "agents/app/api", "totp": SEED}, 2, ["export", "import"]),
    ],
    ids=["password, after edit", "TOTP secret, after the export", "TOTP secret, after the import"],
)
def test_a_write_starts_no_call_once_the_session_ended_during_the_last(
    vault, project, tmp_path, request_, lives, calls
):
    # `edit` refuses a missing entry; the session ended while it ran, so `add` never starts. A TOTP secret's
    # write, likewise, starts neither its import nor its merge once the session ended during the call before;
    # with no import, the export, more than a pipe holds, has no reader, and the write still ends.
    configure(project, "keepassxc")
    (tmp_path / "export.xml").write_text(PIPEFUL)
    lived = iter([True] * lives)  # live before the first call (and the import), ended after
    by = time.monotonic() + secret.WAIT
    held = secret.KeePassXC(config.load(project))
    held.password = PASSWORD.encode() + b"\n"
    assert ended(lambda: held.answer({**request_, "lane": None}, lambda: next(lived, False), by)) == {}
    assert [line.split()[1] for line in vault.read_text().splitlines()] == calls


@pytest.mark.parametrize(
    "importing, wait, refused",
    [
        ("exit 1", secret.WAIT, "could not write it (exit 1)"),
        ("sleep 60", 2, "gave no answer in time; it may be locked or waiting on a prompt"),
    ],
    ids=["the import refuses at once", "the import is killed at its deadline"],
)
def test_a_totp_write_whose_import_reads_nothing_refuses_and_ends(
    vault, project, tmp_path, importing, wait, refused
):
    # An import that ends without reading the export, more than a pipe holds, at once or killed at the
    # deadline, leaves the pipe's writer no reader: the write still ends, refusing, merges nothing and
    # removes the imported vault's folder. The agent answers one request at a time, so a write that hung
    # there would leave every lane unanswered.
    configure(project, "keepassxc")
    (tmp_path / "export.xml").write_text(PIPEFUL)
    (tmp_path / "importing").write_text(importing)
    held = secret.KeePassXC(config.load(project))
    held.password = PASSWORD.encode() + b"\n"
    request_ = {"write": "agents/app/api", "totp": SEED, "lane": None}
    error = ended(lambda: held.answer(request_, lambda: True, time.monotonic() + wait))
    assert isinstance(error, Refusal)
    assert str(error) == f"refused: keepassxc-cli {refused}. The entry: agents/app/api"
    assert [line.split()[1] for line in vault.read_text().splitlines()] == ["export", "import"]
    assert not list((project / "local" / "secret").iterdir())


@pytest.mark.parametrize(
    "request_, answer",
    [
        (READ, {"values": [], "files": []}),
        ({"list": "agents/app", "lane": None}, {"names": []}),
        ({"write": "agents/app/api", "value": VALUE, "lane": None}, {}),
    ],
    ids=["run", "list", "set"],
)
def test_the_agent_reads_nothing_once_its_session_or_idle_hour_ended(vault, project, request_, answer):
    # Once `live()` fails, as after the session's end or the idle hour, no keepassxc-cli call starts for a
    # request, the list's export and a write neither.
    configure(project, "keepassxc")
    assert (
        secret.KeePassXC(config.load(project)).answer(request_, lambda: False, time.monotonic() + secret.WAIT)
        == answer
    )
    assert not vault.exists()


@pytest.mark.parametrize(
    "argv",
    [["run", "--env", "TOKEN=agents/app/api", "--", "cmd"], ["list", "agents/app"]],
    ids=["run", "list"],
)
def test_a_keepassxc_read_with_no_agent_refuses_before_any_prompt(vault, project, tmp_path, capfd, argv):
    # A lane chooses the PATH, the python and the LD_PRELOAD of every steward it starts, so a password prompt
    # there could be its own: with no agent, a keepassxc read refuses in fixed words that name unlock, before
    # any prompt (the vault fixture's raises), any event and any tool.
    configure(project, "keepassxc")
    # A command that cannot be exec'd, so no mutant can replace pytest
    assert cli.main(["secret", *[str(tmp_path / "cmd") if arg == "cmd" else arg for arg in argv]]) == 1
    assert capfd.readouterr() == ("", f"steward secret {argv[0]}: {LOCKED}\n")
    assert not vault.exists()
    assert not [event for event in kinds(project) if event["kind"].startswith("secret.")]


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
        "key file: absent",
        "key file: unreadable",
        "key file: empty",
    ],
)
def test_unlock_refuses_every_check_but_the_password_s_before_its_prompt(vault, project, tmp_path, check):
    # Every check of unlock's that needs no password comes before its prompt (#423), so the owner never types
    # it for a refusal: after its markers, terminal and session (the rows above), its folder
    # (`test_each_step_..._shows[unlock-...]`) and its lock (`test_one_agent_holds_...`), the working
    # directory it opens to come back to and the chdir into the folder, each refusing as its step of DESIGN
    # §6.5's table; then anything but a socket at the socket's name, a link by `lstat` and never through it;
    # and the vault and its key file, each by its cause, where only keepassxc-cli's exit 1 after the prompt
    # showed them, whatever the password: absent, unopenable or no regular file (a FIFO, opened without
    # blocking), a vault without KDBX's 8-byte signature (an empty one, a KeePass 1 database's, which differs
    # in its fifth byte, and a file of the first 4 alone) and an empty key file. No prompt shows
    # (OWNER's raises) and no keepassxc-cli runs. A chdir a sandbox's rule refuses is faked (EPERM); the rest
    # is real.
    configure(project, "keepassxc")
    folder, cwd = project / "local" / "secret", project / "dark"
    kdbx, key = project / "vault" / "agents.kdbx", project / "local" / "keys" / "agents.keyx"
    sock = folder / secret.SOCKET
    keys = "copy this machine's key file there, mode 600"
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
        "socket: a link": f"{sock} is a link, so steward does not use it: {events.REMEDY}. It leads to: "
        "elsewhere",
        "vault: absent": f"refused: there is no vault at {kdbx}; put the vault there, then unlock again",
        "vault: a FIFO": f"refused: steward cannot open the vault at {kdbx}. The system said: [Errno 22] not "
        f"a regular file: '{kdbx}'",
        **dict.fromkeys(
            headers, f"refused: the vault at {kdbx} is not a KeePass database; put the vault there"
        ),
        "key file: absent": f"refused: there is no key file at {key}; {keys}, then unlock again",
        "key file: unreadable": f"refused: steward cannot open the key file at {key}. The system said: "
        f"[Errno 13] Permission denied: '{key}'",
        "key file: empty": f"refused: the key file at {key} is empty; {keys}",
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
    elif check.endswith("absent"):
        (kdbx if check.startswith("vault") else key).unlink()
    elif check == "vault: a FIFO":
        kdbx.unlink()
        os.mkfifo(kdbx)
    elif check == "key file: unreadable":
        key.chmod(0)
    elif check in headers:
        kdbx.write_bytes(headers[check])
    else:  # an empty key file
        key.write_bytes(b"")
    try:
        with terminal(project, tmp_path, "secret", "unlock", prompt=False, **settings) as session:
            assert session.done() == (1, "", f"steward secret unlock: {refusals[check]}\n")
    finally:
        if cwd.exists():
            cwd.chmod(0o700)
        if check == "key file: unreadable":
            key.chmod(0o600)
    assert not vault.exists()


# The OS keyring's tools, each a fake in the row's `system/`, which a row makes the system's default path, so
# steward never finds the host's own: `secret-tool` and `gdbus` for Secret Service, `security` for the
# macOS Keychain. Each logs its argv in `keyring-argv` and its environment in `keyring-env`; what it keeps is
# in `keyring/`: `stored`, the secret, never its bytes: as printf's octal escapes, or as its hex for the
# Keychain; `locked` and `unreachable`, a keyring locked or not answering; `reader`, the owner of the environ
# of the process a lookup gives the password to, on Linux: 0 for one that is not dumpable.
SECRET_TOOL = r"""echo "secret-tool $*" >> "@log"; env > "@env"; K="@keyring"
case "$1" in
store) od -An -vto1 | xargs printf '\\%s' > "$K/stored";;
lookup) stat -c %u "/proc/$PPID/environ" >> "$K/reader"
    [ -f "$K/stored" ] && [ ! -f "$K/locked" ] || exit 1; printf "$(cat "$K/stored")";;
clear) [ -f "$K/stored" ] && [ ! -f "$K/locked" ] || exit 1; rm "$K/stored";;
*) exit 2;;
esac"""
GDBUS = r"""echo "gdbus $*" >> "@log"; env > "@env"; K="@keyring"
[ -f "$K/unreachable" ] && { echo "Error: the name org.freedesktop.secrets has no owner" >&2; exit 1; }
p="@ao []"; [ -f "$K/stored" ] && p="[objectpath '/org/freedesktop/secrets/collection/login/1']"
if [ -f "$K/locked" ]; then echo "(@ao [], $p)"; else echo "($p, @ao [])"; fi"""
SECURITY = r"""echo "security $*" >> "@log"; env > "@env"; K="@keyring"
[ -f "$K/unreachable" ] && exit 1
case "$1" in
-i) IFS= read -r line; case "$line" in
    "add-generic-password -U -s steward -a \"@vault\" -w "*) printf %s "${line##* -w }" > "$K/stored";;
    esac;;
find-generic-password) [ -f "$K/locked" ] && exit 36; [ -f "$K/stored" ] || exit 44
    case "$*" in *" -w") cat "$K/stored"; echo;; *) echo 'keychain: "login.keychain-db"';; esac;;
delete-generic-password) [ -f "$K/locked" ] && exit 36; [ -f "$K/stored" ] || exit 44; rm "$K/stored";;
*) exit 2;;
esac"""


def os_keyring(project, tmp_path, *state, password=PASSWORD):
    """The OS keyring's fake tools in the row's `system/`, `state` (`stored`, `locked`, `unreachable`) set in
    `keyring/`: the folder a row makes the system's default path. `stored` holds `password` as this system's
    fake keeps it."""
    system, kept = tmp_path / "system", tmp_path / "keyring"
    system.mkdir(exist_ok=True)
    kept.mkdir(exist_ok=True)
    names = {"@log": tmp_path / "keyring-argv", "@env": tmp_path / "keyring-env", "@keyring": kept}
    names["@vault"] = project / "vault" / "agents.kdbx"
    for tool, body in (("secret-tool", SECRET_TOOL), ("gdbus", GDBUS), ("security", SECURITY)):
        for name, value in names.items():
            body = body.replace(name, str(value))
        write_script(system / tool, body)
    for name in state:
        mac, held = sys.platform == "darwin", password.encode()
        text = held.hex() if mac else "".join(f"\\{byte:03o}" for byte in held)
        text = text if name == "stored" else ""
        (kept / name).write_text(text)
    return system


def on_path(monkeypatch, system):
    """`system` as the system's default path (`confstr(_CS_PATH)`) in this process."""
    confstr = os.confstr
    monkeypatch.setattr(os, "confstr", lambda name: str(system) if name == "CS_PATH" else confstr(name))


LOOKS = "security" if sys.platform == "darwin" else "gdbus"  # the tool that looks into the OS keyring


def looked(project):
    """What LOOKS is given for the look, which reads no secret."""
    vault = project / "vault" / "agents.kdbx"
    if LOOKS == "security":
        return f"security find-generic-password -s steward -a {vault}\n"
    return (
        "gdbus call --session --dest org.freedesktop.secrets --object-path /org/freedesktop/secrets --method "
        f"org.freedesktop.Secret.Service.SearchItems {{'service': 'steward', 'vault': '{vault}'}}\n"
    )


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
        assert secret._asked(project, READ, None) == {"values": [VALUE], "files": []}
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


def test_a_password_the_os_keyring_holds_that_no_longer_opens_the_vault_names_remember_and_forget(
    vault, project, tmp_path, monkeypatch
):
    # The owner changed the vault's password on another machine and the vault synced: the agent the keyring
    # starts checks the old one, keepassxc-cli refuses it, and the command refuses naming the keyring's
    # remedies; no agent stays.
    configure(project, "keepassxc")
    system = os_keyring(project, tmp_path, "stored", password="old-" + PASSWORD)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    argv = ["secret", "run", "--env", "T=agents/app/api", "--", "true"]
    with terminal(project, tmp_path, *argv, tty=False, prompt=False, system=str(system)) as session:
        assert session.done() == (
            1,
            "",
            "steward secret run: refused: the vault is locked, and the password the OS keyring holds does "
            "not open it, as when it was changed on another machine (keepassxc-cli exit 1); the owner "
            "unlocks it with `steward secret unlock` at their own terminal, or keeps the new one there with "
            "`steward secret remember` at that terminal, or removes the old one with `steward secret "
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
        assert locks.held(folder / secret.LOCK, top=folder.parent, cause="")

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
        "wrong password": f"refused: keepassxc-cli could not read it (exit 1). The vault: {vault_path}",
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


def created(project):
    """The vault and the key file `secret create` makes, both removed: the vault fixture puts fakes there."""
    made = project / "vault" / "agents.kdbx", project / "local" / "keys" / "agents.keyx"
    for path in made:
        path.unlink()
    return made


def left(kdbx, key):
    """The names in the vault's folder and in the key file's: what `secret create` left there."""
    return sorted(os.listdir(kdbx.parent)), sorted(os.listdir(key.parent))


DEAD = (  # what `secret.unmade` says of the vault's folder, a link to nothing
    "{} is a link to nothing, so steward cannot tell whether the project has a vault; restore what it "
    "links to"
)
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
    assert left(kdbx, key) == (["agents.kdbx"], ["agents.keyx"]) and kdbx.read_bytes() == secret.KDBX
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
    assert left(kdbx, key) == (["agents.kdbx"], ["agents.keyx"]) and kdbx.read_bytes() == secret.KDBX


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
        mac.setattr(secret, "_hardened", lambda: None)  # this process's core limit and ptrace stay
        mac.setattr(getpass, "getpass", lambda prompt: PASSWORD)
        mac.setattr(os, "isatty", lambda fd: True)
        assert cli.main(["secret", "remember"]) == 0
        assert capfd.readouterr() == (REMEMBERED, "")
        found, vault_path = secret.keyring(config.load(project)), project / "vault" / "agents.kdbx"
        assert isinstance(found, secret.Keychain)
        assert (found.look(), found.read()) == ("stored", PASSWORD.encode())
        (tmp_path / "keyring" / "locked").touch()
        assert found.look() == "locked"
        with pytest.raises(secret.NoAgent) as locked:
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
        assert secret._login({}) is None  # another's, as at macOS's login window
        console[0] = os.getuid()
        present = secret._login({})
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
        assert line() == ("OK", f"off: {secret.NO_LOGIN}")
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
    assert line() == ("WARN", f"off: {secret.UNMADE}")
    vault_path.symlink_to(tmp_path / "nothing")  # a link to nothing is never read as no vault: the file's
    assert secret.UNMADE not in line()[1]
    vault_path.unlink()
    vault_path.parent.rmdir()
    vault_path.parent.symlink_to(tmp_path / "nothing")  # and the folder's
    assert line() == ("WARN", f"off: {DEAD.format(vault_path.parent)}")
    assert "secret-tool" not in (tmp_path / "keyring-argv").read_text()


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


@pytest.mark.parametrize("backend", ["secret-service", "keepassxc"])
def test_a_lane_s_reads_are_logged_as_the_lane_and_make_no_host_id(vault, project, tmp_path, backend):
    # The actor decides whether a write may make the host id (#400): steward logs a Secret Service read as
    # its caller, and the agent each keepassxc read and list as the lane its caller names.
    configure(project, backend)
    lanes.write_record(project, "lane_a", {"backend": "plain", "kind": "author"})
    commands = [["run", "--env", "T=agents/app/api", "--", "true"]]  # Secret Service has no list
    commands += [["list", "agents/app/"]] if backend == "keepassxc" else []
    host_id = project / "local" / "host-id"
    with unlocked(project, tmp_path) if backend == "keepassxc" else contextlib.nullcontext():
        host_id.unlink()  # after `unlock`, which runs as root
        old_host_id()
        for argv in commands:
            done = steward("secret", *argv, cwd=project, env={"STEWARD_LANE": "lane_a"})
            assert done.returncode == 0, done.stderr
        assert not host_id.exists()
    logged = [event["actor"] for event in kinds(project) if event["kind"] in ("secret.read", "secret.list")]
    assert logged == ["lane:lane_a"] * len(commands)


def test_only_the_owner_s_uid_reaches_the_agent(vault, project, tmp_path):
    # Its socket is mode 600 in a mode-700 folder under local/, one made before as well; no process of the
    # owner's uid reads its memory or environment (not dumpable); and a peer of another uid than the agent
    # takes for the owner's gets no answer.
    configure(project, "keepassxc")
    folder = project / "local" / "secret"
    folder.mkdir(mode=0o755, parents=True)
    with unlocked(project, tmp_path) as (_, (pid, _)):
        assert stat.S_IMODE(folder.stat().st_mode) == 0o700
        held = (folder / "agent.sock").stat()
        assert stat.S_ISSOCK(held.st_mode) and stat.S_IMODE(held.st_mode) == 0o600
        for name in ("environ", "mem") if Path("/proc").is_dir() else ():
            with pytest.raises(PermissionError):
                (Path("/proc") / str(pid) / name).read_bytes()
    with unlocked(project, tmp_path, uid=os.getuid() + 1):
        done = steward("secret", "run", "--env", "T=agents/app/api", "--", "true", cwd=project)
    assert (done.returncode, done.stderr) == (1, "steward secret run: refused: the agent gave no answer\n")
    assert vault.read_text() == 2 * keepassxc(project, "ls", "")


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


@pytest.mark.parametrize(
    "macos",
    [False, True],
    ids=["Linux", "macOS, faked: no O_TMPFILE, and an open of the path shares the offset"],
)
def test_a_file_binding_is_a_file_of_its_own_that_no_name_reaches(vault, project, monkeypatch, capfd, macos):
    # Each `--file` value is in a file of mode 600 the command inherits on a descriptor above 0-2, read from
    # its start, beside an `--env` value of another entry, each name with its own entry's value. The file is
    # in local/secret/, outside every root a Codex lane may write (test_lanes pins those), and no name reaches
    # it while the command runs, so nothing is left once it ends. On Linux the command reads it at the path in
    # its NAME as often as it likes, as each open there opens the file anew. Without O_TMPFILE, as on macOS,
    # mkstemp names it until the unlink that follows; and an open of /dev/fd/<n> there is a dup that shares
    # the descriptor's offset, so the value reads once, as DESIGN states. A leftover of a dead run and a
    # folder named for the run's PID stay as they were, and stop nothing. The exec is faked, so it runs
    # in-process.
    if not macos and not hasattr(os, "O_TMPFILE"):
        pytest.skip("this system has no O_TMPFILE")
    folder = project / "local" / "secret"
    (folder / str(os.getpid())).mkdir(mode=0o700, parents=True)
    (folder / str(os.getpid()) / "0").write_text("a dead run's")
    (folder / "tmpdeadrun").write_text("a dead run's")
    left = sorted(path.relative_to(folder) for path in folder.rglob("*"))
    monkeypatch.setattr(tempfile, "_O_TMPFILE_WORKS", not macos)
    seen = {}

    def execed(file, argv, env):
        descriptor = int(env["K"].removeprefix("/dev/fd/"))

        def opened():  # what an open of the path reads there
            with open(os.dup(descriptor), "rb") if macos else open(env["K"], "rb") as file:
                return file.read()

        seen["fd"], seen["inherited"] = descriptor, os.get_inheritable(descriptor)
        seen["read"] = os.read(descriptor, 1 << 16) + opened() + opened()
        seen["T"], seen["mode"] = env["T"], stat.S_IMODE(os.stat(env["K"]).st_mode)
        if sys.platform == "linux":  # macOS names the file of no descriptor there
            seen["where"] = os.readlink(f"/proc/self/fd/{descriptor}")
        seen["named"] = sorted(path.relative_to(folder) for path in folder.rglob("*"))
        os.close(descriptor)
        raise FileNotFoundError(errno.ENOENT, "faked")

    monkeypatch.setattr(os, "execvpe", execed)
    bindings = ["--env", "T=agents/app/api", "--file", "K=agents/app/db/main"]
    assert cli.main(["secret", "run", *bindings, "--", "cmd"]) == 1
    assert capfd.readouterr() == (
        "",
        "steward secret run: refused: the command could not be exec'd (ENOENT). The command: cmd\n",
    )
    assert seen.pop("fd") > 2 and seen.pop("inherited")
    if sys.platform == "linux":
        where = Path(seen.pop("where"))
        assert where.parent == folder.resolve() and where.name.endswith(" (deleted)")
        assert where.name.startswith("tmp" if macos else "#")  # which of the two made it
    read = OTHER.encode() * (1 if macos else 3)
    assert seen == {"read": read, "T": VALUE, "mode": 0o600, "named": left}
    assert sorted(path.relative_to(folder) for path in folder.rglob("*")) == left
    assert (folder / "tmpdeadrun").read_text() == "a dead run's"
    assert VALUE.encode() not in logged(project) and OTHER.encode() not in logged(project)


SANDBOXED = (
    LANDLOCK
    + """
landlocked(filter(None, sys.argv[1].split(os.pathsep)))
os.execv(sys.argv[2], sys.argv[2:])
"""
)


def sandboxed(*writable):
    """`steward` in that sandbox, which lets it write beneath the folders `writable` and /dev/null alone."""
    folders = os.pathsep.join(str(folder) for folder in writable)
    return [sys.executable, "-c", SANDBOXED, folders, sys.executable, str(CHECKOUT / "bin" / "steward")]


def test_a_caller_that_may_write_nowhere_gets_its_file_from_the_agent(vault, project, tmp_path):
    # A lane's sandbox may not write local/secret/, as a Codex lane's may not: the agent makes each `--file`'s
    # file there and sends it over the socket, and the caller execs the command with it without writing the
    # folder. The command reads the value, beside an `--env` value of another entry, each its own; nothing
    # but the agent's socket and lock stays in the folder.
    needs("Landlock")
    configure(project, "keepassxc")
    folder = project / "local" / "secret"
    script = f'(: > "{folder / "probe"}") 2>&- || printf "unwritable "; printf "%s " "$T"; cat "$K"'
    run = ["secret", "run", "--env", "T=agents/app/api", "--file", "K=agents/app/db/main", "--", "sh", "-c"]
    with unlocked(project, tmp_path):
        done = subprocess.run(
            [*sandboxed(), *run, script], cwd=project, capture_output=True, text=True, timeout=TIMEOUT
        )
        assert sorted(os.listdir(folder)) == ["agent.lock", "agent.sock"]
    assert (done.returncode, done.stdout, done.stderr) == (0, f"unwritable {VALUE} {OTHER}", "")
    [read] = [event for event in kinds(project) if event["kind"] == "secret.read"]
    assert read["data"] == {
        "reads": [{"entry": e, "field": "password"} for e in ("agents/app/api", "agents/app/db/main")]
    }


@pytest.mark.parametrize("linked", [False, True], ids=["a folder", "a link to a folder"])
def test_a_lane_s_own_run_makes_its_file_in_its_temp_dir(vault, project, tmp_path, linked):
    # With no agent between, as on Secret Service, a lane's run makes its `--file`'s file in the lane's own
    # temp dir, as $TMPDIR names it, never in local/secret/, which a Codex lane's sandbox may not write and
    # which holds an owner-side run's files: under a sandbox that lets it write only that dir and what a Codex
    # lane may (state/, local/cache/), the command reads each value, its own. No name is made in the dir at
    # any point, so no end of the run can leave one, even where $TMPDIR is a link (inotify sees each name).
    needs("inotify")
    lanes.write_record(project, "lane_a", {"backend": "plain", "kind": "author"})
    temp, cache = tmp_path / "lane-tmp", project / "local" / "cache"
    temp.mkdir()
    cache.mkdir(exist_ok=True)
    named = tmp_path / "linked-tmp" if linked else temp
    if linked:
        named.symlink_to(temp)
    libc = ctypes.CDLL(None, use_errno=True)
    watch = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
    assert (
        watch >= 0 and libc.inotify_add_watch(watch, os.fsencode(temp), 0x100 | 0x80) >= 0
    )  # CREATE, MOVED_TO
    run = ["secret", "run", "--env", "T=agents/app/api", "--file", "K=agents/app/db/main", "--", "sh", "-c"]
    try:
        done = subprocess.run(
            [*sandboxed(temp, project / "state", cache), *run, 'printf "%s " "$T"; cat "$K"'],
            cwd=project,
            env={**os.environ, "STEWARD_LANE": "lane_a", "TMPDIR": str(named)},
            capture_output=True,
            text=True,
            timeout=TIMEOUT,
        )
        made = select.select([watch], [], [], 0)[0]
    finally:
        os.close(watch)
    assert (done.returncode, done.stdout, done.stderr) == (0, f"{VALUE} {OTHER}", "")
    assert not made, "a name was made in the temp dir"
    assert not list(temp.iterdir())
    [read] = [event for event in kinds(project) if event["kind"] == "secret.read"]
    assert read["actor"] == "lane:lane_a"


@pytest.mark.parametrize(
    "count, cap, settings, refusal",
    [
        (secret.FILES, secret.FILES, {}, "the command could not be exec'd (ENOENT). The command: cmd"),
        (2, secret.FILES, {"full": True}, "the command could not be exec'd (ENOENT). The command: cmd"),
        (secret.FILES + 1, secret.FILES, {}, f"a run takes {secret.FILES} --file bindings at most"),
        (254, 254, {}, "the agent could not send the files (EINVAL)"),
        (2, secret.FILES, {"unsent": errno.EMSGSIZE}, "the agent could not send the files (EMSGSIZE)"),
    ],
    ids=[
        "the stated maximum",
        "the agent at its open-file limit",
        "one more",
        "more than one message carries, the maximum raised",
        "a send macOS refuses, faked",
    ],
)
def test_a_run_takes_its_stated_maximum_of_file_bindings_and_the_agent_says_why_it_cannot_send(
    vault, project, tmp_path, monkeypatch, capfd, count, cap, settings, refusal
):
    # The agent sends every `--file`'s descriptor with its answer, which carries no more than the system's
    # limit for one message (Linux's SCM_MAX_FD, 253). A run takes a stated maximum, well below it: one more
    # is refused before any event and any read. An answer the agent cannot send, as one past that limit or
    # one macOS refuses (EMSGSIZE where it exceeds the socket's buffer, faked), is refused by the system's
    # reason, never left as no answer. An agent at its open-file limit when it sends still sends them: the
    # send imports nothing then (`socket.send_fds` imports `array` when called, #425). The exec is faked, so
    # it runs in-process.
    configure(project, "keepassxc")
    if cap > secret.FILES:
        needs("SCM_MAX_FD")
    monkeypatch.setattr(secret, "FILES", cap)
    seen = []

    def execed(file, argv, env):
        for n in range(count):
            seen.append(Path(env[f"K{n}"]).read_text())
            os.close(int(env[f"K{n}"].removeprefix("/dev/fd/")))
        raise FileNotFoundError(errno.ENOENT, "faked")

    monkeypatch.setattr(os, "execvpe", execed)
    bindings = [part for n in range(count) for part in ("--file", f"K{n}=agents/app/api")]
    with unlocked(project, tmp_path, **settings):
        assert cli.main(["secret", "run", *bindings, "--", "cmd"]) == 1
    assert capfd.readouterr() == ("", f"steward secret run: refused: {refusal}\n")
    assert seen == ([VALUE] * count if refusal.startswith("the command") else [])
    assert len([event for event in kinds(project) if event["kind"] == "secret.read"]) == (count <= cap)
    assert (vault.read_text() == keepassxc(project, "ls", "")) == (count > cap)  # the unlock's check alone


@pytest.mark.parametrize("cut", ["Linux", "macOS, faked: EMFILE", "macOS, faked: EMSGSIZE", "room, faked"])
def test_descriptors_cut_short_name_the_open_file_limit_only_when_it_is_met(
    vault, project, tmp_path, monkeypatch, capfd, cut
):
    # The system hands over the agent's descriptors only while the caller has room for them: at its open-file
    # limit some never arrive, which the caller is told by that reason, never to lock and unlock again, and
    # each one that came is closed. Linux hands over those that fit and sets MSG_CTRUNC; macOS closes them all
    # and fails the receive, with EMFILE on 27.2.1 or EMSGSIZE (XNU's unp_externalize), faked here. Every
    # descriptor below `top` is taken, and the limit leaves room above it for the socket and one file of the
    # two. The limit is named only when steward then meets it: descriptors cut short with room for them all,
    # as a security module that refuses them gives (MSG_CTRUNC faked, the limit left as it is), are refused
    # as the receive and its flag, with no cause and no fix. The exec is never reached, so it runs in-process.
    configure(project, "keepassxc")
    received = socket.recv_fds

    def refused(*args):
        chunk, given, flags, address = received(*args)
        for fd in given:
            os.close(fd)
        if cut.startswith("macOS"):
            number = getattr(errno, cut.rpartition(" ")[2])
            raise OSError(number, os.strerror(number))
        return chunk, [], flags | socket.MSG_CTRUNC, address

    if cut != "Linux":
        monkeypatch.setattr(socket, "recv_fds", refused)
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    with unlocked(project, tmp_path):
        top, held = max(map(int, os.listdir("/dev/fd"))) + 1, []
        if cut != "room, faked":
            while (fd := os.open(os.devnull, os.O_RDONLY)) < top:
                held.append(fd)
            os.close(fd)
            resource.setrlimit(resource.RLIMIT_NOFILE, (top + 2, hard))
        try:
            ran = cli.main(
                ["secret", "run", "--file", "K=agents/app/api", "--file", "J=agents/app/api", "--", "x"]
            )
            still = []
            for fd in (top, top + 1):
                with contextlib.suppress(OSError):
                    os.fstat(fd)
                    still.append(fd)
        finally:
            resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
            for fd in held:
                os.close(fd)
    refusal = (
        "refused: not every --file's descriptor reached steward with the agent's answer (MSG_CTRUNC), though "
        "its open-file limit leaves room for them"
        if cut == "room, faked"
        else RECEIVED
    )
    assert (ran, still) == (1, [])
    assert capfd.readouterr() == ("", f"steward secret run: {refusal}\n")


UNHELD = (
    "the agent's answer did not hold, for each --file, a file that no name on disk reaches; one unlocked "
    "before #377 sends none, so lock and unlock again"
)


@pytest.mark.parametrize(
    "sent, refusal",
    [
        ("a removed directory", UNHELD),
        ("a named file", UNHELD),
        ("none", UNHELD),
        ("one of two", UNHELD),
        ("cut off", "the agent's answer ended before it was whole"),
        ("closed unread", "the agent gave no answer"),
        ("silent", "the agent gave no whole answer in time"),
    ],
    ids=["a removed directory", "a named file", "none", "one of two", "cut off", "closed unread", "silent"],
)
def test_the_caller_refuses_by_its_cause_an_answer_but_a_whole_one_with_files_no_name_reaches(
    vault, project, tmp_path, monkeypatch, capfd, sent, refusal
):
    # The command gets only, for each `--file`, a regular file that no name on disk reaches: never another
    # kind of file, as a removed directory, which no name reaches either; nor a file another process could
    # open by its name; and an agent unlocked before #377, which answers with the value and no file, is
    # refused too, as is an answer whose control message holds fewer descriptors than the run has `--file`s.
    # An agent that ends after its answer's first bytes and descriptor, one that closes with the request
    # unread (as for another uid: the receive fails with ECONNRESET), and one that never answers each refuse
    # by that cause, never as the parser's text, the open-file limit or Python's `timed out`.
    named, removed = tmp_path / "named", tmp_path / "removed"
    named.write_text(VALUE)
    removed.mkdir()
    configure(project, "keepassxc")
    if sent == "silent":
        monkeypatch.setattr(secret, "WAIT", 0.5)
    gone = threading.Event()  # set once the caller refused
    with socket.socket(socket.AF_UNIX) as listener, ThreadPoolExecutor() as pool:
        with secret._within(secret._folder(project)):
            listener.bind(secret.SOCKET)
        listener.listen()
        listener.settimeout(TIMEOUT)

        def agent():
            directory = os.open(removed, os.O_RDONLY | os.O_DIRECTORY)
            removed.rmdir()
            with (
                listener.accept()[0] as connection,
                open(named, "rb") as file,
                tempfile.TemporaryFile() as unnamed,
            ):
                if sent == "closed unread":
                    connection.recv(1, socket.MSG_PEEK)  # once it came, so the close leaves it unread
                else:
                    secret._received(connection, time.monotonic() + TIMEOUT)
                if sent == "silent":
                    gone.wait(TIMEOUT)
                elif sent == "cut off":
                    socket.send_fds(connection, [b'{"values": '], [unnamed.fileno()])
                elif sent != "closed unread":
                    fds = {
                        "a removed directory": [directory],
                        "a named file": [file.fileno()],
                        "none": [],
                        "one of two": [unnamed.fileno()],
                    }[sent]
                    said = json.dumps({"values": [VALUE] if sent == "none" else []}).encode()
                    connection.sendall(said[socket.send_fds(connection, [said], fds) if fds else 0 :])
            os.close(directory)

        served = pool.submit(agent)
        # A command that cannot be exec'd, so no mutant can replace pytest
        bindings = ["--file", "K=agents/app/api"] * (2 if sent == "one of two" else 1)
        assert cli.main(["secret", "run", *bindings, "--", str(tmp_path / "cmd")]) == 1
        gone.set()
        served.result()
    assert capfd.readouterr() == ("", f"steward secret run: refused: {refusal}\n")


@pytest.mark.parametrize("during", ["the read", "the command"])
@pytest.mark.parametrize("number", [signal.SIGTERM, signal.SIGKILL], ids=["TERM", "KILL"])
def test_no_end_of_a_run_leaves_its_file(vault, project, tmp_path, during, number):
    # The command reads the value from the descriptor it inherits and at its path. A SIGTERM or a SIGKILL of
    # steward during the read, when its file is made, or of the command steward became, leaves no file in
    # local/secret/, and no value anywhere but the command.
    pid, ready, got = tmp_path / "pid", tmp_path / "ready", tmp_path / "got"
    if during == "the read":
        write_script(
            tmp_path / "trusted" / "secret-tool", f'echo $$ > "{pid}"; touch "{ready}"; exec sleep 60'
        )
    script = f'cat <&"${{K#/dev/fd/}}" > "{got}"; cat "$K" >> "{got}"; touch "{ready}"; '
    script += "while :; do sleep 0.05; done"
    command = [str(CHECKOUT / "bin" / "steward"), "secret", "run", "--file", "K=agents/app/api", "--"]
    pipes = {"stdin": subprocess.DEVNULL, "stdout": subprocess.PIPE, "stderr": subprocess.PIPE}
    with subprocess.Popen([*command, "sh", "-c", script], cwd=project, env=os.environ, **pipes) as child:
        soon(lambda: ready.exists() or child.poll() is not None, "the run's read, command or refusal")
        assert ready.exists(), "the run did not reach its read or its command"
        child.send_signal(number)
        out, err = child.communicate(timeout=TIMEOUT)
    if during == "the read":
        with contextlib.suppress(ProcessLookupError):  # the lookup SIGKILLed steward leaves
            os.kill(int(pid.read_text()), signal.SIGKILL)
    else:
        # macOS's open of the path shares the descriptor's offset, so there the value reads once
        assert got.read_bytes() == (1 if sys.platform == "darwin" else 2) * VALUE.encode()
    assert child.returncode == -number
    assert not list((project / "local" / "secret").iterdir())
    assert VALUE.encode() not in out + err + logged(project)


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
            ["run", "--env", "A=agents/app/api", "--file", "B=personal/bank"],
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
            ["run", "--env", "A=agents/app/api", "--env", f"B=agents/app/{TOKEN}"],
            "agents/app/",
            "refused: the content holds a secret-shaped string (GitHub token)",
        ),
        (
            ["get", "personal/bank", "--to-file", "out"],
            "agents/app/",
            "refused: the entry is outside secrets.agent_prefix. The entry: personal/bank. "
            "secrets.agent_prefix: agents/app/",
        ),
        (
            ["set", "personal/bank"],
            "agents/app/",
            "refused: the entry is outside secrets.agent_prefix. The entry: personal/bank. "
            "secrets.agent_prefix: agents/app/",
        ),
    ],
    ids=[
        "run",
        "run --file",
        "run with none set",
        "a prefix outside agents/",
        "run whose event the log refuses",
        "get",
        "set",
    ],
)
def test_a_name_outside_the_agent_prefix_is_refused_before_any_read(
    vault, project, tmp_path, argv, prefix, refusal
):
    configure(project, "secret-service", prefix)
    said = f"steward secret {argv[0]}: {refusal.format(toml=project / 'project.toml')}\n"
    command = [*argv, "--", "sh", "-c", f'touch "{tmp_path / "ran"}"'] if argv[0] == "run" else argv
    done = steward("secret", *command, cwd=project, stdin=SHAPED)
    assert (done.returncode, done.stdout, done.stderr) == (1, "", said)
    assert not vault.exists() and not (tmp_path / "ran").exists() and not (project / "out").exists()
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


def test_a_lookup_that_never_answers_is_stopped_and_refused(vault, project, tmp_path, monkeypatch, capfd):
    # A lookup that matches a locked item waits on the provider's prompt: this one, after part of a value,
    # waits with a member of its group that outlives `soon`'s window. At WAIT seconds the whole group is
    # ended, and the run refuses naming the tool and the entry, before any exec, with nothing the tool
    # printed in any output or the log.
    monkeypatch.setattr(secret, "WAIT", 2)
    pids = tmp_path / "pids"
    write_script(
        tmp_path / "trusted" / "secret-tool",
        f'sleep {3 * TIMEOUT} & echo "$$ $!" > "{pids}"; printf %s "{VALUE}"; wait',
    )
    # A command that cannot be exec'd, so no mutant can replace pytest
    assert cli.main(["secret", "run", "--env", "T=agents/app/api", "--", str(tmp_path / "cmd")]) == 1
    assert capfd.readouterr() == (
        "",
        "steward secret run: refused: secret-tool gave no answer in time; it may be locked "
        "or waiting on a prompt. The entry: agents/app/api\n",
    )
    soon(
        lambda: all(process.start_time(int(pid)) is None for pid in pids.read_text().split()),
        "end of the lookup's group",
    )
    assert VALUE.encode() not in logged(project)


def test_a_keepassxc_read_that_never_answers_reaches_the_caller_as_the_agent_s_refusal(
    vault, project, tmp_path, monkeypatch, capfd
):
    # The agent and its caller wait alike, but the agent ends a request's keepassxc-cli calls MARGIN seconds
    # before the caller's wait ends: so a read that never answers (`held`, which nothing writes) reaches the
    # caller as the agent's refusal, naming the tool and the entry, not as a socket that went quiet.
    configure(project, "keepassxc")
    monkeypatch.setattr(secret, "WAIT", secret.MARGIN + 1)
    os.mkfifo(tmp_path / "held")
    with unlocked(project, tmp_path, wait=secret.WAIT):
        assert cli.main(["secret", "run", "--env", "T=agents/app/held", "--", str(tmp_path / "cmd")]) == 1
    assert capfd.readouterr() == (
        "",
        "steward secret run: refused: keepassxc-cli gave no answer in time; it may be "
        "locked or waiting on a prompt. The entry: agents/app/held\n",
    )


def test_a_keepassxc_read_while_a_lease_push_is_in_flight_still_reaches_the_caller_as_the_agent_s_refusal(
    vault, project, tmp_path, fake_bin, monkeypatch, made, capfd
):
    # No writer holds the log's lock across a network call: so the agent logs a read at once while this host's
    # lease release waits in origin (`entered`, until the row writes `go`), and a read that never answers
    # (`held`) still reaches the caller as the agent's refusal, naming the tool and the entry, not as a socket
    # that went quiet. The release lands once, after it.
    lab = build(project, tmp_path, fake_bin, monkeypatch, made / "lab")  # its host holds the lease
    configure(project, "keepassxc")
    entered, go = tmp_path / "entered", tmp_path / "go"
    write_script(
        lab.origin / "hooks" / "pre-receive",
        f'touch "{entered}"\nfor _ in $(seq 600); do [ -e "{go}" ] && exit 0; sleep 0.05; done; exit 1',
    )
    monkeypatch.setattr(secret, "WAIT", secret.MARGIN + 1)
    os.mkfifo(tmp_path / "held")
    release = [CHECKOUT / "bin" / "steward", "lease", "release"]
    with (
        unlocked(project, tmp_path, wait=secret.WAIT),
        subprocess.Popen(release, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as released,
    ):
        try:
            soon(entered.exists, "the release's push at origin")
            code = cli.main(["secret", "run", "--env", "T=agents/app/held", "--", str(tmp_path / "cmd")])
        finally:
            go.touch()
        assert released.wait(timeout=TIMEOUT) == 0, released.communicate()
    assert (code, capfd.readouterr()) == (
        1,
        (
            "",
            "steward secret run: refused: keepassxc-cli gave no answer in time; it may be locked or waiting "
            "on a prompt. The entry: agents/app/held\n",
        ),
    )
    assert [event["kind"] for event in kinds(project)].count("lease.released") == 1


def test_a_caller_queued_behind_a_read_that_never_answers_gets_its_own_refusal_in_time(
    vault, project, tmp_path, monkeypatch
):
    # The agent serves one request at a time, each to the deadline its caller sent less MARGIN, never later
    # than WAIT from its accept: so a caller queued behind a read that never answers (`held`, which nothing
    # writes) still gets the agent's refusal by name while it waits, as the first caller does, though that
    # one sent a deadline far ahead; and a request taken up once its caller's time is all but up is refused
    # with no event and no read.
    configure(project, "keepassxc")
    monkeypatch.setattr(secret, "WAIT", 6)
    os.mkfifo(tmp_path / "held")
    held = {**READ, "reads": [{"entry": "agents/app/held", "field": "password"}]}
    shown = keepassxc(project, "show", "-s", "-a", "password", "agents/app/held")
    timed_out = (
        "refused: keepassxc-cli gave no answer in time; it may be locked or waiting on a prompt. The entry: "
        "agents/app/held"
    )
    with unlocked(project, tmp_path, wait=secret.WAIT, margin=2):
        first = connected(project)  # a caller that would lengthen the agent's time
        first.sendall(json.dumps({**held, "by": time.monotonic() + 1000, **SPOKEN}).encode())
        first.shutdown(socket.SHUT_WR)
        soon(lambda: vault.read_text().endswith(shown), "start of the first read")
        late = connected(project)  # a caller whose time is up
        late.sendall(json.dumps({**held, "by": time.monotonic(), **SPOKEN}).encode())
        late.shutdown(socket.SHUT_WR)
        time.sleep(1)
        with pytest.raises(Refusal) as second:
            secret._asked(project, held, None)
        assert str(second.value) == timed_out
    assert "".join(text for _, text in json.loads(answered(first))["refused"]) == timed_out
    assert json.loads(answered(late)) == {
        "refused": [
            [
                False,
                "refused: keepassxc-cli was busy with an earlier request until this one's time ran out; it "
                "may be locked or waiting on a prompt",
            ]
        ],
        **SPOKEN,
    }
    assert vault.read_text().count(shown) == 2
    assert [event["kind"] for event in kinds(project)].count("secret.read") == 2


@contextlib.contextmanager
def held_vault(project):
    """The vault's lock held, as a live agent or an unlock at its prompt holds it, and its folder."""
    folder = secret._folder(project)
    with locks.locked(folder / secret.LOCK, top=events.local_dir(project), cause="", timeout=0) as held:
        assert held
        yield folder


def test_a_caller_the_agent_s_full_queue_turns_away_tries_again_for_wait_seconds_then_is_refused(
    vault, project, monkeypatch
):
    # The agent takes one connection at a time. Once its listen queue is full, the system refuses the next
    # connect, Linux with EAGAIN: the caller tries again until WAIT seconds have passed, then is refused by
    # that cause with its fix, never the system's error.
    configure(project, "keepassxc")
    monkeypatch.setattr(secret, "WAIT", 2)
    with (
        held_vault(project) as folder,
        socket.socket(socket.AF_UNIX) as agent,
        contextlib.ExitStack() as stack,
    ):
        with secret._within(folder):
            agent.bind(secret.SOCKET)
            agent.listen(0)  # which one connection never accepted fills, on macOS as many as it lets wait
            queued = []
            with contextlib.suppress(BlockingIOError, ConnectionRefusedError):
                while True:
                    queued.append(stack.enter_context(socket.socket(socket.AF_UNIX)))
                    queued[-1].setblocking(False)
                    queued[-1].connect(secret.SOCKET)
        started = time.monotonic()
        with pytest.raises(Refusal) as refused:
            secret._asked(project, READ, None)
        waited = time.monotonic() - started
    assert str(refused.value) == (
        "refused: the agent took no connection in 2 seconds, as other callers' requests fill its queue or an "
        "unlock is still at its prompt; try again once those are done, with fewer callers at once"
    )
    assert 2 <= waited < 2 + 5


def test_a_file_at_the_socket_s_name_while_the_vault_s_lock_is_held_is_never_taken_for_a_full_queue_on_macos(
    vault, project, monkeypatch
):
    # A live agent removes no file put in its socket's place. macOS tells such a file from a socket, which no
    # retry changes: the caller is refused at once, with the system's words and no cause (#614). On Linux the
    # two answer alike.
    configure(project, "keepassxc")
    monkeypatch.setattr(socket, "socket", MacSocket)
    monkeypatch.setattr(secret, "WAIT", 2)
    with held_vault(project) as folder:
        (folder / secret.SOCKET).write_text("")
        started = time.monotonic()
        with pytest.raises(Refusal) as refused:
            secret._asked(project, READ, None)
        waited = time.monotonic() - started
    assert log.recordable(*refused.value.args) == (
        f"refused: steward cannot connect to {folder / secret.SOCKET}, the agent's socket. The system said: "
        f"[Errno {errno.ENOTSOCK}] {os.strerror(errno.ENOTSOCK)}"
    )
    assert waited < 2


def test_a_caller_refused_while_the_vault_s_lock_is_held_connects_once_the_agent_listens(
    vault, project, monkeypatch
):
    # A socket nothing listens on refuses a connect (ECONNREFUSED), as a killed agent leaves one behind; so
    # does a full queue on macOS (XNU's `unp_connect`). Only the vault's lock tells them apart: while it is
    # held, by an agent or by an unlock at its prompt yet to replace that socket, the caller tries again, and
    # is answered once the agent listens at the socket's name.
    configure(project, "keepassxc")
    looked, held = threading.Event(), locks.held

    def looking(*args, **kwargs):
        looked.set()
        return held(*args, **kwargs)

    monkeypatch.setattr(locks, "held", looking)
    with held_vault(project) as folder, socket.socket(socket.AF_UNIX) as agent, ThreadPoolExecutor() as pool:
        with secret._within(folder), socket.socket(socket.AF_UNIX) as killed:
            killed.bind(secret.SOCKET)  # closed without a listen, as a killed agent's is
            agent.bind("next.sock")
        agent.listen()
        agent.settimeout(TIMEOUT)

        def started():
            assert looked.wait(TIMEOUT), "the caller never found the lock held"
            os.rename(folder / "next.sock", folder / secret.SOCKET)
            with agent.accept()[0] as connection:
                secret._received(connection, time.monotonic() + TIMEOUT)
                connection.sendall(json.dumps({"values": [VALUE]}).encode())

        served = pool.submit(started)
        assert secret._asked(project, READ, None) == {"values": [VALUE], "files": []}
        served.result()


def test_a_request_s_reads_share_its_deadline(vault, project, tmp_path):
    # Every keepassxc-cli call of one request ends by the deadline it was given, so a read after one that
    # answered (`held`, which nothing writes, after `api`) is refused at that deadline, not later.
    configure(project, "keepassxc")
    os.mkfifo(tmp_path / "held")
    agent = secret.KeePassXC(config.load(project))
    agent.password = PASSWORD.encode() + b"\n"
    reads = [{"entry": entry, "field": "password"} for entry in ("agents/app/api", "agents/app/held")]
    start = time.monotonic()
    with pytest.raises(Refusal, match="gave no answer in time"):
        agent.answer({**READ, "reads": reads}, lambda: True, start + 1)
    assert time.monotonic() - start < 10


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
    named, tool = "keepassxc (secrets.backend): ", tmp_path / "trusted" / "keepassxc-cli"
    assert ("secret", "OK", f"{named}keepassxc-cli at {tool}") in checks()


def secret_events(project):
    return [event for event in kinds(project) if event["kind"].startswith("secret.")]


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
    "entry, calls", [("agents/app/api", ["edit"]), ("agents/app/new", ["edit", "add"])], ids=["edit", "add"]
)
def test_set_writes_a_piped_value_through_the_agent_alone(vault, project, tmp_path, entry, calls):
    # The owner pipes the value. The agent logs the write by name, then hands the value to keepassxc-cli on
    # its stdin, after the vault's password: `edit -p` replaces the entry's password, keeping the old one in
    # its history; an entry it cannot edit, as there is none, `add -p` makes. Neither the value nor the
    # password reaches argv, steward's output or the log.
    configure(project, "keepassxc")
    with unlocked(project, tmp_path):
        done = steward("secret", "set", entry, cwd=project, stdin=f"{SHAPED}\n")
    assert (done.returncode, done.stdout, done.stderr) == (0, "", "")
    assert (tmp_path / "written").read_text() == SHAPED
    tried = "".join(keepassxc(project, call, "-p", entry) for call in calls)
    assert vault.read_text() == keepassxc(project, "ls", "") + tried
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
MARKERS = ["CLAUDECODE", "CODEX_THREAD_ID", "CODEX_SESSION_ID"]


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
        ("keepassxc", ["agents/app/api"], "", ONE_LINE),
        ("keepassxc", ["agents/app/api"], f"{SHAPED}\nmore\n", ONE_LINE),
        ("keepassxc", ["agents/app/api"], "a" * 65537, ONE_LINE),
    ],
    ids=["secret-service", "another field", "a locked vault", "empty", "two lines", "too long"],
)
def test_set_refuses_before_it_asks_the_agent(vault, project, tmp_path, backend, argv, stdin, refusal):
    # Secret Service, which steward does not write through; a field keepassxc-cli cannot write; a locked
    # vault, each before stdin is read, so its offset is unmoved; and then, with the vault unlocked, a value
    # keepassxc-cli cannot take as one line. None reaches the agent.
    configure(project, backend)
    (tmp_path / "stdin").write_text(stdin)
    agent = unlocked(project, tmp_path) if refusal == ONE_LINE else contextlib.nullcontext()
    with agent, (tmp_path / "stdin").open("rb") as piped:
        command = [CHECKOUT / "bin" / "steward", "secret", "set", *argv]
        done = subprocess.run(
            command, cwd=project, stdin=piped, capture_output=True, text=True, timeout=TIMEOUT
        )
        offset = os.lseek(piped.fileno(), 0, os.SEEK_CUR)
    assert (done.returncode, done.stdout, done.stderr) == (1, "", f"steward secret set: {refusal}\n")
    assert refusal == ONE_LINE or offset == 0, "stdin was read"
    calls = vault.read_text() if vault.exists() else ""
    assert calls == (keepassxc(project, "ls", "") if refusal == ONE_LINE else "") and not secret_events(
        project
    )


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


KEYS = {  # RFC 6238's test key for each algorithm
    "SHA1": b"12345678901234567890",
    "SHA256": b"12345678901234567890123456789012",
    "SHA512": b"1234567890123456789012345678901234567890123456789012345678901234",
}
RFC_6238 = [  # its Appendix B: the time, then the 8-digit code for each algorithm in KEYS's order
    (59, "94287082", "46119246", "90693936"),
    (1111111109, "07081804", "68084774", "25091201"),
    (1111111111, "14050471", "67062674", "99943326"),
    (1234567890, "89005924", "91819424", "93441116"),
    (2000000000, "69279037", "90698825", "38618901"),
    (20000000000, "65353130", "77737706", "47863826"),
]


@pytest.mark.parametrize(
    "uri, at, code",
    [
        (
            f"otpauth://totp/x?secret={base64.b32encode(KEYS[name]).decode()}&digits=8&algorithm={name}",
            at,
            code,
        )
        for at, *codes in RFC_6238
        for name, code in zip(KEYS, codes, strict=True)
    ]
    + [
        (f"otpauth://totp/x?secret={SEED}", 59, "287082"),
        (f"otpauth://totp/x?secret={SEED}&period=60", 119, "287082"),
        (f"otpauth://totp/x?secret={SEED}&digits=10", 59, "1094287082"),
    ],
    ids=[f"{name} at {at}" for at, *_ in RFC_6238 for name in KEYS]
    + ["defaults", "a period of 60", "10 digits"],
)
def test_totp_codes_are_rfc_6238_s_with_the_uri_s_digits_period_and_algorithm(uri, at, code):
    # RFC 6238's vectors, 8 digits each; then its defaults when the URI names none (6 digits, 30 seconds,
    # SHA1), a period of its own: count 1 at 119 seconds of 60, as at 59 of 30; and 10 digits, the most
    # KeePassXC's setup offers, RFC 4226 Appendix D's whole truncated value for count 1.
    assert secret.code(uri, at) == code


@pytest.mark.parametrize(
    "uri, why",
    [
        (f"otpauth://hotp/x?secret={SEED}&counter=0", "it is no otpauth://totp/ URI"),
        (f"https://totp/x?secret={SEED}", "it is no otpauth://totp/ URI"),
        (f"otpauth://[totp/x?secret={SEED}", "it is no otpauth://totp/ URI"),
        (f"{OTP}&encoder=steam", "it names an encoder, as Steam's codes do, which RFC 6238 does not"),
        (f"{OTP}&digits=11", "its digits are not 6 to 10"),
        (f"otpauth://totp/x?secret={SEED}&period=0", "its period is no whole number of seconds from 1 up"),
        (f"{OTP}&algorithm=MD5", "its algorithm is not SHA1, SHA256 or SHA512"),
        ("otpauth://totp/x?secret=0189", "its secret is no base32 key"),
        ("otpauth://totp/x", "its secret is no base32 key"),
    ],
    ids=[
        "HOTP",
        "another scheme",
        "a URI Python cannot split",
        "Steam's",
        "11 digits",
        "a period of 0",
        "MD5",
        "not base32",
        "no secret",
    ],
)
def test_a_malformed_totp_secret_says_why_in_steward_s_words(uri, why):
    # Each reason a URI holds no RFC 6238 secret, in words of steward's alone, which quote none of it, so a
    # refusal can carry them (Python's own for a URI it cannot split would quote it).
    with pytest.raises(ValueError) as raised:
        secret.code(uri, 0)
    assert str(raised.value) == why


def test_a_lane_gets_an_entry_s_current_totp_code_and_never_its_secret(vault, project, tmp_path):
    # `secret totp` prints the code alone, which the agent reckons from the secret KeePassXC's export shows
    # for the entry, after a `secret.read` event naming the entry and the field `totp`. An entry without a
    # secret, one whose secret is malformed and one the vault lacks each refuse, naming it and why. No read
    # hands out the secret itself, from any attribute KeePassXC 2.8 reads it from, under any case of its
    # name, and such a read refuses before any event. The field `totp` in any case, as keepassxc-cli matches
    # names, reads the code.
    configure(project, "keepassxc")
    names = ["api", "db/main", "bad", "gone"]
    forms = ("OTP", "TOTP Seed", "TOTP Settings", "TimeOtp-Secret-Base32")  # `Entry::updateTotp` reads them
    with unlocked(project, tmp_path):
        done = [steward("secret", "totp", f"agents/app/{name}", cwd=project) for name in names]
        script = 'printf %s "$C"'
        cased = steward(
            "secret", "run", "--env", "C=agents/app/api:TOTP", "--", "sh", "-c", script, cwd=project
        )
        seeds = [
            steward("secret", "run", "--env", f"S=agents/app/api:{field}", "--", "true", cwd=project)
            for field in forms
        ]
    refused = "steward secret totp: refused: "
    assert [(each.returncode, each.stdout, each.stderr) for each in done] == [
        (0, "755224\n", ""),
        (
            1,
            "",
            f"{refused}the entry has no TOTP secret, which `steward secret set <entry> --field totp` stores. "
            "The entry: agents/app/db/main\n",
        ),
        (
            1,
            "",
            f"{refused}the entry's TOTP secret is malformed: its digits are not 6 to 10. The entry: "
            "agents/app/bad\n",
        ),
        (1, "", f"{refused}the vault holds no such entry. The entry: agents/app/gone\n"),
    ]
    hidden = "refused: no read hands out a TOTP secret; `steward secret totp` prints its code. The field: "
    assert [(each.returncode, each.stdout, each.stderr) for each in seeds] == [
        (1, "", f"steward secret run: {hidden}{field}\n") for field in forms
    ]
    assert (cased.returncode, cased.stdout, cased.stderr) == (0, "755224", "")
    reads = [event["data"]["reads"] for event in kinds(project) if event["kind"] == "secret.read"]
    fields = [(name, "totp") for name in names] + [("api", "TOTP")]
    assert reads == [[{"entry": f"agents/app/{name}", "field": field}] for name, field in fields]
    export = keepassxc(project, "export", "-f", "csv", "")
    assert vault.read_text() == keepassxc(project, "ls", "") + export * len(fields)
    assert SEED.encode() not in logged(project)
    assert not [each for each in done + seeds if SEED in each.stdout + each.stderr]


@pytest.mark.parametrize(
    "modified, stamped",
    [("2026-10-01T10:00:00Z", None), ("2999-01-01T00:00:00Z", "2999-01-01T00:00:01Z")],
    ids=["an earlier time", "a later time, as a skewed clock writes"],
)
def test_set_stores_a_totp_secret_as_keepassxc_keeps_it(vault, project, tmp_path, modified, stamped):
    # The owner pipes a bare base32 seed as a site shows it, in lower case and groups. The agent sets it on
    # the entry of the vault's XML export as KeePassXC's own setup does: an otpauth URI in the protected
    # attribute `otp`, dropping the legacy `TOTP Seed` and `TOTP Settings`, which KeePassXC reads first, and
    # KeePass 2.x's `TimeOtp-Secret-Base32`, so no old secret stays beside the new; and
    # with a modified time past both the old one and now, so the merge takes the entry. It imports that,
    # read from a pipe, never a file, though it is more than a pipe holds, with the vault's password and key
    # file into a vault beside the socket, merges it in and removes it. The write is logged by entry and
    # field; the seed and the password reach no argv, output or log. A value that holds no TOTP secret
    # refuses before the event, an entry the vault lacks after it, each naming the entry and why.
    configure(project, "keepassxc")
    seeds = (
        '<String><Key>TOTP Seed</Key><Value ProtectInMemory="True">OLD</Value></String>'
        "<String><Key>TOTP Settings</Key><Value>30;6</Value></String>"
        '<String><Key>TimeOtp-Secret-Base32</Key><Value ProtectInMemory="True">OLD</Value></String>'
    )
    stale = PIPEFUL.replace("<Times>", f"{seeds}<Times>").replace("2026-10-01T10:00:00Z", modified)
    (tmp_path / "export.xml").write_text(stale)
    typed = " ".join(SEED.lower()[start : start + 4] for start in range(0, len(SEED), 4))
    with unlocked(project, tmp_path):
        before = int(time.time())
        done = steward("secret", "set", "agents/app/api", "--field", "totp", cwd=project, stdin=f"{typed}\n")
        after = time.time()
        refusals = [
            steward("secret", "set", entry, "--field", "totp", cwd=project, stdin=value)
            for entry, value in (("agents/app/api", "0189"), ("agents/app/new", SEED))
        ]
    assert (done.returncode, done.stdout, done.stderr) == (0, "", "")
    entry = ET.parse(tmp_path / "imported.xml").find("Root/Group/Group/Group/Entry")
    strings = {string.findtext("Key"): string.find("Value") for string in entry.iter("String")}
    assert sorted(strings) == ["Notes", "Title", "otp"]
    otp = (strings["otp"].text, strings["otp"].attrib)
    assert otp == (f"otpauth://totp/api?secret={SEED}", {"ProtectInMemory": "True"})
    stamp = entry.findtext("Times/LastModificationTime")
    at = datetime.datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.UTC).timestamp()
    assert stamp == stamped if stamped else before <= at <= after
    calls = vault.read_text().splitlines()
    key, imported = project / "local" / "keys" / "agents.keyx", calls[2].split()[-1]
    assert re.fullmatch(
        f"keepassxc-cli import -q --set-key-file {key} -p /dev/fd/[0-9]+ {imported}", calls[2]
    )
    assert Path(imported).parent.parent == project / "local" / "secret" and not Path(imported).exists()
    export = keepassxc(project, "export", "-f", "xml", "")
    rest = keepassxc(project, "ls", "") + export + keepassxc(project, "merge", "-s", imported) + export
    assert "".join(f"{call}\n" for call in calls[:2] + calls[3:]) == rest
    refused = "steward secret set: refused: "
    assert [(each.returncode, each.stdout, each.stderr) for each in refusals] == [
        (
            1,
            "",
            f"{refused}the value holds no TOTP secret: its secret is no base32 key. The entry: "
            "agents/app/api\n",
        ),
        (
            1,
            "",
            f"{refused}the vault holds no such entry; `steward secret set` makes it with a password. The "
            "entry: agents/app/new\n",
        ),
    ]
    writes = [event["data"] for event in secret_events(project) if event["kind"] == "secret.write"]
    assert writes == [{"entry": entry, "field": "totp"} for entry in ("agents/app/api", "agents/app/new")]
    assert SEED.encode() not in logged(project) + vault.read_bytes()
    nowhere(tmp_path, done.stdout, done.stderr)


def test_set_stores_a_url_that_secret_run_reads_back_by_its_field(vault, project, tmp_path):
    # The MCP catalog reads a server's URL from its entry's URL field (`<entry>:URL`), so `set --field url`
    # writes it (#661): as KeePassXC keeps it, in the unprotected attribute `URL`, replacing the old one, by
    # the import that stores a TOTP secret, so the value reaches no argv. The fake vault then serves it, and
    # `run` reads it into the command by that field. The entry's TOTP secret is kept.
    configure(project, "keepassxc")
    url = "https://dokploy.example/api"
    old = "<String><Key>URL</Key><Value>https://old.example</Value></String>"
    old += f'<String><Key>otp</Key><Value ProtectInMemory="True">otpauth://totp/api?secret={SEED}</Value></String>'
    (tmp_path / "export.xml").write_text(PIPEFUL.replace("<Times>", f"{old}<Times>"))
    with unlocked(project, tmp_path):
        done = steward("secret", "set", "agents/app/api", "--field", "url", cwd=project, stdin=f"{url}\n")
        entry = ET.parse(tmp_path / "imported.xml").find("Root/Group/Group/Group/Entry")
        strings = [(string.findtext("Key"), string.find("Value")) for string in entry.iter("String")]
        [stored] = [value for key, value in strings if key == "URL"]
        given(tmp_path, stored.text)
        script = f'printf %s "$X" > "{tmp_path / "got"}"'
        read = steward(
            "secret", "run", "--env", "X=agents/app/api:URL", "--", "sh", "-c", script, cwd=project
        )
    assert [(each.returncode, each.stdout, each.stderr) for each in (done, read)] == [(0, "", "")] * 2
    assert sorted(key for key, _ in strings) == ["Notes", "Title", "URL", "otp"] and stored.attrib == {}
    assert (tmp_path / "got").read_text() == url
    calls = vault.read_text().splitlines()
    assert calls[2].startswith("keepassxc-cli import ") and url not in vault.read_text()
    assert f"{calls[-1]}\n" == keepassxc(project, "show", "-s", "-a", "URL", "agents/app/api")
    written = [event["data"] for event in secret_events(project) if event["kind"] == "secret.write"]
    assert written == [{"entry": "agents/app/api", "field": "url"}]


@pytest.mark.parametrize("backend", ["secret-service", "keepassxc"])
def test_get_writes_a_new_file_of_mode_600_and_logs_its_path(vault, project, tmp_path, backend):
    # The value alone lands in the file, which the read's event names by its absolute path beside the entry,
    # and this host's record holds, by the agent for keepassxc, so doctor flags it while it is left; no record
    # holds the value.
    configure(project, backend)
    given(tmp_path)
    with unlocked(project, tmp_path) if backend == "keepassxc" else contextlib.nullcontext():
        done = steward("secret", "get", "agents/app/api", "--to-file", "out", cwd=project)
    assert (done.returncode, done.stdout, done.stderr) == (0, "", "")
    out = project / "out"
    assert (out.read_text(), stat.S_IMODE(out.stat().st_mode)) == (SHAPED, 0o600)
    [read] = secret_events(project)
    assert (read["kind"], read["data"]) == (
        "secret.read",
        {"reads": [{"entry": "agents/app/api", "field": "password"}], "file": str(out)},
    )
    assert SHAPED.encode() not in logged(project)
    remove = "`steward secret get --to-file` wrote this file, still there: remove it once its command is done"
    assert scanned(project) == [("WARN", f"{remove}. The file: {out}")]


@pytest.mark.parametrize("case", ["a file", "a link", "a read that refuses"])
def test_get_never_writes_where_a_name_is_taken_and_leaves_no_file_when_its_read_refuses(
    vault, project, tmp_path, case
):
    # O_EXCL: a file or a link, a dangling one too, at the path refuses before any event and any read, and
    # nothing is written through the link. A read that refuses removes the file it made.
    out, target = project / "out", tmp_path / "target"
    if case == "a file":
        out.write_text("kept")
    if case == "a link":
        out.symlink_to(target)
    entry = "agents/app/gone" if case == "a read that refuses" else "agents/app/api"
    done = steward("secret", "get", entry, "--to-file", str(out), cwd=project)
    if case == "a read that refuses":
        refusal = f"refused: secret-tool could not read it (exit 1). The entry: {entry}"
        assert not os.path.lexists(out)
    else:
        refusal = f"refused: the file exists already; `--to-file` makes a new one. The file: {out}"
        assert not vault.exists() and not secret_events(project) and not target.exists()
        assert out.read_text() == "kept" if case == "a file" else out.is_symlink()
    assert (done.returncode, done.stdout, done.stderr) == (1, "", f"steward secret get: {refusal}\n")


def revealed(project, entry="agents/app/api", *, tty_in=True, tty_out=True):
    """`steward secret show <entry> --reveal` with stdin and stdout each a pseudo-terminal or not: its exit
    status, what it showed on the terminal or stdout, and its stderr."""
    master, slave = os.openpty()
    pipes = {
        "stdin": slave if tty_in else subprocess.DEVNULL,
        "stdout": slave if tty_out else subprocess.PIPE,
        "stderr": subprocess.PIPE,
    }
    command = [CHECKOUT / "bin" / "steward", "secret", "show", entry, "--reveal"]
    try:
        with subprocess.Popen(command, cwd=project, env=os.environ, **pipes) as child:
            out, err = child.communicate(timeout=TIMEOUT)
        shown = out or b""
        while select.select([master], [], [], 0)[0] and (chunk := os.read(master, 4096)):
            shown += chunk
    finally:
        os.close(slave)  # only now: macOS drops what a terminal holds unread once its last user closes it
        os.close(master)
    return child.returncode, shown, err.decode()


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


FOUND = [
    "a day file",
    "a blob",
    "a lane log",
    "a colored lane log",
    "a Codex lane log",
    "a moved list's blob",
    "a blob of JSON lines",
    "a line cut short",
    "a duplicate key",
    "an escaped color",
    "an escaped ESC",
    "an escaped C1",
    "a new pattern",
    "a new view",
    "a new escape view",
    "a file left",
    "a long path",
    "a path through a link",
]
ESC = chr(0x1B)
# What stands right before a token in a stored line, which JSON writes as an escape
BEFORE = {"an escaped color": f"{ESC}[1m", "an escaped ESC": ESC, "an escaped C1": chr(0x9B)}
# A day file's line whose token its JSON escape's letter guards, cut short or whole; one whose token a
# duplicate key's later value hides from a parse
STORED = {
    "a line cut short": json.dumps({"kind": "note", "data": {"text": f"a\n{TOKEN}"}})[:-2],
    "a new escape view": json.dumps({"kind": "note", "data": {"text": f"a\n{TOKEN}"}}),
    "a duplicate key": json.dumps({"kind": "note", "data": {"text": TOKEN}})[:-2] + ', "text": "x"}}',
}


def scanned(project):
    """doctor's `secret.scan` lines, each its status and detail."""
    report = doctor.diagnose(None, dict(os.environ), project)
    return [
        (check["status"], check["detail"]) for check in report["checks"] if check["name"] == "secret.scan"
    ]


def clean(project):
    [(status, detail)] = scanned(project)
    return status == "OK" and detail.endswith("and no file `secret get --to-file` left")


@pytest.mark.parametrize("found", FOUND)
def test_doctor_flags_a_secret_in_the_logs_or_blobs_and_a_file_get_left(
    vault, project, tmp_path, monkeypatch, found
):
    # A secret-shaped string no write of steward's makes, though a JSON escape's letter stands right before
    # it, by the file and the pattern alone, at every scan, also once the file is read no more; one appended
    # to a file scanned before; one a lane's agent printed into its log, also right after a color or in a
    # Codex lane's JSON lines; one in a moved list's blob, in a blob of JSON lines, which is no one JSON value
    # but starts as one, or in a line cut short or behind a duplicate key; one right after a color, ESC or a
    # C1 in a stored line, as the write path refuses it; one a pattern or a view added since a scan saw the
    # file clean finds. And a file `get --to-file` of this host made while it is there, however long its
    # path, by this host's record, which names it by the path it resolves to.
    if found == "a long path":
        needs("paths past 1024 bytes")
    rotate = "rotate that secret, and remove it there"
    why = "which no write of steward's makes"
    if found == "a day file":
        path = events.log_dir(project) / "otherhost" / "2026-11-06.jsonl"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"kind": "note", "data": {"text": "a"}}) + "\n")
        assert clean(project)
        with path.open("a") as day:
            day.write(json.dumps({"kind": "note", "data": {"text": f"a\n{TOKEN}"}}) + "\n")
    if found in BEFORE:
        data = {"text": BEFORE[found] + TOKEN}
        with pytest.raises(scrub.SecretError):
            events.append(project, "note", actor="root", data=data, environ=os.environ)
        path = events.log_dir(project) / "otherhost" / "2026-11-06.jsonl"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"kind": "note", "data": data}) + "\n")
    if found in STORED:
        path = events.log_dir(project) / "otherhost" / "2026-11-06.jsonl"
        path.parent.mkdir(parents=True)
        path.write_text(STORED[found] + "\n")
    if found == "a moved list's blob":  # as `events.append` would move it, which refuses it
        items = ["x" * 5000, f"\n{TOKEN}"]
        with pytest.raises(scrub.SecretError):
            events.append(project, "note", actor="root", data={"items": items}, environ=os.environ)
        path = project / "state" / "blobs" / "ab" / ("ab" + "0" * 62)
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(items, ensure_ascii=False, separators=(",", ":")))
    if found == "a blob of JSON lines":
        path = project / "state" / "blobs" / "ab" / ("ab" + "0" * 62)
        path.parent.mkdir(parents=True)
        path.write_text("".join(json.dumps({"text": text}) + "\n" for text in ("a", f"a\n{TOKEN}")))
    if found in ("a blob", "a new pattern", "a new view"):
        path = project / "state" / "blobs" / "ab" / ("ab" + "0" * 62)
        path.parent.mkdir(parents=True)
        path.write_text(
            {"a blob": f"KEY={TOKEN}\n", "a new view": f"KEY=x{TOKEN}\n"}.get(found, "KEY=new-shape\n")
        )
    if found == "a new pattern":
        assert clean(project)
        monkeypatch.setattr(scrub, "PATTERNS", (*scrub.PATTERNS, ("new key", re.compile(rb"new-shape"))))
    if found == "a new view":
        assert clean(project)
        monkeypatch.setattr(scrub, "CONTROL", re.compile(rb"(x)"))
    if found == "a new escape view":
        with monkeypatch.context() as patched:
            patched.setattr(doctorsecrets, "ESCAPE", re.compile(rb"(?!)"))
            assert clean(project)
    if found in ("a lane log", "a colored lane log", "a Codex lane log"):
        path = project / "local" / "worktrees" / "lane_x.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"KEY={TOKEN}\n" if found == "a lane log" else f"KEY={ESC}[31m{TOKEN}{ESC}[0m\n")
        why = "which its lane's agent printed"
    if found == "a Codex lane log":  # `codex exec --json`
        lanes.write_record(project, "lane_x", {"backend": "plain", "agent": "codex"})
        printed = {"type": "item.completed", "item": {"aggregated_output": f"# deploy token\n{TOKEN}\n"}}
        path.write_text(json.dumps(printed) + "\n")
    if found not in ("a file left", "a long path", "a path through a link"):
        pattern = "new key" if found == "a new pattern" else "GitHub token"
        flagged = [("FAIL", f"{path} holds a secret-shaped string ({pattern}), {why}: {rotate}")]
        assert scanned(project) == flagged and scanned(project) == flagged
        return
    out = project / "out"
    if found == "a long path":  # past MAX_LINE once in the event, which then holds it in a blob
        out = project
        while len(str(out)) < 3900:  # at most 3901 bytes, under PATH_MAX however long the basetemp
            out /= "d" * min(200, 3900 - len(str(out)))
        out.mkdir(parents=True)
        out /= "out"
    given = out
    if found == "a path through a link":  # as a temp dir on macOS is, below the link /var
        (project / "real").mkdir()
        (project / "linked").symlink_to("real")
        given, out = project / "linked" / "out", project / "real" / "out"
    assert steward("secret", "get", "agents/app/api", "--to-file", str(given), cwd=project).returncode == 0
    [read] = secret_events(project)
    assert read["data"]["file"].startswith("blob:") == (found == "a long path")
    remove = "`steward secret get --to-file` wrote this file, still there: remove it once its command is done"
    assert scanned(project) == [("WARN", f"{remove}. The file: {out}")] == scanned(project)
    out.unlink()
    assert clean(project)


@pytest.mark.parametrize(
    "forged",
    [
        "a day file's lines",
        "a request without a descriptor",
        "a read-only one",
        "another file's",
        "a reused inode behind a link",
    ],
)
def test_doctor_tells_the_owner_to_remove_no_file_a_lane_names(vault, project, tmp_path, forged):
    # A lane may write this host's day file and send the agent any request, so neither a `secret.read` line
    # there nor a request naming the vault, project.toml or the agent's empty lock makes doctor tell the owner
    # to remove them: the agent records a `--to-file` path only with a descriptor, open for writing, of the
    # file at that path, and doctor reads that record alone, in `local/`, where no lane writes (#451). Nor
    # does a path a lane recorded for its own file once it swaps a directory on that path for a link to
    # `vault/`, even while the vault holds that file's inode, as the vault's next save may take it once the
    # file is gone.
    kept = [project / "vault" / "agents.kdbx", project / "project.toml"]
    if forged == "a reused inode behind a link":
        own = tmp_path / "lane" / "d"
        own.mkdir(parents=True)
        out = own / "agents.kdbx"
        assert steward("secret", "get", "agents/app/api", "--to-file", str(out), cwd=project).returncode == 0
        out.replace(kept[0])
        own.rmdir()
        own.symlink_to(project / "vault")
        assert clean(project)
        return
    if forged == "a day file's lines":
        own = events.log_dir(project) / events.host_id(project, os.environ, create=True) / "2026-11-06.jsonl"
        own.parent.mkdir(parents=True, exist_ok=True)
        lines = [{"kind": "secret.read", "data": {"reads": [], "file": str(path)}} for path in kept]
        own.write_text("".join(json.dumps(line) + "\n" for line in lines))
    else:
        configure(project, "keepassxc")
        with unlocked(project, tmp_path):
            lock = project / "local" / "secret" / "agent.lock"
            assert lock.stat().st_size == 0
            for path in [*kept, lock]:
                with path.open("rb") as file, (tmp_path / "lane-file").open("wb") as other:
                    held = {"a read-only one": file.fileno(), "another file's": other.fileno()}.get(forged)
                    with pytest.raises(Refusal) as refused:
                        secret._asked(project, {**READ, "file": str(path)}, None, held=held)
                assert refused.value.args == (secret.UNHELD,)
            assert clean(project)  # while the agent's lock is there
        return
    assert clean(project)


def test_doctor_reads_json_a_claude_lane_or_a_text_blob_quotes_as_it_is(vault, project):
    # Quoted JSON in a Claude lane's log, and in a blob of text, is text, where `\n` is two characters: a
    # token-shaped word after one is no finding, as its write passed. A blob is never removed, so a false FAIL
    # there would stay.
    quoted = '{"x":"a\\nsk-learn-compatible-estimators"}'
    lanes.write_record(project, "lane_x", {"backend": "plain", "agent": "claude"})
    log = project / "local" / "worktrees" / "lane_x.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(quoted + "\n")
    assert steward("blob", "put", stdin=f"run: {quoted}\n", cwd=project).returncode == 0
    assert clean(project)


@pytest.mark.parametrize(
    "case",
    [
        "a lone surrogate",
        "a malformed memo",
        "a fan-out",
        "a host's log",
    ],
)
def test_doctor_scans_past_a_malformed_line_and_warns_for_a_place_it_cannot_read(
    vault, project, tmp_path, case
):
    # A line with a lone surrogate's escape is scanned past; a memo entry without every key is dropped and its
    # file read again; a directory doctor cannot read is a WARN by its path. None stops doctor.
    own = events.log_dir(project) / events.host_id(project, os.environ, create=True) / "2026-11-06.jsonl"
    own.parent.mkdir(parents=True, exist_ok=True)
    why = "which no write of steward's makes: rotate that secret, and remove it there"
    flagged = ("FAIL", f"{own} holds a secret-shaped string (GitHub token), {why}")
    if case == "a lone surrogate":
        lines = [chr(0xD800), {"kind": "note", "data": {"text": TOKEN}}]
        own.write_text("".join(json.dumps(line) + "\n" for line in lines))
        assert scanned(project) == [flagged]
        return
    if case == "a malformed memo":
        own.write_text(json.dumps({"kind": "note", "data": {"text": TOKEN}}) + "\n")
        assert scanned(project) == [flagged]
        memo = project / "local" / doctorsecrets.SCANNED
        [entry] = json.loads(memo.read_text())
        memo.write_text(json.dumps([{}, {key: entry[key] for key in entry if key != "found"}]))
        assert scanned(project) == [flagged]
        return
    if os.geteuid() == 0:
        pytest.skip("root reads a mode-000 directory")
    unread = (
        (project / "state" / "blobs" / "ab") if case == "a fan-out" else events.log_dir(project) / "otherhost"
    )
    unread.mkdir(parents=True)
    unread.chmod(0)
    try:
        assert scanned(project) == [("WARN", f"{unread} cannot be scanned for secrets: Permission denied")]
    finally:
        unread.chmod(0o755)
