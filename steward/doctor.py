"""`steward doctor`: the environment and project checks, each OK, WARN or FAIL (DESIGN §2), in the order it
shows them. A check of a line or two sits in `diagnose`; each larger one sits with the others of what it
checks: the tools steward runs (`doctortools`), the root's setup (`doctorsetup`), secrets (`doctorsecrets`),
the lanes' folders (`doctorlanes`) and the coordinator on this host (`doctorcoordinator`)."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import platform
import sys
from pathlib import Path, PurePosixPath

from steward import (
    alarm,
    doctorcoordinator,
    doctorlanes,
    doctorsecrets,
    doctorsetup,
    doctortools,
    environment,
    eventread,
    lanerecord,
    log,
    orca,
    orcacoordinator,
    plaintmux,
    refusals,
    secretclient,
    secretstart,
    syncrules,
    tooltimer,
)
from steward.claudedialogs import bypass_unaccepted
from steward.codexhome import owner_config
from steward.config import DEFAULT_BACKEND, ConfigError, load
from steward.inbox import kept
from steward.init import init_step
from steward.project import ProjectError, resolve, working_dir
from steward.refusals import Written
from steward.repositories import clones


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


def diagnose(flag: str | None, environ: dict[str, str], cwd: Path) -> dict:
    checks = []

    def check(name: str, status: str, *detail: str) -> None:
        """A check whose detail is its parts as `log.recordable` shows them: what git, Orca, a lane's
        environment or project.toml said is `Written`, withheld when it holds a secret, and escaped."""
        checks.append({"name": name, "status": status, "detail": log.recordable(*detail)})

    check("python", "OK", platform.python_version())
    git = doctortools.git_version()
    check("git", *doctortools.git(git))
    if git:
        check("git.heap", *doctortools.heap())
    with contextlib.suppress(refusals.Refused):  # where no user manager answers, so it cannot be told
        if sys.platform != "darwin" and (files := alarm.TIMER.placed()):
            why = alarm.fault(files)
            check("alarm", "WARN" if why else "OK", Written(why or "its timer runs and can notify"))

    project = config = root = None
    launches: dict[str, dict] = {}  # read once: the role, its worktree, the Runs and the worktree checks
    try:
        resolution = resolve(flag, environ, cwd)
        root = resolution.root
        project = {"root": str(root), "source": resolution.source}
        launches = lanerecord.records(root)
        config = load(root)
        check("project", "OK", f"{root} (from {resolution.source})")
        for key in config.unknown_keys:
            check("project", "WARN", "project.toml: unknown key ", Written(key))
    except (ProjectError, ConfigError) as error:
        check("project", "FAIL", *refusals.parts(error))

    role, lane, why = environment.role(environ, cwd, root, launches)
    # Where this process's Orca terminal must be: its lane's recorded worktree, else the project root.
    at = lanerecord.worktrees(launches).get(lane) if role == "lane" else config.root if config else None
    in_terminal, terminal = orcacoordinator.in_terminal(environ, at)
    # Doctor checks what this caller's own commands use. A lane's use the backend it started on, which its
    # launch record holds (read without the cache, as the role is), whatever dispatch.backend says now, and
    # write nothing once it is retired or without a record, as the write gate refuses them then; only the
    # coordinator starts lanes and pulls the inbox, which reads the Run its live Orca lanes report to, under
    # any backend. A caller of unknown role does neither, and none of its commands use Orca.
    refused = None
    if role == "lane":
        launch, refused = lanerecord.write_gate(root, lane) if root else (None, None)
        chosen, reason = (
            (launch["backend"], (Written(lane), " started on it"))
            if launch
            else ("plain", ("no launch record of ", Written(lane), " here"))
        )
    else:
        chosen, reason = environment.backend(
            config.backend if config else DEFAULT_BACKEND, (in_terminal, terminal)
        )
    coordinator = config is not None and role == "coordinator"
    runs = lanerecord.orca_runs(launches, kept(root)) if coordinator else {}
    uses = chosen == "orca" and role != "unknown" and not refused
    needs_orca = uses or bool(runs)
    cli = orca.cli(environ)
    version = orca.version(environ)
    workers = orca.probe(environ)
    reachable = workers is not None
    check("orca.cli", *doctortools.orca_cli(cli, version, needs_orca))
    check("orca.reachable", "FAIL" if needs_orca and not reachable else "OK", "yes" if reachable else "no")
    check("orca.in_terminal", "OK", f"{'yes' if in_terminal else 'no'} (", *terminal, ")")
    if reachable:
        status, *detail = doctortools.contract(workers, environ if in_terminal else None)
        check("orca.contract", "WARN" if status == "FAIL" and not needs_orca else status, *detail)
    if coordinator and chosen == "orca" and reachable:  # the Run `lane start` binds; a lane has its own
        check("orca.run", *doctortools.orca_run(environ))
    if coordinator and chosen == "orca" and config.agent == "claude":  # what `lane start` refuses past (#572)
        warned = bypass_unaccepted(environ)
        accepted = (
            "the owner accepted Claude's Bypass Permissions warning, so an Orca lane's Claude starts past it"
        )
        check("claude.bypass", "FAIL" if warned else "OK", warned or accepted)
    agent = environment.agent(environ)
    check("agent", "OK", agent)
    if config:
        check("secret", *doctorsecrets.secret_tool(config))
        check("secret.keyring", *secretstart.autonomy(config, environ))
        check("secret.agent", *secretclient.agent(config))
        for status, *detail in doctorsecrets.scan(config.root):
            check("secret.scan", status, *detail)
    status = "WARN" if role == "unknown" else "FAIL" if refused else "OK"
    check("role", status, f"{role} (", *why, ")", *(("; ", *refused) if refused else ()))
    if role != "lane":  # whether this host's steward stays up to date
        check("tool", *tooltimer.followed())
    if config and git and role != "lane":  # whether Orca can host the coordinator, which `init` fixes
        check("root.repo", *doctorsetup.root_repo(config.root))
    if config and role != "lane":  # the root's sync and its memory, which only the coordinator writes (§6.4)
        unsynced = doctorsetup.sync(config.root, environ)
        for detail in unsynced:
            check("sync", "FAIL", *detail)
        if not unsynced:
            check("sync", "OK", f"{config.root} syncs through {syncrules.projects(environ)}")
        repos = {repo.name for repo in config.repos}
        for status, detail in doctorsetup.memory(config.root, environ, synced=not unsynced, repos=repos):
            check("memory", status, detail)
        for copy in sorted(eventread.log_dir(config.root).rglob("*")):  # whose events no view reads (#496)
            if syncrules.copied(PurePosixPath(*copy.relative_to(config.root).parts), repos):
                check("log", "FAIL", *syncrules.merge(copy))
        check("root.guard", *doctorsetup.root_guard(config.root))
    if config:
        check("local", *doctorsetup.local(config.root))
        if ahead := doctorcoordinator.ahead(config.root, environ):
            check("clock", "WARN", *ahead)
    if coordinator:  # an owner-side command, so it makes the host id where it is missing
        for status, *detail in doctorcoordinator.host_id(config.root, environ):
            check("host-id", status, *detail)
    if coordinator:  # what the coordinator's dispatch, merge checks and watchers need (DESIGN §6.2)
        check("lease", *doctorcoordinator.lease_held(config, environ))
    if coordinator:  # what `lane start` refuses past
        check("lanes", *doctorcoordinator.budget(config, environ))
    # What a Codex root gets none of, as it says (#649), shown while the root's agent is codex
    # (`doctorcoordinator.root_agent`)
    if coordinator and (unread := owner_config(environ)[1]):
        try:
            codex = doctorcoordinator.root_agent(config.root, config.agent)[1] == "codex"
        except log.ERRORS:  # which root runs is unread, as the `watchers` line says, so the warning stands
            codex = True
        if codex:
            check("codex.owner", "WARN", *unread)
    if coordinator:  # every lane's worktree, and the Orca registrations, which only the coordinator writes
        for missing in doctorlanes.missing_worktrees(launches):
            check("lane.worktree", "FAIL", missing)
        for left in doctorlanes.unretired(config.root):
            check("lane.retire", "WARN", *left)
        for left in doctorlanes.agent_leftovers(config.root, launches, environ):
            check("lane.tmp", "WARN", *left)
        unlive = doctorlanes.unlive_folders(config.root)
        for left in (*unlive, *doctorlanes.outside_folders(launches, environ)):
            check("lane.folder", "WARN", *left)
        for left in doctorlanes.left_processes(config.root, launches):
            check("lane.process", "WARN", *left)
        why = plaintmux.unlistenable(plaintmux.server(config.root))
        if why and chosen == "plain" and plaintmux.tmux(environ):  # what `plainspawn.spawn` refuses
            check("tmux.server", "FAIL", why, "; until then, `lane start` refuses")
    if coordinator and reachable:
        check(
            "orca.project",
            *doctortools.orca_repo(
                config.root, config.root, environ, init_step(config.root), config.primary_slug
            ),
        )
        for source in clones(config):
            check(
                "orca.repo",
                *doctortools.orca_repo(
                    config.root, source, environ, "once that is fixed, `steward doctor` registers it"
                ),
            )
    if coordinator:
        for status, *detail in doctorsetup.moved(config, environ, reachable):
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
        check("inbox", *doctorcoordinator.inbox(runs, environ, reachable))
        inbox = {"chosen": "orca" if runs else "log", "reason": checks[-1]["detail"]}
        check("watchers", *doctorcoordinator.watchers(config.root, config.agent, environ))
        check("owner.requests", *doctorcoordinator.requests(config.root))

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
