import subprocess

import pytest
from helpers import CHECKOUT, steward

from steward import __version__, cli


def test_version():
    result = steward("--version")
    assert (result.returncode, result.stdout) == (0, f"steward {__version__}\n")


def test_help():
    result = steward("--help")
    assert result.returncode == 0
    assert result.stdout.startswith("usage: steward")


@pytest.mark.parametrize("args", [["no-such-command"], []], ids=["unknown", "missing"])
def test_bad_subcommand_exits_2_with_usage_on_stderr(args):
    result = steward(*args)
    assert (result.returncode, result.stdout) == (2, "")
    assert result.stderr.startswith("usage: steward")


@pytest.fixture
def frobnicate(monkeypatch):
    """Register one subcommand that records its arguments and exits 7."""
    seen = []

    def run(args):
        seen.append(args)
        return 7

    monkeypatch.setattr(
        cli, "COMMANDS", [cli.Command("frobnicate", "frobnicate the project", lambda p: None, run)]
    )
    return seen


def test_help_lists_registered_subcommands(frobnicate, capsys):
    with pytest.raises(SystemExit):
        cli.main(["--help"])
    assert "frobnicate the project" in capsys.readouterr().out


@pytest.mark.parametrize(
    "argv",
    [
        ["--project", "/p", "frobnicate"],
        ["frobnicate", "--project", "/p"],
        ["--project", "/before", "frobnicate", "--project", "/p"],
    ],
    ids=["before", "after", "both-last-wins"],
)
def test_registered_subcommand_runs_with_global_project(frobnicate, argv):
    assert cli.main(argv) == 7
    assert frobnicate[0].project == "/p"


@pytest.mark.parametrize(
    "script",
    [
        'cd gone && rmdir "$PWD" && exec "$0" pin x',
        'ln -s loop loop && exec "$0" pin x --project loop',
        "git init -q && git config remote.origin.url \"$(printf 'https://github.com/a/b\\377')\" && "
        'exec "$0" pin x',
    ],
    ids=["deleted cwd", "symlink loop", "non-UTF-8 origin URL"],
)
def test_a_cwd_or_project_that_does_not_resolve_fails_on_one_line(tmp_path, script):
    (tmp_path / "gone").mkdir()
    result = subprocess.run(
        ["sh", "-c", script, CHECKOUT / "bin" / "steward"], cwd=tmp_path, capture_output=True, text=True
    )
    assert result.returncode == 1
    assert result.stderr.startswith("steward pin: ") and result.stderr.count("\n") == 1, result.stderr
