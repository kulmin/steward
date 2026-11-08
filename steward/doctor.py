"""`steward doctor`: the environment and project checks, each OK, WARN or FAIL (DESIGN §2)."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import itertools
import json
import os
import platform
import re
import shlex
import shutil
import stat
import subprocess
import zoneinfo
from pathlib import Path

from steward import (
    blobs,
    dispatch,
    environment,
    events,
    lanecmd,
    lanes,
    log,
    orca,
    plain,
    scrub,
    secret,
    syncthing,
    watch,
)
from steward.config import Config, ConfigError, load
from steward.dispatch import Marked, Written
from steward.inbox import cannot_pull, coordinates, kept
from steward.init import UNMERGED, claude_memory, clones, made_by_steward, memory_overrides, root_git
from steward.orcabackend import said
from steward.project import ProjectError, registered, registry_path, resolve

# The oldest git steward runs on: `root_git` pins GIT_CONFIG_GLOBAL and GIT_CONFIG_SYSTEM (git 2.32), and
# project discovery reads `rev-parse --path-format=absolute` (git 2.31).
MIN_GIT = (2, 32)
# What the secret scan found in each file, in `local/`, which a file whose size, mtime and inode are unchanged
# reuses while the scrub's patterns and the views it was read in are too: a rescan of every log and blob takes
# seconds once they hold some tens of MiB
SCANNED = "secret-scan.json"
SCAN = {
    "path": str,
    "own": bool,
    "decoded": bool,  # None for a blob's, told by its first byte (`_scanned`)
    "size": int,
    "mtime": int,
    "inode": int,
    "scrub": str,
    "found": str,
    "files": [Path],
}
# A JSON escape, which a day file, a Codex lane's log (`codex exec --json`) and a moved field's blob hold for
# the character it stands for
ESCAPE = re.compile(rb'\\(?:u[0-9A-Fa-f]{4}|["\\/bfnrt])')


def configure(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--json", action="store_true", help="print one JSON object instead of check lines")


def run(args: argparse.Namespace) -> int:
    report = diagnose(args.project, dict(os.environ), Path.cwd())
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        for check in report["checks"]:
            print(log.inert(f"{check['status']:<4}  {check['name']:<16}  {check['detail']}"))
    return 0 if report["ok"] else 1


def diagnose(flag: str | None, environ: dict[str, str], cwd: Path) -> dict:
    checks = []

    def check(name: str, status: str, *detail: str) -> None:
        """A check whose detail is its parts as `log.recordable` shows them: what git, Orca, a lane's
        environment or project.toml said is `Written`, withheld when it holds a secret, and escaped."""
        checks.append({"name": name, "status": status, "detail": log.recordable(*detail)})

    check("python", "OK", platform.python_version())
    git = _git_version()
    check("git", *_git(git))
    if git:
        check("git.heap", *_heap())

    project = config = root = None
    launches: dict[str, dict] = {}  # read once: the role, the Runs, the scan and the worktree checks
    unread: tuple[str, ...] = ()  # why steward cannot read them, which each check they feed says (#421)

    def unknown(what: str) -> tuple[str, ...]:
        """Why a check cannot tell `what`, which only the launch records name."""
        return (f"steward cannot read the launch records, which name {what}: ", *unread)

    try:
        resolution = resolve(flag, environ, cwd)
        root = resolution.root
        project = {"root": str(root), "source": resolution.source}
        config = load(root)
        check("project", "OK", f"{root} (from {resolution.source})")
        for key in config.unknown_keys:
            check("project", "WARN", "project.toml: unknown key ", Written(key))
    except (ProjectError, ConfigError, OSError) as error:  # a project.toml steward cannot look at too
        check("project", "FAIL", *dispatch.parts(error))
    # No check passes on what steward could not look at (#421): each look of doctor's below that fails is its
    # check's line by the path and cause, never a traceback. Each look at whether a file is there is
    # `events.exists`, never pathlib's predicates, which Python 3.11 lets raise and 3.14 reads as nothing
    # there; the coordinator's looks at its lanes' worktrees follow the role's stat of each, so only a change
    # between the two can raise there. One that reads a failure as nothing there loses nothing by it: the
    # scan's memo, read anew; a tool not on the path or a `.stignore` unread, which fail or warn; a settings
    # file Claude Code skips too; a real path that only names a file
    try:
        launches = lanes.records(root) if root else {}
    except OSError as error:
        unread = dispatch.parts(error)
        check("lanes", "FAIL", *unread)
    try:
        role, lane, why = environment.role(environ, cwd, root, launches)
    except OSError as error:
        role, lane, why = "unknown", None, dispatch.parts(error)
    if unread and role == "unknown":  # the cwd may be in a lane's worktree, which only the records name
        why = (*why, "; ", *unknown("each lane's worktree"))
    # Where this process's Orca terminal must be: the project root, or its lane's recorded worktree, by its
    # own record, as its write gate reads it, whatever the others hold
    refused, at = None, config.root if config else None
    if role == "lane":
        launch, refused = lanes.write_gate(root, lane) if root else (None, None)
        at = lanes.worktrees({lane: launch}).get(lane) if launch else None
    looked = "OK"
    try:
        in_terminal, terminal = orca.in_terminal(environ, at)
    except OSError as error:  # the worktree ORCA_WORKTREE_ID names, which steward cannot look at
        in_terminal, terminal, looked = False, dispatch.parts(error), "WARN"
    # Doctor checks what this caller's own commands use. A lane's use the backend it started on, which its
    # launch record holds (read without the cache, as the role is), whatever dispatch.backend says now, and
    # write nothing once it is retired or without a record, as the write gate refuses them then; only the
    # coordinator starts lanes and pulls the inbox, which reads the Run its live Orca lanes report to, under
    # any backend. A caller of unknown role does neither, and none of its commands use Orca.
    if role == "lane":
        chosen, reason = (
            (launch["backend"], (Written(lane), " started on it"))
            if launch
            else ("plain", ("no launch record of ", Written(lane), " here"))
        )
    else:
        chosen, reason = environment.backend(config.backend if config else "auto", (in_terminal, terminal))
    coordinator = config is not None and role == "coordinator"
    unkept = None
    try:
        runs = lanes.orca_runs(launches, kept(root)) if coordinator else {}
    except OSError as error:
        runs, unkept = {}, ("steward cannot read the Runs the inbox keeps: ", *dispatch.parts(error))
    if coordinator and unread:  # the Runs its Orca lanes report to
        unkept = unknown("the Runs the inbox pulls")
    uses = chosen == "orca" and role != "unknown" and not refused
    needs_orca = uses or bool(runs)
    maybe = ("; the inbox may need it: ", *unkept) if unkept and not needs_orca else ()  # Runs unknown

    def needed(have: object, shown: str) -> tuple[str, ...]:
        """What Orca's `have` (its CLI, an answer) is, `shown`: FAIL while missing and needed, WARN while
        missing and maybe needed."""
        if have or not (needs_orca or maybe):
            return "OK", shown
        return ("FAIL", shown) if needs_orca else ("WARN", shown, *maybe)

    cli = orca.cli(environ)
    workers = orca.probe(environ)
    reachable = workers is not None
    check("orca.cli", *needed(cli, Written(cli) if cli else "not found"))
    check("orca.reachable", *needed(reachable, "yes" if reachable else "no"))
    check("orca.in_terminal", looked, f"{'yes' if in_terminal else 'no'} (", *terminal, ")")
    if reachable:
        status, *detail = _contract(workers, environ if in_terminal else None)
        check("orca.contract", "WARN" if status == "FAIL" and not (needs_orca or maybe) else status, *detail)
    if coordinator and chosen == "orca" and reachable:  # the Run `lane start` binds; a lane has its own
        check("orca.run", *_orca_run(environ))
    agent = environment.agent(environ)
    check("agent", "OK", agent)
    if config:
        check("secret", *_secret(config))
        for status, *detail in _scan(config.root, environ, launches):
            check("secret.scan", status, *detail)
    status = "WARN" if role == "unknown" else "FAIL" if refused else "OK"
    check("role", status, f"{role} (", *why, ")", *(("; ", *refused) if refused else ()))
    if config and git and role != "lane":  # whether Orca can host the coordinator, which `init` fixes
        try:
            check("root.repo", *_root_repo(config.root))
        except OSError as error:  # its `.git`, or a `.stfolder` above it, steward cannot look at
            unknown_repo = f"steward cannot tell whether {config.root} is a local git repository: "
            check("root.repo", "WARN", unknown_repo, *dispatch.parts(error))
    if config and role != "lane":  # the root's memory, which only the coordinator writes (DESIGN §6.4)
        try:
            for status, detail in _memory(config.root, environ):
                check("memory", status, detail)
        except OSError as error:
            check("memory", "WARN", *dispatch.parts(error))
    if config:
        check("local", *_local(config.root))
    if coordinator:  # an owner-side command, so it makes the host id where it is missing
        for status, *detail in _host_id(config.root, environ):
            check("host-id", status, *detail)
    if coordinator:  # what the coordinator's dispatch, merge checks and watchers need (DESIGN §6.2)
        check("lease", *_lease(config, environ))
    if coordinator:  # every lane's worktree, and the Orca registrations, which only the coordinator writes
        if unread:
            check("lane.worktree", "WARN", *unknown("each lane's worktree"))
            check("lane.tmp", "WARN", *unknown("each lane's temporary directories"))
        for missing in _missing_worktrees(launches):
            check("lane.worktree", "FAIL", missing)
        for left in _agent_leftovers(config.root, launches, environ):
            check("lane.tmp", "WARN", left)
    if coordinator and reachable:
        init = f"run `steward init {_quoted(config.root)}`"
        check("orca.project", *_orca_repo(config.root, config.root, environ, init))
        try:
            sources = clones(config)
        except OSError as error:  # a clone steward cannot look at
            sources = []
            check("orca.repo", "WARN", "steward cannot look for the repos' clones: ", *dispatch.parts(error))
        for source in sources:
            check(
                "orca.repo",
                *_orca_repo(
                    config.root, source, environ, "once that is fixed, `steward doctor` registers it"
                ),
            )
    if uses:
        fails = "its own commands fail" if role == "lane" else "`lane start` refuses (never plain)"
        then = "Orca answers" if reachable else f"Orca does not answer, so {fails}"
    elif runs:
        then = "`lane start` does not need Orca, the inbox does"
    elif maybe:
        then = "`lane start` does not need Orca"
    else:
        idle = "it writes nothing" if refused else "this caller starts no lane"
        then = (f"{idle}, so " if chosen == "orca" else "") + "Orca is not needed"
        then += ", though it answers" if reachable else ""
    status = "FAIL" if uses and not reachable else "WARN" if maybe else "OK"
    check("backend", status, f"{chosen} (", *reason, f"); {then}", *maybe)
    if needs_orca:  # what steward cannot bound (DESIGN §2, known limits), as `git.heap` says for macOS
        # A plain start never waits for Orca to find its tree: there, only the Orca lanes' retires can refuse.
        refuse = "lane starts and retires" if uses else "the Orca lanes' retires"
        check(
            "orca.reads",
            "WARN",
            "Orca's own process and the git it runs read files lanes write in a repo's git directory and "
            "trees (a registration's, a tree's .git file, the ref a HEAD names) without steward's bounds: "
            "made sparse, one can take all of the host's memory, and made a FIFO, it can block Orca's reads, "
            f"so {refuse} in that repo can refuse (#233)",
        )
    inbox = None
    if coordinator:  # the coordinator's pull
        check("inbox", *(("FAIL", *unkept) if unkept else _inbox(runs, environ, reachable)))
        inbox = {"chosen": "orca" if runs else "plain", "reason": checks[-1]["detail"]}
        check("watchers", *_watchers(config.root))

    return {
        "ok": all(check["status"] != "FAIL" for check in checks),
        "checks": checks,
        "python": platform.python_version(),
        "git": git and log.recordable(Written(git)),  # as the checks show what others said
        "project": project,
        "orca": {
            "cli": cli and log.recordable(Written(cli)),
            "reachable": reachable,
            "in_terminal": in_terminal,
        },
        "agent": agent,
        "role": role,
        "backend": {"chosen": chosen, "reason": log.recordable(*reason)},  # as the check shows it
        "inbox": inbox,
    }


def _contract(workers: dict, environ: dict[str, str] | None) -> tuple[str, ...]:
    """Whether the installed Orca's output still has the fields steward reads: the `worker-list` the probe
    returned, and in an Orca terminal every message of the caller's mailbox (`check --all`, which marks
    none read). An empty sample proves nothing about its fields, so it warns."""
    try:
        unchecked = [] if orca.read_workers(workers) else ["worker-list has no workers"]
        if environ is not None and not orca.messages(environ):
            unchecked.append("check --all has no messages")
    except orca.OrcaError as error:
        return "FAIL", *said(error)
    if unchecked:
        return "WARN", f"{' and '.join(unchecked)}, so their fields are unchecked"
    return "OK", "worker-list" + (" and check" if environ is not None else "")


def _inbox(runs: dict[str, list[str]], environ: dict[str, str], reachable: bool) -> tuple[str, ...]:
    """What the inbox pull reads: of the Runs live Orca lanes recorded and those it keeps
    (`lanes.orca_runs`), the one this terminal coordinates (`run-current`), as Orca gives a Run only to its
    coordinator's terminal; for each other one, why not (`cannot_pull`). A Run is named with its live lanes
    only, so the line stays one readable line however many lanes it had (#149)."""
    if not runs:
        return "OK", "plain (no live Orca lane, and a plain lane's reports are events already)"
    if not reachable:
        return "FAIL", f"orca (Runs {', '.join(runs)}); Orca does not answer, so every pull fails"
    try:
        current = orca.current_run(environ, pull=True)
        why = coordinates(current)
    except orca.OrcaError as error:
        current, why = None, said(error)
    pulled: tuple[str, ...] = ("orca",)
    if current in runs:
        names = runs[current]
        pulled += (f" (Run {current}, {'of ' + ', '.join(names) if names else 'kept with no live lane'})",)
    own, theirs = why.split()  # what Orca said, behind its marker, once, after every Run's remedy
    problems = [
        part
        for run, names in runs.items()
        if run != current
        for part in ("; ", f"Run {run}: ", *cannot_pull(run, names, own, current))
    ]
    if problems:
        return "FAIL", *pulled, *problems, *theirs
    return "OK", *pulled, "; this terminal coordinates it, so its pulls read it"


def _watchers(root: Path) -> tuple[str, ...]:
    """Which of the watchers that wake the coordinator run on this host, by the lock `steward now` reads."""
    try:
        names = watch.instances(root)
        stopped = [name for name in names if not watch.running(root, name)]
    except (dispatch.Refusal, OSError) as error:  # a `local/` that loops or that this user cannot read
        return "WARN", *dispatch.parts(error)
    if stopped:
        return "WARN", f"not running: {', '.join(stopped)}; arm each as a Monitor (`steward watch <name>`)"
    return "OK", f"{', '.join(names)} run"


def _root_repo(root: Path) -> tuple[str, ...]:
    """Whether the project root is the local git repository Orca hosts the coordinator in (decision 22): a
    repository of its own that `steward init` made, so it holds no code and has a commit for Orca to check
    out, with no remote and a `.git` no Syncthing folder syncs, since it stays on this machine (§6.3). A
    remote's remedy is words, never a command: git writes a config through a link, a `.git` file or a
    `commondir`, which a lane may have made (§6.5), and a name may hold what no printed command can."""
    init = f"run `steward init {_quoted(root)}`"
    if not events.exists(root / ".git"):  # none at all, or the working tree of a directory above
        return "WARN", f"not a git repository of its own, so Orca cannot host the coordinator here; {init}"
    if not made_by_steward(root):  # a code checkout's, none for Orca to check out, or one git cannot read
        return "WARN", f"no `steward init` commit git can read; move {root / '.git'} away, then {init}"
    remove = (
        f"a remote, but it stays local; remove that remote's section from the git config of {root} by "
        "hand, after checking that git does not reach its git directory or config through a link"
    )
    # By their bytes, as git said them (`Written`), shown escaped and behind their marker, after the remedy:
    # a name may hold U+00A0, or bytes that are not UTF-8.
    remotes = root_git(root, "remote", check=False, errors="surrogateescape").split("\n")
    problems: list[tuple[str, ...]] = [
        Marked((remove,)).marked("The remote", Written(remote)) for remote in filter(None, remotes)
    ]
    if syncthing.synced(root / ".git"):
        problems.append(
            (f"a Syncthing folder may sync {root / '.git'}; exclude it in that folder's .stignore",)
        )
    if problems:
        return "WARN", *lanecmd._joined(problems)
    return "OK", f"{root} is a local git repository: steward's commit, no remote, its .git unsynced"


def _memory(root: Path, environ: dict[str, str]) -> list[tuple[str, str]]:
    """Whether Claude's memory path for the root leads to the root's `memory/` (`init.link_memory`), each of
    Claude's overrides that moves its memory away from that path, so it is not shared, each folder of a
    machine's own notes that init moved into `memory/`, and each Syncthing conflict copy there (§6.3), each
    of the last two by a walk of `memory/` that follows no link and raises on a directory it cannot list,
    never read as holding none (#421)."""
    shared, link = root / "memory", claude_memory(root, environ)
    init, path = f"run `steward init {_quoted(root)}`", f"Claude's memory path {link}"
    overrides = [("WARN", warning) for warning in memory_overrides(root, environ)]
    unmerged = re.compile(UNMERGED.format(host=events.HOST_ID.pattern, day=r"\d{4}-\d{2}-\d{2}"))
    leads, made, named = events.same(link, shared), events.exists(shared), events.exists(link, follow=False)
    if leads and made and stat.S_ISDIR(made.st_mode):
        found = "OK", f"{link} leads to {shared}"
    elif leads:  # a link to a memory/ that is gone compares equal by its parent
        found = "WARN", f"{path} leads to {shared}, which is no directory; {init}, which makes it"
    elif not named:
        found = "WARN", f"{path} is missing; {init}, which links it to {shared}"
    elif stat.S_ISDIR(named.st_mode):  # a directory, not a link to one
        found = "WARN", f"{path} is a directory of its own; {init}, which moves its notes into {shared}"
    else:
        found = "WARN", f"{path} does not lead to {shared}; move its notes there and remove it, then {init}"

    def unlisted(error: OSError) -> None:
        if error.errno not in events.UNREACHED:  # none there, or gone meanwhile
            raise error

    walked = os.walk(shared, onerror=unlisted)
    below = sorted(Path(at, name) for at, dirs, files in walked for name in (*dirs, *files))
    return [
        *([] if overrides and found[0] == "OK" else [found]),  # an override leaves the link unused
        *overrides,
        *(
            ("WARN", f"{folder} holds notes init moved aside: merge them into {shared}, then delete it")
            for folder in below
            if folder.parent == shared and unmerged.fullmatch(folder.name)
        ),
        *(
            ("WARN", f"{copy} is a Syncthing conflict copy: merge what it adds into its note, then delete it")
            # Syncthing's form: <name>.sync-conflict-<YYYYMMDD>-<HHMMSS>-<short device id><ext>
            for copy in below
            if re.fullmatch(r".*\.sync-conflict-\d{8}-\d{6}-[A-Z2-7]{7}(\.[^.]*)?", copy.name)
        ),
    ]


def _local(root: Path) -> tuple[str, ...]:
    """Where this host keeps the project's runtime data (DESIGN §5), which never syncs (§6.3)."""
    local = root / "local"
    try:
        synced = syncthing.synced(local)
    except OSError as error:
        return (
            "WARN",
            f"steward cannot tell whether a Syncthing folder syncs {local}: ",
            *dispatch.parts(error),
        )
    if synced:
        return "WARN", f"a Syncthing folder may sync {local}; exclude it in that folder's .stignore"
    return "OK", f"{local}: lane worktrees, logs, locks and launch records, watcher state, the cache"


def _host_id(root: Path, environ: dict[str, str]) -> list[tuple[str, ...]]:
    """This host's id (`events.host_id`), and the old file beside the registry once every registered root has
    its own, which reads as a host id, so none still adopts it. A root that cannot be read (a directory the
    owner cannot search, a stale mount), the old file or the registry keeps it, and says so."""
    try:
        found = [("OK", events.host_id(root, environ, create=True))]
    except (events.EventError, OSError) as error:
        found = [("FAIL", *dispatch.parts(error))]
    old = registry_path(environ).with_name("host-id")
    try:
        if not events.exists(old):
            return found
        roots = registered(environ)
    except (OSError, ProjectError) as error:
        unread = f"steward cannot tell whether {old} is still read: "
        return [*found, ("WARN", unread, *dispatch.parts(error))]
    adopted = True
    for each in roots:
        local = events.local_dir(each)
        try:
            text = events.first_line(local / "host-id", top=local)  # as `host_id` reads it
        except FileNotFoundError:
            text = ""
        except OSError as error:
            found.append(("WARN", f"{each} cannot be read, so {old} is kept for it: {error}"))
            text = ""
        adopted = adopted and bool(events.HOST_ID.fullmatch(text))
    if adopted:
        found.append(
            (
                "WARN",
                f"{old} is read no more: every registered root has its own local/host-id, so the"
                " owner may remove it",
            )
        )
    return found


def _lease(config: Config, environ: dict[str, str]) -> tuple[str, ...]:
    """Whether this host holds the lease, as origin has it now: FAIL when it is missing, released or held
    elsewhere, as the holder-only commands then refuse."""
    from steward import lease  # which imports the cache, which imports what imports this module

    try:
        held = lease.hold(config.root, environ, reconcile=False)
    except lease.Unheld as error:
        return "FAIL", *error.args
    except watch.ERRORS as error:  # origin unread, or the host id the host-id line names
        return "WARN", "steward cannot read the lease: ", *dispatch.parts(error)
    if held is None:
        return "WARN", "no lease arbiter: no ops or primary repo, so no lease check refuses"
    return "OK", f"{held.line(zoneinfo.ZoneInfo(config.timezone))}, here"


def _secret(config: Config) -> tuple[str, ...]:
    """The backend `secrets.backend` names, and where steward finds its tool (`secret.located`): for
    keepassxc, the one `secret unlock` hands the agent. A missing tool fails only while
    `secrets.agent_prefix` lets an agent read anything."""
    named = f"{config.secret_backend} (secrets.backend): "
    keepassxc = config.secret_backend == "keepassxc"
    tool, key = ("keepassxc-cli", "keepassxc_cli") if keepassxc else ("secret-tool", "secret_tool")
    configured, command = getattr(config, key), "unlock" if keepassxc else "run"
    found = secret.located(tool, configured)
    if found:
        return "OK", named, f"{tool} at ", Written(found)
    if not config.agent_prefix:
        return "OK", f"{named}{tool} not found, unused while secrets.agent_prefix is empty"
    if configured:
        wrong = f"secrets.{key} names no executable {tool}, so `steward secret {command}` refuses; "
        return "FAIL", named, wrong, "correct that path: ", Written(configured)
    missing = (
        f"{tool} not found, so `steward secret {command}` refuses; secrets.{key} takes its absolute path"
    )
    return "FAIL", named + missing


def _scan(root: Path, environ: dict[str, str], launches: dict[str, dict]) -> list[tuple[str, ...]]:
    """Each stored text that holds a secret-shaped string, by its path and the pattern alone, read as its
    writer's scrub read it (`_scanned`): each day file of the event log and each blob, which every write of
    steward's refuses one in (`scrub.check`), so it came from outside steward; and each lane's `<lane>.log`,
    its agent's output. And each file a `secret get --to-file` of this host wrote that is still
    there, by the path its event names. A file is read again only once it or the scrub's patterns changed
    since the last scan (SCANNED), whose entries are untrusted: one without every key is dropped, and its file
    read again. A place that cannot be read is a WARN by its path and cause, and so are this host's id, a blob
    that holds such a file's path and the file itself, which hide no other finding (#421)."""
    found, left, kept = [], {}, []
    try:
        own = events.log_dir(root) / events.host_id(root, environ, create=False)
    except events.EventError:  # no host id, so no event of this host's
        own = None
    except OSError as error:
        unread = "steward cannot read this host's id, so it cannot tell whether a file `secret get --to-file`"
        found.append(("WARN", f"{unread} wrote is left: ", *dispatch.parts(error)))
        own = None
    local = events.local_dir(root)
    try:
        entries = events.stored(local / SCANNED, [SCAN], top=local) or []
    except OSError:  # a memo steward cannot read: it scans every file again, which hides no finding
        entries = []
    memo = {entry["path"]: entry for entry in entries if entry.keys() >= SCAN.keys()}
    # As `events.log_files` lists them, each unreadable directory a WARN
    hosts = [
        host for host in _entries(events.log_dir(root), found, dirs=True) if not host.name.startswith(".")
    ]
    logs = [day for host in hosts for day in _entries(host, found) if events.LOG_FILE.fullmatch(day.name)]
    stored = [
        blob
        for fan_out in _entries(root / "state" / "blobs", found, dirs=True)
        for blob in _entries(fan_out, found)
    ]
    printed = [tee for tee in _entries(dispatch.worktrees_dir(root), found) if tee.name.endswith(".log")]
    views = [*scrub.PATTERNS, ("", scrub.CONTROL), ("", ESCAPE)]
    patterns = [(name, each.pattern, each.flags) for name, each in views]
    version = hashlib.sha256(repr(patterns).encode()).hexdigest()
    made, agents = "which no write of steward's makes", "which its lane's agent printed"
    # Whether each file's text is JSON too (`_scanned`): a day file's is by construction, a blob's (None) by
    # its first byte, and a lane log's unless its launch record says a Claude lane printed it, whose quoted
    # JSON is text: one with no record steward can use (garbled, planted, gone, unreadable) may be a Codex
    # lane's (#421)
    claude = {f"{lane}.log" for lane, launch in launches.items() if launch.get("agent") == "claude"}
    files = [
        *((day, made, True) for day in logs),
        *((blob, made, None) for blob in stored),
        *((tee, agents, tee.name not in claude) for tee in printed),
    ]
    for path, why, decoded in files:
        try:
            status = os.lstat(path)  # before the read, so a write after it is read at the next scan
            key = {"path": str(path), "own": path.parent == own, "decoded": decoded, "size": status.st_size}
            key.update(mtime=status.st_mtime_ns, inode=status.st_ino, scrub=version)
            entry = memo.get(str(path), {})
            if any(entry.get(name) != value for name, value in key.items()):
                content = events.contents(path)
                entry = {**key, **_scanned(content, decoded, key["own"])}
        except OSError as error:
            found.append(
                ("WARN", f"{path} cannot be scanned for secrets: {getattr(error, 'strerror', None) or error}")
            )
            continue
        kept.append(entry)
        if entry.get("found"):
            rotate = "rotate that secret, and remove it there"
            found.append(("FAIL", f"{path} holds a secret-shaped string ({entry['found']}), {why}: {rotate}"))
        for file in entry.get("files") or ():
            try:
                named = os.fsdecode(blobs.get(root, file)) if file.startswith(blobs.PREFIX) else file
            except (OSError, blobs.BlobError):
                unread = f"{path} names a file `secret get --to-file` wrote by a blob doctor cannot read, so"
                unread += " it cannot tell whether that file is left: check that blob"
                found.append(("WARN", *Marked((unread,)).marked("The blob", Written(file))))
                continue
            try:
                if events.exists(named):
                    left[named] = None
            except OSError as error:
                unread = f"{path} names a file `secret get --to-file` wrote, which steward cannot look at, so"
                unread += f" it cannot tell whether that file is left ({error.strerror})"
                found.append(("WARN", *Marked((unread,)).marked("The file", Written(named))))
    with contextlib.suppress(OSError):  # a local/ this caller cannot write scans again next time
        events.replace(local / SCANNED, json.dumps(kept), top=local)
    remove = "`steward secret get --to-file` wrote this file, still there: remove it once its command is done"
    found += [("WARN", *Marked((remove,)).marked("The file", Written(file))) for file in left]
    scanned = f"{len(logs)} day files of the log, {len(stored)} blobs and {len(printed)} lane logs"
    return found or [("OK", f"no secret-shaped string in {scanned}, and no file `secret get --to-file` left")]


def _scanned(content: bytes, decoded: bool | None, own: bool) -> dict:
    """What the scan finds in a file's `content`: the first secret pattern that any view of it shows, through
    the write path's `scrub.found`: the text as stored, and in JSON text (`decoded`) the text with each JSON
    escape read as the character it stands for, as its writer's scrub read its strings. That view also reads
    a line cut short and every value of a duplicate key, and walks no parse, so no depth stops it. A blob
    (`decoded` None) is JSON text when its first byte past JSON whitespace opens an array or an object, as a
    moved field's that is no text does: every blob that parses as one, and a text that only starts like one,
    told without building a parse. And in a day file of this host's (`own`), the file each `secret get
    --to-file` it logs wrote, as logged, read a line at a time: a blob holds its path when it was too long for
    the line (`events.append`), which `_scan` reads at each scan."""
    views = [content]
    # A lone surrogate's escape stands for no UTF-8 character, so its bytes stay its own
    if decoded or (decoded is None and re.match(rb"[ \t\n\r]*+[{[]", content)):
        views.append(
            scrub.replaced(
                ESCAPE, content, lambda each: json.loads(b'"%s"' % each[0]).encode(errors="surrogatepass")
            )
        )
    lines = (line[0] for line in re.finditer(rb"[^\r\n]+", content)) if own else ()
    reads = (events.parsed(line) for line in lines if b'"secret.read"' in line)
    files = [
        (event.get("data") or {}).get("file")
        for event in reads
        if events.fits(event, {"kind": str, "data": {"file": Path}}) and event.get("kind") == "secret.read"
    ]
    found = next(filter(None, map(scrub.found, views)), None)
    return {"found": found, "files": [file for file in files if file]}


def _entries(directory: Path, unread: list[tuple[str, ...]], *, dirs: bool = False) -> list[Path]:
    """The directories, or the regular files, in `directory`, never through a link; none when it is none, and
    none with a WARN in `unread` when it cannot be read."""
    try:
        with os.scandir(directory) as entries:
            kept = [
                entry.path
                for entry in entries
                if (entry.is_dir if dirs else entry.is_file)(follow_symlinks=False)
            ]
    except (FileNotFoundError, NotADirectoryError):
        return []
    except OSError as error:
        unread.append(("WARN", f"{directory} cannot be scanned for secrets: {error.strerror or error}"))
        return []
    return sorted(map(Path, kept))


def _missing_worktrees(launches: dict[str, dict]) -> list[str]:
    """Each lane this host launched and has not retired whose worktree is gone, so a loss surfaces before the
    lane escalates. The launch record names the worktree, as for every owner-side action. A start that has
    launched no agent yet (`launched`, absent from an older steward's record) records its worktree before
    making it, and has no work there to lose, nor has one a removal of steward's took (`removing`)."""
    return [
        f"{lane}'s worktree {launch['worktree']} is missing, and with it any work no remote has; "
        f"once that is accounted for, run `steward lane retire {lane}`"
        for lane, launch in launches.items()
        if launch.get("worktree")
        and launch.get("launched", True)
        and not launch.get("retired")
        and not launch.get("removing")
        and not events.exists(launch["worktree"])
    ]


def _agent_leftovers(root: Path, launches: dict[str, dict], environ: dict[str, str]) -> list[str]:
    """Each live plain lane whose start launched its agent (`launched`) with no temporary directory of its own
    inside the root, by what its record shows (`tmp_own`): its start found the root too deep for one
    (`plain.TMP_MOST`) or could not make it, or a steward before #427 started it, with what it uses instead
    once a spawn recorded that; and
    each lane this host retired, or stopped once a removal of steward's took its worktree (`removing`), whose
    agent's temporary directory (`dispatch.agent_tmp`) is still there, as a retire before #427 or one that
    could not delete all of it left it, with the retire that removes it. One steward cannot look at is named
    with its cause, never read as gone (#421)."""
    found = []
    for lane, launch in launches.items():
        removed = launch.get("removing") and not events.exists(launch["worktree"], follow=False)
        gone = launch.get("retired") or removed
        live = not gone and launch.get("launched", True) and launch.get("backend") == "plain"
        if live and not launch.get("tmp_own"):
            own = os.path.realpath(plain.own_tmp(root, lane))
            size = len(os.fsencode(own))
            past = (
                f"would be {size} bytes, past the {plain.TMP_MOST} that leave a socket's path under it room"
            )
            why = f"{own} {past if size > plain.TMP_MOST else 'could not be made'}"
            if launch.get("tmp_own") is None:  # its start tried none
                why = "a steward before #427 started it"
            uses = f", {', '.join(launch['tmp'])}, which its retire deletes" if launch.get("tmp") else ""
            found.append(
                f"{lane}'s agent has no temporary directory inside the root, as {why}: "
                f"it uses its default{uses}"
            )
        for tmp in dispatch.agent_tmp(launch, environ) if gone else ():
            try:
                os.lstat(tmp)
            except OSError as error:
                if error.errno not in events.UNREACHED:
                    found.append(f"steward cannot tell whether {lane}'s agent left {tmp}: {error}")
                continue
            state = "retired" if launch.get("retired") else "stopped, its worktree removed"
            found.append(
                f"{lane} is {state}, but its agent's temporary directory {tmp} is still there: make it "
                f"deletable, then run `steward lane retire {lane}`, which removes it"
            )
    return found


def _orca_repo(root: Path, path: Path, environ: dict[str, str], fix: str) -> tuple[str, ...]:
    """Whether Orca has the repository at `path`, the root as the coordinator's project or a clone as a
    lane-source repo; a missing one is registered here, as `init` does (decision 22). A clone Orca had keeps
    its setting: doctor only names one that hides the lane worktrees."""
    try:
        outcome = orca.ensure_repo(environ, root, path)
    except orca.OrcaError as error:
        return "WARN", *said(error).then("; ", fix)
    except (dispatch.Refusal, OSError) as error:  # the lock it takes (`orca._alone`), steward's cause first
        return "WARN", *dispatch.parts(error)
    if outcome == "hidden":
        shows = f"`steward init {_quoted(root)}` shows them"
        return "WARN", f"{path} hides its lane worktrees in Orca; {shows}"
    return "OK", f"{path}, registered now" if outcome == "added" else str(path)


def _orca_run(environ: dict[str, str]) -> tuple[str, ...]:
    """The coordinator's Run, which `lane start` reads the same way and creates and binds when none is. No
    failure to read it is fixed by binding one (`run-create` would rebind a bound one), so each names its own
    fix."""
    try:
        run = orca.current_run(environ)
    except orca.ContractError as error:
        unread = (
            f": this Orca answers in a shape steward does not read (it reads {orca.READS}'s), so "
            "`lane start` refuses too; run that orca-ide, or a steward that reads this one"
        )
        return "FAIL", *said(error).then(unread)
    except orca.Unanswered as error:
        return "FAIL", *said(error).then("; until Orca answers, `lane start` refuses too")
    except orca.OrcaError as error:  # Orca refused to name the caller's Run, as for any other terminal
        refuses = "; `lane start` refuses too: run steward from the coordinator's Orca terminal"
        return "FAIL", *said(error).then(refuses)
    if run:
        return "OK", Written(run), " bound"
    return "OK", "no Run bound yet; `lane start` creates and binds one"


def _git(version: str | None) -> tuple[str, ...]:
    if not version:
        return "FAIL", "git is not on PATH"
    found = re.search(r"(\d+)\.(\d+)", version)
    if found and tuple(map(int, found.groups())) >= MIN_GIT:
        return "OK", Written(version)
    return "FAIL", Written(version), f"; steward needs git {'.'.join(map(str, MIN_GIT))} or newer"


def _heap() -> tuple[str, ...]:
    """Which bound holds the heap of steward's gits on this host: `dispatch.heap`, set as `dispatch.bounded`
    sets it, or, where the host refuses it, none (#216, #229)."""
    try:
        with dispatch.bounded() as held:
            pass
    except subprocess.SubprocessError:
        held = False
    if not held:  # as XNU refuses it
        return (
            "WARN",
            "this host refuses steward's gits a heap bound, so they run without one: a file of a lane's that "
            "git reads whole, a sparse ref or a commit-graph chain, or an object a lane wrote that inflates "
            "can take all of its memory (#229)",
        )
    return "OK", f"at most {dispatch.heap()[0] >> 20} MiB of heap for each git of steward's (RLIMIT_DATA)"


def _quoted(root: Path) -> str:
    """`root` as one shell word that any POSIX shell reads back as that directory and a terminal shows as it
    is, so a command naming it runs as printed (#175): single-quoted, with each run of characters that do not
    print as themselves (a tab, a control or zero-width character, a byte that is not UTF-8) written by
    printf in octal. A command substitution drops the newlines that end it, so the character after a newline
    joins its run, and a root that ends in one gets a slash, which names the same directory. A root whose
    own text holds a secret stays as it is, so `log.recordable` withholds the line, as it does the
    `project` line: an octal run could split the secret out of the scrub's sight."""
    if log.unrecordable(str(root)):
        return str(root)
    path = str(root) + ("/" if str(root).endswith("\n") else "")
    words = []
    after = itertools.pairwise(" " + path)  # each character of path, with the one before it
    for printf, pairs in itertools.groupby(after, lambda pair: pair[0] == "\n" or not pair[1].isprintable()):
        run = "".join(char for _, char in pairs)
        if printf:
            octal = "".join(f"\\{byte:03o}" for byte in os.fsencode(run))
            words.append(f"\"$(printf '{octal}')\"")
        else:
            words.append(shlex.quote(run))
    return "".join(words)


def _git_version() -> str | None:
    if not shutil.which("git"):
        return None
    try:
        with dispatch.bounded():
            child = subprocess.Popen(
                ["git", "--version"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                errors="replace",
            )
    except subprocess.SubprocessError as error:  # its start failed (`dispatch.bounded`)
        return f"git could not be set up: {error}"
    return child.communicate()[0].strip() or None
