"""The `steward` command line: global options and the subcommand registry."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from steward import __version__, blobs, cache, doctor, expect, inbox, init, lanecmd, log, now, view, watch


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
    return args.run(args)
