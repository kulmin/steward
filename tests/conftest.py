import os

import pytest
from helpers import ORCA_FAKES, steward, write_script
from lanefixtures import orca_lab, plain_lab

from steward import orca


@pytest.fixture(autouse=True)
def isolated_env(tmp_path, monkeypatch):
    """Point HOME and XDG_* at a temporary directory and drop inherited steward, Orca, agent, git and
    multiplexer variables."""
    home = tmp_path / "home"
    home.mkdir()
    # No git a test runs starts a detached `git maintenance run --auto`, which writes into a .git while the
    # test may be removing it. Dropping inherited `GIT_*` below keeps any GIT_CONFIG_* from overriding this.
    (home / ".gitconfig").write_text("[maintenance]\n\tauto = false\n")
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
    for name in ["PYTHON_COLORS", *orca.MULTIPLEXERS]:  # a test runner's tmux never reaches a test
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NO_COLOR", "1")
    return home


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
def project(tmp_path):
    """A freshly initialised project root."""
    root = tmp_path / "project"
    assert steward("init", str(root)).returncode == 0
    return root


@pytest.fixture(params=["plain", "orca"])
def either_lab(request, project, tmp_path, fake_bin, monkeypatch):
    """A lane lab on each backend: plain, and Orca through the fake."""
    yield from (plain_lab if request.param == "plain" else orca_lab)(project, tmp_path, fake_bin, monkeypatch)
