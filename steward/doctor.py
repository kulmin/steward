"""`steward doctor`: the environment and project checks, each OK, WARN or FAIL (DESIGN §2)."""

from __future__ import annotations

import argparse
import contextlib
import datetime
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import time
import zoneinfo
from pathlib import Path, PurePosixPath

from steward import (
    alarm,
    cache,
    clock,
    dispatch,
    environment,
    events,
    expect,
    handoff,
    ignorefile,
    lanecmd,
    lanes,
    log,
    move,
    now,
    orca,
    orcabackend,
    plain,
    process,
    scrub,
    secret,
    syncblock,
    syncplan,
    syncrules,
    syncshare,
    syncthing,
    watch,
)
from steward.config import Config, ConfigError, load
from steward.dispatch import Marked, Written
from steward.inbox import cannot_pull, coordinates, kept, unacknowledged
from steward.init import ORCA_REMOVE, guard_root, quoted
from steward.memory import UNMERGED, claude_memory, memory_overrides
from steward.move import MOVED, claude_dirs, move_record, moved_from, own_gits
from steward.orcabackend import bypass_unaccepted, owner_config, said
from steward.project import ProjectError, registered, registry_path, resolve, working_dir
from steward.repositories import clones, made_by_steward, root_git

# The oldest git steward runs on: `root_git` pins GIT_CONFIG_GLOBAL and GIT_CONFIG_SYSTEM (git 2.32), and
# project discovery reads `rev-parse --path-format=absolute` (git 2.31).
MIN_GIT = (2, 32)
# What the secret scan found in each file, in `local/`, which a file whose size, mtime and inode are unchanged
# reuses while the scrub's patterns are too: a rescan of every log and blob takes seconds once they hold some
# tens of MiB
SCANNED = "secret-scan.json"
SCAN = {"path": str, "size": int, "mtime": int, "inode": int, "scrub": str, "found": str}
# A JSON escape, which a day file, a Codex lane's log (`codex exec --json`) and a moved field's blob hold for
# the character it stands for
ESCAPE = re.compile(rb'\\(?:u[0-9A-Fa-f]{4}|["\\/bfnrt])')
# How long a coordinator's watchers may go unbeaten, or an inbox entry unacknowledged, before `steward alarm`
# says it looks down: a watcher beats every few seconds, and a root drains each delivery as it wakes
DOWN = 10 * 60
# In `local/`: the first of the runs of `steward alarm` that have found the root down in a row, and the wall
# clock's lead on the monotonic clock at the last (`_down`)
ALARMED = "alarmed"
# Seconds that lead may move between two runs before the host is read as having slept, rebooted or had its
# clock set between them
SLEPT = 60


def configure(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--json", action="store_true", help="print one JSON object instead of check lines")


def run(args: argparse.Namespace) -> int:
    report = diagnose(args.project, dict(os.environ), working_dir())
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        for check in report["checks"]:
            print(log.inert(f"{check['status']:<4}  {check['name']:<16}  {check['detail']}"))
    return 0 if report["ok"] else 1


def run_alarm(args: argparse.Namespace) -> int:
    """`steward alarm`, which the timer `steward alarm on` places runs every few minutes (#545), outside every
    coordinator's session: a desktop notification for each project registered here whose coordinator looks
    down (`_down`), naming it; with `--project`, for that project alone. 1 when one could not be raised."""
    environ = dict(os.environ)
    try:
        roots = [resolve(args.project, environ, working_dir()).root] if args.project else registered(environ)
    except ProjectError as error:
        print(log.inert(f"steward alarm: {log.recordable(*dispatch.parts(error))}"), file=sys.stderr)
        return 1
    code = 0
    for root in roots:
        try:
            why = _down(root, environ)
        except watch.ERRORS as error:  # a root moved away, or one it cannot read: the others are still told
            print(
                log.inert(f"steward alarm: {root}: {log.recordable(*dispatch.parts(error))}"), file=sys.stderr
            )
            continue
        if why:
            body = f"{root}: {why}; look at its terminal, or start it again there with `steward root`"
            print(log.inert(f"DOWN {body}"), flush=True)
            try:
                alarm.notify(f"steward: {root.name}'s coordinator looks down", body)
            except dispatch.Refused as error:
                print(log.inert(f"steward alarm: {log.recordable(*dispatch.parts(error))}"), file=sys.stderr)
                code = 1
    return code


def _down(root: Path, environ: dict[str, str]) -> str | None:
    """Why the coordinator of `root` looks down (`_why`), said only once the runs that have found it so in a
    row span DOWN with this host awake and its clock unset between each two (ALARMED): the wall clock, which
    every age is read by, runs on across a suspend, a reboot or a clock set, which the monotonic clock does
    not, so the first run after one may read a healthy root's beats and entries as old, and this leaves that
    root DOWN from that run to beat and acknowledge. A run that finds it up, or does not check it, ends the
    streak, as the root that comes next is measured from then. Both clocks are read at one moment, after
    every read the verdict judges, so no read's length moves it: a beat written during a slow lease read is
    not ahead of the clock, and a slow run's lead is not a sleep's."""
    read = _read(root, environ)
    moment = clock.now(environ)
    lead = moment.timestamp() - time.monotonic()
    why = _why(root, moment, *read) if read else None
    local = events.local_dir(root)
    if why is None:
        (local / ALARMED).unlink(missing_ok=True)
        return None
    streak = events.stored(local / ALARMED, (str, float), top=local)
    first = streak[0] if streak and abs(lead - streak[1]) <= SLEPT else clock.iso(moment)
    events.replace(local / ALARMED, json.dumps([first, lead]), top=local)
    return why if first <= clock.iso(moment - datetime.timedelta(seconds=DOWN)) else None


def _read(root: Path, environ: dict[str, str]) -> tuple[list, str | None] | None:
    """The watchers of `root` (their start and last beat) and when its oldest unacknowledged inbox entry was
    logged, or None where the alarm does not check it: only where this host holds the lease, or no repo
    arbitrates one, as the holder's own timer speaks for the others."""
    from steward import lease  # which imports the cache, which imports what imports this module

    offline = False
    try:
        lease.hold(root, environ, reconcile=False)
    except lease.Unheld:
        return None
    except dispatch.Refused:  # origin cannot be read (offline, no credentials here): the log's lease decides
        offline = True
    connection = cache.refresh(root)
    try:
        if offline and not lease.holds(lease.logged(connection), events.host_id(root, environ, create=True)):
            return None
        return connection.execute("SELECT started_at, last_beat FROM monitors").fetchall(), unacknowledged(
            root, connection
        )
    finally:
        connection.close()


def _why(root: Path, moment: datetime.datetime, monitors: list, waiting: str | None) -> str | None:
    """Why the coordinator of `root` looks down at `moment`, or None: no watcher has beaten for DOWN, which
    catches a root that ended (an Orca restart, a closed terminal), as its watchers end with it, or an inbox
    entry (a lane's report) has waited that long unacknowledged, which catches a root whose process lives but
    cannot act (a usage limit, a sign-in), as its watchers still beat. An entry waits from the later of its
    logging and the start of the watchers beating now, which a root's restart resets (#540), as no root could
    act on it before: a backlog that built while none ran is the new root's to drain. A moment later than
    `moment` was written before the clock was set back, so it shows nothing of now."""
    now, since = clock.iso(moment), clock.iso(moment - datetime.timedelta(seconds=DOWN))

    def seen(at: str | None) -> str:
        return at if at and at <= now else ""

    started = [seen(row["started_at"]) for row in monitors if seen(row["last_beat"]) >= since]
    if not started:
        return f"no watcher has beaten for {clock.span(DOWN)}"
    if waiting and max(seen(waiting), min(started)) < since:
        zone = zoneinfo.ZoneInfo(load(root).timezone)
        return f"an inbox entry has waited unacknowledged since {log.local(waiting, zone)}"
    return None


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
    with contextlib.suppress(dispatch.Refused):  # where no user manager answers, so it cannot be told
        if sys.platform != "darwin" and (files := alarm.placed()):
            why = alarm.fault(files)
            check("alarm", "WARN" if why else "OK", Written(why or "its timer runs and can notify"))

    project = config = root = None
    launches: dict[str, dict] = {}  # read once: the role, its worktree, the Runs and the worktree checks
    try:
        resolution = resolve(flag, environ, cwd)
        root = resolution.root
        project = {"root": str(root), "source": resolution.source}
        launches = lanes.records(root)
        config = load(root)
        check("project", "OK", f"{root} (from {resolution.source})")
        for key in config.unknown_keys:
            check("project", "WARN", "project.toml: unknown key ", Written(key))
    except (ProjectError, ConfigError) as error:
        check("project", "FAIL", *dispatch.parts(error))

    role, lane, why = environment.role(environ, cwd, root, launches)
    # Where this process's Orca terminal must be: its lane's recorded worktree, else the project root.
    at = lanes.worktrees(launches).get(lane) if role == "lane" else config.root if config else None
    in_terminal, terminal = orca.in_terminal(environ, at)
    # Doctor checks what this caller's own commands use. A lane's use the backend it started on, which its
    # launch record holds (read without the cache, as the role is), whatever dispatch.backend says now, and
    # write nothing once it is retired or without a record, as the write gate refuses them then; only the
    # coordinator starts lanes and pulls the inbox, which reads the Run its live Orca lanes report to, under
    # any backend. A caller of unknown role does neither, and none of its commands use Orca.
    refused = None
    if role == "lane":
        launch, refused = lanes.write_gate(root, lane) if root else (None, None)
        chosen, reason = (
            (launch["backend"], (Written(lane), " started on it"))
            if launch
            else ("plain", ("no launch record of ", Written(lane), " here"))
        )
    else:
        chosen, reason = environment.backend(config.backend if config else "auto", (in_terminal, terminal))
    coordinator = config is not None and role == "coordinator"
    runs = lanes.orca_runs(launches, kept(root)) if coordinator else {}
    uses = chosen == "orca" and role != "unknown" and not refused
    needs_orca = uses or bool(runs)
    cli = orca.cli(environ)
    version = orca.version(environ)
    workers = orca.probe(environ)
    reachable = workers is not None
    check("orca.cli", *_orca_cli(cli, version, needs_orca))
    check("orca.reachable", "FAIL" if needs_orca and not reachable else "OK", "yes" if reachable else "no")
    check("orca.in_terminal", "OK", f"{'yes' if in_terminal else 'no'} (", *terminal, ")")
    if reachable:
        status, *detail = _contract(workers, environ if in_terminal else None)
        check("orca.contract", "WARN" if status == "FAIL" and not needs_orca else status, *detail)
    if coordinator and chosen == "orca" and reachable:  # the Run `lane start` binds; a lane has its own
        check("orca.run", *_orca_run(environ))
    if coordinator and chosen == "orca" and config.agent == "claude":  # what `lane start` refuses past (#572)
        warned = bypass_unaccepted(environ)
        accepted = (
            "the owner accepted Claude's Bypass Permissions warning, so an Orca lane's Claude starts past it"
        )
        check("claude.bypass", "FAIL" if warned else "OK", warned or accepted)
    agent = environment.agent(environ)
    check("agent", "OK", agent)
    if config:
        check("secret", *_secret(config))
        check("secret.keyring", *secret.autonomy(config, environ))
        check("secret.agent", *secret.agent(config))
        for status, *detail in _scan(config.root, launches):
            check("secret.scan", status, *detail)
    status = "WARN" if role == "unknown" else "FAIL" if refused else "OK"
    check("role", status, f"{role} (", *why, ")", *(("; ", *refused) if refused else ()))
    if config and git and role != "lane":  # whether Orca can host the coordinator, which `init` fixes
        check("root.repo", *_root_repo(config.root))
    if config and role != "lane":  # the root's sync and its memory, which only the coordinator writes (§6.4)
        unsynced = _sync(config.root, environ)
        for detail in unsynced:
            check("sync", "FAIL", *detail)
        if not unsynced:
            check("sync", "OK", f"{config.root} syncs through {syncrules.projects(environ)}")
        repos = {repo.name for repo in config.repos}
        for status, detail in _memory(config.root, environ, synced=not unsynced, repos=repos):
            check("memory", status, detail)
        for copy in sorted(events.log_dir(config.root).rglob("*")):  # whose events no view reads (#496)
            if syncrules.copied(PurePosixPath(*copy.relative_to(config.root).parts), repos):
                check("log", "FAIL", *syncrules.merge(copy))
        check("root.guard", *_root_guard(config.root))
    if config:
        check("local", *_local(config.root))
        if ahead := _ahead(config.root, environ):
            check("clock", "WARN", *ahead)
    if coordinator:  # an owner-side command, so it makes the host id where it is missing
        for status, *detail in _host_id(config.root, environ):
            check("host-id", status, *detail)
    if coordinator:  # what the coordinator's dispatch, merge checks and watchers need (DESIGN §6.2)
        check("lease", *_lease(config, environ))
    if coordinator:  # what `lane start` refuses past
        check("lanes", *_budget(config, environ))
    # What a Codex root gets none of, as it says (#649), shown while the root's agent is codex (`_root_agent`)
    if coordinator and (unread := owner_config(environ)[1]):
        try:
            codex = _root_agent(config.root, config.agent)[1] == "codex"
        except log.ERRORS:  # which root runs is unread, as the `watchers` line says, so the warning stands
            codex = True
        if codex:
            check("codex.owner", "WARN", *unread)
    if coordinator:  # every lane's worktree, and the Orca registrations, which only the coordinator writes
        for missing in _missing_worktrees(launches):
            check("lane.worktree", "FAIL", missing)
        for left in _agent_leftovers(config.root, launches, environ):
            check("lane.tmp", "WARN", *left)
        for left in _unlive_folders(config.root):
            check("lane.folder", "WARN", *left)
        why = plain.unlistenable(plain.server(config.root))
        if why and chosen == "plain" and plain.tmux(environ):  # what `plain.spawn` refuses
            check("tmux.server", "FAIL", why, "; until then, `lane start` refuses")
    if coordinator and reachable:
        init = f"run `steward init {quoted(config.root)}`"
        check("orca.project", *_orca_repo(config.root, config.root, environ, init, config.primary_slug))
        for source in clones(config):
            check(
                "orca.repo",
                *_orca_repo(
                    config.root, source, environ, "once that is fixed, `steward doctor` registers it"
                ),
            )
    if coordinator:
        for status, *detail in _moved(config, environ, reachable):
            check("moved", status, *detail)
    if uses:
        fails = "its own commands fail" if role == "lane" else "`lane start` refuses (never plain)"
        then = "Orca answers" if reachable else f"Orca does not answer, so {fails}"
    elif runs:
        then = "`lane start` does not need Orca, the inbox does"
    else:
        idle = "it writes nothing" if refused else "this caller starts no lane"
        then = (f"{idle}, so " if chosen == "orca" else "") + "Orca is not needed"
        then += ", though it answers" if reachable else ""
    check("backend", "FAIL" if uses and not reachable else "OK", f"{chosen} (", *reason, f"); {then}")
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
        check("inbox", *_inbox(runs, environ, reachable))
        inbox = {"chosen": "orca" if runs else "log", "reason": checks[-1]["detail"]}
        check("watchers", *_watchers(config.root, config.agent, environ))
        check("owner.requests", *_requests(config.root))

    return {
        "ok": all(check["status"] != "FAIL" for check in checks),
        "checks": checks,
        "python": platform.python_version(),
        "git": git and log.recordable(Written(git)),  # as the checks show what others said
        "project": project,
        "orca": {
            "cli": cli and log.recordable(Written(cli)),
            "version": version and log.recordable(Written(version)),
            "reachable": reachable,
            "in_terminal": in_terminal,
        },
        "agent": agent,
        "role": role,
        "backend": {"chosen": chosen, "reason": log.recordable(*reason)},  # as the check shows it
        "inbox": inbox,
    }


def _orca_cli(cli: str | None, version: str | None, needed: bool) -> tuple[str, ...]:
    """Where the Orca CLI is and which Orca it runs: a WARN naming the version to re-prove unless it is the
    one steward was proven on (`orca.PROVEN`, #546)."""
    if not cli:
        return "FAIL" if needed else "OK", "not found"
    if version == orca.PROVEN:
        return "OK", Written(cli), f", Orca {version}"
    proven = f"; steward was proven on Orca {orca.PROVEN}: re-prove it on "
    if version is None:
        return "WARN", Written(cli), ", Orca's version unknown (`--version` said none)", proven, "this Orca"
    return "WARN", Written(cli), ", Orca ", Written(version), proven, Written(version)


def _contract(workers: dict, environ: dict[str, str] | None) -> tuple[str, ...]:
    """Whether the installed Orca's output still has the fields steward reads: the `worker-list` the probe
    returned, and in an Orca terminal every message of the caller's mailbox (`check --all`, which marks
    none read). An empty sample proves nothing about its fields, but it is a root's normal state (no lane
    yet, every message pulled), nothing to act on, so it is OK and says so (#580)."""
    try:
        unchecked = [] if orca.read_workers(workers) else ["worker-list has no workers"]
        if environ is not None and not orca.messages(environ):
            unchecked.append("check --all has no messages")
    except orca.OrcaError as error:
        return "FAIL", *said(error)
    if unchecked:
        return "OK", f"{' and '.join(unchecked)}, so their fields are unchecked until there are some"
    return "OK", "worker-list" + (" and check" if environ is not None else "")


def _inbox(runs: dict[str, list[str]], environ: dict[str, str], reachable: bool) -> tuple[str, ...]:
    """What the inbox pull reads: of the Runs live Orca lanes recorded and those it keeps
    (`lanes.orca_runs`), the one this terminal coordinates (`run-current`), as Orca gives a Run only to its
    coordinator's terminal; for each other one, why not (`cannot_pull`). A Run is named with its live lanes
    only, so the line stays one readable line however many lanes it had (#149)."""
    if not runs:
        return "OK", "log (no live Orca lane and no kept Run, so no Orca Run to pull)"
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


def _root_agent(root: Path, agent: str) -> tuple[dict | None, str]:
    """This host's root on record while it runs (`watch.armed`), and the root's agent: that root's, else
    `agent`, the one `steward root` starts (`dispatch.agent`), never the caller's, as doctor may run in a
    plain shell (#582)."""
    last = watch.armed(root)
    return last, last["agent"] if last else agent


def _watchers(root: Path, agent: str, environ: dict[str, str]) -> tuple[str, ...]:
    """Which of the watchers that wake the coordinator run on this host, by the lock `steward now` reads, all
    of them detached, as `steward root` and `steward adopt` arm them (`watch.arm`), and for a Claude root
    whether its relay runs. One that waits for its lock or the lease holds it, so only one that stopped is
    named. With no root on record that runs (none yet, or a session `steward root` did not start), the session
    that is to coordinate arms them itself by `steward adopt` (#593). A Claude root's relay arms each that
    stopped as it starts (`watch.claude_root`), so a re-arm of the relay, which the root runs itself, is the
    remedy; a Codex root runs no `inbox` (C1) and no relay, as Orca's nudge wakes it (C5), and arms each that
    stopped by `steward adopt`. While `watch.away` says why, neither does. The root's agent: `_root_agent`."""
    try:
        last, runs = _root_agent(root, agent)
        codex = runs == "codex"
        names = [name for name in watch.instances(root) if not (codex and name == "inbox")]
        stopped = [name for name in names if not watch.running(root, name)]
        relayed = codex or watch.relaying(root)
        away = watch.away(root, environ) if stopped and last else None
    except log.ERRORS as error:  # a `local/` that loops or that this user cannot read, say
        return "WARN", *dispatch.parts(error)
    said = [f"not running: {', '.join(stopped)}"] if stopped else []
    if stopped and not last:
        said.append(
            "no root on record runs on this host, so nothing arms them: the session at the root that is to"
            " coordinate runs `steward adopt`, or the owner starts one with `steward root`"
        )
    elif away:
        said.append(away)
    elif codex and stopped:
        said.append("`steward adopt` arms each, run by the root in its Orca terminal")
    elif not relayed:
        arm = "no relay runs; arm it as your one Monitor (`steward watch relay`)"
        said.append(arm + (", which arms each" if stopped else ""))
    elif stopped:
        said.append(
            "the relay arms each as it starts: stop its Monitor and arm it again (`steward watch relay`)"
        )
    if said:
        return "WARN", "; ".join(said)
    return "OK", f"{', '.join(names)} run detached" + ("" if codex else "; the relay runs")


def _budget(config: Config, environ: dict[str, str]) -> tuple[str, ...]:
    """The lane slots in use and the host's memory limit (`now.budget`), warned of while `lane start`
    refuses."""
    try:
        with contextlib.closing(cache.refresh(config.root)) as connection:
            shown, refused = now.budget(config, connection, environ)
    except log.ERRORS as error:  # a cache this user cannot write, say
        return "WARN", *dispatch.parts(error)
    if refused:
        return "WARN", f"{'; '.join(shown)}; so `lane start` refuses: {'; '.join(refused)}"
    return "OK", "; ".join(shown)


def _requests(root: Path) -> tuple[str, ...]:
    """The owner requests root has not resolved, each to repeat to the owner until it is (#448)."""
    if not (found := expect.open_requests(root)):
        return "OK", "none open"
    named = "; ".join(f"{each['id']}: {each['need']}" for each in found)
    return "WARN", f"{len(found)} open ({named}); relay each step to the owner until `steward owner resolve`"


def _root_repo(root: Path) -> tuple[str, ...]:
    """Whether the project root is the local git repository Orca hosts the coordinator in (decision 22): a
    repository of its own that `steward init` made, so it holds no code and has a commit for Orca to check
    out, with no remote and a `.git` no Syncthing folder syncs, since it stays on this machine (§6.3). A
    remote's remedy is words, never a command: git writes a config through a link, a `.git` file or a
    `commondir`, which a lane may have made (§6.5), and a name may hold what no printed command can."""
    init = f"run `steward init {quoted(root)}`"
    if not (root / ".git").exists():  # none at all, or the working tree of a directory above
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
    if step := ignorefile.synced(root / ".git"):
        problems.append((f"a Syncthing folder may sync {root / '.git'}; {step}",))
    if problems:
        return "WARN", *lanecmd._joined(problems)
    return "OK", f"{root} is a local git repository: steward's commit, no remote, its .git unsynced"


def _sync(root: Path, environ: dict[str, str]) -> list[tuple[str, ...]]:
    """Why the root syncs to no other machine, each reason as a line's parts; none when it does (DESIGN §6.3):
    `~/Projects/.stignore` must hold steward's block as init writes it now (`syncplan.planned`), but for a
    line of a path that is gone (`syncblock.current`), the root must sync correctly through ~/Projects
    (`syncshare.unsynced`, the predicate init and resume decide by too), and then the Syncthing folder that
    holds it (`handoff._folder`, which also refuses one paused or sending nothing) must load that `.stignore`,
    in Syncthing's own words where it cannot, and be shared with another device (`handoff._peers`). Each fix
    is named; `steward init` writes the block and makes the folder."""
    projects, init = syncrules.projects(environ), f"run `steward init {quoted(root)}`"
    found: list[tuple[str, ...]] = []
    try:
        path = projects / ".stignore"
        roots, kept, text = syncplan.planned(projects, root)
        if syncblock.current(path, kept, text):
            text = kept  # what the root syncs by, the line of a path that is gone too
        else:
            found.append((f"{path} lacks steward's block as steward writes it now; {init}",))
        folders = syncthing.rest(environ, "/rest/config/folders")
        index = syncshare.indexed(environ, projects, folders)
        reasons = syncshare.unsynced(projects, root, (roots, kept, text), folders, index, init)
        found += reasons
        if not reasons:  # so the folder that holds the root is ~/Projects
            folder = handoff._folder(root, environ)[1]
            # Read anew from disk, where the folder's own state says so only after its next scan
            if said := syncthing.rest(environ, "/rest/db/ignores", folder=folder["id"])["error"]:
                unloaded = Marked(
                    (
                        f"Syncthing cannot load {path}, so it stops folder {folder['id']} at its next scan "
                        "and syncs nothing of it; correct what Syncthing names",
                    )
                )
                found.append(unloaded.marked("Syncthing said", Written(said)))
            if not handoff._peers(environ, folder):
                found.append(
                    (
                        f"Syncthing folder {folder['id']} ({projects}) is shared with no other device, so it "
                        "syncs nowhere; pair the other machine and share the folder with it",
                    )
                )
    except syncthing.SHAPE:
        found.append((syncthing.UNREAD,))
    except dispatch.Refused as error:
        found.append(dispatch.parts(error))
    return found


def _root_guard(root: Path) -> tuple[str, ...]:
    """Whether the root's own files keep a coordinator session there, of either agent, from asking the owner
    interactively, and let a Codex coordinate (`init.guard_root`, #448, #593): a root made before that lacks
    it until init or resume writes it."""
    if unguarded := [said for guarded, said in guard_root(root, write=False).values() if not guarded]:
        return "WARN", "; ".join(unguarded)
    return "OK", "no coordinator session at the root can ask the owner interactively"


def _memory(root: Path, environ: dict[str, str], synced: bool, repos: set[str]) -> list[tuple[str, str]]:
    """Whether Claude's memory path for the root leads to the root's `memory/` (`memory.link_memory`), and
    whether that syncs (`_sync`'s answer, `synced`), each of Claude's overrides that moves its memory away
    from that path, so it is not shared, each folder of a machine's own notes that init moved into `memory/`,
    and each Syncthing conflict copy there, by resume's test (`syncrules.copied`) of a root whose `[[repos]]`
    are named `repos` (§6.3)."""
    shared, link = root / "memory", claude_memory(root, environ)
    init, path = f"run `steward init {quoted(root)}`", f"Claude's memory path {link}"
    overrides = [("WARN", warning) for warning in memory_overrides(root, environ)]
    unmerged = re.compile(UNMERGED.format(host=events.HOST_ID.pattern, day=r"\d{4}-\d{2}-\d{2}"))
    if events.same(link, shared) and shared.is_dir() and not synced:
        found = "WARN", f"{link} leads to {shared}, which syncs to no other machine, as the sync line says"
    elif events.same(link, shared) and shared.is_dir():
        found = "OK", f"{link} leads to {shared}"
    elif events.same(link, shared):  # a link to a memory/ that is gone compares equal by its parent
        found = "WARN", f"{path} leads to {shared}, which is no directory; {init}, which makes it"
    elif not os.path.lexists(link):
        found = "WARN", f"{path} is missing; {init}, which links it to {shared}"
    elif link.is_dir() and not link.is_symlink():
        found = "WARN", f"{path} is a directory of its own; {init}, which moves its notes into {shared}"
    else:
        found = "WARN", f"{path} does not lead to {shared}; move its notes there and remove it, then {init}"
    return [
        *([] if overrides and found[0] == "OK" else [found]),  # an override leaves the link unused
        *overrides,
        *(
            ("WARN", f"{folder} holds notes init moved aside: merge them into {shared}, then delete it")
            for folder in sorted(shared.glob("unmerged-*"))
            if unmerged.fullmatch(folder.name)
        ),
        *(
            ("WARN", f"{copy} is a Syncthing conflict copy: merge what it adds into its note, then delete it")
            for copy in sorted(shared.rglob("*"))
            if syncrules.copied(PurePosixPath(*copy.relative_to(root).parts), repos)
        ),
    ]


def _local(root: Path) -> tuple[str, str]:
    """Where this host keeps the project's runtime data (DESIGN §5), which never syncs (§6.3)."""
    local = root / "local"
    if step := ignorefile.synced(local):
        return "WARN", f"a Syncthing folder may sync {local}; {step}"
    return "OK", f"{local}: lane worktrees, logs, locks and launch records, watcher state, the cache"


def _host_id(root: Path, environ: dict[str, str]) -> list[tuple[str, ...]]:
    """This host's id (`events.host_id`), and the old file beside the registry once every registered root has
    its own, which reads as a host id, so none still adopts it. A root that cannot be read (a directory the
    owner cannot search, a stale mount) keeps it, and says so."""
    try:
        found = [("OK", events.host_id(root, environ, create=True))]
    except (events.EventError, OSError) as error:
        found = [("FAIL", *dispatch.parts(error))]
    old = registry_path(environ).with_name("host-id")
    if not os.path.lexists(old):
        return found
    try:
        roots = registered(environ)
    except ProjectError:  # a registry steward cannot read, which `steward init` names
        return found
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


def _ahead(root: Path, environ: dict[str, str]) -> tuple[str, ...] | None:
    """The detail of a WARN when the newest clock of the logs runs more than clock.AHEAD past this host's wall
    clock, so steward skips its line (`events.accepted`): most likely, this host's clock is behind. None when
    no clock does, or none it can read: a log doctor cannot read is the scan's WARN (`_scan`)."""
    try:
        highest, _, where = events.latest(root, environ, bounded=False)
    except OSError:
        return None
    now = clock.now(environ)
    if highest is None or highest.wall <= clock.millis(now) + clock.AHEAD:
        return None
    path, offset = where
    return (
        f"line {events.line_number(root, path, offset)} of ",
        Written(str(path)),
        f" has the clock {highest}, more than a day past this host's {clock.iso(now)}, so steward skips it"
        " and every line as far ahead until this host's clock is within a day of it: this host's clock is"
        " most likely behind, so sync it (NTP, for example `timedatectl set-ntp true`), and steward reads"
        " them; if it is right, no host wrote that line, so remove it",
    )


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


def _scan(root: Path, launches: dict[str, dict]) -> list[tuple[str, ...]]:
    """Each stored text that holds a secret-shaped string, by its path and the pattern alone, read as its
    writer's scrub read it (`_scanned`): each day file of the event log and each blob, which every write of
    steward's refuses one in (`scrub.check`), so it came from outside steward; and each lane's `<lane>.log`,
    its agent's output. And each file a `secret get --to-file` of this host made that is still there, by
    this host's record of them in `local/` alone (`secret.left`), never a path a lane may write into the log
    (#451). A file is read again only once it or the scrub's patterns changed since the last scan (SCANNED),
    whose entries are untrusted: one without every key is dropped, and its file read again. A place that
    cannot be read is a WARN by its path."""
    local = events.local_dir(root)
    entries = events.stored(local / SCANNED, [SCAN], top=local) or []
    memo = {entry["path"]: entry for entry in entries if entry.keys() >= SCAN.keys()}
    found, kept = [], []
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
    # Whether each file's text is JSON (`_scanned`): a day file's and a Codex lane's log are by construction,
    # and a blob's (None) by its first byte
    codex = {f"{lane}.log" for lane, launch in launches.items() if launch.get("agent") == "codex"}
    files = [
        *((day, made, True) for day in logs),
        *((blob, made, None) for blob in stored),
        *((tee, agents, tee.name in codex) for tee in printed),
    ]
    for path, why, decoded in files:
        try:
            status = os.lstat(path)  # before the read, so a write after it is read at the next scan
            key = {"path": str(path), "size": status.st_size}
            key.update(mtime=status.st_mtime_ns, inode=status.st_ino, scrub=version)
            entry = memo.get(str(path), {})
            if any(entry.get(name) != value for name, value in key.items()):
                content = events.contents(path)
                entry = {**key, "found": _scanned(content, decoded)}
        except OSError as error:
            found.append(
                ("WARN", f"{path} cannot be scanned for secrets: {getattr(error, 'strerror', None) or error}")
            )
            continue
        kept.append(entry)
        if entry.get("found"):
            rotate = "rotate that secret, and remove it there"
            found.append(("FAIL", f"{path} holds a secret-shaped string ({entry['found']}), {why}: {rotate}"))
    with contextlib.suppress(OSError):  # a local/ this caller cannot write scans again next time
        events.replace(local / SCANNED, json.dumps(kept), top=local)
    remove = "`steward secret get --to-file` wrote this file, still there: remove it once its command is done"
    found += [("WARN", *Marked((remove,)).marked("The file", Written(file))) for file in secret.left(root)]
    scanned = f"{len(logs)} day files of the log, {len(stored)} blobs and {len(printed)} lane logs"
    return found or [("OK", f"no secret-shaped string in {scanned}, and no file `secret get --to-file` left")]


def _scanned(content: bytes, decoded: bool | None) -> str | None:
    """What the scan finds in a file's `content`: the first secret pattern that any view of it shows, through
    the write path's `scrub.found`: the text as stored, and in JSON text (`decoded`) the text with each JSON
    escape read as the character it stands for, as its writer's scrub read its strings. That view also reads
    a line cut short and every value of a duplicate key, and walks no parse, so no depth stops it. A blob
    (`decoded` None) is JSON text when its first byte past JSON whitespace opens an array or an object, as a
    moved field's that is no text does: every blob that parses as one, and a text that only starts like one,
    told without building a parse."""
    views = [content]
    # A lone surrogate's escape stands for no UTF-8 character, so its bytes stay its own
    if decoded or (decoded is None and re.match(rb"[ \t\n\r]*+[{[]", content)):
        views.append(
            scrub.replaced(
                ESCAPE, content, lambda each: json.loads(b'"%s"' % each[0]).encode(errors="surrogatepass")
            )
        )
    return next(filter(None, map(scrub.found, views)), None)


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
    making it, and has no work there to lose, nor has one a removal of steward's took (`removing`). One
    steward cannot look up may still be there, so it is not called missing."""

    def gone(worktree: str) -> bool:
        try:
            os.stat(worktree)
        except OSError as error:
            return isinstance(error, (FileNotFoundError, NotADirectoryError))
        return False

    return [
        f"{lane}'s worktree {launch['worktree']} is missing, and with it any work no remote has; "
        f"once that is accounted for, run `steward lane retire {lane}`"
        for lane, launch in launches.items()
        if launch.get("worktree")
        and launch.get("launched", True)
        and not launch.get("retired")
        and not launch.get("removing")
        and gone(launch["worktree"])
    ]


def _agent_leftovers(root: Path, launches: dict[str, dict], environ: dict[str, str]) -> list[tuple[str, ...]]:
    """Each live plain lane whose start launched its agent (`launched`) with no temporary directory of its own
    inside the root, by what its record shows (`tmp_own`): its start found the root too deep for one
    (`plain.TMP_MOST`) or could not make it, or a steward before #427 started it, with what it uses instead
    once a spawn recorded that; and
    each lane this host retired, or stopped once a removal of steward's took its worktree (`removing`), whose
    agent's temporary directory (`dispatch.agent_tmp`) or a scratchpad of its sessions'
    (`dispatch.scratchpads`) is still there, as a retire before #427 or #589 or one that could not delete all
    of it left it, with the retire that removes it, or why steward cannot tell."""
    found: list[tuple[str, ...]] = []
    for lane, launch in launches.items():
        gone = launch.get("retired") or (launch.get("removing") and not os.path.lexists(launch["worktree"]))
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
            said = f"{lane}'s agent has no temporary directory inside the root, as {why}: "
            found.append((said, f"it uses its default{uses}"))
        state = "retired" if launch.get("retired") else "stopped, its worktree removed"
        for tmp in dispatch.agent_tmp(launch, environ) if gone else ():
            try:
                held = [*dispatch.scratchpads(tmp, environ), tmp]
            except dispatch.Refusal as refused:
                if not os.path.lexists(tmp):  # else the retire named below says it, unless it can clear it
                    found.append((f"{lane} is {state}, but ", *refused.args))
                held = [tmp]
            found += [
                (
                    f"{lane} is {state}, but its agent's temporary directory {path} is still there: make it ",
                    f"deletable, then run `steward lane retire {lane}`, which removes it",
                )
                for path in held
                if os.path.lexists(path)
            ]
    return found


def _unlive_folders(root: Path) -> list[tuple[str, ...]]:
    """Each folder in `local/worktrees/` of no live lane, with what it takes on disk and the step that frees
    it (#687): a settled or stopped lane's, or one the log calls running that steward's own liveness test
    finds nothing of (`lanes._lives`, #694), whose retire removes it once its work is pushed or says what it
    keeps; or any other, whose work steward cannot tell, as no git of steward's runs in a tree a lane wrote
    (`lane_git`), a retired lane's too: its retire left nothing there, so the folder was made again after it.
    Never one a process works in (its working directory) or whose lane's lock is held, as a start holds it
    until its agent works there (`lanes._lives`), nor a link. A tree Orca moved aside to delete is its lane's,
    by its name and identity together (`orcabackend.restored`), only when no other lane's record has both, as
    a filesystem may give a freed inode to another lane's tree. The records are read after the folders are
    listed: a start writes its record before it makes its tree, so a lane starting meanwhile is never taken
    for unrecorded."""
    try:
        folders = sorted(
            Path(entry.path)
            for entry in os.scandir(dispatch.worktrees_dir(root))
            if entry.is_dir(follow_symlinks=False)
        )
        with contextlib.closing(cache.refresh(root)) as connection:
            statuses = dict(connection.execute("SELECT id, status FROM lanes").fetchall())
        launches = lanes.records(root)
    except FileNotFoundError:
        return []
    except log.ERRORS as error:  # a `local/` or cache this user cannot read, say
        return [dispatch.parts(error)]
    found: list[tuple[str, ...]] = []
    for folder in folders:
        identity = orcabackend._identity(folder)
        owners = [
            lane
            for lane, launch in launches.items()
            if identity
            and launch.get("identity") == identity
            and orcabackend.moved_aside(Path(launch["worktree"]), folder.name)
        ]
        lane = owners[0] if len(owners) == 1 else folder.name  # `.orca-trash` names no lane
        try:  # what steward cannot read counts as live, as in `lanes._lives`
            if (lanes.NAME.fullmatch(lane) and lanes.held(root, lane)) or process.inside(str(folder))[0]:
                continue
        except (OSError, dispatch.Refused):
            continue
        launch, status = launches.get(lane), statuses.get(lane)
        if launch and not launch.get("retired"):
            if status in lanes.TERMINAL:
                state = f"is {status}"
            elif status in ("starting", "running") and not lanes._lives(root, lane):  # a reboot or kill, say
                state = f"is {status} by the log, but nothing of it runs (no lock, supervisor or process)"
            else:
                continue
            said = f"{lane} {state}, and its worktree {folder} takes {dispatch.disk_use(folder)}; run "
            step = f"`steward lane retire {lane}`, which removes it once its work is pushed, or says why not"
            found.append((said, step))
            continue
        if status is None or status in lanes.TERMINAL:  # one with no readable record may still run
            said = (
                f"a folder in {folder.parent} that no launch record on this host names takes "
                f"{dispatch.disk_use(folder)}; steward cannot tell whether it holds work, so remove it only "
                "once its commits and changes are known to be saved, checked from its source repository and "
                "never by git inside the folder: " + dispatch.removal(["the folder named below"])
            )
            found.append(Marked((said,)).marked("The folder", Written(folder.name)))
    return found


def _orca_repo(
    root: Path, path: Path, environ: dict[str, str], fix: str, slug: str | None = None
) -> tuple[str, ...]:
    """Whether Orca has the repository at `path`, the root as the coordinator's project or a clone as a
    lane-source repo; a missing one is registered here, as `init` does (decision 22). A clone Orca had keeps
    its setting: doctor only names one that hides the lane worktrees."""
    try:
        outcome = orca.ensure_repo(environ, root, path, slug=slug)
    except orca.OrcaError as error:
        return "WARN", *said(error).then("; ", fix)
    except (dispatch.Refusal, OSError) as error:  # the lock it takes (`orca._alone`), steward's cause first
        return "WARN", *dispatch.parts(error)
    if outcome == "hidden":
        shows = f"`steward init {quoted(root)}` shows them"
        return "WARN", f"{path} hides its lane worktrees in Orca; {shows}"
    return "OK", f"{path}, registered now" if outcome == "added" else str(path)


def _moved(project: Config, environ: dict[str, str], reachable: bool) -> list[tuple[str, ...]]:
    """What still leads to the path the root moved from (`moved_from`), each with the step that clears it:
    the Syncthing folders paused for the move, which stay so until `steward init`, run only after the `mv`
    but to abandon the move, as it resumes them with the block on the old path; its registration, Claude's
    project directory of the root or of a clone there, and a git directory
    of steward's that leads into it, which `steward init` clears (`move.finish`); and each Orca repo there,
    which only the owner can remove. One that cannot be looked at is named, never read as nothing left."""
    root = project.root
    init = f"run `steward init {quoted(root)}`"
    try:
        old, recorded, folders = moved_from(root), move_record(root), move.paused(root)
    except OSError as error:
        return [("FAIL", f"{events.local_dir(root) / MOVED} cannot be read: ", *dispatch.parts(error))]
    finish = init
    if recorded == root:  # not moved yet: an init now resumes them with the block on this path
        finish = f"do the `mv` first, then run `steward init` at the new path; only to abandon it, {init}"
    left = [f"Syncthing folders {', '.join(folders)} are paused for the move; {finish}"] if folders else []
    if old is None:
        return [("FAIL", detail) for detail in left]
    try:
        if any(events.real(at) == events.real(old) for at in registered(environ)):
            left.append(f"{old} is still registered; {init}")
    except ProjectError as error:
        unread = f"steward cannot tell whether {old} is still registered: "
        return [*(("FAIL", detail) for detail in left), ("FAIL", unread, *dispatch.parts(error))]
    left += [
        f"Claude's project directory {gone} is still keyed by {old}; {init}, which moves it to {new}"
        for gone, new in claude_dirs(old, root, project, environ)
    ]
    left += [f"{own} leads into {old}; {init}, which removes it" for own in own_gits(root, old)]
    failing = [("FAIL", detail) for detail in left]
    unknown = f"so Orca may still have a repo of {old}"
    try:
        orca_left = orca.repos_under(environ, old) if reachable else []
    except orca.OrcaError as error:
        return [*failing, ("WARN", *said(error).then(f"; {unknown}"))]
    if not reachable and orca.cli(environ):
        return [*failing, ("WARN", f"Orca does not answer, {unknown}; run this again once it does")]
    return [
        *failing,
        *(
            ("FAIL", f"Orca still has {path}, of {old}, where the root was; {ORCA_REMOVE}")
            for path in orca_left
        ),
    ] or [("OK", f"{root} moved from {old}; nothing here leads there")]


def _orca_run(environ: dict[str, str]) -> tuple[str, ...]:
    """The coordinator's Run, which `lane start` reads the same way and creates and binds when none is. No
    failure to read it is fixed by binding one (`run-create` would rebind a bound one), so each names its own
    fix."""
    try:
        run = orca.current_run(environ)
    except orca.ContractError as error:
        unread = (
            f": this Orca answers in a shape steward does not read (it reads Orca {orca.PROVEN}'s), so "
            "`lane start` refuses too; run that Orca, or a steward that reads this one"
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
