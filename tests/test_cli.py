import argparse
import dataclasses
import subprocess
import sys
import types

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


def test_help_with_stdout_closed_exits_0():
    # Python then has no sys.stdout, so argparse writes the help to stderr.
    closed = ["sh", "-c", '"$0" --help >&-', CHECKOUT / "bin" / "steward"]
    result = subprocess.run(closed, capture_output=True, text=True)
    assert result.returncode == 0 and result.stderr.startswith("usage: steward"), result.stderr


@pytest.mark.parametrize("args", [["no-such-command"], []], ids=["unknown", "missing"])
def test_bad_subcommand_exits_2_with_usage_on_stderr(args):
    result = steward(*args)
    assert (result.returncode, result.stdout) == (2, "")
    assert result.stderr.startswith("usage: steward")


def test_a_command_imports_no_other_commands_web_stack(project):
    # Only `view` serves pages: every other command, and every watcher tick, starts without its imports.
    result = steward("now", cwd=project, env={"PYTHONPROFILEIMPORTTIME": "1"})
    assert result.returncode == 0, result.stderr
    imported = {line.rpartition("|")[2].strip() for line in result.stderr.splitlines() if "|" in line}
    assert "steward.cli" in imported and not imported & {"http.server", "email", "ssl"}


@pytest.fixture
def frobnicate(monkeypatch):
    """Register one subcommand that writes nothing, records its arguments and exits 7."""
    seen = []

    def run(args):
        seen.append(args)
        return 7

    monkeypatch.setitem(sys.modules, "steward.frobnicate", types.SimpleNamespace(run=run))
    command = cli.Command("frobnicate", "frobnicate the project", "frobnicate", cli.READ, configure=None)
    monkeypatch.setattr(cli, "COMMANDS", [command])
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
    ("script", "says"),
    [
        ('cd gone && rmdir "$PWD" && exec "$0" pin x', "the cwd no longer exists"),
        ('ln -s loop loop && exec "$0" pin x --project loop', "loop"),
        (
            "git init -q && git config remote.origin.url \"$(printf 'https://github.com/a/b\\377')\" && "
            'exec "$0" pin x',
            "utf-8",
        ),
    ],
    ids=["deleted cwd", "symlink loop", "non-UTF-8 origin URL"],
)
def test_a_cwd_or_project_that_does_not_resolve_fails_on_one_line(tmp_path, script, says):
    (tmp_path / "gone").mkdir()
    result = subprocess.run(
        ["sh", "-c", script, CHECKOUT / "bin" / "steward"], cwd=tmp_path, capture_output=True, text=True
    )
    assert result.returncode == 1
    assert result.stderr.startswith("steward pin: ") and result.stderr.count("\n") == 1, result.stderr
    assert says in result.stderr


HOSTILE = "lane_1\x1b[2J\nFORGED"


def test_a_refusal_shows_the_lane_it_names_inert(project):
    # A lane sets its own environment, so the lane id a refusal names never clears the screen or adds a line.
    result = steward("pin", "x", cwd=project, env={"STEWARD_LANE": HOSTILE})
    assert result.returncode == 1 and result.stderr.count("\n") == 1, result.stderr
    assert "\x1b" not in result.stderr and r"\x1b[2J" in result.stderr, result.stderr


ONE_PER_COMMAND = [
    ["init"],
    ["doctor"],
    ["log"],
    ["note", "x"],
    ["cache", "rebuild"],
    ["blob", "cat", "x"],
    ["lane", "list"],
    ["watch", "lanes"],
    ["inbox", "drain"],
    ["expect", "list"],
    ["now"],
    ["pin", "x"],
    ["unpin", "x"],
    ["view"],
]


@pytest.mark.parametrize("argv", ONE_PER_COMMAND, ids=[argv[0] for argv in ONE_PER_COMMAND])
def test_every_command_shows_the_project_path_it_names_inert(tmp_path, argv):
    # A path names no project (init makes it one), so the refusal, or each line init prints, names it: never
    # a forged line or an escape a terminal acts on, and never another path (its trailing space kept).
    assert {argv[0] for argv in ONE_PER_COMMAND} == {command.name for command in cli.COMMANDS}
    result = steward(*argv, "--project", str(tmp_path / "no\n\x1b[31mFORGED\u202e "))
    out = result.stdout + result.stderr
    assert "\x1b" not in out and "\u202e" not in out and "\nFORGED" not in out, out
    assert f"{tmp_path}/no\\n\\x1b[31mFORGED\\u202e " in out, out
    assert argv != ["init"] or f"registered: {tmp_path}/no\\n\\x1b[31mFORGED\\u202e \n" in out, out


def test_a_write_whose_gate_fails_without_a_message_still_refuses(frobnicate, monkeypatch, capsys):
    def unresolvable(*args):
        raise RuntimeError()

    monkeypatch.setattr(cli, "COMMANDS", [dataclasses.replace(cli.COMMANDS[0], access=cli.WRITE)])
    monkeypatch.setattr(cli, "resolve", unresolvable)
    assert cli.main(["frobnicate"]) == 1
    assert frobnicate == [] and capsys.readouterr().err == "steward frobnicate: \n"


def test_every_command_and_action_declares_who_runs_it():
    for command in cli.COMMANDS:
        parser = argparse.ArgumentParser()
        command.load(parser)
        subparsers = [action for action in parser._actions if isinstance(action, argparse._SubParsersAction)]
        if subparsers:
            assert command.access.keys() == subparsers[0].choices.keys(), command.name
            assert set(command.access.values()) <= {cli.READ, cli.WRITE, cli.LANE}, command.name
        else:
            assert command.access in (cli.READ, cli.WRITE, cli.LANE), command.name
