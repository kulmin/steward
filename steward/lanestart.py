"""`steward lane start`: a lane's worktree, its launch record and its agent with the brief; also the lane
`lane redispatch` starts in place of a parked one."""

from __future__ import annotations

import argparse
import contextlib
import datetime
import json
import os
import shutil
from pathlib import Path

from steward import (
    agenttmp,
    bitcheck,
    blobs,
    claudedialogs,
    cli,
    clock,
    config,
    environment,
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
    orca,
    orcaargv,
    orcabackend,
    orcacoordinator,
    orcaworkers,
    owngit,
    park,
    plainargv,
    plainspawn,
    plaintmux,
    refusals,
    restart,
    safefiles,
    scrub,
    startchecks,
    syncplan,
)
from steward.config import parse_duration
from steward.gate import breaker
from steward.log import ERRORS
from steward.refusals import Refusal, Refused, Written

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
    root: Path, args: argparse.Namespace, environ: dict[str, str], redispatched: park.Redispatch | None = None
) -> int:
    """`lane start`; or, `redispatched`, the lane `lane redispatch` starts in place of a parked one, which it
    records on that lane."""
    project = config.load(root)
    if args.kind == "gate" and (args.pr is None or args.head is None):
        raise laneaction.UsageError("a gate needs both --pr and --head, so it reviews an exact head")
    if args.head is not None and not gitrun.SHA.fullmatch(args.head):
        raise laneaction.UsageError(f"--head must be a full commit SHA, not {args.head!r}")
    if args.head is not None and args.kind != "gate":
        raise laneaction.UsageError("--head is for gates; an author with --pr checks out the PR's branch")
    if args.branch is not None and args.pr is not None:
        raise laneaction.UsageError("--branch is for a new branch; a lane with --pr works on the PR's own")
    if args.resume is not None and (args.kind != "author" or args.pr is None):
        raise laneaction.UsageError(
            "--resume is for an author with --pr: it takes over a lane's commits on the PR's branch"
        )
    if args.agent_stopped and args.resume is None:
        raise laneaction.UsageError(
            "--agent-stopped is for --resume: it says the resumed lane's agent is stopped"
        )
    for option, value in (("--model", args.model), ("--effort", args.effort)):
        if value is not None and refusals.escaped(value) != value:  # lane.started holds it, which is UTF-8
            raise laneaction.UsageError(f"{option} {refusals.escaped(value)} is not UTF-8")
    try:
        due = parse_duration(args.due) if args.due else project.due[args.kind]
    except ValueError as error:
        raise laneaction.UsageError(f"--due: {error}") from None
    repo = laneaction.repo(project, args.repo)
    # UTF-8 under any locale; a byte that is not stays a surrogate escape, which `scrub.check` refuses
    spec = (
        redispatched.spec if redispatched else cli.read(args.spec, "--spec").decode(errors="surrogateescape")
    )
    rules = lanebrief.snippets(project, args.kind)
    for text in [spec, *(text for _, text in rules)]:
        scrub.check(text)
    # What the agent is given holds no control character, which Orca's worker start fails on with no word of
    # why (#193): checked before the start calls Orca, changes anything or stops a resumed lane. Here the
    # brief, the snippets, and the setup and root the preamble names; the base and branch it names in
    # `startchecks.check_names`. Steward makes the rest, or config's patterns bound it; the lane contract is
    # tracked text, which CI's scan checks.
    texts = [
        ("the brief (--spec)", spec),
        *((f"the {args.kind} rule snippet {name}", text) for name, text in rules),
        (f"repo {repo.name}'s setup", repo.setup),
    ]
    for what, text in texts:
        if reason := startchecks.uncarried(what, text):
            raise Refused(f"{reason}: remove it, or write its escape")
    if reason := startchecks.uncarried("the project root", str(project.root)):
        raise Refused(reason)
    source = root / "src" / repo.name
    owngit.repository(source)
    # A resume's gits, this one first, read the shared store, where a lane may take bits off what git reads:
    # refused before them with the owner's bits back, which keep the lane, once no link is there (#104); and
    # again once the lane is stopped (`laneretire.hand_over`), as its agent may take them off as it stops.
    if args.resume and (cause := linkcheck.planted(source) or bitcheck.unreadable_store(source)):
        raise Refusal(*cause)
    try:
        # Origin is GitHub's repo of the slug, never what the config a lane may write names (#128).
        url = gitfetch.origin_url(source, repo.slug)
        # A lane with --pr works on the PR's branch, which a resume takes over: learned here, so a refusal
        # makes nothing. A gate checks out the PR's head detached.
        pr = gitfetch.pr_branch(source, url, args.pr) if args.kind != "gate" and args.pr is not None else None
        startchecks.check_names(source, repo, args, pr)
    except gitrun.Failed as error:  # steward's own refusals pass as they are
        raise Refusal(*startchecks.denied(source, error)) from None
    if args.kind == "gate":  # read from GitHub and the log, before anything changes
        breaker(root, repo, args.pr)
    # Dispatch: re-read from origin each time, once the source's own refusals are past, before anything
    # changes or a Run is bound.
    lease.hold(root, environ)
    syncplan.keep_out(root, project, environ)  # so no lane's worktree syncs
    # The lane slots and the host's memory, their lock and the cache the slots are counted from, before
    # anything is made or a resumed lane is stopped, which frees what the resume takes; counted again as the
    # launch record takes this lane's (below), which a start that took the last meanwhile refuses
    resumed = lanerecord.resolve(root, args.resume) if args.resume else None
    with startchecks.room(root, project, environ, resumed) as full:
        if full:
            raise Refused(full)
    agent = args.agent or project.agent
    chosen, reason = environment.backend(project.backend, orcacoordinator.in_terminal(environ, root))
    if chosen == "orca":
        orcabackend.require(environ, reason)  # never falls back to plain
        if agent == "claude" and (warned := claudedialogs.bypass_unaccepted(environ)):
            raise Refused(warned)
        executable = None  # `steward launch` in the lane's terminal finds it
    else:
        executable = shutil.which(agent, path=environ.get("PATH"))
        if executable is None:
            raise Refused(f"{agent} is not on PATH")
    # The lane's MCP servers, its role's (DESIGN §7), refused before anything is made
    servers = mcp.rendered(project, args.kind, agent)
    backend = laneaction.BACKENDS[chosen](root, environ)
    # Read before the lane id, so a Run Orca refuses to name makes nothing; one is bound only as the task is
    # made (`orcastart.OrcaStart.start`), as no command of Orca's unbinds it again (#580)
    if chosen == "orca":
        try:
            orcaworkers.current_run(environ)
        except orca.OrcaError as error:
            raise Refusal("Orca: ", *orca.said(error)) from None
    refs = {"kind": args.kind, "repo": repo.name, "pr": args.pr, "issue": args.issue}
    # A start again of a lane whose new-session gave no answer would run a second agent beside the one that
    # may still start there (#231): refused until a retire or resume of it finds out, or `--agent-stopped`.
    for other, launch in lanerecord.records(root).items():
        past = launch.get("retired") or launch.get("resumed_by")
        earlier = lanes.read(root, other) if plainspawn.unresolved(launch) and not past else None
        if other != resumed and earlier and {key: earlier.started.get(key) for key in refs} == refs:
            raise Refused(
                f"lane {other}, started for the same kind, repo, PR and issue, may still start its agent, "
                "since its tmux new-session gave no answer: retire it first "
                f"(`steward lane retire {other}`), which finds out and stops it"
            )
    adopt = (
        None  # the branch and tip of a resumed lane, from its worktree's detach on (`laneretire.hand_over`)
    )

    # The lane id comes first: every event from here on, refusals included, names it.
    lane = lanes.new_id(environ)
    branch = args.branch or pr or f"steward/{lane.lower()}"

    # The copy every owner-side action reads (lanerecord.record): the log's may be a lane.started a lane
    # forged. Written before the start makes anything, and given the worktree as it is made, so whatever a
    # refusal cannot remove, a plain `lane retire` can. `launched`: whether an agent may have run there
    # (`start`); `checked_out`: the commit the start checks out, which is no one's work while none has;
    # `source`: the source checkout's real path, which every git of steward's on the lane's repository runs in
    # or against (`linkcheck.followed`), so an owner's link there a lane re-points later is never followed;
    # `redispatching`: the parked lane a redispatch starts it in place of, which a redispatch run again after
    # this start was cut off before it used the vouch finds (`redispatch.redispatch`).
    launch = {
        "backend": chosen,
        "agent": agent,
        "kind": args.kind,
        "repo": repo.name,
        "pr": args.pr,
        "issue": args.issue,
        "slug": repo.slug,
        "launched": False,
        "source": os.path.realpath(source),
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
                    root, lane, backend, laneremove.completed(root, lane, record), record["checked_out"]
                )
        except ERRORS as failed:  # the disk is full, say: named as what is left, never in place of `error`
            left = [refusals.parts(failed)]
        if adopt:
            then = f", or in lane {lane} where its agent committed since: `steward now` lists both"
            if not record.get("launched"):
                then = f": once the cause is put right{f' and lane {lane} is retired' if left else ''}, run "
                then += f"`steward lane start --resume {resumed}` again"
            stopped = f"; lane {resumed} is stopped, its commits on branch "
            step = (stopped, Written(adopt[0]), f" at {adopt[1]}{then}")
        if left:  # not retired: `lane retire` retires it once what is left is gone
            step += (f"; left for `steward lane retire {lane}`: ", *laneaction.joined(left))
        parts = startchecks.denied(source, error, step)
        laneaction.say(args.action, *parts, lane=lane)
        data = {**refs, "reason": log.fitted(*parts)}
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
            if resumed:
                with laneretire.hand_over(root, resumed, repo, url, args.agent_stopped, environ) as adopt:
                    pass  # `adopt` is set before the hand-over's end, which may fail too
            target = gitfetch.resolve_target(
                source,
                repo,
                url,
                kind=args.kind,
                pr=args.pr,
                head=args.head,
                base=args.base,
                branch=branch,
                adopt=adopt,
                at=redispatched.head if redispatched else None,
            )
            locks.enter_context(lanelock.locked(root, lane))
            with startchecks.room(root, project, environ, resumed) as full:
                if full:
                    raise Refusal(full)
                try:
                    checkout = {"branch": target.branch, "checked_out": target.sha}
                    lanerecord.write_record(root, lane, launch | checkout)
                except OSError as error:
                    raise Refusal(
                        "the launch record could not be written: ", *refusals.parts(error)
                    ) from None
            worktree = backend.prepare(lane, source, target)
            # Owner-side git in the lane's tree reads this, never the `.git` pointer the lane may flip
            # (lane_git). Recorded as git made the tree, so every removal names the tree's repo.
            own = {"GIT_COMMON_DIR": str(owngit.own_common(source))}
            if cause := linkcheck.planted(source):
                raise Refusal(*cause)
            gitdir = Path(
                gitrun.git("rev-parse", "--absolute-git-dir", cwd=worktree, env=own, errors="surrogateescape")
            )
            # The agent's temporary directories, which a retire deletes (DESIGN §2): a plain lane's own, in
            # the root, made anew, where it is short enough (`agenttmp.TMP_MOST`), else, never refused, what
            # its agent takes from the environment its spawn gives it, which the spawn records
            # (`plainspawn.spawn`) and `doctor` names (`lane.tmp`) by whether the start made its own
            # (`tmp_own`); an Orca lane's, as `worker-start` passes no environment, Claude Code's own
            # (`agent_tmp`).
            tmp, mine = None, agenttmp.own_tmp(root, lane)
            if chosen != "plain":
                tmp = list(map(str, agenttmp.agent_tmp(lanerecord.owned(root, lane), environ)))
            elif len(os.fsencode(os.path.realpath(mine))) <= agenttmp.TMP_MOST:
                with contextlib.suppress(OSError):
                    descriptor = safefiles.beneath(safefiles.local_dir(root), mine.parent, make=True)
                    try:
                        os.mkdir(mine.name, 0o700, dir_fd=descriptor)
                        tmp = [os.path.realpath(mine)]
                    finally:
                        os.close(descriptor)
            made = chosen == "plain" and tmp is not None
            # Where every tmux call of steward's for the lane reaches its server, whoever calls (#449)
            server = str(plaintmux.server(root)) if chosen == "plain" else None
            lanerecord.update_record(root, lane, gitdir=str(gitdir), tmp=tmp, tmp_own=made, server=server)
            session = None
            rendered = mcp.arguments(project, servers, agent, worktree)  # on its role's servers (DESIGN §7)
            if chosen == "orca":  # what `steward launch` runs in the lane's terminal
                argv = orcaargv.launch_args(project, lane, agent, servers, rendered, args.model, args.effort)
            else:
                if agent == "claude":
                    session = events.uuid4()
                argv = plainargv.launch_args(
                    agent,
                    executable=executable,
                    config=project,
                    kind=args.kind,
                    session=session,
                    servers=servers,
                    mcp=rendered,
                    model=args.model,
                    effort=args.effort,
                    git_dirs=lanetree.git_dirs(gitdir),
                )
            preamble = lanebrief.preamble(
                project,
                lane,
                args.kind,
                repo,
                worktree,
                target,
                issue=args.issue,
                pr=args.pr,
                sandboxed=chosen == "plain" and agent == "codex",
            )
            # A redispatched lane's brief is the parked one's after one redispatch preamble, and its
            # lane.started records that brief alone, so a lane parked again gets one preamble too
            redone = (redispatched.preamble,) if redispatched else ()
            parts = (preamble, lanebrief.contract(args.kind), *redone, spec, *(text for _, text in rules))
            brief = blobs.put(root, lanebrief.compose(*parts).encode())
            due_at = clock.iso(clock.now(environ) + datetime.timedelta(seconds=due))
            # Named by their hash and stored by the append once the event fits, so a refused one leaves none
            # of them behind (#379).
            contents = (json.dumps(argv).encode(), spec.encode())
            contents += tuple(text.encode() for _, text in rules)
            started = {
                "lane": lane,
                **refs,
                "slug": repo.slug,
                "head": target.sha,
                "base": target.base,
                "branch": target.branch,
                "worktree": str(worktree),
                "backend": chosen,
                "agent": agent,
                "model": args.model,
                "effort": args.effort,
                "session": session,
                "mcp": [server.name for server in servers],
                **({"agent_mcp": orcaargv.CODEX_OWN} if chosen == "orca" and agent == "codex" else {}),
                "argv": blobs.ref(contents[0]),
                "spec": blobs.ref(spec.encode()),
                "brief": brief,
                "rules": [{"name": name, "blob": blobs.ref(text.encode())} for name, text in rules],
                "due_at": due_at,
            }
            # `started`: the digest of the start a park vouches for (`park.digested`), which no lane can write
            # here
            lanerecord.update_record(
                root,
                lane,
                model=args.model,
                effort=args.effort,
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
            if redispatched:  # its vouch used up first: a start cut off after this leaves it used, so none
                with park.vouching(root) as found:
                    found[redispatched.lane] = (redispatched.digest, lane)
            unlogged = backend.start(lane)
        except ERRORS as error:
            if resumed and not adopt:  # the hand-over's own checks, which name what to put right
                raise
            return refuse(error)
        # The agent runs: what fails from here on is no refusal, which would log its lane failed
        if unlogged:
            laneaction.say(
                args.action, "it runs; its supervisor is not logged: ", *refusals.parts(unlogged), lane=lane
            )
        try:
            if resumed:  # its commits are on this lane's branch now, so `lane retire` may remove its worktree
                lanerecord.update_record(root, resumed, resumed_by=lane)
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
