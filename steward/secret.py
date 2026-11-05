"""`steward secret run` and `steward secret list`: the read path agents use for a vault entry (DESIGN §6.5).

A value passes only through a backend's pipe into steward's own process and on into the command's environment,
or a mode-600 file the command's environment names, under `<root>/local/secrets/`: never argv, steward's
output, the log or a refusal, which name an entry and never its value. The vault's password reaches
`keepassxc-cli` on its stdin only. Steward execs the command, so it runs as it would on its own: the same
process, terminal and process group, every signal reaching it once, and its exit status steward's.
"""

from __future__ import annotations

import argparse
import csv
import getpass
import io
import os
import shutil
import signal
import subprocess
import sys
import time
import warnings
from collections.abc import Mapping
from pathlib import Path
from typing import NoReturn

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
        description="Exec <cmd> with each entry's field (password unless named) in its environment: as the "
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


def _run(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> NoReturn:
    project = config.load(root)
    bindings = [(*binding, False) for binding in args.env] + [(*binding, True) for binding in args.file]
    for _, entry, _, _ in bindings:
        _allowed(project.agent_prefix, entry, "entry")
    backend = KeePassXC(root) if project.secret_backend == "keepassxc" else SecretService()
    if args.file:
        directory, run = _directory(root)
    env = dict(environ)
    for index, (name, entry, field, to_file) in enumerate(bindings):
        _record(root, "secret.read", entry, {"entry": entry, "field": field}, environ)
        value = backend.read(entry, field)
        if to_file:
            path = directory / str(index)
            with events.named(path):
                descriptor = os.open(
                    str(index), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=run
                )
            with os.fdopen(descriptor, "wb") as file:
                file.write(value)
            value = os.fsencode(path)
        env[name] = os.fsdecode(value)
    sys.stdout.flush()
    sys.stderr.flush()
    os.execvpe(args.argv[0], args.argv, env)


def _directory(root: Path) -> tuple[Path, int]:
    """This run's own directory, mode 700, under `secrets_dir`, and a descriptor of it. It is named by the PID
    of the sentinel forked first (`_sentinel`), which removes it once steward, and then the command steward
    execs, has exited, however it ends, so no file in it outlives the command. Nothing is made before the
    sentinel has left steward's session, so no signal to steward's group, a SIGKILL included, ends both."""
    secrets, top = secrets_dir(root)
    caught = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
    try:
        ready, detached = os.pipe()
        mask = signal.pthread_sigmask(signal.SIG_BLOCK, caught)  # until the sentinel ignores them
        try:
            parent, sentinel = os.getpid(), os.fork()
            if not sentinel:
                _sentinel(parent, top, caught, detached)
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, mask)
            os.close(detached)
        with os.fdopen(ready, "rb") as pipe:
            if not pipe.read(1):  # its end closed unwritten: the sentinel ended before it left the session
                raise Refusal("refused: the sentinel that removes `secret run --file`'s files did not start")
        directory = secrets / str(sentinel)
        with events.named(directory):
            os.mkdir(str(sentinel), 0o700, dir_fd=top)
            return directory, os.open(str(sentinel), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=top)
    finally:
        os.close(top)


def secrets_dir(root: Path) -> tuple[Path, int]:
    """`<root>/local/secrets/`, made mode 700, where every `secret run --file` keeps its files (decision 24),
    and a descriptor of it; a Codex lane's sandbox may write it (`plain.launch_args`)."""
    local = events.local_dir(root)
    secrets = local / "secrets"
    descriptor = events.beneath(local, secrets, make=True)
    os.fchmod(descriptor, 0o700)
    return secrets, descriptor


def _sentinel(parent: int, top: int, caught: tuple[int, ...], detached: int) -> NoReturn:
    """In the process `_directory` forks: wait until `parent` has exited, steward and then the command it
    execs, as the PID this process reports as its parent changes once it is adopted (by init or a subreaper),
    then remove the run's directory, `top`'s entry named by this PID. It knows no value and holds no file but
    `top`: it ignores the signals a terminal or a group sends, leaves steward's session, says so on
    `detached`, and closes every other descriptor, so it outlives whatever ends steward and holds no caller's
    pipe open."""
    try:
        for number in caught:
            signal.signal(number, signal.SIG_IGN)
        signal.pthread_sigmask(signal.SIG_UNBLOCK, caught)
        os.setsid()
        null = os.open(os.devnull, os.O_RDWR)
        for descriptor in (0, 1, 2):
            os.dup2(null, descriptor)
        os.write(detached, b"\0")
        os.closerange(3, top)
        os.closerange(top + 1, os.sysconf("SC_OPEN_MAX"))
        while os.getppid() == parent:
            time.sleep(0.05)
        shutil.rmtree(str(os.getpid()), dir_fd=top)
    finally:
        os._exit(0)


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
    """The freedesktop Secret Service through `secret-tool`, which KeePassXC serves the agent vault's `agents`
    group on: an entry by its `Path` attribute, its password only, since that is all `secret-tool lookup`
    reads. KeePassXC writes `Path` from that exposed group down, `/` for the group itself, so `agents/app/api`
    is `/app/api` there."""

    name = "secret-tool"

    def read(self, entry: str, field: str) -> bytes:
        if field.lower() != "password":
            raise Refusal(
                *Marked((f"refused: {self.name} reads an entry's password only",)).marked(
                    "The field", Written(field)
                )
            )
        return self._call(["lookup", "Path", "/" + entry.removeprefix(EXPOSED)], "entry", entry)


EXPOSED = "agents/"  # the vault group KeePassXC serves on Secret Service (DESIGN §6.5)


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
