"""`steward secret`: the paths agents and the owner use for vault entries, and the agent that holds the vault
(§6.5).

A value passes only through a pipe into a steward process and on to the one place its command puts it: `run`'s
command's environment or a file only it holds, `get`'s new file, `show`'s terminal, or for `set` the agent and
the tool's stdin. Never argv, steward's other output, the log or a refusal, which name an entry and never its
value. Each tool is one found where the caller's PATH has no say (`located`). No steward process a lane starts
asks for the vault's password: a lane chooses that process's PATH, its interpreter and LD_PRELOAD, so it could
fake the prompt. So `keepassxc-cli` runs only in the agent the owner starts at their own terminal (`unlock`),
which holds the password, what it read of project.toml and its own environment, and answers each request on a
socket only the owner's uid reaches, with the values of allowed entries alone. Steward execs the command, so
it runs as it would on its own: the same process, terminal and process group, every signal reaching it once,
and its exit status steward's; but a script without a `#!` line refuses: Python's `os.execvpe`, unlike glibc's
`execvp` and `execvpe`, never hands a file to `/bin/sh` (DESIGN §6.5). Where the owner kept the vault's
password in the OS keyring (`remember`), a command that needs the vault and finds no agent starts one from it,
with no prompt, through the keyring's own tool alone (#447).
"""

from __future__ import annotations

import argparse
import array  # noqa: F401 - socket.recv_fds and send_fds import it late; here, before any step
import base64
import contextlib
import csv
import ctypes
import datetime
import errno
import fcntl
import functools
import getpass
import hmac
import io
import json
import os
import re
import resource
import select
import shlex
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import warnings
import xml.etree.ElementTree as ET
from collections.abc import Callable
from pathlib import Path
from typing import BinaryIO, NoReturn

# `locks` loads here, before any step: a lock's refusal at the open-file limit (`locks.refused`) can load no
# module to word itself (#417)
from steward import config, environment, events, lanes, lease, locks, log, process, renewal, watch
from steward.config import Config, ConfigError
from steward.dispatch import SCRUBBED_NAMES
from steward.events import EventError
from steward.filesystem import probe
from steward.project import ProjectError, resolve, working_dir
from steward.refusals import Marked, Refusal, Refused, Written, parts
from steward.scrub import SecretError

# What a `keepassxc` read says, before any event and any prompt, when no agent holds the vault
LOCKED = (
    "refused: the vault is locked; the owner unlocks it with `steward secret unlock` at their own terminal"
)
IDLE = 3600  # seconds without an answered request after which the agent ends, suspended time included
WATCH = 2.0  # seconds at most between the agent's looks at its session and its idle time, and for a request
WAIT = 60  # seconds a caller waits for the agent or its lock, and a Secret Service lookup or unlock's check
# Seconds before the deadline its caller sends by which the agent ends a request's keepassxc-cli calls, so
# their refusal reaches a caller still waiting: more than a killed group's reap (process.REAP_WAIT) and a send
MARGIN = 5
LIMIT = 1 << 20  # bytes at most of a request or an answer: more than any environment can hold
VALUE = 1 << 16  # bytes at most of a value `set` writes: its request, however JSON escapes it, is under LIMIT
# `--file` bindings at most in one run: the descriptors of one answer, well below any system's limit for one
# message (Linux's SCM_MAX_FD is 253; macOS's is unverified)
FILES = 64
SOCKET = "agent.sock"  # in <root>/local/secret/
LOCK = "agent.lock"  # beside it, whose flock the agent holds for its life
KDBX = bytes.fromhex("03d9a29a67fb4bb5")  # every KDBX file's first bytes, a public signature
KEEPASSXC_APP = "/Applications/KeePassXC.app/Contents/MacOS"  # where KeePassXC.app keeps its CLI on macOS
COLUMNS = ("Group", "Title", "Last Modified", "TOTP")  # what the agent reads of an export
TOTP = "totp"  # the field whose value is an entry's current TOTP code, never its secret (#532)
# The attributes, matched as keepassxc-cli matches them, regardless of case, that hold an entry's TOTP secret
# in KeePassXC 2.8 (`Entry::updateTotp`): `otp`, the legacy `TOTP Settings` (an otpauth URI, KeeOTP's form
# or a period beside `TOTP Seed`) and KeePass 2.x's `TimeOtp-Secret-Base32`. No read hands them out
SEEDS = ("otp", "totp seed", "totp settings", "timeotp-secret-base32")
# Each field `set` writes as an attribute through an import (`KeePassXC._attribute`), as keepassxc-cli takes
# none on stdin and a value never goes in argv: the attribute's key, whether KeePassXC protects it, and each
# attribute it replaces, matched regardless of case. The URL holds no secret, as KeePassXC publishes it on the
# desktop path (DESIGN §6.5), but the MCP catalog reads it (#661)
ATTRIBUTES = {TOTP: ("otp", True, SEEDS), "url": ("URL", False, ("url",))}
WRITTEN = ("password", *ATTRIBUTES)  # every field `set` writes, so every one the MCP catalog may read (`mcp`)
VAULT = Path("vault", "agents.kdbx")  # below the root
UNMADE = (  # what resume and doctor say while `unmade`
    "the project has no vault here yet, so no lane reads a secret; where no other machine has one, the owner "
    "makes it with `steward secret create` at their own terminal"
)
# In `local/`, where no Codex lane writes: the resolved path of each file a `get --to-file` of this host
# made, which doctor flags while it names a file through no link (`left`): never a path a log names (#451)
MADE = "secret-files.json"
UNHELD = "refused: the request holds no descriptor, open for writing, of the file at the path it names"
SERVICE = "steward"  # the OS keyring entry's service; the vault's path tells one project's from another's
HEADER = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")  # a header's name, an HTTP token (RFC 9110)
# Each refusal of a command that needs the vault, finds no agent and starts none from the OS keyring (#447):
# the vault is locked, the keyring's cause, then both remedies where the keyring has one (`_unremembered`)
UNLOCK = "the owner unlocks it with `steward secret unlock` at their own terminal"
NO_LOGIN = (
    "steward sees no login of the owner's here to end an agent with (no XDG_RUNTIME_DIR, or on macOS a "
    "/dev/console that is not theirs), so it starts none from the OS keyring"
)
NO_KEYRING = (
    "this host has no OS keyring steward reads (Secret Service through secret-tool and gdbus, or on macOS "
    "the Keychain through security)"
)
KEPT = {  # what the keyring's look found but a password steward can read: its cause, and its remedy
    "missing": (
        "the OS keyring holds no password for it",
        "keeps its password there with `steward secret remember` at that terminal, so that steward "
        "unlocks it with no prompt",
    ),
    "locked": (
        "the OS keyring that holds its password is locked",
        "unlocks the OS keyring, as logging in does",
    ),
}
UNREACHED = "runs this where the OS keyring answers, as in their desktop session"
# The idle clock, which counts suspended time: macOS's monotonic clocks stop in sleep, so the wall clock there
_now = (lambda: time.clock_gettime(time.CLOCK_BOOTTIME)) if sys.platform.startswith("linux") else time.time

# DESIGN §6.5's table, the one source of every refusal on the way to the agent (#417). A refusal opens with
# its step's words (STEPS); then come the cause and fix of the first line of CAUSES that holds for the step,
# the errno (None: before the step) and the line's check, then the system's words where the line says so. A
# fix that opens with "refused:" stands alone; LOCKED is no agent; BITS is `locks.refused`'s form; `{wait}` is
# WAIT as it is at the refusal.
STEPS = {
    "socket": "refused: steward cannot make a socket to reach the agent",
    "prepare": "refused: steward cannot make {folder} a folder of mode 700",
    "cwd": "refused: steward cannot open the directory it runs in, to come back to it from the agent's "
    "folder",
    "chdir": "refused: steward cannot reach {folder}, the agent's folder",
    "connect": "refused: steward cannot connect to {socket}, the agent's socket",
    "come back": "refused: steward cannot come back from the agent's folder to the directory it runs in",
    "send": "refused: steward cannot send its request to the agent",
    "receive": "refused: steward cannot receive the agent's answer",
}
LINKED = "`readlink` finds a link there, which the step would read through"
OWNED = "`lstat` shows a directory whose `st_uid` is not steward's"
FREE, HELD = "the vault's lock is free", f"the vault's lock is held once {WAIT} seconds of tries have passed"
BITS = (
    "`locks.refused`'s form: the owner's bits back on `local/`, or the nearest directory of theirs above it, "
    "or, where another user owns that one, the permissions on the path to check"
)
OWNERS = ": another user owns it; give it back to yours (`chown`), or remove it, and steward makes it anew"
UNANSWERED = "refused: the agent gave no answer"
UNSTARTED = "steward cannot take the vault's lock, so it starts no agent"  # the cause of an agent's start
# What a request and an answer hold, which the agent states in every answer: raised with every change to them,
# so an agent and a caller of two versions never take each other's words for their own. An agent from before
# #664 states none, and a version request reaches it as a read without its lane, which it refuses
PROTOCOL = 1
# A request's kind and what it may hold beside it and its lane: any other refuses by name (#664)
KINDS = {"reads": ("file", "reveal"), "list": (), "write": ("value", *ATTRIBUTES)}
STALE = (
    "refused: the vault's agent runs older steward code, which cannot serve this, and the OS keyring cannot "
    f"start a new one with no prompt; `steward secret lock` ends it, then {UNLOCK}"
)
CAUSES = (  # (steps, errnos or None, check, cause and fix, whether the system's words follow)
    (
        ("prepare", "chdir"),
        None,
        LINKED,
        f": it is a link, so steward does not use it: {events.REMEDY}",
        False,
    ),
    (
        ("prepare",),
        ("EROFS",),
        None,
        ": its file system is read-only here, as a Codex lane's sandbox makes it; run this where it can be "
        "written, as at the owner's own terminal",
        False,
    ),
    (
        ("prepare", "chdir"),
        ("EEXIST", "ENOTDIR"),
        None,
        ": it, or a folder above it, is not a directory; move that away, and steward makes the folder anew",
        False,
    ),
    (("prepare",), ("EACCES", "EPERM"), OWNED, OWNERS, False),
    (("chdir",), ("EACCES",), OWNED, OWNERS, False),
    (
        ("chdir", "connect"),
        ("EPERM",),
        None,
        ": the system does not permit it (EPERM), which no permission bit or flag gives here, as a sandbox "
        "such as a Codex lane's refuses it; run this outside one, as at the owner's own terminal",
        True,
    ),
    (("prepare",), ("EPERM",), None, ": the system does not permit it (EPERM)", True),
    (("prepare", "chdir"), ("EACCES",), None, BITS, True),
    (("cwd", "come back"), ("EACCES",), None, "; run this from a directory it can read and search", True),
    (("chdir", "connect"), ("ENOENT",), None, LOCKED, False),
    (("connect",), ("ECONNREFUSED", "EAGAIN", "ENOTSOCK"), FREE, LOCKED, False),
    (
        ("connect",),
        ("ECONNREFUSED", "EAGAIN"),
        HELD,
        "refused: the agent took no connection in {wait} seconds, as other callers' requests fill its queue "
        "or an unlock is still at its prompt; try again once those are done, with fewer callers at once",
        False,
    ),
    (("send", "receive"), ("ECONNRESET", "EPIPE"), None, UNANSWERED, False),
    (tuple(STEPS), (), None, "", True),  # any other errno, of any step
)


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
        help=f"password; {TOTP}, an otpauth://totp/ URI or a bare base32 seed; or url",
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
        TOTP, parents=[global_options()], help="print an entry's current TOTP code, never its secret"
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
            "set": _set,
            "get": _get,
            "show": _show,
            TOTP: _totp,
            "list": _list,
            "unlock": _unlock,
            "lock": _lock,
            "create": _create,
            "remember": _remember,
            "forget": _forget,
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
    for example. Each `--file` value is in a file the command inherits at /dev/fd/<n> (`_values`)."""
    if len(args.file) > FILES:
        raise Refusal(f"refused: a run takes {FILES} --file bindings at most")
    project = config.load(root)
    bindings = [(name, {"entry": e, "field": f}) for name, e, f in args.env]
    bindings += [(name, {"entry": e, "field": f, "fd": True}) for name, e, f in args.file]
    for _, read in bindings:
        _allowed(project.agent_prefix, read["entry"], "entry")
    values = _values(root, project, environ, {"reads": [read for _, read in bindings]})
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
        _allowed(project.agent_prefix, entry, "entry")
    reads = [{"entry": entry, "field": field} for _, entry, field in args.headers]
    values = _values(root, project, environ, {"reads": reads})
    for name, value in zip(names, values, strict=True):
        if not set(value).isdisjoint("\r\n\0"):
            refused = Marked(("refused: the entry's value holds a line break or a NUL, which no header can",))
            raise Refusal(*refused.marked("The header", Written(name)))
    sys.stdout.write(json.dumps(dict(zip(names, values, strict=True))) + "\n")
    return 0


def _values(
    root: Path, project: Config, environ: dict[str, str], request: dict, held: int | None = None
) -> list[str]:
    """The values of `request`'s reads, whose entries the caller checked against the prefix, after its one
    event (`_logged`): for keepassxc, the agent's, which it writes and reads for the caller's lane; else
    steward's, which it writes before it reads through Secret Service, the password alone. The file `get`
    made, open on `held`, is recorded after the event, by the agent or by steward (`_recorded`). A read
    marked `fd` gives the path `/dev/fd/<n>` instead, of a file of mode 600 that holds the value and that no
    name on disk reaches (`_filed`), open on an inheritable descriptor above 0-2, so one of those closed stays
    closed for the command. The agent makes it in `<root>/local/secret/` and sends it over the socket, so a
    caller in a lane's sandbox, which may not write that folder, never does. With Secret Service steward
    makes it: there for an owner-side run, which no lane may touch, and for a lane's own run in its temp dir,
    which its sandbox lets it write: `$TMPDIR`, else /tmp."""
    lane, filed = _lane(root, environ), [bool(read.get("fd")) for read in request["reads"]]
    if project.secret_backend == "keepassxc":
        answer = _asked(root, {**request, "lane": lane}, environ, filed.count(True), held)
        values, fds = answer["values"], answer["files"]
    else:
        backend = SecretService(project)
        for read in request["reads"]:
            if read["field"].lower() != "password":  # all that `secret-tool lookup` reads
                refused = Marked((f"refused: {backend.name} reads an entry's password only",))
                raise Refusal(*refused.marked("The field", Written(read["field"])))
        files = []
        if any(filed):  # only a read that files a value prepares a folder, an owner-side run's local/secret/
            folder = Path(environ.get("TMPDIR") or "/tmp") if lane else _folder(root)
            files = [_filed(folder) for _ in range(filed.count(True))]
        kind, data = _logged(request)
        events.append(root, kind, actor=lanes.actor(lane), data=data, environ=environ)
        if "file" in request:
            _recorded(root, data["file"], held)
        values, made = [], iter(files)
        for read, fd in zip(request["reads"], filed, strict=True):
            said = backend.read(read["entry"])
            if fd:
                _filled(next(made), said)
            else:
                values.append(os.fsdecode(said))
        fds = [file.fileno() for file in files]
    given, sent = iter(values), iter(fds)
    # An inheritable copy, sharing the file's offset, above 0-2
    return [f"/dev/fd/{fcntl.fcntl(next(sent), fcntl.F_DUPFD, 3)}" if fd else next(given) for fd in filed]


def _filed(folder: Path) -> BinaryIO:
    """A new file of mode 600 in `folder`, made before any read, that no name on disk reaches: O_TMPFILE
    never names it, and where the filesystem or the system (macOS) lacks that, mkstemp's random name, which a
    leftover or a reused PID never meets, is unlinked at once. The folder's links are resolved first, since
    O_TMPFILE refuses a link (O_NOFOLLOW) and would leave the named way. It ends with the last process
    holding it, whatever ends that, so nothing is left to remove (DESIGN §6.5)."""
    return tempfile.TemporaryFile(dir=os.path.realpath(folder))


def _filled(file: BinaryIO, said: bytes) -> None:
    """`said` in `file`, rewound, so the command reads it from its start."""
    file.write(said)
    file.seek(0)  # which writes what the buffer holds


def _logged(request: dict) -> tuple[str, dict]:
    """The kind and data of the event of a request's reads, each name checked as text, as the agent takes it
    from a caller: `secret.reveal` for `show`, else `secret.read`, with the path of the file `get` writes."""
    reads = [{"entry": _text(read["entry"]), "field": _text(read["field"])} for read in request["reads"]]
    data = {"reads": reads, **({"file": _text(request["file"])} if "file" in request else {})}
    return ("secret.reveal" if request.get("reveal") is True else "secret.read"), data


def _recorded(root: Path, path: str, held: int | None) -> None:
    """Add the file `get --to-file` made at `path` to this host's record (MADE) by that path resolved, under
    its lock, dropping each entry no longer there (`left`). A caller may name any path, so only `held` proves
    the file is the one it made: a descriptor of the regular file at that absolute path, open for writing,
    which a lane's sandbox opens only where the lane writes anyway, never the vault, project.toml or the
    agent's lock."""
    try:
        made = None if held is None else os.fstat(held)
        writable = made is not None and fcntl.fcntl(held, fcntl.F_GETFL) & os.O_ACCMODE != os.O_RDONLY
        resolved = os.path.realpath(path)
        there = writable and os.path.isabs(path) and os.path.samestat(made, os.lstat(resolved))
    except OSError:
        there = False
    if not there or not stat.S_ISREG(made.st_mode):
        raise Refusal(UNHELD)
    local = events.local_dir(root)
    cause = "steward cannot take the lock of its record of the files `--to-file` makes, so it reads nothing"
    with locks.locked(local / f"{MADE}.lock", top=local, cause=cause):
        kept = [each for each in left(root) if each != resolved]
        events.replace(local / MADE, json.dumps([*kept, resolved]), top=local)


def left(root: Path) -> list[str]:
    """Each path in this host's record of the files `get --to-file` made (`_recorded`) that still resolves to
    itself, so no part of it is a link, and names a regular file: what doctor flags. A lane may swap a
    directory on its own path for a link to `vault/`, and a file's device and inode tell nothing then, as the
    vault's next save may take the inode of the file the lane removed (#451). A hand may write the record, so
    it counts only of its shape."""
    local = events.local_dir(root)
    paths = events.stored(local / MADE, [Path], top=local) or []
    return [path for path in paths if os.path.realpath(path) == path and os.path.isfile(path)]


def _set(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    """Make the entry's password, or its TOTP secret or URL (`KeePassXC._attribute`), the value on stdin
    (`_given`), through the agent alone, which writes the `secret.write` event first: steward writes no other
    field (WRITTEN), and writes through Secret Service are unverified (DESIGN §6.5). Every refusal that needs
    no value comes before stdin is read, a host's that does not hold the lease (§6.2) and a locked vault's
    too; only the agent's own checks, of the prefix it was unlocked with and of a TOTP secret's form, come
    after."""
    project = config.load(root)
    _allowed(project.agent_prefix, args.entry, "entry")
    if project.secret_backend != "keepassxc":
        raise Refusal(
            "refused: `steward secret set` writes through keepassxc-cli; writes through Secret Service are "
            "unverified"
        )
    field = args.field.lower()
    if field not in WRITTEN:
        refused = Marked((f"refused: {KeePassXC.name} writes an entry's password, TOTP secret or URL only",))
        raise Refusal(*refused.marked("The field", Written(args.field)))
    lease.hold(root, environ)  # only the holder writes the vault: re-read from origin each time
    with _reached(root, environ):  # a locked vault refuses before the value is read
        pass
    # A field but the password goes under its own key, which an agent unlocked before it was written (#532,
    # #661) refuses, never writing it as the password
    request = {"write": args.entry, ("value" if field == "password" else field): _given()}
    _asked(root, {**request, "lane": _lane(root, environ)}, environ)
    return 0


def _given() -> str:
    """The value on stdin, never quoted: typed without echo at a terminal, else piped, its one line break at
    the end dropped. keepassxc-cli reads it as one line, so a value that is empty, holds a line break or a
    NUL, is not UTF-8 or is over VALUE bytes refuses."""
    from steward.cli import stdin

    if os.isatty(0):
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)  # its fallback reads with echo on
            try:
                value = getpass.getpass("Value: ")
            except (getpass.GetPassWarning, EOFError):
                raise Refusal("refused: no value was typed without echo at the terminal") from None
    else:
        piped = stdin("pipe the value or type it at a terminal", VALUE + 2)
        value = piped.decode(errors="surrogateescape").removesuffix("\n")
    try:
        size = len(value.encode())
    except UnicodeEncodeError:
        raise Refusal("refused: the value is not UTF-8") from None
    if not value or size > VALUE or any(character in value for character in "\n\r\0"):
        raise Refusal(f"refused: the value must be one line of 1 to {VALUE} bytes, without a NUL")
    return value


def _get(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    """Write the entry's password into a new file at `--to-file`, mode 600, whose path its `secret.read` event
    names and this host's record holds (`_recorded`), so `doctor` flags the file while it is left. The file is
    made after the prefix check and before any read, never at a name that is taken (O_EXCL, a link's too), and
    removed again when a read refuses."""
    project = config.load(root)
    _allowed(project.agent_prefix, args.entry, "entry")
    path = os.path.abspath(working_dir() / args.to_file)
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        refused = Marked(("refused: the file exists already; `--to-file` makes a new one",))
        raise Refusal(*refused.marked("The file", Written(path))) from None
    with open(descriptor, "wb") as file:
        try:
            request = {"reads": [{"entry": args.entry, "field": "password"}], "file": path}
            [value] = _values(root, project, environ, request, descriptor)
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
    _owned(environ, "the entry's password", 0, 1)
    project = config.load(root)
    _allowed(project.agent_prefix, args.entry, "entry")
    request = {"reads": [{"entry": args.entry, "field": "password"}], "reveal": True}
    [value] = _values(root, project, environ, request)
    sys.stdout.buffer.write(os.fsencode(value) + b"\n")
    sys.stdout.flush()
    return 0


def _totp(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    """Print the entry's current TOTP code alone, read as `run` reads a value, after its one `secret.read`
    event: the agent reckons it from the entry's secret, which never leaves the agent (`KeePassXC._code`)."""
    project = config.load(root)
    _allowed(project.agent_prefix, args.entry, "entry")
    [code] = _values(root, project, environ, {"reads": [{"entry": args.entry, "field": TOTP}]})
    print(code)
    return 0


def _owned(environ: dict[str, str], seen: str, *streams: int) -> None:
    """Refuse unless the owner runs this at a terminal of their own: under an agent's markers in `environ`,
    where a terminal it reads would see `seen`, or when one of `streams` is no terminal. Orca's `ORCA_*` are
    no marker: the owner's own Orca terminal will do (#536). The refusal leads with the fix, says why in one
    clause, then names the command as typed and only the first marker, never all of them (#534)."""
    markers = sorted(name for name in environ if name in SCRUBBED_NAMES)
    if markers:
        why = f"a terminal an agent can read would see {seen}"
    elif not all(map(os.isatty, streams)):
        why = "stdin is no terminal" if streams == (0,) else "stdin and stdout are not both a terminal"
    else:
        return
    fix = "open a terminal outside any agent, `cd` to the project root and run the same command there"
    typed = Written(shlex.join(["steward", *sys.argv[1:]]))
    refused = Marked((f"refused: {fix}; {why}",)).marked("The command", typed)
    raise Refusal(*refused.marked("The first agent marker", *map(Written, markers[:1])))


def _list(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    """Each entry under the group with its modified time and, for one with a TOTP secret, `totp`, which the
    agent reads through `keepassxc-cli`: Secret Service has no search by group. Names are the vault's words,
    so a secret-shaped one is withheld."""
    project, group = config.load(root), args.group.rstrip("/")
    _allowed(project.agent_prefix, f"{group}/", "group")
    if project.secret_backend != "keepassxc":
        raise Refusal(
            "refused: `steward secret list` reads through keepassxc-cli; Secret Service has no list"
        )
    names = _asked(root, {"list": group, "lane": _lane(root, environ)}, environ)["names"]
    for modified, name, *totp in names:
        marked = [f"  {TOTP}"] if totp else []  # never the agent's words: one unlocked before #532 sends none
        print(log.shown(log.recordable(Written(modified), "  ", Written(name), *marked)))
    return 0


def _lock(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    """Ask the agent to end, then wait for the lock it holds for its life: success means none holds it. The
    agent is asked first, so a folder that cannot be prepared (`_folder`) still lets a live one end."""
    with contextlib.suppress(NoAgent):  # none answers: none runs, or an unlock is at its prompt
        _asked(root, {"lock": True}, None)
    cause = "steward cannot take the vault's lock, so it cannot tell whether the agent ended"
    with locks.locked(_folder(root) / LOCK, top=events.local_dir(root), cause=cause, timeout=WAIT) as free:
        if not free:
            raise Refusal(
                "refused: the agent did not end, or an unlock is still at its prompt; ending the session "
                "it was unlocked in ends it"
            )
    return 0


def _create(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    """Make the project's vault with `keepassxc-cli db-create`, protected by a password the owner types twice
    at their own terminal and a new key file, then a group for each level of `secrets.agent_prefix` (#466).
    As for `unlock`, a lane's process never asks: agent markers or no terminal refuse; and every check that
    needs no password comes before the prompt: the tool, the prefix, and no vault or key file already there,
    a link included. The password goes onto the tool's stdin alone. Everything it makes is the owner's alone
    from the start (umask 077); keepassxc-cli makes the key file mode 400, set to 600 after. The tool never
    writes at either path: the vault and its key file are made, groups included, in a folder of this run's
    own beside each, then linked in, key file first, as a link never replaces a name. So a vault or a key
    file put there meanwhile, by Syncthing or a second create, refuses and stays as it was; a key file this
    run linked in before its vault's link failed, by a refusal or any other error, is removed. A failure, or
    a SIGINT, SIGTERM or SIGHUP while the tool runs, which ends the tool, then removes this run's folders and
    only then acts, leaves neither path made, so a rerun goes ahead; one after the last call lets both be
    linked in first. Only a signal steward does not catch, as SIGKILL or SIGQUIT, or a power loss leaves this
    run's folders, under dot-names no rerun reads."""
    _owned(environ, "the vault's password", 0)
    project = config.load(root)
    vault = KeePassXC(project)
    if not project.agent_prefix:
        raise Refusal(
            "refused: secrets.agent_prefix is empty, so agents could read no group of the vault; set it in "
            'project.toml first, for example "agents/<project>/"'
        )
    then = (  # the next step: none on secret-service, where remember and unlock refuse
        "; `steward secret remember` keeps the vault's password in the OS keyring, or `steward secret "
        "unlock` opens it"
        if project.secret_backend == "keepassxc"
        else ""
    )
    kdbx, key = vault.vault, vault.key_file
    if not unmade(root):
        raise Refusal(f"refused: a vault is already at {kdbx}{then}")
    if os.path.lexists(key):
        raise Refusal(
            f"refused: a key file is already at {key}, and a new vault gets a new one; move it away first"
        )
    mask = os.umask(0o077)
    try:
        kdbx.parent.mkdir(exist_ok=True)
        key.parent.mkdir(exist_ok=True)
        _hardened()
        typed = _typed(kdbx, "New password for")
        if _typed(kdbx, "Repeat the password for") != typed:
            raise Refusal("refused: the two passwords typed differ; nothing was made")
        vault.password = os.fsencode(typed) + b"\n"
        stops: list[int] = []

        def stop(number: int, frame: object) -> None:  # the run's folders go first, then the signal acts
            stops.append(number)
            process.cancel()

        signals = {
            number: signal.getsignal(number) for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
        }
        process.catch(stop, *signals)
        folders: list[Path] = []
        try:
            for path in (kdbx, key):
                folders.append(Path(tempfile.mkdtemp(prefix=f".{path.name}.", dir=path.parent)))
            vault.vault, vault.key_file = folders[0] / kdbx.name, folders[1] / key.name
            made = [
                vault.path,
                "db-create",
                "-q",
                "--set-key-file",
                str(vault.key_file),
                "-p",
                str(vault.vault),
            ]
            by, levels = time.monotonic() + WAIT, project.agent_prefix.rstrip("/").split("/")
            # db-create reads the password twice, as typed and repeated
            _called(vault.name, made, vault.password * 2, "vault", str(kdbx), by, "write")
            os.chmod(vault.key_file, 0o600)
            for depth in range(1, len(levels) + 1):
                group = "/".join(levels[:depth])
                vault.call(["mkdir"], [group], "group", group, by)
            _placed(vault.key_file, key, "key file")
            try:
                _placed(vault.vault, kdbx, "vault")
            except BaseException:  # any error: the key file placed is this run's, unless one took its name
                with contextlib.suppress(FileNotFoundError):
                    if os.path.samestat(os.lstat(key), os.lstat(vault.key_file)):
                        key.unlink()
                raise
        finally:
            for folder in folders:
                shutil.rmtree(folder)
            for number, handler in signals.items():
                signal.signal(number, handler)
            if stops:
                process.leave(stops[0], None)
    finally:
        os.umask(mask)
    print(
        f"created: the vault at {kdbx}, with the group {project.agent_prefix}, and its key file at {key}, "
        f"mode 600, which never syncs: copy it to each other machine by hand{then}"
    )
    return 0


def _placed(made: Path, path: Path, what: str) -> None:
    """`made` linked in at `path`, which a link never replaces: a name already there refuses."""
    try:
        os.link(made, path)
    except FileExistsError:
        raise Refusal(
            f"refused: a {what} was put at {path} meanwhile, and steward never replaces one; it kept nothing "
            "it made"
        ) from None


def _remember(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    """Keep the vault's password in the OS keyring, typed at the owner's own terminal and checked with
    `keepassxc-cli ls` first, so a command that needs the vault starts the agent from it with no prompt
    (#447). As for `unlock`, a lane's process never asks: agent markers or no terminal refuse; and every check
    that needs no password comes before the prompt: the backend, the tool, the keyring's tools and its look,
    the vault and its key file. The password goes to the keyring's tool on stdin alone."""
    _owned(environ, "the vault's password", 0)
    project = config.load(root)
    if project.secret_backend != "keepassxc":
        raise Refusal("refused: secrets.backend is secret-service, which has no agent to unlock")
    vault, found = KeePassXC(project), keyring(project)
    if found is None:
        unlock = "the owner unlocks the vault with `steward secret unlock` at their own terminal"
        raise Refusal(f"refused: {NO_KEYRING}; {unlock}")
    found.look()  # one it cannot reach refuses before the prompt
    _openable(vault)
    _hardened()
    typed = os.fsencode(_typed(vault.vault))
    vault.password = typed + b"\n"
    vault.call(["ls"], [], "vault", str(vault.vault), time.monotonic() + WAIT)  # a wrong one is kept nowhere
    found.store(typed)
    if found.look() != "stored":
        raise Refusal("refused: the OS keyring does not show the password steward gave it; it may be locked")
    print(
        "remembered: a command that needs the vault starts the agent from the OS keyring with no prompt, "
        "until `steward secret forget`"
    )
    return 0


def _forget(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    """Remove the vault's password from the OS keyring, so no command starts the agent from it again. An agent
    it started keeps the password until it ends (`lock`). Its tool's exit, non-zero where there is none,
    tells nothing: the look after it does."""
    found = keyring(config.load(root))
    if found is None:
        raise Refusal(f"refused: {NO_KEYRING}")
    found.remove()
    if found.look() != "missing":
        raise Refusal(
            "refused: the OS keyring still holds the vault's password, as it is locked; unlock it first"
        )
    return 0


def unmade(root: Path) -> bool:
    """Whether nothing is at the vault's path, not even a link to nothing: what resume, doctor and `create`
    ask (#584). A path steward cannot look at refuses (`filesystem.probe`), as does a folder that is a link to
    nothing, such as one on a disk not mounted, through which any look finds nothing."""
    vault = root / VAULT
    if probe(stat.S_ISLNK, vault.parent, follow=False) and not probe(lambda mode: True, vault.parent):
        raise Refused(
            f"{vault.parent} is a link to nothing, so steward cannot tell whether the project has a vault; "
            "restore what it links to"
        )
    return not probe(lambda mode: True, vault, follow=False)


def autonomy(project: Config, environ: dict[str, str]) -> tuple[str, ...]:
    """Doctor's `secret.keyring` line: whether a command that needs the vault starts the agent from the OS
    keyring with no prompt (#447): a vault to unlock first (`unmade`), then, as `_remembered` decides, the
    owner's login in `environ` and the keyring's look, which reads no password."""
    if project.secret_backend != "keepassxc" or not project.agent_prefix:
        return "OK", "unused: only keepassxc's agent unlocks from it, while secrets.agent_prefix is set"
    try:
        if unmade(project.root):
            return "WARN", f"off: {UNMADE}"
    except Refused as error:
        return "WARN", "off: ", *parts(error)
    if _login(environ) is None:
        return "OK", f"off: {NO_LOGIN}"
    found = keyring(project)
    if found is None:
        return "OK", f"off: {NO_KEYRING}"
    try:
        state = found.look()
    except Refusal as error:
        return "OK", f"off: {_unreached(error, 'look into')}"
    return {
        "stored": ("OK", "on: the OS keyring holds the vault's password, so the agent starts with no prompt"),
        "missing": (
            "OK",
            "off: the OS keyring holds no password for the vault; `steward secret remember` keeps it",
        ),
        "locked": ("WARN", f"the vault's password is in the OS keyring, but {KEPT['locked'][0]}: unlock it"),
    }[state]


def stale(root: Path) -> bool:
    """Whether the project's agent runs steward code other than this host's now (`renewal._code`), by its
    answer to a version request, which reads nothing, logs nothing and leaves its idle hour as it was: one
    from before #664 refuses it (`Stale`). False when none answers; any other refusal is raised."""
    try:
        return _answered(root, {"version": True}, None)["code"] != renewal._code()
    except NoAgent:
        return False
    except Stale:
        return True


def renew(root: Path, environ: dict[str, str]) -> None:
    """`steward watch tool`'s, at each tick while it runs this host's code (`renewal.changed`), so it never
    starts an agent on older code: once the project's agent runs other code than this host's (`stale`), as
    after an update, end it and start the next on this code from the OS keyring (`_renewed`). One only the
    owner's unlock starts again runs on, which doctor's `secret.agent` line warns of (`agent`)."""
    project = config.load(root)
    if project.secret_backend != "keepassxc" or renewal.changed() is not None or not stale(root):
        return
    with contextlib.suppress(Stale):
        _renewed(root, environ)


def agent(project: Config) -> tuple[str, ...]:
    """Doctor's `secret.agent` line: WARN while the project's agent runs other code than this host's
    (`stale`), naming `steward secret lock`, or when steward cannot ask it."""
    if project.secret_backend != "keepassxc" or not project.agent_prefix:
        return "OK", "unused: only keepassxc has an agent, while secrets.agent_prefix is set"
    try:
        if not stale(project.root):
            return "OK", "no agent of the vault runs other steward code than this host's"
    except Refusal as error:
        return "WARN", "steward cannot ask the vault's agent which code it runs: ", *parts(error)
    return (
        "WARN",
        f"the vault's agent runs other steward code than this host's, as from before an update; `steward "
        f"secret lock` ends it, then {UNLOCK}",
    )


def _allowed(prefix: str, name: str, what: str) -> None:
    """Refuse `name` (an entry, or a group with its slash) outside `secrets.agent_prefix`, before any read."""
    if not prefix or not name.startswith(prefix):
        unset = "" if prefix else ", which project.toml leaves empty"
        refused = Marked((f"refused: the {what} is outside secrets.agent_prefix{unset}",))
        refused = refused.marked(f"The {what}", Written(name))
        raise Refusal(*refused.marked("secrets.agent_prefix", *((Written(prefix),) if prefix else ())))


def _lane(root: Path, environ: dict[str, str]) -> str | None:
    """The caller's lane by §2's role rule, which the caller's environment and cwd decide."""
    return environment.role(environ, working_dir(), root, lanes.records(root))[1]


def located(name: str, configured: str) -> str | None:
    """The tool `name`: the absolute path its `[secrets]` key gives (`configured`), else the one on the
    system's default path or, for keepassxc-cli, in KeePassXC.app; never on the caller's PATH. A lane sets
    that PATH, so a tool found there could be its own."""
    trusted = [os.confstr("CS_PATH") or "", *([KEEPASSXC_APP] if name == KeePassXC.name else [])]
    return shutil.which(configured or name, path=os.pathsep.join(trusted))


def _tool(name: str, key: str, configured: str) -> str:
    """`located`'s tool, or a refusal naming the key that takes its path."""
    found = located(name, configured)
    if not found and configured:
        wrong = f"refused: secrets.{key} names no executable {name}; correct that path"
        raise Refusal(*Marked((wrong,)).marked(f"secrets.{key}", Written(configured)))
    if not found:
        raise Refusal(f"refused: {name} is not found; set secrets.{key} to its absolute path")
    return found


class SecretService:
    """The freedesktop Secret Service through `secret-tool`, which KeePassXC serves the agent vault's `agents`
    group on: an entry by its `Path` attribute, its password only, since that is all `secret-tool lookup`
    reads. KeePassXC writes `Path` from that exposed group down, `/` for the group itself, so `agents/app/api`
    is `/app/api` there. The owner's desktop session unlocks it, never a prompt of steward's: a lookup
    that a locked item's prompt holds is ended at WAIT seconds, as a request's `keepassxc-cli` calls are at
    the agent's deadline for it (`_serve`)."""

    name = "secret-tool"

    def __init__(self, project: Config):
        self.path = _tool(self.name, "secret_tool", project.secret_tool)

    def read(self, entry: str) -> bytes:
        """The entry's password, as `secret-tool lookup` printed it, from its pipe (`_called`)."""
        path = "/" + entry.removeprefix(config.SECRET_GROUP)
        argv, by = [self.path, "lookup", "Path", path], time.monotonic() + WAIT
        return _called(self.name, argv, b"", "entry", entry, by, "read")


def _called(
    tool: str, argv: list[str], given: bytes, what: str, name: str, by: float, verb: str, fds: tuple = ()
) -> bytes:
    """What `argv`, which would `verb` it, printed, `given` on its stdin, never in argv, and the descriptors
    `fds` open in it, by the deadline `by` (time.monotonic's): a call that has not answered by then, as a
    locked item's prompt keeps it, is ended, its whole process group SIGKILLed as `process.group` leaves it,
    and none starts once it has passed. A failure or a timeout names `tool` and the `what` called `name`,
    never what the tool said, part of a value included; a failure keeps the tool's exit code (`Exited`), by
    which the Keychain tells causes apart."""
    said = None
    if (left := by - time.monotonic()) > 0:
        pipes = {"stdin": subprocess.PIPE, "stdout": subprocess.PIPE, "stderr": subprocess.DEVNULL}
        with (
            process.group(argv, pass_fds=fds, **pipes) as child,
            contextlib.suppress(subprocess.TimeoutExpired),
        ):
            said, _ = child.communicate(given, timeout=left)
    if said is None:
        failed = f"refused: {tool} gave no answer in time; it may be locked or waiting on a prompt"
    elif child.returncode:
        failed = Marked((f"refused: {tool} could not {verb} it (exit {child.returncode})",))
        raise Exited(child.returncode, *failed.marked(f"The {what}", Written(name)))
    else:
        return said
    raise Refusal(*Marked((failed,)).marked(f"The {what}", Written(name)))


class Exited(Refusal):
    """A tool that exited non-zero (`_called`), with its exit code."""

    def __init__(self, code: int, *parts: str):
        super().__init__(*parts)
        self.code = code


class NoAgent(Refusal):
    """No agent answers at the socket, and none started from the OS keyring: the vault is locked."""


class Stale(Refusal):
    """The agent refused a request in a protocol older than the caller's (PROTOCOL): it runs older code."""


def _connected(root: Path) -> socket.socket:
    """A client connected to the agent's socket; NoAgent when none answers. A connection the system refuses
    while the vault's lock is held finds an agent busy, or an unlock at its prompt over a killed agent's
    socket: a full queue of callers refuses with EAGAIN on Linux and, on macOS (XNU's `unp_connect`), with
    ECONNREFUSED, as a socket nothing listens on does, so only the lock tells the two apart. That connection
    is tried again until WAIT seconds have passed (#419). A file of another kind at the socket's name refuses
    the same way on Linux, and on macOS with ENOTSOCK, which no queue gives, so it is never tried again
    (#614). Each step, the socket's making, the chdir that reaches the folder and the connect, refuses by its
    line of CAUSES (`_refusal`)."""
    folder, by = root / "local" / "secret", time.monotonic() + WAIT
    while True:
        try:
            client = socket.socket(socket.AF_UNIX)
        except OSError as error:
            raise _refusal(folder, "socket", error) from None
        client.settimeout(WAIT)
        try:
            _unlinked(folder, "chdir")
            with _within(folder):
                client.connect(SOCKET)
            return client
        except OSError as error:
            refused = error
        except BaseException:
            client.close()
            raise
        client.close()
        line = _cause(folder, "connect", refused)  # one look at the lock per try, which its refusal names
        if line[2] != HELD or time.monotonic() >= by:
            raise _refusal(folder, "connect", refused, line=line)
        time.sleep(0.05)


def _reached(root: Path, environ: dict[str, str]) -> socket.socket:
    """A client connected to the agent; with none, after one started from the OS keyring (`_remembered`)."""
    try:
        return _connected(root)
    except NoAgent:
        _remembered(root, *_startable(root, environ))
    return _connected(root)


def _startable(root: Path, environ: dict[str, str]) -> tuple[KeePassXC, Path, Callable[[], bool], Keyring]:
    """The pre-flight of an agent's start from the OS keyring (#447): every step of it that can refuse before
    the next agent's own process and reads no secret, so a caller that cannot start one refuses before any
    agent is ended (`_renewed`, #664): /dev/null on a closed descriptor of 0-2 (`_stdio`); the owner's login
    the agent ends with (`_login`), the keyring's tools (`keyring`) and its look (`_keyed`); keepassxc-cli
    (`KeePassXC`); the folder (`_folder`); the open of the vault's lock for writing, as the start opens it,
    never waiting on the flock a live agent holds for its life; an AF_UNIX socket made, never bound; the
    working directory and the chdir into the folder (`_within`); anything but a socket at the socket's name
    (`_unplanted`); the vault and its key file (`_openable`, #423). So a caller in a Codex lane's sandbox,
    which may not write the folder, refuses here by the open's cause under Landlock, which governs no chmod,
    or by the folder's on a read-only mount. The `KeePassXC`, folder, login and keyring the start
    (`_remembered`) takes."""
    _stdio()
    project = config.load(root)
    present, found = _keyed(project, environ)
    vault, folder = KeePassXC(project), _folder(root)
    try:
        with (
            locks.locked(folder / LOCK, top=events.local_dir(root), cause=UNSTARTED, timeout=0),
            socket.socket(socket.AF_UNIX),
            _within(folder),
        ):
            _unplanted(folder)
            _openable(vault)
    except OSError as error:
        raise _unstarted(error) from None
    return vault, folder, present, found


def _remembered(
    root: Path, vault: KeePassXC, folder: Path, present: Callable[[], bool], found: Keyring
) -> None:
    """Start the agent with the vault's password from the OS keyring, with no prompt, for a command that needs
    the vault and found no agent (#447), once its pre-flight (`_startable`) passed; else NoAgent, naming both
    remedies (`_unremembered`). After it come only the hold of the vault's lock, a pipe and two forks, which
    the system refuses only at a limit it has met, then the agent's own process (`_agent`): the password read
    from the keyring and checked by keepassxc-cli, and the socket's bind. The password is read only there,
    in a grandchild whose word this one waits for, so no command steward execs has it as a child to reap.
    While another holds the vault's lock, an agent starting or an unlock at its prompt, it waits WAIT seconds
    at most for an agent to listen. Every failure is a refusal with its remedy, so resume's step 5 warns: a
    file planted at the lock's or the socket's name with its own (`events.planted`); a pipe or a fork the
    system refuses, or a word cut short, with the terminal's unlock."""
    by = time.monotonic() + WAIT
    try:
        while True:
            with (
                locks.locked(
                    folder / LOCK, top=events.local_dir(root), cause=UNSTARTED, timeout=watch.PROBED
                ) as held,
                socket.socket(socket.AF_UNIX) as listener,
            ):
                if held:
                    with _within(folder):
                        reading, writing = os.pipe()
                        if not (child := os.fork()):
                            try:
                                os.close(reading)
                                if not os.fork():
                                    _agent(listener, vault, found, present, writing)
                            finally:
                                os._exit(0)
                        os.close(writing)
                        os.waitpid(child, 0)
                        with open(reading, "rb") as word:
                            said = word.read()
                    if said != b"{}":  # its refusal, or nothing from an agent that ended first
                        ended = [(False, "refused: the agent ended")]
                        refused = json.loads(said)["refused"] if said else ended
                        raise NoAgent(*(Written(text) if written else text for written, text in refused))
                    return
            with contextlib.suppress(NoAgent):
                _connected(root).close()
                return
            if time.monotonic() >= by:
                raise NoAgent(LOCKED)
    except (OSError, ValueError, KeyError) as error:
        raise _unstarted(error) from None


def _unstarted(error: Exception) -> Refusal:
    """A start's failure (`_startable`, `_remembered`) as its refusal: steward's own, a planted file's
    (`events.planted`), as it is; any other with the system's words and both remedies (`_unremembered`)."""
    if isinstance(error, OSError) and error.errno is None:
        return Refusal(*parts(error))
    refused = Marked(parts(_unremembered("steward could not start the agent")))
    return NoAgent(*refused.marked("The system said", Written(str(error))))


def _keyed(project: Config, environ: dict[str, str]) -> tuple[Callable[[], bool], Keyring]:
    """The owner's login an agent the OS keyring starts ends with (`_login`) and that keyring, once its look,
    which reads no secret, finds the vault's password there and unlocked: so an agent starts with no prompt;
    else NoAgent, naming both remedies (`_unremembered`)."""
    present, found = _login(environ), keyring(project)
    if present is None:
        raise _unremembered(NO_LOGIN)
    if found is None:
        raise _unremembered(NO_KEYRING)
    try:
        state = found.look()
    except Refusal as error:
        raise _unremembered(_unreached(error, "look into"), UNREACHED) from None
    if state != "stored":
        raise _unremembered(*KEPT[state])
    return present, found


def _agent(
    listener: socket.socket, vault: KeePassXC, found: Keyring, present: Callable[[], bool], word: int
) -> NoReturn:
    """The agent the OS keyring starts, in a process of its own: not dumpable (`_hardened`), holding none of
    its starter's descriptors (`_unheld`), the password read from the keyring and checked, the socket bound
    and listening (`_listening`), then its `word` to its starter, `{}` or its refusal's parts, and its loop
    until the owner's logout (`present`), a lock or the idle hour (`_serve`). A password keepassxc-cli does
    not open the vault with, as when the owner changed it on another machine, refuses naming the keyring's
    remedies."""
    try:
        _hardened()
        _unheld(listener.fileno(), word)
        vault.password = found.read() + b"\n"
        try:
            bound = _listening(listener, vault)
        except Exited as error:
            raise _unremembered(
                "the password the OS keyring holds does not open it, as when it was changed on another "
                f"machine (keepassxc-cli exit {error.code})",
                "keeps the new one there with `steward secret remember` at that terminal, or removes the old "
                "one with `steward secret forget`",
            ) from None
    except Exception as error:  # its starter refuses with it
        os.write(
            word,
            json.dumps({"refused": [(isinstance(part, Written), part) for part in parts(error)]}).encode(),
        )
        os._exit(1)
    os.write(word, b"{}")
    os.close(word)
    _serve(listener, vault, bound, present)


def _login(environ: dict[str, str]) -> Callable[[], bool] | None:
    """Whether the owner's login an agent the OS keyring starts began in goes on, which it watches as an
    unlocked one watches its terminal's session (`_serve`): on macOS, while `/dev/console`, which macOS gives
    the user logged in at the screen, is theirs; elsewhere, while their runtime directory (`XDG_RUNTIME_DIR`),
    which logind makes at their first login and removes at their last logout, is the one there at the start.
    None where neither shows a login now."""
    if sys.platform == "darwin":

        def theirs() -> bool:
            with contextlib.suppress(OSError):
                return os.stat("/dev/console").st_uid == os.getuid()
            return False

        return theirs if theirs() else None
    runtime = environ.get("XDG_RUNTIME_DIR", "")
    try:
        found = os.stat(runtime)
    except (OSError, ValueError):  # none set, or none there
        return None

    def same() -> bool:
        with contextlib.suppress(OSError):
            return os.path.samestat(os.stat(runtime), found)
        return False

    return same


def _unremembered(cause: str, remedy: str = "") -> NoAgent:
    """The vault is locked and steward starts no agent from the OS keyring for `cause`: the terminal's unlock,
    then the keyring's `remedy` where it has one."""
    return NoAgent(
        f"refused: the vault is locked, and {cause}; {UNLOCK}" + (f", or {remedy}" if remedy else "")
    )


def _unreached(error: Refusal, verb: str) -> str:
    """Why steward cannot `verb` the OS keyring, in the words of `_called`'s refusal: the tool and its exit,
    never what it said."""
    return f"steward cannot {verb} the OS keyring: {parts(error)[0].removeprefix('refused: ')}"


def _cause(folder: Path, step: str, error: OSError | None) -> tuple:
    """The first line of CAUSES that holds for `step` and `error` (None: a link found before the step), its
    check of `folder` made only when the line is reached."""
    name = None if error is None else errno.errorcode.get(error.errno, "")
    looked = "steward cannot look at the vault's lock, so it cannot tell whether the agent runs"
    held = functools.cache(lambda: locks.held(folder / LOCK, top=folder.parent, cause=looked))
    checks = {
        None: lambda: True,
        LINKED: lambda: True,  # which `_unlinked` found
        OWNED: lambda: _foreign(folder),
        FREE: lambda: not held(),
        HELD: held,
    }
    return next(  # the last line holds for every errno of every step
        line
        for line in CAUSES
        if step in line[0]
        and (line[1] is None) == (name is None)
        and (not line[1] or name in line[1])
        and checks[line[2]]()
    )


def _foreign(folder: Path) -> bool:
    """Whether `folder` is a directory another user owns, by `lstat`: never a link's, which `chown`
    follows."""
    with contextlib.suppress(OSError):  # one absent, or out of reach, shows no other owner
        found = os.lstat(folder)
        return stat.S_ISDIR(found.st_mode) and found.st_uid != os.geteuid()
    return False


def _refusal(
    folder: Path, step: str, error: OSError | None, target: str = "", line: tuple | None = None
) -> Refusal:
    """`step`'s refusal for `error`, or for the link to `target` found before it, by its `line` of CAUSES
    (DESIGN §6.5's table), found here unless given, on Linux and macOS alike: the step's words, then the
    line's cause and fix, then the system's words where the line says so; NoAgent where it says no agent
    runs."""
    *_, fix, said = line or _cause(folder, step, error)
    if fix == LOCKED:
        return NoAgent(LOCKED)
    words = STEPS[step].format(folder=folder, socket=folder / SOCKET)
    if fix == BITS:
        return Refusal(*locks.refused(words, folder.parent, error))
    fix = fix.format(wait=WAIT)
    refused = Marked((fix if fix.startswith("refused:") else words + fix,))
    refused = refused.marked("It leads to", *((Written(target),) if target else ()))
    return Refusal(*(refused.marked("The system said", Written(str(error))) if said else refused))


def _unlinked(folder: Path, step: str) -> None:
    """Refused (`_refusal`) where `folder` is a link, which steward never uses, before `step` reads through
    it: by `readlink`, which never follows it, so on every Python and every target alike."""
    try:
        target = os.readlink(folder)
    except OSError:  # none there, or no link: the step's own errno, if any, refuses
        return
    raise _refusal(folder, step, None, target)


def _asked(
    root: Path, request: dict, environ: dict[str, str] | None, files: int = 0, held: int | None = None
) -> dict:
    """The agent's answer to `request` (`_answered`). An agent that refuses it as one of older code (`Stale`)
    is ended and started anew, with the caller's `environ`, where this caller can do both (`_renewed`), and
    asked again; else it runs on, and the caller is refused (#664)."""
    try:
        return _answered(root, request, environ, files, held)
    except Stale:
        if environ is None:
            raise
        _renewed(root, environ)
    return _answered(root, request, environ, files, held)


def _renewed(root: Path, environ: dict[str, str]) -> None:
    """End the project's agent, which runs older code, and start the next from the OS keyring with no prompt,
    as one step that only a caller able to do both takes (#664): the start's pre-flight (`_startable`) comes
    before the lock, so a caller that cannot start the next, as one in a Codex lane's sandbox or one whose
    project.toml names no keepassxc-cli, refuses there and leaves the agent serving every other lane. What
    follows the lock is the next agent's own process (`_remembered`): the password's read and check, which
    only that process may hold, and the bind of its socket, the one step a pre-flight could try and does not
    (DESIGN §6.5). Else Stale naming `lock`, where the keyring cannot start one; a start that fails after the
    lock refuses as `_remembered` does."""
    try:
        startable = _startable(root, environ)
    except NoAgent:
        raise Stale(STALE) from None
    _lock(root, None, None)
    _remembered(root, *startable)


def _answered(
    root: Path, request: dict, environ: dict[str, str] | None, files: int = 0, held: int | None = None
) -> dict:
    """The agent's answer to `request`, sent with the descriptor `held` of the file `get` made, or its refusal
    raised; Stale for one in a protocol older than PROTOCOL; NoAgent when none answers and, with the caller's
    `environ`, none starts from the OS keyring (`_reached`); a lock's, without, never starts one. Never a
    prompt. Its `files` holds the descriptors the agent sent with it, closed at exec, which must be `files`
    regular files that no name on disk reaches: an agent unlocked before #377 sends none."""
    with _connected(root) if environ is None else _reached(root, environ) as client:
        fds = []
        try:
            deadline = time.monotonic() + WAIT  # which the agent works to, so it answers in time (`_serve`)
            # A lock goes without them: an agent unlocked before #410 ends only on exactly this request
            sent = request if request == {"lock": True} else {**request, "by": deadline, "protocol": PROTOCOL}
            step = "send"
            said = json.dumps(sent).encode()
            client.sendall(said[socket.send_fds(client, [said], [held]) if held is not None else 0 :])
            client.shutdown(socket.SHUT_WR)
            step = "receive"
            said, fds = _received(client, deadline, files)
        except TimeoutError:  # it answers by `by`, unless it is stopped or was unlocked before #410
            raise Refusal("refused: the agent gave no whole answer in time") from None
        except OSError as error:  # its line of CAUSES: a peer that closed unread, as for another uid, or none
            raise _refusal(root / "local" / "secret", step, error) from None
    if not said:
        raise Refusal(UNANSWERED)
    try:
        answer = json.loads(said)
    except ValueError:  # it ended, or its send timed out, between the descriptors' first bytes and the rest
        raise Refusal("refused: the agent's answer ended before it was whole") from None
    spoken = answer.pop("protocol", 0)
    if "refused" in answer and spoken < PROTOCOL:  # its words may be a bare KeyError's
        raise Stale(STALE)
    if "refused" in answer:  # its parts, each marked as steward's or not
        raise Refusal(*(Written(text) if written else text for written, text in answer["refused"]))
    held = [os.fstat(fd) for fd in fds]
    if len(fds) != files or any(not stat.S_ISREG(each.st_mode) or each.st_nlink for each in held):
        raise Refusal(
            "refused: the agent's answer did not hold, for each --file, a file that no name on disk reaches; "
            "one unlocked before #377 sends none, so lock and unlock again"
        )
    return {**answer, "files": fds}


def _received(connection: socket.socket, deadline: float, files: int = 0) -> tuple[bytes, list[int]]:
    """What the peer sent until it shut its end, up to LIMIT bytes, by `deadline` (time.monotonic's), and the
    descriptors that came with it, `files` at most, each closed at exec: the system drops any more, and any at
    all where `files` is 0. Descriptors the system could not all hand over refuse, those that came closed:
    Linux delivers fewer and sets MSG_CTRUNC, macOS fails the receive (EMFILE, EMSGSIZE; DESIGN §6.5). The
    open-file limit is named as the cause only when `files` descriptors then meet it (EMFILE)."""
    said, fds = b"", []
    try:
        while True:
            if (left := deadline - time.monotonic()) <= 0:
                raise TimeoutError("no whole message came on the agent's socket in time")
            connection.settimeout(left)
            if files > len(fds):
                cut = "MSG_CTRUNC"
                try:
                    chunk, given, flags, _ = socket.recv_fds(connection, 65536, files - len(fds))
                # macOS's way: it delivers none and fails the receive, never MSG_CTRUNC; with EMFILE at the
                # open-file limit, seen on 27.2.1 (#614)
                except OSError as error:
                    if error.errno not in (errno.EMSGSIZE, errno.EMFILE):
                        raise
                    chunk, given, flags, cut = b"", [], socket.MSG_CTRUNC, errno.errorcode[error.errno]
                for fd in given:
                    os.set_inheritable(fd, False)
                fds += given
                if flags & socket.MSG_CTRUNC:
                    for fd in fds:
                        os.close(fd)
                    fds.clear()
                    tried = []
                    try:  # whether the limit leaves room for them all now: any other errno is the receive's
                        while len(tried) < files:
                            tried.append(os.dup(connection.fileno()))
                    except OSError as error:
                        if error.errno != errno.EMFILE:
                            raise
                        raise Refusal(
                            "refused: not every --file's descriptor reached steward, as its open-file limit "
                            "(`ulimit -n`) leaves no room for them; raise that limit or run with fewer "
                            "descriptors open"
                        ) from None
                    finally:
                        for fd in tried:
                            os.close(fd)
                    raise Refusal(
                        f"refused: not every --file's descriptor reached steward with the agent's answer "
                        f"({cut}), though its open-file limit leaves room for them"
                    )
            else:
                chunk = connection.recv(65536)
            if not chunk:
                return said, fds
            said += chunk
            if len(said) > LIMIT:
                raise ValueError(f"over {LIMIT} bytes came on the agent's socket")
    except BaseException:  # a peer's descriptors close with any failure, which the agent outlives
        for fd in fds:
            os.close(fd)
        raise


@contextlib.contextmanager
def _within(folder: Path):
    """In `folder` for the block, then back: a unix socket's path holds about 100 bytes at most, which a root
    may pass, so the socket is named relative to its folder. Opening the working directory to come back to,
    the chdir and coming back each refuse as their step (`_refusal`)."""
    try:
        back = os.open(".", os.O_RDONLY)
    except OSError as error:
        raise _refusal(folder, "cwd", error) from None
    try:
        try:
            os.chdir(folder)
        except OSError as error:
            raise _refusal(folder, "chdir", error) from None
        yield
    finally:
        try:
            os.fchdir(back)
        except OSError as error:
            raise _refusal(folder, "come back", error) from None
        finally:
            os.close(back)


def _unlock(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    """Ask once for the vault's password, at the owner's own terminal, and fork the agent that holds it. Every
    refusal but the password's own comes before the prompt (#423): an agent's environment (its markers) or no
    terminal on stdin, since a lane can start this too and show its prompt; an unlock that leads its own
    session, whose end would end the agent at once; a backend other than keepassxc; no keepassxc-cli where
    the caller has no say; the folder; an agent or another unlock holding the lock; the working directory and
    the chdir into the folder, each as its step (`_within`); anything but a socket at the socket's name, by
    `lstat` alone (`events.planted`), so a `lock` during the prompt still finds no socket or a killed agent's;
    the vault (`_readable`) and its KDBX signature, then the key file (`_readable`) and its size. After
    it come only the password's check, which refuses too for a vault damaged past its signature or a key
    file that does not load, as neither is read further here; then the socket's and the agent's making,
    which refuse there only for what no look before can foresee: a name planted at the socket's during the
    prompt, or a system's limit met. The agent then holds `KeePassXC`, made here: so the prefix, the tool and
    the vault it uses are those of now, whatever project.toml says later; and the lock, as the child never
    leaves the block it was forked in."""
    _owned(environ, "the vault's password", 0)
    if os.getsid(0) == os.getpid():  # as `ssh -t host steward secret unlock` runs it
        raise Refusal(
            "refused: unlock leads its own session, which ends when it exits, and the agent with it; run it "
            "from a shell at that terminal (`ssh -t host`, then `steward secret unlock`)"
        )
    project = config.load(root)
    if project.secret_backend != "keepassxc":
        raise Refusal("refused: secrets.backend is secret-service, which the desktop session unlocks")
    vault, folder = KeePassXC(project), _folder(root)
    _stdio()
    with (  # retried as long as a caller's look at it (`_connected`) holds it
        locks.locked(
            folder / LOCK, top=events.local_dir(root), cause=UNSTARTED, timeout=watch.PROBED
        ) as held,
        socket.socket(socket.AF_UNIX) as listener,
    ):
        if not held:
            raise Refusal(
                "refused: an agent holds the vault already, or another unlock is at its prompt; "
                "`steward secret lock` ends the agent"
            )
        _hardened()
        with _within(folder):  # its steps before the prompt (#423)
            _unplanted(folder)
            _openable(vault)
            vault.password = os.fsencode(_typed(vault.vault)) + b"\n"
            bound = _listening(listener, vault)
            leader = os.getsid(0)  # the terminal's shell, whose session's end ends the agent
            started = process.start_time(leader)
            if not os.fork():
                with contextlib.suppress(OSError):  # the agent serves as well with one it could not close
                    _unheld(listener.fileno())
                _serve(listener, vault, bound, lambda: process.alive(leader, started))
    print(
        "unlocked: the agent holds the vault until `steward secret lock`, an hour without a request, or the "
        "end of this terminal's session"
    )
    return 0


def _stdio() -> None:
    """/dev/null on each closed descriptor of 0-2, before an agent's start opens the vault's lock, its socket
    and a pipe: one of them there, the agent's dup2 onto 0-2 (`_serve`) would close."""
    while (null := os.open(os.devnull, os.O_RDWR)) <= 2:
        pass
    os.close(null)


def _unheld(*kept: int) -> None:
    """In an agent just forked, in its folder: each descriptor above 2 closed but `kept` and the vault's lock
    (found by its file), so no lock, pipe or file its starter's caller holds, a flock(1) wrapper's lock or a
    watcher's pipe, stays held for the agent's life. `/dev/fd` lists them on Linux and macOS alike."""
    lock = os.stat(LOCK)
    for fd in map(int, os.listdir("/dev/fd")):
        with contextlib.suppress(OSError):  # the listing's own descriptor, closed by now
            if fd > 2 and fd not in kept and not os.path.samestat(os.fstat(fd), lock):
                os.close(fd)


def _unplanted(folder: Path) -> None:
    """In the agent's `folder`: refused for anything but a socket at the socket's name, by `lstat` alone
    (`events.planted`), never a bind, so a `lock` meanwhile still finds no socket or a killed agent's."""
    with contextlib.suppress(FileNotFoundError):  # a killed agent's socket goes at the bind
        if not stat.S_ISSOCK(os.lstat(SOCKET).st_mode):
            raise events.planted(folder / SOCKET)


def _openable(vault: KeePassXC) -> None:
    """Refused before any password is read for what only keepassxc-cli's exit 1 would show after it, as for a
    wrong password (#423): the vault (`_readable`) and its KDBX signature, then its key file (`_readable`) and
    its size. So a vault without the signature refuses whatever is at the key file's path."""
    fix = "put the vault there"
    with _readable(vault.vault, "vault", fix) as kdbx:
        if kdbx.read(len(KDBX)) != KDBX:  # those bytes alone, never more of the vault
            raise Refusal(f"refused: the vault at {vault.vault} is not a KeePass database; {fix}")
    fix = "copy this machine's key file there, mode 600"
    with _readable(vault.key_file, "key file", fix) as key:
        if not os.fstat(key.fileno()).st_size:  # never a read: the key file is a secret
            raise Refusal(f"refused: the key file at {vault.key_file} is empty; {fix}")


def _listening(listener: socket.socket, vault: KeePassXC) -> os.stat_result:
    """In the agent's folder, with the password `vault` holds: its check (`keepassxc-cli ls`, which refuses
    a wrong one, a vault damaged past its signature and a key file that does not load), then a killed agent's
    socket removed and `listener` bound there, mode 600 from the start, and listening. Its stat, by which the
    agent's exit removes that socket and never one put in its place."""
    vault.call(["ls"], [], "vault", str(vault.vault), time.monotonic() + WAIT)  # a wrong one refuses
    with contextlib.suppress(FileNotFoundError):  # a killed agent's: a live one holds the lock
        os.unlink(SOCKET)
    mask = os.umask(0o177)  # so the socket is mode 600 from the start
    try:
        listener.bind(SOCKET)
    finally:
        os.umask(mask)
    listener.listen()
    return os.stat(SOCKET)


def _folder(root: Path) -> Path:
    """`<root>/local/secret/`, mode 700, one made before by anyone of the owner's uid as well; else refused by
    its line of CAUSES (`_refusal`), a link there before the mkdir and the chmod read through it."""
    folder = root / "local" / "secret"
    _unlinked(folder, "prepare")
    try:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(folder, 0o700)
    except OSError as error:
        raise _refusal(folder, "prepare", error) from None
    return folder


def _readable(path: Path, what: str, fix: str) -> io.FileIO:
    """The vault or its key file at `path`, open unbuffered, so a read takes no more than it asks; else
    refused by its cause where only keepassxc-cli's exit 1 after the prompt would show it, as for a wrong
    password (#423): absent, or no regular file steward can open (`events.regular`), with the system's
    words."""
    try:
        return os.fdopen(events.regular(path, os.O_RDONLY), "rb", buffering=0)
    except FileNotFoundError:
        raise Refusal(f"refused: there is no {what} at {path}; {fix}, then unlock again") from None
    except OSError as error:
        refused = Marked((f"refused: steward cannot open the {what} at {path}",))
        raise Refusal(*refused.marked("The system said", Written(str(error)))) from None


def _hardened() -> None:
    """No core dump of this process or the agent, and on Linux no ptrace or /proc/<pid>/mem read of either by
    another process of the owner's uid, such as a lane's: either would hand it the password."""
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    if sys.platform.startswith("linux") and ctypes.CDLL(None, use_errno=True).prctl(4, 0, 0, 0, 0):
        raise OSError(ctypes.get_errno(), "prctl(PR_SET_DUMPABLE, 0) failed")


def _typed(vault: Path, asked: str = "Password for") -> str:
    """The vault's password, typed at the terminal without echo after `asked`; refused where there is none."""
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            return getpass.getpass(f"{asked} {vault}: ")
        except getpass.GetPassWarning:
            raise Refusal("refused: the password is typed at a terminal, and there is none") from None
        except EOFError:  # Ctrl-D at the prompt
            raise Refusal(f"refused: no password was typed for {vault}") from None


def _serve(
    listener: socket.socket, vault: KeePassXC, bound: os.stat_result, present: Callable[[], bool]
) -> NoReturn:
    """The agent, in its socket's folder: one request at a time until a lock, IDLE seconds without an answered
    request, or `present()` failing: for an unlocked agent, the end of the session it was unlocked in, whose
    leader it watches (a closed terminal or a logout ends it), and for one the OS keyring started, the end of
    the owner's login (`_login`). Each request has WATCH seconds to arrive whole, and those bounds are looked
    at again before it is read, before each keepassxc-cli read for it, and before it is answered. Its
    keepassxc-cli calls end MARGIN seconds before the deadline its caller sends with it, WAIT after the send,
    or after the accept if that is sooner, so their refusal reaches the caller; a request queued behind others
    until then is refused with no event and no read. One request's failure drops it; any other end, a signal's
    included, goes through one exit, which removes the socket it bound, never one put in its place, and takes
    the password with the process."""
    try:
        for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(number, signal.default_int_handler)
        os.setsid()
        null = os.open(os.devnull, os.O_RDWR)
        for fd in (0, 1, 2):
            os.dup2(null, fd)
        idle = _now() + IDLE

        def live() -> bool:
            return _now() < idle and present()

        while live():
            if not select.select([listener], [], [], WATCH)[0]:
                continue
            try:
                with listener.accept()[0] as connection, contextlib.ExitStack() as held:
                    accepted = time.monotonic()  # the system's clock, as the caller's deadline is
                    if _peer_uid(connection) != os.getuid():
                        continue
                    # With the descriptor of the file `get` made, if any, which the agent closes after it
                    said, given = _received(connection, time.monotonic() + WATCH, 1)
                    for fd in given:
                        held.callback(os.close, fd)
                    request = json.loads(said)
                    # Never later than WAIT from the accept: min keeps its first against a NaN too. A request
                    # without a deadline, a lock or one sent before #410, has that bound alone
                    by = min(accepted + WAIT, float(request.pop("by", accepted + WAIT))) - MARGIN
                    if not live():  # its session or idle time ended while the request came
                        break
                    locking = request == {"lock": True}
                    answer = {} if locking else _answer(vault, request, live, by, next(iter(given), None))
                    if not live():  # or during a read, after which none more ran
                        break
                    # Each file's descriptor goes with the answer's first bytes; the agent then closes its own
                    files = answer.pop("files", [])
                    said = json.dumps({**answer, "protocol": PROTOCOL}).encode()
                    fds = [file.fileno() for file in files]
                    connection.settimeout(WATCH)
                    try:
                        sent = socket.send_fds(connection, [said], fds) if fds else 0
                    except OSError as error:  # none of it went: it refuses by the system's reason, if read
                        why = errno.errorcode.get(error.errno, error.errno)
                        refused = f"refused: the agent could not send the files ({why})"
                        answer = {"refused": [(False, refused)]}
                        said, sent = json.dumps({**answer, "protocol": PROTOCOL}).encode(), 0
                    with contextlib.suppress(OSError):  # a peer that left
                        connection.sendall(said[sent:])
                    for file in files:
                        file.close()
                    if locking:
                        break
                    if "refused" not in answer and "version" not in request:  # a look keeps no agent alive
                        idle = _now() + IDLE
            except Exception:  # dropped: accept's failure, a request not whole in time, too long or malformed
                continue
    finally:
        with contextlib.suppress(OSError):
            if os.path.samestat(os.stat(SOCKET), bound):
                os.unlink(SOCKET)
        os._exit(0)


def _answer(vault: KeePassXC, request: dict, live: Callable[[], bool], by: float, held: int | None) -> dict:
    """The vault's answer to `request`, which came with the descriptor `held`, or its refusal: first for a
    protocol other than the agent's (PROTOCOL), as from a steward older than the agent, and naming any part
    it lacks, never in a bare KeyError's words (#664). A version request's is the code the agent runs
    (`renewal._LOADED`). Any other error drops the request (`_serve`)."""
    try:
        if request.pop("protocol", None) != PROTOCOL:
            raise Refusal("refused: this steward is older than the vault's agent; run the installed one")
        if time.monotonic() >= by:  # all but its caller's whole wait went on requests it was queued behind
            raise Refusal(
                f"refused: {vault.name} was busy with an earlier request until this one's time ran out; it "
                "may be locked or waiting on a prompt"
            )
        return {"code": renewal._LOADED} if "version" in request else vault.answer(request, live, by, held)
    except (
        Refused,
        EventError,
        OSError,
        ValueError,
        KeyError,
        TypeError,
        subprocess.SubprocessError,
    ) as error:
        said = parts(error)
        if isinstance(error, KeyError):
            said = Marked(("refused: the request lacks a part the agent reads",)).marked(
                "It lacks", Written(str(error.args[0]))
            )
        return {"refused": [(isinstance(part, Written), part) for part in said]}


def _peer_uid(connection: socket.socket) -> int:
    """The uid of the process at the socket's other end, as the kernel tells it."""
    if hasattr(socket, "SO_PEERCRED"):  # Linux: struct ucred {pid, uid, gid}
        return struct.unpack("3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[1]
    # macOS: SOL_LOCAL, LOCAL_PEERCRED: struct xucred {version, uid, ...}
    return struct.unpack_from("2I", connection.getsockopt(0, 1, 76))[1]


def _text(value: object) -> str:
    if not isinstance(value, str):
        raise TypeError("a request's names are text")
    return value


def code(uri: str, at: float) -> str:
    """The TOTP code of the otpauth URI `uri` at the time `at` (RFC 6238): the HOTP value (RFC 4226) of the
    count of whole periods since the epoch, with the URI's digits, period and algorithm."""
    key, digits, period, algorithm = _otp(uri)
    mac = hmac.digest(key, struct.pack(">Q", int(at // period)), algorithm)
    offset = mac[-1] & 0x0F
    return f"{(int.from_bytes(mac[offset : offset + 4]) & 0x7FFFFFFF) % 10**digits:0{digits}d}"


def _otp(uri: str) -> tuple[bytes, int, int, str]:
    """The key, digits, period and algorithm of an `otpauth://totp/` URI, the form KeePassXC keeps an entry's
    TOTP secret in and exports it as, with RFC 6238's defaults: 6 digits, 30 seconds, SHA1. Anything else is
    a ValueError saying why in steward's words, quoting none of it."""
    try:
        url = urllib.parse.urlsplit(uri)
    except ValueError:  # Python's words may quote it
        url = urllib.parse.urlsplit("")
    if url.scheme.lower() != "otpauth" or url.netloc.lower() != TOTP:
        raise ValueError("it is no otpauth://totp/ URI")
    query = dict(urllib.parse.parse_qsl(url.query))
    digits, period = query.get("digits", "6"), query.get("period", "30")
    algorithm = query.get("algorithm", "SHA1").upper()
    secret = _base32(query.get("secret", ""))
    if "encoder" in query:  # KeePassXC's mark of Steam's codes
        raise ValueError("it names an encoder, as Steam's codes do, which RFC 6238 does not")
    if not re.fullmatch(r"[6-9]|10", digits):  # as KeePassXC's setup offers, up to RFC 4226's 31 bits
        raise ValueError("its digits are not 6 to 10")
    if not re.fullmatch(r"[1-9][0-9]{0,9}", period):
        raise ValueError("its period is no whole number of seconds from 1 up")
    if algorithm not in ("SHA1", "SHA256", "SHA512"):
        raise ValueError("its algorithm is not SHA1, SHA256 or SHA512")
    try:
        key = base64.b32decode(secret + "=" * (-len(secret) % 8))
    except ValueError:
        key = b""
    if not key:
        raise ValueError("its secret is no base32 key")
    return key, int(digits), int(period), algorithm.lower()


def _base32(secret: str) -> str:
    """A base32 secret as a site may show it, spaced, in lower case or padded, as RFC 4648 decodes it."""
    return "".join(secret.split()).upper().rstrip("=")


def _stored(entry: str, given: str) -> str:
    """The otpauth URI `set --field totp` stores for `given`: the URI itself, or for a bare base32 seed one
    labelled with the entry's title, with RFC 6238's defaults; refused, naming the entry and why, unless it
    holds a TOTP secret (`_otp`)."""
    uri = given
    if not given.lower().startswith("otpauth:"):
        secret = urllib.parse.urlencode({"secret": _base32(given)})
        uri = f"otpauth://{TOTP}/{urllib.parse.quote(entry.rpartition('/')[2])}?{secret}"
    try:
        _otp(uri)
    except ValueError as error:  # its words are steward's
        refused = Marked((f"refused: the value holds no TOTP secret: {error}",))
        raise Refusal(*refused.marked("The entry", Written(entry))) from None
    return uri


class KeePassXC:
    """The agent vault (`<root>/vault/agents.kdbx`) through `keepassxc-cli`, with the machine's key file
    (`<root>/local/keys/agents.keyx`, never synced) and the password the agent holds, on its stdin. Made at
    unlock: its prefix and tool are project.toml's then, so a caller cannot widen or replace them."""

    name = "keepassxc-cli"

    def __init__(self, project: Config):
        self.path = _tool(self.name, "keepassxc_cli", project.keepassxc_cli)
        self.root, self.prefix = project.root, project.agent_prefix
        self.vault, self.key_file = self.root / VAULT, self.root / "local" / "keys" / "agents.keyx"
        self.password = b""

    def answer(self, request: dict, live: Callable[[], bool], by: float, held: int | None = None) -> dict:
        """A caller's request: the values of entries' fields, its current TOTP code for the field `totp` and
        never a TOTP secret (SEEDS), a group's names, modified times and TOTP marks, or an entry's field
        written (WRITTEN), each logged by name before the read or the write, with the lane the caller
        names, each call of it ended by the deadline `by`. No call starts once `live()` fails, as the agent's
        session or idle hour ended: the answer then holds fewer values or no names; `_serve` sends none. A
        read marked `fd` puts its value in a file the agent makes before the event (`_filed`), in a folder no
        lane may write, and `_serve` sends its descriptor with the answer: its caller never writes there. The
        file a `get` made, which the caller sent open on `held`, is recorded after the event (`_recorded`). A
        request of no kind it serves, or holding what its kind does not (KINDS), refuses by those names."""
        kind = next((name for name in KINDS if name in request), None)
        unknown = sorted(map(str, set(request) - {"lane", kind, *KINDS.get(kind, ())}))
        if kind is None or unknown:
            refused = Marked(("refused: the vault's agent serves no request of these names",))
            raise Refusal(*refused.marked("The request names", Written(", ".join(unknown))))
        lane = request["lane"]
        if lane is not None and not lanes.NAME.fullmatch(_text(lane)):
            raise ValueError("a request names no lane")
        if "list" in request:
            group = _text(request["list"])
            _allowed(self.prefix, f"{group}/", "group")
            events.append(
                self.root, "secret.list", actor=lanes.actor(lane), data={"group": group}, environ=os.environ
            )
            rows = self._rows("group", group, by) if live() else []
            names = [[modified, path, *([TOTP] if totp else [])] for path, modified, totp in rows]
            return {"names": [name for name in names if name[1].startswith(f"{group}/")]}
        if "write" in request:
            entry = _text(request["write"])
            field = next((name for name in ATTRIBUTES if name in request), "password")
            value = _text(request[field if field in ATTRIBUTES else "value"])
            _allowed(self.prefix, entry, "entry")
            value = _stored(entry, value) if field == TOTP else value  # its form refuses before the event
            data = {"entry": entry, "field": field}
            events.append(self.root, "secret.write", actor=lanes.actor(lane), data=data, environ=os.environ)
            if not live():
                return {}
            if field in ATTRIBUTES:
                self._attribute(entry, field, value, live, by)
            else:
                self._write(entry, value, live, by)
            return {}
        kind, data = _logged(request)
        for read in data["reads"]:
            _allowed(self.prefix, read["entry"], "entry")
            if read["field"].casefold() in SEEDS:
                refused = f"refused: no read hands out a TOTP secret; `steward secret {TOTP}` prints its code"
                raise Refusal(*Marked((refused,)).marked("The field", Written(read["field"])))
        filed = [read.get("fd") is True for read in request["reads"]]
        files = [_filed(_folder(self.root)) for _ in range(filed.count(True))]
        events.append(self.root, kind, actor=lanes.actor(lane), data=data, environ=os.environ)
        if "file" in data:
            _recorded(self.root, data["file"], held)
        values, made = [], iter(files)
        for read, fd in zip(data["reads"], filed, strict=True):
            if not live():
                break
            if read["field"].casefold() == TOTP:
                said = self._code(read["entry"], by).encode()
            else:
                entry, shown = read["entry"], ["show", "-s", "-a", read["field"]]
                said = self.call(shown, [entry], "entry", entry, by).removesuffix(b"\n")  # its line break
            if fd:
                _filled(next(made), said)
            else:
                values.append(os.fsdecode(said))
        return {"values": values, "files": files}

    def _write(self, entry: str, value: str, live: Callable[[], bool], by: float) -> None:
        """Make `value` the entry's password: `edit -p` keeps the one it replaces in the entry's history; an
        entry it cannot edit, as there is none, `add -p` makes in its path's group, which must exist, and
        refuses where one is already. Each reads the value as the line after the vault's password: `add`
        starts only while `live()` holds, as `edit` does (`answer`)."""
        line = value.encode() + b"\n"
        try:
            self.call(["edit", "-p"], [entry], "entry", entry, by, line)
        except Refusal:
            if live():  # its session or idle hour may have ended while `edit` ran
                self.call(["add", "-p"], [entry], "entry", entry, by, line)

    def _code(self, entry: str, by: float) -> str:
        """The entry's current TOTP code (`code`), from the secret the export shows for it (`_rows`): an
        otpauth URI, KeePassXC's own reading of whichever form it keeps the secret in. An entry the export
        lacks, one without a secret and one whose secret is malformed each refuse, naming it and why."""
        found = [totp for path, _, totp in self._rows("entry", entry, by) if path == entry]
        why = "the vault holds no such entry"
        if found and not found[0]:
            why = f"the entry has no TOTP secret, which `steward secret set <entry> --field {TOTP}` stores"
        elif found:
            try:
                return code(found[0], time.time())
            except ValueError as error:  # its words are steward's (`_otp`)
                why = f"the entry's TOTP secret is malformed: {error}"
        raise Refusal(*Marked((f"refused: {why}",)).marked("The entry", Written(entry)))

    def _attribute(self, entry: str, field: str, value: str, live: Callable[[], bool], by: float) -> None:
        """Make `value` the entry's `field` as KeePassXC's own setup keeps it (ATTRIBUTES): the URL in `URL`;
        a TOTP secret, an otpauth URI, in the protected attribute `otp`, dropping every other attribute that
        holds a secret (SEEDS): KeePassXC reads the legacy `TOTP Settings` first, and an old secret must not
        stay beside the new one. keepassxc-cli writes no attribute, so the agent exports the vault as XML,
        sets it on the entry with a later modified time, imports that into a vault of its own with the same
        password and key file, and merges that in: the merge takes the newer entry alone, keeping the one it
        replaces in the entry's history. The export reaches the import through a pipe alone, never a file,
        whose blocks would keep the whole vault in plain text after its unlink; the imported vault is in a
        folder of its own beside the socket, removed after. An entry the export lacks refuses: `set` makes
        one with its password. The import and the merge each start only while `live()` holds, as the export
        did (`answer`)."""
        tree = ET.fromstring(self.call(["export", "-f", "xml"], [], "entry", entry, by))
        *groups, title = entry.split("/")
        nodes = tree.findall("Root/Group")  # the root group, whose name no path holds
        for name in groups:
            nodes = [one for node in nodes for one in node.iterfind("Group") if one.findtext("Name") == name]
        titled = (node for group in nodes for node in group.iterfind("Entry"))
        found = [node for node in titled if node.findtext("String[Key='Title']/Value") == title]
        if not found:
            refused = "refused: the vault holds no such entry; `steward secret set` makes it with a password"
            raise Refusal(*Marked((refused,)).marked("The entry", Written(entry)))
        key, protected, replaced = ATTRIBUTES[field]
        for string in found[0].findall("String"):
            if (string.findtext("Key") or "").casefold() in replaced:
                found[0].remove(string)
        added = ET.SubElement(found[0], "String")
        ET.SubElement(added, "Key").text = key
        ET.SubElement(added, "Value", {"ProtectInMemory": "True"} if protected else {}).text = value
        modified, form = found[0].find("Times/LastModificationTime"), "%Y-%m-%dT%H:%M:%SZ"
        then = datetime.datetime.strptime(modified.text or "", form) + datetime.timedelta(seconds=1)
        modified.text = max(then, datetime.datetime.now(datetime.UTC).replace(tzinfo=None)).strftime(form)
        xml, (read, write) = ET.tostring(tree), os.pipe()
        with (
            open(read, "rb") as source,
            open(write, "wb") as pipe,
            tempfile.TemporaryDirectory(dir=_folder(self.root)) as made,
        ):

            def fed() -> None:
                with contextlib.suppress(BrokenPipeError), pipe:  # an import that ended reads no more
                    pipe.write(xml)

            feeder = threading.Thread(target=fed)  # the XML may be more than the pipe holds
            feeder.start()
            imported = str(Path(made, "entry.kdbx"))
            argv = [self.path, "import", "-q", "--set-key-file", str(self.key_file), "-p", f"/dev/fd/{read}"]
            try:
                if live():  # import reads the password twice, as typed and repeated
                    _called(
                        self.name, [*argv, imported], self.password * 2, "entry", entry, by, "write", (read,)
                    )
            finally:
                source.close()  # so a write the import never read ends, and the thread with it
                feeder.join()
            if live():
                self.call(["merge", "-s"], [imported], "entry", entry, by)

    def _rows(self, what: str, name: str, by: float) -> list[tuple[str, str, str]]:
        """Each entry's path, modified time and TOTP secret, an otpauth URI or empty. `show` and `ls` print no
        time, so this reads the vault's CSV export, values too, into the agent, and keeps only these from it.
        An entry whose title holds a `/` is left out: its path would read as one in a group below (DESIGN
        §6.5). An export that does not parse refuses in words of steward's alone, quoting none of it."""
        said = self.call(["export", "-f", "csv"], [], what, name, by)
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
        return [
            ("/".join([*parent.split("/")[1:], title]), modified, totp)
            for parent, title, modified, totp in listed
            if "/" not in title
        ]

    def call(
        self, command: list[str], after: list[str], what: str, name: str, by: float, entered: bytes = b""
    ) -> bytes:
        """What `keepassxc-cli <command> -q -k <key file> … <vault> <after>` printed by `by`, the password on
        its stdin and then what is `entered`, the value `edit` and `add` write (`_called`)."""
        argv = [self.path, command[0], "-q", "-k", str(self.key_file), *command[1:], str(self.vault), *after]
        verb = "write" if command[0] in ("edit", "add", "mkdir", "merge") else "read"
        return _called(self.name, argv, self.password + entered, what, name, by, verb)


class SecretServiceKeyring:
    """Linux and others: the desktop's own Secret Service provider (gnome-keyring), never KeePassXC (#447),
    the password in an item whose attributes are `service steward` and `vault <the vault's path>`. `gdbus`
    looks for it with SearchItems, which gives object paths alone, unlocked and locked apart, so the look
    reads no secret and shows no prompt; `secret-tool` stores the password from its stdin, prints it to its
    stdout as it is, and clears it."""

    def __init__(self, vault: Path, secret_tool: str, gdbus: str):
        self.secret_tool, self.gdbus, self.vault = secret_tool, gdbus, str(vault)
        self.attributes = ["service", SERVICE, "vault", self.vault]

    def look(self) -> str:
        """`stored`, `missing` or `locked`; a keyring that does not answer refuses (`_called`)."""
        pairs = zip(self.attributes[::2], self.attributes[1::2], strict=True)
        query = "{" + ", ".join(f"{_variant(key)}: {_variant(value)}" for key, value in pairs) + "}"
        argv = [self.gdbus, "call", "--session", "--dest", "org.freedesktop.secrets"]
        argv += [
            "--object-path",
            "/org/freedesktop/secrets",
            "--method",
            "org.freedesktop.Secret.Service.SearchItems",
        ]
        said = _called("gdbus", [*argv, query], b"", "vault", self.vault, time.monotonic() + WAIT, "look for")
        found = re.fullmatch(r"\((?:@ao )?\[(.*?)\], (?:@ao )?\[(.*)\]\)\s*", said.decode(errors="replace"))
        if not found:
            raise Refusal("refused: gdbus could not look for it (an answer steward does not read)")
        unlocked, locked = found.groups()
        return "stored" if unlocked else "locked" if locked else "missing"

    def read(self) -> bytes:
        try:
            return self._called("lookup", b"", "read")
        except Refusal as error:
            raise _unremembered(_unreached(error, "read"), UNREACHED) from None

    def store(self, password: bytes) -> None:
        self._called("store", password, "write", f"--label=steward: the password of {self.vault}")

    def remove(self) -> None:
        with contextlib.suppress(Exited):  # as for no item
            self._called("clear", b"", "remove")

    def _called(self, action: str, given: bytes, verb: str, *options: str) -> bytes:
        argv = [self.secret_tool, action, *options, *self.attributes]
        return _called("secret-tool", argv, given, "vault", self.vault, time.monotonic() + WAIT, verb)


def _variant(text: str) -> str:
    """`text` as a GVariant string literal, as `gdbus call` reads its arguments."""
    return "'" + text.replace("\\", "\\\\").replace("'", "\\'") + "'"


class Keychain:
    """macOS: the login Keychain through `security`, the password in a generic password item of service
    `steward` and account the vault's path, kept as hex: `security -w` prints data it cannot print as hex
    itself, so hex reads every password back one way. `store` gives `security -i` its command on stdin, never
    in argv; `find-generic-password` without `-w` reads no secret. Its exits: 44 for no item
    (errSecItemNotFound), 36 for a locked keychain that may show no prompt (errSecInteractionNotAllowed) and
    51 for a prompt refused (errSecAuthFailed). 44 and each call's success were seen on macOS 27.2.1, over SSH
    and on a keychain file named in each call, never the login one; 36 and 51 are read in Apple's
    documentation, unverified on a macOS host."""

    def __init__(self, vault: Path, security: str):
        self.security, self.vault = security, str(vault)

    def look(self) -> str:
        """`stored`, `missing` or `locked`; any other exit refuses (`_called`)."""
        try:
            self._called(["find-generic-password", "-s", SERVICE, "-a", self.vault], b"", "look for")
        except Exited as error:
            if error.code not in (36, 44, 51):
                raise
            return "missing" if error.code == 44 else "locked"
        return "stored"

    def read(self) -> bytes:
        try:
            said = self._called(["find-generic-password", "-s", SERVICE, "-a", self.vault, "-w"], b"", "read")
        except Exited as error:
            if error.code in (36, 51):
                raise _unremembered(*KEPT["locked"]) from None
            raise _unremembered(_unreached(error, "read"), UNREACHED) from None
        return bytes.fromhex(said.decode())

    def store(self, password: bytes) -> None:
        if any(character in self.vault for character in '"\\') or not self.vault.isprintable():
            raise Refusal(
                "refused: `security -i` takes no path with a quote, a backslash or a control character"
            )
        line = f'add-generic-password -U -s {SERVICE} -a "{self.vault}" -w {password.hex()}\n'
        self._called(["-i"], line.encode(), "write")  # its exit proves nothing kept: `remember` looks again

    def remove(self) -> None:
        with contextlib.suppress(Exited):  # as for no item
            self._called(["delete-generic-password", "-s", SERVICE, "-a", self.vault], b"", "remove")

    def _called(self, argv: list[str], given: bytes, verb: str) -> bytes:
        by = time.monotonic() + WAIT
        return _called("security", [self.security, *argv], given, "vault", self.vault, by, verb)


Keyring = SecretServiceKeyring | Keychain


def keyring(project: Config) -> Keyring | None:
    """The OS keyring here, with its tools found where the caller has no say (`located`), or None: the
    Keychain on macOS, else Secret Service. Never a file."""
    vault = project.root / VAULT
    if sys.platform == "darwin":
        return Keychain(vault, security) if (security := located("security", "")) else None
    tools = [located(name, "") for name in ("secret-tool", "gdbus")]
    return SecretServiceKeyring(vault, *tools) if all(tools) else None
