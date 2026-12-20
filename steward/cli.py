"""The `steward` command line: global options, the subcommand registry, and the read of a file a command is
given, or of stdin (`read`)."""

from __future__ import annotations

import argparse
import contextlib
import functools
import importlib
import os
import signal
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import AnyStr, NamedTuple

from steward import __version__, children, environment, lanes, log, project
from steward.project import ProjectError, resolve, stored, working_dir
from steward.refusals import Refused, Written, parts

READ, WRITE, LANE = "read", "write", "lane"


class Command(NamedTuple):
    """One subcommand, run by its `module` of steward: the module's function `configure` adds its arguments
    (none when None), `run` executes it and returns the exit code. The launcher has loaded every module but
    `view`, whose web stack only its own command pays for (`bin/steward`).

    `access` says who runs it, one per action for a command with actions: READ anyone, since it writes
    nothing to the project (the cache it refreshes is host-local and derived); WRITE only the project's
    coordinator; LANE anyone, but a caller that names a lane (`$STEWARD_LANE`, or `lane supervise`'s argument)
    only as a lane of the project that is not retired, a caller without a lane never under the root's
    `local/`, and only the coordinator supervises another lane.
    `configure` must not add a global option such as `--project`: every subparser already has them.
    """

    name: str
    help: str
    module: str
    access: str | Mapping[str, str]
    configure: str | None = "configure"
    run: str = "run"

    def load(self, parser: argparse.ArgumentParser) -> None:
        """Import the command's module, add its arguments to `parser` and set the function that runs it."""
        module = importlib.import_module(f"steward.{self.module}")
        if self.configure:
            getattr(module, self.configure)(parser)
        parser.set_defaults(run=getattr(module, self.run))


# Every subcommand registers here; later slices append theirs.
COMMANDS: list[Command] = [
    Command(  # also outside its root, never in a lane
        "init",
        "create a project root (project.toml, state/, rules/, drop/, a local git repository) or register one",
        "init",
        WRITE,
    ),
    Command(
        "doctor",
        "check the project and the environment: Orca, agent, role and dispatch backend",
        "doctor",
        READ,
    ),
    Command(  # without an action: every project registered here, not one, as the timer `on` places runs it
        "alarm",
        "notify the desktop of each project this host leases whose coordinator looks down (no watcher"
        " beating, or an inbox entry unacknowledged, for 10 minutes) on each of its runs across 10 minutes,"
        " or set up the timer that runs it",
        "alarm",
        READ,
    ),
    Command("log", "show the project's events in log order, optionally filtered", "log", READ),
    Command(  # by `$STEWARD_LANE` when set
        "note",
        "log a note: a judgement or an owner statement worth keeping",
        "log",
        LANE,
        configure="configure_note",
        run="run_note",
    ),
    Command("cache", "manage the machine-local cache of the event logs", "cache", {"rebuild": READ}),
    Command(
        "blob",
        "store content in the project's blob store, or print a stored blob",
        "blobs",
        {"put": WRITE, "cat": READ},
    ),
    Command(
        "lane",
        "start, steer and retire lanes, or report from inside one",
        "lanecmd",
        {
            **dict.fromkeys(("start", "send", "reply", "retire", "redispatch"), WRITE),
            **dict.fromkeys(("list", "show"), READ),
            **dict.fromkeys(("done", "ask", "heartbeat", "escalate", "check", "supervise"), LANE),
        },
    ),
    Command(
        "watch", "watch the project: print one line per change, for a Monitor to wake on", "watchcmd", WRITE
    ),
    Command(
        "inbox",
        "drain the lane reports delivered to the coordinator, acknowledging those it processed",
        "inbox",
        {"drain": WRITE},
    ),
    Command(
        "expect",
        "record what you expect by when, close an expectation, or list the open ones",
        "expect",
        {"add": WRITE, "close": WRITE, "list": READ},
    ),
    Command(
        "owner",
        "record what only the owner can give, instead of asking them, or resolve it",
        "expect",
        {"request": WRITE, "resolve": WRITE},
        configure="configure_owner",
        run="run_owner",
    ),
    Command(
        "now",
        "show the current state: lanes, PRs, questions, expectations, watchers and pins",
        "now",
        READ,
        configure=None,
    ),
    Command(
        "pin",
        "pin a current priority, shown by `steward now`; prints its id",
        "now",
        WRITE,
        configure="configure_pin",
        run="run_pin",
    ),
    Command("unpin", "remove a pin", "now", WRITE, configure="configure_unpin", run="run_unpin"),
    Command(  # ready and merge are WRITE: the coordinator's merge check and merge, under the lease
        "pr",
        "check a PR's merge readiness or squash it, reading GitHub, or wait for CI on its head, reading the"
        " cache",
        "pr",
        {"ready": WRITE, "merge": WRITE, "wait": READ},
    ),
    Command(  # LANE: the gate lane on the PR records, or root
        "gate",
        "record a gate's verdict when GitHub refused its review, or show the recorded verdicts",
        "gate",
        {"record": LANE, "show": READ},
    ),
    # LANE: each read is logged; WRITE: the owner creates, writes and unlocks the vault and keeps or removes
    # its password in the OS keyring at the root; READ: a lock writes nothing
    Command(
        "secret",
        "run a command with vault entries in its environment, print them as an MCP server's headers, read,"
        " write or list them, print an entry's TOTP code, create, unlock or lock the vault, or keep its"
        " password in the OS keyring or forget it",
        "secret",
        {
            **dict.fromkeys(("run", "header", "get", "show", "totp", "list"), LANE),
            **dict.fromkeys(("set", "create", "unlock", "remember", "forget"), WRITE),
            "lock": READ,
        },
    ),
    Command(  # WRITE: render writes a lane's MCP config beside its worktree
        "mcp",
        "list a role's MCP servers, or render them for a lane's agent",
        "mcp",
        {"list": READ, "render": WRITE},
    ),
    Command(  # LANE: the terminal `lane start` opens for an Orca lane runs it as that lane (ORCA_WORKTREE_ID)
        "launch",
        "run a Claude Orca lane's recorded launch, on its role's MCP servers, in the lane's terminal",
        "launch",
        LANE,
    ),
    Command(  # WRITE: the coordinator, at its root, and it records `root.started`
        "root",
        "start the root session, Claude or Codex, on the coordinator's MCP servers",
        "launch",
        WRITE,
        configure="configure_root",
        run="run_root",
    ),
    Command(  # WRITE: the coordinator, from the session that is to be the root
        "adopt",
        "make the agent session that runs this the coordinator, as one `steward root` started: check that it"
        " may be, then arm what is missing",
        "adopt",
        WRITE,
        configure=None,
    ),
    Command(  # WRITE: it writes the Codex root's home, in the root's local/
        "memory",
        "write the project's notes where a Codex root loads them",
        "memory",
        {"export": WRITE},
    ),
    Command(  # LANE: a lane writes its own reports, root any
        "report",
        "open a report and bank its sections and attachments as you go, or show and list reports",
        "report",
        {**dict.fromkeys(("write", "append", "attach"), LANE), **dict.fromkeys(("show", "list"), READ)},
    ),
    Command(
        "view", "serve the Now, Lanes, Reports, Log and Monitors pages on 127.0.0.1, read-only", "view", READ
    ),
    Command(  # show is WRITE too: it fetches the lease commit into the arbiter repo's checkout
        "lease",
        "show, take or release the project lease, which one machine at a time holds to coordinate",
        "leasecmd",
        dict.fromkeys(("show", "take", "release"), WRITE),
    ),
    Command(
        "handoff",
        "give up the lease, leaving nothing behind the next machine needs, and wait for Syncthing to sync",
        "handoff",
        WRITE,
    ),
    Command(
        "resume",
        "take the project over on this machine from the synced state: the tool, the sync, the lease, the"
        " code, memory and secrets, the cache and a run of its own",
        "resume",
        WRITE,
    ),
]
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
        self.exit(2, log.inert(f"{self.prog}: error: {log.recordable(Written(message))}") + "\n")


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
    parser = build_parser()
    args, unknown = parser.parse_known_args(argv)
    if unknown:  # never quoted: one may be a secret given where none is taken, as a value to `secret set` is
        parser.error(
            f"unrecognized arguments ({len(unknown)}), which steward does not repeat: one may be a secret"
        )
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
            return 1
        return args.run(args)
    finally:
        project.CWD = None  # a later command in this process reads its own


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
    role, lane, why = environment.role(environ, cwd, root, lanes.records(root))
    if access == LANE:  # a live lane is one this host's launch record holds, never the log's or the cache's
        if name == "lane supervise":  # role unknown, under local/ or outside the root, is no coordinator
            args.lane = lanes.resolve(root, args.lane)  # the record's own name, as it acts on it (#482)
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
        refused = lanes.write_gate(root, lane)[1] if lane else None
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
