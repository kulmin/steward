"""Doctor's checks of the coordinator on this host: this host's id (`host-id`) and clock (`clock`, for every
caller in a project), the lease (`lease`), the lane slots (`lanes`), the watchers that wake it (`watchers`),
its inbox pull (`inbox`) and the owner requests it repeats to the owner (`owner.requests`)."""

from __future__ import annotations

import contextlib
import os
import time
import zoneinfo
from pathlib import Path

from steward import (
    arming,
    cache,
    clock,
    eventread,
    events,
    lease,
    log,
    now,
    orca,
    orcaworkers,
    owner,
    refusals,
    safefiles,
    watch,
)
from steward.config import Config
from steward.inbox import cannot_pull, coordinates
from steward.orca import said
from steward.orcabackend import OrcaBackend
from steward.project import ProjectError, registered, registry_path
from steward.refusals import Written


def inbox(
    root: Path, runs: dict[str, list[str]], environ: dict[str, str], reachable: bool
) -> tuple[str, ...]:
    """What the inbox pull reads: of the Runs live Orca lanes recorded and those it keeps
    (`lanerecord.orca_runs`), the one this terminal coordinates (`run-current`), as Orca gives a Run only to
    its coordinator's terminal; for each other one, why not (`cannot_pull`). A Run is named with its live
    lanes only, so the line stays one readable line however many lanes it had (#149). It fails too while no
    pull of the Run ends (`_unended`), which NOPULL may have said once, hours ago (#772)."""
    if not runs:
        return "OK", "log (no live Orca lane and no kept Run, so no Orca Run to pull)"
    if not reachable:
        return "FAIL", f"orca (Runs {', '.join(runs)}); Orca does not answer, so every pull fails"
    try:
        current = orcaworkers.current_run(environ, pull=True)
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
    if unended := _unended(root, current, environ):
        return "FAIL", *pulled, unended
    return "OK", *pulled, "; this terminal coordinates it, so its pulls read it"


def _unended(root: Path, run: str, environ: dict[str, str]) -> str | None:
    """That no pull of `run` ended for minutes (`OrcaInbox.stuck`), and the step, else None. While the inbox
    watcher runs, a drain leaves the pull to it, so the step stops it first, and the minutes count to its last
    beat, which it writes as a tick ends: a wait it put on record since is still going on, however long the
    host slept in it or its clock stepped."""
    at, step = time.time(), "run `steward inbox drain`, which logs them or says why not"
    try:
        if watch.running(root, "inbox"):
            at = os.lstat(cache.monitors_dir(root) / "inbox.json").st_mtime
            step = (
                "stop the inbox watcher, as a drain leaves the pull to it (`kill` the pid in"
                f" `local/monitors/inbox.json`); once it ended, {step}; then arm it again, as the `watchers`"
                " line says"
            )
    except log.ERRORS:  # it starts, so no tick ended yet, or its lock cannot be read, as `watchers` says
        return None
    minutes = OrcaBackend(root, environ).stuck(run, at)
    return minutes and f"; no pull of it ended for {minutes} min, so messages may wait there: {step}"


def root_agent(root: Path, agent: str) -> tuple[dict | None, str]:
    """This host's root on record while it runs (`arming.armed`), and the root's agent: that root's, else
    `agent`, the one `steward root` starts (`dispatch.agent`), never the caller's, as doctor may run in a
    plain shell (#582)."""
    last = arming.armed(root)
    return last, last["agent"] if last else agent


def watchers(root: Path, agent: str, environ: dict[str, str]) -> tuple[str, ...]:
    """Which of the watchers that wake the coordinator run on this host, by the lock `steward now` reads, all
    of them detached, as `steward root` and `steward adopt` arm them (`arming.arm`), and for a Claude root
    whether its relay runs. One that waits for its lock or the lease holds it, so only one that stopped is
    named. With no root on record that runs (none yet, or a session `steward root` did not start), the session
    that is to coordinate arms them itself by `steward adopt` (#593). A Claude root's relay arms each that
    stopped as it starts (`arming.claude_root`), so a re-arm of the relay, which the root runs itself, is the
    remedy; a Codex root runs no `inbox` (C1) and no relay, as Orca's nudge wakes it (C5), and arms each that
    stopped by `steward adopt`. While `arming.away` says why, neither does. The root's agent:
    `root_agent`."""
    try:
        last, runs = root_agent(root, agent)
        codex = runs == "codex"
        names = [name for name in watch.instances(root) if not (codex and name == "inbox")]
        stopped = [name for name in names if not watch.running(root, name)]
        relayed = codex or watch.relaying(root)
        away = arming.away(root, environ) if stopped and last else None
    except log.ERRORS as error:  # a `local/` that loops or that this user cannot read, say
        return "WARN", *refusals.parts(error)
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


def budget(config: Config, environ: dict[str, str]) -> tuple[str, ...]:
    """The lane slots in use and the host's memory limit (`now.budget`), warned of while `lane start`
    refuses."""
    try:
        with contextlib.closing(cache.refresh(config.root)) as connection:
            shown, refused = now.budget(config, connection, environ)
    except log.ERRORS as error:  # a cache this user cannot write, say
        return "WARN", *refusals.parts(error)
    if refused:
        return "WARN", f"{'; '.join(shown)}; so `lane start` refuses: {'; '.join(refused)}"
    return "OK", "; ".join(shown)


def requests(root: Path) -> tuple[str, ...]:
    """The owner requests root has not resolved, each to repeat to the owner until it is (#448)."""
    if not (found := owner.open_requests(root)):
        return "OK", "none open"
    named = "; ".join(f"{each['id']}: {each['need']}" for each in found)
    return "WARN", f"{len(found)} open ({named}); relay each step to the owner until `steward owner resolve`"


def host_id(root: Path, environ: dict[str, str]) -> list[tuple[str, ...]]:
    """This host's id (`events.host_id`), and the old file beside the registry once every registered root has
    its own, which reads as a host id, so none still adopts it. A root that cannot be read (a directory the
    owner cannot search, a stale mount) keeps it, and says so."""
    try:
        found = [("OK", events.host_id(root, environ, create=True))]
    except (events.EventError, OSError) as error:
        found = [("FAIL", *refusals.parts(error))]
    old = registry_path(environ).with_name("host-id")
    if not os.path.lexists(old):
        return found
    try:
        roots = registered(environ)
    except ProjectError:  # a registry steward cannot read, which `steward init` names
        return found
    adopted = True
    for each in roots:
        local = safefiles.local_dir(each)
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


def ahead(root: Path, environ: dict[str, str]) -> tuple[str, ...] | None:
    """The detail of a WARN when the newest clock of the logs runs more than clock.AHEAD past this host's wall
    clock, so steward skips its line (`eventread.accepted`): most likely, this host's clock is behind. None
    when no clock does, or none it can read: a log doctor cannot read is the scan's WARN
    (`doctorsecrets.scan`)."""
    try:
        highest, _, where = eventread.latest(root, environ, bounded=False)
    except OSError:
        return None
    now = clock.now(environ)
    if highest is None or highest.wall <= clock.millis(now) + clock.AHEAD:
        return None
    path, offset = where
    return (
        f"line {eventread.line_number(root, path, offset)} of ",
        Written(str(path)),
        f" has the clock {highest}, more than a day past this host's {clock.iso(now)}, so steward skips it"
        " and every line as far ahead until this host's clock is within a day of it: this host's clock is"
        " most likely behind, so sync it (NTP, for example `timedatectl set-ntp true`), and steward reads"
        " them; if it is right, no host wrote that line, so remove it",
    )


def lease_held(config: Config, environ: dict[str, str]) -> tuple[str, ...]:
    """Whether this host holds the lease, as origin has it now: FAIL when it is missing, released or held
    elsewhere, as the holder-only commands then refuse."""
    try:
        held = lease.hold(config.root, environ, reconcile=False)
    except lease.Unheld as error:
        return "FAIL", *error.args
    except watch.ERRORS as error:  # origin unread, or the host id the host-id line names
        return "WARN", "steward cannot read the lease: ", *refusals.parts(error)
    if held is None:
        return "WARN", "no lease arbiter: no ops or primary repo, so no lease check refuses"
    return "OK", f"{held.line(zoneinfo.ZoneInfo(config.timezone))}, here"
