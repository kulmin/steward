"""What the tests of the vault's agent share: the owner at a terminal of their own (`terminal`), the agent
they unlock there (`unlocked`), what the fake keepassxc-cli logs for a call (`keepassxc`), and the OS
keyring's fakes (`os_keyring`)."""

import contextlib
import json
import os
import select
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from helpers import CHECKOUT, TIMEOUT, soon
from secretfixtures import PASSWORD, UNLOCKED, agents
from systemfixtures import write_script

from steward import process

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
# (`renewal._code`) as given and loaded, a Ctrl-C that reaches an
# agent as it starts, a Codex lane's sandbox (LANDLOCK) that lets it write beneath the folders given alone,
# or, in place of a command, `secretclient.renew` as `steward watch tool` runs it at a
# tick. Its argv holds the row's tmp_path, by which the vault fixture finds an agent.
OWNER = (
    LANDLOCK
    + """
import getpass, json, pathlib
settings = json.loads(sys.argv.pop(1))
sys.path.insert(0, settings["checkout"])
from steward import cli, renewal, secretagent, secretclient, secretsocket
secretagent.IDLE = settings.get("idle", secretagent.IDLE)
secretsocket.WAIT = settings.get("wait", secretsocket.WAIT)
secretagent.MARGIN = settings.get("margin", secretagent.MARGIN)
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
if settings.get("struck"):
    import signal
    unheld = secretagent.unheld
    secretagent.unheld = lambda *kept: (signal.raise_signal(signal.SIGINT), unheld(*kept))
if "landlocked" in settings:
    landlocked(settings["landlocked"])
if settings.get("renew"):
    sys.exit(secretclient.renew(pathlib.Path.cwd(), dict(os.environ)))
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


def keepassxc(project, *argv, keyed=False):
    """What the fake keepassxc-cli logs for `argv`: the vault, and the key file where it is `keyed`."""
    key = f"-k {project / 'local' / 'keys' / 'agents.keyx'} " if keyed else ""
    rest = " ".join([*argv[1:-1], str(project / "vault" / "agents.kdbx"), argv[-1]]).strip()
    return f"keepassxc-cli {argv[0]} -q {key}{rest}\n"


OLDER = "refused: this steward is older than the vault's agent; run the installed one"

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
        (kept / name).write_text(as_kept(password) if name == "stored" else "")
    return system


def as_kept(password):
    """`password` as this system's fake OS keyring keeps it (`stored`)."""
    held = password.encode()
    return held.hex() if sys.platform == "darwin" else "".join(f"\\{byte:03o}" for byte in held)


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
