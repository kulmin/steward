"""An Orca lane's agent's argv, which `steward launch` runs in the lane's terminal (`launch_args`), and
interactive Codex's, a Codex Orca lane's or a Codex root's (`codex_args`), each server a lane's checkout names
in its tracked `.codex/config.toml` disabled (`_disabled_tracked`)."""

from __future__ import annotations

import os
import re
import shlex
import stat
import tomllib
from pathlib import Path

from steward import codexhome, plainargv, safefiles
from steward.config import Config
from steward.dispatch import worktrees_dir
from steward.mcp import Server, claude_flags
from steward.noask import NO_ASK_CLAUDE, NO_ASK_CODEX
from steward.project import _string
from steward.refusals import Refusal, Refused, Written, parts

CODEX_OWN = ["codex_tui"]  # the server interactive Codex adds of its own, which no flag turns off (C1)
READY = "{lane}.ready"  # beside the worktree: the Claude lane's SessionStart hook makes it (`launch_args`)
# What `_disabled_tracked` reads in a tracked Codex config: a server name `-c mcp_servers.<name>` reaches,
# and the keys of a server's table that only a stdio server takes, and only an HTTP one (codex-cli 0.167.2)
BARE_KEY = re.compile(r"[A-Za-z0-9_-]+")
STDIO_KEYS = {"command", "args", "env", "env_vars", "cwd"}
HTTP_KEYS = {
    "url",
    "bearer_token_env_var",
    "http_headers",
    "env_http_headers",
    "http_headers_helper",
    "oauth",
    "oauth_resource",
}


def launch_args(
    project: Config,
    lane: str,
    agent: str,
    servers: tuple[Server, ...],
    mcp: list[str],
    model: str | None,
    effort: str | None,
) -> list[str]:
    """An Orca lane's argv, which `steward launch` runs in the lane's terminal
    (`orcastart.OrcaStart._launch`): the permission mode Orca gives the agents it launches, which a lane
    keeps, with only a plain lane's MCP isolation added, the deny of its question tools, and the model and
    effort, as Orca refuses them for a terminal it did not start (DESIGN §7 item 4).

    Claude's: `mcp.claude_flags`, and a SessionStart hook that marks the prompt reached (`READY`), as Claude
    runs it only past its trust dialog. Interactive Claude also adds the IDE's server, past every flag here,
    which `steward launch` keeps out by the environment it gives it (`launch.NO_IDE`). It reads the user's
    settings alone, which hold Orca's status hooks: the checkout's project and local settings could bring the
    IDE's server back through their `env`, ask before a tool past bypass, or turn the hook off.

    Codex's: `codex_args` for the worktree, on a home of the lane's own (`codexhome.codex_home`), which
    `steward launch` gives it."""
    worktree = worktrees_dir(project.root) / lane
    if agent == "codex":
        return codex_args(project, worktree, servers, mcp, model, effort)
    ready = worktree.with_name(READY.format(lane=lane))
    hook = {
        "matcher": "startup",
        "hooks": [{"type": "command", "command": shlex.join(["touch", str(ready)])}],
    }
    settings = {**NO_ASK_CLAUDE, "hooks": {"SessionStart": [hook]}}
    argv = ["claude", "--dangerously-skip-permissions", "--setting-sources", "user"]
    argv += ["--model", model] if model else []
    return [*argv, *(["--effort", effort] if effort else []), *claude_flags(servers, mcp, **settings)]


def codex_args(
    project: Config,
    folder: Path,
    servers: tuple[Server, ...],
    mcp: list[str],
    model: str | None,
    effort: str | None,
    *,
    root: bool = False,
) -> list[str]:
    """Interactive Codex's argv in `folder`, a lane's worktree or the root, on a home that holds no user
    config (`codexhome.codex_home`): the permission mode Orca gives the agents it launches, which the owner's
    skipped config sets too (C1, #512), the features that bring in servers off (`plainargv.NO_SERVERS_CODEX`),
    the role's servers (`mcp`), the question tools off, `folder` trusted by the one override that skips
    Codex's trust dialog and writes no trust record, and the model and effort the skipped user config would
    have set, project.toml's unless given. A lane's has each server its checkout's tracked
    `.codex/config.toml` names disabled (`_disabled_tracked`); the `root`'s has the servers a plain `codex`
    there starts (#649): the owner's user servers, by the profile in its home (`codexhome.owner_servers`), and
    those of its own `.codex/config.toml`, left on, refused only where one is named as a server of the set."""
    folders = dict.fromkeys((str(folder), os.path.realpath(folder)))
    trusted = ", ".join(f'{_string(each)}={{trust_level="trusted"}}' for each in folders)
    settings = [
        NO_ASK_CODEX,
        *_disabled_tracked(folder, {server.name for server in servers}, root=root),
        f"projects={{{trusted}}}",
        f"model_reasoning_effort={effort or project.codex_effort}",
    ]
    argv = ["codex", "--dangerously-bypass-approvals-and-sandbox", *plainargv.NO_SERVERS_CODEX, *mcp]
    argv += ["-p", codexhome.OWNER] if root else []
    argv += ["-m", model or project.codex_model] if model or project.codex_model else []
    return [*argv, *(argument for setting in settings for argument in ("-c", setting))]


def _disabled_tracked(folder: Path, names: set[str], *, root: bool = False) -> list[str]:
    """The `-c` settings that disable each MCP server the tracked `.codex/config.toml` of `folder` (a lane's
    checkout; none for the `root`, which leaves them on: `codex_args`) names, which interactive Codex starts
    in a trusted folder unless each is disabled by name (C1, #512). Each server's table there also gets a
    transport of its own kind, never reached: a `command` for a table with a key only stdio takes, else a
    `url`. On a ChatGPT login Codex reads the `-c` layer's table alone as a server, and `enabled=false` alone
    fails its start ("failed to load workspace requirements: invalid data", #515), while a transport beside a
    key it does not take ("bearer_token_env_var is not supported for stdio") fails on every login. Refused for
    a file steward cannot read as TOML, or reads only through a link, as it could not tell which servers
    start; for a name no `-c mcp_servers.<name>` reaches, one that is no TOML bare key or holds no table; for
    a table with keys of both transports, which Codex rejects; and for one that names a server of the role's
    set, whose keys it would merge into the role's. A `.codex` the checkout tracks as a link or no directory,
    or a `config.toml` as a link or no regular file, refuses in the repo's terms, before any read. The root,
    which disables none, takes only the refusals of a file it cannot read and of a server of the set, in its
    own terms, so it starts whatever a plain `codex` there starts (#649)."""
    holder, fix = (
        ("the root holds", "make the root hold it so")
        if root
        else ("the checkout tracks", "make the repo track it so")
    )
    path = folder / ".codex" / "config.toml"
    for name, shape, kind in (
        (".codex", stat.S_ISDIR, "directory"),
        (".codex/config.toml", stat.S_ISREG, "regular file"),
    ):
        try:
            if not shape(os.lstat(folder / name).st_mode):
                raise Refused(
                    f"{holder} {name} as a link or as no {kind}, and steward reads .codex/config.toml, whose"
                    " MCP servers Codex starts, only as a regular file in a directory, never through a link:"
                    f" {fix}, then start it again"
                )
        except FileNotFoundError:
            return []
    try:
        held = tomllib.loads(safefiles.contents(path, top=folder).decode()).get("mcp_servers", {})
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        why: tuple[str, ...] = ("steward cannot read it as TOML: ", *parts(error))
    else:
        if not isinstance(held, dict):
            why = ("its mcp_servers is no table",)
        elif not root and (
            unreached := [
                name for name in held if not (BARE_KEY.fullmatch(name) and isinstance(held[name], dict))
            ]
        ):
            why = ("it names a server no `-c` override can disable: ", Written(repr(unreached[0])))
        elif not root and (
            mixed := [
                name for name, table in held.items() if STDIO_KEYS & table.keys() and HTTP_KEYS & table.keys()
            ]
        ):
            why = ("it names a server with keys of both stdio and HTTP: ", Written(repr(mixed[0])))
        elif shared := sorted(names & set(held)):
            why = (f"it names {', '.join(shared)} of the role's servers, whose settings it would change",)
        elif root:
            return []
        else:
            return [
                f"mcp_servers.{name}.{setting}"
                for name, table in held.items()
                for setting in (
                    "enabled=false",
                    'command="false"' if STDIO_KEYS & table.keys() else 'url="http://127.0.0.1:9/"',
                )
            ]
    raise Refusal(f"{holder} .codex/config.toml, whose MCP servers Codex starts, and ", *why)
