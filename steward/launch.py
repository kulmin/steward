"""`steward launch` and `steward root` (DESIGN §7 item 4): the interactive agents steward starts on a role's
MCP servers alone, an Orca lane's in its terminal and the root session, rather than the user-global set.

Each execs its agent, so the agent runs as it would on its own: the same process and terminal, every signal
reaching it, and its exit status the command's."""

from __future__ import annotations

import argparse
import os
import re
import sys
import unicodedata
from pathlib import Path
from urllib.parse import unquote

from steward import config, environment, events, lanes, log, mcp, orca, orcabackend, watch
from steward.config import AGENTS, LANE_KINDS
from steward.dispatch import NO_ASK_CLAUDE, Refused, parts
from steward.project import resolve

# Interactive Claude adds the IDE's MCP server past --strict-mcp-config and allowedMcpServers unless this is
# falsy, which wins over `--ide`, `autoConnectIde` and the terminal it runs in (claude 2.1.322 bundle)
NO_IDE = {"CLAUDE_CODE_AUTO_CONNECT_IDE": "0"}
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
    (`orcabackend.codex_args`), on a home of its own in the root (`orcabackend.codex_home`). `root.started`
    records the set, the connector URLs Claude's allowlist admits and the server Codex adds of its own. On
    the plain backend, nothing wakes an idle Codex root, which it says (DESIGN §2, Known limits); in the
    root's Orca terminal, it arms the watchers whose lines wake a Codex root there (`watch.arm`, C5)."""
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
            given, data["agent_mcp"] = orcabackend.codex_env(os.environ, home), orcabackend.CODEX_OWN
            os.chdir(root)
        events.append(root, "root.started", actor="root", data=data, environ=os.environ)
        terminal = orca.in_terminal(os.environ, root)
        chosen, reason = environment.backend(project.backend, terminal)
        if agent == "codex" and chosen == "orca" and terminal[0]:  # Orca nudges it there for each line (C5)
            watch.arm(root, dict(os.environ))
        if agent == "codex" and chosen == "plain":
            print(
                log.inert(
                    f"steward root: the plain backend runs this root ({log.recordable(*reason)}), where"
                    " nothing wakes an idle Codex: it drains only when a turn starts (DESIGN §2, Known"
                    " limits). To be woken, start it in the root's Orca terminal with dispatch.backend auto"
                    " or orca, and arm no `steward watch inbox` there: Orca's nudge wakes it."
                ),
                file=sys.stderr,
            )
        os.execvpe(argv[0], argv, {**os.environ, **given})
    except log.ERRORS as error:
        print(log.inert(f"steward root: {log.recordable(*parts(error))}"), file=sys.stderr)
        return 1
