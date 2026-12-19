"""`steward lane …`: start, steer and retire lanes (the coordinator), and report from inside one (a lane)."""

from __future__ import annotations

import argparse
import contextlib
import datetime
import functools
import hashlib
import json
import os
import re
import shlex
import shutil
import stat
import sys
import tempfile
import time
import zlib
from collections.abc import Callable, Iterable, Iterator, Mapping
from pathlib import Path
from typing import NamedTuple

from steward import (
    blobs,
    cache,
    clock,
    config,
    dispatch,
    environment,
    events,
    lanes,
    lease,
    log,
    mcp,
    now,
    orca,
    orcabackend,
    plain,
    process,
    scrub,
)
from steward.config import SLUG, ConfigError, parse_duration
from steward.dispatch import Marked, Refusal, Refused, Written
from steward.log import ERRORS, recordable
from steward.project import GITHUB_REMOTE, registry_path, resolve, working_dir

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
LANE_HELP = "the lane id, or its Orca dispatch id"
# A tree's uncommitted changes but what its index stages (`_changed`), read without a submodule's git, which
# reads what a lane wrote (a checked-out submodule is checked apart, `_submodules`), against an index of
# HEAD's tree: what differs from HEAD or is new, whatever `status.showUntrackedFiles` says, and each ignored
# file or directory a pattern matches, listed apart (`!!`), for `_changed` to ask what rule ignores it. It
# reads the same whatever ignore setting a lane writes in `.gitmodules` or its git config, which steward's git
# never reads (`dispatch.own_common`); the ignore files a lane can write, `_changed` counts past.
CHANGES = (
    "status",
    "--porcelain",
    "-z",
    "--untracked-files=normal",
    "--ignored=matching",
    "--ignore-submodules=all",
)
# The lock Claude Code writes at its session's project root, a lane's tree, while it runs scheduled tasks
# (2.1.322 and 2.1.346: `.claude/scheduled_tasks.lock`), which holds none of the lane's work while it holds
# Claude's record alone (`_claude_lock`, `_changed`, #508, #570)
CLAUDE_LOCK = ".claude/scheduled_tasks.lock"
NO_REPLY = 3  # `lane ask` waited and no reply came: resume with `lane ask --resume <id>` later
# What git and steward leave in a clean tree's git directory on either ref format, by path below it, probed
# on both with every git feature that writes there, run to its end (#334): an allowlist, as none of it holds
# uncommitted content. FETCH_HEAD names fetched commits, COMMIT_EDITMSG holds the last commit's message,
# MERGE_RR a rerere merge's conflict ids (its resolutions are in the shared `rr-cache`), EDIT_DESCRIPTION the
# text `branch --edit-description` saved in the shared config, REPLACE_EDITOBJ the object `replace --edit`
# stored, gc.log what a detached `gc --auto` warned of, gc.log.lock its stderr while it still runs (#343),
# `info/sparse-checkout` the patterns `git sparse-checkout` left, even once disabled, `sharedindex.<id>` the
# base of a split index (core.splitIndex), kept after it is rewritten until git expires it,
# `fsmonitor--daemon.ipc` the socket of the core.fsmonitor daemon, which outlives the lane's agent, and the
# rest is git's bookkeeping. And what steward refuses on apart: the lock of a tree git keeps (`locked`,
# `_remove`) and a stale index.lock, which no git reads, a detach naming it (`orcabackend`); and all below
# `modules` (`_submodules`).
CLEAN = re.compile(
    r"FETCH_HEAD|COMMIT_EDITMSG|MERGE_RR|EDIT_DESCRIPTION|REPLACE_EDITOBJ|gc\.log(\.lock)?"
    r"|info/sparse-checkout|index|commondir|gitdir|config\.worktree|sharedindex\.([0-9a-f]{40}|[0-9a-f]{64})"
    r"|fsmonitor--daemon\.ipc|locked|index\.lock|modules/.+"
)
# The files of a checked-out submodule's git directory that hold its commits (`_submodule_work`), read for
# every object id in them, a reflog's old ones too: HEAD and the pseudo-refs a clean tree keeps (`OWN_REF`),
# and every ref and reflog but a remote-tracking one, which holds what a remote had and may have dropped
# since. And all else a clean submodule's git directory holds, as a clone, a fetch, a commit, a reset and a
# gc leave it, an allowlist as `CLEAN` is: its config, description and hooks, which no git of steward's
# reads, its info, its objects and its remote-tracking refs; never a pending operation's state, a stash's
# aside from its ref, a nested submodule's git directory (`modules`), a worktree of its own, LFS objects or
# rerere's resolutions, nor another `commondir` for its refs.
SUBMODULE_REFS = re.compile(
    r"HEAD|ORIG_HEAD|AUTO_MERGE|REBASE_HEAD|(logs/)?(?!refs/remotes/)refs/.+|logs/HEAD"
)
SUBMODULE_CLEAN = re.compile(
    r"FETCH_HEAD|COMMIT_EDITMSG|gc\.log(\.lock)?|index|sharedindex\.([0-9a-f]{40}|[0-9a-f]{64})"
    r"|fsmonitor--daemon\.ipc|config|description|packed-refs|shallow|(hooks|info|objects)/.+"
    r"|(logs/)?refs/remotes/.+"
)
# The refs a tree's own ref store keeps, whatever the format: HEAD, ORIG_HEAD, AUTO_MERGE (the tree a merge, a
# rebase or a stash pop wrote out), REBASE_HEAD, which a rebase that stopped leaves once continued or skipped,
# and refs/worktree, refs/bisect and refs/rewritten, each by a name git's `check_refname_format` takes, as git
# writes no other. On files, one by any other name counts, whatever it holds: git's walk of loose refs skips
# one below a dot or ending in .lock unread and fails on any other, and its walk of reflogs skips each unread
# (probed on git 2.56). Each is a file below the git directory, its reflog one below `logs`; on reftable, a
# ref in the tables `reftable/tables.list` lists (`_table`), beside the stubs `HEAD` and `refs/heads` git
# writes for older gits. `_work` counts each by the objects steward reads in it itself (`_unclean`): git's own
# count reads no pseudo-ref, nor, on files, a reflog line dated 0. On reftable, steward counts each log record
# whatever its name, as git puts one in the tree's table under `worktrees/<tree>/…` too and never reads it
# back there.
OWN_REF = re.compile(
    r"HEAD|ORIG_HEAD|AUTO_MERGE|REBASE_HEAD"
    r"|(?!.*(\.\.|@\{))refs/(worktree|bisect|rewritten)"
    r"(/(?!\.)[^/\x00-\x20\x7f~^:?*\[\\]+(?<!\.lock))+(?<!\.)"
)
# A name `reftable/tables.list` lists, as git writes it: its update indexes, a random part, `.ref`.
TABLE = re.compile(rb"0x[0-9a-f]{12,16}-0x[0-9a-f]{12,16}-[0-9a-f]{8}\.ref")
# A new lane branch, --branch or steward/<lane id>: an allowlist, a name that no ref or file git writes
# itself, no object id and no shorthand git expands ever has (#53); one from elsewhere never moves it
# (_check_names)
LANE_BRANCH = re.compile(r"(?=.{1,100}\Z)steward/[a-z0-9]+(?:[-_/][a-z0-9]+)*")
LANE_BRANCH_IS = "steward/ and lowercase letters and digits joined by -, _ or /, at most 100 characters"


class UsageError(ValueError):
    """An argument is malformed or missing: exit 2, as argparse does."""


def configure(parser: argparse.ArgumentParser) -> None:
    from steward.cli import global_options

    actions = parser.add_subparsers(title="actions", dest="action", metavar="<action>", required=True)

    def action(name: str, help: str, description: str | None = None) -> argparse.ArgumentParser:
        return actions.add_parser(
            name, parents=[global_options()], help=help, description=description or help[0].upper() + help[1:]
        )

    start = action(
        "start",
        "start a lane: worktree, then the agent with the brief (coordinator)",
        "Start a lane. Steward makes the lane id, prepares the worktree (a gate checks out exactly --head of "
        "PR --pr; any other lane with --pr checks out the PR's branch, an author with --resume the commits a "
        "stopped lane left on it; a lane without --pr gets --branch, new at the fetched --base, or the local "
        "branch of that name when --base has all its commits) and launches the agent with the project "
        "preamble (which has it run the repo's setup first), the lane contract, the brief from --spec, and "
        "the rule snippets of the lane kind. The worktree is under local/worktrees/ of the project root, and "
        "dispatch.backend picks where the agent runs: Orca (an Orca worker, the worktree shown in Orca; "
        "`auto` in an Orca terminal) or plain (a headless agent under a steward supervisor). A chosen "
        "backend that does not answer refuses the start. It prints the lane id.",
    )
    start.add_argument("--kind", required=True, choices=config.LANE_KINDS)
    start.add_argument("--repo", help="the repo, as named in project.toml (default: the only one)")
    start.add_argument("--issue", type=int, help="the issue the lane works on")
    start.add_argument(
        "--pr", type=int, help="the PR: a gate reviews its --head, any other lane works on its branch"
    )
    start.add_argument("--head", help="a gate's exact PR head SHA (required with --kind gate)")
    start.add_argument("--base", help="the remote branch a new branch starts from (default: the repo's)")
    start.add_argument(
        "--branch", help=f"the branch of a lane without --pr, {LANE_BRANCH_IS} (default: steward/<lane id>)"
    )
    start.add_argument(
        "--resume",
        metavar="<lane>",
        help="an author lane on --pr whose agent stopped with unpushed commits: the new lane takes them over",
    )
    start.add_argument(
        "--agent-stopped",
        action="store_true",
        help="with --resume: you stopped its agent, which steward could not stop or nothing here names",
    )
    start.add_argument(
        "--due", help="when the lane's worker_done is due, as a duration (default: the kind's)"
    )
    start.add_argument("--agent", choices=config.AGENTS, help="default: dispatch.agent in project.toml")
    start.add_argument("--model", help="the agent's model")
    start.add_argument("--effort", help="the agent's reasoning effort")
    start.add_argument("--spec", required=True, metavar="<file>|-", help="the brief, from a file or stdin")

    listing = action("list", "list lanes that are not retired")
    listing.add_argument("--all", action="store_true", help="retired lanes too")
    listing.add_argument("--json", action="store_true", help="print one JSON array")
    show = action("show", "show a lane and its events")
    show.add_argument("lane", help=LANE_HELP)
    show.add_argument("--json", action="store_true", help="print one JSON object")
    send = action("send", "send a lane a message it reads at its next check, or on relaunch (coordinator)")
    send.add_argument("lane", help=LANE_HELP)
    send.add_argument("--body", required=True, metavar="<text>|-", help="the message, or - for stdin")
    reply = action("reply", "answer a lane's ask (coordinator)")
    reply.add_argument("lane", help=LANE_HELP)
    reply.add_argument("--ask", help="the ask id (default: the lane's latest unanswered ask)")
    reply.add_argument("--body", required=True, metavar="<text>|-", help="the reply, or - for stdin")
    retire = action(
        "retire",
        "stop a lane's agent, then remove its worktree unless it is dirty or unpushed (coordinator)",
        "Stop the lane's agent first, so nothing writes after the check. A worktree with uncommitted "
        "changes or unpushed commits, in a checked-out submodule too, is kept, launched or not, with what it "
        "takes on disk, and the lane is stopped (exit 1) until you push or discard that work; one that holds "
        "a submodule steward cannot check (one git did not check out, or whose URL names no GitHub repo), "
        "until you remove it "
        "yourself; otherwise the worktree is removed, its clean submodules with it, and the lane retired. "
        "A lane whose "
        "start may have launched an agent that nothing on record here names is refused, and one whose "
        "agent steward could not stop (tmux or Orca failed, or Orca kept its terminal with none on record "
        "here) is stopped, until you stop that agent yourself and pass --agent-stopped. A lane with no "
        "launch record on this host (started elsewhere, or by an older steward) is refused: steward never "
        "acts on a lane from its events alone. Stop its agent and remove its worktree yourself, then pass "
        "--by-hand.",
    )
    retire.add_argument("lane", help=LANE_HELP)
    retire.add_argument(
        "--agent-stopped",
        action="store_true",
        help="you stopped the lane's agent, which steward could not stop or nothing here names",
    )
    retire.add_argument(
        "--by-hand",
        action="store_true",
        help="for a lane with no launch record here: you stopped it and removed its worktree; only record it",
    )

    redispatch = action(
        "redispatch",
        "start a lane parked by `handoff --park` again, here (coordinator)",
        "Start a fresh lane in place of one `steward handoff --park` parked, on this machine: from the "
        "brief, kind, repo, PR, agent, model and effort its start recorded, after a preamble that has it "
        "read the parked lane's report, on its pushed branch at the head its park recorded, in a fresh "
        "worktree, as `lane start` starts one; a gate on the head its brief names. It refuses a lane that is "
        "not parked or is redispatched already, and a branch whose head moved since, unless --head names the "
        "new one. It prints the new lane's id.",
    )
    redispatch.add_argument("lane", help=LANE_HELP)
    redispatch.add_argument(
        "--head", help="the branch's head now, when it moved since the park (not for a gate)"
    )
    redispatch.add_argument("--model", help="the agent's model (default: the parked lane's)")
    redispatch.add_argument("--effort", help="the agent's reasoning effort (default: the parked lane's)")

    done = action("done", "report the lane's outcome, once, at the end (lane)")
    done.add_argument("--outcome", required=True, choices=("succeeded", "failed"))
    done.add_argument("--body", required=True, metavar="<text>|-", help="what you did, found, and left")
    ask = action(
        "ask",
        "ask the coordinator; prints the ask id, then the reply if it comes within --wait (lane)",
        "Ask the coordinator. The ask id is printed first, at once; then the reply, if one arrives within "
        "--wait seconds. Without a reply it exits 3: get it later with `lane ask --resume <id>` or "
        "`lane check`, never by asking again.",
    )
    question = ask.add_mutually_exclusive_group(required=True)
    question.add_argument("--question", help="the question")
    question.add_argument("--resume", metavar="<id>", help="wait again for the reply to an earlier ask")
    ask.add_argument("--options", help="comma-separated answers to choose from")
    ask.add_argument(
        "--wait", type=float, metavar="<s>", help="seconds to wait (default: 90 for Claude, 5 for Codex)"
    )
    heartbeat = action("heartbeat", "report that the lane is alive, and its phase (lane)")
    heartbeat.add_argument("--phase", required=True, help="for example investigating, implementing, testing")
    escalate = action("escalate", "tell the coordinator the lane is blocked and needs it to act (lane)")
    escalate.add_argument("--body", required=True, metavar="<text>|-", help="what you need")
    action("check", "print the coordinator's unread replies and messages (lane)")

    supervise = actions.add_parser("supervise", parents=[global_options()])  # internal: no help, so unlisted
    supervise.add_argument("lane")
    supervise.add_argument("--relaunch", action="store_true")


def run(args: argparse.Namespace) -> int:
    environ = dict(os.environ)
    try:
        root = resolve(args.project, environ, working_dir()).root
        return ACTIONS[args.action](root, args, environ)
    except (*ERRORS, ValueError) as error:  # it may name what a lane, git, Orca or the owner wrote
        _say(args.action, *dispatch.parts(error))
        return 2 if isinstance(error, UsageError) else 1


def _say(action: str, *said: str, lane: str = "") -> None:
    with contextlib.suppress(OSError):  # its reader is gone: what the caller does next is still done
        print(log.inert(f"steward lane {action}: {lane and f'{lane}: '}{recordable(*said)}"), file=sys.stderr)


def _body(text: str) -> str:
    # UTF-8 under any locale, as the brief is (`start`), and a byte that is not stays a surrogate escape
    return sys.stdin.buffer.read().decode(errors="surrogateescape") if text == "-" else text


BACKENDS = {"plain": plain.PlainBackend, "orca": orcabackend.OrcaBackend}


def _backend(root: Path, lane: str, environ: Mapping[str, str]) -> dispatch.DispatchBackend:
    """The lane's own side: the backend recorded on its `lane.started`, which it keeps for its whole life."""
    name = _lane(root, lane).started.get("backend") or "plain"
    if name not in BACKENDS:  # a newer steward's, or a forged start's
        raise Refusal(f"lane {lane}'s start names a backend this steward does not have: ", Written(name))
    return BACKENDS[name](root, environ)


def _owner_backend(root: Path, lane: str, environ: Mapping[str, str]) -> dispatch.DispatchBackend:
    """The coordinator's side: the backend of this host's launch record, never one a lane's event names."""
    return BACKENDS[lanes.owned(root, lane)["backend"]](root, environ)


def start(
    root: Path, args: argparse.Namespace, environ: dict[str, str], redispatched: Redispatch | None = None
) -> int:
    """`lane start`; or, `redispatched`, the lane `lane redispatch` starts in place of a parked one, which it
    records on that lane."""
    from steward import init, syncthing  # which import this module
    from steward.pr import breaker

    project = config.load(root)
    if args.kind == "gate" and (args.pr is None or args.head is None):
        raise UsageError("a gate needs both --pr and --head, so it reviews an exact head")
    if args.head is not None and not dispatch.SHA.fullmatch(args.head):
        raise UsageError(f"--head must be a full commit SHA, not {args.head!r}")
    if args.head is not None and args.kind != "gate":
        raise UsageError("--head is for gates; an author with --pr checks out the PR's branch")
    if args.branch is not None and args.pr is not None:
        raise UsageError("--branch is for a new branch; a lane with --pr works on the PR's own")
    if args.resume is not None and (args.kind != "author" or args.pr is None):
        raise UsageError(
            "--resume is for an author with --pr: it takes over a lane's commits on the PR's branch"
        )
    if args.agent_stopped and args.resume is None:
        raise UsageError("--agent-stopped is for --resume: it says the resumed lane's agent is stopped")
    for option, value in (("--model", args.model), ("--effort", args.effort)):
        if value is not None and dispatch.escaped(value) != value:  # lane.started holds it, which is UTF-8
            raise UsageError(f"{option} {dispatch.escaped(value)} is not UTF-8")
    try:
        due = parse_duration(args.due) if args.due else project.due[args.kind]
    except ValueError as error:
        raise UsageError(f"--due: {error}") from None
    repo = _repo(project, args.repo)
    # UTF-8 under any locale; a byte that is not stays a surrogate escape, which `scrub.check` refuses
    if redispatched:
        spec = redispatched.spec
    else:
        spec = (sys.stdin.buffer.read() if args.spec == "-" else Path(args.spec).read_bytes()).decode(
            errors="surrogateescape"
        )
    if not spec.strip():
        raise Refused("the brief (--spec) is empty")
    rules = dispatch.snippets(project, args.kind)
    for text in [spec, *(text for _, text in rules)]:
        scrub.check(text)
    # What the agent is given holds no control character, which Orca's worker start fails on with no word of
    # why (#193): checked before the start calls Orca, changes anything or stops a resumed lane. Here the
    # brief, the snippets, and the setup and root the preamble names; the base and branch it names in
    # `_check_names`. Steward makes the rest, or config's patterns bound it; the lane contract is tracked
    # text, which CI's scan checks.
    texts = [
        ("the brief (--spec)", spec),
        *((f"the {args.kind} rule snippet {name}", text) for name, text in rules),
        (f"repo {repo.name}'s setup", repo.setup),
    ]
    for what, text in texts:
        if reason := _uncarried(what, text):
            raise Refused(f"{reason}: remove it, or write its escape")
    if reason := _uncarried("the project root", str(project.root)):
        raise Refused(reason)
    source = root / "src" / repo.name
    dispatch.repository(source)
    # A resume's gits, this one first, read the shared store, where a lane may take bits off what git reads:
    # refused before them with the owner's bits back, which keep the lane, once no link is there (#104); and
    # again once the lane is stopped (`_hand_over`), as its agent may take them off as it stops.
    if args.resume and (cause := dispatch.planted(source) or dispatch.unreadable_store(source)):
        raise Refusal(*cause)
    try:
        # Origin is GitHub's repo of the slug, never what the config a lane may write names (#128).
        url = dispatch.origin_url(source, repo.slug)
        # A lane with --pr works on the PR's branch, which a resume takes over: learned here, so a refusal
        # makes nothing. A gate checks out the PR's head detached.
        pr = dispatch.pr_branch(source, url, args.pr) if args.kind != "gate" and args.pr is not None else None
        _check_names(source, repo, args, pr)
    except dispatch.Failed as error:  # steward's own refusals pass as they are
        raise Refusal(*_denied(source, error)) from None
    if args.kind == "gate":  # read from GitHub and the log, before anything changes
        breaker(root, repo, args.pr)
    # Dispatch: re-read from origin each time, once the source's own refusals are past, before anything
    # changes or a Run is bound.
    lease.hold(root, environ)
    # A root that synced in a moment ago, before `steward watch sync` saw it, sends no lane's worktree (#669)
    projects = syncthing.projects(environ)
    if events.within(root, projects):
        faults, _, text = init.block(projects, environ, functools.partial(syncthing.added, projects, root))
        for place, fault in faults.items():  # any other's stops no lane of this one: `watch sync` tells it
            if isinstance(place, Path) and events.within(root, place):
                raise fault
        syncthing.keeps(projects, root, [repo.name for repo in project.repos], text)
    # The lane slots and the host's memory, their lock and the cache the slots are counted from, before
    # anything is made or a resumed lane is stopped, which frees what the resume takes; counted again as the
    # launch record takes this lane's (below), which a start that took the last meanwhile refuses
    resumed = lanes.resolve(root, args.resume) if args.resume else None
    with _room(root, project, environ, resumed) as full:
        if full:
            raise Refused(full)
    agent = args.agent or project.agent
    chosen, reason = environment.backend(project.backend, orca.in_terminal(environ, root))
    if chosen == "orca":
        orcabackend.require(environ, reason)  # never falls back to plain
        if agent == "claude" and (warned := orcabackend.bypass_unaccepted(environ)):
            raise Refused(warned)
        executable = None  # `steward launch` in the lane's terminal finds it
    else:
        executable = shutil.which(agent, path=environ.get("PATH"))
        if executable is None:
            raise Refused(f"{agent} is not on PATH")
    # The lane's MCP servers, its role's (DESIGN §7), refused before anything is made
    servers = mcp.rendered(project, args.kind, agent)
    backend = BACKENDS[chosen](root, environ)
    # Read before the lane id, so a Run Orca refuses to name makes nothing; one is bound only as the task is
    # made (`OrcaBackend.start`), as no command of Orca's unbinds it again (#580)
    if chosen == "orca":
        try:
            orca.current_run(environ)
        except orca.OrcaError as error:
            raise Refusal("Orca: ", *orcabackend.said(error)) from None
    refs = {"kind": args.kind, "repo": repo.name, "pr": args.pr, "issue": args.issue}
    # A start again of a lane whose new-session gave no answer would run a second agent beside the one that
    # may still start there (#231): refused until a retire or resume of it finds out, or `--agent-stopped`.
    for other, launch in lanes.records(root).items():
        past = launch.get("retired") or launch.get("resumed_by")
        earlier = lanes.read(root, other) if plain.unresolved(launch) and not past else None
        if other != resumed and earlier and {key: earlier.started.get(key) for key in refs} == refs:
            raise Refused(
                f"lane {other}, started for the same kind, repo, PR and issue, may still start its agent, "
                "since its tmux new-session gave no answer: retire it first "
                f"(`steward lane retire {other}`), which finds out and stops it"
            )
    adopt = None  # the branch and tip of a resumed lane, from its worktree's detach on (`_hand_over`)

    # The lane id comes first: every event from here on, refusals included, names it.
    lane = lanes.new_id(environ)
    branch = args.branch or pr or f"steward/{lane.lower()}"

    # The copy every owner-side action reads (lanes.record): the log's may be a lane.started a lane forged.
    # Written before the start makes anything, and given the worktree as it is made, so whatever a refusal
    # cannot remove, a plain `lane retire` can. `launched`: whether an agent may have run there (`start`);
    # `checked_out`: the commit the start checks out, which is no one's work while none has; `source`: the
    # source checkout's real path, which every git of steward's on the lane's repository runs in or against
    # (`dispatch.followed`), so an owner's link there a lane re-points later is never followed;
    # `redispatching`: the parked lane a redispatch starts it in place of, which a redispatch run again after
    # this start was cut off before it used the vouch finds (`redispatch`).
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
        run there (`launched`), print why, whole, then log it, cut to fit (`plain.fitted`), and retire the
        lane once nothing is left. A resume's lane is stopped by now: name its commits and what to run."""
        record, left, step = lanes.record(root, lane) or {}, [], ()
        try:
            if record.get("launched"):  # `lane retire` stops what is on record first, or refuses if none is
                left = [(f"the worktree {record['worktree']}, where its agent may still write",)]
            elif record:
                left = _remove(root, lane, backend, _completed(root, lane, record), record["checked_out"])
        except ERRORS as failed:  # the disk is full, say: named as what is left, never in place of `error`
            left = [dispatch.parts(failed)]
        if adopt:
            then = f", or in lane {lane} where its agent committed since: `steward now` lists both"
            if not record.get("launched"):
                then = f": once the cause is put right{f' and lane {lane} is retired' if left else ''}, run "
                then += f"`steward lane start --resume {resumed}` again"
            stopped = f"; lane {resumed} is stopped, its commits on branch "
            step = (stopped, Written(adopt[0]), f" at {adopt[1]}{then}")
        if left:  # not retired: `lane retire` retires it once what is left is gone
            step += (f"; left for `steward lane retire {lane}`: ", *_joined(left))
        parts = _denied(source, error, step)
        _say(args.action, *parts, lane=lane)
        data = {**refs, "reason": plain.fitted(*parts)}
        data |= {"dispatch": record["dispatch"]} if record.get("dispatch") else {}
        try:
            lanes.append(root, lane, "lane.refused", data, environ, by="root")
            if record and not left:
                _retired(root, lane, environ)
        except ERRORS as failed:
            kept = f"; its record may hold a slot until `steward lane retire {lane}`" if record else ""
            _say(args.action, "its refusal is not all logged: ", *dispatch.parts(failed), kept, lane=lane)
        return 1

    # Under the lane's lock from before its record exists to its expectation, so a `lane retire` meanwhile
    # waits for the start's end, a refusal's too, and never removes a tree the start is making; and a lane
    # with a record and no process yet reads as starting by its lock (`lanes.on_host`).
    with contextlib.ExitStack() as locks:
        try:
            locks.enter_context(_held_off(root))  # never while a restart runs, from the hand-over on
            if resumed:
                with _hand_over(root, resumed, repo, url, args.agent_stopped, environ) as adopt:
                    pass  # `adopt` is set before the hand-over's end, which may fail too
            target = dispatch.resolve_target(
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
            locks.enter_context(lanes.locked(root, lane))
            with _room(root, project, environ, resumed) as full:
                if full:
                    raise Refusal(full)
                try:
                    checkout = {"branch": target.branch, "checked_out": target.sha}
                    lanes.write_record(root, lane, launch | checkout)
                except OSError as error:
                    raise Refusal(
                        "the launch record could not be written: ", *dispatch.parts(error)
                    ) from None
            worktree = backend.prepare(lane, source, target)
            # Owner-side git in the lane's tree reads this, never the `.git` pointer the lane may flip
            # (lane_git). Recorded as git made the tree, so every removal names the tree's repo.
            own = {"GIT_COMMON_DIR": str(dispatch.own_common(source))}
            if cause := dispatch.planted(source):
                raise Refusal(*cause)
            gitdir = Path(
                dispatch.git(
                    "rev-parse", "--absolute-git-dir", cwd=worktree, env=own, errors="surrogateescape"
                )
            )
            # The agent's temporary directories, which a retire deletes (DESIGN §2): a plain lane's own, in
            # the root, made anew, where it is short enough (`plain.TMP_MOST`), else, never refused, what its
            # agent takes from the environment its spawn gives it, which the spawn records (`plain.spawn`) and
            # `doctor` names (`lane.tmp`) by whether the start made its own (`tmp_own`); an Orca lane's, as
            # `worker-start` passes no environment, Claude Code's own (`agent_tmp`).
            tmp, mine = None, plain.own_tmp(root, lane)
            if chosen != "plain":
                tmp = list(map(str, dispatch.agent_tmp(lanes.owned(root, lane), environ)))
            elif len(os.fsencode(os.path.realpath(mine))) <= plain.TMP_MOST:
                with contextlib.suppress(OSError):
                    descriptor = events.beneath(events.local_dir(root), mine.parent, make=True)
                    try:
                        os.mkdir(mine.name, 0o700, dir_fd=descriptor)
                        tmp = [os.path.realpath(mine)]
                    finally:
                        os.close(descriptor)
            made = chosen == "plain" and tmp is not None
            # Where every tmux call of steward's for the lane reaches its server, whoever calls (#449)
            server = str(plain.server(root)) if chosen == "plain" else None
            lanes.update_record(root, lane, gitdir=str(gitdir), tmp=tmp, tmp_own=made, server=server)
            session = None
            rendered = mcp.arguments(project, servers, agent, worktree)  # on its role's servers (DESIGN §7)
            if chosen == "orca":  # what `steward launch` runs in the lane's terminal
                argv = orcabackend.launch_args(
                    project, lane, agent, servers, rendered, args.model, args.effort
                )
            else:
                if agent == "claude":
                    session = events.uuid4()
                argv = plain.launch_args(
                    agent,
                    executable=executable,
                    config=project,
                    kind=args.kind,
                    session=session,
                    servers=servers,
                    mcp=rendered,
                    model=args.model,
                    effort=args.effort,
                    git_dirs=dispatch.git_dirs(gitdir),
                )
            preamble = dispatch.preamble(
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
            parts = (preamble, dispatch.contract(args.kind), *redone, spec, *(text for _, text in rules))
            brief = blobs.put(root, dispatch.compose(*parts).encode())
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
                **({"agent_mcp": orcabackend.CODEX_OWN} if chosen == "orca" and agent == "codex" else {}),
                "argv": blobs.ref(contents[0]),
                "spec": blobs.ref(spec.encode()),
                "brief": brief,
                "rules": [{"name": name, "blob": blobs.ref(text.encode())} for name, text in rules],
                "due_at": due_at,
            }
            # `started`: the digest of the start a park vouches for (`digested`), which no lane can write here
            lanes.update_record(
                root,
                lane,
                model=args.model,
                effort=args.effort,
                session=session,
                argv=argv,
                brief=brief,
                started=digested(started),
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
                with lease.vouching(root) as found:
                    found[redispatched.lane] = (redispatched.digest, lane)
            unlogged = backend.start(lane)
        except ERRORS as error:
            if resumed and not adopt:  # the hand-over's own checks, which name what to put right
                raise
            return refuse(error)
        # The agent runs: what fails from here on is no refusal, which would log its lane failed
        if unlogged:
            _say(args.action, "it runs; its supervisor is not logged: ", *dispatch.parts(unlogged), lane=lane)
        try:
            if resumed:  # its commits are on this lane's branch now, so `lane retire` may remove its worktree
                lanes.update_record(root, resumed, resumed_by=lane)
            if redispatched:  # for every machine's view of the log alone, which a lane may write
                lanes.append(root, redispatched.lane, "lane.redispatched", {"as": lane}, environ, by="root")
            expectation = {"id": "exp_" + events.ulid(clock.millis(clock.now(environ))), "lane": lane}
            expectation |= {"what": "worker_done by due", "due_at": due_at}
            lanes.append(root, lane, "expect.added", expectation, environ, by="root")
        except ERRORS as error:
            _say(args.action, "it runs; its expectation is not logged: ", *dispatch.parts(error), lane=lane)
    print(lane)
    return 0


@contextlib.contextmanager
def _room(
    root: Path, project: config.Config, environ: Mapping[str, str], besides: str | None = None
) -> Iterator[str | None]:
    """Under the lock every lane start on this host takes, why `lane start` refuses one more lane, if it does:
    past `[lanes] max` (`now.slots`), counted from the cache only while it is set, or past the host's memory
    (`now.memory`), `besides` the lane a resume stops. So two starts, of two projects too, never both take the
    last slot or the same free memory, which a start takes by its launch record before it lets go. The lock
    is on the registry's directory itself, which makes nothing more outside a root (decision 24). Every
    project's starts wait on it, so past `lanes.LOCK_WAIT` one refuses, naming the process that holds it where
    that can be told: it may be paused or stuck."""
    from steward import watch  # which imports this module

    home = registry_path(environ).parent
    try:
        descriptor = events.beneath(home, home, make=True)
    except OSError as error:
        cause = "steward cannot take the lock of this host's lane starts, so it starts no lane"
        raise Refusal(*watch.refused(cause, home, error)) from None
    with watch.flocked(descriptor, timeout=lanes.LOCK_WAIT) as held:
        if not held:
            said = "another `steward lane start` still holds the lock of this host's lane starts after "
            said += f"{lanes.LOCK_WAIT:g} s, so this one starts no lane: try again later"
            pid, command = process.locking(home) or (None, "")
            if pid is None:
                raise Refused(said)
            refusal = Marked((f"{said}, or end process {pid}, which holds it, if it is stuck",))
            raise Refusal(*refusal.marked("Its command", Written(command)))
        full = None
        if project.lanes_max:
            with contextlib.closing(cache.refresh(root)) as connection:
                full = now.slots(project, connection, besides)[1]
        yield full or now.memory(project, environ, besides)[1]


def _denied(source: Path, error: Exception, step: tuple[str, ...] = ()) -> Marked:
    """The parts of the refusal of a start that failed, `error`, with its caller's `step`, in the one form
    (`Marked`, #320): `error`'s own words, then `step`, then what it holds behind its markers, such as what
    git said; and when one of its gits failed (`dispatch.Failed`), after the git that failed, the shared
    store's directory they read or write (`dispatch.STARTED`) that a lane took the owner's bits off, named
    with them back as the first step (`Denied`), as git's own words name neither (#313). Walked only once a
    git failed, so a start whose gits succeed pays nothing and steward's own refusals stand, and after
    `planted` found no link there, as it does before each of them (`common_dir`, `source_git`)."""
    said = dispatch.parts(error)
    if isinstance(error, dispatch.Failed) and (cause := dispatch.unreadable_store(source, dispatch.STARTED)):
        failed, quoted = Marked(said).split()
        said = (*failed, ": ", *cause, *quoted)
    return Marked(said).then(*step)


@contextlib.contextmanager
def _hand_over(
    root: Path, lane: str, repo: config.Repo, url: str, agent_stopped: bool, environ: Mapping[str, str]
) -> Iterator[tuple[str, str]]:
    """Free the branch of the stopped author lane `lane` for the lane that resumes it (`lane start --resume`):
    its agent is stopped, as `lane retire` stops it, and so is the lane (`lane.stopped`), so neither `lane
    send`, a relaunch nor `watch lanes` runs or judges it again beside the lane that resumes it; its worktree,
    clean and at its branch's tip, is detached there, its check (`_changed`) fetching what a partial clone
    lacks of HEAD's trees from origin at `url` (`origin_url`, #144). Yields that branch and tip, this host's
    launch record's, never a local branch's that no lane of steward's held, once it is detached and before it
    records the stop: a start refused from there on names them, and a second `--resume` goes on from there."""
    from steward import expect  # which imports this module

    backend = _owner_backend(root, lane, environ)
    with lanes.locked(root, lane):  # as `lane retire`, so neither acts on a tree the other changes
        launch = lanes.owned(root, lane)
        worktree = Path(launch["worktree"]) if launch.get("worktree") else None
        if launch.get("retired") or launch.get("resumed_by"):
            raise Refused(f"lane {lane} is {'retired' if launch.get('retired') else 'resumed'} already")
        if launch["kind"] != "author" or launch["repo"] != repo.name:
            raise Refused(
                f"lane {lane} is a {launch['kind']} lane of {launch['repo']}, not an author of {repo.name}"
            )
        # Its start launches under this lock, so a start that has not launched yet never launches after this.
        if not launch.get("launched", True):
            raise Refused(f"lane {lane}'s start has launched no agent, so it has no commits to take over")
        if worktree is None or not launch.get("gitdir"):
            raise Refused(f"lane {lane} has no worktree whose commits a lane could take over")
        if not (gitdir := Path(launch["gitdir"])).is_dir():
            gone = f"lane {lane}'s git directory {gitdir} is gone or is not a directory"
            raise Refused(f"{gone}, so it has no commits a lane could take over")
        kept = _stop(backend, lane, launch, agent_stopped)
        reason: tuple[str, ...] = ("stopped for `lane start --resume`",)
        try:
            if kept:
                raise Refusal(*kept)
            # No git of the resume's runs through a lane's link (`lane_git`), the checkout writing the tree
            # and its reflog line there (#183), nor on what of the shared store its agent made unreadable as
            # it stopped, which the walk before the stop missed (#104): refused here, before `_submodules`
            # reads the tree, so the refusal names its remedy.
            branch, source = launch["branch"], root / "src" / repo.name
            if cause := dispatch.followed(launch) or dispatch.unreadable_store(source):
                raise Refusal(f"lane {lane}'s worktree {worktree}: ", *_cleared(cause, ", then resume it"))
            # Gone, or not a directory, as its agent may leave it as it stops: the checkout below would run
            # in the git directory as its tree (#314).
            if not worktree.is_dir():
                raise Refusal(f"lane {lane} has no worktree whose commits a lane could take over")
            slug = launch.get("slug") or repo.slug
            subs = _submodules(source, lane, launch, slug)  # as `lane retire`
            # as `_work`, and all work in a submodule, whose commits a resume carries neither
            changed, said = _changed(source, launch, url, subs), []
            for sub in subs:
                held, quoted = _submodule_work(source, launch, sub)
                changed += held
                said += quoted
            if changed:
                refusal = Marked((f"lane {lane}'s worktree has ", *_joined([*changed, *said], ", ")))
                raise Refusal(*refusal.then(", which a resume would not carry"))
            head = Written(dispatch.lane_git(source, launch, "rev-parse", "HEAD"))
            ref = ("refs/heads/", Written(branch))
            tip = Written(dispatch.source_git(source, "rev-parse", "--verify", "--quiet", ref))
            if head != tip:
                refusal = Marked((f"lane {lane}'s worktree is not at the tip of its branch",))
                marked = refusal.marked("Its HEAD", head).marked("The tip", tip)
                raise Refusal(*marked.marked("The branch", Written(branch)))
            # It reads HEAD's trees with no transport: `_changed` fetched them all just before, under the lock
            # with the agent stopped, so a partial clone lacks none (#144).
            dispatch.lane_git(source, launch, "checkout", "--quiet", "--detach")
        except Refused as error:
            refused = dispatch.parts(error)
            reason += (", which refused: ", *refused)
            raise Refused(recordable(*refused)) from None
        else:
            reason += (": its worktree is detached at ", tip, f", and its branch {branch} handed over")
            yield branch, tip
        finally:  # whatever follows the stop, as `lane retire` records a lane it stopped, whatever it says
            lanes.append(root, lane, "lane.stopped", {"reason": plain.fitted(*reason)}, environ, by="root")
            expect.close_lane(root, environ, lane)


def _uncarried(what: str, text: str) -> str | None:
    """Why `text`, which goes into the agent's input as `what`, cannot: the first control character it holds
    (`log.controls`), which Orca's worker start fails on with no word of the cause (#193)."""
    for line, column, char in log.controls(text):
        return (
            f"{what} holds U+{ord(char):04X} at line {line}, column {column}, a control character the "
            "agent's input cannot carry"
        )
    return None


def _joined(reasons: list[tuple[str, ...]], by: str = "; ") -> Marked:
    """The parts of `reasons`, each a refusal's parts, as one refusal's (`Marked`): steward's words of each,
    joined `by`, semicolons or a list's commas, then what each holds behind its markers, in order."""
    split = [Marked(reason).split() for reason in reasons]
    words = [part for own, _ in split if own for part in (by, *own)][1:]
    return Marked((*words, *(part for _, marked in split for part in marked)))


def _cleared(cause: tuple[str, ...], step: str) -> Marked:
    """The refusal `cause` of a lane's link check (`dispatch.followed`) or the shared store's walk, with
    `step`, what to do once it is cleared: after the owner's bits back for one a permission bit caused
    (`Denied`), else after a word to clear it; either before the paths a lane's names chose, behind their
    markers (`Marked`, #318)."""
    clear = () if isinstance(cause, dispatch.Denied) else ("; clear that",)
    return Marked(cause).then(*clear, step)


class Unseen(Refusal):
    """Part of a lane's tree steward's git cannot see (`_changed`): refused alone, with the step that clears
    it, never counted as work a check could not make, whose step deletes the tree with what it hides."""


class Submodule(NamedTuple):
    """A submodule checked out in a lane's tree, which steward checks (`_submodules`): its path in the tree,
    as the index names it, which a lane chose; a launch record of its own for `lane_git`, its directory in
    the tree and its git directory in the tree's; and the GitHub repo its URL in HEAD's `.gitmodules` names,
    or None."""

    path: str
    launch: dict
    slug: str | None


@contextlib.contextmanager
def _scratch(source: Path, store: Path | None = None) -> Iterator[Path]:
    """A common directory of a check's own, in a scratch directory outside every lane's sandbox, reached with
    no link on the way (`events.beneath`; what follows goes by path after the walk, DESIGN §2), which holds
    the check's own index too and goes with it: steward's config (`own_common`), all else git reads there
    linked to `store`, steward's own common directory by default, or a submodule's git directory, whose
    objects a store of the scratch's own borrows instead (`objects/info/alternates`, by a fixed path through a
    link of steward's, so no name a lane chose is written there), which holds what a check fetches
    (`_submodule_work`); and an `info/attributes` that unsets `ident`, the one conversion by which git takes
    other text for HEAD's (`$Id: … $` for `$Id$`), so no attribute the tree or HEAD sets hides an edit
    there."""
    own = dispatch.own_common(source)
    os.close(events.beneath(events.local_dir(source.parent.parent), own.parent))
    with tempfile.TemporaryDirectory(prefix=".index.", dir=own.parent) as scratch:
        common = Path(scratch, "common")
        (common / "info").mkdir(parents=True)
        for name in ("config", *dispatch.LINKED.split()):
            if name == "objects" and store is not None:
                (common / "borrowed").symlink_to(store / name)
                (common / name / "info").mkdir(parents=True)
                (common / name / "info" / "alternates").write_text("../borrowed\n")  # from `objects`
            else:
                (common / name).symlink_to((own if name == "config" or store is None else store) / name)
        (common / "info" / "attributes").write_text("* -ident\n")
        yield common


def _changed(
    source: Path, launch: dict, url: str | None, subs: Iterable[Submodule] = (), sub: Submodule | None = None
) -> list[tuple[str, ...]]:
    """The uncommitted changes in a lane's tree, each as a refusal's parts in steward's words, none when there
    are none, decided from what a lane cannot forge, HEAD's tree, the files themselves and the rules the owner
    trusts, so whatever git cannot answer, or answers in a form steward does not read, counts (#121): what git
    lists (`CHANGES`), each file hashed against HEAD, `ident` unset, never by what the lane's index says of it
    (its stat data, its skip-worktree and assume-unchanged flags), and what that index stages: its entries, a
    gitlink's commit too, against HEAD's tree, never through its extensions (a cache-tree); ignored files that
    no rule keeps out, as the rule that decides each says (`check-ignore`): only one in a `.gitignore` of
    HEAD's the tree holds byte for byte, or in the owner's own excludes file, where git finds it, outside what
    a lane writes, that ignores the file (no `!` rule) keeps it out, so one in a `.gitignore` HEAD lacks, in
    the repository's `info/exclude` (which steward's own git directory links to, `dispatch.LINKED`) or in an
    excludes file a lane can write counts; and entries named `.git`, which git never looks into, a directory
    in place of the tree's git link too, unless such a rule ignores them, found by a walk that counts what it
    could not read.
    Refused (`Unseen`) while git cannot see all of the tree, whatever the reason, before any other check can
    answer, so a staged change never answers first and sends the owner to a step that deletes what git cannot
    see (#310). Run once `_submodules` found every directory and file of the tree readable by the owner
    (`dispatch.unreadable`), of which git only warns, listing nothing in a directory it cannot open. So here
    whatever `git status` warns of (`quiet`), such as a path past PATH_MAX, a chain deeper than its open files
    reach, a ref named HEAD or an excludes file it cannot read: quoted whole, in git's words, with no path
    steward reads out of them, which a name a lane chose can make say anything, after a step that only says to
    clear it, whole, behind a fixed marker, so none of it can read as steward's step. A gone tree hides
    nothing, so only what its index stages is read, of which a warning is no refusal. A check git cannot make
    refuses as git does. Its `read-tree`, and a `status` before the quiet one while HEAD's tree lacks a blob,
    fetch what a partial clone lacks of HEAD's trees and of the blobs `status` reads from origin at `url`
    (`origin_url`), as no git of steward's without one can (#144), before any other git reads them; the rest
    have no transport, so what a lazy fetch says (a renamed repository's redirect) never reads as a warning of
    git's own, and a blob of HEAD's that could not be fetched refuses, as git's failure or, on a git whose
    failed lazy fetch does not stop it (2.32), as an uncommitted change, never as clean.
    Given `sub`, the changes in that checked-out submodule of the tree instead, by its own git directory and
    HEAD, read as the tree's are and named as the tree's, with no guard; else the tree's own, each of `subs`
    checked apart, so the `.git` file git writes at its top is none of the tree's entries named .git."""
    worktree = launch["worktree"]  # what steward names, never a submodule's path, which a lane chose
    checked = sub.launch if sub else launch
    inside = checked["worktree"]
    with _scratch(source, Path(sub.launch["gitdir"]) if sub else None) as common:
        scratch = common.parent
        # Each git with its paths read as the names they are.
        lane = functools.partial(dispatch.lane_git, source, checked, errors="surrogateescape", common=common)
        head, listed, gone = os.path.join(scratch, "index"), "", not Path(inside).is_dir()
        # All of HEAD's trees, which `ls-tree` reads too. A revision ends with `--`, so a top-level entry
        # named HEAD (`head` where names fold) never makes git refuse it as ambiguous.
        lane("read-tree", "HEAD", "--", index=head, remote=url)
        tree = lane("ls-tree", "-r", "-z", "HEAD").split("\0")
        # The files at the tree's top that are never the lane's, while HEAD tracks nothing at their path,
        # where its directory goes or below it, out of what git lists, each with what it holds as theirs: the
        # guard a Codex Orca start before #514 wrote, steward's, its record's bytes, and Claude's lock
        # (`CLAUDE_LOCK`), Claude's record (`_claude_lock`). Anything else at their path counts (`_foreign`).
        # Once HEAD tracks one (the lane rebased onto a main that does, which replaced the guard), it is the
        # repo's, counted as any.
        paths = [entry.partition("\t")[2] for entry in tree]

        def free(name: str) -> bool:
            return not any(
                path == name or name.startswith(f"{path}/") or path.startswith(f"{name}/") for path in paths
            )

        kept: list[tuple[str, Callable[[bytes], bool]]] = []
        if launch.get("guard") and not sub and free(name := dispatch.NO_ASK_FILES[launch["agent"]]):
            kept.append((name, launch["guard"].encode().__eq__))
        if not sub and free(CLAUDE_LOCK):
            kept.append((CLAUDE_LOCK, _claude_lock))
        spec = ("--", ".", *(f":(top,exclude){name}" for name, _ in kept)) if kept else ()
        if not gone:
            # What the quiet `status` reads of HEAD's blobs (a symlink's, a CRLF file's, a `.gitattributes`
            # the tree lacks), when the clone lacks one, which this `rev-list` lists (`?oid`) from the trees
            # alone, with no transport: fetched by a `status` of its own over the tracked files, decided by
            # exit status alone, on a copy of the index, whose stat data it writes, so the quiet one still
            # hashes every file (#121); a full clone hashes them once, as before #144
            lacks = lane(
                "rev-list", "--objects", "--no-object-names", "--no-walk", "--missing=print", "HEAD", "--"
            )
            if "?" in lacks:
                shutil.copyfile(head, fetching := f"{head}.fetching")
                tracked = ("status", "--porcelain", "-z", "--untracked-files=no", "--ignored=no")
                lane(*tracked, "--ignore-submodules=all", index=fetching, remote=url)
            try:
                listed = lane(*CHANGES, *spec, index=head, quiet=True)
            except dispatch.Warned as warned:
                cause = (
                    f"git cannot see all of the worktree {worktree}, so it may hide work there; clear what "
                    "git says (make a part it cannot read readable by you, or move what you need out of a "
                    "part too deep for it and delete that by hand), then retire or resume the lane again"
                )
                raise Unseen(*Marked((cause,)).marked("Git said", warned.args[-1])) from None
        entries = [entry for entry in listed.split("\0") if entry]
        ignored = [entry[3:] for entry in entries if entry.startswith("!! ")]
        changed = {entry[3:] for entry in entries if not entry.startswith("!! ")}
        # What the lane's index stages: its entries (`mode oid stage TAB path`) as they are, never what its
        # extensions say of them (a cache-tree, by which git takes a directory's entries as HEAD's), against
        # HEAD's (`mode type oid TAB path`).
        staged = {entry for entry in lane("ls-files", "--stage", "-z").split("\0") if entry}
        held = {re.sub(r"\A(\d+) \w+ (\w+)\t", r"\1 \2 0\t", entry, count=1) for entry in tree if entry}
        found = [("uncommitted changes",)] if changed or staged != held else []
        if gone:
            return found
        if not found and any(_foreign(Path(worktree), *each) for each in kept):
            found.append(("uncommitted changes",))
        # A submodule's own gitlink paths, whose files no `status` lists (`--ignore-submodules=all`): clear
        # only as empty directories, as the tree's are (`_submodules`)
        gitlinks = (entry.partition("\t")[2] for entry in tree if entry.startswith("160000 "))
        if sub and (nested := {path for path in gitlinks if _reached(inside, path) is not False}):
            unclear = Marked(("gitlink paths that are not empty directories",))
            found.append(unclear.marked("The gitlink paths", _shown(nested)))
        # The paths of entries named .git below the top, whether a .git directory is at it, and whether the
        # walk read all of the tree, which steward's own limits can cut short.
        dotted, top, unread = [], False, False
        links = {f"{each.path}/.git" for each in subs}
        for at, _, listing, error, _ in dispatch.directories(inside, None, dispatch.DEEPEST):
            unread = unread or error is not None
            for entry in listing:
                if entry.name.lower() == ".git":
                    path = os.path.relpath(os.path.join(at(), entry.name), inside)
                    if path == ".git":
                        top = top or entry.is_dir(follow_symlinks=False)
                    elif path not in links:
                        dotted.append(path)
        if top:
            found.append(("a .git directory in place of the tree's git link",))
        if unread:
            found.append(("what steward could not read of the tree, where an entry named .git may be",))
        if not (asked := [*ignored, *dotted]):
            return found
        # The rules that may keep a file out: a .gitignore file of HEAD's that the tree holds byte for byte,
        # as git reads its rules, never as a checkout converts it (`--no-filters`), and the owner's own
        # excludes file, named as git names it (`--path`, else built as git builds it, a doubled slash kept),
        # at an absolute path outside every lane's tree and the shared git directory, which a lane writes (git
        # reads a relative one from the tree's top).
        rules = {
            match[2]: match[1]
            for entry in tree
            if (match := re.fullmatch(r"100(?:644|755) blob (\w+)\t((?:.*/)?\.gitignore)", entry, re.DOTALL))
            and match[2] not in changed
        }
        hashed = lane("hash-object", "--no-filters", "--", *rules).split() if rules else []
        # Of the owner's global or system config, as the tree's git reads it (`dispatch.settings`), never
        # the repository's config, which a lane may write
        owners = dispatch.settings(
            source.parent.parent, Path(inside), r"^core\.excludesfile$", kind="path", run=lane
        )
        configured = (owners[-1][1] or "") if owners else ""
        xdg, home = os.environ.get("XDG_CONFIG_HOME"), os.environ.get("HOME")
        if configured:
            excludes = configured
        elif xdg:
            excludes = f"{xdg}/git/ignore"
        else:
            excludes = "" if home is None else f"{home}/.config/git/ignore"
        written = (dispatch.worktrees_dir(source.parent.parent), Path(launch["gitdir"]).parent.parent)
        if not os.path.isabs(excludes) or any(events.within(excludes, at) for at in written):
            excludes = ""
        compared = zip(rules.items(), hashed, strict=False)
        trusted = {path for (path, oid), raw in compared if raw == oid} | ({excludes} - {""})
        # The rule that decides each, as `source NUL line NUL pattern NUL path NUL`, every path given as
        # `./<path>`, so git reads none as pathspec magic, and echoed so: empty when no rule matches (`-n`), a
        # `!` pattern when its rule takes the path back in. None is matched against the index (`--no-index`),
        # where git reads it as a glob, so `[id].log` passes for a tracked `i.log`; none is in HEAD's anyway,
        # an ignored one being untracked and git indexing no entry named .git. A path counts unless a trusted
        # rule ignores it, so one with no record, or a record steward does not read, counts too; a git that
        # fails refuses (1 says only that no rule matched).
        paths = "\0".join(f"./{path}" for path in asked)
        said = lane("check-ignore", "-v", "-n", "-z", "--no-index", "--stdin", stdin=paths, ok=(0, 1))
    records = said.split("\0")
    kept = {
        path
        for rule, pattern, path in zip(records[::4], records[2::4], records[3::4], strict=False)
        if rule in trusted and pattern[:1] not in ("", "!")
    }
    if hidden := sum(f"./{path}" not in kept for path in ignored):
        found.append(
            (f"{hidden} ignored files that no tracked .gitignore nor the owner's excludes file ignores",)
        )
    if hidden := sum(f"./{path}" not in kept for path in dotted):
        found.append((f"{hidden} entries named .git below the tree's top",))
    return found


def _foreign(worktree: Path, name: str, theirs: Callable[[bytes], bool]) -> bool:
    """Whether the file `name` in a lane's tree, steward's or Claude's, holds what `theirs` refuses, or
    cannot be read as a regular file below the tree (a link or a directory there or on the way counts); gone,
    it holds nothing."""
    try:
        return not theirs(events.contents(worktree / name, whose="steward", top=worktree))
    except FileNotFoundError:
        return False
    except OSError:
        return True


def _claude_lock(text: bytes) -> bool:
    """Whether `text` is the record Claude writes in its lock (`CLAUDE_LOCK`) and no more: a JSON object of
    its session id, pid, process start (optional) and acquisition time, as 2.1.322 writes it, and the hash of
    the machine it runs on (optional), which 2.1.346 adds as 64 hex digits, each of its type, in at most 512
    bytes (2.1.322 writes about 120, 2.1.346 about 200), so no text of the lane's hides there."""
    record = events.parsed(text)
    shape = {"sessionId": str, "pid": int, "procStart": str, "machineHash": str, "acquiredAt": int}
    return (
        len(text) <= 512
        and isinstance(record, dict)
        and {"sessionId", "pid", "acquiredAt"} <= record.keys() <= shape.keys()
        and events.fits(record, shape)
    )


def _work(
    source: Path, launch: dict, slug: str, subs: Iterable[Submodule] = ()
) -> tuple[str | None, list[tuple[str, ...]], list[tuple[str, ...]]]:
    """What removing a lane's tree and its git directory deletes that a retire refuses to: its HEAD, None when
    git cannot read it, its work, each as a refusal's parts in steward's words: uncommitted changes
    (`CHANGES`, refused first while git cannot see all of the tree, `_changed`), what its git directory
    holds beyond a clean tree's (`_unclean`), the commits on HEAD that
    origin, GitHub's repo `slug`, holds at none of its refs (`dispatch.unpushed`), with HEAD, those that only
    refs and reflogs private to the tree hold, and each of those git cannot check (`_unchecked`); and, apart,
    what git said of each it cannot, which a lane's files can make say anything (a line it writes in the
    shared repository's `shallow`), for `_by_hand` to quote after its step. Read through the launch record's
    git directory, never the tree's own `.git`, so it reads the same whether the tree lost its git link or
    lost its directory, which leaves only what the index stages; and the work in each of its checked-out
    submodules `subs` (`_submodule_work`), named with the submodule, behind a marker of its own."""
    gitdir = Path(launch["gitdir"])
    work: list[tuple[str, ...]] = []
    said: list[tuple[str, ...]] = []
    url = None  # one steward cannot ask by counts below, as commits it could not check
    with contextlib.suppress(Refused):
        url = dispatch.origin_url(source, slug)
    try:
        work.extend(_changed(source, launch, url, subs))
    except Unseen:
        raise
    except Refused as error:
        unchecked, quoted = _unchecked("uncommitted changes steward could not check", error)
        work.append(unchecked)
        said.append(quoted)
    own: set[str] = set()
    try:
        held, own = _unclean(source, launch)
        if held:
            work.append((f"what its git directory {gitdir} holds beyond a clean tree's",))
            said.append(Marked(()).marked("Beyond a clean tree's, its git directory holds", _shown(held)))
    except Exception as error:  # any, as a lane writes what is read: it counts, and never stops the retire
        unchecked, quoted = _unchecked(
            f"what its git directory {gitdir} holds, which steward could not list", error
        )
        work.append(unchecked)
        said.append(quoted)
    for sub in subs:
        held, quoted = _submodule_work(source, launch, sub)
        work += held
        said += quoted
    try:
        # What origin holds at any ref, a fork PR's head at refs/pull/<n>/head too, asked of origin itself: a
        # lane may write any remote-tracking ref, and the shared config that names origin's URL and rewrites
        # it (#122). So steward asks GitHub's `slug` by its own URL (`origin_url`), through its own common
        # directory (`dispatch.source_git`), where no lane's rewrite of it applies (`dispatch.git`). The
        # owner's global and system config applies, each `includeIf` of theirs matching as in the repository,
        # save `"hasconfig:remote.*.url:"`, which git before 2.36 never matches, and git 2.36 or newer matches
        # on the remote URLs that config sets and, on a call that may reach origin, the URL steward asks
        # origin by (`origin_url`), never one the repository's config sets.
        url = url or dispatch.origin_url(source, slug)
        listed = dispatch.source_git(source, "ls-remote", url, remote=url).split("\n")
        # Its tips go on stdin, which holds as many as origin has. A tip never fetched here is left out
        # (`--ignore-missing`), and never fetched now, whatever promisor a lane configured (`lane_git`): a
        # commit only such a tip holds counts as not pushed, so the tree is kept.
        tips = sorted({line.partition("\t")[0] for line in listed if line})
        head = dispatch.lane_git(source, launch, "rev-parse", "HEAD")
        # What still holds a commit once the tree is gone, steward's own git in the owner's checkout reads: a
        # shared ref or the checkout's own, by its tip, and a shared reflog or the checkout's HEAD's. A symref
        # holds nothing, as a lane may point one, or a chain of them, into a tree's own refs or HEAD, where it
        # dangles once they go; one into a shared ref holds as that ref. So each tip is read once, a symref's
        # left out, and a symref's tip is that of the ref its chain ends at (`%(symref)`) only when that is a
        # shared one. Only tips are counted, never a ref by its name, a resumed lane's branch neither
        # (`dispatch.unpushed`): of HEAD's commits, what neither that branch nor origin holds is not pushed.
        refs = dispatch.source_git(source, "for-each-ref", "--format=%(refname) %(symref) %(objectname)")
        rows = [line.split(" ") for line in refs.split("\n") if line]
        shared = {name: tip for name, symref, tip in rows if not symref}
        links = {name: shared.get(symref, "") for name, symref, _ in rows if symref}
        _, *held = dispatch.unpushed(launch, shared | links)
        pushed = [*held, *(f"^{tip}" for tip in tips)]
        counted = ["rev-list", "--count", "--ignore-missing", "--stdin"]
        unpushed = int(dispatch.source_git(source, *counted, stdin="\n".join([head, *pushed])))
        # Refs private to the tree hold commits too, and go with it: refs/worktree/*, refs/bisect/*,
        # refs/rewritten/* and the tree's reflogs, HEAD's too (#328). The lane's git names every commit a ref
        # or reflog it reads holds, the shared ones with them, and whatever it warns of, a broken ref say,
        # counts as work (`quiet`); and what it never reads, a pseudo-ref, on files a reflog line dated 0, on
        # reftable a log record under the tree's `worktrees/<tree>/` name, steward reads itself (`own`, #334).
        # Of those, what neither HEAD, counted above, nor a tip or reflog there, nor origin holds goes with
        # the tree; an object no commit is, as the tree AUTO_MERGE names, is none to count. A commit only a
        # shared reflog holds survives the retire, but expires there as git's gc expires reflogs.
        reads = ["rev-list", "--no-walk", "--single-worktree", "--all", "--reflog"]
        named = dispatch.lane_git(source, launch, *reads, quiet=True).split()
        kept = [*named, *own, f"^{head}", *pushed, *(f"^{tip}" for tip in shared.values())]
        reflogs = [*counted, "--single-worktree", "--not", "--reflog"]
        private = int(dispatch.source_git(source, *reflogs, stdin="\n".join(kept)))
    except Refused as error:
        unchecked, quoted = _unchecked("commits steward could not check", error)
        return None, [*work, unchecked], [*said, quoted]
    if unpushed:
        work.append((f"{unpushed} commits not pushed, at HEAD ", Written(head)))
    if private:
        work.append((f"{private} commits not pushed that only the worktree's own refs and reflogs hold",))
    return head, work, said


def _submodule_work(
    source: Path, launch: dict, sub: Submodule
) -> tuple[list[tuple[str, ...]], list[tuple[str, ...]]]:
    """What removing the tree of `launch` deletes of its checked-out submodule `sub` that a retire refuses to,
    as one refusal's parts in steward's words, none when there is none, the submodule named behind a marker
    of its own: its uncommitted changes, as `_work` reads the tree's (`_changed`, refused first while git
    cannot see all of it), what its git directory holds beyond a clean submodule's (`SUBMODULE_CLEAN`), and
    the commits its HEAD, refs and reflogs hold (`SUBMODULE_REFS`) that its GitHub repo `sub.slug` holds on
    none of its branches or tags, asked of GitHub by steward's own URL (`origin_url`), so a commit on none of
    them, the one the tree records too, counts; and each it cannot check. Each branch tip GitHub lists that
    the clone lacks, as its branches gain commits after the lane's setup cloned it, is fetched first, bounded
    by progress (`dispatch.git`'s `grows`), so what it holds counts as pushed; a tag tip never is, as a
    shallow clone lacks its history, which may be long, and one whose commit the clone holds subtracts all
    the same, the tag itself held or not. In a shallow clone, whose cut history no tip reaches there, each
    counted commit no other counted one descends from, until one is not, counts as pushed with the commits
    below it once GitHub's compare API says its repo's default branch reaches it; one only the submodule
    holds (GitHub's 404) or only another branch or a tag reaches stops the asking, as the refusal then
    stands, and still counts, with the commits below it, pushed or not. A full clone, each branch tip
    fetched, holds each branch's history, so no answer could change its count, and none is asked.
    Apart, what made a check fail, whole behind a marker, as its words may name the submodule's path, which a
    lane chose. Every git reads the submodule's git directory through a common directory of steward's
    (`_scratch`), so none reads its config or hooks, and none writes there."""
    work: list[tuple[str, ...]] = []
    said: list[tuple[str, ...]] = []
    gitdir = Path(sub.launch["gitdir"])

    def unchecked(what: str, error: Exception) -> None:
        work.append((f"{what} steward could not check",))
        said.append(Marked(()).marked("Checking it failed", Written(str(error))))

    try:
        work.extend(_changed(source, launch, None, sub=sub))
    except Unseen:
        raise
    except Refused as error:
        unchecked("uncommitted changes", error)
    ids: set[str] = set()
    files: set[str] = set()
    try:
        files = _files(gitdir)
        refs = {path for path in files if SUBMODULE_REFS.fullmatch(path)}
        ids = _ids(gitdir, refs)
        if beyond := {path for path in files - refs if not SUBMODULE_CLEAN.fullmatch(path)}:
            work.append(("what its git directory holds beyond a clean submodule's",))
            said.append(
                Marked(()).marked("Beyond a clean submodule's, its git directory holds", _shown(beyond))
            )
    except Exception as error:  # any, as `_work` counts the tree's
        unchecked("what its git directory holds", error)
    if sub.slug is None:
        work.append(
            ("commits steward could not check, as its URL in HEAD's .gitmodules names no GitHub repo",)
        )
    else:
        try:
            url = dispatch.origin_url(source, sub.slug)
            # Its branches and tags, what "on its remote" means, never a PR's head or merge, which a repo of
            # many PRs holds by the thousand; only the branch tips are fetched, and a tag subtracts only when
            # its commit is in the store; in a shallow clone, a commit subtracts by GitHub's word too (below)
            heads = ("ls-remote", "--heads", "--tags", Written(url))
            listed = dispatch.source_git(source, *heads, remote=url).split("\n")
            refs = [line.partition("\t") for line in listed if line]
            tips = sorted({oid for oid, _, _ in refs})
            branches = sorted({oid for oid, _, name in refs if name.startswith("refs/heads/")})
            walk = ("rev-list", "--ignore-missing", "--exclude=refs/remotes/*", "--all", "--stdin")
            revisions = "\n".join(["HEAD", *sorted(ids), *(f"^{tip}" for tip in tips)])
            with _scratch(source, gitdir) as common:
                lane = functools.partial(dispatch.lane_git, source, sub.launch, common=common)
                # By id, so no ref and no FETCH_HEAD is written, into the scratch's own store, bounded by its
                # growth, so a long fetch that progresses ends; no git runs in the submodule's git directory
                # for the refs of the store it borrows, which would read its config
                # (`core.alternateRefsCommand`), nor in a submodule of its own.
                if branches:
                    fetch = (
                        "fetch",
                        "--no-write-fetch-head",
                        "--no-tags",
                        "--no-recurse-submodules",
                        "--stdin",
                    )
                    off = ("-c", "core.alternateRefsCommand=true")
                    lane(*off, *fetch, Written(url), remote=url, stdin="\n".join(branches), grows=common)
                unpushed = int(lane(*walk, "--count", stdin=revisions))
                if unpushed and "shallow" in files:
                    # A shallow clone's cut history, which no tip reaches there: each counted commit no other
                    # descends from, until one is not, pushed with all below it once GitHub says the repo's
                    # default branch reaches it, never deepening the clone (#470)
                    from steward import pr  # which imports this module

                    walked = [line.split() for line in lane(*walk, "--parents", stdin=revisions).splitlines()]
                    below = {parent for _, *parents in walked for parent in parents}
                    reached = []
                    for commit in (commit for commit, *_ in walked if commit not in below):
                        try:
                            asked = pr._gh("api", f"repos/{sub.slug}/compare/HEAD...{commit}?per_page=1")
                        except Refused as error:
                            if "(HTTP 404)" not in str(error):  # else GitHub's no: a commit it lacks
                                said.append(Marked(()).marked("Checking it failed", Written(str(error))))
                            break
                        if json.loads(asked)["status"] not in ("behind", "identical"):
                            break
                        reached.append(f"^{commit}")
                    if reached:
                        unpushed = int(lane(*walk, "--count", stdin="\n".join([revisions, *reached])))
            if unpushed:
                work.append((f"{unpushed} commits not pushed",))
        except Refused as error:
            unchecked("commits", error)
    if not work:
        return [], said
    own, marked = _joined(work, "; ").split()  # its nested gitlink paths behind a marker of their own
    held = Marked(("work in a submodule (", *own, ")", *marked))
    return [held.marked("The submodule", Written(sub.path))], said


def _unclean(source: Path, launch: dict) -> tuple[set[str], set[str]]:
    """What the git directory of a lane's tree holds beyond a clean tree's, which `git status` never shows and
    the removal deletes (#334): a pending operation's state, a rebase's or merge's autostash, an am's patches,
    a notes merge's resolution, or what no git names, as paths below it and, in a reftable, ref names; and
    apart, the object ids the tree's own refs and their reflogs name there, and in a reftable those of every
    log record, one under a name not the tree's own too, which git never reads back, for `_work` to count. An
    allowlist at every depth, as a list of the states known to hold work misses the next, and a name on it
    admits nothing below it: each file the walk finds (`dispatch.directories`), whatever it holds, unless it
    is a clean tree's (`CLEAN`) or what the repository's ref format reads there of the tree's own refs
    (`OWN_REF`), so `refs`, `logs` and `reftable` admit only that; and on reftable each ref the tables hold,
    MERGE_AUTOSTASH or a name git lists for no command (`WIP_STASH`) too, unless `OWN_REF`. Each own ref is
    read as its file or record holds it, every object id in it, a reflog's old ones too, never through git,
    whose count reads no pseudo-ref. Empty directories hold nothing. Any error raises, for `_work` to count
    as work."""
    gitdir = launch["gitdir"]
    files = {path for path in _files(gitdir) if not CLEAN.fullmatch(path)}
    storage = dispatch.lane_git(
        source, launch, "config", "--local", "--get", "extensions.refstorage", ok=(0, 1)
    ).strip()
    if storage in ("", "files"):  # a ref, or its reflog, as a file below `logs`
        own = {path for path in files if OWN_REF.fullmatch(path.removeprefix("logs/"))}
        return files - own, _ids(gitdir, own)
    if storage != "reftable":
        raise Refusal("a ref format steward does not read")
    # The tables the list names, read as git reads it: a line each, and a list git would refuse, or read
    # otherwise, raises.
    *names, last = _read(Path(gitdir, "reftable/tables.list")).split(b"\n")
    if last or not all(TABLE.fullmatch(name) for name in names):
        raise Refusal("a reftable table list steward cannot read")
    tables = [f"reftable/{name.decode()}" for name in names]
    refs: dict[str, str | None] = {}
    logs: dict[tuple[str, bytes], tuple[str, str] | None] = {}
    for table in tables:
        table_refs, table_logs = _table(Path(gitdir, table))
        refs.update(table_refs)
        logs.update(table_logs)
    held = files - {"HEAD", "refs/heads", "reftable/tables.list", *tables}
    held |= {name for name, oid in refs.items() if oid is not None and not OWN_REF.fullmatch(name)}
    own = {oid for name, oid in refs.items() if oid and OWN_REF.fullmatch(name)}
    # Every live log record's ids count, whatever its name: `reflog write` also puts one here under
    # `worktrees/<tree>/…`, which git never reads back.
    own |= {oid for ids in logs.values() if ids for oid in ids}
    return held, own


def _files(gitdir: str | Path) -> set[str]:
    """Each file below the git directory `gitdir`, by its path there, found by a walk that follows no link and
    stops at steward's bounds (`dispatch.directories`); empty directories hold none. Any error raises."""
    files = set()
    for at, _, entries, error, _ in dispatch.directories(
        str(gitdir), dispatch.GIT_DIR_ENTRIES, dispatch.DEEPEST
    ):
        if error:
            raise error
        below = os.path.relpath(at(), gitdir)
        files.update(
            os.path.normpath(os.path.join(below, entry.name))
            for entry in entries
            if not entry.is_dir(follow_symlinks=False)
        )
    return files


def _ids(gitdir: str | Path, paths: Iterable[str]) -> set[str]:
    """Every object id the files `paths` below `gitdir` hold, a reflog's old ones too, as the files hold them,
    never through git."""
    return {
        oid.decode() for path in paths for oid in re.findall(rb"[0-9a-fA-F]{40,}", _read(Path(gitdir, path)))
    }


def _table(table: Path) -> tuple[dict[str, str | None], dict[tuple[str, bytes], tuple[str, str] | None]]:
    """What the reftable `table` holds, read as git's own reader (v2.56) reads its documented format
    (`reftable.adoc`), version 1 or 2, so that no record it holds, one no git command lists too, is missed:
    each ref name, with the object id it names, the tag's for a peeled one, "" for a symref and None for a
    deletion; and each log record, by its name and update index, with its old and new object ids, or None for
    a deletion. A later table in the list overrides both as git reads them. A table git would refuse, or
    that this walk reads otherwise than git's lookup by name, raises (`Refusal`): a block longer than the
    block size, a restart at no record the walk decoded, a ref index whose footer position or entry offsets
    name a block the walk did not read, a prefix longer than the last name, names out of order or holding a
    NUL, a log block that does not inflate to its length, a footer that does not repeat the header or fails
    its CRC, as does one that is no file (`_read`). The keys and order of a ref index's entries are not
    checked: git writes them in order, and a lane that forged them could as well delete its commits."""
    data, refs, logs, pos = _read(table), dict[str, str | None](), {}, 0

    def varint(block: bytes) -> int:
        nonlocal pos
        value = block[pos] & 0x7F
        while block[pos] & 0x80:
            pos += 1
            value = (value + 1) << 7 | block[pos] & 0x7F
        pos += 1
        return value

    try:
        header, footer = {1: (24, 68), 2: (28, 72)}[data[4]]
        tail = data[-footer:]
        if data[:4] != b"REFT" or len(data) < header + footer or tail[:header] != data[:header]:
            raise ValueError("no reftable")
        if zlib.crc32(tail[:-4]) != int.from_bytes(tail[-4:], "big"):
            raise ValueError("a footer git refuses")
        size, index = int.from_bytes(data[5:8], "big"), int.from_bytes(tail[header : header + 8], "big")
        hashed = 20 if data[4] == 1 else {b"sha1": 20, b"s256": 32}[data[24:28]]
        end, at, last, walked, pointed = len(data) - footer, 0, b"", {ord("r"): set(), ord("i"): set()}, set()
        # The ref blocks, then, where the footer names a ref index, which git writes past 3 ref blocks, the
        # index blocks after them, every level's: a lookup follows its entries, a walk does not.
        for block in b"ri" if index else b"r":
            while at < end and data[start := at + (header if at == 0 else 0)] == block:
                walked[block].add(at)
                # Its length, from `at`, the file's header too.
                length = int.from_bytes(data[start + 1 : start + 4], "big")
                if not start + 4 < at + length <= end or (size and length > size):
                    raise ValueError("a block past its table or its block size")
                restarts = int.from_bytes(data[at + length - 2 : at + length], "big")
                stop, pos, name, fresh = at + length - 2 - 3 * restarts, start + 4, b"", set()
                while pos < stop:
                    record, prefix, suffixed = pos - at, varint(data), varint(data)
                    if not prefix:
                        fresh.add(record)
                    elif prefix > len(name):
                        raise ValueError("a prefix past the last name")
                    name, pos = name[:prefix] + data[pos : pos + (suffixed >> 3)], pos + (suffixed >> 3)
                    if block == ord("i"):  # the last name of a block, and that block's offset
                        if suffixed & 7:
                            raise ValueError("an index record of a value type no git writes")
                        pointed.add(varint(data))
                        continue
                    if name <= last or b"\0" in name:
                        raise ValueError("a name out of order, or one git reads as another")
                    varint(data)  # its update index
                    kind, last = suffixed & 7, name
                    oid = data[pos : pos + hashed].hex() if kind in (1, 2) else "" if kind == 3 else None
                    if kind == 3:  # a symref: its target
                        target = varint(data)  # read before `pos` is, which it moves
                        pos += target
                    elif kind in (1, 2):  # one object id, or a tag's and the one it peels to
                        pos += kind * hashed
                    elif kind:
                        raise ValueError("a value type no git writes")
                    refs[name.decode("utf-8", "surrogateescape")] = oid
                starts = {
                    int.from_bytes(data[stop + 3 * i : stop + 3 * i + 3], "big") for i in range(restarts)
                }
                if pos != stop or not starts <= fresh:
                    raise ValueError("a record past its block, or a restart at none the walk read")
                # The next block: past the padding to the block size, or right after this one where none
                # follows, as git's reader finds it.
                at += size if size and (at + length >= end or not data[at + length]) else length
        # A lookup starts at the index the footer names and lands only on blocks the walk read.
        if index and (index not in walked[ord("i")] or not pointed <= walked[ord("r")] | walked[ord("i")]):
            raise ValueError("a ref index that leads a lookup to a block the walk did not read")
        # The log blocks, from where the footer names them, or right after the header in a table of logs
        # alone: each deflated after its first 4 bytes, the next right after it, as git's reader finds it.
        at = int.from_bytes(tail[header + 24 : header + 32], "big")
        while at < end and data[start := at + (header if at == 0 else 0)] == ord("g"):
            inflated, length = zlib.decompressobj(), int.from_bytes(data[start + 1 : start + 4], "big")
            block = inflated.decompress(data[start + 4 : end])
            # Its length, from `at`, the file's header too, its own 4 bytes inflated.
            if not inflated.eof or start - at + 4 + len(block) != length:
                raise ValueError("a log block git refuses")
            at, restarts = end - len(inflated.unused_data), int.from_bytes(block[-2:], "big")
            stop, pos, key = len(block) - 2 - 3 * restarts, 0, b""
            while pos < stop:
                prefix, suffixed = varint(block), varint(block)
                key, pos = key[:prefix] + block[pos : pos + (suffixed >> 3)], pos + (suffixed >> 3)
                ids = None
                if suffixed & 7 == 1:  # an update: the old and new ids, then who, when and why
                    ids = (block[pos : pos + hashed].hex(), block[pos + hashed : pos + 2 * hashed].hex())
                    pos += 2 * hashed
                    for _ in ("name", "email"):
                        field = varint(block)  # read before `pos` is, which it moves
                        pos += field
                    varint(block)  # the time, then its zone
                    pos += 2
                    field = varint(block)  # the message
                    pos += field
                elif suffixed & 7:
                    raise ValueError("a log value type no git writes")
                logs[key[:-9].decode("utf-8", "surrogateescape"), key[-8:]] = ids
            if pos != stop:
                raise ValueError("a log record past its block")
    except (LookupError, ValueError, zlib.error):
        raise Refusal("a reftable table steward cannot read") from None
    return refs, logs


def _read(path: Path) -> bytes:
    """The file `path` in a lane's git directory, whole, opened through no link and without blocking, so a
    FIFO there never stops the retire; one that is no regular file raises (`Refusal`). A file of gigabytes a
    lane wrote costs as much memory, and at worst fails, which `_work` counts as work."""
    with open(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as file:
        if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
            raise Refusal("a file in its git directory that is no file steward can read")
        return file.read()


def _unchecked(what: str, error: Exception) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """`what` steward could not check, as a refusal's parts, with the words of `error` that steward wrote, up
    to its first marker (`Marked`), such as the git that failed, or else to its first part steward did not
    write (`Written`); and apart, the rest, from that marker on, or that part on behind `Git said`, what git
    said, which a lane's files can make say anything, for a refusal to quote only after its whole step
    (`_by_hand`, #314)."""
    parts = dispatch.parts(error)
    own, quoted = Marked(parts).split()
    if not quoted:
        cut = next((at for at, part in enumerate(parts) if isinstance(part, Written)), len(parts))
        own = (*parts[: cut - 1], parts[cut - 1].removesuffix(": ")) if cut else ()
        quoted = Marked(()).marked("Git said", *parts[cut:])
    return (what, *((" (", *own, ")") if own else ())), quoted


def _by_hand(launch: dict, work: list[tuple[str, ...]], said: list[tuple[str, ...]]) -> Marked:
    """The owner's way out of a refusal to remove a lane's tree, as a refusal's parts: first `work`, what
    `_work` found there, in steward's words, since the step deletes it, then the removal of the tree's
    directory and its git directory, as the launch record names them (`dispatch.resolved`), so the next
    retire finds no tree to check and removes what git still lists, and only then, behind a fixed marker,
    `said`, what git said (`Marked`, #314). Removing the directory alone leaves the git directory, whose
    HEAD, index and `modules` that retire checks."""
    own, marked = _joined(work, ", ").split()  # a submodule's work, its path behind a marker of its own
    named = ("its removal deletes the work there (", *own, "); ") if work else ()
    step = f"keep what you need; {_removal(dispatch.resolved(launch))}; then retire the lane"
    return Marked((*named, step, *marked, *_joined(said)))


def _removal(paths: list[Path]) -> str:
    """The words, never a command, that remove `paths` and all they hold, whichever of them is still there:
    once no directory above them is a link, the check `dispatch.followed` makes, their own directories made
    readable, writable and searchable, which a deletion alone cannot always remove, and a link among them, a
    path itself too, deleted alone. No command: every one that deletes follows a link on the path it is given.
    The paths are the launch record's real ones (`dispatch.resolved`), never a lane's."""
    return (
        f"check that no directory above {', '.join(map(str, paths))}, from / down, is a link, then make the "
        "directories in each readable, writable and searchable by you (u+rwx) and delete it with all it "
        "holds, a link alone, never what it points to"
    )


def _check_names(source: Path, repo: config.Repo, args: argparse.Namespace, pr: str | None) -> None:
    """Refuse the start's base or branch unless the lane works on it as named, before the lane id, so a
    refused start writes nothing. The branch is `--branch`, a new lane branch (`LANE_BRANCH`), or `pr`, for
    any lane but a gate: origin's `refs/heads/<pr>` (`pr_branch`). Steward's own git names the branch as
    `refs/heads/<branch>` and `refs/remotes/origin/<branch>`, or where git reads only a branch name, so no
    other ref of its short name, now or once a fetch or the lane makes one, changes what steward reads. Nor
    does a ref of another case or normalization: each ref the start reads or writes is the one of its bytes,
    as on a case-sensitive store."""
    if args.branch is not None and not LANE_BRANCH.fullmatch(args.branch):
        refusal = Marked((f"--branch is not a new lane branch: {LANE_BRANCH_IS}",))
        raise Refusal(*refusal.marked("The branch", Written(args.branch)))
    what, branch = ("--branch", args.branch) if args.branch is not None else (f"PR #{args.pr}'s branch", pr)
    base = ("--base", args.base) if args.base is not None else ("default_branch", repo.default_branch)
    # The base, and a PR's branch: git expands a shorthand like @{-1} only later, into a name this check never
    # saw, and refuses a name like -x or an empty one, which is never read as absent. One that is not UTF-8
    # git takes, but steward's records and briefs hold only UTF-8.
    for option, name in [base, (what, branch)] if branch is not None else [base]:
        if dispatch.escaped(name) != name:  # shown escaped once scrubbed, as every refusal (`run`)
            raise Refusal(*Marked((f"{option} is not UTF-8",)).marked("The branch", Written(name)))
        if reason := _uncarried(option, name):  # the preamble names the branch, and a new one's base
            raise Refused(reason)
        read = dispatch.source_git(
            source, "check-ref-format", "--branch", Written(name), errors="surrogateescape"
        )
        if read != name:
            refusal = Marked((f"{option} is not taken as given",)).marked("The branch", Written(name))
            raise Refusal(*refusal.marked("Git reads it as", Written(read)))
    # No ref the start or the lane reads or writes opens another's loose file or directory, nor does its
    # reflog (`dispatch.unfolded`): the lane's branch, a new steward/<lane id> by its directory as its id is
    # made later, the ref its push writes under the upstream `add_worktree` sets, and what it starts from.
    # Checked last, after the checks of its names below, which find a twin whatever the filesystem.
    # Each as its parts, so the refusal names the path the start reads only where that is steward's own.
    if args.kind == "gate":
        refs = {(f"refs/remotes/origin/pr/{args.pr}",)}
    else:
        own = (Written(pr),) if pr else ("steward",)
        if args.branch is not None:  # steward/ is steward's: every lane branch starts with it (`LANE_BRANCH`)
            own = ("steward/", Written(args.branch.removeprefix("steward/")))
        refs = {
            ("refs/heads/", *own),
            ("refs/remotes/origin/", *own),
            ("refs/remotes/origin/", Written(pr or base[1])),
        }
    if branch is None:  # a gate, or steward/<lane>, a new lane branch by its id
        dispatch.unfolded(source, refs)
        return
    # origin's default as the clone last saw it, read locally: no network round trip on a start. The full
    # refname, since a short one turns ambiguous when a local branch or tag is named origin/<default>.
    head = dispatch.source_git(
        source, "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD", check=False, errors="surrogateescape"
    )
    bases = {args.base, repo.default_branch, head.removeprefix("refs/remotes/origin/")} - {None, ""}
    # Folded, whatever the filesystem: where it folds case and normalization, refs/heads/MAIN is main's file.
    if dispatch.folded(branch) in {dispatch.folded(each) for each in bases}:
        refusal = Marked((f"{what} is a base branch; a lane never works on one",))
        raise Refusal(*refusal.marked("The branch", Written(branch)))
    # And a local branch, loose or packed, held or not: there -b would write Fix's file, or move its tip. The
    # names come NUL-ended, as data, since one may hold any other whitespace, and as their bytes, so one that
    # is not UTF-8, never the branch's twin, is never taken for one. Only the one of the same bytes is the
    # lane's own.
    heads = dispatch.source_git(
        source, "for-each-ref", "--format=%(refname)%00", "refs/heads/", errors="surrogateescape"
    )
    for ref in (each.lstrip("\n") for each in heads.split("\0")):
        name = ref.removeprefix("refs/heads/")
        if dispatch.folded(name) == dispatch.folded(branch) and name != branch:
            refusal = Marked((f"{what} differs only in case or normalization from a local branch",))
            refusal = refusal.marked("The branch", Written(branch))
            raise Refusal(*refusal.marked("The local branch", Written(name)))
    dispatch.unfolded(source, {*refs, ("refs/remotes/origin/HEAD",)})


def _repo(project: config.Config, name: str | None) -> config.Repo:
    if name is None:
        if len(project.repos) != 1:
            raise UsageError(f"pass --repo: the project has {len(project.repos)} repos")
        return project.repos[0]
    for repo in project.repos:
        if repo.name == name:
            return repo
    raise UsageError(f"no repo {name!r} in project.toml ({', '.join(repo.name for repo in project.repos)})")


def _lane(root: Path, lane: str) -> lanes.Lane:
    found = lanes.read(root, lane)
    if found is None:
        raise Refused(f"no lane {lane} in {root}")
    return found


def _own_lane(root: Path, environ: Mapping[str, str]) -> str:
    """Inside a lane: the lane `environment.role` names."""
    lane = environment.role(environ, working_dir(), root, lanes.records(root))[1]
    if not lane:
        raise Refused("not in a lane: STEWARD_LANE is unset and the cwd is in no lane's worktree")
    return lane


def list_lanes(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    connection = cache.refresh(root)
    try:
        where = "" if args.all else "WHERE status != 'retired'"
        rows = [
            dict(row) for row in connection.execute(f"SELECT * FROM lanes {where} ORDER BY started_at, id")
        ]
    finally:
        connection.close()
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    for row in rows:  # a lane.started may lack any of these (#483)
        where = f"PR #{row['pr']}" if row["pr"] else row["branch"] or "-"
        kind, repo, agent = (row[key] or "-" for key in ("kind", "repo_id", "agent"))
        line = f"{row['id']}  {kind:<11}  {row['status']:<8}  {repo}  {where}  {agent}"
        print(log.shown(line))
    return 0


def show(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    ident = lanes.resolve(root, args.lane, owner=False)
    connection = cache.refresh(root)
    try:
        row = connection.execute("SELECT * FROM lanes WHERE id = ?", (ident,)).fetchone()
        history = [
            dict(event) for event in cache.query(connection, subject=lanes.subject(ident), fenced=True)
        ]
    finally:
        connection.close()
    if row is None and not history:
        raise Refused(f"no lane {args.lane} in {root}")
    lane = dict(row) if row else {"id": ident}
    launch = lanes.record(root, ident) or {}
    if (launch.get("supervisor") or {}).get("tmux"):  # its server, an earlier steward's lane's too (#228)
        lane["server"] = str(plain.socket(launch, environ))
    # Each fenced event marked (`cache.FENCED`), as `steward log` and the viewer mark it: never applied
    if args.json:
        shown = [{**events.parsed(event["line"]), "fenced": bool(event["fenced"])} for event in history]
        print(json.dumps({"lane": lane, "events": shown}, indent=2))
        return 0
    for key, value in lane.items():
        if value is not None:
            print(log.shown(f"{key}: {value}"))
    for event in history:
        kind = f"{event['kind']} (fenced)" if event["fenced"] else event["kind"]
        print(log.shown(f"{event['ts']}  {event['actor']}  {kind}  {event['data']}"))
    return 0


def send(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    lane = lanes.resolve(root, args.lane)
    print(log.inert(_owner_backend(root, lane, environ).send(lane, _body(args.body))))  # Orca's message id
    return 0


def reply(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    lane = lanes.resolve(root, args.lane)
    state = _lane(root, lane)
    ask = args.ask or state.open_ask()
    if ask is None:
        raise Refused(f"lane {args.lane} has no unanswered ask")
    if ask not in state.asks:
        raise Refused(f"lane {args.lane} has no ask {ask}")
    print(log.inert(_owner_backend(root, lane, environ).reply(lane, ask, _body(args.body))))
    return 0


def retire(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    from steward import expect  # which imports this module

    lane = lanes.resolve(root, args.lane)
    try:
        print(_retire(root, lane, args.agent_stopped, environ, by_hand=args.by_hand))
        code = 0
    except Kept as kept:
        said = recordable(*dispatch.parts(kept))
        print(
            log.inert(f"steward lane retire: stopped {lane}, not retired{kept.held}: {said}"), file=sys.stderr
        )
        code = 1
    # On every return, "already retired" too: a lane retired before retire closed them, or a retire cut off
    # after its event, would otherwise keep its expectations open and OVERDUE for good.
    expect.close_lane(root, environ, lane)
    return code


class Kept(Refusal):
    """A retire that stopped the lane and kept its worktree (`_retire`): its parts say why, and `held`, a
    clause for the line that says so, what the tree takes on disk while it is there (#687)."""

    held = ""


def _retire(
    root: Path,
    lane: str,
    agent_stopped: bool,
    environ: Mapping[str, str],
    *,
    by_hand: bool = False,
    park: bool = False,
) -> str:
    """Retire the lane: stop its agent, then remove its worktree unless it holds work, and record it retired;
    returns what to print, or raises Kept, the lane stopped, naming what is kept. To `park` it (`handoff
    --park`), origin's branch must also hold its HEAD, whose tip it records as parked with its brief and
    report (`_parked`)."""
    # What is stopped and removed is this host's launch record's: a lane may forge its lane.started's worktree
    # and repo, its supervisor's pid and its dispatch, and even a lane.retired that would skip the stop.
    launch = lanes.record(root, lane)
    if launch is None:
        if _lane(root, lane).status == "retired":
            return f"{lane} is already retired"
        if not by_hand:
            raise Refused(
                lanes.LEGACY.format(lane=lane) + f"; stop its agent and remove its worktree yourself, then "
                f"`steward lane retire {lane} --by-hand`"
            )
        lanes.append(root, lane, "lane.retired", {"by_hand": True}, environ, by="root")
        return f"retired {lane} (by hand: nothing stopped or removed)"
    backend = BACKENDS[launch["backend"]](root, environ)
    with _held_off(root), lanes.locked(root, lane):  # never while a restart runs
        # As it is now: a start in flight, or another retire, records under this lock.
        launch = lanes.owned(root, lane)
        if launch.get("retired"):
            # A retire cut off between its record and its event leaves the event to this one. Only root's
            # receipt counts, in whatever form an older steward wrote it; one the lane wrote does not.
            if not any(
                row["kind"] == "lane.retired" and row["actor"] == "root" for row in lanes.history(root, lane)
            ):
                _retired(root, lane, environ)
            _parked(root, lane, environ)  # and a park cut off between the two, to its event
            # What a retire before #427 left of its agent's, which `doctor` names (`lane.tmp`)
            if left := _agent_tmp(launch, environ):
                raise Refused(f"{lane} is retired, but could not remove {recordable(*left[0])}")
            return f"{lane} is already retired"
        launch = _completed(root, lane, launch)
        kept = _stop(backend, lane, launch, agent_stopped)
        reasons: list[tuple[str, ...]] = [kept] if kept else []
        head = launch.get("removing")  # what is left of a removal that took the link keeps its receipt
        worktree = Path(launch["worktree"]) if launch.get("worktree") else None
        gitdir = Path(launch["gitdir"]) if launch.get("gitdir") else None
        # A tree a lane made a link on the way to or inside its git directory, or whose path leads elsewhere
        # than at its start, is never read, as no git of steward's runs there (`lane_git`): its removal
        # refuses, naming why (`_remove`).
        followed = worktree is not None and dispatch.followed(launch) is not None
        # What of the shared store git reads and the owner cannot, after the stop above and before any git of
        # the retire's, as a resume (#104)
        if (
            not reasons
            and worktree
            and not followed
            and (cause := dispatch.unreadable_store(root / "src" / launch["repo"]))
        ):
            reasons.append((f"the worktree {worktree}: ", *cause.then(", then retire the lane")))
        present = not followed and worktree is not None and worktree.exists()
        # A tree whose directory is gone took its files with it, but its git directory (recorded only once the
        # tree is), while steward counts it as a worktree's, holds its HEAD, its index and its submodules' git
        # directories, which the removal would delete. One steward counts as no worktree's, its HEAD or
        # `gitdir` gone, is leftovers only once a removal of steward's took its link (`removing`): a lane that
        # deleted its HEAD or `gitdir` itself may have left work in the rest.
        listed = (
            not followed
            and gitdir is not None
            and (dispatch.counts_as_worktrees(gitdir) or (gitdir.is_dir() and not launch.get("removing")))
        )
        if not reasons and (present or listed):
            linked = not present or dispatch.whole(worktree, gitdir)
            # A tree whose git link is gone, or was never recorded (a start cut off before it recorded the git
            # directory, or an older steward's record), is refused: the tree's own `.git` is the lane's to
            # redirect. Only a removal of steward's that took the link (`removing`, see `_remove`) says it
            # holds no work: an earlier retire's, which found it clean and pushed at that head, its agent
            # stopped, or a refused start's, before any agent ran there. A link lost any other way may have
            # left work that only its git directory still reads, and the step deletes (#70, #79, #112).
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
                        *_by_hand(launch, [], []),
                    )
                )
            elif not head:
                try:
                    # Work is what its removal deletes (`_work`), its checked-out submodules' too; a tree with
                    # submodules steward cannot check is refused first.
                    slug = _slug(root, lane, launch)
                    source = root / "src" / launch["repo"]
                    subs = _submodules(source, lane, launch, slug)
                    head, work, said = _work(source, launch, slug, subs)
                    if not linked:
                        says = " lost its git link, though no removal of steward's took it; "
                    elif not work:
                        says = None
                    elif not present:
                        says = ", its directory gone, holds work; "
                    elif index:
                        says = " holds work; commit and push it, then retire the lane; otherwise, "
                    else:  # a commit there would delete every file of HEAD's it does not add
                        says = " has no index and holds work; "
                    if says:
                        reasons.append((f"the worktree {worktree}{says}", *_by_hand(launch, work, said)))
                except Refused as error:
                    reasons.append(dispatch.parts(error))
        tip = None
        if park and not reasons:  # after every check of the tree: its HEAD is the one checked
            tip, unparked = _on_branch(root, lane, launch, head)
            reasons += [unparked] if unparked else []
        if not reasons:
            reasons = [("could not remove ", *what) for what in _remove(root, lane, backend, launch, head)]
        if reasons:  # stopped, so `watch lanes` never takes the lane its owner stopped for dead
            reason = _joined(reasons)
            lanes.append(root, lane, "lane.stopped", {"reason": plain.fitted(*reason)}, environ, by="root")
            refusal = Kept(*reason)
            if present and worktree.is_dir():  # never a tree that leads through a link (`followed`)
                refusal.held = f", its worktree kept ({dispatch.disk_use(worktree)})"
            raise refusal
        if tip:  # before the retire, so one cut off after it is recorded parked again (above)
            lanes.update_record(root, lane, parked=tip)
        run = _retired(root, lane, environ)
        _parked(root, lane, environ)
    from steward import expect, inbox, watch  # which import this module

    # Once the lane's lock is free, as the pull may log its messages; the watcher, the mailbox's one
    # consumer while it runs, pulls the Run next.
    if run and not watch.running(root, "inbox"):
        expect.close_lane(root, environ, lane)  # first, as the pull may wait on Orca while one falls due
        try:
            why = inbox.deliver(root, environ, actor="root")[0].get(run)
        except ERRORS as error:  # a message of a locked lane, say: the lane is retired all the same
            why = ("its pull failed, so it stays kept for the next one: ", *dispatch.parts(error))
        if why:
            print(log.shown(f"steward lane retire: Orca's Run {run}: {recordable(*why)}"), file=sys.stderr)
    return f"retired {lane}"


def _retired(root: Path, lane: str, environ: Mapping[str, str]) -> str | None:
    """Retire the lane on this host's record, then in the log. The receipt is the record's: the worktree, and
    the head its removal took (`removing`, see `_remove`), so a later retire can append it when this append
    failed. The caller holds the lane's lock. Once no live lane records the lane's Orca Run, that Run is
    kept, so a pull reads what the lane sent before its agent stopped (#143): after the record, so of two
    retires ending a Run's last two lanes at once, at least one keeps it. Returns that Run."""
    from steward import inbox  # which imports this module

    record = lanes.update_record(root, lane, retired=True)
    run = record.get("run") if record["backend"] == "orca" else None
    if run and run not in lanes.orca_runs(lanes.records(root)):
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
        return launch.get("slug") or _repo(config.load(root), launch["repo"]).slug
    except (UsageError, ConfigError) as error:
        raise Refusal(
            f"lane {lane}'s record names no GitHub repo, and project.toml has none for {launch['repo']}: ",
            *dispatch.parts(error),
        ) from None


def _on_branch(
    root: Path, lane: str, launch: dict, head: str | None
) -> tuple[str | None, tuple[str, ...] | None]:
    """What a park (`_retire`) records of the lane, its agent stopped and its tree checked, at its HEAD as
    checked, `head`: origin's tip of its branch, by the exact ref, fetched from its repo (`_slug`) as a start
    fetches it, once that tip holds `head`; a gate's `head`, which it gates detached. Else None, and why the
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
        url = dispatch.origin_url(source, _slug(root, lane, launch))
        tip = dispatch._fetch(source, url, ("refs/heads/", name), ("refs/remotes/origin/", name))
        held = dispatch._contains(source, tip, head)
    except Refused as error:
        return None, (must, *dispatch.parts(error))
    if not held:
        push = f"it does not; push its HEAD there from its worktree {launch['worktree']}, then park it again"
        unpushed = Marked((must, f"{push} with `steward handoff --park`"))
        return None, unpushed.marked("The branch", name).marked("Its HEAD", Written(head))
    return tip, None


# What a `lane.parked` holds, each also None, as `_parked` writes it: the commit origin's branch of the lane
# was at, which its park checked holds its HEAD, and its report. All else a redispatch starts the lane from is
# its root `lane.started`'s (`briefed`).
PARKED = {"head": str, "report": str}
# What `redispatch` reads of a root `lane.started`, each also None, as `start` writes it
STARTED = {
    **dict.fromkeys(("repo", "branch", "base", "head", "model", "effort"), str),
    "pr": int,
    "issue": int,
}


def digested(started: Mapping) -> str:
    """The digest of what a redispatch starts a lane from, of all its `lane.started` holds (DESIGN §2): its
    kind, agent and brief, and each field of STARTED, as canonical JSON. `start` records it on the launch
    record, and the release of `handoff --park` carries it to the next machine in the lease
    (`lease.Lease`)."""
    fields = {key: started.get(key) for key in ("kind", "agent", "spec", *STARTED)}
    return hashlib.sha256(json.dumps(fields, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _unrecorded(root: Path, lane: str, launch: Mapping | None) -> bool:
    """Whether a park (`_retire`) recorded on this host's launch record, `launch`, the tip it checked, and
    the log holds no `lane.parked` of root's for the lane yet: a park cut off before its event, which
    `_parked` records."""
    return bool(launch and launch.get("parked")) and not any(
        row["kind"] == "lane.parked" and row["actor"] == "root" for row in lanes.history(root, lane)
    )


def _parked(root: Path, lane: str, environ: Mapping[str, str]) -> None:
    """Record the lane parked (`lane.parked`), once, when a park (`_retire`) recorded on this host's launch
    record the tip it checked (`parked`): with that tip and the latest report it opened, which a redispatch
    starts it again from, on any machine; vouched for first, by its start's digest, in the vouch record
    (`lease.vouching`), which the release of `handoff --park` carries. The caller holds the lane's lock."""
    launch = lanes.owned(root, lane)
    if not _unrecorded(root, lane, launch):
        return
    if launch.get("started"):  # an older steward's record holds none, so nothing vouches for it
        with lease.vouching(root) as found:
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


class Redispatch(NamedTuple):
    """What `redispatch` gives `start` of the parked lane it starts a lane in place of."""

    lane: str  # the parked lane, whose vouch the start uses up (`lease.vouching`)
    digest: str  # the digest of its start the vouch carries
    spec: str  # its brief, as its root `lane.started` names it, which the new lane's records as its own
    preamble: str  # the redispatch preamble, which the new lane's brief holds before `spec`
    head: str  # the commit its branch, or a gate's PR, must be at on origin (`resolve_target`'s `at`)


def briefed(root: Path, lane: str, digest: str | None, remedy: str) -> tuple[dict, str]:
    """The lane's `lane.started` whose `digested` is `digest`, the one its start wrote, and the brief it
    names, read from its blob, whose content the store checks against its hash: what a redispatch starts the
    lane again from, never what a lane wrote, which may be a start of root's in form, backdated (DESIGN §2).
    Refused, naming the lane, then `remedy`, when there is no such event or its brief cannot be read here."""
    rows = lanes.history(root, lane)
    started = next(
        (
            data
            for row in rows
            if row["kind"] == "lane.started" and digested(data := lanes.event_data(row)) == digest
        ),
        None,
    )
    try:
        if started is None or not isinstance(started.get("spec"), str):
            raise Refused("no `lane.started` in the log here is the start steward recorded of it")
        return started, blobs.get(root, started["spec"]).decode(errors="surrogateescape")
    except (Refused, blobs.BlobError) as error:
        unread = Marked((f"lane {lane}'s brief cannot be read here: ",)).then(*dispatch.parts(error))
        raise Refusal(*unread.then(remedy)) from None


def redispatch(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    """Start a fresh lane in place of a parked one, on this machine, from what root recorded of it in the log
    (DESIGN §2): its kind, repo, PR, issue, agent, model, effort and brief, from its `lane.started`, the model
    and effort unless `--model` and `--effort` name others; after the redispatch preamble, which names the
    report its `lane.parked` records; on its branch, from its base, a PR's read from origin (`pr_branch`), at
    exactly the head that event records, or the one `--head` names; a gate on the head its brief names, which
    `--head` cannot change; in a fresh worktree (`start`). Only a lane the vouch record vouches for
    (`lease.vouched`), from the start whose digest it carries, as a lane may write the log, and only once:
    the start uses the vouch up before it starts the agent, recording the new lane on it; a start cut off
    before that refuses, by the new lane's record (`redispatching`), until that lane is retired. Under its
    lock, so one redispatch of it runs at a time here; the lease lets one machine at a time start lanes."""
    if args.head is not None and not dispatch.SHA.fullmatch(args.head):
        raise UsageError(f"--head must be a full commit SHA, not {args.head!r}")
    old = lanes.resolve(root, args.lane, owner=False)
    if not lanes.NAME.fullmatch(old):  # before its lock, a file of its name, and any line that names it
        lists = "; name one that `steward now` lists"
        named = Marked((f"steward redispatches only a lane id it writes, which this is not{lists}",))
        raise Refusal(*named.marked("The id", Written(shlex.quote(old))))
    with lanes.locked(root, old):
        state, (digest, used) = _lane(root, old), lease.vouched(root).get(old, (None, None))
        if used:  # its start, which holds this lock, launched an agent or never will (`launched`)
            launched = (lanes.record(root, used) or {}).get("launched", True)
            if launched and not any(  # a start cut off before its `lane.redispatched`: logged now
                row["kind"] == "lane.redispatched"
                and row["actor"] == "root"
                and lanes.event_data(row).get("as") == used
                for row in lanes.history(root, old)
            ):
                lanes.append(root, old, "lane.redispatched", {"as": used}, environ, by="root")
            follow = (
                f"it carries the work, so follow it with `steward lane show {used}`"
                if launched
                else f"its start launched no agent, so retire it with `steward lane retire {used}`, then "
                "start a lane for its work with `steward lane start`"
            )
            raise Refused(f"lane {old} is redispatched already, as lane {used}; {follow}")
        # A start of its redispatch cut off before it used the vouch, so before it launched an agent
        if left := sorted(
            (lane, launch["launched"])
            for lane, launch in lanes.records(root).items()
            if launch.get("redispatching") == old and not launch.get("retired")
        ):
            (new, launched), *_ = left
            raise Refused(
                f"lane {old}'s redispatch as lane {new} was cut off before it used the vouch, so before its "
                f"agent could start (its launch record: launched {str(launched).lower()}); retire that lane "
                f"with `steward lane retire {new}`, then redispatch lane {old} again"
            )
        if state.status != "parked":
            follow = (
                f"its park was cut off before it recorded it parked; `steward lane retire {old}` records "
                "that, then redispatch it again"
                if _unrecorded(root, old, lanes.record(root, old))
                else f"follow it with `steward lane show {old}`, which shows the lane redispatched in its "
                "place too, and, for a lane parked on another machine, its park once Syncthing has brought it"
            )
            raise Refused(
                f"lane {old} is {state.status}, not parked, so nothing of it waits for a redispatch; {follow}"
            )
        if digest is None:  # `steward resume` records it from the release it takes the lease over from
            raise Refused(
                f"lane {old} is no lane this host's vouch record holds, which `steward resume` fills from "
                "the release it takes the lease over from, so steward starts nothing from it; run `steward "
                "resume` here until it finishes, which is safe again, then redispatch the lane again; if "
                "that still refuses, no release vouched for it: start a lane for its work with `steward lane "
                "start`"
            )
        started, spec = briefed(
            root, old, digest, "; once Syncthing has brought it, redispatch the lane again"
        )
        parked, kind = state.parked, started.get("kind")
        # As steward writes each: the agent, which a plain start runs, one of steward's own. The vouch
        # carries the start, so one this steward cannot run waits for one that can, never a `lane start`
        # while a release may carry the vouch on to a redispatch elsewhere
        if not (
            events.fits(started, STARTED)
            and kind in config.LANE_KINDS
            and started.get("agent") in config.AGENTS
        ):
            raise Refused(
                f"lane {old}'s start in the log names what this steward does not start, so steward starts "
                "nothing from it; redispatch it with a steward that starts that kind and agent"
            )
        gate, pr = kind == "gate", started.get("pr")
        if gate and args.head is not None:
            raise UsageError(
                f"--head is not for a gate: lane {old}'s brief names the head it gates; to gate another "
                "head, start a gate with a brief of its own (`steward lane start --kind gate`)"
            )
        # A park steward never writes is a lane's, in root's form: no head or report is taken from it
        if not (
            events.fits(parked, PARKED)
            and dispatch.SHA.fullmatch(parked.get("head") or "")
            and (parked.get("report") is None or events.ID.fullmatch(parked["report"]))
        ):
            if not gate and args.head is None:
                raise Refused(
                    f"lane {old}'s park in the log is not one steward writes, so steward takes no head "
                    "from it; redispatch it with `--head <its branch's head>` once you have checked what "
                    "that holds"
                )
            parked = {}
        head, report = started.get("head") if gate else args.head or parked["head"], parked.get("report")
        read = f"its report first (`steward report show {report}`)" if report else "what it found (no report)"
        resumed = (
            f"# Redispatch of lane {old}\n\nThis lane carries on with the work of lane {old}, which `steward "
            "handoff --park` parked once it had pushed its work in progress, so the project could move to "
            f"another machine. Your worktree is at {head}, where it stopped. Read {read} and its done report "
            f"(`steward lane show {old}`); then go on from there with its brief, below, in a report of your "
            "own."
        )
        options = {"kind": kind, "repo": started.get("repo"), "issue": started.get("issue"), "pr": pr}
        options |= {"head": head if gate else None, "branch": None if gate or pr else started.get("branch")}
        options |= {
            "action": args.action,
            "agent": started["agent"],
            "model": args.model or started.get("model"),
            "effort": args.effort or started.get("effort"),
        }
        options |= {
            "base": started.get("base"),
            "resume": None,
            "agent_stopped": False,
            "due": None,
            "spec": None,
        }
        return start(
            root, argparse.Namespace(**options), environ, Redispatch(old, digest, spec, resumed, head)
        )


def _stop(
    backend: dispatch.DispatchBackend, lane: str, launch: dict, agent_stopped: bool
) -> tuple[str, ...] | None:
    """Stop the lane's agent, first, so nothing writes to its worktree after the checks that follow; returns
    why its agent may still write, as the backend's `stop`. Refused while its start may have launched an
    agent nothing on record here names, until the owner stopped it (`agent_stopped`): a terminal steward
    opened for it names it (`orcabackend._launch`)."""
    launched = launch.get("launched", True)
    named = launch.get("supervisor") or launch.get("dispatch") or launch.get("opened")
    if launched and not named and not agent_stopped:
        raise Refused(
            f"lane {lane}'s start may have launched an agent nothing on record here names; stop it "
            f"yourself, then retire or resume {lane} again with `--agent-stopped`"
        )
    return backend.stop(lane, agent_stopped)


def _completed(root: Path, lane: str, launch: dict) -> dict:
    """The lane's launch record, with the git directory git made for a start cut off before it recorded one,
    only while that names the lane's tree (#608), and without the lock a git killed there left, untranslated
    (`add_worktree`), never the owner's, nor one it cannot read or delete, which `_remove` then names. As it
    is for an older steward's, which has no `checked_out`."""
    cut_off = launch.get("launched") is False and launch.get("checked_out") and not launch.get("gitdir")
    if cut_off and launch.get("worktree") and not dispatch.followed(launch, registrations=True):
        gitdir = Path(dispatch._common(root / "src" / launch["repo"]), "worktrees", lane)
        if (link := dispatch.recorded(gitdir)) and events.same(link.parent, dispatch.resolved(launch)[0]):
            with contextlib.suppress(OSError):
                if events.contents(lock := gitdir / "locked").strip() == b"initializing":
                    lock.unlink()
            return lanes.update_record(root, lane, gitdir=str(gitdir))
    return launch


def _remove(
    root: Path, lane: str, backend: dispatch.DispatchBackend, launch: dict, head: str | None
) -> list[tuple[str, ...]]:
    """Remove the lane's worktree, as this host's launch record names it, never its branch, and once it is
    gone, its agent's temporary directory (`_agent_tmp`). Returns what is still there, for the refusal or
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
    # Before anything here reads through one, `dispatch.left` too, and Orca's `worktree rm` every registration
    if cause := dispatch.followed(launch, registrations=True):
        return [(f"the worktree {worktree}: ", *_cleared(cause, ", then retire the lane"))]
    if gitdir and os.path.lexists(locked := gitdir / "locked"):  # git and Orca refuse it, and so does steward
        return [dispatch.left(Path(worktree), gitdir, f"git keeps it locked ({locked})")]
    lanes.update_record(root, lane, removing=head)
    left = backend.remove(lane, root / "src" / launch["repo"], launch)
    if left and dispatch.whole(Path(worktree), gitdir):
        lanes.update_record(root, lane, removing=None)
    if not left:  # the MCP config steward rendered beside it (`mcp.arguments`), no lane's work
        with contextlib.suppress(OSError):
            Path(worktree).with_name(f"{Path(worktree).name}.mcp.json").unlink()
    return left or _agent_tmp(launch, backend.environ)


def _agent_tmp(launch: dict, environ: Mapping[str, str]) -> list[tuple[str, ...]]:
    """Delete each of the lane's agent's temporary directories (`dispatch.agent_tmp`), its sessions'
    scratchpads beside it first (`dispatch.scratchpads`), giving the owner's bits back on each directory in
    it, and nothing else (#427, #589). Stops at the first it cannot delete, or whose scratchpads it cannot
    tell, as the directory itself may be all that names them, and returns what is left of it, by its cause,
    as `_remove` does: a link at or above any of them, before it deletes one, or the first entry it could not
    delete, a name the lane chose, behind its marker."""
    for tmp in dispatch.agent_tmp(launch, environ):
        try:
            held = [*dispatch.scratchpads(tmp, environ, restore=True), tmp]
        except Refusal as refused:
            return [Marked((f"its agent's temporary directory {tmp}: ", *refused.args))]
        held = [path for path in held if os.path.lexists(path)]
        if at := dispatch.linked(held):
            link = f"{at} is a link{dispatch.FOUND}; clear that, then retire the lane"
            return [(f"its agent's temporary directory {tmp}: ", link)]
        for path in held:
            failed = dispatch.delete(path, restore=True)
            if not os.path.lexists(path):
                continue
            why = f" ({failed[1].strerror or failed[1]})" if failed else ""
            said = f"its agent's temporary directory {path}: steward could not delete all of it{why}; "
            found = Marked((said, "make what is left deletable, then retire the lane"))
            return [found.marked("The first entry left", Written(failed[0])) if failed else found]
    return []


def _shown(names: set[str]) -> Written:
    """`names`, which a lane chose, sorted, at most ten of them."""
    names = sorted(names)
    return Written(", ".join(names[:10]) + (f" and {len(names) - 10} more" if len(names) > 10 else ""))


def _submodules(source: Path, lane: str, launch: dict, slug: str) -> list[Submodule]:
    """The submodules checked out in a lane's tree, for `_work` to check (`_submodule_work`); and refused,
    as steward never checks it, all else a gitlink path or the tree's `modules` holds. Read as the index's
    paths, what the filesystem reports and HEAD's `.gitmodules`, never as git config or options, nor by
    comparing names, which no rule makes agree with every filesystem: a gitlink path is clear only as an empty
    directory the tree's filesystem reaches one component at a time, each opened in the one before, none of
    them a symlink, which is never followed; checked out only as such a directory that holds a `.git` file, as
    git's checkout writes one, of the one submodule HEAD's `.gitmodules` names at that path, by a name git
    takes (no empty, `.` or `..` part), whose git directory is that name in the tree's `modules`, as git puts
    a linked tree's; and `modules` (a deinit'd submodule's git directory too) holds nothing else than those
    and the directories on their way. Each submodule's GitHub repo is the one its URL there names, absolute,
    or relative to the tree's `slug` as git resolves it (`_github`). Nothing outside the tree is looked up,
    and what cannot be read counts as held. Paths stay the bytes they are, UTF-8 or not (surrogate escapes),
    and so does the refusal, at most ten of a kind, which `recordable` shows readably, withholding only what
    steward did not write (`Written`): the names, and what git said. A held gitlink path, a tree git cannot
    list, or a `modules` that holds more beside a submodule steward checks, goes to the owner, who removes the
    tree and its git directory (`_by_hand`) once the refusal named the work that removal deletes (`_work`);
    only a `modules` that holds no submodule steward checks gets a step of its own, its words naming only the
    launch record's paths, never a lane's, and the lane's own retire or resume then checks and removes the
    rest, through its backend. So does what git reads there and the owner cannot, in all of the tree (#310)
    or what its git directory holds (`dispatch.unreadable`, as for the shared store,
    `dispatch.unreadable_store`), `modules` too once a submodule there is checked, refused before any git
    reads it: its step, the chmod that gives the owner back their bits, keeps the lane, where the tree's
    removal would end one a resume takes over (#104).
    Each refusal takes the one form (`Marked`): steward's cause and whole step, what steward found wrong with
    `modules` too, first, and only then, behind a fixed marker, the names a lane chose and what git said, so
    none of it reads as a step of steward's, nor steward's finding as theirs (#311, #314). Whatever else
    refuses, a part of the tree git cannot see (`Unseen`) too, the refusal names what `modules` holds, which
    that retire removes with the git directory. Each component costs one call, so nothing a lane writes costs
    more than time and memory linear in it. Once the tree's directory is gone, so is whatever was at its
    gitlink paths, and only `modules` is checked."""
    worktree, gitdir = Path(launch["worktree"]), Path(launch["gitdir"])
    held, named, modules, trouble = set(), set(), gitdir / "modules", None
    subs: list[Submodule] = []
    try:
        if stat.S_ISDIR(os.lstat(modules).st_mode):  # a link there is never followed, only removed
            named = set(os.listdir(modules))  # git directories, by submodule name
        else:
            trouble = "is not a directory"
    except FileNotFoundError:
        pass
    except OSError as error:
        trouble = f"cannot be read ({error.strerror})"

    found = [(f"submodules' git directories in {modules} (", _shown(named), ")")] if named else []

    def there(refusal: Marked, marker: str) -> Marked:
        """`refusal` with what steward found wrong with `modules`, its own finding, before the first marker,
        and the names a lane chose that `found` holds behind `marker`."""
        return refusal.then(*((f". {modules} {trouble}",) if trouble else ())).marked(marker, *_joined(found))

    def by_hand(cause: tuple[str, ...], *quoted: tuple[str, ...]) -> Marked:
        """`cause`, then the step that removes the tree, after the work its removal deletes (`_work`), then
        `quoted` and what git said checking that work, behind `_by_hand`'s marker; or, while git cannot see
        all of the tree, that refusal (`Unseen`), naming what `found` names too."""
        try:
            _, work, said = _work(source, launch, slug, subs)
        except Unseen as unseen:
            raise Unseen(*there(Marked(unseen.args), "Also there")) from None
        clears = "; no step short of the tree's removal clears that; "
        return Marked((*cause, clears, *_by_hand(launch, work, [*quoted, *said])))

    # What git reads that the owner cannot, before any git: all of the tree, git only warning of a directory
    # it cannot open and listing nothing in it (#310), then the git directory but `modules`, which no git of
    # steward's reads but a checked submodule's, below. The shared store's part the retire or resume refused
    # already. A git directory the owner cannot search says nothing of `modules`, which its walk then names.
    searchable = os.access(gitdir, os.X_OK)

    def denied(what: str, cause: dispatch.Denied) -> Refusal:
        """The walk's refusal: `what`, then `cause` with its step, retrying once the bits are back."""
        refusal = cause.then(", then retire or resume the lane again")
        return Refusal(what, *(there(refusal, "Also there") if searchable else refusal))

    if worktree.is_dir() and (cause := dispatch.unreadable(str(worktree), None)):
        raise denied(f"git cannot read all of the worktree {worktree}, so it may hide work there: ", cause)
    if cause := dispatch.unreadable(str(gitdir), dispatch.GIT_DIR_ENTRIES, str(modules)):
        raise denied(f"git cannot read lane {lane}'s worktree {worktree}: ", cause)
    try:
        listed = dispatch.lane_git(source, launch, "ls-files", "--stage", "-z", errors="surrogateescape")
    except Refused as error:
        unlisted, quoted = _unchecked(f"steward cannot list lane {lane}'s worktree {worktree}", error)
        raise Refusal(*there(by_hand(unlisted, quoted), "Also there")) from None

    checked = []
    for entry in listed.split("\0") if worktree.exists() else ():
        info, _, path = entry.partition("\t")
        if not info.startswith("160000 ") or (state := _reached(worktree, path)) is False:
            continue
        if state:
            checked.append(path)
        else:
            held.add(path)
    # Each by the one name HEAD's `.gitmodules` gives its path, and that name's URL, each a key set once; a
    # `.gitmodules` git cannot read names none. Every key, as a pattern's `.` may match no byte of a name
    # that is not UTF-8.
    keys: dict[str, list[str]] = {}
    if checked:
        query = ("config", "--blob", "HEAD:.gitmodules", "-z", "--get-regexp", r"^submodule\.")
        with contextlib.suppress(Refused):
            declared = dispatch.lane_git(source, launch, *query, ok=(0, 1), errors="surrogateescape")
            for each in declared.split("\0"):
                key, _, value = each.partition("\n")
                keys.setdefault(key, []).append(value)
    paths: dict[str, list[str]] = {}
    for key, values in keys.items():
        if key.endswith(".path") and len(values) == 1:
            paths.setdefault(values[0], []).append(key.removeprefix("submodule.").removesuffix(".path"))
    for path in checked:
        [name, *more] = paths.get(path) or [""]
        if (
            more
            or not all(part not in ("", ".", "..") for part in name.split("/"))
            or not _directory(modules / name)
        ):
            held.add(path)
            continue
        url = keys.get(f"submodule.{name}.url", [])
        tree = {"worktree": str(worktree / path), "resolved": str(dispatch.resolved(launch)[0] / path)}
        repo = _github(url[0], slug) if len(url) == 1 else None
        subs.append(Submodule(path, {**tree, "gitdir": str(modules / name)}, repo))
    if subs and (cause := dispatch.unreadable(str(modules), dispatch.GIT_DIR_ENTRIES)):
        raise denied(
            f"git cannot read the submodules' git directories of lane {lane}'s worktree {worktree}: ", cause
        )
    gitdirs = {Path(sub.launch["gitdir"]) for sub in subs}

    def strays(at: Path) -> set[str]:
        """What `modules` holds at `at` that is neither a checked submodule's git directory nor a directory on
        the way to one, by its name below `modules`."""
        left = set()
        for entry in os.listdir(at):
            if (path := at / entry) in gitdirs:
                continue
            if any(each.is_relative_to(path) for each in gitdirs) and _directory(path):
                left |= strays(path)
            else:
                left.add(os.path.relpath(path, modules))
        return left

    if subs and named:
        try:
            named = strays(modules)
        except OSError as error:
            trouble = f"cannot be read ({error.strerror})"
        found[:] = [(f"submodules' git directories in {modules} (", _shown(named), ")")] if named else []
    if held:
        found.insert(
            0,
            (
                "gitlink paths that are neither submodules steward checks nor readable, empty directories (",
                _shown(held),
                ")",
            ),
        )
    if not (found or trouble):
        return subs
    holds = f"lane {lane}'s worktree {worktree} holds submodules that steward cannot check"
    if held or subs:
        raise Refusal(*there(by_hand((holds,)), "It holds"))
    step = f"inspect them and keep what you need; {_removal([modules])}; then retire or resume the lane again"
    if named:
        raise Refusal(*there(Marked((f"{holds}; {step}",)), "It holds"))
    raise Refusal(
        f"lane {lane}'s worktree {worktree} holds {modules}, which {trouble}, and steward does not check "
        f"submodules; {step}"
    )


def _reached(top: str | Path, path: str) -> bool | None:
    """Whether the gitlink path `path` is a directory inside the tree at `top` that holds a `.git` file, as a
    checked-out submodule's (True), or nothing (False, clear); None when it is neither. Reached one component
    at a time, each opened in the one before, none of them a symlink, which is never followed."""
    if ".." in path.split("/"):  # out of the tree, never looked up
        return None
    fd = None
    try:
        fd = os.open(top, os.O_RDONLY | os.O_DIRECTORY)
        for name in path.split("/"):  # an empty name, as in an absolute path, is never found
            fd, parent = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd), fd
            os.close(parent)
        with os.scandir(fd) as entries:
            if next(entries, None) is None:
                return False
        return stat.S_ISREG(os.stat(".git", dir_fd=fd, follow_symlinks=False).st_mode) or None
    except OSError:
        return None
    finally:
        if fd is not None:
            os.close(fd)


def _directory(path: Path) -> bool:
    """Whether `path` is a directory, never through a link at it; one steward cannot look at is none."""
    try:
        return stat.S_ISDIR(os.lstat(path).st_mode)
    except OSError:
        return False


def _github(url: str, slug: str) -> str | None:
    """The GitHub repo a submodule's URL `url` names, as `owner/name`: one GitHub's own URL names, or, for a
    URL relative to the superproject's (`./`, `../`), the one git resolves it to against GitHub's repo `slug`,
    each `../` dropping a part of it; None for any other."""
    if url.startswith(("./", "../")):
        base, rest = slug.split("/"), url
        while rest.startswith(("./", "../")):
            dots, _, rest = rest.partition("/")
            if dots == "..":
                if not base:
                    return None
                base.pop()
        named = "/".join([*base, rest]).removesuffix(".git")
    else:
        named = match[1] if (match := GITHUB_REMOTE.fullmatch(url)) else ""
    return named if SLUG.fullmatch(named) else None


def done(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    return _report(root, environ, "lane.done", {"outcome": args.outcome, "body": _body(args.body)})


def heartbeat(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    return _report(root, environ, "lane.heartbeat", {"phase": args.phase})


def escalate(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    return _report(root, environ, "lane.escalation", {"body": _body(args.body)})


def _held_off(root: Path) -> contextlib.AbstractContextManager[None]:
    """While no restart of the coordinator or Orca runs (`restart.held_off`, #631)."""
    from steward import restart  # which imports watch, which imports this module

    return restart.held_off(root)


def _report(root: Path, environ: dict[str, str], kind: str, data: dict) -> int:
    lane = _own_lane(root, environ)
    print(log.inert(_backend(root, lane, environ).report(lane, kind, data)))  # Orca's message id
    return 0


def ask(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    lane = _own_lane(root, environ)
    backend = _backend(root, lane, environ)
    state = _lane(root, lane)
    if args.resume:
        if args.resume not in state.asks:
            raise Refused(f"lane {lane} has no ask {args.resume}")
        ask_id = args.resume
    else:
        options = [option.strip() for option in (args.options or "").split(",") if option.strip()]
        ask_id = backend.ask(lane, args.question, options)
        print(log.inert(ask_id), flush=True)  # before any wait: a kill during the wait never loses the id
    # An agent this steward has no wait for, a newer steward's or a forged start's, waits for no reply here
    agent = state.started.get("agent")
    wait = args.wait if args.wait is not None else config.load(root).ask_wait.get(agent, 0)
    deadline = time.monotonic() + wait
    while True:
        reply = backend.answer(lane, ask_id, max(0.0, deadline - time.monotonic()))
        if reply is not None and "held" not in reply:
            print(_said(reply["text"]), flush=True)
            backend.mark_read(lane, [reply["id"]], "ask")  # only once printed: a kill before keeps it unread
            return 0
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            get = f"get it with `steward lane ask --resume {ask_id}` or `steward lane check`"
            said = f"no reply yet; {get}"
            if reply is not None:  # here, but its text is in a blob that syncs apart from it (DESIGN §2)
                said = f"{_named(reply)} waits for its blob to sync here; {get}: {reply['held']}"
            print(log.inert(f"steward lane ask: {recordable(said)}"), file=sys.stderr)
            return NO_REPLY
        time.sleep(min(0.2, remaining))


def check(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    lane = _own_lane(root, environ)
    backend = _backend(root, lane, environ)
    unread = backend.check(lane)
    shown = [message for message in unread if "held" not in message]
    for message in shown:  # what Orca or another lane wrote
        print(_said(f"{_named(message)}: {message['text']}"))
    sys.stdout.flush()
    backend.mark_read(lane, [message["id"] for message in shown], "check")  # only once printed
    if held := unread[len(shown) :]:
        waits = f"{_named(held[0])} waits for its blob to sync here"
        said = f"{waits}, and every later one with it (check again): {held[0]['held']}"
        print(log.inert(f"steward lane check: {recordable(said)}"), file=sys.stderr)
    return 0


def _named(message: dict) -> str:
    """A message as the lane acts on it: a reply by its ask, the id `lane ask --resume` takes."""
    if message["kind"] == "lane.reply":
        return f"reply to {message['data'].get('ask')}"
    return f"message {message['id']}"


def _said(text: str) -> str:
    """What Orca or another lane wrote, as `lane ask` and `lane check` print it: each line inert, and each
    after the first indented, as `inbox` shows a delivery, so no line of it reads as one steward printed."""
    return "\n  ".join(map(log.inert, text.splitlines()))


def supervise(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    return plain.supervise(root, args.lane, environ, relaunch=args.relaunch)


ACTIONS = {
    "start": start,
    "list": list_lanes,
    "show": show,
    "send": send,
    "reply": reply,
    "retire": retire,
    "redispatch": redispatch,
    "done": done,
    "heartbeat": heartbeat,
    "escalate": escalate,
    "ask": ask,
    "check": check,
    "supervise": supervise,
}
