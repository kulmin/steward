"""Which lanes live on this host, in every project on it: by their processes and locks, never the log."""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from typing import NamedTuple

from steward import lanelock, lanerecord, log, plainspawn, process, safefiles, samefile, shapes
from steward.project import ProjectError, registered
from steward.refusals import Refused, parts

GONE = "not there"  # why `on_host` cannot tell a root's lanes when no directory is at its path


class OnHost(NamedTuple):
    live: list[tuple[Path, str]]  # each live lane, with its project's root
    untold: dict[Path, str]  # each root whose lanes cannot be told, and why
    unread: str | None  # why the registry cannot be read, so of which only the caller's own root is here


def on_host(own: Path, environ: Mapping[str, str]) -> OnHost:
    """Each live lane of every project on this host, `own` the caller's, registered or not: one not retired
    that still starts, whose supervisor runs, or in whose worktree any process works, as the agent does, a
    settled one's that waits for its retire too. By the processes and the lane's lock, which its start holds
    from before its record until its agent runs, never the log: a lane that a reboot or a kill ended stays
    `running` there for good. What steward cannot read, a launch record or the processes, counts as live,
    never as ended. Each root is judged once (`host_roots`)."""
    try:
        roots, unread = host_roots(own, environ), None
    except ProjectError as error:
        roots, unread = [own], log.recordable(*parts(error))
    live, untold = [], {}
    for root in roots:
        try:
            names = sorted(os.listdir(lanerecord.state_dir(root)))
        except FileNotFoundError:  # it never had a lane, or it moved away
            if not os.path.isdir(root):
                untold[root] = GONE
            continue
        except OSError:
            untold[root] = "lanes steward cannot read"
            continue
        for name in names:
            lane = name.removesuffix(".launch.json")
            if lane != name and lanerecord.NAME.fullmatch(lane) and lives(root, lane):
                live.append((root, lane))
    return OnHost(live, untold, unread)


def host_roots(own: Path, environ: Mapping[str, str]) -> list[Path]:
    """Every project root on this host, `own` the caller's first, registered or not, each once whatever names
    an earlier steward registered it by (`samefile.same`). ProjectError when the registry cannot be read."""
    roots = [own]
    for root in registered(environ):
        if not any(samefile.same(root, kept) for kept in roots):
            roots.append(root)
    return roots


def lives(root: Path, lane: str) -> bool:
    try:
        # First: a start that lets go of it after this has its agent on record or at work by then, for the
        # reads below, and one that let go before it too
        starts = lanelock.held(root, lane)
        launch = shapes.stored(
            lanerecord.record_path(root, lane), lanerecord.RECORD, top=safefiles.local_dir(root)
        )
        if launch is None:
            return True
        if launch.get("retired"):
            return False
        tree = launch.get("worktree")
        return starts or plainspawn.running(launch) or bool(tree and process.inside(tree)[0])
    except (OSError, Refused):  # the processes cannot be listed, or the lock not read
        return True
