"""`steward secret run` and `steward secret list`: the read path agents use for a vault entry (DESIGN §6.5).

A value passes only through a backend's pipe into steward's own process and on into the command's
environment: never argv, steward's output, the log or a refusal, which name an entry and never its value. The
vault's password reaches `keepassxc-cli` on its stdin only, and only one found where the caller's PATH has no
say (`located`). Steward execs the command, so it runs as it would on its own: the same process, terminal and
process group, every signal reaching it once, and its exit status steward's.
"""

from __future__ import annotations

import argparse
import csv
import errno
import getpass
import io
import os
import shutil
import signal
import subprocess
import sys
import warnings
from collections.abc import Mapping
from pathlib import Path
from typing import NoReturn

from steward import config, environment, events, lanes, log, process
from steward.config import Config, ConfigError
from steward.dispatch import Marked, Refusal, Refused, Written, parts
from steward.events import EventError
from steward.project import ProjectError, resolve
from steward.scrub import SecretError


def configure(parser: argparse.ArgumentParser) -> None:
    from steward.cli import global_options

    actions = parser.add_subparsers(title="actions", dest="action", metavar="<action>", required=True)
    run = actions.add_parser(
        "run",
        parents=[global_options()],
        help="run a command with vault entries in its environment",
        description="Exec <cmd> with each entry's field (password unless named) in its environment.",
    )
    run.add_argument("--env", action="append", default=[], type=_binding, metavar="NAME=<entry>[:field]")
    run.add_argument("argv", nargs="+", metavar="-- <cmd>")
    group = actions.add_parser(
        "list",
        parents=[global_options()],
        help="list a group's entry names and modified times, never values",
        description="List the entries under a vault group: modified time and name, never a value.",
    )
    group.add_argument("group")


def _binding(text: str) -> tuple[str, str, str]:
    """`NAME=<entry>[:field]` as the variable, the entry and its field: the password unless named."""
    name, equals, spec = text.partition("=")
    entry, _, field = spec.rpartition(":") if ":" in spec else (spec, "", "password")
    if not (name and equals and entry and field):
        raise argparse.ArgumentTypeError("takes NAME=<entry>[:field]")
    return name, entry, field


def run(args: argparse.Namespace) -> int:
    environ = dict(os.environ)
    try:
        root = resolve(args.project, environ, Path.cwd()).root
        return _list(root, args.group, environ) if args.action == "list" else _run(root, args, environ)
    except (Refused, ProjectError, ConfigError, EventError, SecretError, OSError, ValueError) as error:
        from steward.lanecmd import recordable  # which imports every backend

        print(log.inert(f"steward secret {args.action}: {recordable(*parts(error))}"), file=sys.stderr)
        return 1


def _run(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> NoReturn:
    project = config.load(root)
    for _, entry, _ in args.env:
        _allowed(project.agent_prefix, entry, "entry")
    backend = KeePassXC(project) if project.secret_backend == "keepassxc" else SecretService(project)
    env = dict(environ)
    for name, entry, field in args.env:
        _record(root, "secret.read", entry, {"entry": entry, "field": field}, environ)
        env[name] = os.fsdecode(backend.read(entry, field))
    for number in (signal.SIGPIPE, signal.SIGXFSZ):  # which CPython ignores, and an exec keeps ignored
        signal.signal(number, signal.SIG_DFL)
    try:
        os.execvpe(args.argv[0], args.argv, env)
    except OSError as error:  # its text names the PATH entry it tried, which a binding may have set
        failed = f"refused: the command could not be exec'd ({errno.errorcode.get(error.errno, error.errno)})"
        raise Refusal(*Marked((failed,)).marked("The command", Written(args.argv[0]))) from None


def _list(root: Path, group: str, environ: dict[str, str]) -> int:
    from steward.lanecmd import recordable  # which imports every backend

    group = group.rstrip("/")
    project = config.load(root)
    _allowed(project.agent_prefix, f"{group}/", "group")
    backend = KeePassXC(project)
    _record(root, "secret.list", group, {"group": group}, environ)
    for modified, name in backend.names(group):  # the vault's words, so a secret-shaped one is withheld
        print(log.shown(recordable(Written(modified), "  ", Written(name))))
    return 0


def _allowed(prefix: str, name: str, what: str) -> None:
    """Refuse `name` (an entry, or a group with its slash) outside `secrets.agent_prefix`, before any read."""
    if not prefix or not name.startswith(prefix):
        unset = "" if prefix else ", which project.toml leaves empty"
        refused = Marked((f"refused: the {what} is outside secrets.agent_prefix{unset}",))
        refused = refused.marked(f"The {what}", Written(name))
        raise Refusal(*refused.marked("secrets.agent_prefix", *((Written(prefix),) if prefix else ())))


def _record(root: Path, kind: str, name: str, data: dict, environ: Mapping[str, str]) -> None:
    """The access's event, by name only, written before the read, so no read goes unlogged."""
    lane = environment.role(environ, Path.cwd(), root, lanes.records(root))[1]
    events.append(
        root,
        kind,
        actor=lanes.actor(lane) if lane else "root",
        subject=f"secret:{name}",
        data=data,
        environ=environ,
    )


# Where KeePassXC.app keeps the CLI it bundles on macOS
KEEPASSXC_APP = "/Applications/KeePassXC.app/Contents/MacOS"


def located(project: Config, backend: type[SecretBackend]) -> str | None:
    """The backend's tool: the absolute path its `[secrets]` key gives, else the one on the system's default
    path or in KeePassXC.app, never on the caller's PATH. A lane sets that PATH, so a tool found there could
    be its own, and would get the vault's password and key file."""
    trusted = os.pathsep.join([os.confstr("CS_PATH") or "", KEEPASSXC_APP])
    return shutil.which(project.secret_tools[backend.key] or backend.name, path=trusted)


class SecretBackend:
    """One way to read a vault entry's field, by its path in the vault (`agents/<project>/<title>`), through a
    tool steward finds where the caller has no say (`located`)."""

    name: str
    key: str  # project.toml's [secrets] key for the tool's absolute path

    def __init__(self, project: Config):
        found = located(project, type(self))
        if not found:
            raise Refusal(f"refused: {self.name} is not found; set secrets.{self.key} to its absolute path")
        self.path = found

    def read(self, entry: str, field: str) -> bytes:
        raise NotImplementedError

    def _call(self, argv: list[str], what: str, name: str, password: bytes = b"") -> bytes:
        """What `argv` printed, from its pipe; a failure names the tool and `name`, never what it said."""
        with process.group(
            [self.path, *argv], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
        ) as child:
            said, _ = child.communicate(password)
        if child.returncode:
            raise Refusal(
                *Marked((f"refused: {self.name} could not read it (exit {child.returncode})",)).marked(
                    f"The {what}", Written(name)
                )
            )
        return said


class SecretService(SecretBackend):
    """The freedesktop Secret Service through `secret-tool`, which KeePassXC serves the agent vault's `agents`
    group on: an entry by its `Path` attribute, its password only, since that is all `secret-tool lookup`
    reads. KeePassXC writes `Path` from that exposed group down, `/` for the group itself, so `agents/app/api`
    is `/app/api` there."""

    name, key = "secret-tool", "secret_tool"

    def read(self, entry: str, field: str) -> bytes:
        if field.lower() != "password":
            raise Refusal(
                *Marked((f"refused: {self.name} reads an entry's password only",)).marked(
                    "The field", Written(field)
                )
            )
        return self._call(["lookup", "Path", "/" + entry.removeprefix(config.SECRET_GROUP)], "entry", entry)


COLUMNS = ("Group", "Title", "Last Modified")  # what `secret list` reads of an export


class KeePassXC(SecretBackend):
    """The agent vault (`<root>/vault/agents.kdbx`) through `keepassxc-cli`, with the machine's key file
    (`<root>/local/keys/agents.keyx`, never synced) and the vault's password, asked once per call on the
    terminal until `steward secret unlock` holds it (#373), and passed on stdin."""

    name, key = "keepassxc-cli", "keepassxc_cli"

    def __init__(self, project: Config):
        super().__init__(project)
        root = project.root
        self.vault, self.key_file = root / "vault" / "agents.kdbx", root / "local" / "keys" / "agents.keyx"
        self.password: bytes | None = None

    def read(self, entry: str, field: str) -> bytes:
        said = self._opened(["show", "-s", "-a", field], [entry], "entry", entry)
        return said.removesuffix(b"\n")  # the line break it ends the value with

    def names(self, group: str) -> list[tuple[str, str]]:
        """Each entry under `group` with its modified time. `show` and `ls` print no time, so this reads the
        vault's CSV export, values too, into steward's process, and keeps only names and times from it. An
        export that does not parse refuses in words of steward's alone, quoting none of it."""
        said = self._opened(["export", "-f", "csv"], [], "group", group)
        csv.field_size_limit(max(len(said), csv.field_size_limit()))  # a Notes field may hold a PEM bundle
        try:
            rows = csv.DictReader(io.StringIO(said.decode(errors="replace")))
            if not set(COLUMNS) <= set(rows.fieldnames or ()):
                raise csv.Error
            listed = [[row[column] for column in COLUMNS] for row in rows]
            if any(None in row for row in listed):  # a row short of a column
                raise csv.Error
        except csv.Error:
            raise Refusal(
                f"refused: the CSV {self.name} exported does not hold {', '.join(COLUMNS)} in every row"
            ) from None
        # Each path without the root group's name, which the export writes first
        paths = ((modified, "/".join([*parent.split("/")[1:], title])) for parent, title, modified in listed)
        return [(modified, path) for modified, path in paths if path.startswith(f"{group}/")]

    def _opened(self, command: list[str], after: list[str], what: str, name: str) -> bytes:
        """`keepassxc-cli <command> … <vault> <after>` with the key file and the password."""
        if self.password is None:
            self.password = os.fsencode(_typed(self.vault)) + b"\n"
        argv = [command[0], "-q", "-k", str(self.key_file), *command[1:], str(self.vault), *after]
        return self._call(argv, what, name, self.password)


def _typed(vault: Path) -> str:
    """The vault's password, typed at the terminal without echo; refused where there is none, rather than
    read from stdin, which is the child's."""
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            return getpass.getpass(f"Password for {vault}: ")
        except getpass.GetPassWarning:
            raise Refusal(
                f"refused: {KeePassXC.name} needs the password of {vault}, typed at a terminal, and there is "
                "none (`steward secret unlock` is #373)"
            ) from None
        except EOFError:  # Ctrl-D at the prompt
            raise Refusal(f"refused: no password was typed for {vault}") from None
