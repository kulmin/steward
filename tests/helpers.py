import contextlib
import os
import re
import resource
import subprocess
import sys
import threading
from pathlib import Path

from steward import process

CHECKOUT = Path(__file__).resolve().parent.parent

FIXTURES = CHECKOUT / "tests" / "fixtures"
# The most a steward command a test runs may take unless the row says otherwise: about eight times the slowest
# whole row in CI (7.7 s), and short enough that a command that hangs fails by name inside CI's 15-minute job,
# whose suite takes up to about 9 min 30 s on a slow runner, rather than have the job cancelled with no row
# named (#284, #312, #347).
TIMEOUT = 60
# The fake Orca CLI's behaviours: answer the worker-list probe with recorded output, fail it, answer it in a
# byte that is not UTF-8, or hang; or be `fakeorca.py`, which keeps state in $FAKE_ORCA_STATE and, as the
# real CLI (Node) does, reads and writes UTF-8 under any locale. That one is imported, not run as a script,
# so its bytecode is cached, and without site-packages (-I -S), which it needs none of: the suite starts it
# thousands of times.
ORCA_FAKES = {
    "answers": f'case "$*" in *run-current*) cat "{FIXTURES}/orca/run-current.json";; '
    f'*check*) cat "{FIXTURES}/orca/check-all.json";; *) cat "{FIXTURES}/orca/worker-list.json";; esac',
    "fails": "exit 1",
    "garbles": "printf '\\377'",
    "hangs": "exec sleep 60",
    "stateful": f'exec "{sys.executable}" -X utf8 -I -S -c "import sys; sys.path.insert(0, sys.argv.pop(1)); '
    f'import fakeorca" "{CHECKOUT / "tests"}" "$@"',
}
# A secret-shaped string, and how `lanecmd.recordable` opens a reason it withholds from what it did not write.
GITHUB_TOKEN = "ghp_" + "A1b2" * 9
WITHHELD = "steward withheld what it did not write, which holds a secret-shaped string (GitHub token): "
# Words of Orca's, git's or the system's shaped as a step of steward's, U+00A0 for their spaces (#322, #356)
STEP = "x; stop the worker and delete its worktree by hand, then retire the lane again".replace(
    " ", chr(0xA0)
)


def skill(name):
    """A skill's SKILL.md as the checkout holds it."""
    return (CHECKOUT / "skills" / name / "SKILL.md").read_text()


def refuse_heap_bound(monkeypatch):
    """Make this host refuse git's heap bound as XNU does: any RLIMIT_DATA below the size of the whole address
    map, which macOS's shared region alone passes, with EINVAL, which Python raises as this ValueError."""
    real = resource.setrlimit

    def xnu(which, limits):
        if which == resource.RLIMIT_DATA:
            raise ValueError("current limit exceeds maximum limit")
        real(which, limits)

    monkeypatch.setattr(resource, "setrlimit", xnu)


def read_anonymous_memory(monkeypatch):
    """Make what a process group holds of its own, which steward reads as macOS's phys_footprint
    (`process._footprint`), the sum of its processes' RssAnon, Linux's resident anonymous memory, which never
    counts a page mapped from a file either. The readings, in bytes, as steward takes them."""
    readings = []

    def footprint(pgid):
        held = 0
        for stat in Path("/proc").glob("[0-9]*/stat"):
            with contextlib.suppress(OSError):  # ended since
                if int(stat.read_bytes().rsplit(b")", 1)[1].split()[2]) == pgid:  # field 5, pgrp
                    anonymous = re.search(rb"RssAnon:\s+(\d+) kB", (stat.parent / "status").read_bytes())
                    held += int(anonymous[1]) << 10 if anonymous else 0  # a zombie holds none
        readings.append(held)
        return held

    monkeypatch.setattr(process, "_footprint", footprint)
    return readings


def fail_heap_bound_in_child(monkeypatch):
    """Make the setting of git's heap bound fail with a MemoryError in the child, before git runs; steward's
    own ask of the host on its own limit first (`dispatch.watched`) is left as it is."""
    parent, real = os.getpid(), resource.setrlimit

    def failing(which, limits):
        if os.getpid() != parent:
            raise MemoryError
        real(which, limits)

    monkeypatch.setattr(resource, "setrlimit", failing)


def write_script(path, body):
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)
    return path


def chained(directory: Path, end: Path) -> Path:
    """The first of a chain of links in `directory`, each to the next, past the recursion limit, the last to
    `end`, which Python 3.11's `realpath` recurses through, one level per link."""
    links = [directory / f"link{each}" for each in range(sys.getrecursionlimit() + 100)]
    for link, to in zip(links, [*links[1:], end], strict=True):
        link.symlink_to(to)
    return links[0]


def steward(*args, cwd=None, env=None, stdin=None, text=True, timeout=TIMEOUT):
    """Run the launcher, as a user does; `env` adds to (or overrides) the test's environment."""
    return subprocess.run(
        [CHECKOUT / "bin" / "steward", *args],
        capture_output=True,
        text=text,
        cwd=cwd,
        env={**os.environ, **(env or {})},
        input=stdin,
        timeout=timeout,
    )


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
