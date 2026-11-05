"""`steward secret run`: the read path agents use for a vault entry (DESIGN §6.5).

A value passes only through `secret-tool`'s pipe into steward's own process and on into the command's
environment: never argv, steward's output, the log or a refusal, which name an entry and never its value. The
tool is one found where the caller's PATH has no say (`located`). No steward process a lane starts asks for
the vault's password: a lane chooses that process's PATH, its interpreter and LD_PRELOAD, so it could fake the
prompt. The `keepassxc` backend therefore refuses until #373's owner-started broker reads for it. Steward
execs the command, so it runs as it would on its own: the same process, terminal and process group, every
signal reaching it once, and its exit status steward's; but a script without a `#!` line refuses: Python's
`os.execvpe`, unlike glibc's `execvp` and `execvpe`, never hands a file to `/bin/sh` (DESIGN §6.5).
"""

from __future__ import annotations

import argparse
import errno
import os
import shutil
import signal
import subprocess
import sys
from pathlib import Path
from typing import NoReturn

from steward import config, environment, events, lanes, log, process
from steward.config import Config, ConfigError
from steward.dispatch import Marked, Refusal, Refused, Written, parts
from steward.events import EventError
from steward.project import ProjectError, resolve
from steward.scrub import SecretError

# What a `keepassxc` read says, before any event and any prompt, until #373's broker reads the vault
LOCKED = "refused: the vault is locked; unlock comes with `steward secret unlock` (#373)"


def configure(parser: argparse.ArgumentParser) -> None:
    from steward.cli import global_options

    actions = parser.add_subparsers(title="actions", dest="action", metavar="<action>", required=True)
    run = actions.add_parser(
        "run",
        parents=[global_options()],
        help="run a command with vault entries in its environment",
        description="Exec <cmd> with each entry's field (password unless named) in its environment.",
    )
    run.add_argument("--env", action="append", required=True, type=_binding, metavar="NAME=<entry>[:field]")
    run.add_argument("argv", nargs=argparse.REMAINDER, action=_Command, metavar="-- <cmd>")


class _Command(argparse.Action):
    """The command after the `--` that ends steward's options, as given: argparse drops the first `--` of a
    plain positional's values, so without the leading one `git log -- p` would run as `git log p`."""

    def __call__(self, parser, namespace, values, option_string=None):
        if values[:1] != ["--"] or len(values) < 2:
            parser.error("the command must follow --, which ends steward's options")
        if not values[1]:  # which no PATH and no file could exec
            parser.error("the command's name is empty")
        setattr(namespace, self.dest, values[1:])


def _binding(text: str) -> tuple[str, str, str]:
    """`NAME=<entry>[:field]` as the variable, the entry and its field: the password unless named."""
    name, equals, spec = text.partition("=")
    entry, _, field = spec.rpartition(":") if ":" in spec else (spec, "", "password")
    if not (name and equals and entry and field):
        raise argparse.ArgumentTypeError("takes NAME=<entry>[:field]")
    try:
        spec.encode()
    except UnicodeEncodeError:  # no vault names an entry so, and no event can hold it
        raise argparse.ArgumentTypeError("takes an <entry>[:field] in UTF-8") from None
    return name, entry, field


def run(args: argparse.Namespace) -> int:
    environ = dict(os.environ)
    try:
        _run(resolve(args.project, environ, Path.cwd()).root, args, environ)
    except (Refused, ProjectError, ConfigError, EventError, SecretError, OSError, ValueError) as error:
        from steward.lanecmd import recordable  # which imports every backend

        print(log.inert(f"steward secret {args.action}: {recordable(*parts(error))}"), file=sys.stderr)
        return 1


def _run(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> NoReturn:
    """Nothing is read until every refusal that needs no read and no exec has passed, the log's own checks
    included: so the run's one event, naming every entry, is written before the first read. A failure of a
    read itself or of the exec itself can still refuse after a read, whatever its cause: a missing entry,
    PATH, the file, a NUL byte in a value or E2BIG, for example."""
    project = config.load(root)
    for _, entry, _ in args.env:
        _allowed(project.agent_prefix, entry)
    if project.secret_backend == "keepassxc":
        raise Refusal(LOCKED)
    backend = SecretService(project)
    for _, _, field in args.env:
        if field.lower() != "password":  # all that `secret-tool lookup` reads
            refused = Marked((f"refused: {backend.name} reads an entry's password only",))
            raise Refusal(*refused.marked("The field", Written(field)))
    lane = environment.role(environ, Path.cwd(), root, lanes.records(root))[1]
    reads = [{"entry": entry, "field": field} for _, entry, field in args.env]
    actor = lanes.actor(lane) if lane else "root"
    events.append(root, "secret.read", actor=actor, data={"reads": reads}, environ=environ)
    env = dict(environ)
    for name, entry, _ in args.env:
        env[name] = os.fsdecode(backend.read(entry))
    for number in (signal.SIGPIPE, signal.SIGXFSZ):  # which CPython ignores, and an exec keeps ignored
        signal.signal(number, signal.SIG_DFL)
    try:
        os.execvpe(args.argv[0], args.argv, env)
    except (OSError, ValueError) as error:  # never its text: an OSError's names the PATH entry it tried
        failed = "refused: the command's arguments or environment could not be passed to it"  # a NUL, say
        if isinstance(error, OSError):
            why = errno.errorcode.get(error.errno, error.errno)
            failed = f"refused: the command could not be exec'd ({why})"
        raise Refusal(*Marked((failed,)).marked("The command", Written(args.argv[0]))) from None


def _allowed(prefix: str, entry: str) -> None:
    """Refuse an entry outside `secrets.agent_prefix`, before any read."""
    if not prefix or not entry.startswith(prefix):
        unset = "" if prefix else ", which project.toml leaves empty"
        refused = Marked((f"refused: the entry is outside secrets.agent_prefix{unset}",))
        refused = refused.marked("The entry", Written(entry))
        raise Refusal(*refused.marked("secrets.agent_prefix", *((Written(prefix),) if prefix else ())))


def located(project: Config) -> str | None:
    """`secret-tool`: the absolute path `secrets.secret_tool` gives, else the one on the system's default
    path, never on the caller's PATH. A lane sets that PATH, so a tool found there could be its own."""
    return shutil.which(project.secret_tool or SecretService.name, path=os.confstr("CS_PATH") or "")


class SecretService:
    """The freedesktop Secret Service through `secret-tool`, which KeePassXC serves the agent vault's `agents`
    group on: an entry by its `Path` attribute, its password only, since that is all `secret-tool lookup`
    reads. KeePassXC writes `Path` from that exposed group down, `/` for the group itself, so `agents/app/api`
    is `/app/api` there. The owner's desktop session unlocks it, never a prompt of steward's."""

    name = "secret-tool"

    def __init__(self, project: Config):
        found = located(project)
        if not found and project.secret_tool:
            wrong = f"refused: secrets.secret_tool names no executable {self.name}; correct that path"
            raise Refusal(*Marked((wrong,)).marked("secrets.secret_tool", Written(project.secret_tool)))
        if not found:
            raise Refusal(f"refused: {self.name} is not found; set secrets.secret_tool to its absolute path")
        self.path = found

    def read(self, entry: str) -> bytes:
        """The entry's password, as `secret-tool lookup` printed it, from its pipe; a failure names the tool
        and the entry, never what it said."""
        path = "/" + entry.removeprefix(config.SECRET_GROUP)
        with process.group(
            [self.path, "lookup", "Path", path],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        ) as child:
            said, _ = child.communicate()
        if child.returncode:
            raise Refusal(
                *Marked((f"refused: {self.name} could not read it (exit {child.returncode})",)).marked(
                    "The entry", Written(entry)
                )
            )
        return said
