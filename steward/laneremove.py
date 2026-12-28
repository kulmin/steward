"""The removal of a lane's worktree, the one cleanup of every refused start and every retire: its launch
record completed for a start cut off (`completed`), the tree removed (`remove`), then its agent's temporary
directories (`agent_tmp`), its own folder kept when asked (`mark`), and what became of it (`folder`); and a
link check's refusal with its step (`cleared`)."""

from __future__ import annotations

import contextlib
import os
import stat
from collections.abc import Mapping
from pathlib import Path

from steward import (
    agenttmp,
    dispatch,
    filesystem,
    lanerecord,
    lanetree,
    linkcheck,
    refusals,
    safefiles,
    samefile,
)
from steward.refusals import Marked, Refusal, Refused, Written

# What a retire's line says of a folder it deleted (`folder`): counted for a second at most, as nobody waits
# longer for a size, and nothing below a mebibyte, as an agent's own temporary files alone take some 100 KiB
WEIGHED, TRIFLE = 1.0, 1 << 20
ELSEWHERE = (
    "lane {lane}'s scratch folder can only be deleted on {machine}, so nothing was done here: run `steward "
    "lane retire {lane} --drop-scratch` in the project there"
)


def mark(root: Path, lane: str, keep: bool) -> dict:
    """The lane's launch record, told whether every retire keeps its own folder (`lane retire --keep-scratch`,
    `--drop-scratch`); to `keep` one that is gone, or that the record names none (`tmp`), or to drop one of a
    lane with no record here, is refused before anything is stopped."""
    own, launch = agenttmp.own_tmp(root, lane), lanerecord.record(root, lane)
    if launch is None and not keep:
        raise Refused(ELSEWHERE.format(lane=lane, machine="the machine that ran it"))
    if keep and not ((launch or {}).get("tmp") and filesystem.probe(stat.S_ISDIR, own, follow=False)):
        raise Refused(
            f"lane {lane} has no scratch folder here to keep, so nothing was done; to retire it all the "
            "same, leave --keep-scratch out"
        )
    return lanerecord.update_record(root, lane, keep_scratch=keep)


def folder(root: Path, lane: str, took: str = "") -> str:
    """The clause of a retire's or doctor's line on the lane's own folder (`agenttmp.own_tmp`): kept, with
    what it takes now and, where a retire was told to keep it, the one command that deletes it; or deleted,
    with what it `took` before, empty for a trifle; else empty, as when steward cannot look at it."""
    own = agenttmp.own_tmp(root, lane)
    try:
        there = stat.S_ISDIR(os.lstat(own).st_mode)
    except FileNotFoundError:
        return f", its folder {own} deleted ({took})" if took else ""
    except OSError:  # a network mount that died, say
        return ""
    if not there:
        return ""
    if (lanerecord.record(root, lane) or {}).get("keep_scratch"):
        step = f"once nothing in it is needed, `steward lane retire {lane} --drop-scratch` deletes it"
        return f", its folder {own} kept as asked ({filesystem.disk_use(own)}; {step})"
    return f", its folder {own} kept ({filesystem.disk_use(own)})"


def cleared(cause: tuple[str, ...], step: str) -> Marked:
    """The refusal `cause` of a lane's link check (`linkcheck.followed`) or the shared store's walk, with
    `step`, what to do once it is cleared: after the owner's bits back for one a permission bit caused
    (`Denied`), else after a word to clear it; either before the paths a lane's names chose, behind their
    markers (`Marked`, #318)."""
    clear = () if isinstance(cause, refusals.Denied) else ("; clear that",)
    return Marked(cause).then(*clear, step)


def completed(root: Path, lane: str, launch: dict) -> dict:
    """The lane's launch record, with the git directory git made for a start cut off before it recorded one,
    only while that names the lane's tree (#608), and without the lock a git killed there left, untranslated
    (`add_worktree`), never the owner's, nor one it cannot read or delete, which `remove` then names. As it
    is for an older steward's, which has no `checked_out`."""
    cut_off = launch.get("launched") is False and launch.get("checked_out") and not launch.get("gitdir")
    if cut_off and launch.get("worktree") and not linkcheck.followed(launch, registrations=True):
        gitdir = Path(linkcheck.real_common(root / "src" / launch["repo"]), "worktrees", lane)
        if (link := lanetree.recorded(gitdir)) and samefile.same(link.parent, dispatch.resolved(launch)[0]):
            with contextlib.suppress(OSError):
                if safefiles.contents(lock := gitdir / "locked").strip() == b"initializing":
                    lock.unlink()
            return lanerecord.update_record(root, lane, gitdir=str(gitdir))
    return launch


def undeleted(said: str, failed: tuple[str, OSError] | None) -> Marked:
    """`said`, with why a deletion left something, by what `filesystem.delete` returned, and the first entry
    it left, a name the lane chose, behind its marker."""
    if failed is None:
        return Marked((said,))
    entry, error = failed
    return Marked((f"{said} ({error.strerror or error})",)).marked("The first entry left", Written(entry))


def mounted(root: Path, lane: str, launch: dict, environ: Mapping[str, str]) -> list[tuple[str, ...]]:
    """Why nothing of the lane is deleted, by steward or Orca, while something is mounted in what its retire
    deletes, or steward cannot tell (`filesystem.mounted`, #842); else none."""
    for path in [*dispatch.resolved(launch), *agenttmp.retired_tmp(root, lane, launch, environ)]:
        if held := filesystem.mounted(path):
            said = f"the worktree {launch['worktree']}: steward deletes nothing of the lane"
            return [undeleted(said, held).then("; clear that, then retire the lane")]
    return []


def remove(
    root: Path, lane: str, backend: dispatch.DispatchBackend, launch: dict, head: str | None
) -> list[tuple[str, ...]]:
    """Remove the lane's worktree, as this host's launch record names it, never its branch, and once it is
    gone, its agent's temporary directory (`agent_tmp`). Returns what is still there, for the refusal or
    the retire to name, and a later `lane retire` to remove. The one cleanup of every refused start and
    every retire. A tree git keeps locked (`git worktree lock`) stays, all of it,
    and so does one a lane made a link on the way to, which a removal by name would follow (`followed`). The
    record holds the tree's `head` as `removing` while the removal runs, and after it only once the removal
    took the tree's git link, so a retire trusts a lost link only when a removal took it. `launch` and
    `backend` are the caller's, which holds the lane's lock."""
    worktree = launch.get("worktree")
    if not worktree:
        return []
    gitdir = Path(launch["gitdir"]) if launch.get("gitdir") else None
    # Before anything here reads through one, `lanetree.left` too, and Orca's `worktree rm` every registration
    if cause := linkcheck.followed(launch, registrations=True):
        return [(f"the worktree {worktree}: ", *cleared(cause, ", then retire the lane"))]
    if held := mounted(root, lane, launch, backend.environ) or lanetree.locked(Path(worktree), gitdir):
        return held
    lanerecord.update_record(root, lane, removing=head)
    left = backend.remove(lane, root / "src" / launch["repo"], launch)
    if left and lanetree.whole(Path(worktree), gitdir):
        lanerecord.update_record(root, lane, removing=None)
    if not left:  # the MCP config steward rendered beside it (`mcp.arguments`), no lane's work
        with contextlib.suppress(OSError):
            Path(worktree).with_name(f"{Path(worktree).name}.mcp.json").unlink()
    return left or agent_tmp(root, lane, launch, backend.environ)


def agent_tmp(root: Path, lane: str, launch: dict, environ: Mapping[str, str]) -> list[tuple[str, ...]]:
    """Delete each of the lane's agent's temporary directories (`agenttmp.retired_tmp`), its sessions'
    scratchpads beside it first (`agenttmp.scratchpads`), giving the owner's bits back on each directory in
    it, and nothing else (#427, #589). Stops at the first it cannot delete, or whose scratchpads it cannot
    tell, as the directory itself may be all that names them, and returns what is left of it, by its cause,
    as `remove` does: a link at or above any of them, before it deletes one, or the first entry it could not
    delete, a name the lane chose, behind its marker."""
    for tmp in agenttmp.retired_tmp(root, lane, launch, environ):
        try:
            held = [*agenttmp.scratchpads(tmp, environ, restore=True), tmp]
        except Refusal as refused:
            return [Marked((f"its agent's temporary directory {tmp}: ", *refused.args))]
        held = [path for path in held if os.path.lexists(path)]
        if at := linkcheck.linked(held):
            link = f"{at} is a link{linkcheck.FOUND}; clear that, then retire the lane"
            return [(f"its agent's temporary directory {tmp}: ", link)]
        for path in held:
            failed = filesystem.delete(path, restore=True)
            if not os.path.lexists(path):
                continue
            said = f"its agent's temporary directory {path}: steward could not delete all of it"
            step = "; make what is left deletable, then retire the lane"
            return [undeleted(said, failed).then(step)]
    return []
