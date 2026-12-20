"""What `steward lane start` checks before it makes anything, and the one form of its refusal: the base and
branch it starts on (`check_names`), the text the agent's input carries (`uncarried`), the room for one more
lane on this host (`room`), and a failed start's refusal (`denied`)."""

from __future__ import annotations

import argparse
import contextlib
import re
from collections.abc import Iterator, Mapping
from pathlib import Path

from steward import (
    bitcheck,
    cache,
    config,
    filesystem,
    gitfetch,
    gitrun,
    lanelock,
    linkcheck,
    locks,
    log,
    now,
    owngit,
    process,
    refusals,
    safefiles,
)
from steward.project import registry_path
from steward.refusals import Marked, Refusal, Refused, Written

# A new lane branch, --branch or steward/<lane id>: an allowlist, a name that no ref or file git writes
# itself, no object id and no shorthand git expands ever has (#53); one from elsewhere never moves it
# (`check_names`)
LANE_BRANCH = re.compile(r"(?=.{1,100}\Z)steward/[a-z0-9]+(?:[-_/][a-z0-9]+)*")
LANE_BRANCH_IS = "steward/ and lowercase letters and digits joined by -, _ or /, at most 100 characters"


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


def check_names(source: Path, repo: config.Repo, args: argparse.Namespace, pr: str | None) -> None:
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
    # No ref the start or the lane reads or writes opens another's loose file or directory, nor does its
    # reflog (`gitfetch.unfolded`): the lane's branch, a new steward/<lane id> by its directory as its id is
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
