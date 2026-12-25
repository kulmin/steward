"""Doctor's checks of the lanes' folders on this host, which only the coordinator writes: each lane's worktree
that is gone (`lane.worktree`), each lane an ack left unretired (`lane.retire`), each agent's temporary
directory a lane lacks or left (`lane.tmp`), each folder in `local/worktrees/` that no live lane holds or
that a retired lane left outside the root (`lane.folder`), and each process that still works in one that is
deleted (`lane.process`)."""

from __future__ import annotations

import contextlib
import os
import re
from collections.abc import Mapping
from pathlib import Path

from steward import (
    agenttmp,
    cache,
    dispatch,
    filesystem,
    inboxack,
    lanelive,
    lanelock,
    lanerecord,
    lanes,
    lanetree,
    log,
    orcatree,
    process,
    refusals,
    samefile,
)
from steward.refusals import Marked, Written

NAMED = 5  # processes doctor names at most, a line each
MEASURED = 5.0  # seconds doctor counts what the folders outside the root take, all together
# The part of a lane's id (`lanes.new_id`) a name carries, in whatever case a tool wrote it
LANE_ID = re.compile(r"(?<![0-9a-z])[0-9a-z]{26}(?![0-9a-z])", re.IGNORECASE)


def _gone(worktree: Path | str) -> bool:
    """Whether `worktree` is gone: one steward cannot look up may still be there, so it is not."""
    try:
        os.stat(worktree)
    except OSError as error:
        return isinstance(error, (FileNotFoundError, NotADirectoryError))
    return False


def missing_worktrees(launches: dict[str, dict]) -> list[str]:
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
        and _gone(launch["worktree"])
    ]


def unretired(root: Path) -> list[tuple[str, ...]]:
    """Each lane whose done is acknowledged and which is not retired (`inboxack.unretired`), with the step."""
    try:
        with contextlib.closing(cache.refresh(root)) as connection:
            return [(f"{lane}: {inboxack.STEP}",) for lane in inboxack.unretired(root, connection)]
    except log.ERRORS as error:  # a `local/` or cache this user cannot read, say
        return [refusals.parts(error)]


def agent_leftovers(root: Path, launches: dict[str, dict], environ: dict[str, str]) -> list[tuple[str, ...]]:
    """Each live lane whose agent runs (`launched`) with its temporary files outside the lane's own folder
    (`agenttmp.own_tmp`), by what its record shows (`tmp_own`): the root is too deep for a socket's path under
    it (`agenttmp.TMP_MOST`), or an older steward started it and made none, with what it uses instead once
    that is on record; and each lane this host retired, or stopped once a removal of steward's took its
    worktree (`removing`), whose agent's temporary directory (`agenttmp.agent_tmp`) or a scratchpad of its
    sessions' (`agenttmp.scratchpads`) is still there, as a retire before #427 or #589 or one that could not
    delete all of it left it, with the retire that removes it, or why steward cannot tell."""
    found: list[tuple[str, ...]] = []
    for lane, launch in launches.items():
        gone = launch.get("retired") or (launch.get("removing") and not os.path.lexists(launch["worktree"]))
        if not gone and launch.get("launched", True) and not launch.get("tmp_own"):
            own, tmp = os.path.realpath(agenttmp.own_tmp(root, lane)), launch.get("tmp") or []
            why = "has no folder of its own, as an older steward started it"
            if own in tmp:
                why = (
                    f"keeps its temporary files outside its own folder, as {own} is {len(os.fsencode(own))} "
                    f"bytes, past the {agenttmp.TMP_MOST} that leave a socket's path under it room"
                )
            others = ", ".join(each for each in tmp if each != own)
            uses = f", {others}, which its retire deletes" if others else ""
            found.append((f"{lane}'s agent {why}: ", f"it uses its default{uses}"))
        state = "retired" if launch.get("retired") else "stopped, its worktree removed"
        for tmp in agenttmp.agent_tmp(launch, environ) if gone else ():
            try:
                held = [*agenttmp.scratchpads(tmp, environ), tmp]
            except refusals.Refusal as refused:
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


def unlive_folders(root: Path) -> list[tuple[str, ...]]:
    """Each folder in `local/worktrees/` of no live lane, with what it takes on disk and the step that frees
    it (#687): a settled or stopped lane's, or one the log calls running that steward's own liveness test
    finds nothing of (`lanelive.lives`, #694), whose retire removes it once its work is pushed or says what it
    keeps; or any other, whose work steward cannot tell, as no git of steward's runs in a tree a lane wrote
    (`lane_git`), a retired lane's too: its retire left nothing there, so the folder was made again after it.
    Never one a process works in (its working directory) or whose lane's lock is held, as a start holds it
    until its agent works there (`lanelive.lives`), nor a link. A tree Orca moved aside to delete is its
    lane's only when that lane is its one owner (`orcatree.owners`), the rule a retire moves it back by. The
    records are read after the folders are listed: a start writes its record before it makes its tree, so a
    lane starting meanwhile is never taken for unrecorded."""
    try:
        folders = sorted(
            Path(entry.path)
            for entry in os.scandir(dispatch.worktrees_dir(root))
            if entry.is_dir(follow_symlinks=False)
        )
        with contextlib.closing(cache.refresh(root)) as connection:
            statuses = dict(connection.execute("SELECT id, status FROM lanes").fetchall())
        launches = lanerecord.records(root)
    except FileNotFoundError:
        return []
    except log.ERRORS as error:  # a `local/` or cache this user cannot read, say
        return [refusals.parts(error)]
    found: list[tuple[str, ...]] = []
    for folder in folders:
        owners = orcatree.owners(launches, folder)
        lane = owners[0] if len(owners) == 1 else folder.name  # `.orca-trash` names no lane
        try:  # what steward cannot read counts as live, as in `lanelive.lives`
            if (lanerecord.NAME.fullmatch(lane) and lanelock.held(root, lane)) or process.inside(str(folder))[
                0
            ]:
                continue
        except (OSError, refusals.Refused):
            continue
        launch, status = launches.get(lane), statuses.get(lane)
        if launch and not launch.get("retired"):
            if status in lanes.TERMINAL:
                state = f"is {status}"
            # a reboot or kill, say
            elif status in ("starting", "running") and not lanelive.lives(root, lane):
                state = f"is {status} by the log, but nothing of it runs (no lock, supervisor or process)"
            else:
                continue
            said = f"{lane} {state}, and its worktree {folder} takes {filesystem.disk_use(folder)}; run "
            step = f"`steward lane retire {lane}`, which removes it once its work is pushed, or says why not"
            found.append((said, step))
            continue
        if status is None or status in lanes.TERMINAL:  # one with no readable record may still run
            # several owners: a gone tree's freed identity went to another, and the name says neither
            named = (
                f"the launch records of {', '.join(owners)} all name" if owners else "no launch record names"
            )
            said = (
                f"a folder in {folder.parent} that {named} on this host takes "
                f"{filesystem.disk_use(folder)}; steward cannot tell whether it holds work, so remove it "
                "only once its commits and changes are known to be saved, checked from its source repository "
                "and never by git inside the folder: " + lanetree.removal(["the folder named below"])
            )
            found.append(Marked((said,)).marked("The folder", Written(folder.name)))
    return found


def outside_folders(launches: dict[str, dict], environ: Mapping[str, str]) -> list[tuple[str, ...]]:
    """Each folder of this user's in `~/.cache` and the temporary directories whose name carries the id of a
    lane this host retired, which no retire looks for (#842), with what it takes on disk, counted for MEASURED
    seconds at most in all, and the step that removes it. Never one with the id of any other lane, one a
    process works in, nor any while steward cannot list the processes, nor a link."""
    tops = [Path(environ.get("HOME") or Path.home(), ".cache"), environ.get("TMPDIR") or "/tmp", "/tmp"]
    folders: dict[Path, list[str]] = {}
    for top in dict.fromkeys(map(os.path.realpath, tops)):
        with contextlib.suppress(OSError):  # none there, or one this user cannot read
            for entry in os.scandir(top):
                ids = [f"lane_{found.upper()}" for found in LANE_ID.findall(entry.name)]
                with contextlib.suppress(OSError):  # one it cannot look at, a dead mount, say, hides no other
                    if (
                        ids
                        and all(launches.get(lane, {}).get("retired") for lane in ids)
                        and entry.is_dir(follow_symlinks=False)
                        and entry.stat(follow_symlinks=False).st_uid == os.getuid()
                    ):
                        folders[Path(entry.path)] = ids
    try:
        busy = process.resident(map(str, folders)) if folders else {}
    except (OSError, refusals.Refused):  # as in `unlive_folders`, what steward cannot tell counts as live
        return []
    left = [folder for folder in sorted(folders) if str(folder) not in busy]
    found: list[tuple[str, ...]] = []
    for folder in left:
        said = (
            f"a folder in {folder.parent} with the id of {', '.join(folders[folder])}, retired, takes "
            f"{filesystem.disk_use(folder, MEASURED / len(left))}, and no retire looks there; once nothing "
            f"in it is still needed, remove it: {lanetree.removal(['the folder named below'])}"
        )
        found.append(Marked((said,)).marked("The folder", Written(folder.name)))
    return found


def left_processes(root: Path, launches: dict[str, dict]) -> list[tuple[str, ...]]:
    """Each process of this user's whose working directory is a deleted folder in `local/worktrees/`, or
    was below one (#776): the NAMED largest by memory, then how many more there are. Never by its arguments,
    which may hold a secret, and with no step, as steward cannot tell whose it is. None in a tree that is
    there, but a retired lane's: its folder was made again after its retire, which only Linux tells."""
    top, folders = dispatch.worktrees_dir(root), {}
    try:
        for pid, cwd in process.cwds().items():
            if _gone(cwd):
                gone = Path(cwd.removesuffix(" (deleted)"))  # as Linux marks it
                for folder in (gone, *gone.parents):
                    retired = launches.get(folder.name, {}).get("retired")
                    if samefile.same(folder.parent, top) and (retired or _gone(folder)):
                        folders[pid] = folder
        used = process.usage(folders)
    except OSError as error:  # `ps` or `lsof` failed, which must not end doctor's other checks
        untold = Marked(("steward cannot tell whether a process works in a deleted lane worktree",))
        return [untold.marked("The system said", *refusals.parts(error))]
    largest = sorted(used.items(), key=lambda row: -row[1][1])
    found: list[tuple[str, ...]] = []
    for pid, (age, mib, program) in largest[:NAMED]:
        said = (
            f"process {pid}, running for {age} with {mib} MiB, still works in a deleted folder of the lanes' "
            "worktrees; steward cannot tell whose it is: it may be a finished lane's leftover, the work of a "
            "lane that runs or whose worktree was lost, or the owner's (say, a tmux server with a session)"
        )
        line = Marked((said,)).marked("The program", Written(program))
        found.append(line.marked("The folder", Written(str(folders[pid]))))
    if more := largest[NAMED:]:
        found.append((f"{len(more)} more, each no larger than those, still work in such folders",))
    return found
