"""A plain lane's agent's argv (DESIGN §2): its headless launch with the narrowest permissions that still run
it (`launch_args`), and the same resumed in its session (`relaunch_args`), which a session id must be fit to
name (`resumable`)."""

from __future__ import annotations

import re
from pathlib import Path

from steward import cache, noask, plaintmux, project
from steward.config import Config
from steward.mcp import Server, claude_flags
from steward.refusals import Refused

# The Codex features on by default (0.167.2) that bring in MCP servers past `-c mcp_servers.*`: a ChatGPT
# login's apps server, its plugins' servers, and the servers a skill names as dependencies, which Codex offers
# to install into the user config
NO_SERVERS_CODEX = [
    argument
    for feature in ("apps", "plugins", "skill_mcp_dependency_install")
    for argument in ("-c", f"features.{feature}=false")
]
# A session id (a UUID, as Claude and Codex make them), never an option, and bounded: the lane may write it,
# and a relaunch's `lane.resumed` holds it
SESSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")


def launch_args(
    agent: str,
    *,
    executable: str,
    config: Config,
    kind: str,
    session: str,
    servers: tuple[Server, ...],
    mcp: list[str],
    model: str,
    effort: str,
    writes: list[Path],
) -> list[str]:
    """The agent's launch arguments: the narrowest permissions that still run headless (DESIGN §2). A Codex
    lane's are a permission profile of Codex's own (`default_permissions`), as its legacy `-s
    workspace-write`, with `--add-dir`, can deny nothing: it reads everything, writes its worktree and the
    roots steward grants (the lane's own, `writes`, too), never /tmp, where Codex could leave the empty `.git`
    it makes in each root it may write, which every project below would meet (#898), and reaches the network,
    but never the directory of steward's own tmux server's socket (`plaintmux.server`), so it cannot connect
    to that server, which would run its commands outside the sandbox (#449). Its approval policy is `never`:
    unset, Codex 0.180.0 lets a reviewer model allow a command outside (#896). Either agent reaches the MCP
    servers `servers` alone, which `mcp` gives it (`mcp.arguments`), with each one's tools allowed, and no
    other (DESIGN §7 item 4): Claude takes only `--mcp-config`'s (`mcp.claude_flags`); Codex, whose `never`
    would refuse their writing tools, skips its user config and with it every server that config holds, and
    runs without the features that bring in servers of their own (`NO_SERVERS_CODEX`)."""
    if agent == "claude":
        argv = [
            executable,
            "-p",
            "--permission-mode",
            "dontAsk",
            "--allowedTools",
            ",".join([*config.allowed_tools[kind], *(f"mcp__{server.name}" for server in servers)]),
            "--session-id",
            session,
            "--setting-sources",
            "",  # no user, project or local settings: a checkout's .claude/ cannot widen the lane
            *claude_flags(servers, mcp, **noask.NO_ASK_CLAUDE),
        ]
        return [*argv, "--model", model, "--effort", effort]
    paths = [
        *((path, "write") for path in (config.root / "state", cache.path(config.root).parent, *writes)),
        (plaintmux.server(config.root).parent, "deny"),
    ]
    entries = ['":root"={"."="read"}', '":workspace_roots"={"."="write"}']
    entries += [f'{_toml(path)}="{access}"' for path, access in paths]
    argv = [executable, "exec", "--json", "--ignore-user-config", *NO_SERVERS_CODEX, *mcp]
    for server in servers:
        argv += ["-c", f'mcp_servers.{server.name}.default_tools_approval_mode="approve"']
    return [
        *argv,
        "-m",
        model,
        "-c",
        f"model_reasoning_effort={effort}",
        "-c",
        'approval_policy="never"',
        "-c",
        'default_permissions="steward"',
        "-c",
        f"permissions.steward.filesystem={{{', '.join(entries)}}}",
        "-c",
        "permissions.steward.network.enabled=true",
        "-c",
        noask.NO_ASK_CODEX,
    ]


def _toml(path: object) -> str:
    """`path` as a TOML basic string (`project._string`), refused for one Codex cannot read as that exact
    path, so no lane starts with a profile Codex refuses or a deny that misses: one that is not UTF-8
    (surrogate escapes), which no TOML string names, or one holding a character Codex reads as a glob, which
    it has no escape for (#449)."""
    text = str(path)
    if any("\ud800" <= char <= "\udfff" for char in text):
        why = "it is not UTF-8, and Codex reads its permission profile as TOML, which names only UTF-8 paths"
    elif not set(text).isdisjoint("*?[]"):
        why = "Codex reads *, ?, [ and ] in a permission profile's path as a glob, and has no escape for them"
    else:
        return project._string(text)
    raise Refused(f"a Codex lane's sandbox cannot grant or deny {text}: {why}; rename it")


def resumable(session: object) -> bool:
    """Whether `session` (from a `lane.session` the lane may have written) can name the session to resume."""
    return isinstance(session, str) and SESSION.fullmatch(session) is not None


def relaunch_args(agent: str, argv: list[str], session: str) -> list[str]:
    """The launch arguments resumed in `session`: claude refuses `--session-id` with `--resume`, and
    `codex exec resume` takes its options before `resume`, its profile's (`launch_args`) too."""
    if agent == "claude":
        index = argv.index("--session-id")
        return [*argv[:index], *argv[index + 2 :], "--resume", session]
    return [*argv, "resume", session, "-"]
