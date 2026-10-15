"""The `steward` command line: global options and the subcommand registry."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from steward import __version__


@dataclass(frozen=True)
class Command:
    """One subcommand: `configure` adds its arguments, `run` executes it and returns the exit code."""

    name: str
    help: str
    configure: Callable[[argparse.ArgumentParser], None]
    run: Callable[[argparse.Namespace], int]


# Every subcommand registers here; later slices append theirs.
COMMANDS: list[Command] = []


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="steward",
        description="Run software projects with AI agents: lanes, watchers and per-project work state.",
    )
    parser.add_argument("--version", action="version", version=f"steward {__version__}")
    parser.add_argument(
        "--project",
        metavar="<dir>",
        help="the project root to act on",
    )
    subparsers = parser.add_subparsers(title="commands", dest="command", metavar="<command>", required=True)
    for command in COMMANDS:
        subparser = subparsers.add_parser(command.name, help=command.help, description=command.help)
        command.configure(subparser)
        subparser.set_defaults(run=command.run)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.run(args)
