"""The `steward` command line: global options and the subcommand registry."""

from __future__ import annotations

import argparse
import os
import signal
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
    lanes,
    log,
    now,
    process,
    view,
    watch,
)
from steward.dispatch import Refused
from steward.project import ProjectError, resolve

READ, WRITE, LANE = "read", "write", "lane"


@dataclass(frozen=True)
class Command:
    """One subcommand: `configure` adds its arguments, `run` executes it and returns the exit code.

    `access` says who runs it, one per action for a command with actions: READ anyone, since it writes
    nothing to the project (the cache it refreshes is host-local and derived); WRITE only the project's
    coordinator; LANE anyone, but a caller that names a lane (`$STEWARD_LANE`, or `lane supervise`'s argument)
    only as a lane of the project that is not retired, a caller without a lane never under the root's
    `local/`, and only the coordinator supervises another lane.
    `configure` must not add a global option such as `--project`: every subparser already has them.
    """

    name: str
    help: str
    configure: Callable[[argparse.ArgumentParser], None]
    run: Callable[[argparse.Namespace], int]
    access: str | Mapping[str, str]


# Every subcommand registers here; later slices append theirs.
COMMANDS: list[Command] = [
    Command("init", init.HELP, init.configure, init.run, WRITE),  # a lane inits only a root not yet a project
    Command("doctor", doctor.HELP, doctor.configure, doctor.run, READ),
    Command("log", log.HELP, log.configure, log.run, READ),
    Command("note", log.NOTE_HELP, log.configure_note, log.run_note, LANE),  # by `$STEWARD_LANE` when set
    Command("cache", cache.HELP, cache.configure, cache.run, {"rebuild": READ}),
    Command("blob", blobs.HELP, blobs.configure, blobs.run, {"put": WRITE, "cat": READ}),
    Command(
        "lane",
        lanecmd.HELP,
        lanecmd.configure,
        lanecmd.run,
        {
            **dict.fromkeys(("start", "send", "reply", "retire"), WRITE),
            **dict.fromkeys(("list", "show"), READ),
            **dict.fromkeys(("done", "ask", "heartbeat", "escalate", "check", "supervise"), LANE),
        },
    ),
    Command("watch", watch.HELP, watch.configure, watch.run, WRITE),
    Command("inbox", inbox.HELP, inbox.configure, inbox.run, {"drain": WRITE}),
    Command(
        "expect", expect.HELP, expect.configure, expect.run, {"add": WRITE, "close": WRITE, "list": READ}
    ),
    Command("now", now.HELP, lambda parser: None, now.run, READ),
    Command("pin", now.PIN_HELP, now.configure_pin, now.run_pin, WRITE),
    Command("unpin", now.UNPIN_HELP, now.configure_unpin, now.run_unpin, WRITE),
    Command("view", view.HELP, view.configure, view.run, READ),
]
# The hint of every refusal of a lane: a scratch project runs apart from the lane's own.
SCRATCH = (
    "For a scratch project, run steward in a clean environment from inside its root: `cd <scratch> && env -i "
    'HOME=<scratch home> PATH="$PATH" steward …`'
)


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
        subparser.set_defaults(run=command.run, access=command.access)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    # A Ctrl-C, SIGTERM or SIGHUP (a `kill`, a closed terminal) leaves steward by an exception, so every
    # `finally` runs and no process group it started outlives it (`process.leave`). One that is ignored, as
    # under nohup, stays ignored.
    for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        if signal.getsignal(number) in (signal.SIG_DFL, signal.default_int_handler):
            signal.signal(number, process.leave)
    args = build_parser().parse_args(argv)
    action = getattr(args, "action", None)
    name = " ".join(filter(None, (args.command, action)))
    access = args.access if isinstance(args.access, str) else args.access[action]
    try:  # a symlink loop, non-UTF-8 git output or a lane id no file may have refuses on one line
        refusal = _refusal(args, name, access, os.environ)
    except (OSError, RuntimeError, ValueError, Refused) as error:
        refusal = str(error)
    if refusal is not None:
        print(log.shown(f"steward {name}: {refusal}"), file=sys.stderr)  # it may name a lane's own text
        return 1
    return args.run(args)


def _refusal(args: argparse.Namespace, name: str, access: str, environ: Mapping[str, str]) -> str | None:
    """Why the command refuses here, or None. A WRITE runs only where `doctor`'s role is coordinator, so a
    lane, whose environment still names the project it belongs to, never writes to it; a LANE command writes
    only as a lane of the project, so a scratch demo's fake lane that inherits STEWARD_PROJECT never does, and
    never without a lane under the root's `local/`, where only a lane is."""
    try:
        cwd = Path.cwd()
    except FileNotFoundError:
        return "the cwd no longer exists"
    if access == READ:
        return None
    flag = (args.dir or args.project or ".") if args.command == "init" else args.project  # init's own root
    try:
        root = resolve(flag, environ, cwd).root
    except ProjectError:
        return None  # no project: the command says so, or `init` makes the root one
    args.project = str(root)  # resolved once: the command acts on this root
    role, lane, why = environment.role(environ, cwd, root, lanes.records(root))
    if access == LANE:  # a live lane is one this host's launch record holds, never the log's or the cache's
        if name == "lane supervise":  # role unknown, under local/ or outside the root, is no coordinator
            if role != "coordinator" and lane != args.lane:
                return (
                    f"refused: a lane supervises only itself, and only the coordinator of {root} another "
                    f"lane; the role here is {role} ({why}). {SCRATCH}"
                )
            lane = args.lane
        if not lane and environment.in_local(cwd, root):  # only a lane is there, so `note` is never root's
            return (
                f"refused: the role here is {role} ({why}); a lane runs steward from its worktree. {SCRATCH}"
            )
        refused = lanes.write_gate(root, lane)[1] if lane else None
        return f"refused: {refused}. {SCRATCH}" if refused else None
    if role == "coordinator" or (role == "unknown" and args.command == "init"):  # init names its own root
        return None
    refusal = (
        f"refused: this command writes to {root}, so only its coordinator runs it, at or below its root but "
        f"outside its local/, and the role here is {role} ({why})."
    )
    if role == "unknown":  # an Orca lane under local/ or outside the root too, so name a lane's place as well
        refusal += (
            f" A coordinator runs it from {root} or below, outside {root / 'local'}. "
            "A lane runs steward from its worktree."
        )
    return f"{refusal} {SCRATCH}"
