"""`steward launch` and `steward root` (DESIGN §7 item 4): the interactive agents steward starts on a role's
MCP servers alone, a Claude Orca lane's in its terminal and the root session, rather than the user-global set.

Each execs its agent, so the agent runs as it would on its own: the same process and terminal, every signal
reaching it, and its exit status the command's."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from steward import config, environment, events, lanes, log, mcp, plain
from steward.config import AGENTS, LANE_KINDS
from steward.dispatch import Refused, parts
from steward.project import resolve

# Interactive Claude adds the IDE's MCP server past --strict-mcp-config and allowedMcpServers unless this is
# falsy, which wins over `--ide`, `autoConnectIde` and the terminal it runs in (claude 2.1.322 bundle)
NO_IDE = {"CLAUDE_CODE_AUTO_CONNECT_IDE": "0"}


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
    """Start the root session on the coordinator's servers: Claude with its config in the root's `local/`
    and the claude.ai connectors project.toml lists (`[mcp] connectors`, decision 18), or Codex with its
    `-c` overrides, which skips no user config's servers, as its interactive command takes no
    `--ignore-user-config` (DESIGN §2, Known limits). `root.started` records the set and the connectors."""
    try:
        root = resolve(args.project, os.environ, Path.cwd()).root
        project = config.load(root)
        agent = args.agent or project.agent
        servers = mcp.rendered(project, "coordinator", agent)
        rendered, names = mcp.arguments(project, servers, agent, None), [server.name for server in servers]
        kept = list(project.mcp_connectors) if agent == "claude" else []
        if agent == "claude":
            argv = ["claude", *mcp.claude_flags(names, rendered, tuple(kept))]
        else:  # its user config, which it reads, sets its model and effort
            argv = ["codex", *plain.NO_SERVERS_CODEX, *rendered]
        data = {"agent": agent, "mcp": names, "connectors": kept}
        events.append(root, "root.started", actor="root", data=data, environ=os.environ)
        os.execvpe(argv[0], argv, {**os.environ, **NO_IDE})
    except log.ERRORS as error:
        print(log.inert(f"steward root: {log.recordable(*parts(error))}"), file=sys.stderr)
        return 1
