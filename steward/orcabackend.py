"""The Orca dispatch backend (DESIGN §2): the plain backend's worktrees, shown in Orca, agents dispatched as
Orca workers, and lane messages as Orca orchestration messages.

`lane start` reads the coordinator's Run before it makes the lane id, so a Run Orca refuses to name makes
nothing. Steward makes the worktree under the root with git, as the plain backend does; once Orca has
discovered the worktree and the lane's agent sits at its prompt, it binds a Run if none is, creates the task
and dispatches the worker into it, so Orca never starts an agent on an unchecked tree, and a start refused
before then binds no Run and leaves no task (#580); one refused after names the tasks and the Run it leaves
in Orca, which has no command to remove either, or says Orca may hold one whose creating call's answer it
could not read (#582). Every Orca message a lane sends, and every one the coordinator reads, is also the same
steward event as under the plain backend, with the Orca message id in `message`, so the log does not depend
on the backend.

The coordinator's side acts only on this host's launch record of the lane (`lanes.record`): the brief and
worktree it dispatches, and the dispatch and Run it messages, judges and stops, which `start` adds there
before it logs `lane.dispatched`. A lane may write the log, so a dispatch named only there is never stopped or
messaged, and never maps a mailbox message to a lane.
"""

from __future__ import annotations

import contextlib
import functools
import json
import os
import re
import shlex
import stat
import time
import tomllib
import unicodedata
from collections.abc import Callable, Mapping
from pathlib import Path

from steward import blobs, cache, environment, events, lanes, locks, log, orca, plain, scrub
from steward.config import Config
from steward.dispatch import (
    OWNER_CODEX_HOME,
    DispatchBackend,
    Target,
    new_tree,
    owner_codex_home,
    resolved,
    worktrees_dir,
)
from steward.lanes import Lane
from steward.lanetree import add_worktree, counts_as_worktrees, left, remove_worktree
from steward.mcp import STEWARD, Server, _toml, claude_flags
from steward.noask import NO_ASK_CLAUDE, NO_ASK_CODEX
from steward.owngit import lane_git
from steward.project import _string
from steward.refusals import Marked, Refusal, Refused, Written, parts

# Orca message type → the steward event a lane's message of that type is.
INBOX_KINDS = {
    "worker_done": "lane.done",
    "question": "lane.ask",
    "heartbeat": "lane.heartbeat",
    "escalation": "lane.escalation",
}
ORCA_TYPES = {kind: orca_type for orca_type, kind in INBOX_KINDS.items()}
SUBJECT = 80  # characters of a body's first line that make a message's subject
DISPATCH_WAIT = 30.0  # seconds a lane command waits for the coordinator to record lane.dispatched
RELEASED = ("released", "already_released")  # worker-release states in which the agent's terminal is closed
# Intervals the watcher's pull waits for a batch (120 s at the default, as Orca's)
WAITS = 12
REQUEST = "inbox.request"  # the pull's check of each Run on record (`OrcaBackend._request`)
# A check on record as steward writes it: a UUID as `events.uuid4` makes it, and its wait in the milliseconds
# `orca.check` sends, below a JavaScript timer's bound
REQUEST_ID = re.compile("[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
REQUEST_WAIT = range(2**31)
# Seconds of a waiting check on record that a pull with no interval (a drain's) asks again, after the CLI's
# start and round trip, which it times first; the check stays on record after
REPLAY_WAIT = 3.0
RESTART_WAIT = 5.0  # seconds before the one retry of a start Orca failed at its agent-readiness stage
RETRY = "wait until Orca answers and is done removing it"  # the step, with `left`'s, of a removal Orca held
PROMPT_WAIT = 60.0  # seconds from a Claude lane's terminal's start to its agent's prompt (`_launch`)
# Claude's config lock as claude 2.1.330 takes it (`trust`): proper-lockfile's default stale threshold, a
# lock whose mtime is older is stale, and the longest its own config save waits for a held one, a backoff
# of 0.2+0.4+0.8+1.6+3.2+4 s, each up to doubled by its jitter; a writer keeping it fresh longer fails it too
CLAUDE_STALE = 10.0
TRUST_WAIT = 20.4
CODEX_OWN = ["codex_tui"]  # the server interactive Codex adds of its own, which no flag turns off (C1)
OWNER = "owner"  # the Codex root's profile, `<OWNER>.config.toml` in its home (`owner_servers`)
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
# Bytes of a field's JSON that a report cut to fit a line keeps as it is (`_written`): with its text cut to
# plain.ERROR_BYTES, the four other fields an `inbox.message` has at most and the event around them fit
# events.MAX_LINE
FIELD = 300


def require(environ: Mapping[str, str], reason: tuple[str, ...]) -> None:
    """Refuse when the chosen Orca does not answer; a lane never falls back to plain (DESIGN §2)."""
    if orca.cli(environ) is None:
        raise Refusal("the orca backend is chosen (", *reason, "), but the Orca CLI was not found")
    if orca.probe(environ) is None:
        raise Refusal("the orca backend is chosen (", *reason, "), but Orca does not answer")


def launch_args(
    project: Config,
    lane: str,
    agent: str,
    servers: tuple[Server, ...],
    mcp: list[str],
    model: str | None,
    effort: str | None,
) -> list[str]:
    """An Orca lane's argv, which `steward launch` runs in the lane's terminal (`_launch`): the permission
    mode Orca gives the agents it launches, which a lane keeps, with only a plain lane's MCP isolation added,
    the deny of its question tools, and the model and effort, as Orca refuses them for a terminal it did not
    start (DESIGN §7 item 4).

    Claude's: `mcp.claude_flags`, and a SessionStart hook that marks the prompt reached (`READY`), as Claude
    runs it only past its trust dialog. Interactive Claude also adds the IDE's server, past every flag here,
    which `steward launch` keeps out by the environment it gives it (`launch.NO_IDE`). It reads the user's
    settings alone, which hold Orca's status hooks: the checkout's project and local settings could bring the
    IDE's server back through their `env`, ask before a tool past bypass, or turn the hook off.

    Codex's: `codex_args` for the worktree, on a home of the lane's own (`codex_home`), which `steward
    launch` gives it."""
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
    config (`codex_home`): the permission mode Orca gives the agents it launches, which the owner's skipped
    config sets too (C1, #512), the features that bring in servers off (`plain.NO_SERVERS_CODEX`), the
    role's servers (`mcp`), the question tools off, `folder` trusted by the one override that skips Codex's
    trust dialog and writes no trust record, and the model and effort the skipped user config would have set,
    project.toml's unless given. A lane's has each server its checkout's tracked `.codex/config.toml` names
    disabled (`_disabled_tracked`); the `root`'s has the servers a plain `codex` there starts (#649): the
    owner's user servers, by the profile in its home (`owner_servers`), and those of its own
    `.codex/config.toml`, left on, refused only where one is named as a server of the set."""
    folders = dict.fromkeys((str(folder), os.path.realpath(folder)))
    trusted = ", ".join(f'{_string(each)}={{trust_level="trusted"}}' for each in folders)
    settings = [
        NO_ASK_CODEX,
        *_disabled_tracked(folder, {server.name for server in servers}, root=root),
        f"projects={{{trusted}}}",
        f"model_reasoning_effort={effort or project.codex_effort}",
    ]
    argv = ["codex", "--dangerously-bypass-approvals-and-sandbox", *plain.NO_SERVERS_CODEX, *mcp]
    argv += ["-p", OWNER] if root else []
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
        held = tomllib.loads(events.contents(path, top=folder).decode()).get("mcp_servers", {})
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


def codex_home(root: Path, name: str) -> Path:
    """The `CODEX_HOME` of a Codex Orca lane, by its id, or of the root session (`name` "root", which no lane
    id is), in the root's `local/` as it resolves, the owner's link there followed and no other
    (`events.beneath`), so the path on record has no link a removal refuses (`linkcheck.linked`) and none
    below `local/` leads it out: its login a link to the owner's, and no user config (`link_login`)."""
    return Path(os.path.realpath(events.local_dir(root)), "codex", name)


def codex_env(environ: Mapping[str, str], home: Path) -> dict[str, str]:
    """What runs Codex on `home` (`codex_home`): it as `CODEX_HOME`, and the owner's home on record
    (`dispatch.OWNER_CODEX_HOME`) for the steward commands that Codex runs."""
    return {"CODEX_HOME": str(home), OWNER_CODEX_HOME: owner_codex_home(environ)}


def link_login(environ: Mapping[str, str], home: Path) -> None:
    """Make `home` (`codex_home`), private, with its `auth.json` a link to the owner's
    (`dispatch.owner_codex_home`), so a token Codex refreshes through it lands in the one file, never a copy
    that signs the other out, nor a link of steward's to it. A home made before, the root's, keeps its link to
    that login; anything else there is refused, as steward deletes no login and runs on none but the owner's
    own. So is a login that, its links followed, lies in a home of steward's (`<root>/local/codex/`), whose
    link would chain and which a retire deletes, or is no file, whose link would dangle (#517)."""
    owner = owner_codex_home(environ)
    login = os.path.join(owner, "auth.json")
    if any(Path(os.path.realpath(path)).is_relative_to(home.parent) for path in (owner, login)):
        raise Refused(
            f"the owner's Codex login, {login}, lies in a Codex home of steward's, under {home.parent}: start"
            " again with CODEX_HOME the owner's own home and STEWARD_OWNER_CODEX_HOME unset"
        )
    if not os.path.isfile(login):
        raise Refused(
            f"the owner's Codex login, {login}, is no file: log in with `codex login` there, or start again"
            " with CODEX_HOME the owner's home that holds it and STEWARD_OWNER_CODEX_HOME unset"
        )
    descriptor = events.beneath(home.parents[1], home, make=True)
    try:
        os.fchmod(descriptor, 0o700)
        try:
            os.symlink(login, "auth.json", dir_fd=descriptor)
        except FileExistsError:
            with contextlib.suppress(OSError):  # no link
                if os.readlink("auth.json", dir_fd=descriptor) == login:
                    return
            raise Refused(
                f"{home / 'auth.json'} is no link to the owner's Codex login, {login}: steward runs Codex on"
                " that login alone, through a link, never a copy; remove it, then start again"
            ) from None
    finally:
        os.close(descriptor)


def owner_config(environ: Mapping[str, str]) -> tuple[dict, tuple[str, ...]]:
    """The MCP servers the owner's user Codex config names (`dispatch.owner_codex_home`), none where it is
    missing, and why steward gives a Codex root none of them, which is empty unless it cannot read that file
    as TOML or its mcp_servers is no table. That never refuses the start: the root runs on a home of its own,
    which that file is not in, and Codex reads forms of TOML 1.1 there (an inline table over several lines or
    with a trailing comma) that the `tomllib` of Python 3.14 refuses (#649)."""
    path = Path(owner_codex_home(environ), "config.toml")
    try:
        held = tomllib.loads(path.read_text(encoding="utf-8")).get("mcp_servers", {})
    except FileNotFoundError:
        return {}, ()
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        why: tuple[str, ...] = ("steward cannot read it as TOML: ", *parts(error))
    else:
        if isinstance(held, dict):
            return held, ()
        why = ("its mcp_servers is no table",)
    return {}, (f"the owner's Codex config, {path}, gives a Codex root none of its MCP servers, as ", *why)


def owner_servers(environ: Mapping[str, str], home: Path, names: set[str]) -> tuple[str, ...]:
    """Write the Codex root's profile (`OWNER`) in its `home` (`codex_home`): each MCP server the owner's
    user config names (`owner_config`), as a plain `codex` reads it, but one named as a server of the
    coordinator's set, `names`, which wins, as its `--mcp-config` does for a Claude root (#649), and return
    why it holds none, which `steward root` prints. Written anew at each start, through no link
    (`events.replace`), so it holds what that config holds now and nothing reaches the owner's home; in a
    file, never in argv, as a server's table may hold a token."""
    held, unread = owner_config(environ)
    lines = [
        f"mcp_servers.{_string(name)} = {_toml(table)}\n" for name, table in held.items() if name not in names
    ]
    events.replace(home / f"{OWNER}.config.toml", "".join(lines), top=home.parents[1])
    return unread


# The dialog Claude 2.1.346 stops at before its Bypass Permissions warning, by the file and what reading it
# found (`environment.ClaudeFileError`): seen live for a managed file or folder no one can read, settings
# nested too deep and a config in UTF-16LE, assumed for the rest of each kind (DESIGN, #572).
DIALOGS = {
    ("managed", "unreadable"): "Settings Error",
    ("managed", "too deep"): "Settings Warning",
    ("user", "too deep"): "Settings Warning",
    ("config", "no JSON"): "Configuration error",
}


def bypass_unaccepted(environ: Mapping[str, str]) -> str | None:
    """Why the Claude of an Orca lane (`launch_args`) would stop at its one-time "Bypass Permissions mode"
    warning, which no one answers there, with the owner's one-time step; None when the owner accepted it.
    Claude 2.1.346 shows it unless a settings file it reads in every folder (`environment.claude_settings`:
    the managed ones, the user's, which accepting it writes) holds `"skipDangerousModePermissionPrompt":
    true`, or its config the older `"bypassPermissionsModeAccepted": true`, which it moves into the user's
    as it starts, so only while the user's is missing or reads as an object: a boolean true, in a file read
    as Claude reads it (`environment.claude_json`, #572). A file read finds no value in is missing (no key)
    or skipped, as Claude skips it, but where Claude stops at a dialog before the warning (`DIALOGS`): that
    is why, by name. A file Claude skips for another field that fails its schema still counts here, as
    steward does not mirror that schema: there the lane still stops at the warning. Nor does it read the
    managed sources `environment.claude_settings` names as unread (server-managed settings, the macOS MDM
    profile, a policy helper): the key only there is missed, so this refuses though the lane would start, and
    the step then is the owner's own line in the user's file; the key only in `managed-settings.json` beside
    one of them counts here, though Claude ignores it, and the lane stops at the warning. Steward never
    accepts it for the owner: it writes no such file, and the lane's `--settings`, which would skip it too,
    never holds it."""
    settings, config = environment.claude_settings(environ), environment.claude_config(environ)
    held = []
    for path in [*settings, config]:
        try:
            read, _ = environment.claude_json(path, path == config)
        except environment.ClaudeFileError as error:
            role = "config" if path == config else "user" if path == settings[-1] else "managed"
            if dialog := DIALOGS.get((role, error.kind)):
                return (
                    f'Claude would stop each Orca lane at its "{dialog}" dialog, which no one answers there:'
                    f" {error}. Fix that file or remove it"
                )
            read = {} if error.kind == "missing" else None
        held.append(read if isinstance(read, dict) else None)
    *found, user, older = held
    if any(each and each.get("skipDangerousModePermissionPrompt") is True for each in [*found, user]) or (
        user is not None and older and older.get("bypassPermissionsModeAccepted") is True
    ):
        return None
    return (
        'Claude would stop each Orca lane at its one-time "Bypass Permissions mode" warning, which steward'
        f" never accepts for the owner: neither {settings[-1]} nor a managed settings file in"
        f' {environment.MANAGED} holds "skipDangerousModePermissionPrompt": true, nor {config} the older'
        ' "bypassPermissionsModeAccepted": true. Accept it once yourself: run `claude'
        ' --dangerously-skip-permissions` in a terminal, choose "Yes, I accept", which writes that setting to'
        f" {settings[-1]}, and quit it. If it shows no such warning, a source steward does not read (your"
        " organization's server-managed settings or a device profile) accepts it already: add"
        f' "skipDangerousModePermissionPrompt": true to {settings[-1]} yourself'
    )


def trust(environ: Mapping[str, str], folder: Path) -> None:
    """Record `folder` trusted in Claude's config (`projects[<folder>].hasTrustDialogAccepted`), as Orca does
    for every agent it launches (orca-ide 1.4.256's `claude-folder-trust-file`), so the Claude steward starts
    there shows no trust dialog: Claude reads no trust of the project root's for a lane's worktree, its own
    git root. The file is Orca's choice of Claude's config, and the change a read-modify-write of that one
    record under the lock Claude and Orca take on it (proper-lockfile's `<file>.lock` directory, read in the
    claude 2.1.330 bundle) and by its rule: a lock older than CLAUDE_STALE is a dead writer's, removed and
    taken, and a fresh one is waited for; the file replaced whole in its directory with its mode; nothing is
    written when a key of the folder (its path and its real path, NFC, as Orca keys it) is trusted already.
    The file is read as Claude reads it (`environment.claude_json`) and written as Claude 2.1.346's own save
    writes it (`environment.claude_dumps`), so Claude reads after the write whatever it read before, the
    record added (#578): an invalid UTF-8 byte comes back replaced, `1e999` or an integer of over 4300
    digits `null`, and a lone surrogate the escape it was (`\\ud800`). Refused, naming the file and why, for
    a folder whose path is not UTF-8, which steward cannot key as Claude does, for a file that read finds no
    value in, or that holds no object of projects, or that is nested deeper than Python's json writes,
    which it reads on Python 3.12 and 3.14, or that steward cannot write or lock within TRUST_WAIT.
    The one write of steward's outside a root (DESIGN §7 item 4)."""
    path = environment.claude_config(environ)
    keys = [os.path.normpath(os.path.abspath(folder)), os.path.realpath(folder)]
    keys = list(dict.fromkeys(unicodedata.normalize("NFC", key) for key in keys))
    why = f"steward cannot record {folder} trusted in Claude's config {path}, as Claude would show its trust "
    try:  # a byte that is not UTF-8, which Python reads as a surrogate (surrogateescape) and Claude does not
        for key in keys:
            key.encode()
    except UnicodeEncodeError:
        raise Refused(
            f"{why}dialog there: its path is not UTF-8, so steward cannot key it as Claude does"
        ) from None
    lock, deadline = Path(f"{path}.lock"), time.monotonic() + TRUST_WAIT
    try:
        while True:
            try:
                os.mkdir(lock)
                break
            except FileExistsError:
                pass
            try:
                if os.stat(lock).st_mtime < time.time() - CLAUDE_STALE:  # a dead writer's, as Claude takes it
                    os.rmdir(lock)
                    continue
            except FileNotFoundError:  # released meanwhile
                continue
            if time.monotonic() > deadline:
                raise Refused(f"{why}dialog there: {lock} stayed held, and fresh, for {TRUST_WAIT:g} s")
            time.sleep(0.05)
    except OSError as error:
        raise Refusal(why, "dialog there: its lock ", *parts(error)) from None
    try:
        target = Path(os.path.realpath(path))
        try:
            config, text = environment.claude_json(target, config=True)
        except environment.ClaudeFileError as error:
            raise Refused(f"{why}dialog there: it {error.why}") from None
        projects = config.get("projects", {}) if isinstance(config, dict) else None
        if not isinstance(projects, dict):
            raise Refused(f"{why}dialog there: it holds no object of projects")
        if any(
            isinstance(projects.get(key), dict) and projects[key].get("hasTrustDialogAccepted") is True
            for key in keys
        ):
            return
        for key in keys:
            held = projects.get(key)
            projects[key] = {**(held if isinstance(held, dict) else {}), "hasTrustDialogAccepted": True}
        try:
            written = environment.claude_dumps({**config, "projects": projects})
        except RecursionError:  # Python's json writes less deeply than it reads, on 3.12 and 3.14
            raise Refused(
                f"{why}dialog there: it is nested deeper than steward's JSON writer writes"
            ) from None
        staging = target.with_name(f"{target.name}.steward-{os.getpid()}.tmp")
        try:
            data = (written + ("\n" if text.endswith(b"\n") else "")).encode()
            mode = target.stat().st_mode & 0o7777
            descriptor = os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
            with os.fdopen(descriptor, "wb") as file:
                os.fchmod(file.fileno(), mode)
                file.write(data)
                file.flush()
                os.fsync(file.fileno())
            os.replace(staging, target)
        except OSError as error:
            with contextlib.suppress(OSError):
                os.unlink(staging)
            raise Refusal(why, "dialog there: writing it failed: ", *parts(error)) from None
    finally:
        with contextlib.suppress(OSError):
            os.rmdir(lock)


def _subject(prefix: str, body: str) -> str:
    """The subject of a lane's message, which Orca shows and an `inbox.message` records, should no lane here
    own the message's dispatch: the body's first line, which `scrub.check` passed, `cut`."""
    line = body.strip().splitlines()[0] if body.strip() else ""
    return f"{prefix}: {cut(line)}" if line else prefix


def cut(line: str) -> str:
    """A line as a subject Orca shows: cut to SUBJECT characters and before a token shape the line lacks
    (`log.trimmed`, #276)."""
    return log.trimmed(line[:SUBJECT], False, True)


class OrcaBackend(DispatchBackend):
    name = "orca"

    def __init__(self, root: Path, environ: Mapping[str, str]):
        self.root, self.environ = root, environ
        # Run → the dispatches on record before its worker list was read, and that list, read once per backend
        self._workers: dict[str, tuple[set, list[orca.Worker]]] = {}

    def _lane(self, lane: str, *, dispatched: bool = True) -> Lane:
        """The lane; with `dispatched`, once its lane.dispatched is written. The worker may run its first
        lane command before `worker-start` returned to the coordinator, so that waits a while for it."""
        deadline = time.monotonic() + DISPATCH_WAIT
        while True:
            found = lanes.read(self.root, lane)
            if found is None:
                raise Refused(f"no lane {lane} in {self.root}")
            if not dispatched or found.dispatch:
                return found
            if found.status in lanes.TERMINAL or time.monotonic() > deadline:
                raise Refused(f"lane {lane} was never dispatched to an Orca worker")
            time.sleep(0.2)

    def _orca(self, call, *args, **kwargs):
        try:
            return call(self.environ, *args, **kwargs)
        except orca.OrcaError as error:
            raise Refusal("Orca: ", *said(error)) from None

    # The worktree.

    def prepare(self, lane: str, source: Path, target: Target) -> Path:
        """The plain backend's worktree, in its repo's Orca project: a repo added to project.toml since Orca
        last saw it is registered, and shows the worktree. A Codex lane's home (`codex_home`) is made once the
        tree is, on its record as its agent's own directory (`tmp`), which every removal of the tree deletes
        (`laneremove.remove`), its login a link to the owner's (`link_login`)."""
        self._orca(orca.ensure_repo, self.root, source)
        worktree = new_tree(self.root, lane)
        resolved = os.path.realpath(worktree)  # first, as plain's
        lanes.update_record(self.root, lane, worktree=str(worktree), resolved=resolved)
        add_worktree(source, worktree, target)
        lanes.update_record(self.root, lane, identity=_identity(Path(resolved)))  # for `restored`
        if lanes.owned(self.root, lane)["agent"] == "codex":
            home = codex_home(self.root, lane)
            lanes.update_record(self.root, lane, tmp=[str(home)])  # first, so a removal deletes it
            link_login(self.environ, home)
        return worktree

    def remove(self, lane: str, source: Path, launch: dict) -> list[tuple[str, ...]]:
        """While Orca may still remove the worktree, steward deletes none of it, though a `worktree rm` that
        failed may have taken part of it, its git link too, so a `lane retire` asks Orca again rather than
        leave it registered there. Orca lists the trees git lists (orca-ide 1.4.223 reads `git worktree
        list`), one whose directory is gone too, until git prunes it, and drops its own record of one only in
        its `worktree rm`: so Orca removes every tree git still lists, whatever is left of its directory, and
        git one Orca never discovered. Orca's `worktree rm` deleted the branch checked out there once it could
        tell it was merged (before 1.4.305, which keeps it unless asked), so the worktree leaves its branch
        first, through the git directory its launch record names (`lane_git`), never the one its `.git`
        names, which a lane may redirect; one git cannot detach stays, as a dirty one does: steward never
        deletes a lane's branch. A tree with no git directory
        (none on record, as `git worktree add` never finished, one whose removal could not delete a file, as
        steward takes its git directory all the same, or one the owner removed with `git worktree remove`) is
        one git no longer lists, so no Orca list shows it once Orca rescans, and steward's deletion alone
        removes what is left.
        Orca still keeps its record of a tree it had found, which no list shows and only `worktree rm` by
        Orca's worktree id would purge; steward leaves it. Steward's deletion alone also removes what a
        removal could not delete of a git directory, its HEAD or `gitdir` gone, which steward counts as no
        worktree's (`counts_as_worktrees`): without HEAD git cannot read it, so there is no branch to detach,
        and without `gitdir` git neither lists it nor keeps it. Orca's `worktree rm` answers once its removal
        is done (`orca.remove_worktree`), so steward's deletion never runs while Orca's git still could find
        no such tree, as once steward's took it, and prune every tree of the repo whose directory is gone
        (#118). Orca answers a removal git refused (a `.git` the lane redirected, a file it cannot delete) as
        an error once it ended it, and a retry of it alike, and one of a tree whose `.git` is gone as done,
        what is in it left: so steward then deletes what is left, and names whatever neither deletion took,
        as when a lane's read-only build stopped them (#275), at the tree's path, where `restored` puts back a
        tree Orca moved aside to delete, after every deletion that found nothing there, whether or not Orca
        is asked: an earlier removal Orca went on with after steward stopped waiting may have moved it, and
        taken its git directory, before or while steward deletes."""
        worktree, gitdir = Path(launch["worktree"]), Path(launch["gitdir"]) if launch.get("gitdir") else None
        tree = resolved(launch)[0]
        identity, seen = launch.get("identity"), _identity(tree)  # before Orca may move the tree aside
        # Another record naming the identity the tree has now is of a tree gone before, whose freed inode
        # this one took, so it owns none of what Orca moves aside; one recorded later still may (#702).
        gone = {
            other
            for other, record in lanes.records(self.root).items()
            if seen and record.get("identity") == seen
        }
        # A start before #574 recorded none: its first retire records it, before Orca may move the tree aside
        if identity is None and (identity := seen):
            lanes.update_record(self.root, lane, identity=identity)
        if counts_as_worktrees(gitdir):
            # A tree whose directory is gone has no index to check out, and one with no index may hold the
            # `index.lock` of a git killed in its checkout (#608): its HEAD alone leaves the branch. The
            # checkout reads HEAD's trees with no transport, which a git of steward's fetched from origin at
            # its URL before every path here, so a partial clone lacks none (#144): a retire's `lanework.work`
            # (`changes.changed`), a refused start's own checkout (`add_worktree`), whose failed fetch this
            # checkout then fails on too, naming the tree for a retire, and, once a removal took the git link,
            # one of those two before that removal.
            detach = (
                ("checkout", "--quiet", "--detach")
                if worktree.is_dir() and os.path.lexists(gitdir / "index")
                else ("update-ref", "--no-deref", "HEAD", "HEAD")
            )
            try:
                lane_git(source, launch, *detach)
            except Refused as error:
                return [left(worktree, gitdir, "git could not detach it from its branch: ", *parts(error))]
            try:
                orca.remove_worktree(self.environ, worktree)
            except orca.OrcaError as error:
                # Whole, as Orca keeps it, or without the git link it took; not one whose removal Orca ended
                if error.code != orca.NOT_FOUND and not (error.said or "").startswith(orca.REFUSED):
                    failed = Marked(("Orca's `worktree rm` failed (", *said(error))).then(")")
                    return [left(worktree, gitdir, *failed, remedy=_retried(error))]
        # An Orca removal a retire stopped waiting for may still run. It moves the lane's tree at most twice:
        # aside, only while the tree is at its path with its `.git`, then, when its look after that move
        # fails (as once steward's deletion took that `.git` in the tree it moved), back to the path, or
        # beside it as `-orca-restored-`. So a retire ends only after one round found nothing at the path,
        # then nothing Orca moved aside, then nothing at the path again (#574). A leftover of its git
        # directory alone, the tree not at its path, ends such a round too.
        launches = {other: record for other, record in lanes.records(self.root).items() if other not in gone}
        launches[lane] = {**launch, "identity": identity}  # with this one's
        while True:
            leftover = remove_worktree(launch)  # what Orca left
            if leftover and os.path.lexists(tree):
                return leftover
            if moved := restored(tree, lane, launches):
                return [left(worktree, gitdir, *moved)]
            if not os.path.lexists(tree):
                # Its tree is gone, so its record names no tree a later one may take the inode of (#702)
                lanes.update_record(self.root, lane, identity=None)
                return leftover

    # The coordinator's side.

    def start(self, lane: str) -> None:
        """Dispatch the lane's task to its agent, which steward starts first in a terminal of its own at the
        worktree, on the lane's recorded launch (`_launch`), so it runs on its role's MCP servers alone
        (DESIGN §7 item 4)."""
        record = lanes.owned(self.root, lane)
        brief = blobs.get(self.root, record["brief"]).decode()
        title = f"{lane} {record['kind']} {record['repo']}"
        self._orca(orca.await_worktree, Path(record["worktree"]))  # before the task, so a refusal leaves none
        orca.label_worktree(self.environ, record)
        tasks: dict[str, bool] = {}  # each task the start made and no worker took, and whether Orca failed it
        run: str | None = None  # the coordinator's Run
        bound: bool | None = False  # whether this start bound that Run; None: Orca may have (`Unbound`)
        unread = False  # whether Orca may hold a task this start made that its answer did not name
        unnamed: str | None = None  # a dispatch Orca reported, whose worker may run, no refusal names yet
        try:
            try:
                for retry in (False, True):
                    terminal = self._launch(lane, record)
                    # The Run and the task only once the agent sits at its prompt, so a start refused before
                    # makes neither: no command of Orca's unbinds a Run (#580). The task's Run is recorded
                    # first: the inbox pulls a Run only once a live lane records it (`lanes.orca_runs`), and
                    # the worker may report before `worker-start` returns.
                    try:
                        run, made = orca.ensure_run(self.environ, self.root, f"steward {self.root.name}")
                        bound = bound or made
                        try:
                            task, run = orca.create_task(self.environ, brief, title)
                        except orca.Unanswered:  # Orca may have made it all the same
                            unread = True
                            raise
                        tasks[task] = False
                        lanes.update_record(self.root, lane, run=run)
                        record = lanes.owned(self.root, lane)
                    except (orca.OrcaError, *log.ERRORS) as error:
                        if isinstance(error, orca.Unbound):  # Orca may have bound a Run all the same
                            bound = bound or None
                        # What the start refuses with closes the agent's terminal first, as `_launch`'s does
                        orcas = isinstance(error, orca.OrcaError)
                        failed = Marked(("Orca: ", *said(error))) if orcas else parts(error)
                        raise self._withdraw(lane, terminal, failed) from None
                    try:
                        worker = orca.start_worker(self.environ, task, Path(record["worktree"]), terminal)
                        del tasks[task]  # the worker's
                        unnamed = worker.dispatch
                        # Recorded before any other step, a cleanup's Orca call too: so no error and no
                        # interrupt past `worker-start` leaves a worker no record names (#582).
                        data = {
                            "task": worker.task,
                            "dispatch": worker.dispatch,
                            "run": worker.run,
                            "terminal": worker.terminal or terminal,
                        }
                        lanes.update_record(self.root, lane, **data)  # first: what the coordinator acts on
                        break
                    except orca.OrcaError as error:
                        dispatch = error.dispatch if isinstance(error, orca.StartFailed) else None
                        running = self._fence(lane, record, error, dispatch)
                        failed = Marked(("Orca: ", *said(error)))
                        if running is None:
                            lanes.update_record(self.root, lane, launched=False)
                            # An agent that load kept from becoming ready in time starts on a second try
                            # (#461), a fresh one, as nothing of the first runs now: steward's own terminal is
                            # closed too.
                            ready = isinstance(error, orca.StartFailed) and error.stage == orca.READINESS
                            if not retry and ready:
                                time.sleep(RESTART_WAIT)
                                continue
                            raise Refusal(*failed) from None
                        # Under the lock: `lane retire` stops that dispatch, or refuses while none names one.
                        if dispatch:
                            unnamed = dispatch
                            lanes.update_record(
                                self.root, lane, dispatch=dispatch, terminal=error.terminal or terminal
                            )
                            unnamed = None  # `running` names it
                        raise Refusal(*failed.then(", and ", *running)) from None
            finally:  # every exit, an interrupt or steward's own error too: no task is left ready (#582)
                for task in tasks:
                    tasks[task] = self._failed(task)
        except log.ERRORS as error:  # what the start's refusal catches, Orca's or not
            if not (tasks or bound is not False or unread or unnamed):
                raise
            left = _left(tasks, unread, run, bound, unnamed)
            raise Refusal(*Marked(parts(error)).then(*left)) from None
        lanes.append(self.root, lane, "lane.dispatched", data, self.environ, by="root")

    def _launch(self, lane: str, record: dict) -> str:
        """Start the lane's agent in a terminal of steward's own at its worktree, `steward launch` running
        its recorded argv there, and return that terminal once the agent sits at its prompt: Orca types the
        worker's preamble and task into the agent as it finds it, and a dialog takes typed input as its
        answer, or makes Orca refuse to type (B3, #387; C1, #512). Claude's SessionStart hook marks its
        prompt (`READY`), and steward records the folder trusted in Claude's config first (`trust`), as Orca
        does for every agent it launches; Codex has no hook that runs there, and Orca names the terminal's
        agent codex only at its prompt (`orca.terminal_agent`). Refused, its terminal closed, when the
        terminal ends first or the prompt does not come in PROMPT_WAIT; one that steward could not close
        stays on record, for `lane retire` to close."""
        worktree, ready = Path(record["worktree"]), worktrees_dir(self.root) / READY.format(lane=lane)
        claude, name = record["agent"] == "claude", record["agent"].capitalize()
        if claude:
            trust(self.environ, worktree)
            ready.unlink(missing_ok=True)  # an earlier launch's, as on a second try
        launch = [str(STEWARD), "--project", str(self.root), "launch"]
        command = shlex.join(["exec", *launch, "--role", record["kind"]])
        lanes.update_record(self.root, lane, launched=True)  # first: an agent may run there from now on
        terminal = self._orca(orca.create_terminal, worktree, lane, command)
        lanes.update_record(self.root, lane, terminal=terminal, opened=True)
        deadline = time.monotonic() + PROMPT_WAIT
        while not (claude and ready.exists()):
            try:
                agent = orca.terminal_agent(self.environ, terminal)
            except orca.OrcaError as error:
                failed: tuple[str, ...] = Marked(("Orca: ", *said(error)))
                break
            if agent is None:
                failed = (
                    f"its terminal ended before {name} reached its prompt; `steward launch` or {name} said "
                    "why there",
                )
                break
            if agent == "codex" and not claude:
                return terminal
            if time.monotonic() > deadline:
                failed = (
                    (
                        f"Claude's SessionStart hook did not mark its prompt reached within {PROMPT_WAIT:g} "
                        "s: it may wait at a dialog, which steward never answers, or a setting "
                        "(`disableAllHooks`, `allowManagedHooksOnly`) may keep the hook from running",
                    )
                    if claude
                    else (
                        f"Orca did not name the terminal's agent codex at its prompt within {PROMPT_WAIT:g} "
                        "s: it may wait at a dialog, such as its sign-in, which steward never answers",
                    )
                )
                break
            time.sleep(0.5)
        else:
            ready.unlink()
            return terminal
        ready.unlink(missing_ok=True)
        raise self._withdraw(lane, terminal, failed)

    def _failed(self, task: str) -> bool:
        """Whether Orca marked the start's `task` failed, so no worker takes it."""
        try:
            orca.fail_task(self.environ, task)
        except orca.OrcaError:
            return False
        return True

    def _withdraw(self, lane: str, terminal: str, failed: tuple[str, ...]) -> Refusal:
        """The start's refusal `failed`, once it closed the terminal its agent runs in (`_launch`), before any
        dispatch: one that steward could not close stays on record, for `lane retire` to close."""
        try:
            orca.close_terminal(self.environ, terminal)
            closed = orca.terminal_worktree(self.environ, terminal) is None
        except orca.OrcaError:
            closed = False
        if closed:  # nothing runs there now: the start's refusal removes the worktree
            lanes.update_record(self.root, lane, launched=False, terminal=None, opened=None)
            return Refusal(*failed)
        kept = Marked(("; and steward could not close its terminal, which `steward lane retire` closes",))
        return Refusal(*Marked(failed).then(*kept).marked("The terminal", Written(terminal)))

    def _fence(
        self, lane: str, record: dict, error: orca.OrcaError, dispatch: str | None
    ) -> tuple[str, ...] | None:
        """After a failed `worker-start`: stop the dispatch it left and close the agent's terminal, steward's
        own, which no release closes (`stop`). None when nothing can still write to the worktree, else why not
        and the remedy, as a refusal's parts. A dispatch Orca answers `dispatch_not_found` (it restarted, or
        forgot it) leaves no worker to release, but its agent's terminal may still run, which goes as on a
        retire (`_shut`, #305), as does one whose release Orca refuses as `dispatch_inactive` (`_release`).
        A start Orca answered STARTING may have its brief typed once its agent is ready, which only the stop
        rules out (`orca.stop_worker`): unless it answers that it stopped one still waiting for its agent,
        the worker may run, and steward leaves it to a retire, as it would run the task twice (#574)."""
        stays = ", so the worktree stays: stop the worker first"
        if dispatch is None:
            unknown = isinstance(error, orca.Unanswered)
            return ("no dispatch names a worker it may have started", stays) if unknown else None
        try:
            try:
                stopped = orca.stop_worker(self.environ, dispatch)
            except orca.OrcaError as failure:
                if failure.code != orca.NO_DISPATCH:
                    raise
                answer = said(failure)
            else:
                starting = isinstance(error, orca.StartFailed) and error.state == orca.STARTING
                if starting and stopped != "stopped":
                    typed = Marked(("Orca may have typed the task in once its agent was ready", stays))
                    typed = typed.marked("Its stop said", Written(stopped))
                    return typed.marked("The dispatch", Written(dispatch))
                answer = _release(self.environ, dispatch)[1]
                return self._shut(lane, record, dispatch, record["terminal"], answer)
        except orca.OrcaError as failure:
            stopping = Marked(("stopping its dispatch failed (", *said(failure))).then(")", stays)
            return stopping.marked("The dispatch", Written(dispatch))
        # A StartFailed, the one failure that names a dispatch, names its terminal too.
        return self._shut(lane, record, dispatch, error.terminal, answer)

    def _dispatched(self, lane: str) -> dict:
        """The lane's launch record, once `start` added the dispatch it made."""
        record = lanes.owned(self.root, lane)
        if not record.get("dispatch"):
            raise Refused(f"lane {lane} was never dispatched to an Orca worker from this host")
        return record

    def deliverable(self, lane: str, kind: str) -> Lane:
        state = self._lane(lane, dispatched=False)  # the dispatch is the launch record's (`_dispatched`)
        if state.status in lanes.TERMINAL:
            raise Refused(f"lane {lane} is {state.status}; nothing reads a {kind.removeprefix('lane.')} now")
        self._dispatched(lane)
        return state

    # `send` and `reply` hold the lane's lock from the check through the Orca send to the event, so two
    # coordinators never both answer an ask, and a lane that sees the message first records it only if this
    # did not.

    def send(self, lane: str, text: str) -> str:
        scrub.check(text)
        with lanes.locked(self.root, lane):
            state = self.deliverable(lane, "lane.message")
            record = self._dispatched(lane)
            subject = _subject("steward lane send", text)
            try:
                message = orca.message(
                    self.environ, run=record["run"], dispatch=record["dispatch"], subject=subject, body=text
                )
            except orca.OrcaError as error:
                if error.code != orca.INACTIVE:  # Orca's own refusal of a settled dispatch (`message`)
                    raise Refusal("Orca: ", *said(error)) from None
                raise Refusal(
                    f"lane {lane} is {state.status} here, but its Orca worker has finished, so nothing reads "
                    f"a message now; retire it (`steward lane retire {lane}`) and start a new lane. Orca: ",
                    *said(error),
                ) from None
            data = {"text": text, "message": message}
            lanes.append(self.root, lane, "lane.message", data, self.environ, by="root")
        return message

    def reply(self, lane: str, ask: str, text: str) -> str:
        scrub.check(text)
        with lanes.locked(self.root, lane):
            state = self.deliverable(lane, "lane.reply")
            if state.reply_to(ask) is not None:
                raise Refused(f"ask {ask} of lane {lane} already has a reply")
            message = self._orca(orca.reply, run=self._dispatched(lane)["run"], ask_id=ask, body=text)
            data = {"ask": ask, "text": text, "message": message}
            lanes.append(self.root, lane, "lane.reply", data, self.environ, by="root")
        return message

    def inbox(
        self,
        run: str,
        interval: float,
        undelivered: Callable[[], bool],
        keep: Callable[[bool], None],
        spare: orca.Spare | None = None,
    ) -> Marked | None:
        """Pull the mailbox of `run`, the coordinator's Run, into the log; returns why it holds a message it
        read, or None when it logged every message it read. Orca gives a Run's mailbox only to its
        coordinator's terminal and refuses any other caller before it reads anything (`orca.check`); that
        refusal, like no answer, is OrcaError. Each wait takes the batch at its arrival, so the batch is read
        before Orca's nudge for it is due (#547), under a request id the pull puts on record first and forgets
        once it logged every message of the batch, a lane's as the lane's event and any other as an
        `inbox.message` (`_request`). A message it holds, a wait cut off (`orca.Ended`) and a pull that dies
        before it logged the batch leave the id on record, and the next pull asks Orca again under it, which
        answers the same batch, and logs what no event records yet, or, when Orca refuses it as asked with
        other arguments, logs it from the Run's history as its batch and takes anew (#639); a drain's pull,
        which never waits, asks a check on record that waits only for as long as a check that does not wait
        takes, plus REPLAY_WAIT, so it reaches Orca however slowly the CLI starts, and a check it cuts off
        stays on record, held. A
        message of a lane whose `lane.dispatched` is not written yet holds the batch, so it is never logged
        without its lane, and so does, in the watcher's pull, one of a lane whose lock is still held after its
        wait (`_record`); a drain's refuses, naming the lane, as any command does (`lanes.locked`). It calls
        `keep(True)` when a batch holds a message, before it logs any, and `keep(False)` only once Orca shows
        none and leaves no holder (`spare`): so the Run stays kept (`inbox.kept`) while a message it read may
        not be all logged, or more may wait behind it, until a pull finds the mailbox empty.

        Orca nudges the coordinator's terminal for a message no waiter waits for, so the inbox watcher's pull
        (`interval`, its tick) keeps a waiter there: it waits up to WAITS intervals for each message, with a
        holder (`orca.check`), and each batch it is handed starts a holder at once, which holds the Run as the
        batch is logged and into the next tick, which starts at once (`inbox._tick`, #634). Once the log holds
        an entry no delivery holds (`undelivered`), however it got there, the pull returns on the first batch
        that holds a message other than a heartbeat; until one comes, it waits on only until one interval
        after it started, when the watcher's next tick is due. An entry no Orca message brings (a plain lane's
        report) ends the long wait at the next interval, so it too is delivered within one."""
        due, deadline = False, time.monotonic() + interval
        wait = lanes.LOCK_WAIT if interval else None  # only the watcher's pull (`interval`) holds quietly
        while True:
            span = max(0.0, deadline - time.monotonic()) if due else interval * WAITS
            until = None if due or not interval else undelivered  # a drain's pull (no interval) never waits
            request, span, replay = self._request(run, span)
            every = interval
            if replay and span and not interval:  # a wait on record, maybe the watcher's long one
                begun = time.monotonic()
                orca.check(self.environ, run=run, peek=True)  # how long the CLI takes to start and answer
                until, every = (lambda: True), time.monotonic() - begun + REPLAY_WAIT
            try:
                messages = orca.check(
                    self.environ,
                    run=run,
                    wait=span,
                    until=until,
                    every=every,
                    spare=spare,
                    request=request,
                )
            except orca.Ended:  # its id stays on record, so the next pull asks for what it took
                return None if interval else Marked((f"the check on record did not answer in {every:.1f} s",))
            except orca.OrcaError as error:
                if not (replay and error.code == orca.MISMATCH):
                    raise
                # Refused as asked with other arguments (another CLI after an upgrade, #639): Orca refuses
                # before it reads anything, and its take marks a batch read in the transaction that keeps its
                # answer under the id (orca-ide 1.4.310's `finalizeMailboxDelivery`), so that batch is only in
                # the Run's history now. Log it as a batch, oldest first; the check is then forgotten, and the
                # pull takes anew under a new id. A heartbeat is left out: a `worker_done` marks its
                # dispatch's heartbeats read, so the history holds ones no pull took.
                messages = [m for m in reversed(orca.messages(self.environ, run)) if m.type != "heartbeat"]
            if messages:
                if spare:  # what wakes no wait as the batch is logged, nor as the next tick starts (#634)
                    spare.hold(self.environ, run, interval * WAITS)
                keep(True)
            for message in messages:
                if held := self._log(message, wait):
                    return held
            self._requested(run, None)
            if spare and messages:
                spare.logged = True
            if not messages:
                if replay:  # Orca took nothing under it (cut off, or timed out), so wait anew
                    continue
                if not (spare and spare.at):  # and no holder waits: what wakes one stays for the next pull
                    keep(False)
                return None
            due = due or (bool(interval) and undelivered())
            if due and any(message.type != "heartbeat" for message in messages):
                return None

    def _request(self, run: str, wait: float) -> tuple[str, float, bool]:
        """The request id and wait of the pull's next check of `run`, and whether it repeats one on record: a
        check a pull did not log all of, asked again as it was first asked, so Orca answers its batch again
        (`orca.check`); else a new one, on record before Orca sees it. Each Run keeps its own, as Orca answers
        one only to the terminal that asked it, and the coordinator moves terminals: a pull of one Run leaves
        another's for the pull of that one. The pull's lock keeps any other pull from them."""
        if request := self._requests().get(run):
            return request[0], request[1] / 1000, True
        request = [events.uuid4(), min(round(wait * 1000), REQUEST_WAIT.stop - 1)]
        self._requested(run, request)
        return request[0], request[1] / 1000, False

    def _requests(self) -> dict[str, list]:
        """The checks on record by Run (`_request`), each only in the form steward writes: a hand or a lane
        may write there, and a value reaches argv only once it fits (`events.stored`), so any other is none,
        and the next record clears it."""
        local, shape = events.local_dir(self.root), (str, REQUEST_WAIT)
        stored = events.stored(cache.monitors_dir(self.root) / REQUEST, {}, top=local) or {}
        return {
            run: request
            for run, request in stored.items()
            if events.fits(request, shape) and REQUEST_ID.fullmatch(request[0])
        }

    def _requested(self, run: str, request: list | None) -> None:
        """Put the pull's check of `run` on record (`_request`), or, with None, forget it."""
        local = events.local_dir(self.root)
        requests = {other: each for other, each in self._requests().items() if other != run}
        try:
            text = json.dumps(requests | ({run: request} if request else {}))
            events.replace(cache.monitors_dir(self.root) / REQUEST, text, top=local)
        except OSError as error:
            if error.errno is None:  # a planted or linked file's refusal, steward's own (`events.replace`)
                raise
            cause = "steward cannot record its Orca inbox pull, so it pulls nothing"
            raise Refusal(*locks.refused(cause, local, error)) from None

    def _log(self, message: orca.Message, wait: float | None) -> Marked | None:
        """Log one mailbox message unless an event already records it; else why it is held, in the one form
        (`Marked`): the dispatch id a worker sends with it (`--dispatch-id`) behind its marker. `wait` is how
        long it waits for its lane's lock (`_record`)."""
        lane = self._lane_of(message)
        kind = INBOX_KINDS.get(message.type)
        dispatch = message.payload.get("dispatchId")
        if lane is None and isinstance(dispatch, str):
            if self._dispatching():
                waits = Marked(("a message waits for a lane's start to record its dispatch",))
                return waits.marked("The dispatch", Written(dispatch))
            lane = self._lane_of(message)  # a start that ended since the lookup recorded its dispatch first
        if lane and kind:
            data = self._data(kind, message)
            record = functools.partial(self._record, lane, kind, by=lanes.actor(lane), wait=wait)
            if not _written(record, data):
                return Marked((f"lane {lane} is locked",))
            return None
        self._note(message, lane)
        return None

    def _note(self, message: orca.Message, lane: str | None) -> None:
        """Log `message` as an `inbox.message` unless one already records it, or it is the wake of a
        watcher's line, whose `inbox.line` the log holds (`inbox.wake`), so that line is delivered once."""
        subject = f"orca:{message.id}"
        line = message.payload.get("line")
        connection = cache.refresh(self.root)
        try:
            logged = bool(cache.query(connection, subject=subject, fenced=True))  # logged at all
            entry = "SELECT 1 FROM events WHERE id = ? AND kind = 'inbox.line'"
            woke = isinstance(line, str) and bool(connection.execute(entry, (line,)).fetchone())
        finally:
            connection.close()
        if not (logged or woke):  # the caller holds the inbox lock, so no other pull logs it meanwhile
            data = {"message": message.id, "type": message.type, "lane": lane}
            data |= {"subject": message.subject, "body": message.body}
            by = lanes.actor(lane)
            _written(
                lambda data: events.append(
                    self.root,
                    "inbox.message",
                    actor=by,
                    subject=subject,
                    data=_scrubbed(data),
                    environ=self.environ,
                ),
                data,
            )

    def _dispatching(self) -> bool:
        """Whether an Orca lane this host started may be in `worker-start` still: its Run is on record
        (`start` records it just before), its dispatch is not, and its lane's lock is held, as `lane start`
        holds it until it records the dispatch, and its end releases it, however it ends. No worker of a
        start still in its checkout can have sent anything, so that start holds no message."""
        return any(
            record.get("backend") == "orca"
            and record.get("run")
            and not record.get("dispatch")
            and lanes.held(self.root, lane)
            for lane, record in lanes.records(self.root).items()
        )

    def _lane_of(self, message: orca.Message) -> str | None:
        dispatch = message.payload.get("dispatchId")
        if not isinstance(dispatch, str):
            return None
        lane = lanes.resolve(self.root, dispatch)
        return lane if lane != dispatch else None

    @staticmethod
    def _data(kind: str, message: orca.Message) -> dict:
        payload = message.payload
        if kind == "lane.done":
            return {"outcome": payload.get("outcome"), "body": message.body, "message": message.id}
        if kind == "lane.ask":
            question = payload.get("question") if isinstance(payload.get("question"), str) else message.body
            options = payload.get("options") if isinstance(payload.get("options"), list) else []
            options = [option for option in options if isinstance(option, str)]
            return {"question": question, "options": options, "message": message.id}
        if kind == "lane.heartbeat":
            phase = payload.get("phase")
            return {"phase": phase if isinstance(phase, str) else None, "message": message.id}
        return {"body": message.body, "message": message.id}

    def _record(self, lane: str, kind: str, data: dict, by: str, *, wait: float | None = None) -> bool:
        """Write the message's event unless one of the lane's events already records it. Under the lane's
        lock, which a lane holds from its Orca send to its own event, so the two are never both written.
        The inbox watcher says how long it waits (`wait`, `lanes.locked`) and gets False once that runs out:
        it then holds the message for its next pull rather than refuse."""
        with lanes.locked(self.root, lane, wait=wait) as free:
            if not free:
                return False
            state = lanes.read(self.root, lane)
            if state is None or data["message"] in state.seen:
                return True
            lanes.append(self.root, lane, kind, _scrubbed(data), self.environ, by=by)
        return True

    def alive(self, lane: str) -> bool:
        """Whether the lane's worker still owns its task. The worker list is read once per Run, and again for
        a dispatch that was not on record yet when it was read: Orca lists a dispatch while `worker-start`
        runs, before it is `dispatched` and before the start records it (#27)."""
        record = self._dispatched(lane)
        run = record.get("run")
        recorded, workers = self._workers.get(run, (set(), []))
        if record["dispatch"] not in recorded:
            recorded = {launch.get("dispatch") for launch in lanes.records(self.root).values()}
            self._workers[run] = recorded, (workers := self._orca(orca.workers, run))
        return any(
            worker.dispatch == record["dispatch"] and worker.status == "dispatched" for worker in workers
        )

    def prompt(self, lane: str) -> tuple[int | float | None, str] | bool | None:
        terminal = lanes.owned(self.root, lane).get("terminal")
        return self._orca(orca.terminal_prompt, terminal) if terminal else None

    def unsent(self, lane: str) -> Written | None:
        """The brief Orca left unsubmitted in the lane's agent's prompt (`orca.unsent_brief`)."""
        terminal = lanes.owned(self.root, lane).get("terminal")
        return self._orca(orca.unsent_brief, terminal) if terminal else None

    def submit(self, lane: str) -> None:
        """Press Enter in the lane's terminal, submitting the brief its agent's prompt holds (`unsent`)."""
        self._orca(orca.press_enter, lanes.owned(self.root, lane)["terminal"])

    def stop(self, lane: str, agent_stopped: bool) -> tuple[str, ...] | None:
        """Stop the worker, then close its terminal, so its agent cannot write to the worktree any more. It
        goes on only once Orca shows the agent gone: the release closed its terminal, or the terminal on
        record is gone or closed here. An Orca call that fails (`worker-stop`, `worker-release`, `terminal
        show`), a terminal still running that steward cannot close, or none on record is why the agent may
        still write: the retire keeps the tree, and the retire or resume that asked records the lane stopped
        (#115), unless the owner stopped the agent (`agent_stopped`), as on plain (#231). A `worker-stop` that
        never ran (`orca.Uncalled`) refuses, as nothing stopped; once it ran, any later failure is recorded,
        `Uncalled` too. One that Orca answers `dispatch_not_found` (Orca restarted, or forgot it) leaves no
        worker to release, but its agent's terminal may still run (#298), as does a release Orca refuses as
        `dispatch_inactive` (`_release`, #544), and a stop it refuses so: orca-ide 1.4.305 stops a worker
        once, and refuses a second stop of one it could not confirm stopped (`stop_unknown`), as every retire
        after one that kept the tree sends (#574)."""
        record = lanes.owned(self.root, lane)
        dispatch, terminal = record.get("dispatch"), record.get("terminal")
        if not dispatch:  # a start refused before its dispatch may leave the terminal it opened (`_launch`)
            if not (terminal and record.get("opened")):
                return None
            kept = self._shut(lane, record, None, terminal, Marked(("no worker was dispatched to it",)))
            return None if agent_stopped else kept
        kept: tuple[str, ...] | None = None
        try:
            try:
                orca.stop_worker(self.environ, dispatch)
            except orca.Uncalled as error:  # no Orca call ran, so nothing stopped: the lane stays as it is
                raise Refusal("Orca: ", *parts(error)) from None
            except orca.OrcaError as error:
                if error.code not in (orca.NO_DISPATCH, orca.INACTIVE):
                    raise
                answer = said(error)  # no worker to release: only its agent's terminal may still run
            else:
                # A settled worker's agent still idles in its terminal, which only the release closes, one
                # Orca started (a Codex lane's, before #514). Orca keeps one it does not close (retained,
                # pending) as such even once it is gone, so the retire closes that terminal itself while it
                # still runs (`_close`). Orca never closes a terminal steward opened (`opened`), released or
                # not (B3, #387).
                released, answer = _release(self.environ, dispatch)
                if released in RELEASED and not record.get("opened"):
                    return None
            kept = self._shut(lane, record, dispatch, terminal, answer)
        except orca.OrcaError as error:
            kept = _unstopped(lane, error)
        return None if agent_stopped else kept

    def _shut(
        self, lane: str, record: dict, dispatch: str | None, terminal: str | None, answer: tuple[str, ...]
    ) -> tuple[str, ...] | None:
        """After a stop that left the worker's agent terminal to steward (`answer`: what Orca answered the
        release that kept it, the release of a dispatch it took as inactive, or the stop of a dispatch it
        forgot, `Marked`): None once Orca shows `terminal` gone, closed here while it runs at the lane's
        worktree (`_close`), else why it may still run, as a refusal's parts with the remedy, and only then,
        behind their markers, Orca's words and the dispatch it named (#322)."""
        if terminal is None:  # an older failed start's, or one Orca's answer did not name: none to show
            refusal = Marked((f"Orca did not close the terminal of lane {lane}'s worker (", *answer)).then(
                "), and no terminal of it is on record here; close it yourself, then retire or resume "
                f"{lane} again with `--agent-stopped`"
            )
            return refusal.marked("The dispatch", Written(dispatch or ""))
        try:
            at = orca.terminal_worktree(self.environ, terminal)
        except orca.OrcaError as error:
            return _unstopped(lane, error)
        return None if at is None else self._close(lane, record, terminal, answer, at)

    def _close(
        self, lane: str, record: dict, terminal: str, answer: tuple[str, ...], at: str
    ) -> tuple[str, ...] | None:
        """Close the worker's terminal that Orca kept and that still runs `at` a worktree (#241), as its owner
        would: only the one on the lane's launch record, and only while Orca shows it at the lane's recorded
        worktree, so a retire never closes another terminal. None once it is gone, else why it stays, as a
        refusal's parts, Orca's words, the terminal and where it runs behind their markers; `answer` is what
        Orca answered the release (one it kept, or one of a dispatch it took as inactive), or the stop of a
        dispatch it forgot (`Marked`)."""
        kept = Marked((f"Orca did not close the terminal of lane {lane}'s worker (", *answer)).then(")")
        kept = kept.marked("The terminal", Written(terminal))
        remedy = f"; close it, then retire or resume {lane} again, with `--agent-stopped` once it is stopped"
        recorded = (record.get("worktree"), record.get("resolved"))  # by identity: Orca may name it otherwise
        if not at or not any(path and events.same(at, path) for path in recorded):
            where = "elsewhere than at the lane's worktree" if at else "at no worktree"
            refusal = kept.then(f", and it runs {where}, so steward leaves it", remedy)
            return refusal.marked("It runs at", *((Written(at),) if at else ()))
        try:
            orca.close_terminal(self.environ, terminal)
            if orca.terminal_worktree(self.environ, terminal) is None:
                return None
            why = Marked(("it still runs after `terminal close`",))
        except orca.OrcaError as error:
            why = said(error)
        return kept.then(", and closing it failed (", *why).then(")", remedy)

    # The lane's side, run in the worker's terminal: messages go out as that terminal (`--from`).

    def report(self, lane: str, kind: str, data: dict) -> str:
        state = self._lane(lane)
        if state.status in lanes.TERMINAL:
            raise Refused(f"lane {lane} is already {state.status}")
        scrub.check("\n".join(value for value in data.values() if isinstance(value, str)))  # as written
        ids = {"task": state.task, "dispatch": state.dispatch, "sender": state.terminal}
        if kind == "lane.done":
            body, outcome = data["body"], data["outcome"]
            send = {"subject": _subject(f"lane {outcome}", body), "body": body, "outcome": outcome}
        elif kind == "lane.heartbeat":
            send = {"subject": "alive", "body": "", "phase": data["phase"]}
        else:
            send = {"subject": _subject("Blocked", data["body"]), "body": data["body"]}
        with lanes.locked(self.root, lane):  # the coordinator's inbox waits, then sees the event
            # orca-ide 1.4.256 starts a new worker for the first unread `status`, `dispatch` or `handoff`
            # message, which a reply always is, once the `worker_done` lands (#477). Held, as `send` and
            # `reply` hold it, from this peek to the `worker_done`, after which Orca refuses them
            # (`dispatch_inactive`): nothing lands unread in between.
            unread = kind == "lane.done" and self._orca(orca.check, terminal=state.terminal, peek=True)
            if unread:
                raise Refused(
                    f"lane {lane} has {len(unread)} unread message(s), for which Orca would start a new "
                    "worker once this lane reports; read them with `steward lane check` and act on them first"
                )
            message = self._orca(orca.send, ORCA_TYPES[kind], **send, **ids)
            data = {**data, "message": message}
            lanes.append(self.root, lane, kind, data, self.environ, by=lanes.actor(lane))
        return message

    def ask(self, lane: str, question: str, options: list[str]) -> str:
        state = self._lane(lane)
        if state.status in lanes.TERMINAL:
            raise Refused(f"lane {lane} is already {state.status}")
        scrub.check("\n".join([question, *options]))
        with lanes.locked(self.root, lane):
            asked = self._orca(orca.ask, question, options, state.terminal, orca.ASK_TIMEOUT_MS)
            data = {"question": question, "options": options, "message": asked.id}
            lanes.append(self.root, lane, "lane.ask", data, self.environ, by=lanes.actor(lane))
        return asked.id

    def answer(self, lane: str, ask: str, wait: float) -> dict | None:
        state = self._lane(lane)
        return self._replied(lane, self._orca(orca.resume, ask, state.terminal, max(1, int(wait * 1000))))

    def _replied(self, lane: str, asked: orca.Asked) -> dict | None:
        """The lane's reply to its ask once Orca names the ask's answer, None until then. Recorded unless
        `lane reply` did (it holds the lock until its event is written): a reply sent with `orca-ide`
        directly still settles the ask in the log. Orca's notice on the ask (`orca.resume`) is no reply."""
        if asked.answer is None or asked.answer_id is None:
            return None
        data = _scrubbed({"ask": asked.id, "text": asked.answer, "message": asked.answer_id})  # as recorded
        self._record(lane, "lane.reply", data, lanes.actor(lane))
        return {"id": asked.answer_id, "kind": "lane.reply", "data": data, "text": data["text"]}

    def check(self, lane: str) -> list[dict]:
        """The lane's unread replies and messages, as the plain backend reads them from the log, once its
        Orca mailbox is in the log: each message a peek shows is written as its event unless the coordinator's
        command did (one sent with `orca-ide` directly is not), and only then taken, as Orca marks what a
        check returns read (`orca.check`); one that arrived after the peek is written as the take returns it.
        So a lock that refuses leaves the mailbox unread in Orca, and a kill before the lane prints leaves
        the log's events unread; a reply already printed (by `lane ask`) is read there, not shown again."""
        state = self._lane(lane)
        peeked = self._orca(orca.check, terminal=state.terminal, peek=True)
        self._recorded(state, peeked, taken=False)
        if peeked:
            shown = {message.id for message in peeked}
            taken = self._orca(orca.check, terminal=state.terminal)
            self._recorded(state, [message for message in taken if message.id not in shown], taken=True)
        return plain.PlainBackend(self.root, self.environ).check(lane)

    def _recorded(self, state: Lane, messages: list[orca.Message], *, taken: bool) -> None:
        """Write each message as the lane's event, and each open ask's reply as Orca names it, so an answer
        is the lane's reply however it reaches the lane: a message threaded on one of the lane's asks is
        either the reply, which Orca's `ask --resume` names, or Orca's notice, threaded on it in the reply's
        shape, which orca-ide 1.4.305 sends that no one will answer (a coordinator with no running agent took
        it, as steward's inbox watcher takes it; it was withdrawn; no one coordinates the Run) and answers in
        the reply's place while it is unread, marking it read (`orca.resume`, #574). Steward's coordinator
        reads asks from the log and answers them there, so the notice is false here: it is written as no
        event, on every path, `lane ask`'s too (`answer`), and the ask stays open for the reply. Every open
        ask is resumed before its messages are `taken`, so one whose reply was taken unrecorded is settled
        now; a failure that leaves the answer unknown refuses before anything is written or taken, but for
        messages already `taken`, whose reply the next check's resume settles. An ask Orca no longer
        resumes, closed or no longer the asker's (INACTIVE, FENCED), has no answer it names."""
        asks = [ask for ask in state.asks if state.reply_to(ask) is None]
        for ask in {message.thread for message in messages}.intersection(asks) if taken else asks:
            try:
                self._replied(state.id, orca.resume(self.environ, ask, state.terminal, 1))
            except orca.OrcaError as error:
                if not (taken or error.code in (orca.INACTIVE, orca.FENCED)):
                    raise Refusal("Orca: ", *said(error)) from None
        for message in messages:
            if message.thread not in state.asks:  # unless the coordinator's command wrote it
                data = {"text": message.body, "message": message.id}
                self._record(state.id, "lane.message", data, lanes.actor(state.id))

    def mark_read(self, lane: str, ids: list[str], via: str) -> None:
        lanes.mark_read(self.root, self._lane(lane), ids, via, self.environ)


def _written(write: Callable[[dict], bool | dict], data: dict) -> bool | dict:
    """What `write` returns for a read message's data, or, when the log refuses it whole (a long field's blob
    store, which a lane may plant, or a value no JSON holds), for the data cut to fit a line: so one message
    never stops the pull, nor holds back the messages behind it, while the coordinator still reads it (#293).
    Its text, the one field a reader shows whole, keeps its start and its end, and after them each field over
    FIELD bytes or that no JSON holds as `<field>: <value>`, as `_scrubbed` leaves it, since its JSON text
    would hide a token from the scrub (`events.strings`), then why it is cut and the Orca message that holds
    it whole, all cut together (`plain.fitted`); the other fields, the outcome a lane's status comes from
    among them, stay as they are."""
    try:
        return write(data)
    except (OSError, events.EventError) as error:
        key = next(field for field in ("body", "question", "phase") if field in data)
        kept, folded = {}, []
        for field, value in _scrubbed(data).items():
            if field == key:
                continue
            try:
                short = len(json.dumps(value, ensure_ascii=False, allow_nan=False).encode()) <= FIELD
            except ValueError:  # NaN or an infinity, which Orca's raw payload may hold
                short = False
            if short or field == "message":
                kept[field] = value
            else:
                folded += [f"\n{field}: ", Written(value if isinstance(value, str) else json.dumps(value))]
        why = (
            "\n(cut to fit a line, as the log refused it whole: ",
            *parts(error),
            "; the whole is Orca message ",
        )
        text = plain.fitted(Written(data[key] or ""), *folded, *why, Written(data["message"]), ")")
        return write({**kept, key: text})


def _left(
    tasks: dict[str, bool], unread: bool, run: str | None, bound: bool | None, dispatch: str | None
) -> Marked:
    """What a refused start leaves in Orca, as words its refusal adds (#582): no command of Orca's removes a
    task or unbinds a Run (orca-ide 1.4.305). Each task it made (`tasks`), failed unless Orca refused that, in
    the coordinator's Run, and that Run when this start `bound` it, which the next start dispatches into. What
    Orca may hold that its answer did not name: a task, when `unread`, and a Run, when `bound` is None. The
    `dispatch` Orca reported and steward could not record, whose worker may still run."""
    where = "the Run this start bound to the coordinator's terminal" if bound else "the coordinator's Run"
    keeps = f"the task{'s' * (len(tasks) > 1)} it made in {where}" if tasks else where if bound else ""
    maybe = f"a task it made {'there' if keeps else 'in ' + where}" if unread else ""
    if bound is None:
        maybe = "a Run bound to the coordinator's terminal"
    held = " and may keep ".join(filter(None, (keeps, maybe and f"{maybe} that steward could not name")))
    commands = (("removes a task", tasks or unread), ("unbinds a Run", bound is not False))
    cannot = " or ".join(what for what, needed in commands if needed)
    kept = f"; Orca {'keeps' if keeps else 'may keep'} {held}, as no command of Orca's {cannot}"
    left = Marked((kept,) if held else ())
    if bound is not False:
        left = left.then(": the next lane start dispatches into that Run")
    if dispatch:
        worker = Marked(("; the worker Orca started may still run, though no record names it",))
        left = left.then(*worker.marked("The dispatch", Written(dispatch)))
    for marker, failed in (("The failed task{}", True), ("The task{} Orca would not mark failed", False)):
        if named := [task for task, ok in tasks.items() if ok is failed]:
            left = left.marked(marker.format("s" * (len(named) > 1)), Written(", ".join(named)))
    return left if run is None else left.marked("The Run", Written(run))


def said(error: orca.OrcaError) -> Marked:
    """`error`'s parts in the one form (`Marked`, #322): steward's words, which name the Orca call that
    failed, then, behind `Orca said`, what Orca answered, the part its raiser named so (`OrcaError.said`),
    so a refusal adds its step before Orca's words (`Marked.then`), never after them. An error without words
    of Orca's (an `Uncalled` one, a timeout, an answer of none, a duplicate reply) stays as it is."""
    if error.said is None:
        return Marked(error.args)
    return Marked(("".join(error.args[:-1]).removesuffix(": "),)).marked("Orca said", error.said)


def _identity(path: Path) -> str | None:
    """The directory at `path` as `<st_dev>:<st_ino>`, as Orca names a tree it deletes, or None when there is
    none."""
    with contextlib.suppress(OSError):
        if stat.S_ISDIR((found := os.lstat(path)).st_mode):
            return f"{found.st_dev}:{found.st_ino}"
    return None


# A UUID as Node's `randomUUID` writes it, in the names orca-ide 1.4.305 gives a tree it deletes (its source)
UUID = "[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"


def moved_aside(tree: Path, name: str) -> bool:
    """Whether `name` is one orca-ide 1.4.305 gives `tree` as it moves it aside to delete it (`restored`)."""
    return bool(re.fullmatch(rf"\.orca-trash-{UUID}|{re.escape(tree.name)}-orca-restored-{UUID}", name, re.I))


def owners(launches: Mapping[str, Mapping], folder: Path) -> list[str]:
    """The unretired lanes of `launches` (lane → launch record) whose tree Orca may have moved aside to
    delete as `folder`: their records have its directory identity (`_identity`), and Orca gives their trees
    its name (`moved_aside`). A filesystem may give a gone tree's freed inode to another lane's tree, and
    `.orca-trash-` names no lane, so `folder` is a lane's only when that lane is the one owner (#696); a
    retired lane's tree is gone, so its record names none, and so is the tree of one whose retire found it
    gone, which drops its identity (`OrcaBackend.remove`, #702)."""
    identity = _identity(folder)
    return [
        lane
        for lane, launch in launches.items()
        if identity
        and not launch.get("retired")
        and launch.get("identity") == identity
        and moved_aside(Path(launch["worktree"]), folder.name)
    ]


def restored(tree: Path, lane: str, launches: Mapping[str, Mapping]) -> tuple[str, ...] | None:
    """Move the lane's tree back to its path when an Orca removal moved it aside and left it: orca-ide
    1.4.305 renames a tree whose `.git` git's removal left to `.orca-trash-<uuid>` beside it, deletes it
    there and leaves what it cannot delete, or moves it back as `<name>-orca-restored-<uuid>` (recorded:
    `worktree-rm-trashed.json`, its source). Found by those names and the directory identity the lane's
    record of `launches` has, the lane its one owner (`owners`), so steward's deletion deletes what is left
    and names the tree where the owner looks for it. None once it is back, or when no such directory is
    there; else why it is where it is, as a refusal's cause, where it is behind its marker (#574): one
    another unretired lane's record names too stays there, as it may be that lane's (#696)."""
    found = None
    try:
        with os.scandir(tree.parent) as entries:
            named = [Path(entry.path) for entry in entries if moved_aside(tree, entry.name)]
        for found in named:
            if (held := owners(launches, found)) == [lane]:
                os.rename(found, tree)
                break
            if lane in held:
                others = ", ".join(owner for owner in held if owner != lane)
                why = (
                    f"the record of {others} names the tree Orca moved aside to delete too, so steward "
                    "cannot tell whose it is and leaves it there, where `steward doctor` names the step "
                    "that removes it"
                )
                return Marked((why,)).marked("It is at", Written(str(found)))
    except FileNotFoundError:  # no folder of trees, so nothing Orca moved there
        return None
    except OSError as error:
        why = f"steward could not move back the tree Orca moved aside to delete ({error.strerror or error})"
        return Marked((why,)).marked("It is at", *((Written(str(found)),) if found else ()))
    return None


def _retried(error: orca.OrcaError) -> str:
    """The step for a removal `error` stopped: when Orca gave no answer (`Unanswered`, #71), wait for one,
    then retry; when it answered in a shape steward does not read (`ContractError`), which every retry gets
    again, run the Orca steward reads; else clear what it names."""
    if isinstance(error, orca.ContractError):
        return f"run Orca {orca.PROVEN}, whose answers steward reads, or a steward that reads this Orca's"
    return RETRY if isinstance(error, orca.Unanswered) else "clear that"


def _release(environ: Mapping[str, str], dispatch: str) -> tuple[str | None, Marked]:
    """Release the stopped worker of `dispatch`: Orca's release state, and its answer as `said` gives a failed
    call, Orca's state last, for a release that kept the agent's terminal. Orca refuses to release a dispatch
    whose stop it could not confirm (`dispatch_inactive`: `stop_unknown`), which leaves no worker to release,
    as one it forgot does, only its agent's terminal: so no state, and Orca's refusal as the answer (#544)."""
    try:
        released = orca.release_worker(environ, dispatch)
    except orca.OrcaError as error:
        if error.code != orca.INACTIVE:
            raise
        return None, said(error)
    return released, Marked(("worker-release",)).marked("Orca said", Written(released))


def _unstopped(lane: str, error: orca.OrcaError) -> Marked:
    """Why an Orca call that failed while it stopped the lane's worker leaves its agent maybe running, with
    the remedy, as a refusal's parts, Orca's words last (`said`)."""
    stopped = Marked((f"Orca could not stop lane {lane}'s worker (", *said(error)))
    return stopped.then(
        f"); retire or resume {lane} again, with `--agent-stopped` once you stopped its agent"
    )


def _scrubbed(data: dict) -> dict:
    """A read message's data with each text as `log.recordable` records it, so a message that holds a
    secret, or text no event can hold, is still logged, and taken, without it."""

    def shown(value):  # of any type: a payload's value may be anything
        text = "\n".join(events.strings(value))
        said = log.recordable(Written(text))
        return value if said == text else said

    clean = {}
    for key, value in data.items():
        # A list item by item, so one withheld or escaped leaves the others as they are; whole only when the
        # items, as they print line by line, hold what none holds alone.
        each = [shown(item) for item in value] if isinstance(value, list) else value
        whole = shown(each)
        clean[key] = each if whole is each else whole if isinstance(value, str) else [whole]
    return clean
