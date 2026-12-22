import argparse
import json
import os
import re
import subprocess
import sys
import types

import prfixtures
import pytest
from helpers import CHECKOUT, TIMEOUT, steward
from systemfixtures import limited
from wording import GITHUB_TOKEN, WITHHELD

from steward import __version__, cli, commands
from steward.commands import LANE, READ, WRITE, Command
from steward.renewal import TRIED

# The fixtures of the PR tests
lab = prfixtures.lab


def test_version():
    result = steward("--version")
    assert (result.returncode, result.stdout) == (0, f"steward {__version__}\n")


def test_help():
    result = steward("--help")
    assert result.returncode == 0
    assert result.stdout.startswith("usage: steward")


# The launcher, run with a hook that says each exec on stderr.
EXECS = (
    "import runpy, sys; "
    'sys.addaudithook(lambda event, args: event == "os.exec" and print("exec", file=sys.stderr)); '
    'sys.argv = sys.argv[1:]; runpy.run_path(sys.argv[0], run_name="__main__")'
)


@pytest.mark.parametrize(
    ("env", "execs"),
    [({"LC_ALL": "C", "PYTHONUTF8": "0"}, 1), ({"LC_ALL": "C.UTF-8"}, 0), ({"LC_ALL": "en_US.UTF-8"}, 0)],
    ids=["ascii", "C.UTF-8", "en_US.UTF-8"],
)
def test_steward_runs_in_utf8_mode_and_execs_for_it_only_under_a_locale_that_is_not_utf8(env, execs):
    command = [sys.executable, "-c", EXECS, CHECKOUT / "bin" / "steward", "--version"]
    result = subprocess.run(
        command, capture_output=True, text=True, env={**os.environ, **env}, timeout=TIMEOUT
    )
    assert (result.returncode, result.stdout) == (0, f"steward {__version__}\n"), result.stderr
    assert result.stderr == "exec\n" * execs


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
    assert "steward.dispatch" in imported and not imported & {"http.server", "email", "ssl"}


@pytest.fixture
def frobnicate(monkeypatch):
    """Register one subcommand that writes nothing, records its arguments and exits 7."""
    seen = []

    def run(args):
        seen.append(args)
        return 7

    monkeypatch.setitem(sys.modules, "steward.frobnicate", types.SimpleNamespace(run=run))
    command = Command("frobnicate", "frobnicate the project", "frobnicate", READ, configure=None)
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
    ("script", "command", "says"),
    [
        ('cd gone && rmdir "$PWD" && exec "$0" pin x', "pin", "the cwd no longer exists"),
        ('ln -s loop loop && exec "$0" pin x --project loop', "pin", "loop"),
        (
            "git init -q && git config remote.origin.url \"$(printf 'https://github.com/a/b\\377')\" && "
            'exec "$0" cache rebuild',
            "cache rebuild",
            "the origin remote's repo a/b\ufffd is in no registered project",
        ),
    ],
    ids=["deleted cwd", "symlink loop", "non-UTF-8 origin URL"],
)
def test_a_cwd_or_project_that_does_not_resolve_fails_on_one_line(tmp_path, script, command, says):
    (tmp_path / "gone").mkdir()
    result = subprocess.run(
        ["sh", "-c", script, CHECKOUT / "bin" / "steward"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=TIMEOUT,
    )
    assert result.returncode == 1
    assert result.stderr.startswith(f"steward {command}: ") and result.stderr.count("\n") == 1, result.stderr
    assert says in result.stderr


HOSTILE = "lane_1\x1b[2J\nFORGED"


@pytest.mark.parametrize(
    ("lane", "shown"), [(HOSTILE, r"\x1b[2J\nFORGED"), (GITHUB_TOKEN, WITHHELD + "refused")]
)
def test_a_refusal_shows_the_lane_it_names_inert_or_withheld(project, lane, shown):
    # A lane sets its own environment, so the lane id a refusal names never clears the screen or adds a line,
    # and a secret-shaped one is withheld, with steward's words kept.
    result = steward("pin", "x", cwd=project, env={"STEWARD_LANE": lane})
    assert result.returncode == 1 and result.stderr.count("\n") == 1, result.stderr
    assert lane not in result.stderr and shown in result.stderr, result.stderr


ONE_PER_COMMAND = [
    ["alarm"],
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
    ["owner", "resolve", "x"],
    ["now"],
    ["pin", "x"],
    ["unpin", "x"],
    ["pr", "ready", "7"],
    ["gate", "show", "7"],
    ["report", "list"],
    ["secret", "run", "--env", "A=x", "--", "x"],
    ["mcp", "list", "--role", "gate"],
    ["launch", "--role", "author"],
    ["root"],
    ["adopt"],
    ["memory", "export"],
    ["view"],
    ["lease", "show"],
    ["handoff"],
    ["resume"],
]


@pytest.mark.parametrize("argv", ONE_PER_COMMAND, ids=[argv[0] for argv in ONE_PER_COMMAND])
def test_every_command_shows_the_project_path_it_names_inert(tmp_path, argv):
    # A path names no project (init makes it one), so the refusal, or each line init prints, names it: never
    # a forged line or an escape a terminal acts on, and never another path (its trailing space kept).
    names = {command.name for command in commands.COMMANDS} - {"hosted"}  # its login's command names one
    assert {argv[0] for argv in ONE_PER_COMMAND} == names
    at = argv.index("--") if "--" in argv else len(argv)  # past it, `--project` is the command's own
    result = steward(
        *argv[:at], "--project", str(tmp_path / "no\n\x1b[31mFORGED\u202e\u2028\u2029 "), *argv[at:]
    )
    out = result.stdout + result.stderr
    assert not {"\x1b", "\u202e", "\u2028", "\u2029"} & set(out) and "\nFORGED" not in out, out
    shown = f"{tmp_path}/no\\n\\x1b[31mFORGED\\u202e\\u2028\\u2029 "
    assert shown in out, out
    assert argv != ["init"] or f"registered: {shown}\n" in out, out


def test_a_write_whose_gate_fails_without_a_message_still_refuses(frobnicate, monkeypatch, capsys):
    def unresolvable(*args):
        raise RuntimeError()

    monkeypatch.setattr(cli, "COMMANDS", [cli.COMMANDS[0]._replace(access=WRITE)])
    monkeypatch.setattr(cli, "resolve", unresolvable)
    assert cli.main(["frobnicate"]) == 1
    assert frobnicate == [] and capsys.readouterr().err == "steward frobnicate: \n"


def test_every_command_and_action_declares_who_runs_it():
    for command in commands.COMMANDS:
        parser = argparse.ArgumentParser()
        command.load(parser)
        subparsers = [action for action in parser._actions if isinstance(action, argparse._SubParsersAction)]
        if subparsers:
            assert command.access.keys() == subparsers[0].choices.keys(), command.name
            assert set(command.access.values()) <= {READ, WRITE, LANE}, command.name
        else:
            assert command.access in (READ, WRITE, LANE), command.name


@pytest.mark.parametrize(
    "event, where, argv, env, code, said",
    [
        (
            "return",
            "steward.cli._refusal",
            ["lease", "show"],  # whose module, as log's, loads no lane command
            {"STEWARD_LANE": "lane_1"},
            1,
            "steward lease show: refused: this command writes to {project}, so only its coordinator runs it, "
            "at or below its root but outside its local/, and the role here is lane (STEWARD_LANE=lane_1). "
            + cli.SCRATCH,
        ),
        (
            "call",
            "steward.cli.Dispatched.error",
            ["log", "x"],
            {},
            2,
            "usage: steward [-h] [--version] [--project <dir>] <command> ...\nsteward: error: unrecognized "
            "arguments (1), which steward does not repeat: one may be a secret",
        ),
        (
            "call",
            "steward.log.parse_since",
            ["log", "--since", "soon"],
            {},
            2,
            "steward log: --since takes a duration (90m, 2h, 1d) or an ISO date or time, not 'soon'",
        ),
        (
            "call",
            "steward.events.append",
            ["note", "x"],
            {},
            1,
            "steward note: [Errno 24] Too many open files: '{project}/local'",
        ),
        (
            "call",
            "steward.blobs.run",
            ["blob", "cat", "blob:00"],
            {},
            1,
            "steward blob cat: not a blob reference: 'blob:00' (expected blob:<sha256> or a sha256)",
        ),
        (
            "call",
            "steward.cachecmd.run",
            ["cache", "rebuild", "--project", "nowhere"],
            {},
            1,
            "steward cache rebuild: --project names {project}/nowhere, which has no project.toml",
        ),
        (
            "call",
            "steward.leasecmd.run",
            ["lease", "show", "--project", "nowhere"],
            {},
            1,
            "steward lease show: --project names {project}/nowhere, which has no project.toml",
        ),
        (
            "return",
            "steward.config.load",
            ["mcp", "render", "--agent", "claude", "--role", "author", "--worktree", "rel"],
            {},
            1,
            "steward mcp render: {project}/rel is not a lane's worktree, in {project}/local/worktrees",
        ),
    ],
    ids=["refusal", "usage error", "log", "note", "blob", "cache", "lease", "relative path"],
)
def test_at_the_open_file_limit_a_refusal_gives_its_own_words(project, event, where, argv, env, code, said):
    # A refusal imports no module and opens no file to word itself, which the open-file limit would refuse
    # too: what it needs is loaded before the command's first step (#425). A fresh `steward` of a command
    # whose module loads no lane command meets the limit once a write is refused, at a usage error, at the
    # step `log` refuses, and at the event `note` writes, which the limit itself refuses; and so does one of
    # `blob`, `cache` and `lease` as its command starts, whose refusal `log` words, and one that makes a
    # relative path absolute after its first step, against the cwd `cli.main` read before it (#621).
    done = limited(event, where, *argv, cwd=project, env=env)
    assert (done.returncode, done.stdout, done.stderr) == (code, "", said.format(project=project) + "\n")


def test_a_module_a_command_first_imports_at_the_open_file_limit_refuses_on_one_line(project):
    # `log` imports what projects each event as it reads the cache (#813): steward's modules from memory, but
    # the standard library's that they import from its files, the first of which the limit refuses
    done = limited("call", "steward.cache.refresh", "log", cwd=project)
    assert (done.returncode, done.stdout) == (1, "")
    assert re.fullmatch(r"steward log: \[Errno 24\] Too many open files: '.+'\n", done.stderr), done.stderr


@pytest.mark.parametrize(
    "argv",
    [
        ("note", "x", "--project", ""),
        ("init", ""),
        ("log", "--since", ""),
        ("expect", "add", "--what", "x", "--due", "1h", "--lane", ""),
        ("expect", "add", "--what", "x", "--due", "1h", "--check", ""),
        ("owner", "request", "--need", "x", "--why", "x", "--step", "x", "--check", ""),
    ],
    ids=["project", "init", "since", "lane", "expect check", "owner check"],
)
def test_an_empty_option_an_unset_variables_is_refused_and_records_nothing(project, argv):
    # Never read as the option left out, which acts on something else than the caller meant (#798).
    refused = steward(*argv, cwd=project)
    assert refused.returncode in (1, 2), refused.stderr
    assert refused.stderr.splitlines()[-1].startswith("steward"), refused.stderr  # no traceback
    assert steward("log", cwd=project).stdout == ""


def test_a_watchers_trial_of_this_code_refuses_an_empty_project():
    # As its start would, so the watcher stays on its own code
    tried = {TRIED: json.dumps(["watch", "lanes", "--project", ""])}
    assert steward("watch", "--help", env=tried).returncode == 2


def from_file(*argv, flag):
    """`argv` reading `flag`'s value from stdin, what its refusal says to pass instead, `argv` given a file
    (`<value>`) instead, and what its refusal names that file."""
    return (*argv, flag, "-"), f"give {flag} a file", (*argv, flag, "<value>"), f"the file {flag} names"


def lane_body(*argv):
    """`argv` reading --body from stdin, what its refusal says to pass instead, and `argv` given the text
    itself (`<value>`) instead, and what its refusal names it."""
    return (*argv, "--body", "-"), "give --body the text itself", (*argv, "--body", "<value>"), "--body"


# Each command that reads a value where blank (empty or only whitespace) means nothing, as `from_file` or
# `lane_body` lays it out
READS = {
    "blob put": (
        ("blob", "put"),
        "give blob put a file",
        ("blob", "put", "<value>"),
        "the file blob put names",
    ),
    "lane start": from_file("lane", "start", "--kind", "author", flag="--spec"),
    "gate record": from_file(
        "gate", "record", "7", "--head", "0" * 40, "--verdict", "clean", flag="--body-file"
    ),
    "pr merge": from_file("pr", "merge", "7", flag="--record"),
    "report append": (
        ("report", "append", "<id>"),
        *from_file("report", "append", "<id>", flag="--file")[1:],
    ),
    "lane send": lane_body("lane", "send", "lane_01X"),
    "lane reply": lane_body("lane", "reply", "lane_01X"),
    "lane done": lane_body("lane", "done", "--outcome", "succeeded"),
    "lane escalate": lane_body("lane", "escalate"),
}
BLANK = " \t\n\u00a0\u3000\n"  # ASCII and non-ASCII whitespace
SOURCES = ("closed stdin", "empty stdin", "blank stdin", "blank otherwise")


@pytest.mark.parametrize("source", SOURCES)
@pytest.mark.parametrize("command", READS)
def test_a_value_closed_empty_or_blank_refuses_on_one_line_naming_how_to_pass_it(lab, command, source):
    argv, instead, otherwise, named = READS[command]
    if source == "blank otherwise":
        argv, said = otherwise, f"{named} is empty or only whitespace, so there is nothing to read"
    else:
        state = "closed" if source == "closed stdin" else "empty or only whitespace"
        said = f"stdin is {state}, so there is nothing to read: {instead}"
    if "<id>" in argv:
        opened = steward("report", "write", "--kind", "record", "--title", "Notes", cwd=lab.root)
        argv = tuple(opened.stdout.strip() if part == "<id>" else part for part in argv)
    value = lab.tmp / "value"
    value.write_text("" if source == "empty stdin" else BLANK)
    given = BLANK if named == "--body" else str(value)
    command_line = [
        sys.executable,
        CHECKOUT / "bin" / "steward",
        *(given if p == "<value>" else p for p in argv),
    ]
    if source == "closed stdin":
        # Python itself, not the launcher's `env` shebang: some `env`s open a closed stdin on /dev/null
        command_line = ["sh", "-c", 'exec "$0" "$@" <&-', *command_line]
    with value.open("rb") as piped:
        result = subprocess.run(
            command_line, cwd=lab.root, stdin=piped, capture_output=True, text=True, timeout=TIMEOUT
        )
    assert (result.returncode, result.stderr) == (1, f"steward {command}: {said}\n")
