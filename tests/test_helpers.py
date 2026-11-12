import contextlib
import os
import signal
import subprocess
import sys
import time

import pytest
from helpers import _forked, _server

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


def call(way, script, *args, stdin=None, timeout):
    """`script` run as `helpers.steward` runs a call, forked by the worker's server or by exec."""
    if way == "exec":
        return subprocess.run(
            [sys.executable, script, *args], capture_output=True, input=stdin, timeout=timeout
        )
    control = _server(dict(os.environ))
    assert control is not None
    return _forked(control, [script, *args], None, dict(os.environ), stdin, False, timeout)


@pytest.mark.parametrize("way", ["fork", "exec"])
@pytest.mark.parametrize("ends", ["hangs", "exits"])
def test_a_call_whose_child_holds_its_output_times_out_on_time(way, ends, tmp_path):
    script, pid = tmp_path / "leaves.py", tmp_path / "pid"
    script.write_text(LEAVES)
    started = time.monotonic()
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            call(way, script, pid, ends, timeout=3)
        assert time.monotonic() - started < 15
    finally:
        with contextlib.suppress(ProcessLookupError):  # it ended already
            os.kill(int(pid.read_text()), signal.SIGKILL)


@pytest.mark.parametrize("way", ["fork", "exec"])
def test_a_call_that_writes_before_it_reads_all_its_stdin_gets_it_all(way, tmp_path):
    script = tmp_path / "feeds.py"
    script.write_text(FEEDS)
    done = call(way, script, stdin=b"y" * 300_000, timeout=5)
    assert (done.returncode, done.stdout) == (0, b"x" * 300_000 + b"300000")
