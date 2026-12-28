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

from steward import safefiles
from steward.filesystem import folded

LANE_KINDS = ("author", "gate", "accept", "investigate")
PR_READERS = ("gate", "investigate")  # with --pr, each starts detached at the PR's head and holds no branch
MCP_ROLES = ("coordinator", *LANE_KINDS)  # each with its own MCP servers (DESIGN §7)
BACKENDS = ("auto", "orca", "plain")
AGENTS = ("claude", "codex")
REPO_ROLES = ("primary", "submodule", "ops", "reference")
SECRET_BACKENDS = ("keepassxc", "secret-service")
# The values a project.toml without the key gets, and the ones `steward init` spells out.
DEFAULT_BACKEND = "auto"
DEFAULT_AGENT = "claude"
DEFAULT_SECRET_BACKEND = "keepassxc"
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
DEFAULT_HEAVY_TIME_LIMIT = "1h"

# A repo or rule name becomes a path component (`src/<name>`, `rules/<name>.md`), so it can never climb out.
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
# A GitHub repo, `owner/name`, as GitHub names one, never `.` nor `..` for a name: a project's repo, and a
# submodule's that a URL relative to it names (`submodules._github`).
SLUG = re.compile(r"[A-Za-z0-9-]+/(?!\.\.?\Z)[A-Za-z0-9._-]+")
# A GitHub app's slug, which GitHub gives to one app alone
APP = re.compile(r"[a-z0-9_-]+")
# A machine's ssh address, a host, `user@host` or a name of ssh's own config: never one ssh reads as an option
SSH_ADDRESS = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.@:-]*")
DURATION = re.compile(r"(?:(\d+)d)?(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?")
# A new lane branch (#53): the project's prefix ([lanes] branch_prefix), then lowercase letters and digits
# joined by -, _ or /: an allowlist, a name that no object id and no shorthand git expands ever has (a file
# git writes in .git, such as info/refs, may share it; steward reads the branch by full ref, so that is moot).
# A prefix is such words ending in / (#738), any the project chooses, so its first word is the project's
# own, never one a lane chose, and a prefix and a lane id (`lanes.new_id`) make such a name too. No first
# word is refused: steward names a lane branch by its full ref (`startchecks.check_names`), so no ref of its
# short name changes what steward reads, and a start asks git for room (`startchecks.crowded`).
DEFAULT_BRANCH_PREFIX = "steward/"
LANE_BRANCH_MOST = 100  # characters
LANE_BRANCH_RULES = f"lowercase letters and digits joined by -, _ or /, at most {LANE_BRANCH_MOST} characters"
_WORDS = r"[a-z0-9]+(?:[-_/][a-z0-9]+)*"
BRANCH_PREFIX = re.compile(rf"{_WORDS}/")
_LANE_ID_LENGTH = len("lane_") + 26  # lane_ and a ULID


def lane_branch(prefix: str | None) -> tuple[re.Pattern[str], str]:
    """A new lane branch under `prefix`, or under any prefix (None: a redispatch's, kept from the prefix the
    project had when its parked lane started): its pattern, and what it is in words."""
    start = BRANCH_PREFIX.pattern if prefix is None else re.escape(prefix)
    pattern = re.compile(rf"(?=.{{1,{LANE_BRANCH_MOST}}}\Z){start}{_WORDS}")
    return pattern, f"{prefix or 'a prefix ending in /'} and {LANE_BRANCH_RULES}"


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
    checks_app: str  # the slug of the GitHub app whose runs alone count for `checks`; empty: any maker's
    checks_settle: int  # seconds no check may appear or complete before CI with no `checks` has passed


class Check(NamedTuple):
    """A project's own health check (`[[checks]]`), which `steward watch checks <group>` runs."""

    name: str
    group: str
    command: tuple[str, ...]  # an argv, never run through a shell
    interval: int  # seconds from one start to the next
    timeout: int  # seconds a run may take before its process group is killed


class Machine(NamedTuple):
    """Another machine that runs lanes for this project (`[[machines]]`, `lane start --environment`)."""

    name: str
    ssh: str
    root: str  # this project's root there, absolute or under ~/


class Config(NamedTuple):
    root: Path
    timezone: str
    repos: tuple[Repo, ...]
    checks: tuple[Check, ...]
    machines: tuple[Machine, ...]
    backend: str
    agent: str
    claude_args: tuple[str, ...]
    codex_args: tuple[str, ...]
    # A Codex agent skips the user config, so steward passes its model and effort: a lane's unless its start
    # names others, which it must where these are empty (`lanemodel.chosen`), and the root's.
    codex_model: str
    codex_effort: str
    ask_wait: dict[str, int]
    allowed_tools: dict[str, tuple[str, ...]]
    rules: dict[str, tuple[str, ...]]
    due: dict[str, int]
    lanes_max: int | None  # the most lane slots in use per host ([lanes] max, `now.slots`); None: no cap
    # The host's available memory in MiB lane starts leave free ([lanes] min_available_mb); None: a share of
    # the host's (`now.floor`)
    min_available_mb: int | None
    save_work: bool  # whether lanes save on GitHub what they have not pushed ([lanes] save_work, `keep`)
    heavy_places: int | None  # the heavy runs at once per host ([heavy] places); None: by its CPUs (`heavy`)
    heavy_time_limit: int  # seconds one may run ([heavy] time_limit)
    branch_prefix: str  # what a new lane branch starts with ([lanes] branch_prefix, `lane_branch`)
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

    def duration(self, key: str, default: str) -> int:
        try:
            return parse_duration(self.get(key, str, default))
        except ValueError as error:
            raise self.error(key, str(error)) from None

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
    """Refuse two declared names that differ yet fold alike (`filesystem.folded`) and become paths in one
    directory, each given as `(directory, table, key, name)`: a filesystem that folds case, as macOS's default
    APFS does, opens both as one file (#405)."""
    first: dict[tuple[str, str], str] = {}
    for directory, table, key, name in named:
        other = first.setdefault((directory, folded(name)), name)
        if other != name:
            raise table.error(key, f"{name!r} and {other!r} are one path in {directory} where case folds")


def read(root: Path) -> dict:
    """`<root>/project.toml` parsed, not validated. The owner writes it, so a link, a FIFO or any other file
    there refuses with the owner's remedy (`safefiles.planted`), as does a file with another name too
    (`safefiles.linked`)."""
    path = root / "project.toml"
    try:
        return tomllib.loads(safefiles.contents(path, whose="owner").decode())
    except OSError as error:  # planted's line names the path itself and keeps its parts (`refusals.parts`)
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
                checks_app=table.get("checks_app", str, ""),
                checks_settle=table.get("checks_settle", int, DEFAULT_CHECKS_SETTLE),
            )
        )
        if (app := repos[-1].checks_app) and not APP.fullmatch(app):
            raise table.error("checks_app", f"must be a GitHub app's slug, as github-actions, not {app!r}")
        if app and not repos[-1].checks:  # it would guard nothing
            raise table.error("checks_app", "needs `checks`, the checks the app has to have made")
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

    machines: list[Machine] = []
    for index, entry in enumerate(top.get("machines", list, [])):
        table = _Table(path, f"machines[{index}].", entry)
        tables.append(table)
        machine = Machine(*(table.get(key, str, "") for key in Machine._fields))
        if not NAME.fullmatch(machine.name) or any(machine.name == other.name for other in machines):
            raise table.error("name", f"must be a name no other machine has, not {machine.name!r}")
        if not SSH_ADDRESS.fullmatch(machine.ssh):
            raise table.error("ssh", f"must be an ssh address, such as user@host, not {machine.ssh!r}")
        if not machine.root.startswith(("/", "~/")):
            raise table.error("root", f"must be an absolute path or one under ~/, not {machine.root!r}")
        machines.append(machine)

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
    due_seconds = {kind: due.duration(kind, DEFAULT_DUE[kind]) for kind in LANE_KINDS}
    limits, heavy = top.table("lanes"), top.table("heavy")
    tables += [limits, heavy]
    bounds = {}
    for table, key in ((limits, "max"), (limits, "min_available_mb"), (heavy, "places")):
        if key in table.data and table.get(key, int, 0) < 1:
            raise table.error(key, f"must be 1 or more, not {table.data[key]}")
        bounds[key] = table.data.get(key)
    branch_prefix = limits.get("branch_prefix", str, DEFAULT_BRANCH_PREFIX)
    if not BRANCH_PREFIX.fullmatch(branch_prefix) or len(branch_prefix) + _LANE_ID_LENGTH > LANE_BRANCH_MOST:
        raise limits.error(
            "branch_prefix",
            "must be lowercase letters and digits joined by -, _ or / and ending in /, at most "
            f"{LANE_BRANCH_MOST - _LANE_ID_LENGTH} characters so a lane id fits, not {branch_prefix!r}",
        )

    return Config(
        root=root,
        timezone=timezone,
        repos=tuple(repos),
        checks=tuple(checks),
        machines=tuple(machines),
        backend=dispatch.choice("backend", BACKENDS, DEFAULT_BACKEND),
        agent=dispatch.choice("agent", AGENTS, DEFAULT_AGENT),
        claude_args=plain.strings("claude_args"),
        codex_args=plain.strings("codex_args"),
        codex_model=plain.get("codex_model", str, ""),
        codex_effort=plain.get("codex_effort", str, ""),
        ask_wait=ask_wait,
        allowed_tools={kind: tools.strings(kind, DEFAULT_ALLOWED_TOOLS[kind]) for kind in LANE_KINDS},
        rules={kind: rules.strings(kind) for kind in LANE_KINDS},
        due=due_seconds,
        lanes_max=bounds["max"],
        min_available_mb=bounds["min_available_mb"],
        save_work=limits.get("save_work", bool, False),
        heavy_places=bounds["places"],
        heavy_time_limit=heavy.duration("time_limit", DEFAULT_HEAVY_TIME_LIMIT),
        branch_prefix=branch_prefix,
        agent_prefix=agent_prefix,
        secret_backend=secrets.choice("backend", SECRET_BACKENDS, DEFAULT_SECRET_BACKEND),
        secret_tool=secret_tools["secret_tool"],
        keepassxc_cli=secret_tools["keepassxc_cli"],
        mcp_servers=mcp.strings("servers"),
        mcp_roles={role: mcp_roles.strings(role) for role in MCP_ROLES if role in mcp_roles.data},
        unknown_keys=tuple(key for table in tables for key in table.unknown()),
    )
