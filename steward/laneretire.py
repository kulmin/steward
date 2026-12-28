"""`steward lane retire`, and the stop a resume makes: a lane's agent stopped first (`_stop`), then its tree
checked and removed and the lane retired, or parked for `handoff --park`, or kept and the lane stopped
(`retire`); or its branch handed over to the lane that resumes it (`hand_over`)."""

from __future__ import annotations

import contextlib
import os
import sys
from collections.abc import Iterator, Mapping
from pathlib import Path

from steward import (
    agenttmp,
    bitcheck,
    cache,
    changes,
    config,
    dispatch,
    expect,
    filesystem,
    gitfetch,
    inbox,
    keep,
    laneaction,
    lanelock,
    lanerecord,
    laneremove,
    lanes,
    lanetree,
    lanework,
    linkcheck,
    log,
    owngit,
    park,
    refusals,
    restart,
    submodules,
    watch,
)
from steward.config import ConfigError
from steward.log import ERRORS, recordable
from steward.park import retire_ended
from steward.refusals import Marked, Refusal, Refused, Written


@contextlib.contextmanager
def hand_over(
    root: Path, lane: str, repo: config.Repo, url: str, agent_stopped: bool, environ: Mapping[str, str]
) -> Iterator[dispatch.Adopted]:
    """Free the branch of the stopped author lane `lane` for the lane that resumes it (`lane start --resume`):
    its agent is stopped, as `lane retire` stops it, and so is the lane (`lane.stopped`), so neither `lane
    send`, a relaunch nor `watch lanes` runs or judges it again beside the lane that resumes it; its worktree,
    clean and at its branch's tip, is detached there, its check (`changes.changed`) fetching what a partial
    clone lacks of HEAD's trees from origin at `url` (`origin_url`, #144). Where that worktree is gone, or the
    lane retired, what it saved on GitHub is taken instead (`keep.taken`). Yields that branch and tip, this
    host's launch record's, never a local branch's that no lane of steward's held, once it is detached and
    before it records the stop: a start refused from there on names them, and a second `--resume` goes on from
    there."""
    source = root / "src" / repo.name
    if lanerecord.record(root, lane) is None:
        raise Refused(
            f"{lanerecord.LEGACY.format(lane=lane)}; have a new lane take back what it saved on GitHub: `git "
            f"fetch origin refs/keep/{lane} && git switch -C <branch> FETCH_HEAD`, then `git reset -N HEAD^`"
            "; if it was in a rebase, `FETCH_HEAD^2` is its branch's tip"
        )
    backend = laneaction.owner_backend(root, lane, environ)
    with lanelock.locked(root, lane):  # as `lane retire`, so neither acts on a tree the other changes
        launch = lanerecord.owned(root, lane)
        worktree = Path(launch["worktree"]) if launch.get("worktree") else None
        if launch.get("resumed_by"):
            raise Refused(f"lane {lane} is resumed already")
        if launch["kind"] != "author" or launch["repo"] != repo.name:
            raise Refused(
                f"lane {lane} is a {launch['kind']} lane of {launch['repo']}, not an author of {repo.name}"
            )
        # Its start launches under this lock, so a start that has not launched yet never launches after this.
        if not launch.get("launched", True):
            raise Refused(f"lane {lane}'s start has launched no agent, so it has no commits to take over")
        if launch.get("retired"):
            yield keep.taken(root, source, url, lane, launch)
            return
        if worktree is None or not launch.get("gitdir"):
            raise Refused(f"lane {lane} has no worktree whose commits a lane could take over")
        gone = not os.path.lexists(worktree)
        if not (gitdir := Path(launch["gitdir"])).is_dir() and not gone:
            lost = f"lane {lane}'s git directory {gitdir} is gone or is not a directory"
            raise Refused(f"{lost}, so it has no commits a lane could take over")
        kept = _stop(backend, lane, launch, agent_stopped)
        reason: tuple[str, ...] = ("stopped for `lane start --resume`",)
        try:
            if kept:
                raise Refusal(*kept)
            # No git of the resume's runs through a lane's link (`lane_git`), the checkout writing the tree
            # and its reflog line there (#183), nor on what of the shared store its agent made unreadable as
            # it stopped, which the walk before the stop missed (#104): refused here, before
            # `submodules.checked_out` reads the tree, so the refusal names its remedy.
            branch = launch["branch"]
            if cause := linkcheck.followed(launch) or bitcheck.unreadable_store(source):
                raise Refusal(
                    f"lane {lane}'s worktree {worktree}: ", *laneremove.cleared(cause, ", then resume it")
                )
            if gone:
                adopted = keep.taken(root, source, url, lane, launch)
                if lanetree.counts_as_worktrees(gitdir):  # git holds the branch by its HEAD, or a rebase
                    owngit.lane_git(source, launch, "rebase", "--quit", ok=(0, 1, 128))  # else none runs
                    owngit.lane_git(source, launch, "update-ref", "--no-deref", "HEAD", "HEAD")
                    filesystem.delete(gitdir / "BISECT_LOG")  # by which a bisect there holds the branch too
            else:
                adopted = dispatch.Adopted(launch, _detached(source, lane, launch, repo, url))
        except Refused as error:
            refused = refusals.parts(error)
            reason += (", which refused: ", *refused)
            raise Refused(recordable(*refused)) from None
        else:
            how = "gone, its saved work taken" if gone else "detached"
            reason += (f": its worktree is {how} at ", adopted.tip, f", and its branch {branch} handed over")
            yield adopted
        finally:  # whatever follows the stop, as `lane retire` records a lane it stopped, whatever it says
            lanes.append(root, lane, "lane.stopped", {"reason": log.fitted(*reason)}, environ, by="root")
            expect.close_lane(root, environ, lane)


def _detached(source: Path, lane: str, launch: dict, repo: config.Repo, url: str) -> str:
    """The tip of the stopped lane's branch, which its worktree, clean and at that tip, is detached at."""
    worktree = Path(launch["worktree"])
    # Gone, or not a directory, as its agent may leave it as it stops: the checkout below would run in the git
    # directory as its tree (#314).
    if not worktree.is_dir():
        raise Refusal(f"lane {lane} has no worktree whose commits a lane could take over")
    slug = launch.get("slug") or repo.slug
    subs = submodules.checked_out(source, lane, launch, slug)  # as `lane retire`
    # as `lanework.work`, and all work in a submodule, whose commits a resume carries neither
    changed, said = changes.changed(source, launch, url, subs), []
    for sub in subs:
        held, quoted = lanework.submodule_work(source, launch, sub)
        changed += held
        said += quoted
    if changed:
        refusal = Marked((f"lane {lane}'s worktree has ", *laneaction.joined([*changed, *said], ", ")))
        raise Refusal(*refusal.then(", which a resume would not carry"))
    head, branch = Written(owngit.lane_git(source, launch, "rev-parse", "HEAD")), Written(launch["branch"])
    tip = Written(owngit.source_git(source, "rev-parse", "--verify", "--quiet", ("refs/heads/", branch)))
    if head != tip:
        refusal = Marked((f"lane {lane}'s worktree is not at the tip of its branch",))
        marked = refusal.marked("Its HEAD", head).marked("The tip", tip)
        raise Refusal(*marked.marked("The branch", branch))
    # It reads HEAD's trees with no transport: `changes.changed` fetched them all just before, under the lock
    # with the agent stopped, so a partial clone lacks none (#144).
    owngit.lane_git(source, launch, "checkout", "--quiet", "--detach")
    return tip


class Kept(Refusal):
    """A retire that stopped the lane and kept its worktree (`retire`): its parts say why, and `held`, a
    clause for the line that says so, what the tree and the lane's own folder (`agenttmp.own_tmp`) take on
    disk while they are there (#687, #842)."""

    held = ""


def retire(
    root: Path,
    lane: str,
    agent_stopped: bool,
    environ: Mapping[str, str],
    *,
    by_hand: bool = False,
    park: bool = False,
    keep_scratch: bool | None = None,
) -> str:
    """Retire the lane: stop its agent, then remove its worktree unless it holds work, and record it retired;
    returns what to print, or raises Kept, the lane stopped, naming what is kept. To `park` it (`handoff
    --park`), origin's branch must also hold its HEAD, whose tip it records as parked with its brief and
    report (`_parked`). `keep_scratch` keeps its own folder (`agenttmp.own_tmp`) through every retire but a
    `lane retire` without it (False), given once an earlier one has ended; None is an ack or a park (#892)."""
    # What is stopped and removed is this host's launch record's: a lane may forge its lane.started's worktree
    # and repo, its supervisor's pid and its dispatch, and even a lane.retired that would skip the stop.
    launch, own = lanerecord.record(root, lane), agenttmp.own_tmp(root, lane)
    if launch is None:
        status = lanes.status(root, lane)  # which knows one sent that never started, and one parked
        if status is None:
            raise Refused(f"no lane {lane} in {root}")
        if keep_scratch:
            laneremove.keep(root, lane, own)
        if status == "retired":
            return f"{lane} is already retired"
        if not by_hand:
            raise Refused(
                f"{lanerecord.LEGACY.format(lane=lane)}; stop its agent and remove its worktree yourself, "
                f"then `steward lane retire {lane} --by-hand`"
            )
        return by_hand_alone(root, lane, environ)
    backend = laneaction.BACKENDS[launch["backend"]](root, environ)
    # Looked at before the wait for the lock: one given while another retires the lane never undoes its keep
    let_go = keep_scratch is False and retire_ended(root, lane, launch)
    with restart.held_off(root), lanelock.locked(root, lane):  # never while a restart runs
        # As it is now: a start in flight, or another retire, records under this lock.
        launch = lanerecord.owned(root, lane)
        if keep_scratch:
            launch = laneremove.keep(root, lane, own)
        if launch.get("retired"):
            said, trifle = f"{lane} is already retired", 0  # what it left or kept is named however small
            # A retire cut off between its record and its event leaves the event to this one
            if not lanes.logged(root, lane, "lane.retired"):
                retired(root, lane, environ)
                said, trifle = f"retired {lane}", laneremove.TRIFLE
            _parked(root, lane, environ)  # and a park cut off between the two, to its event
            if let_go:
                launch = lanerecord.update_record(root, lane, keep_scratch=None)
            took = filesystem.disk_use(own, seconds=laneremove.WEIGHED, trifle=trifle)
            if left := laneremove.agent_tmp(root, lane, launch, environ):  # `doctor` names it (`lane.tmp`)
                raise Refused(f"{lane} is retired, but could not remove {recordable(*left[0])}")
            return said + laneremove.folder(own, took)
        launch = laneremove.completed(root, lane, launch)
        kept = _stop(backend, lane, launch, agent_stopped)
        reasons: list[tuple[str, ...]] = [kept] if kept else []
        head = launch.get("removing")  # what is left of a removal that took the link keeps its receipt
        worktree = Path(launch["worktree"]) if launch.get("worktree") else None
        gitdir = Path(launch["gitdir"]) if launch.get("gitdir") else None
        # A tree a lane made a link on the way to or inside its git directory, or whose path leads elsewhere
        # than at its start, is never read, as no git of steward's runs there (`lane_git`): its removal
        # refuses, naming why (`laneremove.remove`).
        followed = worktree is not None and linkcheck.followed(launch) is not None
        # Before any walk of the tree, as a mount in it may be slow and holds no work of the lane's (#842)
        if not reasons and worktree and not followed:
            reasons += laneremove.mounted(root, lane, launch, environ)
        # What of the shared store git reads and the owner cannot, after the stop above and before any git of
        # the retire's, as a resume (#104)
        if (
            not reasons
            and worktree
            and not followed
            and (cause := bitcheck.unreadable_store(root / "src" / launch["repo"]))
        ):
            reasons.append((f"the worktree {worktree}: ", *cause.then(", then retire the lane")))
        # `os.path`'s looks from here on: `Path`'s raise on Python 3.11 at a network mount that died (#842)
        present = not followed and worktree is not None and os.path.exists(worktree)
        # A tree whose directory is gone took its files with it, but its git directory (recorded only once the
        # tree is), while steward counts it as a worktree's, holds its HEAD, its index and its submodules' git
        # directories, which the removal would delete. One steward counts as no worktree's, its HEAD or
        # `gitdir` gone, is leftovers only once a removal of steward's took its link (`removing`): a lane that
        # deleted its HEAD or `gitdir` itself may have left work in the rest.
        listed = (
            not followed
            and gitdir is not None
            and (
                lanetree.counts_as_worktrees(gitdir) or (os.path.isdir(gitdir) and not launch.get("removing"))
            )
        )
        if not reasons and (present or listed):
            linked = not present or lanetree.whole(worktree, gitdir)
            # A tree whose git link is gone, or was never recorded (a start cut off before it recorded the git
            # directory, or an older steward's record), is refused: the tree's own `.git` is the lane's to
            # redirect. Only a removal of steward's that took the link (`removing`, see `laneremove.remove`)
            # says it holds no work: an earlier retire's, which found it clean and pushed at that head, its
            # agent stopped, or a refused start's, before any agent ran there. A link lost any other way may
            # have left work that only its git directory still reads, and the step deletes (#70, #79, #112).
            head = None if linked else launch.get("removing")
            # A start killed before its checkout left no work either: no index, and a `.git` at most (#608),
            # which a tree steward cannot list never shows
            index = gitdir is not None and os.path.lexists(gitdir / "index")
            if launch.get("launched") is False and not index:
                with contextlib.suppress(OSError):
                    if not present or all(at.name == ".git" and at.is_file() for at in worktree.iterdir()):
                        head = head or launch.get("checked_out")
            if not linked and not head and gitdir is None:
                reasons.append(
                    (
                        f"the worktree {worktree} has no git directory on record, so git cannot tell whether "
                        "it holds work; ",
                        *lanework.by_hand(launch, [], []),
                    )
                )
            elif not head:
                try:
                    # Work is what its removal deletes (`lanework.work`), its checked-out submodules' too; a
                    # tree with submodules steward cannot check is refused first.
                    slug = _slug(root, lane, launch)
                    source = root / "src" / launch["repo"]
                    subs = submodules.checked_out(source, lane, launch, slug)
                    head, work, said, saved = lanework.work(source, launch, slug, subs)
                    if not linked:
                        says = " lost its git link, though no removal of steward's took it; "
                    elif not work:
                        says = None
                        refs = [f"refs/keep/{each}" for each in (lane, *launch.get("took", []))]
                        ended = [f":{ref}" for ref in refs if ref in saved]
                        # Not for a lost tree, which may have had more, nor one its start may not have filled
                        if ended and present and launch.get("launched", True):
                            with contextlib.suppress(Refused):
                                url = gitfetch.origin_url(source, slug)
                                owngit.source_git(source, "push", "--quiet", url, *ended, remote=url)
                    elif not present:
                        says = ", its directory gone, holds work; "
                    elif index:
                        says = " holds work; commit and push it, then retire the lane; otherwise, "
                    else:  # a commit there would delete every file of HEAD's it does not add
                        says = " has no index and holds work; "
                    if says:
                        reasons.append(
                            (f"the worktree {worktree}{says}", *lanework.by_hand(launch, work, said))
                        )
                except Refused as error:
                    reasons.append(refusals.parts(error))
        tip, took = None, ""
        if park and not reasons:  # after every check of the tree: its HEAD is the one checked
            tip, unparked = _on_branch(root, lane, launch, head)
            reasons += [unparked] if unparked else []
        if not reasons:  # so its agent is stopped, and nothing writes there while it is counted
            took = filesystem.disk_use(own, seconds=laneremove.WEIGHED, trifle=laneremove.TRIFLE)
            reasons = [
                ("could not remove ", *what) for what in laneremove.remove(root, lane, backend, launch, head)
            ]
        if reasons:  # stopped, so `watch lanes` never takes the lane its owner stopped for dead
            reason = laneaction.joined(reasons)
            refusal = Kept(*reason)
            if present and os.path.isdir(worktree):  # never a tree that leads through a link (`followed`)
                refusal.held = f", its worktree kept ({filesystem.disk_use(worktree)})"  # slow, so first
            refusal.held += laneremove.folder(own, took)
            lanes.append(root, lane, "lane.stopped", {"reason": log.fitted(*reason)}, environ, by="root")
            raise refusal
        if tip:  # before the retire, so one cut off after it is recorded parked again (above)
            lanerecord.update_record(root, lane, parked=tip)
        run = retired(root, lane, environ)
        _parked(root, lane, environ)

    # Once the lane's lock is free, as the pull may log its messages; the watcher, the mailbox's one
    # consumer while it runs, pulls the Run next.
    if run and not watch.running(root, "inbox"):
        expect.close_lane(root, environ, lane)  # first, as the pull may wait on Orca while one falls due
        try:
            why = inbox.deliver(root, environ, actor="root")[0].get(run)
        except ERRORS as error:  # a message of a locked lane, say: the lane is retired all the same
            why = ("its pull failed, so it stays kept for the next one: ", *refusals.parts(error))
        if why:
            print(log.shown(f"steward lane retire: Orca's Run {run}: {recordable(*why)}"), file=sys.stderr)
    return f"retired {lane}{laneremove.folder(own, took)}"


def by_hand_alone(root: Path, lane: str, environ: Mapping[str, str]) -> str:
    """Log retired a lane this host cannot stop, as its owner says it is; returns what to print."""
    lanes.append(root, lane, "lane.retired", {"by_hand": True}, environ, by="root")
    return f"retired {lane} (by hand: nothing stopped or removed)"


def retired(root: Path, lane: str, environ: Mapping[str, str]) -> str | None:
    """Retire the lane on this host's record, then in the log. The receipt is the record's: the worktree, and
    the head its removal took (`removing`, see `laneremove.remove`), so a later retire can append it when this
    append failed. The caller holds the lane's lock. Once no live lane records the lane's Orca Run, that Run
    is kept, so a pull reads what the lane sent before its agent stopped (#143): after the record, so of two
    retires ending a Run's last two lanes at once, at least one keeps it. Returns that Run."""
    record = lanerecord.update_record(root, lane, retired=True)
    run = record.get("run") if record["backend"] == "orca" else None
    if run and run not in lanerecord.orca_runs(lanerecord.records(root)):
        inbox.keep(root, run, True)
    else:
        run = None
    # Each field as the record has it: one a hand edit dropped would otherwise fail every retire after the
    # record says retired, so none would write the event.
    receipt = {
        "worktree": record.get("worktree"),
        "head": record.get("removing"),
        "branch": record.get("branch"),
    }
    lanes.append(root, lane, "lane.retired", receipt, environ, by="root")
    return run


def _slug(root: Path, lane: str, launch: dict) -> str:
    """The GitHub repo the lane started on, whatever project.toml says now; an older steward's record names
    none (#125), so project.toml's for its repo, while it still has one. Else refused, naming the lane."""
    try:
        return launch.get("slug") or laneaction.repo(config.load(root), launch["repo"]).slug
    except (laneaction.UsageError, ConfigError) as error:
        raise Refusal(
            f"lane {lane}'s record names no GitHub repo, and project.toml has none for {launch['repo']}: ",
            *refusals.parts(error),
        ) from None


def _on_branch(
    root: Path, lane: str, launch: dict, head: str | None
) -> tuple[str | None, tuple[str, ...] | None]:
    """What a park (`retire`) records of the lane, its agent stopped and its tree checked, at its HEAD as
    checked, `head`: origin's tip of its branch, by the exact ref, fetched from its repo (`_slug`) as a start
    fetches it, once that tip holds `head`; a detached lane's `head`. Else None, and why the
    park refuses."""
    if head is None:
        unread = f"steward cannot read lane {lane}'s HEAD, so it cannot tell whether origin holds it; "
        return None, (
            unread,
            f"retire the lane with `steward lane retire {lane}` instead of parking it",
        )
    if not (branch := launch.get("branch")):
        return head, None
    must, name = f"origin's branch of lane {lane} must hold its HEAD for a park: ", Written(branch)
    source = root / "src" / launch["repo"]
    try:
        url = gitfetch.origin_url(source, _slug(root, lane, launch))
        tip = gitfetch.fetch(source, url, ("refs/heads/", name), ("refs/remotes/origin/", name))
        held = gitfetch.contains(source, tip, head)
    except Refused as error:
        return None, (must, *refusals.parts(error))
    if not held:
        push = f"it does not; push its HEAD there from its worktree {launch['worktree']}, then park it again"
        unpushed = Marked((must, f"{push} with `steward handoff --park`"))
        return None, unpushed.marked("The branch", name).marked("Its HEAD", Written(head))
    return tip, None


def _parked(root: Path, lane: str, environ: Mapping[str, str]) -> None:
    """Record the lane parked (`lane.parked`), once, when a park (`retire`) recorded on this host's launch
    record the tip it checked (`parked`): with that tip and the latest report it opened, which a redispatch
    starts it again from, on any machine; vouched for first, by its start's digest, in the vouch record
    (`park.vouching`), which the release of `handoff --park` carries. The caller holds the lane's lock."""
    launch = lanerecord.owned(root, lane)
    if not park.unrecorded(root, lane, launch):
        return
    if launch.get("started"):  # an older steward's record holds none, so nothing vouches for it
        with park.vouching(root) as found:
            found.setdefault(lane, (launch["started"], None))
    connection = cache.refresh(root)
    try:  # the latest it opened itself, as another lane may open one in its name
        opened = connection.execute(
            "SELECT id FROM reports JOIN events USING (id) WHERE lane = ? AND actor = ? "
            "ORDER BY updated_at DESC, id DESC",
            (lane, lanes.actor(lane)),
        ).fetchone()
    finally:
        connection.close()
    data = {"head": launch["parked"], "report": opened["id"] if opened else None}
    lanes.append(root, lane, "lane.parked", data, environ, by="root")


def _stop(
    backend: dispatch.DispatchBackend, lane: str, launch: dict, agent_stopped: bool
) -> tuple[str, ...] | None:
    """Stop the lane's agent, first, so nothing writes to its worktree after the checks that follow; returns
    why its agent may still write, as the backend's `stop`. Refused while its start may have launched an
    agent nothing on record here names, until the owner stopped it (`agent_stopped`): a terminal steward
    opened for it names it (`orcastart.OrcaStart._launch`)."""
    launched = launch.get("launched", True)
    named = launch.get("supervisor") or launch.get("dispatch") or launch.get("opened")
    if launched and not named and not agent_stopped:
        raise Refused(
            f"lane {lane}'s start may have launched an agent nothing on record here names; stop it "
            f"yourself, then retire or resume {lane} again with `--agent-stopped`"
        )
    return backend.stop(lane, agent_stopped)
