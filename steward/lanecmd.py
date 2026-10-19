"""`steward lane …`: start, steer and retire lanes (the coordinator), and report from inside one (a lane)."""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import shutil
import sqlite3
import sys
import time
import uuid
from collections.abc import Mapping
from pathlib import Path

from steward import (
    blobs,
    cache,
    clock,
    config,
    dispatch,
    environment,
    events,
    lanes,
    log,
    orca,
    orcabackend,
    plain,
    scrub,
)
from steward.config import ConfigError, parse_duration
from steward.dispatch import Refused
from steward.events import EventError
from steward.project import ProjectError, resolve
from steward.scrub import SecretError

HELP = "start, steer and retire lanes, or report from inside one"
ERRORS = (
    Refused,
    ProjectError,
    ConfigError,
    EventError,
    SecretError,
    blobs.BlobError,
    OSError,
    sqlite3.Error,
)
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
)
LANE_HELP = "the lane id, or its Orca dispatch id"
NO_REPLY = 3  # `lane ask` waited and no reply came: resume with `lane ask --resume <id>` later
# git's root refs (refs.c, is_root_ref), files in .git that a branch of the same name makes ambiguous, also as
# another worktree's; in any case, which a case-insensitive filesystem folds
ROOT_REF = re.compile(
    "(?:main-worktree/|worktrees/[^/]+/)?"
    "(?:[A-Z_-]*_HEAD|HEAD|AUTO_MERGE|BISECT_EXPECTED_REV|MERGE_AUTOSTASH|NOTES_MERGE_PARTIAL|NOTES_MERGE_REF)",
    re.IGNORECASE,
)
# git's rev-parse rules (refs.c, ref_rev_parse_rules) but $GIT_DIR/<n> and the branch's own refs/heads/<n>
REF_RULES = ("refs/(.+)", "refs/tags/(.+)", "refs/remotes/(.+)", "refs/remotes/(.+)/HEAD")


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
        "start a lane: worktree, setup, then the agent with the brief (coordinator)",
        "Start a lane. Steward makes the lane id, prepares the worktree (a gate checks out exactly --head of "
        "PR --pr; any other lane with --pr checks out the PR's branch, an author with --resume the commits a "
        "stopped lane left on it; a lane without --pr gets --branch, new at the fetched --base, or the local "
        "branch of that name when --base has all its commits), runs the repo's setup, and "
        "launches the agent with the project preamble, the lane contract, the brief from --spec, and the "
        "rule snippets of the lane kind. dispatch.backend picks where: Orca (a worktree Orca makes, then "
        "an Orca worker; `auto` in an Orca terminal) or plain (a headless agent under a steward "
        "supervisor). A chosen backend that does not answer refuses the start. It prints the lane id.",
    )
    start.add_argument("--kind", required=True, choices=config.LANE_KINDS)
    start.add_argument("--repo", help="the repo, as named in project.toml (default: the only one)")
    start.add_argument("--issue", type=int, help="the issue the lane works on")
    start.add_argument(
        "--pr", type=int, help="the PR: a gate reviews its --head, any other lane works on its branch"
    )
    start.add_argument("--head", help="a gate's exact PR head SHA (required with --kind gate)")
    start.add_argument("--base", help="the remote branch a new branch starts from (default: the repo's)")
    start.add_argument("--branch", help="the branch of a lane without --pr (default: steward/<lane id>)")
    start.add_argument(
        "--resume",
        metavar="<lane>",
        help="an author lane on --pr whose agent stopped with unpushed commits: the new lane takes them over",
    )
    start.add_argument(
        "--agent-stopped",
        action="store_true",
        help="with --resume: you stopped the lane's agent that nothing on record here names",
    )
    start.add_argument(
        "--due", help="when the lane's worker_done is due, as a duration (default: the kind's)"
    )
    start.add_argument("--agent", choices=config.AGENTS, help="default: dispatch.agent in project.toml")
    start.add_argument("--model", help="the agent's model")
    start.add_argument("--effort", help="the agent's reasoning effort (Orca needs --model with it)")
    start.add_argument("--spec", required=True, metavar="<file>|-", help="the brief, from a file or stdin")

    listing = action("list", "list lanes that are not retired (coordinator)")
    listing.add_argument("--all", action="store_true", help="retired lanes too")
    listing.add_argument("--json", action="store_true", help="print one JSON array")
    show = action("show", "show a lane and its events (coordinator)")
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
        "changes or unpushed commits is kept and the lane is stopped (exit 1); otherwise the worktree is "
        "removed and the lane retired. A lane whose start may have launched an agent that nothing on record "
        "here names is refused, and one whose worker's terminal Orca kept with none on record here is "
        "stopped, until you stop that agent yourself and pass --agent-stopped. A lane with no launch record "
        "on this host (started elsewhere, or by an older steward) is refused: steward never acts on a lane "
        "from its events alone. Stop its agent and remove its worktree yourself, then pass --by-hand.",
    )
    retire.add_argument("lane", help=LANE_HELP)
    retire.add_argument(
        "--agent-stopped",
        action="store_true",
        help="you stopped the agent that no dispatch or recorded terminal names",
    )
    retire.add_argument(
        "--by-hand",
        action="store_true",
        help="for a lane with no launch record here: you stopped it and removed its worktree; only record it",
    )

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
        root = resolve(args.project, environ, Path.cwd()).root
        return ACTIONS[args.action](root, args, environ)
    except UsageError as error:
        print(f"steward lane {args.action}: {error}", file=sys.stderr)
        return 2
    except (*ERRORS, ValueError) as error:  # a refusal may name a launch record's branch
        print(log.shown(f"steward lane {args.action}: {error}"), file=sys.stderr)
        return 1


def _body(text: str) -> str:
    return sys.stdin.read() if text == "-" else text


BACKENDS = {"plain": plain.PlainBackend, "orca": orcabackend.OrcaBackend}


def _backend(root: Path, lane: str, environ: Mapping[str, str]) -> dispatch.DispatchBackend:
    """The lane's own side: the backend recorded on its `lane.started`, which it keeps for its whole life."""
    return BACKENDS[_lane(root, lane, environ).started.get("backend") or "plain"](root, environ)


def _owner_backend(root: Path, lane: str, environ: Mapping[str, str]) -> dispatch.DispatchBackend:
    """The coordinator's side: the backend of this host's launch record, never one a lane's event names."""
    return BACKENDS[lanes.owned(root, lane, environ)["backend"]](root, environ)


def start(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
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
    try:
        due = parse_duration(args.due) if args.due else project.due[args.kind]
    except ValueError as error:
        raise UsageError(f"--due: {error}") from None
    repo = _repo(project, args.repo)
    agent = args.agent or project.agent
    chosen, reason = environment.backend(project.backend, environ, root)
    if chosen == "orca":
        if args.effort and not args.model:
            raise UsageError("--effort needs --model on the orca backend")
        orcabackend.require(environ, reason)  # never falls back to plain
        executable = None  # Orca launches the agent
    else:
        executable = shutil.which(agent, path=environ.get("PATH"))
        if executable is None:
            raise Refused(f"{agent} is not on PATH")
    backend = BACKENDS[chosen](root, environ)
    spec = sys.stdin.read() if args.spec == "-" else Path(args.spec).read_text()
    if not spec.strip():
        raise Refused("the brief (--spec) is empty")
    rules = dispatch.snippets(project, args.kind)
    for text in [spec, *(text for _, text in rules)]:
        scrub.check(text)
    source = root / "src" / repo.name
    if not (source / ".git").exists():
        raise Refused(f"{source} is not a checkout of {repo.slug}")
    # A lane with --pr works on the PR's branch, which a resume takes over: learned here, so a refusal makes
    # nothing. A gate checks out the PR's head detached.
    pr = dispatch.pr_branch(source, args.pr) if args.kind != "gate" and args.pr is not None else None
    _check_names(source, repo, args, pr)
    if chosen == "orca":  # before the lane id, so a Run refusal makes nothing
        try:
            orca.ensure_run(environ, f"steward {root.name}")
        except orca.OrcaError as error:
            raise Refused(f"Orca: {error}") from None
    resumed = lanes.resolve(root, args.resume, environ) if args.resume else None
    adopt = _hand_over(root, resumed, repo, args.agent_stopped, environ) if resumed else None

    # The lane id comes first: every event from here on, refusals included, names it.
    lane = lanes.new_id(environ)
    branch = args.branch or pr or f"steward/{lane.lower()}"
    refs = {"kind": args.kind, "repo": repo.name, "pr": args.pr, "issue": args.issue}

    def refuse(kind: str, reason: str, **data) -> Refused:
        lanes.append(root, lane, kind, {**refs, "reason": reason, **data}, environ, by="root")
        return Refused(f"{lane}: {reason}")

    try:
        target = dispatch.resolve_target(
            source,
            repo,
            kind=args.kind,
            pr=args.pr,
            head=args.head,
            base=args.base,
            branch=branch,
            adopt=adopt,
        )
    except Refused as error:
        raise refuse("lane.refused", str(error)) from None
    # The copy every owner-side action reads (lanes.record): the log's may be a lane.started a lane forged.
    # Written before the start makes anything, and given the worktree as it is made, so whatever a refusal
    # cannot remove, a plain `lane retire` can. `launched`: whether an agent may have run there (`start`).
    launch = {
        "backend": chosen,
        "agent": agent,
        "kind": args.kind,
        "repo": repo.name,
        "branch": target.branch,
        "launched": False,
    }
    try:
        lanes.write_record(root, lane, environ, launch)
    except OSError as error:
        raise refuse("lane.refused", f"the launch record could not be written: {error}") from None

    def abandon(kind: str, error: Exception, **data) -> Refused:
        """The one end of a start refused once its record exists: remove the worktree it made unless an agent
        may have run there (`launched`); retire the lane once nothing is left, else name what is. Under the
        lane's lock, as `lane retire`, so a retire that ran before or runs now retires it once."""
        with lanes.locked(root, lane, environ):
            record = lanes.owned(root, lane, environ)
            if record["launched"]:  # `lane retire` stops what is on record first, or refuses while none is
                data |= {"dispatch": record["dispatch"]} if record.get("dispatch") else {}
                left = [f"the worktree {record['worktree']}, where its agent may still write"]
            else:
                left = _remove(root, lane, environ)
            if left:  # not retired: `lane retire` retires it once what is left is gone
                reason = f"{error}; left for `steward lane retire {lane}`: {'; '.join(left)}"
                return refuse(kind, reason, left=left, **data)
            refusal = refuse(kind, str(error), **data)
            if not record.get("retired"):
                lanes.update_record(root, lane, environ, retired=True)
                receipt = {"worktree": record.get("worktree"), "branch": record["branch"]}
                lanes.append(root, lane, "lane.retired", receipt, environ, by="root")
        return refusal

    kind, data = "lane.refused", {}  # the refusal's event, unless a step names another
    try:
        worktree = backend.prepare(lane, source, target)
        code, output = dispatch.run_setup(repo, worktree, environ)
        if code != 0:
            kind, data = "lane.setup_failed", {"code": code, "output": dispatch.output_ref(root, output)}
            raise Refused(f"setup exited {code}")
        if args.kind == "gate" and (
            dispatch.git("status", "--porcelain", "--untracked-files=no", cwd=worktree)
            or dispatch.git("rev-parse", "HEAD", cwd=worktree) != target.sha
        ):
            raise Refused(f"setup changed the checkout, so the tree is no longer {target.sha}")

        # Owner-side git in the lane's tree reads this, never the `.git` pointer the lane may flip (lane_git).
        gitdir = Path(dispatch.git("rev-parse", "--absolute-git-dir", cwd=worktree))
        session = argv = None
        if chosen == "plain":  # Orca lanes keep Orca's own launch and MCP set until phase 1b (DESIGN §2)
            session = str(uuid.uuid4()) if agent == "claude" else None
            argv = plain.launch_args(
                agent,
                executable=executable,
                config=project,
                kind=args.kind,
                session=session,
                mcp=dispatch.write_mcp_config(worktree),
                model=args.model,
                effort=args.effort,
                environ=environ,
                git_dirs=dispatch.git_dirs(gitdir),
            )
        preamble = dispatch.preamble(
            project, lane, args.kind, repo, worktree, target, issue=args.issue, pr=args.pr
        )
        parts = (preamble, dispatch.contract(args.kind), spec, *(text for _, text in rules))
        brief = blobs.put(root, dispatch.compose(*parts).encode())
        lanes.update_record(
            root,
            lane,
            environ,
            gitdir=str(gitdir),
            model=args.model,
            effort=args.effort,
            session=session,
            argv=argv,
            brief=brief,
            started_at=clock.iso(clock.now(environ)),
        )
        due_at = clock.iso(clock.now(environ) + datetime.timedelta(seconds=due))
        lanes.append(
            root,
            lane,
            "lane.started",
            {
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
                **({"argv": blobs.put(root, json.dumps(argv).encode())} if argv else {}),
                "spec": blobs.put(root, spec.encode()),
                "brief": brief,
                "rules": [{"name": name, "blob": blobs.put(root, text.encode())} for name, text in rules],
                "due_at": due_at,
            },
            environ,
            by="root",
            inline=STARTED_INLINE,  # too long even with its fields in blobs: refused, nothing runs without it
        )
        backend.start(lane)
        if resumed:  # its commits are on this lane's branch now, so `lane retire` may remove its worktree
            lanes.update_record(root, resumed, environ, resumed_by=lane)
    except ERRORS as error:
        raise abandon(kind, error, **data) from None
    expectation = {"id": "exp_" + events.ulid(clock.millis(clock.now(environ))), "lane": lane}
    expectation |= {"what": "worker_done by due", "due_at": due_at}
    lanes.append(root, lane, "expect.added", expectation, environ, by="root")
    print(lane)
    return 0


def _hand_over(
    root: Path, lane: str, repo: config.Repo, agent_stopped: bool, environ: Mapping[str, str]
) -> tuple[str, str]:
    """Free the branch of the stopped author lane `lane` for the lane that resumes it (`lane start --resume`):
    its agent is stopped, as `lane retire` stops it, and so is the lane (`lane.stopped`), so neither `lane
    send`, a relaunch nor `watch lanes` runs or judges it again beside the lane that resumes it; its worktree,
    clean and at its branch's tip, is detached there. Returns that branch and tip. They are this host's launch
    record's, so the commits taken over are the lane's own, never a local branch's that no lane of steward's
    held. A start refused after this leaves the lane detached, with nothing lost, and a second `--resume` of
    it goes on from there."""
    from steward import expect  # which imports this module

    backend = _owner_backend(root, lane, environ)
    with lanes.locked(root, lane, environ):  # as `lane retire`, so neither acts on a tree the other changes
        launch = lanes.owned(root, lane, environ)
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
        if worktree is None or not worktree.exists() or not launch.get("gitdir"):
            raise Refused(f"lane {lane} has no worktree whose commits a lane could take over")
        kept = _stop(backend, lane, launch, agent_stopped)
        reason = "stopped for `lane start --resume`"
        try:
            if kept:
                raise Refused(kept)
            gitdir, branch = Path(launch["gitdir"]), launch["branch"]
            if dispatch.lane_git(gitdir, worktree, "status", "--porcelain", "--ignore-submodules=dirty"):
                raise Refused(
                    f"lane {lane}'s worktree has uncommitted changes, which a resume would not carry"
                )
            head = dispatch.lane_git(gitdir, worktree, "rev-parse", "HEAD")
            tip = dispatch.git(
                "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", cwd=root / "src" / repo.name
            )
            if head != tip:
                raise Refused(f"lane {lane}'s worktree is at {head}, not at the tip of its branch {branch}")
            dispatch.lane_git(gitdir, worktree, "checkout", "--quiet", "--detach")
        except Refused as error:
            reason += f", which refused: {error}"
            raise
        else:
            reason += f": its worktree is detached at {tip}, and its branch {branch} handed over"
        finally:  # whatever follows the stop, as `lane retire` records a lane it stopped
            data = {"reason": reason, "worktree": str(worktree)}
            lanes.append(root, lane, "lane.stopped", data, environ, by="root")
            expect.close_lane(root, environ, lane)
    return branch, tip


def _check_names(source: Path, repo: config.Repo, args: argparse.Namespace, pr: str | None) -> None:
    """Refuse the start's base or branch unless the lane works on it as named, before the lane id, so a
    refused start writes nothing. The branch is `--branch`, or `pr`, the PR's, for any lane but a gate."""
    what, branch = ("--branch", args.branch) if args.branch is not None else (f"PR #{args.pr}'s branch", pr)
    base = ("--base", args.base) if args.base is not None else ("default_branch", repo.default_branch)
    # git expands a shorthand like @{-1} only later, into a name this check never saw; an empty name is
    # refused, never read as absent.
    for option, name in [base, (what, branch)] if branch is not None else [base]:
        read = dispatch.git("check-ref-format", "--branch", name, cwd=source)
        if read != name:
            raise Refused(f"{option} {name} is not taken as given; git reads it as {read}")
    if branch is None:  # a gate, or a branch the start names steward/<lane>
        return
    # origin's default as the clone last saw it, read locally: no network round trip on a start. The full
    # refname, since a short one turns ambiguous when a local branch or tag is named origin/<default>.
    head = dispatch.git("symbolic-ref", "--quiet", "refs/remotes/origin/HEAD", cwd=source, check=False)
    bases = {args.base, repo.default_branch, head.removeprefix("refs/remotes/origin/")} - {None, ""}
    # Case-folded, whatever the filesystem: where it ignores case, refs/heads/MAIN is main's file.
    folded = branch.casefold()
    if folded in {each.casefold() for each in bases}:
        raise Refused(f"{what} {branch} is a base branch; a lane never works on one")
    # git reads a name <n> as the first of $GIT_DIR/<n>, refs/<n>, refs/tags/<n>, refs/heads/<n>,
    # refs/remotes/<n> and refs/remotes/<n>/HEAD that exists, and as ambiguous when two exist
    # (gitrevisions(7)). So the branch is refused when git reads its name as anything but refs/heads/<n>, now
    # or once git fills what it fills on its own, in any case; and when refs/heads/<n> collides with a branch.
    meant = dispatch.git(
        "rev-parse", "--verify", "--quiet", "--symbolic-full-name", branch, cwd=source, check=False
    )
    refs = dispatch.git("for-each-ref", "--format=%(refname)", cwd=source).split()
    names = {match[1].casefold() for ref in refs for rule in REF_RULES if (match := re.fullmatch(rule, ref))}
    heads = [
        ref.removeprefix("refs/heads/").casefold()
        for ref in refs
        if ref.startswith("refs/heads/") and ref != f"refs/heads/{branch}"  # an existing branch is reused
    ]
    remotes = [each.casefold() for each in dispatch.git("remote", cwd=source).split()]
    if (
        # git's own reading, as this filesystem has it now; the one to see a file such as .git/logs/HEAD
        meant not in ("", f"refs/heads/{branch}")
        # $GIT_DIR/<n> once git writes it: a root ref, such as ORIG_HEAD
        or ROOT_REF.fullmatch(branch)
        # the other rules, by the refs there are: refs/notes/commits answers to notes/commits, the tag v1.0 to
        # v1.0, refs/remotes/x/main to x/main and refs/remotes/x/HEAD to x
        or folded in names
        # the names that git's own writes make ambiguous: refs/<x> by the ref refs/<x>, heads/<x> by a branch
        # x, tags/<x> by a fetched tag, remotes/<x>, <remote>/<x> and <remote> by a fetch or <remote>/HEAD
        or any(folded.startswith(each + "/") for each in ("refs", "heads", "tags", "remotes", *remotes))
        or folded in remotes
        # refs/heads/<n> collides with another branch: the same in another case, one over <n> or one under it
        or any(
            folded == head or folded.startswith(head + "/") or head.startswith(folded + "/") for head in heads
        )
    ):
        raise Refused(f"{what} {branch} spells or collides with another ref; a lane's branch never does")


def _repo(project: config.Config, name: str | None) -> config.Repo:
    if name is None:
        if len(project.repos) != 1:
            raise UsageError(f"pass --repo: the project has {len(project.repos)} repos")
        return project.repos[0]
    for repo in project.repos:
        if repo.name == name:
            return repo
    raise UsageError(f"no repo {name!r} in project.toml ({', '.join(repo.name for repo in project.repos)})")


def _lane(root: Path, lane: str, environ: Mapping[str, str]) -> lanes.Lane:
    found = lanes.read(root, lane, environ)
    if found is None:
        raise Refused(f"no lane {lane} in {root}")
    return found


def _own_lane(root: Path, environ: Mapping[str, str]) -> str:
    """Inside a lane: `$STEWARD_LANE`, else the lane whose worktree holds the cwd."""
    lane = environ.get("STEWARD_LANE") or lanes.at(root, Path.cwd(), environ)
    if not lane:
        raise Refused("not in a lane: STEWARD_LANE is unset and the cwd is in no lane's worktree")
    return lane


def list_lanes(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    connection = cache.refresh(root, environ)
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
    for row in rows:
        where = f"PR #{row['pr']}" if row["pr"] else row["branch"] or "-"
        line = (
            f"{row['id']}  {row['kind']:<11}  {row['status']:<8}  {row['repo_id']}  {where}  {row['agent']}"
        )
        print(log.shown(line))
    return 0


def show(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    ident = lanes.resolve(root, args.lane, environ, owner=False)
    connection = cache.refresh(root, environ)
    try:
        row = connection.execute("SELECT * FROM lanes WHERE id = ?", (ident,)).fetchone()
        history = [dict(event) for event in cache.query(connection, subject=lanes.subject(ident))]
    finally:
        connection.close()
    if row is None and not history:
        raise Refused(f"no lane {args.lane} in {root}")
    lane = dict(row) if row else {"id": ident}
    if args.json:
        print(
            json.dumps({"lane": lane, "events": [json.loads(event["line"]) for event in history]}, indent=2)
        )
        return 0
    for key, value in lane.items():
        if value is not None:
            print(log.shown(f"{key}: {value}"))
    for event in history:
        print(log.shown(f"{event['ts']}  {event['actor']}  {event['kind']}  {event['data']}"))
    return 0


def send(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    lane = lanes.resolve(root, args.lane, environ)
    print(_owner_backend(root, lane, environ).send(lane, _body(args.body)))
    return 0


def reply(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    lane = lanes.resolve(root, args.lane, environ)
    state = _lane(root, lane, environ)
    ask = args.ask or state.open_ask()
    if ask is None:
        raise Refused(f"lane {args.lane} has no unanswered ask")
    if ask not in state.asks:
        raise Refused(f"lane {args.lane} has no ask {ask}")
    print(_owner_backend(root, lane, environ).reply(lane, ask, _body(args.body)))
    return 0


def retire(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    from steward import expect  # which imports this module

    lane = lanes.resolve(root, args.lane, environ)
    code = _retire(root, lane, args, environ)
    # On every return, "already retired" too: a lane retired before retire closed them, or a retire cut off
    # after its event, would otherwise keep its expectations open and OVERDUE for good.
    expect.close_lane(root, environ, lane)
    return code


def _retire(root: Path, lane: str, args: argparse.Namespace, environ: dict[str, str]) -> int:
    # What is stopped and removed is this host's launch record's: a lane may forge its lane.started's worktree
    # and repo, its supervisor's pid and its dispatch, and even a lane.retired that would skip the stop.
    launch = lanes.record(root, lane, environ)
    if launch is None:
        if _lane(root, lane, environ).status == "retired":
            print(f"{lane} is already retired")
            return 0
        if not args.by_hand:
            raise Refused(
                lanes.LEGACY.format(lane=lane) + f"; stop its agent and remove its worktree yourself, then "
                f"`steward lane retire {lane} --by-hand`"
            )
        lanes.append(root, lane, "lane.retired", {"by_hand": True}, environ, by="root")
        print(f"retired {lane} (by hand: nothing stopped or removed)")
        return 0
    backend = BACKENDS[launch["backend"]](root, environ)
    with lanes.locked(root, lane, environ):
        # As it is now: a start in flight, or another retire, records under this lock.
        launch = lanes.owned(root, lane, environ)
        if launch.get("retired"):
            print(f"{lane} is already retired")
            return 0
        # Only a tree an agent may have run in holds a lane's work: a start refused before that left none. An
        # older steward's record has no `launched`, and wrote it only for a start that reached its launch.
        launched = launch.get("launched", True)
        kept = _stop(backend, lane, launch, args.agent_stopped)
        reasons, head = [kept] if kept else [], None
        worktree = Path(launch["worktree"]) if launch.get("worktree") else None
        if not reasons and launched and worktree is not None and worktree.exists():
            gitdir = Path(launch["gitdir"])
            try:
                # Not into submodules: a submodule's git runs with its own config, which the lane wrote.
                if dispatch.lane_git(gitdir, worktree, "status", "--porcelain", "--ignore-submodules=dirty"):
                    reasons.append("the worktree has uncommitted changes")
                unpushed = dispatch.lane_git(
                    gitdir, worktree, "rev-list", "--count", *dispatch.unpushed(launch)
                )
                if unpushed != "0":
                    reasons.append(f"{unpushed} commits are not pushed")
                head = dispatch.lane_git(gitdir, worktree, "rev-parse", "HEAD")
            except Refused as error:
                reasons.append(str(error))
        if not reasons:
            reasons = [f"could not remove {what}" for what in _remove(root, lane, environ)]
        if reasons:  # stopped, so `watch lanes` never takes the lane its owner stopped for dead
            reason = "; ".join(reasons)
            data = {"reason": reason, "worktree": launch.get("worktree")}
            lanes.append(root, lane, "lane.stopped", data, environ, by="root")
            print(log.shown(f"steward lane retire: stopped {lane}, not retired: {reason}"), file=sys.stderr)
            return 1
        lanes.update_record(root, lane, environ, retired=True)
        receipt = {"worktree": launch.get("worktree"), "head": head, "branch": launch.get("branch")}
        lanes.append(root, lane, "lane.retired", receipt, environ, by="root")
    print(f"retired {lane}")
    return 0


def _stop(backend: dispatch.DispatchBackend, lane: str, launch: dict, agent_stopped: bool) -> str | None:
    """Stop the lane's agent, first, so nothing writes to its worktree after the checks that follow; returns
    why its agent may still write, as the backend's `stop`. Refused while its start may have launched an
    agent nothing on record here names, until the owner stopped it (`agent_stopped`)."""
    launched = launch.get("launched", True)
    if launched and not (launch.get("supervisor") or launch.get("dispatch")) and not agent_stopped:
        raise Refused(
            f"lane {lane}'s start may have launched an agent nothing on record here names; stop it "
            f"yourself, then retire or resume {lane} again with `--agent-stopped`"
        )
    return backend.stop(lane, agent_stopped)


def _remove(root: Path, lane: str, environ: Mapping[str, str]) -> list[str]:
    """Remove the lane's worktree, as this host's launch record names it, never its branch. Returns what is
    still there, for the refusal or the retire to name, and a later `lane retire` to remove. The one cleanup
    of every refused start and every retire."""
    launch = lanes.owned(root, lane, environ)
    backend, worktree = BACKENDS[launch["backend"]](root, environ), launch.get("worktree")
    return backend.remove(root / "src" / launch["repo"], Path(worktree)) if worktree else []


def done(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    lane = _own_lane(root, environ)
    print(
        _backend(root, lane, environ).report(
            lane, "lane.done", {"outcome": args.outcome, "body": _body(args.body)}
        )
    )
    return 0


def heartbeat(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    lane = _own_lane(root, environ)
    print(_backend(root, lane, environ).report(lane, "lane.heartbeat", {"phase": args.phase}))
    return 0


def escalate(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    lane = _own_lane(root, environ)
    print(_backend(root, lane, environ).report(lane, "lane.escalation", {"body": _body(args.body)}))
    return 0


def ask(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    lane = _own_lane(root, environ)
    backend = _backend(root, lane, environ)
    state = _lane(root, lane, environ)
    if args.resume:
        if args.resume not in state.asks:
            raise Refused(f"lane {lane} has no ask {args.resume}")
        ask_id = args.resume
    else:
        options = [option.strip() for option in (args.options or "").split(",") if option.strip()]
        ask_id = backend.ask(lane, args.question, options)
        print(ask_id, flush=True)  # before any wait: a kill during the wait never loses the id
    wait = args.wait if args.wait is not None else config.load(root).ask_wait[state.started["agent"]]
    deadline = time.monotonic() + wait
    while True:
        reply = backend.answer(lane, ask_id, max(0.0, deadline - time.monotonic()))
        if reply is not None:
            print(reply["text"], flush=True)
            backend.mark_read(lane, [reply["id"]], "ask")  # only once printed: a kill before keeps it unread
            return 0
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            print(
                f"steward lane ask: no reply yet; get it with `steward lane ask --resume {ask_id}` "
                "or `steward lane check`",
                file=sys.stderr,
            )
            return NO_REPLY
        time.sleep(min(0.2, remaining))


def check(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    lane = _own_lane(root, environ)
    backend = _backend(root, lane, environ)
    unread = backend.check(lane)
    for message in unread:
        if message["kind"] == "lane.reply":
            print(f"reply to {message['data'].get('ask')}: {message['text']}")
        else:
            print(f"message {message['id']}: {message['text']}")
    sys.stdout.flush()
    backend.mark_read(lane, [message["id"] for message in unread], "check")  # only once printed
    return 0


def supervise(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    return plain.supervise(root, args.lane, environ, relaunch=args.relaunch)


ACTIONS = {
    "start": start,
    "list": list_lanes,
    "show": show,
    "send": send,
    "reply": reply,
    "retire": retire,
    "done": done,
    "heartbeat": heartbeat,
    "escalate": escalate,
    "ask": ask,
    "check": check,
    "supervise": supervise,
}
