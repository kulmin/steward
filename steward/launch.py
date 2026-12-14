"""`steward launch` and `steward root` (DESIGN §7 item 4): the interactive agents steward starts on a role's
MCP servers alone, an Orca lane's in its terminal and the root session, rather than the user-global set; and
`steward adopt` (DESIGN §2), by which a session started some other way becomes the root.

Each start execs its agent, so the agent runs as it would on its own: the same process and terminal, every
signal reaching it, and its exit status the command's."""

from __future__ import annotations

import argparse
import os
import re
import sys
import time
import unicodedata
import zoneinfo
from pathlib import Path
from urllib.parse import unquote

from steward import (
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
        events.append(root, "root.started", actor="root", data=data, environ=os.environ)
        pid, _ = watch.claim(root, agent)
        _arm("root", project, agent, pid)
        os.execvpe(argv[0], argv, {**os.environ, **given})
    except log.ERRORS as error:
        print(log.inert(f"steward root: {log.recordable(*parts(error))}"), file=sys.stderr)
        return 1


def _arm(command: str, project: config.Config, agent: str, pid: int, new: bool = True) -> list[str]:
    """Arm the watchers of the root `pid` (`watch.arm`), for `steward root` and `steward adopt`, and return
    their names: a Claude root's on either backend, whose lines its relay prints (#540), and a Codex root's
    in its Orca terminal, where their lines wake it (C5). Elsewhere nothing wakes an idle Codex root (DESIGN
    §2, Known limits), so none is armed, which it says on the plain backend, and `steward adopt` anywhere."""
    terminal = orca.in_terminal(os.environ, project.root)
    chosen, reason = environment.backend(project.backend, terminal)
    if agent == "claude" or (chosen == "orca" and terminal[0]):
        return watch.arm(project.root, dict(os.environ), agent, pid, new)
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
    """Make the agent session that runs this, which `steward root` did not start, the project's root (#593):
    check that it may be, refusing before anything changes, then record it (`watch.claim`), log its
    `root.started` (`adopted`), after which a relay starts as at any root's, and arm its watchers (`_arm`),
    bound to the agent's process. In a session on record already, it starts only what stopped."""
    environ = dict(os.environ)
    try:
        root = resolve(args.project, environ, Path.cwd()).root
        project = config.load(root)
        agent, session = _adoptable(root)
        kept = _kept(root, project, agent)
        held = _lease(root, project, environ)
        pid, new = watch.claim(root, agent, session)
        if new:
            data = {"agent": agent, "adopted": True}
            events.append(root, "root.started", actor="root", data=data, environ=environ)
        names = _arm("adopt", project, agent, pid, new)
        deadline = time.monotonic() + ARMED
        while stopped := [name for name in names if not watch.running(root, name)]:
            if time.monotonic() >= deadline:
                raise Refused(
                    f"not running {ARMED:g} s after their start: {', '.join(stopped)}; each one's log in"
                    f" {root / 'local' / 'monitors'} says why; then run `steward adopt` again"
                )
            time.sleep(0.05)
        lines = [f"{'adopted' if new else 'ready'}: this {agent} session (pid {pid}) coordinates {root}"]
        if names:
            lines.append(f"watchers: {', '.join(names)} run for as long as it lives")
        if held:
            lines.append(f"lease: {held}")
        if new:
            lines += kept
        if agent == "claude" and not watch.relaying(root):
            lines.append("next: arm `steward watch relay` as your one Monitor, which prints their lines")
    except (*log.ERRORS, ValueError) as error:
        print(log.inert(f"steward adopt: {log.recordable(*parts(error))}"), file=sys.stderr)
        return 1
    for line in lines:
        print(log.inert(line))
    return 0


def _adoptable(root: Path) -> tuple[str, list[int]]:
    """The agent session that runs this and its processes (`environment.session`), refused unless it can be
    the root of `root`; one on record as that root is."""
    if (found := environment.session()) is None:
        raise Refused(
            "no Claude or Codex process runs this command, as far as this shell sees, so there is no session"
            " to adopt: the session that is to coordinate runs it itself, outside any sandbox"
        )
    agent, session = found
    if watch.claimed(root, session):
        return found
    if agent == "codex" and "app-server" in (process.command(session[0]) or "").split():
        raise Refused(
            "this Codex session runs its tools in a shared app server, which outlives it and serves others,"
            " so no watcher could end with it: quit it and start `steward root --agent codex`"
        )
    at = process.cwds().get(session[0])
    if at is None or not events.same(at, root):
        raise Refused(
            f"this {agent} session was not started at the root {root} but in ",
            dispatch.Written(at or "a directory steward cannot read"),
            ", so it reads none of the root's settings, its guard among them: start it at the root",
        )
    guards = dict(zip(dispatch.NO_ASK_FILES, init.guard_root(root, write=False), strict=True))
    if not guards[agent][0]:  # an agent reads it as it starts, so writing it now would not bind this session
        raise Refused(
            f"{guards[agent][1]}, and this session started without that guard: run"
            f" `steward init {init.quoted(root)}`, which adds it, then start the session again"
        )
    return found


def _lease(root: Path, project: config.Config, environ: dict[str, str]) -> str | None:
    """Take the lease no machine ever held, and say who holds it: None for a project without one. Refused
    while another machine holds it, never a steal. One a machine released stays: `steward resume` takes over
    what a handoff parked, which a plain take gives up (`lease.take`)."""
    if (repo := lease.arbiter(project)) is None:
        return None
    (source, url), here = lease.origin(root, repo), events.host_id(root, environ, create=True)
    zone = zoneinfo.ZoneInfo(project.timezone)
    last = lease.current(root, source, url, here, environ)
    if last and last.released_at:
        return (
            f"{last.line(zone)}: take it with `steward resume` after a handoff, which takes over the lanes"
            " it parked, else with `steward lease take`"
        )
    return lease.take(root, source, url, last, "", steal=False, environ=environ, zone=zone)[0]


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
