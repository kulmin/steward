"""`steward launch` and `steward root` (DESIGN §7 item 4): the interactive agents steward starts on a role's
MCP servers alone, a Claude Orca lane's in its terminal and the root session, rather than the user-global set.

Each execs its agent, so the agent runs as it would on its own: the same process and terminal, every signal
reaching it, and its exit status the command's."""

from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path

from steward import config, environment, events, lanes, log, mcp, plain
from steward.config import AGENTS, LANE_KINDS
from steward.dispatch import NO_ASK_CLAUDE, NO_ASK_CODEX, Refused, parts
from steward.project import resolve

# Interactive Claude adds the IDE's MCP server past --strict-mcp-config and allowedMcpServers unless this is
# falsy, which wins over `--ide`, `autoConnectIde` and the terminal it runs in (claude 2.1.322 bundle)
NO_IDE = {"CLAUDE_CODE_AUTO_CONNECT_IDE": "0"}
# The connector URLs steward lists: `https://<host>/`, or a path of plain segments, a trailing `/` allowed.
# Claude 2.1.322's `serverUrl` matcher compares host and path exactly, so each matches its own endpoint
# alone, but reads `*` as a wildcard and a path that parses to `/` with no query as every path on the host,
# unless the entry as written ends in `/` (a bare origin, `?`, `:443`, `#f`, `user@`, a `.` or `..`
# segment, `%2e`, `\`). A query, a port, a user, an escape, an empty segment or an uppercase host it would
# match exactly; steward refuses those only to keep the form plain.
EXACT_URL = re.compile(r"https://[a-z0-9.-]+(?=/)(?:/(?!\.\.?(?:/|$))[A-Za-z0-9._~-]+)*/?")


def configure(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--role", required=True, choices=LANE_KINDS, help="the lane's kind, as recorded")


def configure_root(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--agent", choices=AGENTS, help="the root session's agent (default: dispatch.agent)")


def run(args: argparse.Namespace) -> int:
    """Run the lane's recorded launch (`orcabackend.launch_args`) in its worktree: what `lane start` typed
    into the terminal it opened there, as its lane by Orca's `ORCA_WORKTREE_ID`. Only this host's launch
    record, which no lane writes, says what runs, so a lane that runs this gets its own launch and role."""
    try:
        cwd = Path.cwd()
        root = resolve(args.project, os.environ, cwd).root
        lane = environment.role(os.environ, cwd, root, lanes.records(root))[1]
        record = lanes.record(root, lane) if lane else None
        if not (record and record.get("backend") == "orca" and record.get("argv")):
            raise Refused("steward launch runs a Claude Orca lane's recorded launch, in the lane's terminal")
        if record["kind"] != args.role:
            raise Refused(f"lane {lane} launches as its kind, {record['kind']}, never as {args.role}")
        os.chdir(record["worktree"])
        argv = record["argv"]
        os.execvpe(argv[0], argv, {**os.environ, **NO_IDE})
    except log.ERRORS as error:
        print(log.inert(f"steward launch: {log.recordable(*parts(error))}"), file=sys.stderr)
        return 1


def run_root(args: argparse.Namespace) -> int:
    """Start the root session on the coordinator's servers, with the deny of its question tool on its own
    launch, whatever guard file the root has and whatever the cwd (#448): Claude with its config in the
    root's `local/` and the claude.ai connectors project.toml lists by URL (`[mcp] connectors`, decision 18),
    as Claude 2.1.322 admits a connector by no other key, or Codex with its `-c` overrides, which skips no
    user config's servers, as its interactive command takes no `--ignore-user-config` (DESIGN §2, Known
    limits). `root.started` records the set and the connector URLs its allowlist admits."""
    try:
        root = resolve(args.project, os.environ, Path.cwd()).root
        project = config.load(root)
        agent = args.agent or project.agent
        kept = list(project.mcp_connectors) if agent == "claude" else []
        for url in kept:  # a wider match would admit servers nobody listed, the user config's among them
            if not EXACT_URL.fullmatch(url):
                raise Refused(
                    f"project.toml's mcp.connectors lists {url!r}: list each claude.ai connector by its "
                    "URL, the one key Claude admits a connector by, as https://<host>/ or "
                    "https://<host>/<path>, a trailing '/' allowed: a lowercase host, then /-separated "
                    "segments of letters, digits, '.', '_', '~' or '-', none '.' or '..'. Claude reads '*', "
                    "and a path that parses to '/' not written ending in '/' (a bare origin, '?', '#', "
                    "':443', 'user@', '.', '%2e', '\\'), as more than one endpoint; steward refuses the "
                    "other forms (a query, a port, a user, an escape) to keep the form plain"
                )
        servers = mcp.rendered(project, "coordinator", agent)
        rendered = mcp.arguments(project, servers, agent, None)
        if agent == "claude":
            argv = ["claude", *mcp.claude_flags(servers, rendered, tuple(kept), **NO_ASK_CLAUDE)]
        else:  # its user config, which it reads, sets its model and effort
            argv = ["codex", *plain.NO_SERVERS_CODEX, "-c", NO_ASK_CODEX, *rendered]
        data = {"agent": agent, "mcp": [server.name for server in servers], "connectors": kept}
        events.append(root, "root.started", actor="root", data=data, environ=os.environ)
        os.execvpe(argv[0], argv, {**os.environ, **NO_IDE})
    except log.ERRORS as error:
        print(log.inert(f"steward root: {log.recordable(*parts(error))}"), file=sys.stderr)
        return 1
