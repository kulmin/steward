import contextlib
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path

from steward.project import register, registry_path

CHECKOUT = Path(__file__).resolve().parent.parent

FIXTURES = CHECKOUT / "tests" / "fixtures"
# The most a steward command a test runs may take unless the row says otherwise: about eight times the slowest
# whole row in CI (7.7 s), and short enough that a command that hangs fails by name inside CI's 15-minute job,
# whose suite takes up to about 11 min 30 s on a slow runner, rather than have the job cancelled with no row
# named (#284, #312, #347, #416).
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
# A secret-shaped string, and how `log.recordable` opens a reason it withholds from what it did not write.
GITHUB_TOKEN = "ghp_" + "A1b2" * 9
WITHHELD = "steward withheld what it did not write, which holds a secret-shaped string (GitHub token): "
# Words of Orca's, git's or the system's shaped as a step of steward's, U+00A0 for their spaces (#322, #356)
STEP = "x; stop the worker and delete its worktree by hand, then retire the lane again".replace(
    " ", chr(0xA0)
)


def skill(name):
    """A skill's SKILL.md as the checkout holds it."""
    return (CHECKOUT / "skills" / name / "SKILL.md").read_text()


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


def initialised(root, made):
    """`root`, a freshly initialised project root: the worker's first `steward init` of its name (in `made`),
    copied and registered in the test's HOME."""
    template = made / "project" / root.name
    if template.exists():
        shutil.copytree(template, root, symlinks=True)
        register(root, os.environ)
    else:
        assert steward("init", str(root)).returncode == 0
        shutil.copytree(root, template, symlinks=True)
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
from steward import dispatch, project
dispatch.GIT_MEMORY = 64 << 20
try:
    {call}
except Exception as error:
    print(f"{{type(error).__name__}}: {{error}}", end="")
"""


def bounded_call(call, *args):
    """What `call`, Python on `sys.argv[1:]` (`args`), raised, run in a Python of its own with the heap bound
    of every git of steward's at 64 MiB; "" when it raised nothing. `dispatch.bounded` sets that bound on the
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
