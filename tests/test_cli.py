import subprocess
from pathlib import Path

import pytest

from steward import __version__, cli

CHECKOUT = Path(__file__).resolve().parent.parent


def steward(*args):
    return subprocess.run([CHECKOUT / "bin" / "steward", *args], capture_output=True, text=True)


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
    [["--project", "/p", "frobnicate"], ["frobnicate", "--project", "/p"]],
    ids=["before", "after"],
)
def test_registered_subcommand_runs_with_global_project(frobnicate, argv):
    assert cli.main(argv) == 7
    assert frobnicate[0].project == "/p"
