"""`steward launch` and `steward root` (DESIGN §7 item 4): the interactive agents steward starts on a role's
MCP servers alone, an Orca lane's in its terminal and the root session, rather than the user-global set; and
`steward adopt` (DESIGN §2), by which a session started some other way becomes the root.

Each start execs its agent, so the agent runs as it would on its own: the same process and terminal, every
signal reaching it, and its exit status the command's."""

from __future__ import annotations

import argparse
import contextlib
import os
import re
import sys
import time
import unicodedata
import zoneinfo
from collections.abc import Iterator, Mapping
from pathlib import Path
from urllib.parse import unquote

from steward import (
    cache,
    config,
    dispatch,
    environment,
    events,
    init,
    lanes,
    lease,
    log,
    mcp,
    orca,
    orcabackend,
    process,
    syncthing,
    watch,
)
from steward.config import AGENTS, LANE_KINDS
from steward.dispatch import NO_ASK_CLAUDE, Refused, parts
from steward.project import resolve

# Interactive Claude adds the IDE's MCP server past --strict-mcp-config and allowedMcpServers unless this is
# falsy, which wins over `--ide`, `autoConnectIde` and the terminal it runs in (claude 2.1.322 bundle)
NO_IDE = {"CLAUDE_CODE_AUTO_CONNECT_IDE": "0"}
ARMED = 10.0  # seconds `steward adopt` gives the watchers it started to take their locks
WAITED = 60.0  # seconds it waits for another one to end
# Both patterns read arguments with a NUL between each (`environment.session`), so none in a prompt's text.
# The arguments of Codex's shared server: its subcommand, after options alone, each with a value or none, as
# codex 0.177.4 has many that take one
SERVER = re.compile(r"(?:-[^\0]+\0(?:[^-\0][^\0]*\0)?)*app-server(?:\0|$)")
# The options with which a session never reads the file its guard is in (`dispatch.NO_ASK_FILES`): Claude's
# (2.1.346) that leave out the setting source `local`, and Codex's (0.177.4) that work in another folder
UNREAD = {
    "claude": re.compile(
        r"(?:^|\0)(--restricted(?=\0|$)|--setting-sources(?:[=\0](?!(?:[^\0]*,)?local(?:[,\0]|$))[^\0]*|$))"
    ),
    "codex": re.compile(r"(?:^|\0)(-C[^\0]*|--cd(?=[=\0])|--worktree(?=\0|$))"),
}
# Claude 2.1.322 matches an `allowedMcpServers` `serverUrl` entry against a server's URL (`l3` in its bundle)
# as its WHATWG URL parser reads the entry: `*` is a wildcard in all but the user and the fragment, and a path
# that parses to `/` with no query matches every path on the host unless the entry ends in `/` once its
# caller has removed every tab, LF and CR; all else it compares exactly. A connector entry is refused if and
# only if Claude would match more than one endpoint by it, or it names no network host, which every
# connector's URL does (DESIGN §7 item 4).


def refusal(url: str) -> str | None:
    """Why Claude would match more than one endpoint, or no connector, by the connector entry `url`, or None
    when it matches at most the one endpoint the entry names (none when it cannot parse the entry's host)."""
    entry = url.translate(dict.fromkeys((9, 10, 13)))  # as Claude's caller hands it to the matcher
    text = entry.strip("".join(map(chr, range(33))))
    head, _, query = text.partition("#")[0].partition("?")
    scheme = re.match(r"(\*|[A-Za-z][A-Za-z0-9+.-]*):", head)
    rest = head[scheme.end() :] if scheme else ""
    special = scheme and scheme[1].lower() in ("http", "https", "ws", "wss", "ftp")
    if special:  # any run of `/` or `\` starts the host, and `\` is a `/`
        rest = rest.replace("\\", "/").lstrip("/")
    elif scheme and scheme[1].lower() != "file" and rest.startswith("//"):
        rest = rest[2:]
    else:
        rest = ""
    authority, slash, path = rest.partition("/")
    host = authority.rpartition("@")[2]  # and its port
    if not host:
        return "Claude matches every server by '*'" if entry == "*" else "it names no network host"
    segments: list[str] = []
    parts = path.split("/") if slash else []
    for index, part in enumerate(parts):
        dots = part.lower().replace("%2e", ".")
        if dots == "..":
            del segments[-1:]
        if dots not in (".", ".."):
            segments.append(part)
        elif index == len(parts) - 1:  # a dot segment last leaves a `/`
            segments.append("")
    decoded = unicodedata.normalize("NFKC", unquote(host)) if special else host
    if "*" in "".join((scheme[1], decoded, query, *segments)):
        return "Claude reads its '*' as a wildcard, matching more than one endpoint"
    if segments in ([], [""]) and not query and not entry.endswith("/"):
        return "Claude would match every path on this host"
    return None


def configure(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--role", required=True, choices=LANE_KINDS, help="the lane's kind, as recorded")


def configure_root(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--agent", choices=AGENTS, help="the root session's agent (default: dispatch.agent)")


def configure_memory(parser: argparse.ArgumentParser) -> None:
    from steward.cli import global_options

    actions = parser.add_subparsers(title="actions", dest="action", metavar="<action>", required=True)
    actions.add_parser(
        "export",
        parents=[global_options()],
        help="write the notes in <root>/memory/ where a Codex root loads them",
        description="Write the index and every note in <root>/memory/, whole, into the AGENTS.md of the "
        "Codex root's own home, which Codex loads at its start. `steward root --agent codex` runs it before "
        "each launch.",
    )


def run(args: argparse.Namespace) -> int:
    """Run the lane's recorded launch (`orcabackend.launch_args`) in its worktree: what `lane start` typed
    into the terminal it opened there, as its lane by Orca's `ORCA_WORKTREE_ID`, Codex on the lane's own
    home (`orcabackend.codex_home`). Only this host's launch record, which no lane writes, says what runs,
    so a lane that runs this gets its own launch and role."""
    try:
        cwd = Path.cwd()
        root = resolve(args.project, os.environ, cwd).root
        lane = environment.role(os.environ, cwd, root, lanes.records(root))[1]
        record = lanes.record(root, lane) if lane else None
        if not (record and record.get("backend") == "orca" and record.get("argv")):
            raise Refused("steward launch runs an Orca lane's recorded launch, in the lane's terminal")
        if record["kind"] != args.role:
            raise Refused(f"lane {lane} launches as its kind, {record['kind']}, never as {args.role}")
        os.chdir(record["worktree"])
        argv = record["argv"]
        home = orcabackend.codex_home(root, lane)
        given = NO_IDE if record["agent"] == "claude" else orcabackend.codex_env(os.environ, home)
        os.execvpe(argv[0], argv, {**os.environ, **given})
    except log.ERRORS as error:
        print(log.inert(f"steward launch: {log.recordable(*parts(error))}"), file=sys.stderr)
        return 1


def run_root(args: argparse.Namespace) -> int:
    """Start the root session on the coordinator's servers, with the deny of its question tool on its own
    launch, whatever guard file the root has (#448): Claude, at any cwd, with its config in the root's
    `local/` and the claude.ai connectors project.toml lists by URL (`[mcp] connectors`, decision 18), as
    Claude 2.1.322 admits a connector by no other key; or Codex at the root, as a Codex Orca lane starts
    (`orcabackend.codex_args`), on a home of its own in the root (`orcabackend.codex_home`) that holds the
    project's notes as they are now (`export_memory`). `root.started`
    records the set, the connector URLs Claude's allowlist admits and the server Codex adds of its own. It
    then arms the root's watchers (`_arm`)."""
    try:
        root = resolve(args.project, os.environ, Path.cwd()).root
        project = config.load(root)
        agent = args.agent or project.agent
        kept = list(project.mcp_connectors) if agent == "claude" else []
        for url in kept:  # a wider match would admit servers nobody listed, the user config's among them
            if reason := refusal(url):
                raise Refused(
                    f"project.toml's mcp.connectors lists {url!r}: {reason}. Steward refuses an entry "
                    "Claude would match more than one endpoint by, or no connector by: list the connector's "
                    "own URL, and a bare origin ending in '/', as 'https://mcp.stripe.com/'"
                )
        servers = mcp.rendered(project, "coordinator", agent)
        rendered = mcp.arguments(project, servers, agent, None)
        data = {"agent": agent, "mcp": [server.name for server in servers], "connectors": kept}
        if agent == "claude":
            argv = ["claude", *mcp.claude_flags(servers, rendered, tuple(kept), **NO_ASK_CLAUDE)]
            given = NO_IDE
        else:
            argv = orcabackend.codex_args(project, root, servers, rendered, None, None)
            home = orcabackend.codex_home(root, "root")
            orcabackend.link_login(os.environ, home)
            export_memory(root)
            given, data["agent_mcp"] = orcabackend.codex_env(os.environ, home), orcabackend.CODEX_OWN
            os.chdir(root)
        _arm("root", project, agent, _record(root, data, os.environ)["pid"])
        os.execvpe(argv[0], argv, {**os.environ, **given})
    except log.ERRORS as error:
        print(log.inert(f"steward root: {log.recordable(*parts(error))}"), file=sys.stderr)
        return 1


def _record(root: Path, data: dict, environ: Mapping[str, str], session: list[int] | None = None) -> dict:
    """Log the start of a root, `data`, and put it on record (`watch.claim`): this process, or the `session`
    adopted, refused first while another root is on record. One step, under a lock of the record's directory
    alone, so `steward root` waits for no adoption's lease and no adoption writes over its record."""
    with watch.flocked(events.beneath(events.local_dir(root), cache.monitors_dir(root), make=True)):
        if session:
            watch.claimed(root, session)
        events.append(root, "root.started", actor="root", data=data, environ=environ)
        return watch.claim(root, data["agent"], session[0] if session else None)


def _arm(command: str, project: config.Config, agent: str, pid: int) -> list[str]:
    """Arm the watchers of the root `pid` (`watch.arm`), for `steward root` and `steward adopt`, and return
    their names: a Claude root's on either backend, whose lines its relay prints (#540), and a Codex root's
    in its Orca terminal, where their lines wake it (C5). Elsewhere nothing wakes an idle Codex root (DESIGN
    §2, Known limits), so none is armed, which it says on the plain backend, and `steward adopt` anywhere."""
    terminal = orca.in_terminal(os.environ, project.root)
    chosen, reason = environment.backend(project.backend, terminal)
    if agent == "claude" or (chosen == "orca" and terminal[0]):
        return watch.arm(project.root, dict(os.environ), agent, pid)
    if chosen != "plain" and command != "adopt":
        return []
    runs = (
        f"the plain backend runs this root ({log.recordable(*reason)})"
        if chosen == "plain"
        else f"this root is not in its Orca terminal ({log.recordable(*terminal[1])})"
    )
    print(
        log.inert(
            f"steward {command}: {runs}, where nothing wakes an idle Codex: it drains only when a turn starts"
            " (DESIGN §2, Known limits). To be woken, start it in the root's Orca terminal with"
            " dispatch.backend auto or orca, and arm no `steward watch inbox` there: Orca's nudge wakes it."
        ),
        file=sys.stderr,
    )
    return []


def run_adopt(args: argparse.Namespace) -> int:
    """Make the agent session that runs this, which `steward root` did not start, the project's root (#593),
    one adoption at a time (`_adopt`), under a lock the kernel frees however this ends."""
    environ = dict(os.environ)
    try:
        root = resolve(args.project, environ, Path.cwd()).root
        lock, cause = cache.monitors_dir(root) / f"{watch.ROOT}.lock", "steward cannot take adopt's lock"
        with watch.locked(lock, top=events.local_dir(root), cause=cause, timeout=WAITED) as alone:
            lines = _adopt(root, environ, bool(alone))
    except watch.ERRORS as error:
        said = log.recordable("you are not the coordinator: ", *parts(error))
        print(log.inert(f"steward adopt: {said}"), file=sys.stderr)
        return 1
    for line in lines:
        print(log.inert(line))
    return 0


def _adopt(root: Path, environ: dict[str, str], alone: bool) -> list[str]:
    """Adopt the session and say what that did. One write makes it the root (`watch.claim`), once all that can
    refuse has passed: whether it may be (`_fit`, `_guard`), the lease (`_lease`) and the log of its start,
    from which a relay starts as at any root's. Cut off or refused before it, the session is no root, and what
    an earlier step left is true of the next adoption too. After it, and for a session on record already,
    `alone` or not, what fails is a warning: its watchers (`_arm`), bound to the agent's process and none
    while `watch.away` says why, and Claude's guard."""
    project = config.load(root)
    if (found := environment.session()) is None:
        raise Refused(
            "no Claude or Codex process runs this command, as far as this shell sees, so there is no"
            " session to adopt: the session that is to coordinate runs it itself, outside any sandbox"
        )
    agent, given, session = found
    kept, lines = _kept(root, project, agent), []

    @contextlib.contextmanager
    def warned(what: str) -> Iterator[None]:
        try:
            yield
        except watch.ERRORS as error:
            lines.append(f"warning: {what}: {log.recordable(*parts(error))}")

    last = watch.claimed(root, session)
    if new := last is None:
        if not alone:
            raise Refused(
                f"another `steward adopt` still runs here after {WAITED:g} s: run this again once it ended"
            )
        _fit(root, agent, given, session[0], environ)
        lines.append(f"guard: {_guard(root, agent)}")
    held, released = _lease(root, project, environ, new)
    if new:
        try:
            last = _record(root, {"agent": agent, "adopted": True}, environ, session)
        except watch.ERRORS as error:
            raise dispatch.Refusal(
                *parts(error), f"; lease: {held}" if held and not released else ""
            ) from None
    elif agent == "claude":
        with warned("no guard keeps this session off the owner"):
            lines.append(f"guard: {_guard(root, agent)}")
    pid = last["pid"]
    lines.insert(0, f"{'adopted' if new else 'ready'}: this {agent} session (pid {pid}) coordinates {root}")
    with warned("not every watcher runs; `steward adopt` starts what does not"):
        if why := watch.away(root, environ) or (released and watch.UNHELD):
            lines.append(f"watchers: none started: {why}")
        elif names := _arm("adopt", project, agent, pid):
            deadline = time.monotonic() + ARMED
            while stopped := watch.not_running(root, names):
                if time.monotonic() >= deadline:
                    raise Refused(
                        f"not running {ARMED:g} s after their start: {', '.join(stopped)}; each one's log in"
                        f" {root / 'local' / 'monitors'} says why"
                    )
                time.sleep(0.05)
            lines.append(f"watchers: {', '.join(names)} run for as long as it lives")
    if held:
        lines.append(f"lease: {held}")
    if last.get("adopted"):
        lines += kept
    with warned("whether a relay runs is not known"):
        if agent == "claude" and not watch.relaying(root):
            lines.append("next: arm `steward watch relay` as your one Monitor, which prints their lines")
    return lines


def _fit(root: Path, agent: str, given: str, pid: int, environ: dict[str, str]) -> None:
    """Refuse the `agent` session of process `pid`, with the arguments `given`, unless it can be the root of
    `root`: no watcher could end with one whose tools run in a shared server, and one that does not read the
    file its guard is in (`dispatch.NO_ASK_FILES`), for any reason, may ask the owner."""
    if agent == "codex" and SERVER.match(given):
        raise Refused(
            "this Codex session runs its tools in a shared app server, which outlives it and serves others,"
            " so no watcher could end with it: quit it and start `steward root --agent codex`"
        )
    at, file = process.cwds().get(pid), root / dispatch.NO_ASK_FILES[agent][0]
    if at is None or not events.same(at, root):
        why = (
            "it was not started at the root but in ",
            dispatch.Written(at or "a directory steward cannot read"),
        )
    elif option := UNREAD[agent].search(given):
        why = (f"it was started with {option[1]}".replace("\0", " "),)
    elif agent == "claude" and environ.get("CLAUDE_CODE_RESTRICTED", "0") not in ("", "0"):
        why = ("it was started with CLAUDE_CODE_RESTRICTED set",)
    elif agent == "codex" and not orcabackend.trusts(environ, given.replace("\0", " "), root):
        why = ("its config does not trust the root, which Codex asks for as it starts there",)
    elif agent == "codex" and file.exists() and file.stat().st_ctime > process.begun(pid):
        why = ("that changed after it started, and Codex is only known to read it as it starts",)
    else:
        return
    raise dispatch.Refusal(
        f"this {agent} session does not read {file}, whose guard keeps it off the owner: ",
        *why,
        ". Once that is mended, start it again at the root, or with `steward root`",
    )


def _guard(root: Path, agent: str) -> str:
    """Say that the guard of `agent` holds at the root, else refuse: Claude's is written first where it is
    missing, as a running session reads its settings again (DESIGN §2); Codex is only known to read its own as
    it starts."""
    said = init.guard_root(root, write=agent == "claude")
    guarded, line = dict(zip(dispatch.NO_ASK_FILES, said, strict=True))[agent]
    if not guarded:
        raise Refused(
            f"{line}. `steward init {init.quoted(root)}` adds a missing guard; a Codex session reads it only"
            " once it is started again"
        )
    return line


def _lease(root: Path, project: config.Config, environ: dict[str, str], new: bool) -> tuple[str | None, bool]:
    """Take the lease no machine ever held, and say who holds it (None for a project without one) and whether
    it is released. Refused while another machine holds it, never a steal, and, for a `new` root, where origin
    cannot say. One a machine released stays: `steward resume` takes over what a handoff parked, which a plain
    take gives up (`lease.take`)."""
    if (repo := lease.arbiter(project)) is None:
        return None, False
    zone, here = zoneinfo.ZoneInfo(project.timezone), events.host_id(root, environ, create=True)
    try:
        source, url = lease.origin(root, repo)
        last = lease.current(root, source, url, here, environ)
        if last and last.released_at:
            return (
                f"{last.line(zone)}: take it with `steward resume` after a handoff, which takes over the"
                " lanes it parked, else with `steward lease take`"
            ), True
        return lease.take(root, source, url, last, "", steal=False, environ=environ, zone=zone)[0], False
    except lease.Landed as error:  # it is this machine's, and the next read of it logs that
        return f"taken (epoch {error.epoch}), not logged here yet: {log.recordable(*parts(error))}", False
    except watch.ERRORS as error:
        # The push of an adoption that was killed may land after this one's read: this machine's lease too
        if isinstance(error, lease.Moved) and lease.holds(error.lease, here):
            return f"{error.lease.line(zone)}, not logged here yet", False
        if new or isinstance(error, lease.Unheld):
            raise
        return f"not read from origin now: {log.recordable(*parts(error))}", False


def _kept(root: Path, project: config.Config, agent: str) -> list[str]:
    """What an adopted session keeps from its start, which `steward root` would have set, and its effect."""
    names = [server.name for server in mcp.sets(project)["coordinator"] if agent in server.agents]
    lines = [
        "kept: the MCP servers this session started with, so a tool of the coordinator's set"
        f" ({', '.join(names) or 'empty'}) may be missing here, and one outside it may be here"
    ]
    if agent == "codex":
        lines.append(f"kept: no project notes were loaded: read {root / 'memory' / 'MEMORY.md'} now")
    return lines


def run_memory(args: argparse.Namespace) -> int:
    try:
        root = resolve(args.project, os.environ, Path.cwd()).root
        path, count = export_memory(root)
    except log.ERRORS as error:
        print(log.inert(f"steward memory export: {log.recordable(*parts(error))}"), file=sys.stderr)
        return 1
    print(log.inert(f"exported: {count} notes from {root / 'memory'} to {path}"))
    return 0


def export_memory(root: Path) -> tuple[Path, int]:
    """Write the project's facts where a Codex root loads them, returning the file and how many notes it
    holds: each note in `<root>/memory/`, the store a Claude coordinator's memory links to (DESIGN §6.4),
    whole and as its bytes, under its name, the index `MEMORY.md` first, into `AGENTS.md` of the root's Codex
    home (`orcabackend.codex_home`), which codex-cli 0.167.2 loads whole at each start, ahead of the
    project's own (C7, #524). A note is a file named `*.md` there; a folder (init's `unmerged-<host>-<UTC
    date>/`), a link and a Syncthing conflict copy, which doctor names, are none. It reads the notes and
    writes the file below the root alone, through no link (`events.contents`, `events.replace`), so nothing
    else is read or written. A home holding `AGENTS.override.md`, which Codex loads in place of `AGENTS.md`,
    is refused, as a root started there would run without the notes."""
    shared, home = root / "memory", orcabackend.codex_home(root, "root")
    descriptor = events.beneath(home.parents[1], home, make=True)
    try:
        os.stat("AGENTS.override.md", dir_fd=descriptor, follow_symlinks=False)
        overridden = True
    except FileNotFoundError:
        overridden = False
    finally:
        os.close(descriptor)
    if overridden:
        raise Refused(
            f"{home / 'AGENTS.override.md'} is there, which Codex loads in place of the notes this export"
            f" writes to {home / 'AGENTS.md'}: move what it says into a note in {shared}, remove it, then"
            " start again"
        )
    with os.scandir(shared) as entries:
        names = [
            entry.name
            for entry in entries
            if entry.name.endswith(".md")
            and entry.is_file(follow_symlinks=False)
            and syncthing.original(entry.name) is None
        ]
    names.sort(key=lambda name: (name != "MEMORY.md", name))
    text = [
        b"# Project memory\n\nThe project's notes in ",
        os.fsencode(shared),
        b", written here by `steward memory export`, which each start of this root runs: the index,"
        b" MEMORY.md, first, then each note, whole. Save or change a fact in a note there, never here: the"
        b" next start writes this file again.\n",
    ]
    for name in names:
        body = events.contents(shared / name, top=root)
        text += [b"\n## ", os.fsencode(name), b"\n\n", body, b"" if body.endswith(b"\n") else b"\n"]
    events.replace(home / "AGENTS.md", b"".join(text), top=home.parents[1])
    return home / "AGENTS.md", len(names)
