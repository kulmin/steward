"""What `steward lane start` checks before it makes anything, and the one form of its refusal: the checks
themselves, which give the start what it makes the lane from (`checked`, `Checked`), the base and branch it
starts on (`check_names`), the text the agent's input carries (`uncarried`), the room for one more lane on
this host (`room`), and a failed start's refusal (`denied`)."""

from __future__ import annotations

import argparse
import contextlib
import shutil
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import NamedTuple

from steward import (
    bitcheck,
    cache,
    claudedialogs,
    cli,
    config,
    dispatch,
    environment,
    events,
    filesystem,
    gitfetch,
    gitrun,
    laneaction,
    lanebrief,
    lanelock,
    lanerecord,
    lanes,
    lease,
    linkcheck,
    locks,
    log,
    mcp,
    now,
    orca,
    orcabackend,
    orcacoordinator,
    orcaworkers,
    owngit,
    park,
    plainspawn,
    process,
    refusals,
    safefiles,
    scrub,
    syncplan,
)
from steward.config import parse_duration
from steward.gate import breaker
from steward.project import registry_path
from steward.refusals import Marked, Refusal, Refused, Written


@contextlib.contextmanager
def room(
    root: Path, project: config.Config, environ: Mapping[str, str], besides: str | None = None
) -> Iterator[str | None]:
    """Under the lock every lane start on this host takes, why `lane start` refuses one more lane, if it does:
    past `[lanes] max` (`now.slots`), counted from the cache only while it is set, or past the host's memory
    (`now.memory`), `besides` the lane a resume stops. So two starts, of two projects too, never both take the
    last slot or the same free memory, which a start takes by its launch record before it lets go. The lock
    is on the registry's directory itself, which makes nothing more outside a root (decision 24). Every
    project's starts wait on it, so past `lanelock.LOCK_WAIT` one refuses, naming the process that holds it
    where that can be told: it may be paused or stuck."""
    home = registry_path(environ).parent
    try:
        descriptor = safefiles.beneath(home, home, make=True)
    except OSError as error:
        cause = "steward cannot take the lock of this host's lane starts, so it starts no lane"
        raise Refusal(*locks.refused(cause, home, error)) from None
    with locks.flocked(descriptor, timeout=lanelock.LOCK_WAIT) as held:
        if not held:
            said = "another `steward lane start` still holds the lock of this host's lane starts after "
            said += f"{lanelock.LOCK_WAIT:g} s, so this one starts no lane: try again later"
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


def unshared(root: Path, repo: str, branch: str | None, resumed: str | None) -> None:
    """Refuse a start on `branch`, under the lock of `room`, while a lane of this host's but `resumed`, which
    it resumes, took work over there and is not gone: it may be off the branch, where git keeps none off."""
    for lane, launch in lanerecord.records(root).items():
        past = launch.get("retired") or launch.get("resumed_by") or lane == resumed
        gone = launch.get("gitdir") and not Path(launch["gitdir"]).is_dir()  # none yet: it is starting
        on = launch.get("took") and (launch.get("repo"), launch.get("branch")) == (repo, branch)
        if on and not past and not gone:
            refusal = Marked((f"lane {lane} is on this branch: steer or resume it, or retire it first",))
            raise Refusal(*refusal.marked("The branch", Written(branch)))


def denied(source: Path, error: Exception, step: tuple[str, ...] = ()) -> Marked:
    """The parts of the refusal of a start that failed, `error`, with its caller's `step`, in the one form
    (`Marked`, #320): `error`'s own words, then `step`, then what it holds behind its markers, such as what
    git said; and when one of its gits failed (`gitrun.Failed`), after the git that failed, the shared
    store's directory they read or write (`linkcheck.STARTED`) that a lane took the owner's bits off, named
    with them back as the first step (`Denied`), as git's own words name neither (#313). Walked only once a
    git failed, so a start whose gits succeed pays nothing and steward's own refusals stand, and after
    `planted` found no link there, as it does before each of them (`common_dir`, `source_git`)."""
    said = refusals.parts(error)
    if isinstance(error, gitrun.Failed) and (cause := bitcheck.unreadable_store(source, linkcheck.STARTED)):
        failed, quoted = Marked(said).split()
        said = (*failed, ": ", *cause, *quoted)
    return Marked(said).then(*step)


def uncarried(what: str, text: str) -> str | None:
    """Why `text`, which goes into the agent's input as `what`, cannot: the first control character it holds
    (`log.controls`), which Orca's worker start fails on with no word of the cause (#193)."""
    for line, column, char in log.controls(text):
        return (
            f"{what} holds U+{ord(char):04X} at line {line}, column {column}, a control character the "
            "agent's input cannot carry"
        )
    return None


def check_names(
    source: Path, repo: config.Repo, args: argparse.Namespace, pr: str | None, prefix: str | None
) -> None:
    """Refuse the start's base or branch unless the lane works on it as named, before the lane id, so a
    refused start writes nothing. The branch is `--branch`, a new lane branch under the project's `prefix`
    (`config.lane_branch`; None: a redispatch's --branch, under any), or `pr`, for any lane but a PR reader:
    origin's `refs/heads/<pr>` (`pr_branch`). Steward's own git names the branch as `refs/heads/<branch>`
    and `refs/remotes/origin/<branch>`, or where git reads only a branch name, so no other ref of its short
    name, now or once a fetch or the lane makes one, changes what steward reads. Nor does a ref of another
    case or normalization: each ref the start reads or writes is the one of its bytes, as on a case-sensitive
    store. And a new lane branch has room in the repo (`crowded`)."""
    lane_branch, lane_branch_is = config.lane_branch(prefix)
    if args.branch is not None and not lane_branch.fullmatch(args.branch):
        refusal = Marked((f"--branch is not a new lane branch: {lane_branch_is}",))
        raise Refusal(*refusal.marked("The branch", Written(args.branch)))
    what, branch = ("--branch", args.branch) if args.branch is not None else (f"PR #{args.pr}'s branch", pr)
    base = ("--base", args.base) if args.base is not None else ("default_branch", repo.default_branch)
    # The base, and a PR's branch: git expands a shorthand like @{-1} only later, into a name this check never
    # saw, and refuses a name like -x or an empty one, which is never read as absent. One that is not UTF-8
    # git takes, but steward's records and briefs hold only UTF-8.
    for option, name in [base, (what, branch)] if branch is not None else [base]:
        if refusals.escaped(name) != name:  # shown escaped once scrubbed, as every refusal (`lanecmd.run`)
            raise Refusal(*Marked((f"{option} is not UTF-8",)).marked("The branch", Written(name)))
        if reason := uncarried(option, name):  # the preamble names the branch, and a new one's base
            raise Refused(reason)
        read = owngit.source_git(
            source, "check-ref-format", "--branch", Written(name), errors="surrogateescape"
        )
        if read != name:
            refusal = Marked((f"{option} is not taken as given",)).marked("The branch", Written(name))
            raise Refusal(*refusal.marked("Git reads it as", Written(read)))
    if args.pr is not None and pr is None:  # its head goes into no ref (`gitfetch.resolve_target`)
        return
    if pr is None:  # a new lane branch, or a redispatch's
        crowded(source, args.branch or prefix)
    # No ref the start or the lane reads or writes opens another's loose file or directory, nor does its
    # reflog (`gitfetch.unfolded`): the lane's branch, a new <prefix><lane id> by its prefix's directory as
    # its id is made later, the ref its push writes under the upstream `add_worktree` sets, and what it
    # starts from. Checked last, after the checks of its names below, which find a twin whatever the
    # filesystem. Each as its parts, so the refusal names the path the start reads only where that is
    # steward's own.
    if args.branch is None:
        own = (Written(pr),) if pr else (prefix.removesuffix("/"),)
    elif prefix is None:  # a redispatch's, under whatever prefix its parked lane started
        own = (Written(args.branch),)
    else:  # the prefix is the project's: every new lane branch starts with it
        own = (prefix, Written(args.branch.removeprefix(prefix)))
    refs = {
        ("refs/heads/", *own),
        ("refs/remotes/origin/", *own),
        ("refs/remotes/origin/", Written(pr or base[1])),
    }
    if branch is None:  # <prefix><lane id>, a new lane branch by its id
        gitfetch.unfolded(source, refs)
        return
    # origin's default as the clone last saw it, read locally: no network round trip on a start. The full
    # refname, since a short one turns ambiguous when a local branch or tag is named origin/<default>.
    head = owngit.source_git(
        source, "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD", check=False, errors="surrogateescape"
    )
    bases = {args.base, repo.default_branch, head.removeprefix("refs/remotes/origin/")} - {None, ""}
    # Folded, whatever the filesystem: where it folds case and normalization, refs/heads/MAIN is main's file.
    if filesystem.folded(branch) in {filesystem.folded(each) for each in bases}:
        refusal = Marked((f"{what} is a base branch; a lane never works on one",))
        raise Refusal(*refusal.marked("The branch", Written(branch)))
    # And a local branch, loose or packed, held or not: there -b would write Fix's file, or move its tip. The
    # names come NUL-ended, as data, since one may hold any other whitespace, and as their bytes, so one that
    # is not UTF-8, never the branch's twin, is never taken for one. Only the one of the same bytes is the
    # lane's own.
    heads = owngit.source_git(
        source, "for-each-ref", "--format=%(refname)%00", "refs/heads/", errors="surrogateescape"
    )
    for ref in (each.lstrip("\n") for each in heads.split("\0")):
        name = ref.removeprefix("refs/heads/")
        if filesystem.folded(name) == filesystem.folded(branch) and name != branch:
            refusal = Marked((f"{what} differs only in case or normalization from a local branch",))
            refusal = refusal.marked("The branch", Written(branch))
            raise Refusal(*refusal.marked("The local branch", Written(name)))
    gitfetch.unfolded(source, {*refs, ("refs/remotes/origin/HEAD",)})


def crowded(source: Path, name: str) -> None:
    """Refuse the lane branch `name`, or each branch under the prefix `name` (ending in /), when a branch,
    local or origin's, sits at one of its directories or below it, beside which git cannot make it (`git
    branch steward` leaves no room for steward/<lane id>)."""
    first = name.split("/", 1)[0]
    homes = ("refs/heads/", "refs/remotes/origin/")
    listed = owngit.source_git(
        source,
        "for-each-ref",
        "--format=%(refname)%00",
        *(f"{home}{first}" for home in homes),
        errors="surrogateescape",
    )
    for ref in (each.lstrip("\n") for each in listed.split("\0")[:-1]):  # NUL-ended, the last one too
        branch = next(ref.removeprefix(home) for home in homes if ref.startswith(home))
        if name.startswith(f"{branch}/") or branch.startswith(f"{name}/"):
            cause = "the lane branch has no room in this repo: the ref sits"
            refusal = Marked((cause, " at one of the branch's directories or below it"))
            refusal = refusal.marked("The prefix" if name.endswith("/") else "The branch", Written(name))
            raise Refusal(*refusal.marked("The ref", Written(ref)))


def check_head(args: argparse.Namespace) -> None:
    """Refuse a gate without its PR and exact head, and a head for any other lane."""
    if args.kind == "gate" and (args.pr is None or args.head is None):
        raise laneaction.UsageError("a gate needs both --pr and --head, so it reviews an exact head")
    if args.head is not None and not gitrun.SHA.fullmatch(args.head):
        raise laneaction.UsageError(f"--head must be a full commit SHA, not {args.head!r}")
    if args.head is not None and args.kind != "gate":
        raise laneaction.UsageError("--head is for gates; an author with --pr checks out the PR's branch")


class Hosted(NamedTuple):
    """What the home of a lane started here for it gives its start (`hostedstart.start`), which holds the
    lane's lock."""

    lane: str
    home: tuple[str, int]  # the host that must hold the lease, and its epoch (`lease.hold`)
    spec: str  # the brief, whole


class Checked(NamedTuple):
    """What `lane start` makes its lane from, once `checked` passed it."""

    project: config.Config
    due: int  # seconds from the start to its expectation's due time
    repo: config.Repo
    spec: str  # the brief
    rules: list[tuple[str, str]]  # the kind's rule snippets, by name
    source: Path  # the repo's source checkout
    url: str  # origin's, the repo of the slug on GitHub
    pr: str | None  # the PR's branch, of a lane with --pr but a PR reader
    resumed: str | None  # the lane a resume stops
    agent: str
    executable: str | None  # a plain lane's agent, found on PATH
    servers: tuple[mcp.Server, ...]  # the lane's MCP servers
    backend: dispatch.DispatchBackend
    refs: dict[str, str | int | None]  # the kind, repo, PR and issue, which lane.started and a refusal name


def checked(
    root: Path,
    args: argparse.Namespace,
    environ: dict[str, str],
    redispatched: park.Redispatch | None,
    hosted: Hosted | None,
) -> Checked:
    """What `lane start` checks before it makes anything, or a resumed lane is stopped: its arguments, the
    agent's input, the source and the names it starts on, a gate's breaker, the lease, the sync block it
    keeps up to date (`syncplan.keep_out`), the room for one more lane, the backend and the agent, and an
    earlier lane for the same work whose agent may still start, or a live one elsewhere on its PR."""
    project = config.load(root)
    check_head(args)
    if args.branch is not None and (args.pr or args.resume) is not None:
        raise laneaction.UsageError("--branch is for a new branch, not a PR's or a resumed lane's")
    if args.resume is not None and (args.kind != "author" or (args.pr or args.issue) is None):
        raise laneaction.UsageError(
            "--resume is for an author with --pr, or --issue before there is one: it takes over a lane's work"
        )
    if args.agent_stopped and args.resume is None:
        raise laneaction.UsageError(
            "--agent-stopped is for --resume: it says the resumed lane's agent is stopped"
        )
    for option, value in (("--model", args.model), ("--effort", args.effort)):
        if value is not None and refusals.escaped(value) != value:  # lane.started holds it, which is UTF-8
            raise laneaction.UsageError(f"{option} {refusals.escaped(value)} is not UTF-8")
    due = parse_duration(args.due) if args.due is not None else project.due[args.kind]
    repo = laneaction.repo(project, args.repo)
    # UTF-8 under any locale; a byte that is not stays a surrogate escape, which `scrub.check` refuses
    given = redispatched or hosted
    spec = given.spec if given else cli.read(args.spec, "--spec").decode(errors="surrogateescape")
    rules = lanebrief.snippets(project, args.kind)
    for text in [spec, *(text for _, text in rules)]:
        scrub.check(text)
    # What the agent is given holds no control character, which Orca's worker start fails on with no word of
    # why (#193): checked before the start calls Orca, changes anything or stops a resumed lane. Here the
    # brief, the snippets, and the setup and root the preamble names; the base and branch it names in
    # `check_names`. Steward makes the rest, or config's patterns bound it; the lane contract is
    # tracked text, which CI's scan checks.
    texts = [
        ("the brief (--spec)", spec),
        *((f"the {args.kind} rule snippet {name}", text) for name, text in rules),
        (f"repo {repo.name}'s setup", repo.setup),
    ]
    for what, text in texts:
        if reason := uncarried(what, text):
            raise Refused(f"{reason}: remove it, or write its escape")
    if reason := uncarried("the project root", str(project.root)):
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
        # makes nothing. A PR reader checks out the PR's head detached.
        works = args.pr is not None and args.kind not in config.PR_READERS
        pr = gitfetch.pr_branch(source, url, args.pr) if works else None
        # A redispatch keeps the branch its parked lane started on, under whatever prefix the project had
        # then: only the rules every prefix shares bound it
        check_names(source, repo, args, pr, None if redispatched and args.branch else project.branch_prefix)
    except gitrun.Failed as error:  # steward's own refusals pass as they are
        raise Refusal(*denied(source, error)) from None
    # Read from GitHub and the log, before anything changes; at a hosted start's home, as
    # the log here may lag
    if args.kind == "gate" and not hosted:
        breaker(root, repo, args.pr)
    # Dispatch: re-read from origin each time, once the source's own refusals are past, before anything
    # changes or a Run is bound.
    lease.hold(root, environ, home=hosted.home if hosted else None)
    if pr and not given:  # a hosted start's home has looked in its own log (`farlanes.start`)
        lanes.untaken(root, repo.name, args.pr, pr, besides=events.host_id(root, environ, create=True))
    syncplan.keep_out(root, project, environ)  # so no lane's worktree syncs
    # The lane slots and the host's memory, their lock and the cache the slots are counted from, before
    # anything is made or a resumed lane is stopped, which frees what the resume takes; counted again as the
    # launch record takes this lane's (`lanestart.start`), which a start that took the last meanwhile refuses
    resumed = lanerecord.resolve(root, args.resume) if args.resume else None
    with room(root, project, environ, resumed) as full:
        if full:
            raise Refused(full)
    agent = args.agent or project.agent
    if hosted:  # its machine needs no Orca, and its home reads the lane from the log alone
        chosen, reason = "plain", ()
    else:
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
    return Checked(
        project,
        due,
        repo,
        spec,
        rules,
        source,
        url,
        pr,
        resumed,
        agent,
        executable,
        servers,
        backend,
        refs,
    )
