"""`steward lane start`: once its checks pass (`startchecks.checked`), a lane's worktree, its launch record
and its agent with the brief; also the lane `lane redispatch` starts in place of a parked one."""

from __future__ import annotations

import argparse
import contextlib
import datetime
import json
import os
from pathlib import Path

from steward import (
    agenttmp,
    blobs,
    clock,
    events,
    gitfetch,
    gitrun,
    laneaction,
    lanebrief,
    lanelock,
    lanerecord,
    laneremove,
    laneretire,
    lanes,
    lanetree,
    lease,
    linkcheck,
    log,
    mcp,
    orcaargv,
    owngit,
    park,
    plainargv,
    plaintmux,
    refusals,
    restart,
    safefiles,
    startchecks,
)
from steward.log import ERRORS
from steward.refusals import Refusal, Written

# Fields of lane.started that readers use as they are, so they never move to a blob.
STARTED_INLINE = (
    "lane",
    "kind",
    "repo",
    "slug",
    "head",
    "base",
    "branch",
    "worktree",
    "backend",
    "agent",
    "session",
    "mcp",
    "agent_mcp",
)


def start(
    root: Path,
    args: argparse.Namespace,
    environ: dict[str, str],
    redispatched: park.Redispatch | None = None,
    hosted: startchecks.Hosted | None = None,
) -> int:
    """`lane start`; or, `redispatched`, the lane `lane redispatch` starts in place of a parked one, which it
    records on that lane; or, `hosted`, one for the machine that holds the lease, which names it."""
    checked = startchecks.checked(root, args, environ, redispatched, hosted)
    adopt = None  # what a resume takes over, from its lane's worktree's detach on (`laneretire.hand_over`)

    # The lane id comes first: every event from here on, refusals included, names it.
    lane = hosted.lane if hosted else lanes.new_id(environ)
    branch = args.branch or checked.pr or f"{checked.project.branch_prefix}{lane.lower()}"

    # The copy every owner-side action reads (lanerecord.record): the log's may be a lane.started a lane
    # forged. Written before the start makes anything, and given the worktree as it is made, so whatever a
    # refusal cannot remove, a plain `lane retire` can. `launched`: whether an agent may have run there
    # (`start`); `checked_out`: the commit the start checks out, which is no one's work while none has;
    # `source`: the source checkout's real path, which every git of steward's on the lane's repository runs in
    # or against (`linkcheck.followed`), so an owner's link there a lane re-points later is never followed;
    # `redispatching`: the parked lane a redispatch starts it in place of, which a redispatch run again after
    # this start was cut off before it used the vouch finds (`redispatch.redispatch`).
    launch = {
        "backend": checked.backend.name,
        "agent": checked.agent,
        "kind": args.kind,
        "repo": checked.repo.name,
        "pr": args.pr,
        "issue": args.issue,
        "slug": checked.repo.slug,
        "launched": False,
        "source": os.path.realpath(checked.source),
        **({"redispatching": redispatched.lane} if redispatched else {}),
    }

    def refuse(error: Exception) -> int:
        """The one end of a start refused from here on: remove the worktree it made unless an agent may have
        run there (`launched`), print why, whole, then log it, cut to fit (`log.fitted`), and retire the
        lane once nothing is left. A resume's lane is stopped by now: name its commits and what to run."""
        record, left, step = lanerecord.record(root, lane) or {}, [], ()
        try:
            if record.get("launched"):  # `lane retire` stops what is on record first, or refuses if none is
                left = [(f"the worktree {record['worktree']}, where its agent may still write",)]
            elif record:
                left = laneremove.remove(
                    root,
                    lane,
                    checked.backend,
                    laneremove.completed(root, lane, record),
                    record["checked_out"],
                )
        except ERRORS as failed:  # the disk is full, say: named as what is left, never in place of `error`
            left = [refusals.parts(failed)]
        if adopt:
            then = f", or in lane {lane} where its agent committed since: `steward now` lists both"
            if not record.get("launched"):
                then = f": once the cause is put right{f' and lane {lane} is retired' if left else ''}, run "
                then += f"`steward lane start --resume {checked.resumed}` again"
            its = "its saved work on GitHub, for" if adopt.saved else "its commits on"
            stopped = f"; lane {checked.resumed} is stopped, {its} branch "
            step = (stopped, Written(adopt.launch["branch"]), f" at {adopt.tip}{then}")
        if left:  # not retired: `lane retire` retires it once what is left is gone
            step += (f"; left for `steward lane retire {lane}`: ", *laneaction.joined(left))
        parts = startchecks.denied(checked.source, error, step)
        laneaction.say(args.action, *parts, lane=lane)
        data = {**checked.refs, "reason": log.fitted(*parts)}
        data |= {"dispatch": record["dispatch"]} if record.get("dispatch") else {}
        try:
            lanes.append(root, lane, "lane.refused", data, environ, by="root")
            if record and not left:
                laneretire.retired(root, lane, environ)
        except ERRORS as failed:
            kept = f"; its record may hold a slot until `steward lane retire {lane}`" if record else ""
            laneaction.say(
                args.action, "its refusal is not all logged: ", *refusals.parts(failed), kept, lane=lane
            )
        return 1

    # Under the lane's lock from before its record exists to its expectation, so a `lane retire` meanwhile
    # waits for the start's end, a refusal's too, and never removes a tree the start is making; and a lane
    # with a record and no process yet reads as starting by its lock (`lanelive.on_host`).
    with contextlib.ExitStack() as locks:
        try:
            locks.enter_context(restart.held_off(root))  # never while a restart runs, from the hand-over on
            if checked.resumed:
                with laneretire.hand_over(
                    root, checked.resumed, checked.repo, checked.url, args.agent_stopped, environ
                ) as adopt:
                    pass  # `adopt` is set before the hand-over's end, which may fail too
                branch = checked.pr or adopt.launch["branch"]
            target = gitfetch.resolve_target(
                checked.source,
                checked.repo,
                checked.url,
                kind=args.kind,
                pr=args.pr,
                head=args.head,
                base=args.base,
                branch=branch,
                adopt=adopt,
                at=redispatched.head if redispatched else None,
            )
            if not hosted:  # which holds it already (`hostedstart.start`)
                locks.enter_context(lanelock.locked(root, lane))
            with startchecks.room(root, checked.project, environ, checked.resumed) as full:
                if full:
                    raise Refusal(full)
                startchecks.unshared(root, checked.repo.name, target.branch, checked.resumed)
                try:
                    checkout = {"branch": target.branch, "base": target.base, "checked_out": target.sha}
                    began = clock.millis(clock.now(environ))
                    # Whose saved work the retire of this lane deletes with its own
                    checkout |= {"took": [checked.resumed, *adopt.launch.get("took", [])]} if adopt else {}
                    lanerecord.write_record(root, lane, launch | checkout | {"began": began})
                except OSError as error:
                    raise Refusal(
                        "the launch record could not be written: ", *refusals.parts(error)
                    ) from None
            worktree = checked.backend.prepare(lane, checked.source, target)
            # Owner-side git in the lane's tree reads this, never the `.git` pointer the lane may flip
            # (lane_git). Recorded as git made the tree, so every removal names the tree's repo.
            own = {"GIT_COMMON_DIR": str(owngit.own_common(checked.source))}
            if cause := linkcheck.planted(checked.source):
                raise Refusal(*cause)
            gitdir = Path(
                gitrun.git("rev-parse", "--absolute-git-dir", cwd=worktree, env=own, errors="surrogateescape")
            )
            # The lane's own folder (`agenttmp.own_tmp`), made anew, first of the directories its retire
            # deletes (`tmp`), and where it is short enough (`tmp_own`) its commands' temporary directory
            # (`agenttmp.own_env`), a plain Codex lane's at any length, as its sandbox writes no other (#898).
            # An Orca lane's others are its Codex home (`OrcaTree.prepare`) or Claude Code's own for the tree,
            # a plain lane's what its first spawn finds (`plainspawn.spawn`).
            own_tmp = agenttmp.own_tmp(root, lane)
            mine = safefiles.real(root, own_tmp)
            orcas = checked.backend.name == "orca"
            others = agenttmp.agent_tmp(lanerecord.owned(root, lane), environ) if orcas else []
            descriptor = safefiles.beneath(safefiles.local_dir(root), own_tmp.parent, make=True)
            try:
                with safefiles.named(mine):
                    os.mkdir(mine.name, 0o700, dir_fd=descriptor)
            finally:
                os.close(descriptor)
            sandboxed = checked.backend.name == "plain" and checked.agent == "codex"
            tmp = [str(mine), *map(str, others)]
            fits = sandboxed or len(os.fsencode(mine)) <= agenttmp.TMP_MOST
            # Where every tmux call of steward's for the lane reaches its server, whoever calls (#449)
            server = str(plaintmux.server(root)) if checked.backend.name == "plain" else None
            lanerecord.update_record(root, lane, gitdir=str(gitdir), tmp=tmp, tmp_own=fits, server=server)
            if checked.repo.setup:
                setup = own_tmp / lanebrief.SETUP_FILE
                safefiles.replace(setup, checked.repo.setup, top=safefiles.local_dir(root))
            session = None
            # On its role's servers (DESIGN §7)
            rendered = mcp.arguments(checked.project, checked.servers, checked.agent, worktree)
            if checked.backend.name == "orca":  # what `steward launch` runs in the lane's terminal
                argv = orcaargv.launch_args(
                    checked.project,
                    lane,
                    checked.agent,
                    checked.servers,
                    rendered,
                    checked.model,
                    checked.effort,
                )
            else:
                if checked.agent == "claude":
                    session = events.uuid4()
                # Codex keeps the checkout's own skills read-only unless granted by name; a link there would
                # grant what it leads to, outside the worktree
                skills = worktree / ".agents"
                granted = [skills] if skills.is_dir() and not skills.is_symlink() else []
                argv = plainargv.launch_args(
                    checked.agent,
                    executable=checked.executable,
                    config=checked.project,
                    kind=args.kind,
                    session=session,
                    servers=checked.servers,
                    mcp=rendered,
                    model=checked.model,
                    effort=checked.effort,
                    writes=[*lanetree.git_dirs(gitdir), mine, *granted],
                )
            preamble = lanebrief.preamble(
                checked.project,
                lane,
                args.kind,
                checked.repo,
                worktree,
                mine,
                target,
                temporary=fits,
                issue=args.issue,
                pr=args.pr,
                sandboxed=sandboxed,
                taken=adopt.told if adopt else "",
            )
            # A redispatched lane's brief is the parked one's after one redispatch preamble, and its
            # lane.started records that brief alone, so a lane parked again gets one preamble too
            redone = (redispatched.preamble,) if redispatched else ()
            parts = (
                preamble,
                lanebrief.contract(args.kind),
                *redone,
                checked.spec,
                *(text for _, text in checked.rules),
            )
            brief = blobs.put(root, lanebrief.compose(*parts).encode())
            due_at = clock.iso(clock.now(environ) + datetime.timedelta(seconds=checked.due))
            # Named by their hash and stored by the append once the event fits, so a refused one leaves none
            # of them behind (#379).
            contents = (json.dumps(argv).encode(), checked.spec.encode())
            contents += tuple(text.encode() for _, text in checked.rules)
            started = {
                "lane": lane,
                **checked.refs,
                "slug": checked.repo.slug,
                "head": target.sha,
                "base": target.base,
                "branch": target.branch,
                "worktree": str(worktree),
                "backend": checked.backend.name,
                "agent": checked.agent,
                "model": checked.model,
                "effort": checked.effort,
                "session": session,
                "mcp": [server.name for server in checked.servers],
                **(
                    {"agent_mcp": orcaargv.CODEX_OWN}
                    if checked.backend.name == "orca" and checked.agent == "codex"
                    else {}
                ),
                "argv": blobs.ref(contents[0]),
                "spec": blobs.ref(checked.spec.encode()),
                "brief": brief,
                "rules": [{"name": name, "blob": blobs.ref(text.encode())} for name, text in checked.rules],
                "due_at": due_at,
            }
            # `started`: the digest of the start a park vouches for (`park.digested`), which no lane can write
            # here
            lanerecord.update_record(
                root,
                lane,
                model=checked.model,
                effort=checked.effort,
                session=session,
                argv=argv,
                brief=brief,
                started=park.digested(started),
            )
            lanes.append(
                root,
                lane,
                "lane.started",
                started,
                environ,
                by="root",
                inline=STARTED_INLINE,  # too long even with fields in blobs: refused, nothing runs without it
                contents=contents,
            )
            if hosted:  # again, as its home may have handed the lease on since, not knowing of this start
                lease.hold(root, environ, home=hosted.home)
            if redispatched:  # its vouch used up first: a start cut off after this leaves it used, so none
                with park.vouching(root) as found:
                    found[redispatched.lane] = (redispatched.digest, lane)
            unlogged = checked.backend.start(lane)
        except ERRORS as error:
            if checked.resumed and not adopt:  # the hand-over's own checks, which name what to put right
                raise
            return refuse(error)
        # The agent runs: what fails from here on is no refusal, which would log its lane failed
        if unlogged:
            laneaction.say(
                args.action, "it runs; its supervisor is not logged: ", *refusals.parts(unlogged), lane=lane
            )
        try:
            # Its commits are on this lane's branch now, so `lane retire` may remove its worktree
            if checked.resumed:
                lanerecord.update_record(root, checked.resumed, resumed_by=lane)
            if redispatched:  # for every machine's view of the log alone, which a lane may write
                lanes.append(root, redispatched.lane, "lane.redispatched", {"as": lane}, environ, by="root")
            expectation = {"id": "exp_" + events.ulid(clock.millis(clock.now(environ))), "lane": lane}
            expectation |= {"what": "worker_done by due", "due_at": due_at}
            lanes.append(root, lane, "expect.added", expectation, environ, by="root")
        except ERRORS as error:
            laneaction.say(
                args.action, "it runs; its expectation is not logged: ", *refusals.parts(error), lane=lane
            )
    print(lane)
    return 0
