import contextlib
import json
import os
import resource
import signal
import subprocess
import sys
import time

import pytest
from helpers import _server, run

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


def forked(script, *args, stdin=None, timeout):
    """`script` run as `helpers.steward` runs a call, forked by the worker's server."""
    environ = dict(os.environ)
    assert _server(environ) is not None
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
    assert _server(environ) is not None  # started before the change, which it then cannot have inherited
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
