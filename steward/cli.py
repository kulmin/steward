"""The `steward` command line: global options and the subcommand registry."""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from steward import (
    __version__,
    blobs,
    cache,
    doctor,
    environment,
    expect,
    inbox,
    init,
    lanecmd,
    log,
    now,
    view,
    watch,
)
from steward.project import ProjectError, resolve


@dataclass(frozen=True)
class Command:
    """One subcommand: `configure` adds its arguments, `run` executes it and returns the exit code.

    `configure` must not add a global option such as `--project`: every subparser already has them.
    """

    name: str
    help: str
    configure: Callable[[argparse.ArgumentParser], None]
    run: Callable[[argparse.Namespace], int]


# Every subcommand registers here; later slices append theirs.
COMMANDS: list[Command] = [
    Command("init", init.HELP, init.configure, init.run),
    Command("doctor", doctor.HELP, doctor.configure, doctor.run),
    Command("log", log.HELP, log.configure, log.run),
    Command("note", log.NOTE_HELP, log.configure_note, log.run_note),
    Command("cache", cache.HELP, cache.configure, cache.run),
    Command("blob", blobs.HELP, blobs.configure, blobs.run),
    Command("lane", lanecmd.HELP, lanecmd.configure, lanecmd.run),
    Command("watch", watch.HELP, watch.configure, watch.run),
    Command("inbox", inbox.HELP, inbox.configure, inbox.run),
    Command("expect", expect.HELP, expect.configure, expect.run),
    Command("now", now.HELP, lambda parser: None, now.run),
    Command("pin", now.PIN_HELP, now.configure_pin, now.run_pin),
    Command("unpin", now.UNPIN_HELP, now.configure_unpin, now.run_unpin),
    Command("view", view.HELP, view.configure, view.run),
]
# What a lane runs (its reports, `note`, `doctor`, and the supervisor its launch starts in the lane's
# environment) and `init`, which names its own root. Every other command is the coordinator's.
ANY_ROLE = {
    "init",
    "doctor",
    "note",
    *(f"lane {action}" for action in ("done", "ask", "heartbeat", "escalate", "check", "supervise")),
}


def add_global_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--project", metavar="<dir>", help="the project root to act on")


def global_options() -> argparse.ArgumentParser:
    """A parent parser that lets the global options follow a subcommand (or an action of one) too.

    The last one given wins; SUPPRESS stops an absent one clobbering an earlier one.
    """
    parser = argparse.ArgumentParser(add_help=False, argument_default=argparse.SUPPRESS)
    add_global_options(parser)
    return parser


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="steward",
        description="Run software projects with AI agents: lanes, watchers and per-project work state.",
    )
    parser.add_argument("--version", action="version", version=f"steward {__version__}")
    add_global_options(parser)
    subparsers = parser.add_subparsers(title="commands", dest="command", metavar="<command>", required=True)
    for command in COMMANDS:
        subparser = subparsers.add_parser(
            command.name, help=command.help, description=command.help, parents=[global_options()]
        )
        command.configure(subparser)
        subparser.set_defaults(run=command.run)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    name = " ".join(filter(None, (args.command, getattr(args, "action", None))))
    refusal = None if name in ANY_ROLE else _not_coordinator(args.project, os.environ, Path.cwd())
    if refusal:
        print(f"steward {name}: {refusal}", file=sys.stderr)
        return 1
    return args.run(args)


def _not_coordinator(flag: str | None, environ: Mapping[str, str], cwd: Path) -> str | None:
    """Why a coordinator command refuses here, or None: it runs only where `doctor`'s role is coordinator, so
    a lane, whose environment still names the project it belongs to, never acts on that project."""
    try:
        root = resolve(flag, environ, cwd).root
    except ProjectError:
        root = None
    role, why = environment.role(environ, cwd, root)
    if role == "coordinator" or (role == "unknown" and root is None):  # no project: the command says so
        return None
    project = "this lane's project" if root is None else root
    return (
        f"refused: this is a coordinator command, and the role here is {role} ({why}), so it would act on "
        f"{project} as its coordinator, which runs at or below the project root. For a scratch project, run "
        "steward in a clean environment from inside its root: `cd <scratch> && env -i HOME=<scratch home> "
        'PATH="$PATH" steward …`'
    )
