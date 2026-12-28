import contextlib
import os
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import warnings
from pathlib import Path

import pytest
from fakesyncthing import FakeSyncthing
from faketools import ORCA_FAKES
from helpers import CHECKOUT, start_forks
from lanefixtures import WAIT, orca_lab, plain_lab
from rootfixtures import initialised
from systemfixtures import folds, set_memory, strike_as_handlers_change, write_script

from steward import process
from steward.orcacoordinator import MULTIPLEXERS


@pytest.fixture(autouse=True)
def isolated_env(tmp_path, monkeypatch):
    """Point HOME and XDG_* at a temporary directory, give the test a private tmux server and drop inherited
    steward, Orca, agent, git and multiplexer variables. Fails the test for any process it left running, and
    kills it; where there is no /proc to scan, warns that it did not check."""
    # Each signal's handler, which what a test runs in-process sets: `cli.main` its SIGINT, SIGTERM and
    # SIGHUP, a watcher its stop's, `secret run` the SIGPIPE and SIGXFSZ it resets before its exec; a later
    # test would outlive a stop, or die of a write to a closed pipe. None is one Python did not install.
    handlers = {number: signal.getsignal(number) for number in signal.valid_signals()}
    home = tmp_path / "home"
    home.mkdir()
    # No git a test runs starts a detached `git maintenance run --auto`, which writes into a .git while the
    # test may be removing it. Dropping inherited `GIT_*` below keeps any GIT_CONFIG_* from overriding this.
    # And no test reaches GitHub for steward's own repository, as the `steward watch tool` a root arms would
    # where the suite runs in the installed checkout: it would pull that and run its install
    (home / ".gitconfig").write_text(
        "[maintenance]\n\tauto = false\n"
        '[url "file:///nowhere/"]\n\tinsteadOf = https://github.com/kulmin/\n'
        "\tinsteadOf = git@github.com:kulmin/steward\n"
    )
    # The owner's Codex login, which every Codex steward runs links to and needs (`codexhome.link_login`)
    (home / ".codex").mkdir()
    (home / ".codex" / "auth.json").write_text('{"tokens": "the owner\'s"}')
    monkeypatch.setenv("HOME", str(home))
    for name, sub in [
        ("XDG_CONFIG_HOME", ".config"),
        ("XDG_CACHE_HOME", ".cache"),
        ("XDG_DATA_HOME", ".local/share"),
        ("XDG_STATE_HOME", ".local/state"),
    ]:
        monkeypatch.setenv(name, str(home / sub))
    for name in list(os.environ):
        if name.startswith(("STEWARD_", "ORCA_", "CLAUDE", "CODEX_", "GIT_")):
            monkeypatch.delenv(name)
    # Orca's own directory for its CLI, where steward looks on a Mac, or in a test that fakes one (#610): its
    # `orca` is the fakes' `orca-ide`, never the owner's Orca.app. The bare `orca` on PATH stays the trap
    orca_bin = tmp_path / "orca-bin"
    orca_bin.mkdir()
    (orca_bin / "orca").symlink_to(tmp_path / "bin" / "orca-ide")
    monkeypatch.setenv("ORCA_CLI_BIN_DIR", str(orca_bin))
    # The list of mounts of the system this host is not, for a test that fakes it: nothing is mounted (#855)
    mac = sys.platform == "darwin"
    mounts, empty = ("MOUNTINFO", os.devnull) if mac else ("MOUNT", shutil.which("true"))
    monkeypatch.setattr(f"steward.filesystem.{mounts}", empty)
    for name in ["PYTHON_COLORS", "TERM_PROGRAM", *MULTIPLEXERS]:  # nor a runner's terminal or tmux
        monkeypatch.delenv(name, raising=False)
    # No test reaches the owner's session bus or OS keyring (#447): no login for an agent the keyring starts,
    # unless a row gives one, and a bus that is nowhere
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", f"unix:path={home}/no-bus")
    # Claude Code's temp root, whose directory for a lane's worktree a retire deletes, never the host's (#427)
    monkeypatch.setenv("CLAUDE_CODE_TMPDIR", str(tmp_path / "agent-tmp"))
    # A private tmux server per test, never the owner's. Its socket lives under a short directory of its own:
    # under tmp_path, a deep TMPDIR or basetemp pushes it past the 108-byte limit of a unix socket path. Its
    # name is short, as a Mac's /tmp is /private/tmp, for the 30-byte roots plainfixtures makes in it.
    tmux_tmpdir = tempfile.mkdtemp(prefix="st-", dir="/tmp")
    monkeypatch.setenv("TMUX_TMPDIR", tmux_tmpdir)
    # The shell of its panes, never the owner's login shell: a zsh with no startup file in HOME asks a new
    # user's questions first, which take the first key a row types (#815)
    monkeypatch.setenv("SHELL", "/bin/sh")
    monkeypatch.setenv("NO_COLOR", "1")
    # A host with room for every lane a test starts, whatever the one the suite runs on has (#595)
    monkeypatch.setenv("STEWARD_MEMINFO", str(tmp_path / "meminfo"))
    set_memory(60000)
    start_forks(os.environ)  # at the worker's first row, from the environment as isolated
    before = set(os.listdir("/proc")) if Path("/proc").is_dir() else set()
    yield home
    for number, handler in handlers.items():
        if handler is not None and signal.getsignal(number) != handler:
            signal.signal(number, handler)
    if not Path("/proc").is_dir():
        shutil.rmtree(tmux_tmpdir)
        warnings.warn(f"no leak check on {sys.platform}: it scans /proc, which is not there", stacklevel=1)
        return
    # Everything the test started carries its HOME, however it was started: a supervisor, an agent, the tmux
    # server. Its fixtures stopped what they know of; whatever still runs after a short grace has leaked.
    deadline = time.monotonic() + 2
    while (left := running_with(f"HOME={home}", before)) and time.monotonic() < deadline:
        time.sleep(0.05)
    leaked = dict(left)
    for _ in range(100):  # a leak that keeps forking: kill and rescan until a scan comes back empty
        if not left:
            break
        for pid in left:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
        left = running_with(f"HOME={home}", before)
        leaked |= left
    assert not left, f"processes the test left outlived 100 rounds of SIGKILL: {left}"
    # Only now that nothing of the test runs: tmux falls back to the owner's server once TMUX_TMPDIR is gone.
    shutil.rmtree(tmux_tmpdir)
    assert not leaked, f"the test left processes running: {leaked}"


@pytest.fixture
def struck_at_changes(monkeypatch):
    """`strike_as_handlers_change` for the test's own process, and what Python says of a signal it noted for
    a handler no longer there."""
    said = []
    with monkeypatch.context() as patch:  # undone before `isolated_env` sets the handlers back
        patch.setattr(sys, "unraisablehook", said.append)
        strike_as_handlers_change(patch.setattr)
        yield said


def running_with(variable, before):
    """The processes whose environment holds `variable` (NAME=value), with their command lines, but for those
    that ran `before` the test, none of them its own; never the multiprocessing resource tracker that serves
    this runner until it exits."""
    found, encoded = {}, variable.encode()
    # After every row, so each as text, not a `Path`, and none that was there before it
    for pid in filter(str.isdigit, set(os.listdir("/proc")) - before):
        try:
            with open(f"/proc/{pid}/environ", "rb") as environ:
                if encoded in environ.read().split(b"\0"):
                    found[int(pid)] = process.command(int(pid)) or ""
        except OSError:  # gone, or not ours
            continue
    return {pid: line for pid, line in found.items() if "multiprocessing.resource_tracker" not in line}


@pytest.fixture(autouse=True)
def fake_bin(tmp_path, monkeypatch):
    """Fakes first on PATH: a failing `orca-ide`, and a bare `orca` that fails any test that runs it."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "bare-orca-calls"
    write_script(bin_dir / "orca", f'echo "$@" >> "{calls}"\nexit 1')
    write_script(bin_dir / "orca-ide", ORCA_FAKES["fails"])
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    yield bin_dir
    assert not calls.exists(), f"bare `orca` ran with: {calls.read_text()}"


@pytest.fixture
def folding(tmp_path):
    """Skips unless `tmp_path` folds case: run the rows marked folding with a `--basetemp` there, as CI does
    on a casefold ext4 (or a tmpfs mounted with `-o casefold`), with `chattr +F` on its root."""
    if not folds(tmp_path):
        pytest.skip("the basetemp does not fold case: run `pytest -m folding --basetemp=<casefold dir>`")


@pytest.fixture(scope="session")
def made(tmp_path_factory):
    """Where a worker keeps what its first row made of a fixture that every row starts from the same, so the
    next rows copy it instead of making it again."""
    return tmp_path_factory.mktemp("made")


@pytest.fixture
def shared(isolated_env):
    """The fake Syncthing (`FakeSyncthing`): `~/Projects` its folder, shared with a connected PEER."""
    (isolated_env / "Projects").mkdir(exist_ok=True)
    fake = FakeSyncthing(isolated_env, isolated_env / "Projects")
    yield fake
    fake.stop()


@pytest.fixture
def project(request, tmp_path, made):
    """A freshly initialised project root, `project` or the name a test passes (`indirect`): the worker's
    first `steward init` of that name, copied and registered in the test's HOME."""
    return initialised(tmp_path / getattr(request, "param", "project"), made)


@pytest.fixture(params=["plain", "orca"])
def either_lab(request, project, tmp_path, fake_bin, monkeypatch, made):
    """A lane lab on each backend: plain, and Orca through the fake."""
    lab = plain_lab if request.param == "plain" else orca_lab
    yield from lab(project, tmp_path, fake_bin, monkeypatch, made)


@pytest.fixture
def watching():
    started = []

    def start(*args, **kwargs):
        started.append(Watching(*args, **kwargs))
        return started[-1]

    yield start
    for watcher in started:
        if watcher.process.poll() is None:  # stopped, which ends its Orca call too, where a kill orphans it
            watcher.process.terminate()
            watcher.process.wait(timeout=20)


@pytest.fixture
def plain(project, tmp_path, fake_bin, monkeypatch, made):
    yield from plain_lab(project, tmp_path, fake_bin, monkeypatch, made)


@pytest.fixture
def orca(project, tmp_path, fake_bin, monkeypatch, made):
    yield from orca_lab(project, tmp_path, fake_bin, monkeypatch, made)


class Watching:
    """A `steward watch` subprocess whose lines are read as it prints them."""

    def __init__(
        self, name, root, env=None, interval=0.1, launcher=(CHECKOUT / "bin" / "steward",), stdin=None
    ):
        self.process = subprocess.Popen(
            [*launcher, "watch", *name.split(), "--interval", str(interval)],  # `checks <group>` too
            cwd=root,
            stdin=stdin,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env={**os.environ, **(env or {})},
        )
        self.buffer = b""

    def line(self, timeout=20):
        deadline = time.monotonic() + timeout
        while b"\n" not in self.buffer:
            left = deadline - time.monotonic()
            if left <= 0 or not select.select([self.process.stdout], [], [], left)[0]:
                raise AssertionError(f"no line within {timeout} s")
            chunk = os.read(self.process.stdout.fileno(), 4096)
            if not chunk:
                raise AssertionError(f"the watcher exited ({self.process.wait(timeout=timeout)})")
            self.buffer += chunk
        line, _, self.buffer = self.buffer.partition(b"\n")
        return line.decode()

    def until(self, path):
        """Wait WAIT for `path`, which a check this watcher runs writes; else stop the watcher and show its
        stderr, so a watcher that never runs the check fails by name rather than hang CI's job (#284)."""
        deadline = time.monotonic() + WAIT
        while not path.exists():
            if time.monotonic() >= deadline:
                self.process.kill()
                self.process.wait()
                ready = select.select([self.process.stderr], [], [], 0)[0]
                said = os.read(self.process.stderr.fileno(), 2**16).decode(errors="replace") if ready else ""
                raise AssertionError(
                    f"timed out waiting for {path.name} after {WAIT} s; the watcher wrote:\n{said}"
                )
            time.sleep(0.05)

    def quiet(self, seconds=1.0):
        """Several ticks print nothing."""
        ready = select.select([self.process.stdout], [], [], seconds)[0]
        assert not self.buffer and not ready, os.read(self.process.stdout.fileno(), 4096)

    def rest(self):
        """Every line printed before the process ended, once it has, and its stderr."""
        self.process.wait(timeout=20)
        lines = (self.buffer + self.process.stdout.read()).decode().splitlines()
        self.buffer = b""
        return lines, self.process.stderr.read().decode()

    def stop(self):
        self.process.send_signal(signal.SIGTERM)
        assert self.process.wait(timeout=20) == 0, self.process.stderr.read().decode()
