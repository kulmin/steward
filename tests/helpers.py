"""Running steward as a user does (`steward`): its launcher, from the checkout (`CHECKOUT`), forked by the
worker's fork-server (`FORKS`, `start_forks`) or run by exec, within the time a command may take (`TIMEOUT`),
and the waits on what it starts (`soon`, `unbound`)."""

import atexit
import contextlib
import locale
import os
import pickle
import re
import resource
import select
import selectors
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

from steward import __version__ as steward_version
from steward.process import start_time

CHECKOUT = Path(__file__).resolve().parent.parent


# The most a steward command a test runs may take unless the row says otherwise: about eight times the slowest
# whole row in CI (7.7 s), and short enough that a command that hangs fails by name inside CI's 20-minute job,
# whose suite takes up to about 15 min on a slow runner, rather than have the job cancelled with no row
# named (#284, #312, #347, #416, #591).
TIMEOUT = 60
PS = shutil.which("ps")  # the host's, never a fake a test puts first on PATH


def soon(condition, what, timeout=TIMEOUT):
    """Wait on the event `condition` says has happened, never on a span of time: `timeout`, which only a hang
    reaches, fails naming `what` (#561)."""
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, f"no {what} within {timeout} s"
        time.sleep(0.05)


def command_lines():
    """Every process's pid and command line, by ps, as macOS has no /proc."""
    return subprocess.check_output([PS, "-A", "-ww", "-o", "pid=,args="], text=True)


def unbound(pid):
    """Wait until no process is bound to the root `pid`, which has ended: the watchers `steward root` or
    `steward adopt` armed for it (`--parent`, `--wake`), each of which ends within a tick of its root, so none
    is left to the leak check's grace (#653, #659). Each found is waited for by its pid: a list of every
    process costs too much CPU for each look."""
    bound = re.compile(rf"(?m)^ *(\d+) .* --(?:parent|wake) {pid}(?!\S)")
    while found := bound.findall(command_lines()):
        for watcher in map(int, found):
            soon(lambda watcher=watcher: start_time(watcher) is None, f"end of {pid}'s watchers")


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
# which a test's leak check finds by its HOME, and a watcher. And the one that parses a second command line,
# where the server's child has one parser
EXECED = (("lane", "supervise"), ("secret",), ("watch",), ("hosted",))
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
