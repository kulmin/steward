"""`steward secret`: the paths agents and the owner use for vault entries, and the agent that holds the vault
(§6.5).

A value passes only through a pipe into a steward process and on to the one place its command puts it: `run`'s
command's environment or a file only it holds, `get`'s new file, `show`'s terminal, or for `set` the agent and
the tool's stdin. Never argv, steward's other output, the log or a refusal, which name an entry and never its
value. Each tool is one found where the caller's PATH has no say (`secrettool.located`). No steward process a
lane starts asks for the vault's password: a lane chooses that process's PATH, its interpreter and LD_PRELOAD,
so it could fake the prompt. So `keepassxc-cli` runs only in the agent the owner starts at their own terminal
(`unlock`), which holds the password, what it read of project.toml and its own environment, and answers each
request on a socket only the owner's uid reaches, with the values of allowed entries alone. Steward execs the
command, so it runs as it would on its own: the same process, terminal and process group, every signal
reaching it once, and its exit status steward's; but a script without a `#!` line refuses: Python's
`os.execvpe`, unlike glibc's `execvp` and `execvpe`, never hands a file to `/bin/sh` (DESIGN §6.5). Where the
owner kept the vault's password in the OS keyring (`remember`), a command that needs the vault and finds no
agent starts one from it, with no prompt, through the keyring's own tool alone (#447).

This module holds the command line and the reads a lane runs: `run`, `header`, `get`, `show`, `totp` and
`list`. Each other job has a module of its own: the actions the owner runs at the root (`secretowner`), a
caller's read and its request to the agent (`secretclient`), the agent's start from the OS keyring
(`secretstart`), the agent itself (`secretagent`), its socket and the way to it (`secretsocket`), what a
request names and leaves (`secretrequest`), the vault through keepassxc-cli (`keepassxc`), the OS keyring
(`oskeyring`), the tools steward finds and calls (`secrettool`) and TOTP codes (`totpcode`).
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import json
import os
import re
import signal
import sys
from pathlib import Path
from typing import NoReturn

from steward import config, log, secretclient, secretowner, secretrequest, totpcode
from steward.config import ConfigError
from steward.events import EventError
from steward.project import ProjectError, resolve, working_dir
from steward.refusals import Marked, Refusal, Refused, Written, parts
from steward.scrub import SecretError

# `--file` bindings at most in one run: the descriptors of one answer, well below any system's limit for one
# message (Linux's SCM_MAX_FD is 253; macOS's is unverified)
FILES = 64

HEADER = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")  # a header's name, an HTTP token (RFC 9110)


def configure(parser: argparse.ArgumentParser) -> None:
    from steward.cli import global_options

    actions = parser.add_subparsers(title="actions", dest="action", metavar="<action>", required=True)
    run = actions.add_parser(
        "run",
        parents=[global_options()],
        help="run a command with vault entries in its environment or in files it inherits",
        description="Exec <cmd> with each entry's field (password unless named) in its environment, or for "
        "--file in a file of mode 600 that no name on disk reaches, the path it reads it at in NAME.",
    )
    run.add_argument("--env", action="append", default=[], type=_binding, metavar="NAME=<entry>[:field]")
    run.add_argument(
        "--file",
        action="append",
        default=[],
        type=_binding,
        metavar="NAME=<entry>[:field]",
        help="the value in a file the command inherits, at /dev/fd/<n> in NAME: a program that closes the "
        "descriptors it inherits, as ssh does, or hands the path to one that does not inherit them, finds "
        "nothing there, so give ssh its key through ssh-agent; on macOS each open of the path shares the "
        "descriptor's offset, so the value reads once per run: a second read starts where the first stopped; "
        f"{FILES} at most",
    )
    run.add_argument("argv", nargs=argparse.REMAINDER, action=_Command, metavar="-- <cmd>")
    header = actions.add_parser(
        "header",
        parents=[global_options()],
        help="print an MCP server's headers as JSON, each the value of a vault entry",
        description='Print {"NAME": value, …}, each NAME a header and its value the entry\'s field '
        "(password unless named), for an http MCP server's header helper (Claude's headersHelper, Codex's "
        "http_headers_helper), which runs it at each connection.",
    )
    header.add_argument("headers", nargs="+", type=_binding, metavar="NAME=<entry>[:field]")
    listed = actions.add_parser(
        "list",
        parents=[global_options()],
        help="list a group's entry names and modified times, and which hold a TOTP secret, no values",
    )
    listed.add_argument("group", metavar="<group>")
    written = actions.add_parser(
        "set",
        parents=[global_options()],
        help="write an entry's password, TOTP secret or URL, read from stdin alone",
        description="Write <entry>'s password, its TOTP secret as KeePassXC keeps it, or its URL, from "
        "stdin: typed without echo at a terminal, or piped.",
    )
    written.add_argument("entry", type=_entry, metavar="<entry>")
    written.add_argument(
        "--field",
        default="password",
        metavar="<field>",
        help=f"password; {totpcode.TOTP}, an otpauth://totp/ URI or a bare base32 seed; or url",
    )
    got = actions.add_parser(
        "get", parents=[global_options()], help="write an entry's password into a new file of mode 600"
    )
    got.add_argument("entry", type=_entry, metavar="<entry>")
    got.add_argument("--to-file", required=True, metavar="<path>", help="the new file, its command removes")
    shown = actions.add_parser(
        "show", parents=[global_options()], help="print an entry's password, for the owner at their terminal"
    )
    shown.add_argument("entry", type=_entry, metavar="<entry>")
    shown.add_argument("--reveal", action="store_true", required=True, help="print the password itself")
    coded = actions.add_parser(
        totpcode.TOTP, parents=[global_options()], help="print an entry's current TOTP code, never its secret"
    )
    coded.add_argument("entry", type=_entry, metavar="<entry>")
    actions.add_parser(
        "unlock",
        parents=[global_options()],
        help="start the agent that holds the vault, at your own terminal",
        description="Ask for the vault's password and start the agent that reads keepassxc-cli for steward.",
    )
    actions.add_parser("lock", parents=[global_options()], help="end the agent that holds the vault")
    actions.add_parser(
        "create",
        parents=[global_options()],
        help="make the project's vault and its key file, at your own terminal",
        description="Ask twice for a new password and make the vault with keepassxc-cli, a new key file of "
        "mode 600 under local/keys/ and a group for each level of secrets.agent_prefix.",
    )
    actions.add_parser(
        "remember",
        parents=[global_options()],
        help="keep the vault's password in the OS keyring, at your own terminal",
        description="Ask for the vault's password, check it, and keep it in the OS keyring, so that a "
        "command that needs the vault starts the agent with no prompt.",
    )
    actions.add_parser(
        "forget", parents=[global_options()], help="remove the vault's password from the OS keyring"
    )


class _Command(argparse.Action):
    """The command after the `--` that ends steward's options, as given: argparse drops the first `--` of a
    plain positional's values, so without the leading one `git log -- p` would run as `git log p`."""

    def __call__(self, parser, namespace, values, option_string=None):
        if values[:1] != ["--"] or len(values) < 2:
            parser.error("the command must follow --, which ends steward's options")
        if not values[1]:  # which no PATH and no file could exec
            parser.error("the command's name is empty")
        if not (namespace.env or namespace.file):  # every option comes before the `--`
            parser.error("the following arguments are required: --env or --file")
        setattr(namespace, self.dest, values[1:])


def _entry(text: str) -> str:
    """An entry's name, in UTF-8: no vault names one otherwise, and no event can hold it."""
    try:
        text.encode()
    except UnicodeEncodeError:
        raise argparse.ArgumentTypeError("takes an <entry> in UTF-8") from None
    return text


def field_of(spec: str) -> tuple[str, str]:
    """`<entry>[:field]` as the entry and its field, which follows the last colon: the password unless named.
    `run`, `header` and the MCP catalog (`mcp`) read a binding by this one grammar."""
    entry, _, field = spec.rpartition(":") if ":" in spec else (spec, "", "password")
    return entry, field


def _binding(text: str) -> tuple[str, str, str]:
    """`NAME=<entry>[:field]` as the variable, the entry and its field (`field_of`)."""
    name, equals, spec = text.partition("=")
    entry, field = field_of(spec)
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
        root = resolve(args.project, environ, working_dir()).root
        if args.action == "run":
            _run(root, args, environ)
        actions = {
            "header": _header,
            "set": secretowner.set_entry,
            "get": _get,
            "show": _show,
            totpcode.TOTP: _totp,
            "list": _list,
            "unlock": secretowner.unlock,
            "lock": secretclient.lock,
            "create": secretowner.create,
            "remember": secretowner.remember,
            "forget": secretowner.forget,
        }
        return actions[args.action](root, args, environ)
    except (Refused, ProjectError, ConfigError, EventError, SecretError, OSError, ValueError) as error:
        print(log.inert(f"steward secret {args.action}: {log.recordable(*parts(error))}"), file=sys.stderr)
        return 1


def _run(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> NoReturn:
    """Nothing is read until every refusal that needs no read and no exec has passed, the log's own checks
    included: so the run's one event, naming every entry, is written before the first read, by steward for
    Secret Service and by the agent for keepassxc. A failure of a read itself or of the exec itself can still
    refuse after a read, whatever its cause: a missing entry, PATH, the file, a NUL byte in a value or E2BIG,
    for example. Each `--file` value is in a file the command inherits at /dev/fd/<n>
    (`secretclient.values_of`)."""
    if len(args.file) > FILES:
        raise Refusal(f"refused: a run takes {FILES} --file bindings at most")
    project = config.load(root)
    bindings = [(name, {"entry": e, "field": f}) for name, e, f in args.env]
    bindings += [(name, {"entry": e, "field": f, "fd": True}) for name, e, f in args.file]
    for _, read in bindings:
        secretrequest.allowed(project.agent_prefix, read["entry"], "entry")
    values = secretclient.values_of(root, project, environ, {"reads": [read for _, read in bindings]})
    env = dict(environ)
    for (name, _), value in zip(bindings, values, strict=True):
        env[name] = value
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


def _header(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    """Print the headers as one JSON object, for the agent that runs this at an MCP server's connection and
    reads its stdout alone: each value read as `run` reads one, after its one event, which names the entries
    only. Refused before any read for a name no header takes, one named twice, or an entry outside the
    prefix; and after it, naming the header, for a value no header holds (a line break or a NUL), which would
    end the header early, so a header the server never sent rides on it."""
    project = config.load(root)
    names = [name for name, _, _ in args.headers]
    for name, entry, _ in args.headers:
        if not HEADER.fullmatch(name) or names.count(name) > 1:
            twice = " twice" if HEADER.fullmatch(name) else ", which is no header's name"
            refused = Marked((f"refused: a header is named{twice}",))
            raise Refusal(*refused.marked("The header", Written(name)))
        secretrequest.allowed(project.agent_prefix, entry, "entry")
    reads = [{"entry": entry, "field": field} for _, entry, field in args.headers]
    values = secretclient.values_of(root, project, environ, {"reads": reads})
    for name, value in zip(names, values, strict=True):
        if not set(value).isdisjoint("\r\n\0"):
            refused = Marked(("refused: the entry's value holds a line break or a NUL, which no header can",))
            raise Refusal(*refused.marked("The header", Written(name)))
    sys.stdout.write(json.dumps(dict(zip(names, values, strict=True))) + "\n")
    return 0


def _get(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    """Write the entry's password into a new file at `--to-file`, mode 600, whose path its `secret.read` event
    names and this host's record holds (`secretrequest.recorded`), so `doctor` flags the file while it is
    left. The file is made after the prefix check and before any read, never at a name that is taken (O_EXCL,
    a link's too), and removed again when a read refuses."""
    project = config.load(root)
    secretrequest.allowed(project.agent_prefix, args.entry, "entry")
    path = os.path.abspath(working_dir() / args.to_file)
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        refused = Marked(("refused: the file exists already; `--to-file` makes a new one",))
        raise Refusal(*refused.marked("The file", Written(path))) from None
    with open(descriptor, "wb") as file:
        try:
            request = {"reads": [{"entry": args.entry, "field": "password"}], "file": path}
            [value] = secretclient.values_of(root, project, environ, request, descriptor)
            file.write(os.fsencode(value))
            file.flush()  # here, so a write that fails removes the file
        except BaseException:
            with contextlib.suppress(OSError):
                if os.path.samestat(os.fstat(descriptor), os.lstat(path)):  # never one put in its place
                    os.unlink(path)
            raise
    return 0


def _show(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    """Print the entry's password, for the owner at a terminal of their own: refused under an agent's markers
    and unless stdin and stdout are both a terminal, before any read. The `secret.reveal` event is first."""
    secretowner.owned(environ, "the entry's password", 0, 1)
    project = config.load(root)
    secretrequest.allowed(project.agent_prefix, args.entry, "entry")
    request = {"reads": [{"entry": args.entry, "field": "password"}], "reveal": True}
    [value] = secretclient.values_of(root, project, environ, request)
    sys.stdout.buffer.write(os.fsencode(value) + b"\n")
    sys.stdout.flush()
    return 0


def _totp(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    """Print the entry's current TOTP code alone, read as `run` reads a value, after its one `secret.read`
    event: the agent reckons it from the entry's secret, which never leaves the agent
    (`keepassxc.KeePassXC._code`)."""
    project = config.load(root)
    secretrequest.allowed(project.agent_prefix, args.entry, "entry")
    [code] = secretclient.values_of(
        root, project, environ, {"reads": [{"entry": args.entry, "field": totpcode.TOTP}]}
    )
    print(code)
    return 0


def _list(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    """Each entry under the group with its modified time and, for one with a TOTP secret, `totp`, which the
    agent reads through `keepassxc-cli`: Secret Service has no search by group. Names are the vault's words,
    so a secret-shaped one is withheld."""
    project, group = config.load(root), args.group.rstrip("/")
    secretrequest.allowed(project.agent_prefix, f"{group}/", "group")
    if project.secret_backend != "keepassxc":
        raise Refusal(
            "refused: `steward secret list` reads through keepassxc-cli; Secret Service has no list"
        )
    names = secretclient.asked(
        root, {"list": group, "lane": secretrequest.caller_lane(root, environ)}, environ
    )["names"]
    for modified, name, *totp in names:
        # Never the agent's words: one unlocked before #532 sends none
        marked = [f"  {totpcode.TOTP}"] if totp else []
        print(log.shown(log.recordable(Written(modified), "  ", Written(name), *marked)))
    return 0
