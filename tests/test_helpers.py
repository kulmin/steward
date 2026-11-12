import contextlib
import errno
import json
import os
import resource
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import helpers
import pytest
from helpers import CHECKOUT, _server, run, start_forks, steward

# A call that leaves a child of its own holding its output, then hangs or exits
LEAVES = """
import pathlib, subprocess, sys, time
pathlib.Path(sys.argv[1]).write_text(str(subprocess.Popen(["sleep", "20"]).pid))
if sys.argv[2] == "hangs":
    time.sleep(20)
"""
# A call that reads 4 KiB of its stdin, writes more than a pipe holds, then reads the rest; the alarm ends it
# if its caller is still stuck writing that stdin
FEEDS = """
import os, signal, sys
signal.alarm(10)
head = os.read(0, 4096)
sys.stdout.buffer.write(b"x" * 300_000)
sys.stdout.buffer.flush()
print(len(head + sys.stdin.buffer.read()), end="")
"""
# A call that prints the state it started in: what an exec'd child inherits, and what Python makes of it
PROBE = """
import json, locale, os, resource, signal, sys
status = {key: value.strip() for key, _, value in (line.partition(":") for line in open("/proc/self/status"))}
print(json.dumps({
    "environ": dict(os.environ),
    "cwd": os.getcwd(),
    "status": [status[key] for key in ("Umask", "SigIgn", "SigBlk", "SigCgt")],
    "handlers": [repr(signal.getsignal(number)) for number in sorted(signal.valid_signals())],
    "limits": [resource.getrlimit(getattr(resource, name)) for name in dir(resource) if "RLIMIT_" in name],
    "fds": sorted(os.listdir("/dev/fd")),
    "stdin": [os.fstat(0).st_dev, os.fstat(0).st_ino],
    "locale": [
        locale.setlocale(locale.LC_ALL),
        sys.flags.utf8_mode,
        sys.getfilesystemencoding(),
        locale.getpreferredencoding(False),
        sys.stdout.encoding,
    ],
}))
"""
# The server's sends refused, as seccomp refuses send() and sendto() in Codex's default, network-off sandbox
DENIED = """
import socket
def denied(*args):
    raise PermissionError(1, "Operation not permitted")
socket.socket.send = socket.socket.sendall = denied
"""


def forking(environ):
    """Asserts the worker's server forks a call in `environ`; skips the row where the host cannot run one."""
    if helpers._forks == [None]:
        pytest.skip("the fork-server failed its proof on this host, so every call goes by exec")
    assert _server(environ) is not None


def forked(script, *args, stdin=None, timeout):
    """`script` run as `helpers.steward` runs a call, forked by the worker's server."""
    environ = dict(os.environ)
    forking(environ)
    return run([script, *args], None, environ, stdin, False, timeout)


@pytest.mark.parametrize("ends", ["hangs", "exits"])
def test_a_call_whose_child_holds_its_output_times_out_on_time(ends, tmp_path):
    script, pid = tmp_path / "leaves.py", tmp_path / "pid"
    script.write_text(LEAVES)
    started = time.monotonic()
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            forked(script, pid, ends, timeout=3)
        assert time.monotonic() - started < 15
    finally:
        with contextlib.suppress(FileNotFoundError, ProcessLookupError):  # never started, or ended already
            os.kill(int(pid.read_text()), signal.SIGKILL)


def test_a_call_that_writes_before_it_reads_all_its_stdin_gets_it_all(tmp_path):
    script = tmp_path / "feeds.py"
    script.write_text(FEEDS)
    done = forked(script, stdin=b"y" * 300_000, timeout=5)
    assert (done.returncode, done.stdout) == (0, b"x" * 300_000 + b"300000")


@pytest.mark.parametrize(
    "change", ["environment", "locale", "ignored signal", "blocked signal", "umask", "cwd", "limit"]
)
def test_a_call_starts_in_the_state_an_exec_of_it_would(change, tmp_path):
    # A forked call starts as an exec'd child of the test would, with what the test changed before it; one
    # whose state the server cannot give it, the locale Python read as it started, goes by exec.
    probe = tmp_path / "probe.py"
    probe.write_text(f"#!{sys.executable}\n{PROBE}")
    probe.chmod(0o755)
    environ, cwd = dict(os.environ), None
    forking(environ)  # started before the change, which it then cannot have inherited
    with contextlib.ExitStack() as undo:
        if change == "environment":
            environ["PARITY"] = "set"
        elif change == "locale":
            environ["LC_ALL"] = "C"
        elif change == "ignored signal":
            undo.callback(signal.signal, signal.SIGTERM, signal.signal(signal.SIGTERM, signal.SIG_IGN))
        elif change == "blocked signal":
            blocked = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGUSR1})
            undo.callback(signal.pthread_sigmask, signal.SIG_SETMASK, blocked)
        elif change == "umask":
            undo.callback(os.umask, os.umask(0o077))
        elif change == "cwd":
            cwd = tmp_path
        else:
            soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
            resource.setrlimit(resource.RLIMIT_NOFILE, (soft - 1, hard))
            undo.callback(resource.setrlimit, resource.RLIMIT_NOFILE, (soft, hard))
        got = run([probe], cwd, environ, None, True, 10)
        execed = subprocess.run([probe], capture_output=True, text=True, cwd=cwd, env=environ, timeout=10)
    assert (got.returncode, execed.returncode) == (0, 0), got.stderr + execed.stderr
    assert json.loads(got.stdout) == json.loads(execed.stdout)


@pytest.mark.parametrize("lacks", ["/proc", "SOCK_SEQPACKET", "send"])
def test_a_host_that_lacks_what_the_fork_server_needs_runs_each_call_by_exec(lacks, monkeypatch, tmp_path):
    # macOS has neither /proc nor SOCK_SEQPACKET, and steward supports it: there, in a sandbox without /proc
    # and in one that denies send(), the server fails its proof, and each call goes by exec
    if lacks == "send":
        monkeypatch.setattr(helpers, "FORKS", DENIED + helpers.FORKS)
    elif lacks == "/proc":
        read = Path.read_text

        def unmounted(path, *args, **kwargs):
            if str(path).startswith("/proc/"):
                raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), str(path))
            return read(path, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", unmounted)
    else:
        pair = socket.socketpair

        def refused(family=None, type=socket.SOCK_STREAM, proto=0):
            if type == socket.SOCK_SEQPACKET:
                raise OSError(errno.EPROTONOSUPPORT, os.strerror(errno.EPROTONOSUPPORT))
            return pair(family, type, proto)

        monkeypatch.setattr(socket, "socketpair", refused)
    monkeypatch.setattr(helpers, "_forks", [])  # the worker's first row on such a host
    start_forks(os.environ)
    probe = tmp_path / "parent.py"
    probe.write_text(f"#!{sys.executable}\nimport os\nprint(os.getppid())")
    probe.chmod(0o755)
    assert run([probe], None, dict(os.environ), None, True, 10).stdout == f"{os.getpid()}\n"
    assert steward("--version").returncode == 0


def test_a_startup_variable_the_isolation_removes_leaves_each_call_forked(tmp_path):
    # A test runner may set PYTHON_COLORS, which conftest removes from every row: the server starts from the
    # environment the isolation leaves, so a row's calls still fork, and as exec would start them
    forking(dict(os.environ))  # the nested run's row skips where this one would
    row = f"{__file__}::test_a_call_starts_in_the_state_an_exec_of_it_would[environment]"
    inner = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-n0", f"--basetemp={tmp_path}/in", row],
        capture_output=True,
        text=True,
        cwd=CHECKOUT,
        env={**os.environ, "PYTHON_COLORS": "0"},
        timeout=60,
    )
    assert " 1 passed " in inner.stdout, inner.stdout + inner.stderr
