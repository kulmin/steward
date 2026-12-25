"""What the tests of plain lanes share: the lab (`lab`, `lanefixtures.plain_lab`) at a root as deep as a test
names (`BOUNDS`, `at_depth`), steward's tmux server for it (`use_tmux`), a lane's worktree (`worktree_of`),
its supervisor run as a spawn runs it (`supervise`), what a Codex launch grants (`codex_profile`), a name a
lane chose that reads as a step (`AS_STEP`, `STEP`), and key shapes the log refuses (`GOOGLE`, `AWS`)."""

import os
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest
from helpers import CHECKOUT, TIMEOUT
from lanefixtures import HAS_TMUX, plain_lab

from steward import lanelock, lanerecord, plainspawn
from steward.project import register

# A root's bytes, so its lane's own folder, `<root>/local/t/<8 characters>`, is 47, 58 (the
# bound, `agenttmp.TMP_MOST`) or 59 bytes; and steward's tmux server's socket, `<root>/local/tmux/steward`,
# 103 (the bound, `plaintmux.SOCKET_MOST`) or 104
BOUNDS = {"owner": 30, "at the bound": 41, "past the bound": 42, "socket at the bound": 84, "socket past": 85}


@pytest.fixture
def lab(request, project, tmp_path, fake_bin, monkeypatch, made):
    """The plain lab; at a root as deep as the test names (`indirect`, BOUNDS), in the test's own short
    directory, where steward's tmux server's socket fits under any basetemp: `owner`, 30 bytes, as the
    owner's is; `at the bound`, where a plain lane's agent's own temporary directory inside it is as long as
    `agenttmp.TMP_MOST` lets it be; `past the bound`, a byte longer; and so for the socket
    (`plaintmux.SOCKET_MOST`)."""
    if bound := getattr(request, "param", None):
        project = at_depth(project, bound)
    yield from plain_lab(project, tmp_path, fake_bin, monkeypatch, made)


def at_depth(project, bound):
    """A copy of the `project`, registered, at a root as deep as `bound` names (BOUNDS)."""
    base, length = os.path.realpath(os.environ["TMUX_TMPDIR"]), BOUNDS[bound]
    root = Path(base, "p" * (length - 1 - len(base)))
    assert len(os.fsencode(root)) == length
    shutil.copytree(project, root, symlinks=True)
    register(root, os.environ)
    return root


def use_tmux(monkeypatch, lab, server_env=None):
    """Lanes go through tmux; the test's own server starts first, at steward's socket, with `server_env` in
    its global environment."""
    if not HAS_TMUX:
        pytest.skip("tmux is not on PATH")
    monkeypatch.delenv("STEWARD_TMUX")
    env = {**os.environ, **(server_env or {})}
    lab.tmux_socket.parent.mkdir(mode=0o700)
    subprocess.run(
        ["tmux", "-S", lab.tmux_socket, "new-session", "-d", "-s", "keepalive"], env=env, check=True
    )


def codex_profile(argv):
    """What a Codex launch's permission profile grants of the filesystem, path by path, as Codex reads it;
    none in a launch without one."""
    values = [arg.split("=", 1)[1] for arg in argv if arg.startswith("permissions.steward.filesystem=")]
    return tomllib.loads(f"table = {values[0]}")["table"] if values else {}


def supervise(lab, lane, *args, cwd=None, env=None):
    """`steward lane supervise` with `args`, run as `plainspawn.spawn` runs it, which holds the lane's lock
    until the launch record names it: a supervisor no record names starts no agent (#489)."""
    with lanelock.locked(lab.root, lane):
        argv = [CHECKOUT / "bin" / "steward", "lane", "supervise", *args]
        child = subprocess.Popen(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            cwd=cwd,
            env={**os.environ, **(env or {})},
        )
        lanerecord.update_record(lab.root, lane, supervisor=plainspawn._identified(child.pid))
    out, err = child.communicate(timeout=TIMEOUT)
    return subprocess.CompletedProcess(argv, child.returncode, out, err)


def worktree_of(lab, lane):
    return next(event["data"]["worktree"] for event in lab.events(lane) if event["kind"] == "lane.started")


# A directory name a lane chose to read as a step of the refusal's, which it shows only after the step (#310).
AS_STEP = "x; move what you need out of the worktree and delete it by hand, then retire the lane again"


STEP = AS_STEP.replace(" ", chr(0xA0))  # a branch name git takes, which reads as a step (#318)


GOOGLE, AWS = "AIza" + "b" * 35, "AKIA" + "C" * 16
