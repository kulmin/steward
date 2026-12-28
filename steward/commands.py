"""The registry of steward's subcommands (`COMMANDS`): what each is, the module that runs it, and who may run
it (`READ`, `WRITE`, `LANE`), which the command line parses and gates by (`cli`)."""

from __future__ import annotations

import argparse
import importlib
from collections.abc import Mapping
from typing import NamedTuple

READ, WRITE, LANE = "read", "write", "lane"


class Command(NamedTuple):
    """One subcommand, run by its `module` of steward: the module's function `configure` adds its arguments
    (none when None), `run` executes it and returns the exit code. The launcher has loaded every module but
    `view` and its pages (`viewpages`), whose web stack only its own command pays for (`bin/steward`).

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
    access: str | Mapping[str | None, str]  # None: without an action
    configure: str | None = "configure"
    run: str = "run"

    def load(self, parser: argparse.ArgumentParser) -> None:
        """Import the command's module, add its arguments to `parser` and set the function that runs it."""
        module = importlib.import_module(f"steward.{self.module}")
        if self.configure:
            getattr(module, self.configure)(parser)
        parser.set_defaults(run=getattr(module, self.run))


class AfterDashes(argparse.Action):
    """The command after the `--` that ends steward's options, as given: argparse drops the first `--` of a
    plain positional's values, so without the leading one `git log -- p` would run as `git log p`. Or, without
    the `--`, an action the argument's `const` names, which takes the global options alone."""

    def __call__(self, parser, namespace, values, option_string=None):
        if values and values[0] in (self.const or ()):
            from steward.cli import global_options  # which imports this module

            namespace.action, name = values[0], f"{parser.prog} {values[0]}"
            only = type(parser)(prog=name, description=self.help, parents=[global_options()])
            # Its own words would repeat what it was given, which may be a secret, and exit 2
            only.error = lambda _: parser.error(f"{values[0]} takes no argument but --project <dir>")
            return only.parse_args(values[1:], namespace)
        if values[:1] != ["--"] or len(values) < 2:
            parser.error("the command must follow --, which ends steward's options")
        if not values[1]:  # which no PATH and no file could exec
            parser.error("the command's name is empty")
        setattr(namespace, self.dest, values[1:])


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
    Command(  # the host's, whatever project it runs in, as its timer does
        "update",
        "update the installed steward to its branch on origin, as its timer does every few minutes, or place"
        " or remove that timer",
        "tooltimer",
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
    Command("cache", "manage the machine-local cache of the event logs", "cachecmd", {"rebuild": READ}),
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
    Command(  # READ: it runs each lane command as the command line does, whose own access then holds
        "hosted",
        "what the login key of a machine that sends lanes here is tied to, as sshd's forced command: run the "
        "lane command it sent, and nothing else",
        "hostedlogin",
        READ,
        configure=None,
    ),
    Command(
        "watch", "watch the project: print one line per change, for a Monitor to wake on", "watchcmd", WRITE
    ),
    Command(
        "inbox",
        "drain the lane reports delivered to the coordinator, acknowledging those it processed",
        "inboxcmd",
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
        "owner",
        {"request": WRITE, "resolve": WRITE},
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
    Command(  # LANE: its ticket is the caller's own, a lane's or root's
        "heavy",
        "run a build, test suite or render in the one line of this host's projects, or pause or resume them",
        "heavy",
        {None: LANE, "pause": WRITE, "resume": WRITE},
    ),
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
            **dict.fromkeys(("set", "create", "unlock", "remember", "forget", "drop-key-files"), WRITE),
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
