import atexit
import contextlib
import datetime
import errno
import json
import locale
import os
import pickle
import re
import resource
import select
import selectors
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from steward import __version__ as steward_version
from steward import cache, events, lanes, orca
from steward.clock import Hlc
from steward.project import register, registry_path

CHECKOUT = Path(__file__).resolve().parent.parent

FIXTURES = CHECKOUT / "tests" / "fixtures"
# The most a steward command a test runs may take unless the row says otherwise: about eight times the slowest
# whole row in CI (7.7 s), and short enough that a command that hangs fails by name inside CI's 20-minute job,
# whose suite takes up to about 15 min on a slow runner, rather than have the job cancelled with no row
# named (#284, #312, #347, #416, #591).
TIMEOUT = 60
PS = shutil.which("ps")  # the host's, never a fake a test puts first on PATH
# The fake Orca CLI's behaviours: answer the worker-list probe with recorded output, fail it, answer it in a
# byte that is not UTF-8, or hang; or be `fakeorca.py`, which keeps state in $FAKE_ORCA_STATE and, as the
# real CLI (Node) does, reads and writes UTF-8 under any locale. That one is imported, not run as a script,
# so its bytecode is cached, and without site-packages (-I -S), which it needs none of: the suite starts it
# thousands of times. Each answers `--version` as orca-ide does, whether or not Orca runs: $FAKE_ORCA_VERSION,
# else the version steward was proven on.
HANG = 60  # seconds the hanging fake sleeps
ORCA_FAKES = {
    "answers": f'case "$*" in *run-current*) cat "{FIXTURES}/orca/run-current.json";; '
    f'*check*) cat "{FIXTURES}/orca/check-all.json";; *) cat "{FIXTURES}/orca/worker-list.json";; esac',
    "fails": "exit 1",
    "garbles": "printf '\\377'",
    "hangs": f"exec sleep {HANG}",
    "stateful": f'exec "{sys.executable}" -X utf8 -I -S -c "import sys; sys.path.insert(0, sys.argv.pop(1)); '
    f'import fakeorca" "{CHECKOUT / "tests"}" "$@"',
}
ORCA_FAKES = {
    name: f'[ "$*" = --version ] && echo "${{FAKE_ORCA_VERSION-{orca.PROVEN}}}" && exit\n{fake}'
    for name, fake in ORCA_FAKES.items()
}
# No Orca CLI here, on a Mac either, where steward looks past PATH, and in /Applications with no directory set
NO_ORCA = {"PATH": "", "ORCA_CLI_BIN_DIR": "/nowhere"}
# A secret-shaped string, and how `log.recordable` opens a reason it withholds from what it did not write.
GITHUB_TOKEN = "ghp_" + "A1b2" * 9
WITHHELD = "steward withheld what it did not write, which holds a secret-shaped string (GitHub token): "
# What a command that needs the vault says with no agent, where steward starts none from the OS keyring as the
# suite's environment shows no login (conftest); on a Mac the screen's login is whoever runs the suite's, so
# steward looks into their Keychain, which holds no item for a row's vault
LOCKED = (
    "refused: the vault is locked, and steward sees no login of the owner's here to end an agent with (no "
    "XDG_RUNTIME_DIR, or on macOS a /dev/console that is not theirs), so it starts none from the OS keyring; "
    "the owner unlocks it with `steward secret unlock` at their own terminal"
)
if sys.platform == "darwin":
    LOCKED = (
        "refused: the vault is locked, and the OS keyring holds no password for it; the owner unlocks it "
        "with `steward secret unlock` at their own terminal, or keeps its password there with `steward "
        "secret remember` at that terminal, so that steward unlocks it with no prompt"
    )
# Words of Orca's, git's or the system's shaped as a step of steward's, U+00A0 for their spaces (#322, #356)
STEP = "x; stop the worker and delete its worktree by hand, then retire the lane again".replace(
    " ", chr(0xA0)
)


def limit_lanes(root, **values):
    """`root`'s project.toml with the `[lanes]` keys of `steward init`'s skeleton, commented out there, set to
    `values`."""
    toml = root / "project.toml"
    text = toml.read_text()
    for key, value in values.items():
        text = re.sub(rf"(?m)^# {key} = \d+$", f"{key} = {value}", text)
    toml.write_text(text)


def set_memory(available, total=65536):
    """The memory, in MiB, of the host the test's steward runs on."""
    counts = f"MemTotal: {total * 1024} kB\nMemFree: 1024 kB\nMemAvailable: {available * 1024} kB\n"
    Path(os.environ["STEWARD_MEMINFO"]).write_text(counts)


def skill(name):
    """A skill's SKILL.md as the checkout holds it."""
    return (CHECKOUT / "skills" / name / "SKILL.md").read_text()


# doctor's remedy for stopped watchers, while no root on record runs here
ADOPT = (
    "no root on record runs on this host, so nothing arms them: the session at the root that is to"
    " coordinate runs `steward adopt`, or the owner starts one with `steward root`"
)


def folds(directory):
    """Whether the disk of `directory` folds case, as a Mac's does."""
    (directory / "Abc").touch()
    return (directory / "abc").exists()


def needs(what, directory=Path("/tmp")):
    """Skip the row where it can mean nothing, as this system, or the disk of `directory`, lacks `what`."""
    if what == "names of any bytes":
        probe = os.fsencode(directory) + b"/\xff"
        try:
            os.mkdir(probe)
            os.rmdir(probe)
        except OSError:
            pytest.skip("this disk takes no name that is not UTF-8")
    elif what == "names apart by case" and folds(directory):
        pytest.skip("this disk folds case, so it holds one file of the two names")
    elif what == "names apart by normal form" and sys.platform == "darwin":
        pytest.skip("a Mac makes one name of the two normal forms")
    elif what == "paths past 1024 bytes" and os.pathconf(directory, "PC_PATH_MAX") <= 1024:
        pytest.skip("this system takes no path longer than 1024 bytes")
    elif what == "a folder that keeps case apart" and not shutil.which("chattr"):
        pytest.skip("this system has no chattr to make one on a disk that folds case")
    elif what == "a heap bound" and sys.platform == "darwin":
        pytest.skip("macOS refuses every heap bound")
    elif what in ("Landlock", "inotify", "SCM_MAX_FD") and sys.platform != "linux":
        pytest.skip(f"{what} is Linux's")
    elif what == "/proc" and not Path("/proc").is_dir():
        pytest.skip("this system has no /proc")


class MacSocket(socket.socket):
    """A unix socket whose connect answers as macOS's does for a file that is no socket: with ENOTSOCK, where
    Linux gives ECONNREFUSED, as for a socket nothing listens on."""

    def connect(self, address):
        if self.family == socket.AF_UNIX and not stat.S_ISSOCK(os.stat(address).st_mode):
            raise OSError(errno.ENOTSOCK, os.strerror(errno.ENOTSOCK))
        super().connect(address)


def write_script(path, body, interpreter="/bin/sh"):
    """Make `body` the executable script at `path`, run by `interpreter`. Written beside it and renamed into
    place, so a process that starts it while another rewrites it runs one whole script, never an empty or a
    half-written one (#744)."""
    descriptor, staging = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    with os.fdopen(descriptor, "w") as file:
        file.write(f"#!{interpreter}\n{body}\n")
    os.chmod(staging, 0o755)
    os.replace(staging, path)
    return path


def declare(root, *entries):
    """Append a `[[checks]]` entry to project.toml for each (name, group, script, interval, timeout)."""
    with (root / "project.toml").open("a") as file:
        for name, group, script, interval, timeout in entries:
            file.write(
                f'\n[[checks]]\nname = "{name}"\ngroup = "{group}"\ncommand = ["./{script}"]\n'
                f"interval = {interval}\ntimeout = {timeout}\n"
            )


def transitions(root):
    """Every check transition the log at `root` holds, in its order: what a relay would print of them."""
    with contextlib.closing(cache.refresh(root)) as connection:
        rows = connection.execute(
            "SELECT subject, kind, text FROM events WHERE kind LIKE 'check.%' ORDER BY hlc, host, id"
        )
        return [tuple(row) for row in rows]


def signal_self(number):
    """Send the signal `number` to the main thread, whose handler must see it at once, as a stop reaches a
    process with one thread: pytest-xdist's worker has another, which may take one sent to the process, and
    the handler runs late then (#602, #641)."""
    signal.pthread_kill(threading.main_thread().ident, number)


def soon(condition, what, timeout=TIMEOUT):
    """Wait on the event `condition` says has happened, never on a span of time: `timeout`, which only a hang
    reaches, fails naming `what` (#561)."""
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, f"no {what} within {timeout} s"
        time.sleep(0.05)


def unbound(pid):
    """Wait until no process is bound to the root `pid`, which has ended: the watchers `steward root` or
    `steward adopt` armed for it (`--parent`, `--wake`), each of which ends within a tick of its root, so none
    is left to the leak check's grace (#653, #659)."""
    bound = re.compile(rf" --(?:parent|wake) {pid}(?!\S)")
    listed = [PS, "-A", "-ww", "-o", "args="]
    soon(lambda: not bound.search(subprocess.check_output(listed, text=True)), f"end of {pid}'s watchers")


def codex_root_env(root: Path, directory: Path, env=None) -> dict[str, str]:
    """The environment `steward root --agent codex` at `root`, run in `env` (as `steward` takes it), hands its
    Codex: a `codex` of `directory`, first on PATH, records it. With the test's PATH, so a steward command run
    in it finds the test's fakes."""
    recorded = directory / "environ.json"
    directory.mkdir()
    write_script(
        directory / "codex",
        f"import json, os\njson.dump(dict(os.environ), open({str(recorded)!r}, 'w'))",
        interpreter=sys.executable,
    )
    path = {"PATH": f"{directory}{os.pathsep}{os.environ['PATH']}"}
    started = steward("root", "--agent", "codex", cwd=root, env={**(env or {}), **path})
    assert started.returncode == 0, started.stderr
    return {**json.loads(recorded.read_text()), "PATH": os.environ["PATH"]}


def chained(directory: Path, end: Path) -> Path:
    """The first of a chain of links in `directory`, each to the next, past the recursion limit, the last to
    `end`, which Python 3.11's `realpath` recurses through, one level per link."""
    links = [directory / f"link{each}" for each in range(sys.getrecursionlimit() + 100)]
    for link, to in zip(links, [*links[1:], end], strict=True):
        link.symlink_to(to)
    return links[0]


def steward(*args, cwd=None, env=None, stdin=None, text=True, timeout=TIMEOUT):
    """Run the launcher, as a user does; `env` adds to (or overrides) the test's environment (`run`). A
    `steward root` returns once the agent it exec'd and the watchers it armed for that agent have ended
    (`unbound`)."""
    execed = any(tuple(map(str, args[: len(command)])) == command for command in EXECED)
    argv = [CHECKOUT / "bin" / "steward", *args]
    result = run(argv, cwd, {**os.environ, **(env or {})}, stdin, text, timeout, execed)
    if args[:1] == ("root",):
        unbound(result.pid)
    return result


def run(argv, cwd, environ, stdin, text, timeout, execed=False):
    """`subprocess.run(argv, capture_output=True, ...)`'s result, with its process's `pid`, forked by the
    worker's server (`FORKS`) as exec would start it, or run by exec: when `execed`, where the server cannot
    run (`start_forks`), or when it sets what Python reads only as it starts otherwise than the server started
    with (`STARTUP`)."""
    if not execed and (control := _server(environ)):
        return _forked(control, argv, cwd, environ, stdin, text, timeout)
    given = subprocess.PIPE if stdin is not None else None
    pipes = {"stdin": given, "stdout": subprocess.PIPE, "stderr": subprocess.PIPE}
    with subprocess.Popen(argv, text=text, cwd=cwd, env=environ, **pipes) as child:
        try:
            stdout, stderr = child.communicate(stdin, timeout)
        except subprocess.TimeoutExpired:  # as run's: kill it, and its wait is the with's
            child.kill()
            raise
    result = subprocess.CompletedProcess(argv, child.returncode, stdout, stderr)
    result.pid = child.pid
    return result


# A test worker's fork-server of the launcher (`steward`): one Python that has imported steward and run
# nothing of it, so no cache, lock or descriptor of a command's reaches a child, and forks a child for each
# call. The child takes the call's stdin, stdout, stderr, cwd, whole environment, umask, resource limits,
# ignored signals and signal mask, closes every other descriptor and sets every other signal to its default,
# as an exec does, and runs bin/steward itself: a call costs a fork, not Python's start and
# steward's imports, some 60 ms of CPU each on CI's slowest runner, for most of a run's 4,000 calls (#441).
# Its reply is the child's PID, then its wait status once reaped; a byte from the caller, or the caller gone,
# SIGKILLs the child first.
FORKS = """
import atexit, codecs, gc, importlib, locale, os, pickle, pkgutil, resource, runpy, selectors, signal, socket
import sys, threading

launcher, control = sys.argv[1], socket.socket(fileno=int(sys.argv[2]))
sys.path[0] = os.path.dirname(launcher)  # as Python runs the launcher, never -c's '' for the cwd
sys.path.insert(0, os.path.dirname(sys.path[0]))
import steward

for module in pkgutil.iter_modules(steward.__path__):
    if module.name != "__main__":  # which runs a command
        importlib.import_module(f"steward.{module.name}")
# the parser every command makes before it reads its arguments, made here once: each child parses with its own
steward.cli.build_parser = lambda parser=steward.cli.build_parser(): parser
del sys.path[0]  # which the launcher inserts again
# the launcher's own test: under any other encoding it would exec itself, so the caller runs it by exec
encodings = (sys.getfilesystemencoding(), locale.getpreferredencoding(False))
utf8 = {codecs.lookup(each).name for each in encodings}
control.sendall(pickle.dumps((dict(os.environ), utf8 == {"utf-8"})))
gc.freeze()  # what it imported, which no collection of a child's walks, so no child copies its pages


def serve():
    woken, wake = os.pipe()
    os.set_blocking(wake, False)
    signal.set_wakeup_fd(wake)
    signal.signal(signal.SIGCHLD, lambda *_: None)
    children, selector = {}, selectors.DefaultSelector()
    selector.register(control, selectors.EVENT_READ)
    selector.register(woken, selectors.EVENT_READ)
    while True:
        for key, _ in selector.select():
            if key.fileobj is control:
                message, fds, _, _ = socket.recv_fds(control, 1 << 24, 5)
                if not message:  # the worker is gone
                    sys.exit()
                reply = socket.socket(fileno=fds[0])
                pid = os.fork()
                if pid == 0:
                    signal.set_wakeup_fd(-1)
                    selector.close()
                    for each in (control, reply, *children.values()):
                        each.close()
                    os.close(woken)
                    os.close(wake)
                    return pickle.loads(message), fds[1:]
                for fd in fds[1:]:
                    os.close(fd)
                reply.sendall(pid.to_bytes(8, "little"))
                children[pid] = reply
                selector.register(reply, selectors.EVENT_READ, pid)
            elif key.fileobj is woken:
                os.read(woken, 4096)
                while children and (reaped := os.waitpid(-1, os.WNOHANG))[0]:
                    reply = children.pop(reaped[0])
                    if reply.fileno() in selector.get_map():  # unless the caller is gone
                        selector.unregister(reply)
                    try:
                        reply.sendall(reaped[1].to_bytes(4, "little"))
                    except OSError:  # the caller is gone
                        pass
                    reply.close()
            elif key.data in children:
                if not key.fileobj.recv(1):
                    selector.unregister(key.fileobj)
                os.kill(key.data, signal.SIGKILL)


(args, environ, umask, limits, ignored, blocked), (stdin, stdout, stderr, cwd) = serve()
os.fchdir(cwd)
os.umask(umask)
for limit, values in limits:
    if resource.getrlimit(limit) != values:
        resource.setrlimit(limit, values)
# each signal as an exec'd Python's: ignored where the caller ignores it, but for SIGPIPE and SIGXFSZ, which
# Python ignores itself (and subprocess restores before the exec), its SIGINT handler, every other at default
for number in signal.valid_signals() - {signal.SIGKILL, signal.SIGSTOP}:
    if number in (signal.SIGPIPE, signal.SIGXFSZ) or ignored >> (number - 1) & 1:
        disposition = signal.SIG_IGN
    else:
        disposition = signal.default_int_handler if number == signal.SIGINT else signal.SIG_DFL
    if signal.getsignal(number) != disposition:
        signal.signal(number, disposition)
signal.pthread_sigmask(signal.SIG_SETMASK, {n for n in signal.valid_signals() if blocked >> (n - 1) & 1})
for target, fd in enumerate((stdin, stdout, stderr)):
    os.dup2(fd, target)
for fd in map(int, os.listdir("/proc/self/fd")):  # those open, where a range to the limit takes 60 ms
    if fd > 2:
        try:
            os.close(fd)
        except OSError:  # the listing's own
            pass
os.environ.clear()
for name, value in environ:
    os.environb[name] = value
sys.argv = list(map(os.fsdecode, args))
# Its end as Python's own, but for freeing every object it took over from the server, which copies each page
# the server holds (some 25 ms): the exit status SystemExit gives, an exception's traceback, threads joined,
# exit functions run, output flushed, and every object of its own that nothing holds freed, each sqlite
# connection closed too, which checkpoints its WAL (steward holds no resource in a module's globals); an
# interrupt that ends it, by the signal itself.
code, interrupted = 0, False
try:
    runpy.run_path(sys.argv[0], run_name="__main__")
except SystemExit as exit:
    if exit.code is None or isinstance(exit.code, int):
        code = exit.code or 0
    else:
        print(exit.code, file=sys.stderr)
        code = 1
except BaseException as error:
    sys.excepthook(type(error), error, error.__traceback__)
    code, interrupted = 1, isinstance(error, KeyboardInterrupt)
threading._shutdown()
atexit._run_exitfuncs()
for stream in (sys.stdout, sys.stderr):
    try:
        stream.flush()
    except OSError:
        code = 120
gc.collect()
if interrupted:
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    os.kill(os.getpid(), signal.SIGINT)
os._exit(130 if interrupted else code & 0xFF)  # as Python's, should the caller's mask block SIGINT
"""
# The commands whose process others find by its environment or command line in /proc, which a forked child
# shows as the server's: a lane's supervisor, which a retire identifies, the agent a secret command may leave,
# which a test's leak check finds by its HOME, and a watcher
EXECED = (("lane", "supervise"), ("secret",), ("watch",))
# What Python reads only as it starts, with every LC_* and PYTHON* variable: a call that sets any of them
# otherwise than the server started with runs the launcher by exec (`run`)
STARTUP = ("LANG", "LANGUAGE", "TZ")
LIMITS = [getattr(resource, name) for name in dir(resource) if name.startswith("RLIMIT_")]
# Once started: the server's control socket and the startup variables it started with, once it has proved
# itself; else None, so every call goes by exec
_forks = []


def _startup(environ):
    read = (name for name in environ if name in STARTUP or name.startswith(("LC_", "PYTHON")))
    return {name: environ[name] for name in read}


def start_forks(environ):
    """Start the worker's fork-server (`FORKS`), once, from `environ`'s startup variables: conftest's
    isolation calls it with the environment it leaves each test, so no variable it removes or sets makes a
    forked call differ from exec. The server is on only once it has proved itself: it started as an exec'd
    Python would (UTF-8, the same environment), and `steward --version` forked through it in `environ`
    answered as exec does. Any error or mismatch on the way, a host without /proc or AF_UNIX SOCK_SEQPACKET
    (macOS has neither) or a sandbox that denies send() as Codex's does, stops the server and records None,
    so every call goes by exec. Without HOME, so no test's leak check counts it its own, and without the
    user's site directory, which no test's HOME holds."""
    if _forks:
        return
    _forks.append(None)  # until the proof below holds
    started, launcher, server, ours = _startup(environ), CHECKOUT / "bin" / "steward", None, None
    try:
        ours, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        with theirs:
            server = subprocess.Popen(
                [sys.executable, "-s", "-c", FORKS, launcher, str(theirs.fileno())],
                pass_fds=[theirs.fileno()],
                env=started,
                cwd="/",
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
            )
        if pickle.loads(ours.recv(1 << 20)) == (started, True):
            proof = _forked(ours, [launcher, "--version"], "/", environ, None, True, TIMEOUT)
            if (proof.returncode, proof.stdout) == (0, f"steward {steward_version}\n"):
                _forks[0] = (ours, started)
                atexit.register(lambda: (ours.close(), server.wait(10)))
                return
    except Exception:  # of any type: whatever fails here, the server is only an optimisation
        pass
    if server is not None:
        server.kill()
        server.wait()
    if ours is not None:
        ours.close()


def _server(environ):
    """The control socket of the worker's fork-server when it runs a call in `environ` as an exec would: it
    proved itself, and with `environ`'s startup variables; else None."""
    if _forks and _forks[0] and _startup(environ) == _forks[0][1]:
        return _forks[0][0]
    return None


def _forked(control, argv, cwd, environ, stdin, text, timeout):
    """`subprocess.run(argv, capture_output=True, ...)`'s result, the call forked by the server at
    `control`."""
    args = [os.fsencode(arg) for arg in argv]
    env = [(os.fsencode(name), os.fsencode(value)) for name, value in environ.items()]
    if any(b"\0" in arg for arg in args) or any(b"\0" in name + value or b"=" in name for name, value in env):
        raise ValueError("embedded null byte")
    encoding = locale.getpreferredencoding(False)
    data = memoryview(stdin.encode(encoding) if text else stdin) if stdin is not None else None
    # the calling thread's umask, ignored signals and signal mask, as an exec'd child of it inherits them
    status = Path("/proc/thread-self/status").read_text().splitlines()
    state = {key: value.strip() for key, _, value in (line.partition(":") for line in status)}
    limits = [(limit, resource.getrlimit(limit)) for limit in LIMITS]
    process = (int(state["Umask"], 8), limits, int(state["SigIgn"], 16), int(state["SigBlk"], 16))
    where = os.open(cwd if cwd is not None else ".", os.O_RDONLY | os.O_DIRECTORY)
    reply, theirs = socket.socketpair()
    (out, out_end), (err, err_end) = os.pipe(), os.pipe()
    given, feed = os.pipe() if data is not None else (0, None)  # else the worker's own stdin, as run's
    try:
        fds = [theirs.fileno(), given, out_end, err_end, where]
        socket.send_fds(control, [pickle.dumps((args, env, *process))], fds)
    finally:
        for fd in (theirs.detach(), out_end, err_end, where, *([given] if feed is not None else [])):
            os.close(fd)
    said = {out: [], err: [], reply.fileno(): []}
    deadline = None if timeout is None else time.monotonic() + timeout
    with reply, selectors.DefaultSelector() as selector:
        for fd in said:
            selector.register(fd, selectors.EVENT_READ)
        if feed is not None:
            selector.register(feed, selectors.EVENT_WRITE)
        try:
            while selector.get_map():
                left = None if deadline is None else deadline - time.monotonic()
                if left is not None and left <= 0:
                    # as run's kill() and wait(): for the child's end, never for what else holds its output
                    with contextlib.suppress(BrokenPipeError, ConnectionResetError):  # reaped it already
                        reply.send(b"k")
                        while reply.recv(64):
                            pass
                    stdout, stderr = (b"".join(said[fd]) or None for fd in (out, err))
                    raise subprocess.TimeoutExpired(argv, timeout, stdout, stderr)
                for key, _ in selector.select(left):
                    if key.fd == feed:
                        try:  # what a writable pipe has room for, as communicate writes, so it never blocks
                            data = data[os.write(feed, data[: select.PIPE_BUF]) :]
                        except BrokenPipeError:  # it reads no more
                            data = data[:0]
                        if not data:
                            selector.unregister(feed)
                            os.close(feed)
                    elif chunk := os.read(key.fd, 65536):
                        said[key.fd].append(chunk)
                    else:
                        selector.unregister(key.fd)
        finally:
            for fd in (out, err):
                os.close(fd)
            if feed is not None and feed in selector.get_map():  # the call timed out
                os.close(feed)
    stdout, stderr, status = (b"".join(said[fd]) for fd in said)
    if len(status) != 12:
        raise RuntimeError(f"the fork-server ended before it reported {argv}")
    if text:
        stdout, stderr = (
            each.decode(encoding).replace("\r\n", "\n").replace("\r", "\n") for each in (stdout, stderr)
        )
    returncode = os.waitstatus_to_exitcode(int.from_bytes(status[8:], "little"))
    result = subprocess.CompletedProcess(argv, returncode, stdout, stderr)
    result.pid = int.from_bytes(status[:8], "little")
    return result


# What no template of a repository holds: git's sample hooks, which would be most of the files a row copies
SAMPLES = shutil.ignore_patterns("*.sample")


def initialised(root, made):
    """`root`, a freshly initialised project root: the worker's first `steward init --new` of its name (in
    `made`), copied and registered in the test's HOME."""
    template = made / "project" / root.name
    if template.exists():
        shutil.copytree(template, root, symlinks=True)
        register(root, os.environ)
    else:
        assert steward("init", "--new", str(root)).returncode == 0
        shutil.copytree(root, template, symlinks=True, ignore=SAMPLES)
    return root


@contextlib.contextmanager
def on_host(root, name):
    """Within it, `root` is the one of another machine, `name`: its `local/host-id`, which never syncs."""
    path = root / "local" / "host-id"
    own = path.read_text()
    path.write_text(f"{name}\n")
    try:
        yield
    finally:
        path.write_text(own)


def old_host_id():
    """The host id where steward kept it before #392, beside the registry."""
    old = registry_path(os.environ).with_name("host-id")
    old.parent.mkdir(parents=True, exist_ok=True)
    old.write_text("host-0123abcd\n")
    return old


@contextlib.contextmanager
def fed_after(fifo, seconds):
    """Once `seconds` pass, open `fifo` for writing again and again, so whatever still blocks reading it goes
    on: a test of a bound fails on its clock then, rather than hang."""
    stop = threading.Event()

    def feed():
        stop.wait(seconds)
        while not stop.wait(0.05):
            with contextlib.suppress(OSError):  # no reader just now
                os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))

    feeder = threading.Thread(target=feed, daemon=True)
    feeder.start()
    try:
        yield
    finally:
        stop.set()
        feeder.join()


# `steward` as bin/steward runs it (argv[3:]), its open-file limit lowered once, at the `argv[1]` ("call" or
# "return") of the function `argv[2]` (its module's name, then its qualified name), to the descriptors open
# then: the system refuses every later call that takes one with EMFILE, as at a real limit. It imports nothing
# of steward's first, so what steward has not loaded by then, it cannot load.
LIMITED = """
import os, resource, runpy, sys

event, where, sys.argv = sys.argv[1], sys.argv[2], sys.argv[3:]

def limited(frame, happened, arg):
    if happened == event and f"{frame.f_globals.get('__name__')}.{frame.f_code.co_qualname}" == where:
        sys.setprofile(None)
        free = os.dup(2)  # the lowest free descriptor, the one the next call would take
        os.close(free)
        resource.setrlimit(resource.RLIMIT_NOFILE, (free, resource.getrlimit(resource.RLIMIT_NOFILE)[1]))

sys.setprofile(limited)
runpy.run_path(sys.argv[0], run_name="__main__")
"""


def limited(event, where, *args, cwd=None, env=None):
    """`steward *args`, as `steward` runs it, at the open-file limit LIMITED sets at `event` of `where`."""
    return subprocess.run(
        [sys.executable, "-X", "utf8", "-c", LIMITED, event, where, CHECKOUT / "bin" / "steward", *args],
        capture_output=True,
        text=True,
        cwd=cwd,
        env={**os.environ, **(env or {})},
        timeout=TIMEOUT,
    )


# `bounded_call`'s script: `call`, steward's, with every git's heap bound at 64 MiB, printing what it raised.
BOUNDED_CALL = """
import os, sys
sys.path.insert(0, sys.argv.pop(1))
from pathlib import Path
from steward import gitfetch, gitrun, project
gitrun.GIT_MEMORY = 64 << 20
try:
    {call}
except Exception as error:
    print(f"{{type(error).__name__}}: {{error}}", end="")
"""


def bounded_call(call, *args):
    """What `call`, Python on `sys.argv[1:]` (`args`), raised, run in a Python of its own with the heap bound
    of every git of steward's at 64 MiB; "" when it raised nothing. `gitrun.bounded` sets that bound on the
    process that starts each git, for the start, and a test's own process, at some 80 MiB, would have its
    allocations refused there: a fresh one uses some 14 MiB."""
    script = BOUNDED_CALL.format(call=call)
    child = subprocess.run(
        [sys.executable, "-c", script, CHECKOUT, *map(str, args)],
        capture_output=True,
        text=True,
        timeout=TIMEOUT,
    )
    assert child.returncode == 0 and child.stderr == "", child.stderr
    return child.stdout


class Cut(BaseException):
    """A command cut off, by a crash or a kill, just before one of its writes: no handler of the command's
    catches it, so nothing after the cut runs, as nothing does after a kill."""


def cut(monkeypatch, owner, name, when=lambda *args, **kwargs: True):
    """Cut the command off at `owner`'s `name`, a write, at the first call of it that `when` holds for."""
    real = getattr(owner, name)

    def cutting(*args, **kwargs):
        if when(*args, **kwargs):
            raise Cut(name)
        return real(*args, **kwargs)

    monkeypatch.setattr(owner, name, cutting)


ME, PEER = "MEMEMEM-AAAAAAA", "PEERPEE-BBBBBBB"
KEY = "test-api-key"
# Below HOME, where each platform's Syncthing keeps its config.xml
SYNCTHING = {"darwin": "Library/Application Support/Syncthing", "linux": ".config/syncthing"}


ZONE = datetime.timezone(datetime.timedelta(hours=1))  # Syncthing names a time in its host's zone


class FakeSyncthing:
    """Syncthing's REST API as handoff asks it, on 127.0.0.1: one folder holding the lab, shared with PEER.
    It answers only a request that carries the API key, and records each one. Its index is the folder on disk,
    as a scan leaves it, but what `files` names by path in the folder: what its ignore patterns ignore
    (`ignored`), a directory with all below it, or what it holds only another device's copy of, as for a file
    a peer announced and this host ignores: an hour older (`older`), or of another size (`resized`). PEER
    shares the folder back as `remote` says (`remoteState`). `completion` is what each look at the completion
    after a scan answers in turn, its percentage and the items left, the last one again. `need` names, by path
    in the folder, what this device has yet to get from its peers, as `/rest/db/need` lists it, by pages.
    `browsed`, when set, is what each `/rest/db/browse` answers, as it is, after `slow` seconds, as on a busy
    host; `unscanned` the same until a scan ends, as a folder resumed answers from the index it kept across
    the pause. `/rest/db/status` counts the index, and what this device needs, one item more than this device
    has for each name of `need` and while `browsed` is set, as both hold another device's names. `held` is
    how this device holds the browsed one, as Syncthing v2.1.7 counts it: `deleted`, as a deleted record,
    which this device counts too, and still needs; `ignored`, as an ignored row at the other device's
    version, which this device neither counts nor needs. With `scan_fails` a scan answers HTTP 500. `unloaded`
    is why `/rest/db/ignores` says Syncthing cannot load the folder's `.stignore`, in its words. A folder
    POSTed is added to `folders`, and to `posted` with what its `.stignore` held then (None for none). A PATCH
    sets a folder's fields, by its ID, and adds to `patched` its ID, its `paused` and what the `.stignore`
    held then."""

    def __init__(self, home, folder):
        self.top, self.requests, self.completion, self.files, self.posted = folder, [], [(100.0, 0)], {}, []
        self.connected, self.remote, self.need, self.browsed, self.patched = True, "valid", [], None, []
        self.unscanned, self.scan_fails, self.slow, self.held, self.unloaded = None, False, 0.0, None, None
        self.folders = [
            {
                "id": "projects",
                "label": "Projects",
                "path": str(folder),
                "type": "sendreceive",
                "paused": False,
                "devices": [{"deviceID": ME}, {"deviceID": PEER}],
            }
        ]
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                self.answer()

            def do_POST(self):
                self.answer()

            def do_PATCH(self):
                self.answer()

            def answer(self):
                path, _, query = self.path.partition("?")
                fake.requests.append((self.command, path, dict(urllib.parse.parse_qsl(query))))
                if self.headers.get("X-API-Key") != KEY:
                    return self.send(403, b"forbidden")
                if self.command == "PATCH":  # one field of one folder, as Syncthing's `PATCH .../:id` does
                    id, fields = path.rpartition("/")[2], self.rfile.read(int(self.headers["Content-Length"]))
                    folder = next(f for f in fake.folders if f["id"] == urllib.parse.unquote(id))
                    folder.update(json.loads(fields))
                    ignores = Path(folder["path"]) / ".stignore"
                    held = ignores.read_text() if ignores.exists() else None
                    fake.patched.append((folder["id"], folder["paused"], held))
                    return self.send(200, b"")
                if path == "/rest/db/browse":
                    asked = dict(urllib.parse.parse_qsl(query))
                    tree = fake.tree(asked.get("prefix", ""), int(asked.get("levels", -1)))
                    time.sleep(fake.slow)
                    return self.send(200, fake.unscanned or fake.browsed or json.dumps(tree).encode())
                if path == "/rest/config/folders" and self.command == "POST":  # adds one, as Syncthing does
                    folder = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                    ignores = Path(folder["path"]) / ".stignore"
                    fake.posted.append((folder, ignores.read_bytes() if ignores.exists() else None))
                    fake.folders.append({"paused": False, **folder})
                    return self.send(200, b"")
                if path == "/rest/db/need":  # Syncthing's pages: progress, queued, rest, in that order
                    asked = dict(urllib.parse.parse_qsl(query))
                    page, per = int(asked.get("page", 1)), int(asked.get("perpage", 65536))
                    shown = [{"name": name} for name in fake.need[(page - 1) * per : page * per]]
                    body = {"progress": shown[:1], "queued": shown[1:2], "rest": shown[2:], "page": page}
                    return self.send(200, json.dumps(body | {"perpage": per}).encode())
                if path == "/rest/db/scan":
                    if fake.scan_fails:
                        return self.send(500, b"folder error")
                    fake.unscanned = None
                body = {
                    "/rest/system/status": {"myID": ME},
                    "/rest/config/folders": fake.folders,
                    "/rest/config/devices": [
                        {"deviceID": ME, "name": "here"},
                        {"deviceID": PEER, "name": "peer"},
                    ],
                    "/rest/system/connections": {"connections": {PEER: {"connected": fake.connected}}},
                    "/rest/db/scan": None,
                    "/rest/db/ignores": {"ignore": [], "expanded": [], "error": fake.unloaded},
                    "/rest/db/status": {
                        "localTotalItems": 4 + (fake.held == "deleted"),
                        "globalTotalItems": 4 + len(fake.need) + (fake.browsed is not None),
                        "needTotalItems": (
                            len(fake.need) + (fake.browsed is not None) - (fake.held == "ignored")
                        ),
                    },
                    "/rest/db/completion": {
                        "completion": fake.completion[0][0],
                        "globalBytes": 4096,
                        "globalItems": 4,
                        "needBytes": 0,
                        "needDeletes": 0,
                        "needItems": fake.completion[0][1],
                        "remoteState": fake.remote,
                        "sequence": 42,
                    },
                }[path]
                scanned = fake.asked("/rest/db/scan")
                if path == "/rest/db/completion" and scanned and len(fake.completion) > 1:
                    fake.completion.pop(0)
                self.send(200, b"" if body is None else json.dumps(body).encode())

            def send(self, code, body):
                self.send_response(code)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        # Polled each 0.05 s, so its shutdown at each row's end waits that long, not serve_forever's 0.5 s
        self.thread = threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True)
        self.thread.start()
        self.configure(home, f"127.0.0.1:{self.server.server_address[1]}")

    def configure(self, home, address):
        self.config = home / SYNCTHING[sys.platform] / "config.xml"
        self.config.parent.mkdir(parents=True, exist_ok=True)
        gui = f'<gui enabled="true" tls="false"><address>{address}</address><apikey>{KEY}</apikey></gui>'
        self.config.write_text(f"<configuration>{gui}</configuration>\n")

    def tree(self, prefix, levels=-1):
        """What Syncthing (v2.1) answers `/rest/db/browse` for `prefix`: its index below it, each entry with
        its size and modification time, to the nanosecond, in its zone, and a directory's children, `levels`
        deep below the first (every level for -1)."""
        entries, top = [], self.top / prefix
        if any(
            self.files.get(above.as_posix()) == "ignored" for above in (Path(prefix), *Path(prefix).parents)
        ):
            return []
        for path in sorted(top.iterdir()) if top.is_dir() else []:
            name = path.relative_to(self.top).as_posix()
            if self.files.get(name) == "ignored":
                continue
            size, ns = path.stat().st_size, path.stat().st_mtime_ns
            size += self.files.get(name) == "resized"
            ns -= 3600 * 10**9 * (self.files.get(name) == "older")
            stamp = datetime.datetime.fromtimestamp(ns // 10**9, ZONE).isoformat()
            fraction = f".{ns % 10**9:09d}".rstrip("0").rstrip(".")
            entry = {"name": path.name, "modTime": f"{stamp[:19]}{fraction}{stamp[19:]}", "size": size}
            entry["type"] = f"FILE_INFO_TYPE_{'DIRECTORY' if path.is_dir() else 'FILE'}"
            entries.append(entry)
            if path.is_dir() and levels != 0 and (children := self.tree(name, levels - 1)):
                entry["children"] = children
        return entries

    def asked(self, path):
        return [query for _, each, query in self.requests if each == path]


T0 = "2026-10-16T10:00:00Z"
LATER = {"STEWARD_CLOCK": "2026-10-16T11:00:00Z"}  # an hour on: past every stall and unpushed threshold


def masked(line):
    return re.sub(r"\bd_\w+", "d_*", line)


def report(root, lane, kind, data, clock=T0):
    lanes.append(root, lane, kind, data, {**os.environ, "STEWARD_CLOCK": clock}, by=lanes.actor(lane))


def logged(root, kind):
    lines = steward("log", "--json", "--kind", kind, cwd=root).stdout.splitlines()
    return [json.loads(line) for line in lines]


def expect(root, *args, clock=T0):
    result = steward("expect", "add", *args, cwd=root, env={"STEWARD_CLOCK": clock})
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


NEED = (
    "--need",
    "the archive bucket's key",
    "--why",
    "the nightly backup",
    "--step",
    "`steward secret set k`",
)
REMINDER = "the archive bucket's key: `steward secret set k`"


def owner_request(root, *check):
    result = steward("owner", "request", *NEED, *check, cwd=root, env={"STEWARD_CLOCK": T0})
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def forge(root, kind, *forged):
    """`kind` lines of lane_1 a peer host's log holds after every line this host wrote, as a lane may write
    them: each `(ts, data)`, at a clock a minute past this host's, within the day it may run ahead."""
    lines, hlc = [], str(Hlc(int(time.time() * 1000) + 60_000, 0))
    for ts, data in forged:
        line = {"v": 1, "id": events.ulid(0), "ts": ts, "hlc": hlc, "host": "peer-0001"}
        line |= {"epoch": 0, "actor": "lane:lane_1", "kind": kind, "subject": "lane:lane_1"}
        lines.append(json.dumps({**line, "data": data}) + "\n")
    (peer := root / "state" / "log" / "peer-0001").mkdir(exist_ok=True)
    with (peer / "2026-10-16.jsonl").open("a") as log:
        log.write("".join(lines))


def planted(root):
    """The blob store, made a link as a lane may make it, which steward refuses to use (#274)."""
    store = root / "state" / "blobs"
    store.rename(store.with_name("elsewhere"))
    store.symlink_to("elsewhere")
    return store
