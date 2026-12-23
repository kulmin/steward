"""The `steward` command line: global options, the parse and the gate of each subcommand (`commands`), and the
read of a file a command is given, or of stdin (`read`)."""

from __future__ import annotations

import argparse
import contextlib
import functools
import json
import os
import signal
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import AnyStr

from steward import __version__, children, environment, lanerecord, log, project, watchcmd
from steward.commands import COMMANDS, LANE, READ, Command
from steward.project import ProjectError, resolve, stored, working_dir
from steward.refusals import Refused, Written, parts
from steward.renewal import TRIED

# The hint of every refusal of a lane: a scratch project runs apart from the lane's own.
SCRATCH = (
    "For a scratch project, run steward in a clean environment from inside its root: `cd <scratch> && env -i "
    'HOME=<scratch home> PATH="$PATH" steward …`'
)


def add_global_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--project", metavar="<dir>", help="the project root to act on")


@functools.cache
def global_options() -> argparse.ArgumentParser:
    """A parent parser that lets the global options follow a subcommand (or an action of one) too.

    The last one given wins; SUPPRESS stops an absent one clobbering an earlier one. One serves every parser,
    as argparse copies a parent's options into each it is given to: made once, not once per parser (#416).
    """
    parser = argparse.ArgumentParser(add_help=False, argument_default=argparse.SUPPRESS)
    add_global_options(parser)
    return parser


def read(name: str, flag: str) -> bytes:
    """The file `name`'s bytes, or stdin's for -; `flag` is the option that took `name`. Each value read here
    means nothing when empty or only whitespace, so such a one is refused (`filled`)."""
    return (
        stdin(f"give {flag} a file")
        if name == "-"
        else filled(Path(name).read_bytes(), f"the file {flag} names")
    )


def filled(content: AnyStr, source: str, instead: str = "") -> AnyStr:
    """`content`, from `source`, refused as an OSError when empty or only whitespace, where every value
    steward reads means nothing; saying `instead`, how to pass the value otherwise, when there is another
    way. Bytes are read as UTF-8, so a non-ASCII space (U+00A0, U+3000) is whitespace in a file too."""
    if not (content.decode(errors="surrogateescape") if isinstance(content, bytes) else content).strip():
        hint = f": {instead}" if instead else ""
        raise OSError(f"{source} is empty or only whitespace, so there is nothing to read{hint}")
    return content


def stdin(instead: str, size: int = -1) -> bytes:
    """Up to `size` of stdin's bytes, all for -1. A closed, empty or blank stdin is refused as each caller
    refuses a file it cannot read, an OSError, saying `instead`, how to pass the value otherwise; some `env`s
    reopen a closed stdin on /dev/null, which reads empty."""
    if sys.stdin is None:  # Python's stdin when its descriptor is closed
        raise OSError(f"stdin is closed, so there is nothing to read: {instead}")
    return filled(sys.stdin.buffer.read(size), "stdin", instead)


class Dispatched(argparse.ArgumentParser):
    """A subcommand's parser, which its command loads only once it is dispatched; the parsers of a command's
    actions, made from it, have no command of their own. Each of steward's parsers is one, the root's too, so
    a usage error, which quotes what it was given, prints as every refusal does (`log.recordable`): an
    argument that holds a secret, as a value given to `secret set` would, is withheld."""

    command: Command | None = None

    def parse_known_args(self, args=None, namespace=None):
        if self.command:
            self.command.load(self)
        return super().parse_known_args(args, namespace)

    def error(self, message):
        self.print_usage(sys.stderr)
        said = log.inert(f"{self.prog}: error: {log.recordable(Written(message))}")
        self.exit(self.get_default("unable") or 2, said + "\n")


def build_parser() -> argparse.ArgumentParser:
    parser = Dispatched(
        prog="steward",
        description="Run software projects with AI agents: lanes, watchers and per-project work state.",
    )
    parser.add_argument("--version", action="version", version=f"steward {__version__}")
    add_global_options(parser)
    subparsers = parser.add_subparsers(
        title="commands", dest="command", metavar="<command>", required=True, parser_class=Dispatched
    )
    for command in COMMANDS:
        subparser = subparsers.add_parser(
            command.name, help=command.help, description=command.help, parents=[global_options()]
        )
        subparser.command = command
        subparser.set_defaults(access=command.access)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    # However steward is ended (a Ctrl-C, a `kill`, its terminal closed), no process group it started
    # outlives it; a signal the caller ignores, as nohup ignores SIGHUP, stays ignored.
    children.catch(children.leave, signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
    if tried := os.environ.get(TRIED):  # a running watcher's trial of this code, by what its exec passes
        watchcmd.usage(_parsed(json.loads(tried)))
    args = _parsed(argv)
    action = getattr(args, "action", None)
    name = " ".join(filter(None, (args.command, action)))
    access = args.access if isinstance(args.access, str) else args.access[action]
    # The cwd, read before the command's first step (`working_dir`); one that cannot be read, `_refusal` words
    with contextlib.suppress(OSError):
        project.CWD = Path.cwd()
    try:
        try:  # a symlink loop, non-UTF-8 git output or a lane id no file may have refuses on one line
            refusal = _refusal(args, name, access, os.environ)
        except (OSError, RuntimeError, ValueError, Refused) as error:
            refusal = parts(error)
        if refusal is not None:  # it may name a lane's own text, as its environment says it
            print(log.inert(f"steward {name}: {log.recordable(*refusal)}"), file=sys.stderr)
            return getattr(args, "unable", 1)
        return args.run(args)
    finally:
        project.CWD = None  # a later command in this process reads its own


def _parsed(argv: Sequence[str] | None) -> argparse.Namespace:
    """`argv` parsed, or a usage error, exit 2 or the command's own `unable`; each parse gets a parser of its
    own, as its command adds its arguments to the one it is given (`Command.load`)."""
    parser = build_parser()
    args, unknown = parser.parse_known_args(argv)
    parser.set_defaults(unable=getattr(args, "unable", None))
    if unknown:  # never quoted: one may be a secret given where none is taken, as a value to `secret set` is
        parser.error(
            f"unrecognized arguments ({len(unknown)}), which steward does not repeat: one may be a secret"
        )
    if "" in (args.project, getattr(args, "dir", None)):  # an unset variable's: never the cwd's project
        parser.error("the project directory given is empty, so it names no project")
    return args


def _refusal(
    args: argparse.Namespace, name: str, access: str, environ: Mapping[str, str]
) -> tuple[str, ...] | None:
    """Why the command refuses here, as a refusal's parts, or None. A WRITE runs only where `doctor`'s role is
    coordinator, so a lane, whose environment still names the project it belongs to, never writes to it; a
    LANE command writes only as a lane of the project, so a scratch demo's fake lane that inherits
    STEWARD_PROJECT never does, and never without a lane under the root's `local/`, where only a lane is."""
    try:
        cwd = working_dir()
    except FileNotFoundError:
        return ("the cwd no longer exists",)
    if access == READ:
        return None
    flag = (args.dir or args.project or ".") if args.command == "init" else args.project  # init's own root
    try:
        root = resolve(flag, environ, cwd).root
    except ProjectError:
        if args.command != "init":
            return None  # no project: the command says so
        root = stored(cwd / os.path.expanduser(flag))  # `init` makes it one, unless a lane runs it (#124)
    args.project = str(root)  # resolved once: the command acts on this root
    role, lane, why = environment.role(environ, cwd, root, lanerecord.records(root))
    if access == LANE:  # a live lane is one this host's launch record holds, never the log's or the cache's
        if name == "lane supervise":  # role unknown, under local/ or outside the root, is no coordinator
            args.lane = lanerecord.resolve(root, args.lane)  # the record's own name, as it acts on it (#482)
            if role != "coordinator" and lane != args.lane:
                return (
                    f"refused: a lane supervises only itself, and only the coordinator of {root} another "
                    f"lane; the role here is {role} (",
                    *why,
                    f"). {SCRATCH}",
                )
            lane = args.lane
        if not lane and environment.in_local(cwd, root):  # only a lane is there, so `note` is never root's
            return (
                f"refused: the role here is {role} (",
                *why,
                f"); a lane runs steward from its worktree. {SCRATCH}",
            )
        refused = lanerecord.write_gate(root, lane)[1] if lane else None
        return ("refused: ", *refused, f". {SCRATCH}") if refused else None
    if role == "coordinator" or (role == "unknown" and args.command == "init"):  # init names its own root
        return None
    writes = (
        f"refused: this command writes to {root}, so only its coordinator runs it, at or below its root but "
        f"outside its local/, and the role here is {role} ("
    )
    refusal = (writes, *why, ").")
    if role == "unknown":  # an Orca lane under local/ or outside the root too, so name a lane's place as well
        refusal += (
            f" A coordinator runs it from {root} or below, outside {root / 'local'}. "
            "A lane runs steward from its worktree.",
        )
    return (*refusal, f" {SCRATCH}")
