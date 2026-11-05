"""`steward secret run` and `steward secret list`: the read path agents use for a vault entry (DESIGN §6.5).

A value passes only through a backend's pipe into steward's own process and on into the child's environment,
or a mode-600 file the child's environment names and steward deletes once the child exits: never argv,
steward's output, the log or a refusal, which name an entry and never its value. The vault's password reaches
`keepassxc-cli` on its stdin only.
"""

from __future__ import annotations

import argparse
import contextlib
import csv
import getpass
import io
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import warnings
from collections.abc import Iterator, Mapping
from pathlib import Path

from steward import config, environment, events, lanes, log, process
from steward.config import ConfigError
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
        description="Run <cmd> with each entry's field (password unless named) in its environment: as the "
        "value (--env) or as the path of a mode-600 file holding it, deleted once <cmd> exits (--file).",
    )
    for option in ("--env", "--file"):
        run.add_argument(option, action="append", default=[], type=_binding, metavar="NAME=<entry>[:field]")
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


def _run(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    bindings = [(*binding, False) for binding in args.env] + [(*binding, True) for binding in args.file]
    prefix = config.load(root).agent_prefix
    for _, entry, _, _ in bindings:
        _allowed(prefix, entry, "entry")
    backend = chosen(root, environ)
    env, files = dict(environ), []
    try:
        for name, entry, field, to_file in bindings:
            _record(root, "secret.read", entry, {"entry": entry, "field": field}, environ)
            value = backend.read(entry, field)
            if to_file:
                descriptor, path = tempfile.mkstemp(prefix="steward-secret-")  # mode 600
                files.append(path)
                with os.fdopen(descriptor, "wb") as file:
                    file.write(value)
                value = os.fsencode(path)
            env[name] = os.fsdecode(value)
        return _child(args.argv, env)
    finally:
        for path in files:
            with contextlib.suppress(FileNotFoundError):  # the child may delete it itself
                os.unlink(path)


def _child(command: list[str], env: dict[str, str]) -> int:
    """Run `command` with `env` and return its exit code, a shell's for a signal. A signal that ends steward
    kills the child's group and returns here, so the caller still deletes its files (`process.cancel`)."""
    ended: list[int] = []

    def end(number: int, frame: object) -> None:
        ended.append(number)
        process.cancel()

    process.catch(end, signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
    try:
        with process.group(command, env=env) as child:
            code = child.wait()
    except process.Cancelled:
        return 128 + ended[0]
    return 128 - code if code < 0 else code


def _list(root: Path, group: str, environ: dict[str, str]) -> int:
    group = group.rstrip("/")
    _allowed(config.load(root).agent_prefix, f"{group}/", "group")
    _record(root, "secret.list", group, {"group": group}, environ)
    for modified, name in KeePassXC(root).names(group):
        print(log.shown(f"{modified}  {name}"))
    return 0


def _allowed(prefix: str, name: str, what: str) -> None:
    """Refuse `name` (an entry, or a group with its slash) outside `secrets.agent_prefix`, before any read."""
    if not prefix or not name.startswith(prefix):
        said = ("is ", Written(prefix)) if prefix else ("is not set",)
        raise Refusal(
            *Marked(
                (f"refused: the {what} is outside secrets.agent_prefix, which project.toml ", *said)
            ).marked(f"The {what}", Written(name))
        )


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


def chosen(root: Path, environ: Mapping[str, str]) -> SecretBackend:
    """The backend this host reads with: Secret Service on a Linux desktop, else `keepassxc-cli`."""
    return SecretService() if backend(environ)[0] == SecretService.name else KeePassXC(root)


def backend(environ: Mapping[str, str]) -> tuple[str, str]:
    """The name of the backend this host reads with, and why, as `doctor` shows them."""
    if sys.platform == "darwin":
        return KeePassXC.name, "macOS has no Secret Service"
    if not environ.get("DBUS_SESSION_BUS_ADDRESS"):
        return KeePassXC.name, "no session bus: DBUS_SESSION_BUS_ADDRESS is not set"
    if not shutil.which(SecretService.name, path=environ.get("PATH")):
        return KeePassXC.name, f"{SecretService.name} is not on PATH"
    return SecretService.name, f"a session bus and {SecretService.name} on PATH"


class SecretBackend:
    """One way to read a vault entry's field, by its path in the vault (`agents/<project>/<title>`)."""

    name: str

    def read(self, entry: str, field: str) -> bytes:
        raise NotImplementedError

    def _call(self, argv: list[str], what: str, name: str, password: bytes = b"") -> bytes:
        """What `argv` printed, from its pipe; a failure names the tool and `name`, never what it said."""
        with process.group(
            [self.name, *argv], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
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
    """The freedesktop Secret Service through `secret-tool`, which KeePassXC serves the agent vault's group
    on: an entry by its `Path` attribute, its password only, since that is all `secret-tool lookup` reads."""

    name = "secret-tool"

    def read(self, entry: str, field: str) -> bytes:
        if field.lower() != "password":
            raise Refusal(
                *Marked((f"refused: {self.name} reads an entry's password only",)).marked(
                    "The field", Written(field)
                )
            )
        return self._call(["lookup", "Path", entry], "entry", entry)


COLUMNS = ("Group", "Title", "Last Modified")  # what `secret list` reads of an export


class KeePassXC(SecretBackend):
    """The agent vault (`<root>/vault/agents.kdbx`) through `keepassxc-cli`, with the machine's key file
    (`<root>/local/keys/agents.keyx`, never synced) and the vault's password, asked once per call on the
    terminal until `steward secret unlock` holds it (#373), and passed on stdin."""

    name = "keepassxc-cli"

    def __init__(self, root: Path):
        self.vault, self.key = root / "vault" / "agents.kdbx", root / "local" / "keys" / "agents.keyx"
        self.password: bytes | None = None

    def read(self, entry: str, field: str) -> bytes:
        said = self._opened(["show", "-s", "-a", field], [entry], "entry", entry)
        return said.removesuffix(b"\n")  # the line break it ends the value with

    def names(self, group: str) -> Iterator[tuple[str, str]]:
        """Each entry under `group` with its modified time. `show` and `ls` print no time, so this reads the
        vault's CSV export, values too, into steward's process, and keeps only names and times from it."""
        said = self._opened(["export", "-f", "csv"], [], "group", group)
        rows = csv.DictReader(io.StringIO(said.decode(errors="replace")))
        if not set(COLUMNS) <= set(rows.fieldnames or ()):
            raise Refusal(f"refused: the CSV {self.name} exported has no {', '.join(COLUMNS)} columns")
        for row in rows:
            path = "/".join([*row["Group"].split("/")[1:], row["Title"]])  # without the root group's name
            if path.startswith(f"{group}/"):
                yield row["Last Modified"], path

    def _opened(self, command: list[str], after: list[str], what: str, name: str) -> bytes:
        """`keepassxc-cli <command> … <vault> <after>` with the key file and the password."""
        if self.password is None:
            self.password = os.fsencode(_typed(self.vault)) + b"\n"
        argv = [command[0], "-q", "-k", str(self.key), *command[1:], str(self.vault), *after]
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
