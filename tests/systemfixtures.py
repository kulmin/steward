"""What a test makes of the system it runs on: an executable script (`write_script`), what its disk or
platform lacks (`needs`, `folds`), a Mac's unix socket (`MacSocket`), a chain of links (`chained`), the host's
memory (`set_memory`), a signal to the test's own main thread (`signal_self`) or one that comes as its handler
changes (`strike_as_handlers_change`), a FIFO fed after a while (`fed_after`), steward at the open-file limit
(`limited`) or under git's heap bound (`bounded_call`), and a command cut off as by a crash (`cut`)."""

import _signal
import _thread
import contextlib
import ctypes
import errno
import functools
import operator
import os
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

import pytest
from helpers import CHECKOUT, TIMEOUT


def set_memory(available, total=65536):
    """The memory, in MiB, of the host the test's steward runs on."""
    counts = f"MemTotal: {total * 1024} kB\nMemFree: 1024 kB\nMemAvailable: {available * 1024} kB\n"
    Path(os.environ["STEWARD_MEMINFO"]).write_text(counts)


def strike_as_handlers_change(patch=setattr):
    """From now on, a change by `signal.signal` to a handler Python cannot call (SIG_IGN, SIG_DFL) gets its
    signal at the one moment that tells: past the look for noted signals `signal.signal` takes first, before
    the change. That look runs the handler of a SIGWINCH noted right before, which sends it: one numbered
    above, as the look goes by number, so what it sends is only noted for the next. All of it is C
    code (`_signal`, under `signal`'s wrapper), as Python code in between would run what was noted."""
    send = ctypes.CDLL(None)["raise"]  # to the calling thread, as Ctrl-C reaches steward's only one
    send.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.py_object)  # the last two: a handler's own
    change = signal.signal

    def struck(number, handler):
        if callable(handler):
            return change(number, handler)
        change(signal.SIGWINCH, functools.partial(send, number))
        note = functools.partial(_thread.interrupt_main, signal.SIGWINCH)
        return list(map(operator.call, (note, functools.partial(_signal.signal, number, int(handler)))))[1]

    patch(signal, "signal", struck)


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


def signal_self(number):
    """Send the signal `number` to the main thread, whose handler must see it at once, as a stop reaches a
    process with one thread: pytest-xdist's worker has another, which may take one sent to the process, and
    the handler runs late then (#602, #641)."""
    signal.pthread_kill(threading.main_thread().ident, number)


def chained(directory: Path, end: Path) -> Path:
    """The first of a chain of links in `directory`, each to the next, past the recursion limit, the last to
    `end`, which Python 3.11's `realpath` recurses through, one level per link."""
    links = [directory / f"link{each}" for each in range(sys.getrecursionlimit() + 100)]
    for link, to in zip(links, [*links[1:], end], strict=True):
        link.symlink_to(to)
    return links[0]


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


# `bounded_call`'s script: `call`, steward's, its own heap bound at 1 GiB and every git's at 64 MiB, printing
# what it raised.
BOUNDED_CALL = """
import os, resource, sys
resource.setrlimit(resource.RLIMIT_DATA, (1 << 30, resource.getrlimit(resource.RLIMIT_DATA)[1]))
sys.path.insert(0, sys.argv.pop(1))
from pathlib import Path
from steward import gitfetch, gitrun, owngit, project
gitrun.GIT_MEMORY = 64 << 20
try:
    {call}
except Exception as error:
    print(f"{{type(error).__name__}}: {{error}}", end="")
"""


def bounded_call(call, *args):
    """What `call`, Python on `sys.argv[1:]` (`args`), raised, run in a Python of its own whose heap is bound
    at 1 GiB, and every git of steward's at 64 MiB; "" when it raised nothing. So neither steward's own Python
    nor a git it starts can take the host's memory. `gitrun.bounded` sets the gits' bound on the process that
    starts each git, for the start, and a test's own process, at some 80 MiB, would have its allocations
    refused there: a fresh one uses some 14 MiB."""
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
