"""Doctor's checks of the tools steward runs on this host: git (`git`, `git.heap`) and Orca (`orca.cli`,
`orca.contract`, `orca.run`, and the registration of the root and of each clone, `orca.project` and
`orca.repo`)."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

from steward import gitrun, orca, orcamessages, orcarepos, orcaworkers, refusals
from steward.init import init_step
from steward.orca import said
from steward.refusals import Written

# The oldest git steward runs on: `root_git` pins GIT_CONFIG_GLOBAL and GIT_CONFIG_SYSTEM (git 2.32), and
# project discovery reads `rev-parse --path-format=absolute` (git 2.31).
MIN_GIT = (2, 32)


def orca_cli(cli: str | None, version: str | None, needed: bool) -> tuple[str, ...]:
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


def contract(workers: dict, environ: dict[str, str] | None) -> tuple[str, ...]:
    """Whether the installed Orca's output still has the fields steward reads: the `worker-list` the probe
    returned, and in an Orca terminal every message of the caller's mailbox (`check --all`, which marks
    none read). An empty sample proves nothing about its fields, but it is a root's normal state (no lane
    yet, every message pulled), nothing to act on, so it is OK and says so (#580)."""
    try:
        unchecked = [] if orcaworkers.read_workers(workers) else ["worker-list has no workers"]
        if environ is not None and not orcamessages.messages(environ):
            unchecked.append("check --all has no messages")
    except orca.OrcaError as error:
        return "FAIL", *said(error)
    if unchecked:
        return "OK", f"{' and '.join(unchecked)}, so their fields are unchecked until there are some"
    return "OK", "worker-list" + (" and check" if environ is not None else "")


def orca_repo(
    root: Path, path: Path, environ: dict[str, str], fix: str, slug: str | None = None
) -> tuple[str, ...]:
    """Whether Orca has the repository at `path`, the root as the coordinator's project or a clone as a
    lane-source repo; a missing one is registered here, as `init` does (decision 22). A clone Orca had keeps
    its setting: doctor only names one that hides the lane worktrees."""
    try:
        outcome = orcarepos.ensure_repo(environ, root, path, slug=slug)
    except orca.OrcaError as error:
        return "WARN", *said(error).then("; ", fix)
    except (refusals.Refusal, OSError) as error:  # the lock it takes (`orca._alone`), steward's cause first
        return "WARN", *refusals.parts(error)
    if outcome == "hidden":
        return "WARN", f"{path} hides its lane worktrees in Orca; {init_step(root)}, which shows them"
    return "OK", f"{path}, registered now" if outcome == "added" else str(path)


def orca_run(environ: dict[str, str]) -> tuple[str, ...]:
    """The coordinator's Run, which `lane start` reads the same way and creates and binds when none is. No
    failure to read it is fixed by binding one (`run-create` would rebind a bound one), so each names its own
    fix."""
    try:
        run = orcaworkers.current_run(environ)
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


def git(version: str | None) -> tuple[str, ...]:
    if not version:
        return "FAIL", "git is not on PATH"
    found = re.search(r"(\d+)\.(\d+)", version)
    if found and tuple(map(int, found.groups())) >= MIN_GIT:
        return "OK", Written(version)
    return "FAIL", Written(version), f"; steward needs git {'.'.join(map(str, MIN_GIT))} or newer"


def heap() -> tuple[str, ...]:
    """Which bound holds the heap of steward's gits on this host: `gitrun.heap`, set as `gitrun.bounded`
    sets it, or, where the host refuses it, none (#216, #229)."""
    try:
        with gitrun.bounded() as held:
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
    return "OK", f"at most {gitrun.heap()[0] >> 20} MiB of heap for each git of steward's (RLIMIT_DATA)"


def git_version() -> str | None:
    if not shutil.which("git"):
        return None
    try:
        with gitrun.bounded():
            child = subprocess.Popen(
                ["git", "--version"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                errors="replace",
            )
    except subprocess.SubprocessError as error:  # its start failed (`gitrun.bounded`)
        return f"git could not be set up: {error}"
    return child.communicate()[0].strip() or None
