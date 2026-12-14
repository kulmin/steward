"""`project.toml`: the static project config (DESIGN §2), loaded with `tomllib` and validated."""

from __future__ import annotations

import os
import pwd
import re
import tomllib
import zoneinfo
from collections.abc import Iterable
from pathlib import Path
from typing import NamedTuple

LANE_KINDS = ("author", "gate", "accept", "investigate")
MCP_ROLES = ("coordinator", *LANE_KINDS)  # each with its own MCP servers (DESIGN §7)
BACKENDS = ("auto", "orca", "plain")
AGENTS = ("claude", "codex")
REPO_ROLES = ("primary", "submodule", "ops", "reference")
SECRET_BACKENDS = ("keepassxc", "secret-service")
# The vault group every agent_prefix lies in, the one KeePassXC serves on Secret Service (DESIGN §6.5).
SECRET_GROUP = "agents/"
# A gate runs `/code-review` through the Skill tool, which `dontAsk` denies unless it is listed.
DEFAULT_ALLOWED_TOOLS = {
    kind: ("Bash", "Read", "Edit", "Write", "Glob", "Grep") + (("Skill",) if kind == "gate" else ())
    for kind in LANE_KINDS
}
DEFAULT_DUE = {"author": "4h", "gate": "1h", "accept": "2h", "investigate": "2h"}
# Seconds `lane ask` waits for a reply, below each agent's default tool timeout (DESIGN §2).
DEFAULT_ASK_WAIT = {"claude": 90, "codex": 5}
DEFAULT_CODEX_EFFORT = "medium"
DEFAULT_CHECKS_SETTLE = 60
DEFAULT_CHECK_INTERVAL = 60  # seconds from one start of a project's own check to its next
DEFAULT_CHECK_TIMEOUT = 30  # seconds one run of it may take

# A repo or rule name becomes a path component (`src/<name>`, `rules/<name>.md`), so it can never climb out.
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
# A GitHub repo, `owner/name`, as GitHub names one, never `.` nor `..` for a name: a project's repo, and a
# submodule's that a URL relative to it names (`lanecmd._github`).
SLUG = re.compile(r"[A-Za-z0-9-]+/(?!\.\.?\Z)[A-Za-z0-9._-]+")
DURATION = re.compile(r"(?:(\d+)d)?(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?")


class ConfigError(Exception):
    """`project.toml` cannot be read or holds an invalid value; the message names the file and the key."""


class Repo(NamedTuple):
    name: str
    slug: str
    role: str
    default_branch: str
    setup: str
    watch: bool  # whether `steward watch github` polls its open PRs
    checks: tuple[str, ...]  # the checks CI on a head must pass; none: every check seen, once settled
    checks_settle: int  # seconds no check may appear or complete before CI with no `checks` has passed


class Check(NamedTuple):
    """A project's own health check (`[[checks]]`), which `steward watch checks <group>` runs."""

    name: str
    group: str
    command: tuple[str, ...]  # an argv, never run through a shell
    interval: int  # seconds from one start to the next
    timeout: int  # seconds a run may take before its process group is killed


class Config(NamedTuple):
    root: Path
    timezone: str
    repos: tuple[Repo, ...]
    checks: tuple[Check, ...]
    backend: str
    agent: str
    claude_args: tuple[str, ...]
    codex_args: tuple[str, ...]
    # Codex lanes skip the user config, so steward passes the model (empty: Codex's own default) and effort.
    codex_model: str
    codex_effort: str
    ask_wait: dict[str, int]
    allowed_tools: dict[str, tuple[str, ...]]
    rules: dict[str, tuple[str, ...]]
    due: dict[str, int]
    lanes_max: int | None  # the most lane slots in use `lane start` allows ([lanes] max); None: no cap
    # The host's available memory in MiB lane starts leave free ([lanes] min_available_mb); None: a share of
    # the host's (`now.floor`)
    min_available_mb: int | None
    # The vault path every entry `steward secret` reads starts with, ending in a slash; empty refuses all.
    agent_prefix: str
    secret_backend: str  # what `steward secret run` reads through, never guessed from the host
    secret_tool: (
        str  # `secret-tool`'s absolute path ([secrets] secret_tool); empty: the system's default path
    )
    keepassxc_cli: str  # `keepassxc-cli`'s ([secrets] keepassxc_cli); empty: that path, then KeePassXC.app
    mcp_servers: tuple[str, ...]  # the catalog's MCP servers the project selects ([mcp] servers)
    mcp_roles: dict[
        str, tuple[str, ...]
    ]  # each role's that [mcp.roles] sets; a role it does not gets its default
    mcp_connectors: tuple[str, ...]  # the URLs of the claude.ai connectors the root keeps ([mcp] connectors)
    # Keys this version does not know: a newer steward may have written them, so they warn rather than fail.
    unknown_keys: tuple[str, ...]

    @property
    def primary_slug(self) -> str | None:
        """The slug of the first repo whose role is primary, else of the first repo; None without one."""
        first = min(self.repos, key=lambda repo: repo.role != "primary", default=None)
        return first and first.slug


def parse_duration(text: str) -> int:
    """`"1h30m"` → 5400 seconds. Units d, h, m and s, largest first; the total must be positive."""
    match = DURATION.fullmatch(text)
    if not text or not match:
        raise ValueError(f"not a duration: {text!r} (use for example 90m, 2h or 1d)")
    days, hours, minutes, seconds = (int(part or 0) for part in match.groups())
    total = ((days * 24 + hours) * 60 + minutes) * 60 + seconds
    if total <= 0:
        raise ValueError(f"not a positive duration: {text!r}")
    return total


class _Table:
    """One TOML table being validated: typed getters that record which keys were read."""

    def __init__(self, path: Path, prefix: str, data: object):
        self.path, self.prefix = path, prefix
        if not isinstance(data, dict):
            raise self.error("", "must be a table")
        self.data, self.seen = data, set()

    def error(self, key: str, problem: str) -> ConfigError:
        return ConfigError(f"{self.path}: {(self.prefix + key).rstrip('.')} {problem}")

    def get(self, key: str, kind: type, default: object) -> object:
        self.seen.add(key)
        value = self.data.get(key, default)
        if not isinstance(value, kind) or (kind is int and isinstance(value, bool)):
            raise self.error(key, f"must be a {kind.__name__}, not {type(value).__name__}")
        return value

    def choice(self, key: str, choices: tuple[str, ...], default: str) -> str:
        value = self.get(key, str, default)
        if value not in choices:
            raise self.error(key, f"must be one of {', '.join(choices)}, not {value!r}")
        return value

    def strings(self, key: str, default: tuple[str, ...] = ()) -> tuple[str, ...]:
        value = self.get(key, list, list(default))
        if not all(isinstance(item, str) for item in value):
            raise self.error(key, "must be a list of strings")
        return tuple(value)

    def table(self, key: str) -> _Table:
        self.seen.add(key)
        return _Table(self.path, f"{self.prefix}{key}.", self.data.get(key, {}))

    def per_lane_kind(self, key: str) -> _Table:
        table = self.table(key)
        for kind in table.data:
            if kind not in LANE_KINDS:
                raise table.error(kind, f"is not a lane kind ({', '.join(LANE_KINDS)})")
        return table

    def unknown(self) -> list[str]:
        return [f"{self.prefix}{key}" for key in self.data if key not in self.seen]


def _unfolded(named: Iterable[tuple[str, _Table, str, str]]) -> None:
    """Refuse two declared names that differ yet fold alike (`dispatch.folded`) and become paths in one
    directory, each given as `(directory, table, key, name)`: a filesystem that folds case, as macOS's default
    APFS does, opens both as one file (#405)."""
    from steward.dispatch import folded  # which imports this module

    first: dict[tuple[str, str], str] = {}
    for directory, table, key, name in named:
        other = first.setdefault((directory, folded(name)), name)
        if other != name:
            raise table.error(key, f"{name!r} and {other!r} are one path in {directory} where case folds")


def read(root: Path) -> dict:
    """`<root>/project.toml` parsed, not validated. The owner writes it, so a link, a FIFO or any other file
    there refuses with the owner's remedy (`events.planted`), as does a file with another name too
    (`events.linked`)."""
    from steward.events import contents  # which imports this module

    path = root / "project.toml"
    try:
        return tomllib.loads(contents(path, whose="owner").decode())
    except OSError as error:  # planted's line names the path itself and keeps its parts (`dispatch.parts`)
        raise ConfigError(f"{path}: {error.strerror}" if error.strerror else str(error)) from error
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise ConfigError(f"{path}: {error}") from error


def load(root: Path) -> Config:
    """Read and validate `<root>/project.toml`; a missing key takes its default."""
    path = root / "project.toml"
    top = _Table(path, "", read(root))
    timezone = top.get("timezone", str, "UTC")
    try:
        zoneinfo.ZoneInfo(timezone)
    except (ValueError, zoneinfo.ZoneInfoNotFoundError):
        raise top.error("timezone", f"is not a known time zone: {timezone!r}") from None

    repos, tables, named = [], [top], []
    for index, entry in enumerate(top.get("repos", list, [])):
        table = _Table(path, f"repos[{index}].", entry)
        tables.append(table)
        name, slug = table.get("name", str, ""), table.get("slug", str, "")
        if not NAME.fullmatch(name):
            raise table.error("name", f"must be a directory name under src/, not {name!r}")
        if not SLUG.fullmatch(slug):
            raise table.error("slug", f"must be a GitHub owner/name, not {slug!r}")
        if any(repo.name == name for repo in repos):
            raise table.error("name", f"{name!r} is used by two repos")
        named.append(("src/", table, "name", name))
        repos.append(
            Repo(
                name=name,
                slug=slug,
                role=table.choice("role", REPO_ROLES, "primary"),
                default_branch=table.get("default_branch", str, "main"),
                setup=table.get("setup", str, ""),
                watch=table.get("watch", bool, False),
                checks=table.strings("checks"),
                checks_settle=table.get("checks_settle", int, DEFAULT_CHECKS_SETTLE),
            )
        )
        if repos[-1].checks_settle < 0:
            raise table.error("checks_settle", f"must be 0 or more seconds, not {repos[-1].checks_settle}")

    checks: list[Check] = []
    for index, entry in enumerate(top.get("checks", list, [])):
        table = _Table(path, f"checks[{index}].", entry)
        tables.append(table)
        name, group = table.get("name", str, ""), table.get("group", str, "")
        for key, value in (("name", name), ("group", group)):
            if not NAME.fullmatch(value):  # a line's subject and a watcher's file name
                raise table.error(key, f"must be a name of letters, digits, '.', '_' and '-', not {value!r}")
        if any(check.name == name for check in checks):
            raise table.error("name", f"{name!r} is used by two checks")
        named.append(("local/monitors/", table, "group", group))  # its runner's lock and monitor file
        command = table.strings("command")
        if not command or not command[0]:
            raise table.error("command", "must name a program first")
        seconds = {}
        for key, default in (("interval", DEFAULT_CHECK_INTERVAL), ("timeout", DEFAULT_CHECK_TIMEOUT)):
            seconds[key] = table.get(key, int, default)
            if seconds[key] <= 0:
                raise table.error(key, f"must be 1 or more seconds, not {seconds[key]}")
        checks.append(Check(name, group, command, **seconds))

    dispatch = top.table("dispatch")
    plain = top.table("plain")
    secrets = top.table("secrets")
    mcp = top.table("mcp")
    mcp_roles = mcp.table("roles")
    tables += [dispatch, plain, secrets, mcp, mcp_roles]
    for role in mcp_roles.data:
        if role not in MCP_ROLES:
            raise mcp_roles.error(role, f"is not a role ({', '.join(MCP_ROLES)})")
    agent_prefix = secrets.get("agent_prefix", str, "")
    # Ending in a slash, else `agents/app` would let `agents/apple/` by; and in SECRET_GROUP, else Secret
    # Service would read another entry than the one named and logged
    if agent_prefix and not (agent_prefix.startswith(SECRET_GROUP) and agent_prefix.endswith("/")):
        raise secrets.error(
            "agent_prefix", f"must be a group path under {SECRET_GROUP} ending in /, not {agent_prefix!r}"
        )
    secret_tools = {key: secrets.get(key, str, "") for key in ("secret_tool", "keepassxc_cli")}
    for key, path in secret_tools.items():
        # `~/` is the home the system lists for this machine's user, so one synced file names each machine's
        # own tool (#568); never $HOME, which a lane sets, as it sets PATH
        if path.startswith("~/"):
            try:
                home = pwd.getpwuid(os.getuid()).pw_dir
            except KeyError:  # no passwd entry: a container's bare uid, or a failed NSS lookup
                raise secrets.error(
                    key, f"names ~/, but the system lists no home for uid {os.getuid()}"
                ) from None
            secret_tools[key] = path = os.path.join(home, path[2:])
        if path and not os.path.isabs(path):
            raise secrets.error(key, f"must be an absolute path or one under ~/, not {path!r}")
    tools = plain.per_lane_kind("allowed_tools")
    waits = plain.table("ask_wait")
    tables.append(waits)
    ask_wait = {}
    for agent in AGENTS:
        ask_wait[agent] = waits.get(agent, int, DEFAULT_ASK_WAIT[agent])
        if ask_wait[agent] < 0:
            raise waits.error(agent, f"must be 0 or more seconds, not {ask_wait[agent]}")
    rules = top.per_lane_kind("rules")
    for kind in LANE_KINDS:
        for name in rules.strings(kind):
            if not NAME.fullmatch(name):
                raise rules.error(kind, f"names a rule that is not a file name under rules/: {name!r}")
            named.append(("rules/", rules, kind, name))
    _unfolded(named)
    due = top.per_lane_kind("due")
    due_seconds = {}
    for kind in LANE_KINDS:
        try:
            due_seconds[kind] = parse_duration(due.get(kind, str, DEFAULT_DUE[kind]))
        except ValueError as error:
            raise due.error(kind, str(error)) from None
    limits = top.table("lanes")
    tables.append(limits)
    bounds = {key: limits.get(key, int, 0) for key in ("max", "min_available_mb") if key in limits.data}
    for key, value in bounds.items():
        if value < 1:
            raise limits.error(key, f"must be 1 or more, not {value}")

    return Config(
        root=root,
        timezone=timezone,
        repos=tuple(repos),
        checks=tuple(checks),
        backend=dispatch.choice("backend", BACKENDS, "auto"),
        agent=dispatch.choice("agent", AGENTS, "claude"),
        claude_args=plain.strings("claude_args"),
        codex_args=plain.strings("codex_args"),
        codex_model=plain.get("codex_model", str, ""),
        codex_effort=plain.get("codex_effort", str, DEFAULT_CODEX_EFFORT),
        ask_wait=ask_wait,
        allowed_tools={kind: tools.strings(kind, DEFAULT_ALLOWED_TOOLS[kind]) for kind in LANE_KINDS},
        rules={kind: rules.strings(kind) for kind in LANE_KINDS},
        due=due_seconds,
        lanes_max=bounds.get("max"),
        min_available_mb=bounds.get("min_available_mb"),
        agent_prefix=agent_prefix,
        secret_backend=secrets.choice("backend", SECRET_BACKENDS, "keepassxc"),
        secret_tool=secret_tools["secret_tool"],
        keepassxc_cli=secret_tools["keepassxc_cli"],
        mcp_servers=mcp.strings("servers"),
        mcp_roles={role: mcp_roles.strings(role) for role in MCP_ROLES if role in mcp_roles.data},
        mcp_connectors=mcp.strings("connectors"),
        unknown_keys=tuple(key for table in tables for key in table.unknown()),
    )


def local_timezone() -> str:
    """The host's IANA zone from `/etc/localtime`, else UTC: the skeleton's guess at the owner's zone."""
    target = os.path.realpath("/etc/localtime")
    _, marker, name = target.partition("zoneinfo/")
    return name if marker and name else "UTC"


def skeleton() -> str:
    """The `project.toml` that `steward init` writes; every value is the default spelled out."""
    tools = {kind: ", ".join(f'"{tool}"' for tool in DEFAULT_ALLOWED_TOOLS[kind]) for kind in LANE_KINDS}
    per_kind = {
        "allowed_tools": "".join(f"{kind} = [{tools[kind]}]\n" for kind in LANE_KINDS),
        "rules": "".join(f"{kind} = []\n" for kind in LANE_KINDS),
        "due": "".join(f'{kind} = "{DEFAULT_DUE[kind]}"\n' for kind in LANE_KINDS),
    }
    return f"""\
# Steward project config (DESIGN §2). The project root holds no code; each repo is checked out at src/<name>.

# The owner's time zone (an IANA name), for times shown to the owner.
timezone = "{local_timezone()}"

# One [[repos]] entry per code repo:
# [[repos]]
# name = "steward"              # the checkout at src/<name>, and the name `--repo` takes
# slug = "kulmin/steward"       # the GitHub owner/name
# role = "primary"              # primary, submodule, ops or reference
# default_branch = "main"
# setup = ""                    # the lane runs it first in its new worktree (a Codex lane in its sandbox,
#                               # which writes neither HOME nor the repo's shared git config: DESIGN §2)
# watch = false                 # true: `steward watch github` polls its open PRs
# checks = []                   # the checks CI on a head must pass; none: every check seen must, once none
# checks_settle = {DEFAULT_CHECKS_SETTLE}            # has appeared or completed for this many seconds

# One [[checks]] entry per health check of the project's own, which `steward watch checks <group>` runs:
# [[checks]]
# name = "api"                  # the line's subject: ALERT api <the first line of its output>, CLEAR api
# group = "prod"                # the runner that runs it
# command = ["sh", "checks/api.sh"]  # an argv, run in the project root with stdin closed, never by a shell
# interval = {DEFAULT_CHECK_INTERVAL}                 # seconds from one start to the next
# timeout = {DEFAULT_CHECK_TIMEOUT}                  # seconds a run may take, then its group is killed

[dispatch]
backend = "auto"  # auto (orca in an Orca terminal, else plain), orca or plain
agent = "claude"  # claude or codex, for lanes started without --agent

# The plain backend's agents. The *_args are appended to steward's own arguments for every lane.
[plain]
claude_args = []
codex_args = []
codex_model = ""  # Codex lanes skip ~/.codex/config.toml; empty uses Codex's built-in default model
codex_effort = "{DEFAULT_CODEX_EFFORT}"

[plain.ask_wait]  # seconds `steward lane ask` waits for a reply before it exits 3
claude = {DEFAULT_ASK_WAIT["claude"]}
codex = {DEFAULT_ASK_WAIT["codex"]}

[plain.allowed_tools]  # Claude's --allowedTools per lane kind
{per_kind["allowed_tools"]}
# Rule snippets (rules/<name>.md) appended to every brief of a lane kind, in order.
[rules]
{per_kind["rules"]}
# How long a lane of each kind has before its worker_done is overdue.
[due]
{per_kind["due"]}
# `steward lane start` refuses past `max` lanes live or starting (unset: no cap), or when the new lane and
# those every project started on this host in the last 30 minutes, 2 GiB (2048 MiB) for each, could take its
# available memory in MiB (the available column of `free -m` on Linux; vm_stat's pages free, inactive and
# speculative on macOS) below `min_available_mb` (unset: an eighth of each host's own memory).
[lanes]
# max = 4
# min_available_mb = 15000

# The vault group agents may read through `steward secret`, for example "agents/<project>/"; empty: none.
# backend: keepassxc (keepassxc-cli, on every OS, read by the agent `steward secret unlock` starts) or
# secret-service (secret-tool, KeePassXC serving it). secret_tool, keepassxc_cli: the tool's absolute path,
# or "~/…" under each machine's own home, when the system's default path lacks it (never PATH).
[secrets]
agent_prefix = ""
backend = "keepassxc"

# The MCP servers of steward's catalog (catalog/mcp.toml) the project's agents may reach. A role [mcp.roles]
# does not set gets those of them it would by default: the coordinator all; an author docs and read; a gate
# docs; an investigator docs and read; acceptance docs and read, none on prod.
[mcp]
servers = []
connectors = []  # claude.ai connectors `steward root` keeps, each by its URL ("https://…"); never a lane

[mcp.roles]  # coordinator, author, gate, accept, investigate: each a list of servers, within its hard limit
"""
