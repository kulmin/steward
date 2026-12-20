"""What `steward resume` checks of the synced folder: before step 1, every project under ~/Projects
registered and steward's block of `.stignore` written for them (`register_projects`, step 4's first part);
in step 2, that Syncthing has brought here what the previous holder left (`synced`)."""

from __future__ import annotations

import functools
import stat
import sys
from pathlib import Path, PurePosixPath

from steward import (
    config,
    handoffchecks,
    handoffsync,
    init,
    lease,
    log,
    refusals,
    repositories,
    resumelease,
    syncplan,
    syncrules,
    syncshare,
    syncthing,
)
from steward.project import register, registry_path
from steward.refusals import Refusal, Refused

PAGE = 1000  # files of Syncthing's need list in one answer
_say = log.say


def synced(root: Path, project: config.Config, steal: bool, environ: dict[str, str]) -> lease.Lease | None:
    """Step 2: Syncthing has brought here what the previous holder left. No conflict copy is in what syncs
    of the root (`handoffsync.walk`), the vault's named for the owner to merge
    (`handoffchecks.vault_unconflicted`); the folder that holds the root sends and is not paused
    (`handoffsync.folder_of`); Syncthing's need list holds no file the next machine needs
    (`syncrules.needed`); and when origin's lease is a release of another host's that steward made, that
    host's `lease.released` event is in the log here, the last it wrote before its handoff waited for the
    sync, unless the owner's `steal` takes over without it. A device that shares the folder and is offline,
    the previous holder among them, is a warning. Returns the lease it checked (`resumelease.released`), the
    one step 3 takes after."""
    handoffchecks.vault_unconflicted(root)
    repos = {repo.name for repo in project.repos}
    # Its ancestors are what `walk` enters, so `excluded` of the copy alone says whether it syncs
    copies = sorted(
        path for path, relative in handoffsync.walk(root, repos) if syncrules.copied(relative, repos)
    )
    if copies:
        raise Refusal(*syncrules.merge(copies[0]))
    scan, folder = handoffsync.folder_of(root, environ)
    prefix = f"{scan['sub']}/" if "sub" in scan else ""
    missing = []  # what the owner's `steal` takes over without
    try:
        for page in range(1, sys.maxsize):
            said = syncthing.rest(
                environ, "/rest/db/need", folder=scan["folder"], page=str(page), perpage=str(PAGE)
            )
            names = [str(entry["name"]) for key in ("progress", "queued", "rest") for entry in said[key]]
            for name in names:
                if name.startswith(prefix) and syncrules.needed(PurePosixPath(name[len(prefix) :]), repos):
                    missing.append(root / name[len(prefix) :])
                    if not steal:
                        raise Refused(
                            f"Syncthing has not brought {missing[0]} here yet, which this machine needs; "
                            "wait until Syncthing has synced the folder, or, if the machine that holds it is "
                            f"gone for good, {resumelease.STEAL}"
                        )
            if len(names) < PAGE:
                break
        offline = sorted(
            name for name, connected in handoffsync.peers_of(environ, folder).values() if not connected
        )
    except syncthing.SHAPE:
        raise syncthing.Unreachable(syncthing.UNREAD) from None
    for name in offline:
        _say(f"WARN: sync: {name} shares the folder and is offline, so what it wrote since may not be here")
    for path in missing:
        _say(
            f"WARN: sync: Syncthing has not brought {path} here, which this machine needs; "
            f"{resumelease.WITHOUT}"
        )
    checked = resumelease.released(root, project, steal, environ)
    brought = "each file this machine needs" if not missing else "each other file this machine needs"
    _say(f"sync: no conflict copy, and Syncthing has brought {brought}")
    return checked


def register_projects(root: Path, environ: dict[str, str]) -> None:
    """Step 4's first part, made before step 1, as §6.3 has it before anything is cloned: every project under
    ~/Projects registered and what steward's block of `~/Projects/.stignore` lacks of them added
    (`syncplan.added`), so what resume makes after it, `local/` and each clone, its staging name too, is
    excluded from the synced folder before it is there: Syncthing reads `.stignore` again before each scan, on
    Linux and macOS alike. Refused first, as `planned` refuses, and unless the root syncs correctly through
    ~/Projects (`syncshare.unsynced`, by the reason and fix init and doctor give), as no other folder reads
    that `.stignore`; then where the folder that holds it is paused or sends nothing
    (`handoffsync.folder_of`). Each `[[repos]]` checkout is then cloned or fetched in step 4
    (`resumecode.set_up`)."""
    projects = syncrules.projects(environ)
    roots, *_ = syncplan.planned(projects, root)
    plan = roots, *syncplan.added(projects, root)[1:]
    try:
        folders = syncthing.rest(environ, "/rest/config/folders")
        index = syncshare.indexed(environ, projects, folders)
        reasons = syncshare.unsynced(projects, root, plan, folders, index, "run `steward init` at the root")
    except syncthing.SHAPE:
        raise syncthing.Unreachable(syncthing.UNREAD) from None
    if reasons:
        raise Refusal(*reasons[0])
    handoffsync.folder_of(root, environ)
    for found in [*roots, root]:
        if repositories.written(
            registry_path(environ), stat.S_IFREG, functools.partial(register, found, environ)
        ):
            _say(f"registered: {found}")
    faults, *_ = syncplan.write(projects, environ, functools.partial(syncplan.added, projects, root))
    _say(f"projects: {len(roots)} under {projects} registered, and steward's block of .stignore written")
    for fault in faults.values():
        _say(log.recordable(init.LEFT_OUT, *refusals.parts(fault)))
