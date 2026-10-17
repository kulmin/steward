"""`steward doctor`: the environment and project checks, each OK, WARN or FAIL (DESIGN §2)."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import platform
import shutil
import sqlite3
import subprocess
from pathlib import Path

from steward import dispatch, environment, lanes, orca, syncthing
from steward.config import ConfigError, load
from steward.init import made_by_steward
from steward.project import ProjectError, resolve

HELP = "check the project and the environment: Orca, agent, role and dispatch backend"


def configure(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--json", action="store_true", help="print one JSON object instead of check lines")


def run(args: argparse.Namespace) -> int:
    report = diagnose(args.project, dict(os.environ), Path.cwd())
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        for check in report["checks"]:
            print(f"{check['status']:<4}  {check['name']:<16}  {check['detail']}")
    return 0 if report["ok"] else 1


def diagnose(flag: str | None, environ: dict[str, str], cwd: Path) -> dict:
    checks = []

    def check(name: str, status: str, detail: str) -> None:
        checks.append({"name": name, "status": status, "detail": detail})

    check("python", "OK", platform.python_version())
    git = _git_version()
    check("git", "OK" if git else "FAIL", git or "git is not on PATH")

    project = config = lane = None
    try:
        resolution = resolve(flag, environ, cwd)
        project = {"root": str(resolution.root), "source": resolution.source}
        config = load(resolution.root)
        check("project", "OK", f"{resolution.root} (from {resolution.source})")
        for key in config.unknown_keys:
            check("project", "WARN", f"project.toml: unknown key {key}")
        with contextlib.suppress(OSError, sqlite3.Error):  # an unreadable cache only hides the lane
            lane = lanes.at(resolution.root, cwd, environ)
    except (ProjectError, ConfigError) as error:
        check("project", "FAIL", str(error))

    chosen, reason = environment.backend(config.backend if config else "auto", environ)
    needs_orca = chosen == "orca"
    cli = orca.cli(environ)
    workers = orca.probe(environ)
    reachable = workers is not None
    in_terminal = orca.in_terminal(environ)
    check("orca.cli", "FAIL" if needs_orca and not cli else "OK", cli or "not found")
    check("orca.reachable", "FAIL" if needs_orca and not reachable else "OK", "yes" if reachable else "no")
    check("orca.in_terminal", "OK", "yes" if in_terminal else "no")
    if reachable:
        status, detail = _contract(workers, environ if in_terminal else None)
        check("orca.contract", "WARN" if status == "FAIL" and not needs_orca else status, detail)
    agent = environment.agent(environ)
    check("agent", "OK", agent)
    role, why = environment.role(environ, cwd, config.root if config else None, lane)
    check("role", "WARN" if role == "unknown" else "OK", f"{role} ({why})")
    if config and git:
        check("root.repo", *_root_repo(config.root))
    if config and reachable:
        check("orca.project", *_orca_project(config.root, environ))
    if needs_orca:
        then = "Orca answers" if reachable else "Orca does not answer, so `lane start` refuses (never plain)"
    else:
        then = "Orca is not needed" + (", though it answers" if reachable else "")
    check("backend", "FAIL" if needs_orca and not reachable else "OK", f"{chosen} ({reason}); {then}")

    return {
        "ok": all(check["status"] != "FAIL" for check in checks),
        "checks": checks,
        "python": platform.python_version(),
        "git": git,
        "project": project,
        "orca": {"cli": cli, "reachable": reachable, "in_terminal": in_terminal},
        "agent": agent,
        "role": role,
        "backend": {"chosen": chosen, "reason": reason},
    }


def _contract(workers: dict, environ: dict[str, str] | None) -> tuple[str, str]:
    """Whether the installed Orca's output still has the fields steward reads: the `worker-list` the probe
    returned, and in an Orca terminal every message of the caller's mailbox (`check --all`, which marks
    none read). An empty sample proves nothing about its fields, so it warns."""
    try:
        unchecked = [] if orca.read_workers(workers) else ["worker-list has no workers"]
        if environ is not None and not orca.messages(environ):
            unchecked.append("check --all has no messages")
    except orca.OrcaError as error:
        return "FAIL", str(error)
    if unchecked:
        return "WARN", f"{' and '.join(unchecked)}, so their fields are unchecked"
    return "OK", "worker-list" + (" and check" if environ is not None else "")


def _root_repo(root: Path) -> tuple[str, str]:
    """Whether the project root is the local git repository Orca hosts the coordinator in (decision 22): a
    repository of its own that `steward init` made, so it holds no code and has a commit for Orca to check
    out, with no remote and a `.git` no Syncthing folder syncs, since it stays on this machine (§6.3)."""
    init = f"run `steward init {root}`"
    top = dispatch.git("rev-parse", "--show-toplevel", cwd=root, check=False)
    if Path(top) != root:  # none at all, or the working tree of a directory above
        return "WARN", f"not a git repository of its own, so Orca cannot host the coordinator here; {init}"
    problems = []
    if not made_by_steward(root):  # a code checkout's history, or none for Orca to check out
        problems.append(
            f"no `steward init` commit, so not the root's own; move {root / '.git'} away, then {init}"
        )
    for remote in dispatch.git("remote", cwd=root, check=False).split():
        problems.append(f"remote {remote}, but it stays local; run `git -C {root} remote remove {remote}`")
    if syncthing.synced(root / ".git"):
        problems.append(f"a Syncthing folder may sync {root / '.git'}; exclude it in that folder's .stignore")
    if problems:
        return "WARN", "; ".join(problems)
    return "OK", f"{root} is a local git repository: steward's commit, no remote, its .git unsynced"


def _orca_project(root: Path, environ: dict[str, str]) -> tuple[str, str]:
    """Whether Orca has the project root as the coordinator's project; a missing one is registered here, as
    `init` does (decision 22)."""
    try:
        added = orca.ensure_repo(environ, root)
    except orca.OrcaError as error:
        return "WARN", f"{error}; run `steward init {root}`"
    return "OK", f"{root}, registered now" if added else str(root)


def _git_version() -> str | None:
    if not shutil.which("git"):
        return None
    return subprocess.run(["git", "--version"], capture_output=True, text=True).stdout.strip() or None
