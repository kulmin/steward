"""`steward mcp` (DESIGN §7): the MCP servers each role of a project reaches, from steward's catalog
(`catalog/mcp.toml`) and the project's `[mcp]`, and their rendering for one launch: a Claude config beside the
lane's worktree, outside its checkout, or Codex's `-c` overrides. Neither holds a secret, only vault entry
names: a server that reads one starts through `steward secret run`, which fills its environment."""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import sys
import tomllib
from pathlib import Path
from typing import NamedTuple

from steward import config, events, log
from steward.config import AGENTS, MCP_ROLES, Config, ConfigError
from steward.dispatch import CHECKOUT, Refused, escaped, parts, worktrees_dir
from steward.project import _string, resolve

CATALOG = CHECKOUT / "catalog" / "mcp.toml"
STEWARD = CHECKOUT / "bin" / "steward"  # what a server that reads the vault starts as, `secret run`
ACCESS = ("docs", "read", "write", "prod-write")
# `/bin/sh`'s arguments before a stdio server's command, which runs it in `/`: Claude's config has no cwd
IN_ROOT = ("-c", 'cd / && exec "$@"', "sh")
# A TOML bare key, for Codex's `-c mcp_servers.<name>`, and a Claude server name without `__`, so the
# allowed tool `mcp__<name>` is that server's tools and no other's
NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
# Each role's hard limit (DESIGN §7 item 3): the accesses its servers may have, whether it is barred from
# every server on prod, and the rule a refusal names
LIMITS = {
    "coordinator": (ACCESS, False, ""),
    "author": (("docs", "read", "write"), False, "an author has no prod-write server"),
    "gate": (("docs", "read"), False, "a gate has nothing with write or prod-write access"),
    "investigate": (("docs", "read"), False, "an investigator has docs and read servers only"),
    "accept": (
        ("docs", "read", "write"),
        True,
        "acceptance has nothing on prod: no prod-write server and none whose environments hold prod",
    ),
}
# The accesses of the project's servers that a role gets while `[mcp.roles]` does not set it
DEFAULTS = {
    "coordinator": ACCESS,
    "author": ("docs", "read"),
    "gate": ("docs",),
    "investigate": ("docs", "read"),
    "accept": ("docs", "read"),
}


class Server(NamedTuple):
    name: str
    transport: str  # stdio or http
    command: tuple[str, ...]  # a stdio server's program and arguments
    url: str  # an http server's
    auth: str  # none, oauth, env or header
    entries: dict[str, str]  # each variable or header, and its vault entry under secrets.agent_prefix
    access: str
    environments: tuple[str, ...]
    agents: tuple[str, ...]


def catalog() -> dict[str, Server]:
    """The catalog's servers by name, validated, so no set holds one its agent cannot start."""
    try:
        top = config._Table(CATALOG, "", tomllib.loads(CATALOG.read_text(encoding="utf-8")))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise ConfigError(f"{CATALOG}: {error}") from None
    servers, found = top.table("servers"), {}
    for name in servers.data:
        table = servers.table(name)
        if not NAME.fullmatch(name):
            raise servers.error(name, "must be lowercase letters and digits, joined by single hyphens")
        transport = table.choice("transport", ("stdio", "http"), "")
        command = (table.get("command", str, ""), *table.strings("args")) if transport == "stdio" else ()
        url = table.get("url", str, "") if transport == "http" else ""
        if not (command[0] if command else url):
            raise table.error("command" if command else "url", "is missing")
        auth = table.choice("auth", ("none", "oauth", "env", "header"), "none")
        held = table.table("entries")
        entries = {key: held.get(key, str, "") for key in held.data}
        if (auth, transport) in (("env", "http"), ("header", "stdio")):
            raise table.error("auth", f"{auth} is not for a {transport} server")
        if bool(entries) != (auth in ("env", "header")):
            raise table.error("entries", f"are for auth env or header, and auth is {auth}")
        agents = table.strings("agents")
        if not agents or not set(agents) <= set(AGENTS):
            raise table.error("agents", f"must name {' or '.join(AGENTS)}")
        found[name] = Server(
            name,
            transport,
            command,
            url,
            auth,
            entries,
            table.choice("access", ACCESS, ""),
            table.strings("environments"),
            agents,
        )
        if unknown := table.unknown():
            raise table.error("", f"holds {', '.join(unknown)}, which no server takes")
    return found


def sets(project: Config) -> dict[str, tuple[Server, ...]]:
    """Each role's servers. Refused, naming the server and the rule, for a server the catalog lacks, a role's
    server the project does not select, or one past the role's hard limit (`LIMITS`)."""
    known, where = catalog(), project.root / "project.toml"
    for name in project.mcp_servers:
        if name not in known:
            raise ConfigError(f"{where}: mcp.servers names {name}, which steward's catalog {CATALOG} lacks")
    selected = [known[name] for name in dict.fromkeys(project.mcp_servers)]
    found = {}
    for role in MCP_ROLES:
        named = project.mcp_roles.get(role)
        if named is None:
            found[role] = tuple(
                server for server in selected if server.access in DEFAULTS[role] and _within(role, server)
            )
            continue
        for name in named:
            if name not in project.mcp_servers:
                raise ConfigError(
                    f"{where}: mcp.roles.{role} names {name}, which mcp.servers does not select"
                )
            server = known[name]
            if not _within(role, server):
                on = f" on {', '.join(server.environments)}" if server.environments else ""
                raise ConfigError(
                    f"{where}: mcp.roles.{role} names {name}, a {server.access} server{on}: {LIMITS[role][2]}"
                )
        found[role] = tuple(known[name] for name in dict.fromkeys(named))
    return found


def _within(role: str, server: Server) -> bool:
    """Whether `server` is within the hard limit of `role`."""
    allowed, off_prod, _ = LIMITS[role]
    return server.access in allowed and not (off_prod and "prod" in server.environments)


def rendered(project: Config, role: str, agent: str) -> tuple[Server, ...]:
    """The role's servers that `agent` takes, refused, before anything is made, for one it could get only with
    a token in its config or could not start."""
    servers = tuple(server for server in sets(project)[role] if agent in server.agents)
    for server in servers:
        if server.auth == "header":
            raise Refused(
                f"MCP server {server.name} takes a header from the vault, which only `steward secret header` "
                f"fills, and this steward has none; take it out of the {role} set"
            )
        if server.auth == "env" and not project.agent_prefix:
            raise Refused(
                f"MCP server {server.name} reads vault entries through `steward secret run`, which reads "
                "only under secrets.agent_prefix, and project.toml leaves it empty"
            )
        for path in (str(STEWARD), str(project.root)) if server.auth == "env" else ():
            if escaped(path) != path:  # its config names it in UTF-8 alone
                raise Refused(
                    f"MCP server {server.name} cannot start through {escaped(path)}: it is not UTF-8"
                )
    return servers


def arguments(project: Config, servers: tuple[Server, ...], agent: str, worktree: Path) -> list[str]:
    """The arguments that give `agent` in the lane's `worktree` exactly `servers`: for Claude, the config it
    writes beside the worktree, outside its checkout, so the lane can neither change a tracked file with it
    nor commit it; for Codex, its `-c` overrides."""
    launched = {
        server.name: (server.transport, _launched(project, server, worktree.name)) for server in servers
    }
    if agent == "claude":
        path = worktree.with_name(f"{worktree.name}.mcp.json")
        mcp = {name: {"type": transport, **how} for name, (transport, how) in launched.items()}
        # never into a FIFO or link a lane planted there (#208), nor through one on the way (#227)
        events.replace(
            path, json.dumps({"mcpServers": mcp}, indent=2) + "\n", top=events.local_dir(project.root)
        )
        return ["--mcp-config", str(path)]
    return [
        argument
        for name, (_, how) in launched.items()
        for key, value in how.items()
        for argument in ("-c", f"mcp_servers.{name}.{key}={_toml(value)}")
    ]


def _launched(project: Config, server: Server, lane: str) -> dict:
    """How the agent starts `server`. A stdio one starts in `/`, never in the agent's cwd, the lane's
    worktree: it runs outside any sandbox, and there `npx` would run a package the lane put in its
    `node_modules`. One that reads the vault starts as `steward secret run`, given the project and the lane by
    name, as Codex passes a server little of its own environment."""
    if server.transport == "http":
        return {"url": server.url}
    if server.auth != "env":
        return {"command": "/bin/sh", "args": [*IN_ROOT, *server.command]}
    bindings = [
        argument
        for variable, entry in server.entries.items()
        for argument in ("--env", f"{variable}={project.agent_prefix}{entry}")
    ]
    return {
        "command": "/bin/sh",
        "args": [*IN_ROOT, str(STEWARD), "secret", "run", *bindings, "--", *server.command],
        "env": {"STEWARD_PROJECT": str(project.root), "STEWARD_LANE": lane},
    }


def _toml(value: str | list[str] | dict[str, str]) -> str:
    """`value` as Codex's `-c` reads it, TOML."""
    if isinstance(value, str):
        return _string(value)
    if isinstance(value, list):
        return f"[{', '.join(map(_string, value))}]"
    return "{" + ", ".join(f"{key} = {_string(item)}" for key, item in value.items()) + "}"


def configure(parser: argparse.ArgumentParser) -> None:
    from steward.cli import global_options

    actions = parser.add_subparsers(title="actions", dest="action", metavar="<action>", required=True)
    listed = actions.add_parser(
        "list",
        parents=[global_options()],
        help="list a role's MCP servers: name, access, environments and agents",
    )
    listed.add_argument("--role", required=True, choices=MCP_ROLES)
    render = actions.add_parser(
        "render",
        parents=[global_options()],
        help="print the arguments that give a lane's agent its role's MCP servers",
        description="Print the arguments that give the agent in a lane's worktree its role's MCP servers: "
        "for Claude, --mcp-config and the config it writes beside the worktree; for Codex, its -c overrides.",
    )
    render.add_argument("--agent", required=True, choices=AGENTS)
    render.add_argument("--role", required=True, choices=MCP_ROLES)
    render.add_argument("--worktree", required=True, metavar="<path>")


def run(args: argparse.Namespace) -> int:
    try:
        root = resolve(args.project, os.environ, Path.cwd()).root
        project = config.load(root)
        if args.action == "list":
            lines = [
                "  ".join(
                    (
                        server.name,
                        server.access,
                        ",".join(server.environments) or "-",
                        ",".join(server.agents),
                    )
                )
                for server in sets(project)[args.role]
            ]
        else:
            worktree = Path(os.path.abspath(args.worktree))
            if worktree.parent != worktrees_dir(root):
                raise Refused(f"{worktree} is not a lane's worktree, in {worktrees_dir(root)}")
            servers = rendered(project, args.role, args.agent)
            lines = [shlex.join(arguments(project, servers, args.agent, worktree))]
    except log.ERRORS as error:
        print(log.inert(f"steward mcp {args.action}: {log.recordable(*parts(error))}"), file=sys.stderr)
        return 1
    for line in lines:
        print(log.inert(line))
    return 0
