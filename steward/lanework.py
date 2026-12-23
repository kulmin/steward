"""What removing a lane's tree deletes that a retire refuses to (`work`): its uncommitted changes, what its
git directory holds, its unpushed commits and its checked-out submodules' work (`submodule_work`); and the
owner's way out of such a refusal (`by_hand`)."""

from __future__ import annotations

import contextlib
import functools
import json
import re
from collections.abc import Iterable
from pathlib import Path

from steward import changes, dispatch, gitdirs, gitfetch, github, laneaction, lanetree, owngit, refusals
from steward.refusals import Marked, Refused, Written

# The files of a checked-out submodule's git directory that hold its commits (`submodule_work`), read for
# every object id in them, a reflog's old ones too: HEAD and the pseudo-refs a clean tree keeps
# (`gitdirs.OWN_REF`), and every ref and reflog but a remote-tracking one, which holds what a remote had and
# may have dropped since. And all else a clean submodule's git directory holds, as a clone, a fetch, a commit,
# a reset and a gc leave it, an allowlist as `gitdirs.CLEAN` is: its config, description and hooks, which no
# git of steward's reads, its info, its objects and its remote-tracking refs; never a pending operation's
# state, a stash's aside from its ref, a nested submodule's git directory (`modules`), a worktree of its own,
# LFS objects or rerere's resolutions, nor another `commondir` for its refs.
SUBMODULE_REFS = re.compile(
    r"HEAD|ORIG_HEAD|AUTO_MERGE|REBASE_HEAD|(logs/)?(?!refs/remotes/)refs/.+|logs/HEAD"
)
SUBMODULE_CLEAN = re.compile(
    r"FETCH_HEAD|COMMIT_EDITMSG|gc\.log(\.lock)?|index|sharedindex\.([0-9a-f]{40}|[0-9a-f]{64})"
    r"|fsmonitor--daemon\.ipc|config|description|packed-refs|shallow|(hooks|info|objects)/.+"
    r"|(logs/)?refs/remotes/.+"
)


def work(
    source: Path, launch: dict, slug: str, subs: Iterable[changes.Submodule] = ()
) -> tuple[str | None, list[tuple[str, ...]], list[tuple[str, ...]], set[str]]:
    """What removing a lane's tree and its git directory deletes that a retire refuses to: its HEAD, None when
    git cannot read it, its work, each as a refusal's parts in steward's words: uncommitted changes
    (`changes.CHANGES`, refused first while git cannot see all of the tree, `changes.changed`), what its git
    directory holds beyond a clean tree's (`gitdirs.unclean`), the commits on HEAD that
    origin, GitHub's repo `slug`, holds at none of its refs (`owngit.unpushed`), with HEAD, those that only
    refs and reflogs private to the tree hold, and each of those git cannot check (`could_not_check`); and,
    apart, what git said of each it cannot, which a lane's files can make say anything (a line it writes in
    the shared repository's `shallow`), for `by_hand` to quote after its step. Read through the launch
    record's git directory, never the tree's own `.git`, so it reads the same whether the tree lost its git
    link or lost its directory, which leaves only what the index stages; and the work in each of its
    checked-out submodules `subs` (`submodule_work`), named with the submodule, behind a marker of its own.
    Last, the refs of saved work (`keep`) on origin, none unless its others hold all the lane's commits."""
    gitdir = Path(launch["gitdir"])
    work: list[tuple[str, ...]] = []
    said: list[tuple[str, ...]] = []
    url = None  # one steward cannot ask by counts below, as commits it could not check
    with contextlib.suppress(Refused):
        url = gitfetch.origin_url(source, slug)
    try:
        work.extend(changes.changed(source, launch, url, subs))
    except changes.Unseen:
        raise
    except Refused as error:
        unchecked, quoted = could_not_check("uncommitted changes steward could not check", error)
        work.append(unchecked)
        said.append(quoted)
    own: set[str] = set()
    try:
        held, own = gitdirs.unclean(source, launch)
        if held:
            work.append((f"what its git directory {gitdir} holds beyond a clean tree's",))
            said.append(
                Marked(()).marked("Beyond a clean tree's, its git directory holds", laneaction.shown(held))
            )
    except Exception as error:  # any, as a lane writes what is read: it counts, and never stops the retire
        unchecked, quoted = could_not_check(
            f"what its git directory {gitdir} holds, which steward could not list", error
        )
        work.append(unchecked)
        said.append(quoted)
    for sub in subs:
        held, quoted = submodule_work(source, launch, sub)
        work += held
        said += quoted
    try:
        # What origin holds at any ref, a fork PR's head at refs/pull/<n>/head too, asked of origin itself: a
        # lane may write any remote-tracking ref, and the shared config that names origin's URL and rewrites
        # it (#122). So steward asks GitHub's `slug` by its own URL (`origin_url`), through its own common
        # directory (`owngit.source_git`), where no lane's rewrite of it applies (`gitrun.git`). The
        # owner's global and system config applies, each `includeIf` of theirs matching as in the repository,
        # save `"hasconfig:remote.*.url:"`, which git before 2.36 never matches, and git 2.36 or newer matches
        # on the remote URLs that config sets and, on a call that may reach origin, the URL steward asks
        # origin by (`origin_url`), never one the repository's config sets.
        url = url or gitfetch.origin_url(source, slug)
        listed = owngit.source_git(source, "ls-remote", url, remote=url).split("\n")
        # Its tips go on stdin, which holds as many as origin has. A tip never fetched here is left out
        # (`--ignore-missing`), and never fetched now, whatever promisor a lane configured (`lane_git`): a
        # commit only such a tip, or a ref the retire deletes (`keep`), holds counts as not pushed.
        tips = sorted({line.partition("\t")[0] for line in listed if line and "\trefs/keep/" not in line})
        head = owngit.lane_git(source, launch, "rev-parse", "HEAD")
        # What still holds a commit once the tree is gone, steward's own git in the owner's checkout reads: a
        # shared ref or the checkout's own, by its tip, and a shared reflog or the checkout's HEAD's. A symref
        # holds nothing, as a lane may point one, or a chain of them, into a tree's own refs or HEAD, where it
        # dangles once they go; one into a shared ref holds as that ref. So each tip is read once, a symref's
        # left out, and a symref's tip is that of the ref its chain ends at (`%(symref)`) only when that is a
        # shared one. Only tips are counted, never a ref by its name, a resumed lane's branch neither
        # (`owngit.unpushed`): of HEAD's commits, what neither that branch nor origin holds is not pushed.
        refs = owngit.source_git(source, "for-each-ref", "--format=%(refname) %(symref) %(objectname)")
        rows = [line.split(" ") for line in refs.split("\n") if line]
        shared = {name: tip for name, symref, tip in rows if not symref}
        links = {name: shared.get(symref, "") for name, symref, _ in rows if symref}
        _, *held = owngit.unpushed(launch, shared | links)
        pushed = [*held, *(f"^{tip}" for tip in tips)]
        counted = ["rev-list", "--count", "--ignore-missing", "--stdin"]
        unpushed = int(owngit.source_git(source, *counted, stdin="\n".join([head, *pushed])))
        branch = None if launch.get("resumed_by") else launch.get("branch")  # then no more the lane's own
        had = [head, shared.get(f"refs/heads/{branch}", head)]
        lacks = owngit.source_git(source, *counted, stdin="\n".join([*had, *(f"^{tip}" for tip in tips)]))
        saved = {line.partition("\t")[2] for line in listed if "\trefs/keep/" in line and lacks == "0"}
        # Refs private to the tree hold commits too, and go with it: refs/worktree/*, refs/bisect/*,
        # refs/rewritten/* and the tree's reflogs, HEAD's too (#328). The lane's git names every commit a ref
        # or reflog it reads holds, the shared ones with them, and whatever it warns of, a broken ref say,
        # counts as work (`quiet`); and what it never reads, a pseudo-ref, on files a reflog line dated 0, on
        # reftable a log record under the tree's `worktrees/<tree>/` name, steward reads itself (`own`, #334).
        # Of those, what neither HEAD, counted above, nor a tip or reflog there, nor origin holds goes with
        # the tree; an object no commit is, as the tree AUTO_MERGE names, is none to count. A commit only a
        # shared reflog holds survives the retire, but expires there as git's gc expires reflogs.
        reads = ["rev-list", "--no-walk", "--single-worktree", "--all", "--reflog"]
        named = owngit.lane_git(source, launch, *reads, quiet=True).split()
        kept = [*named, *own, f"^{head}", *pushed, *(f"^{tip}" for tip in shared.values())]
        reflogs = [*counted, "--single-worktree", "--not", "--reflog"]
        private = int(owngit.source_git(source, *reflogs, stdin="\n".join(kept)))
    except Refused as error:
        unchecked, quoted = could_not_check("commits steward could not check", error)
        return None, [*work, unchecked], [*said, quoted], set()
    if unpushed:
        work.append((f"{unpushed} commits not pushed, at HEAD ", Written(head)))
    if private:
        work.append((f"{private} commits not pushed that only the worktree's own refs and reflogs hold",))
    return head, work, said, saved


def submodule_work(
    source: Path, launch: dict, sub: changes.Submodule
) -> tuple[list[tuple[str, ...]], list[tuple[str, ...]]]:
    """What removing the tree of `launch` deletes of its checked-out submodule `sub` that a retire refuses to,
    as one refusal's parts in steward's words, none when there is none, the submodule named behind a marker
    of its own: its uncommitted changes, as `work` reads the tree's (`changes.changed`, refused first while
    git cannot see all of it), what its git directory holds beyond a clean submodule's (`SUBMODULE_CLEAN`),
    and the commits its HEAD, refs and reflogs hold (`SUBMODULE_REFS`) that its GitHub repo `sub.slug` holds
    on none of its branches or tags, asked of GitHub by steward's own URL (`origin_url`), so a commit on none
    of them, the one the tree records too, counts; and each it cannot check. Each branch tip GitHub lists that
    the clone lacks, as its branches gain commits after the lane's setup cloned it, is fetched first, bounded
    by progress (`gitrun.git`'s `grows`), so what it holds counts as pushed; a tag tip never is, as a
    shallow clone lacks its history, which may be long, and one whose commit the clone holds subtracts all
    the same, the tag itself held or not. In a shallow clone, whose cut history no tip reaches there, each
    counted commit no other counted one descends from, until one is not, counts as pushed with the commits
    below it once GitHub's compare API says its repo's default branch reaches it; one only the submodule
    holds (GitHub's 404) or only another branch or a tag reaches stops the asking, as the refusal then
    stands, and still counts, with the commits below it, pushed or not. A full clone, each branch tip
    fetched, holds each branch's history, so no answer could change its count, and none is asked.
    Apart, what made a check fail, whole behind a marker, as its words may name the submodule's path, which a
    lane chose. Every git reads the submodule's git directory through a common directory of steward's
    (`changes.scratch_common`), so none reads its config or hooks, and none writes there."""
    work: list[tuple[str, ...]] = []
    said: list[tuple[str, ...]] = []
    gitdir = Path(sub.launch["gitdir"])

    def unchecked(what: str, error: Exception) -> None:
        work.append((f"{what} steward could not check",))
        said.append(Marked(()).marked("Checking it failed", Written(str(error))))

    try:
        work.extend(changes.changed(source, launch, None, sub=sub))
    except changes.Unseen:
        raise
    except Refused as error:
        unchecked("uncommitted changes", error)
    ids: set[str] = set()
    files: set[str] = set()
    try:
        files = gitdirs.files_below(gitdir)
        refs = {path for path in files if SUBMODULE_REFS.fullmatch(path)}
        ids = gitdirs.object_ids(gitdir, refs)
        if beyond := {path for path in files - refs if not SUBMODULE_CLEAN.fullmatch(path)}:
            work.append(("what its git directory holds beyond a clean submodule's",))
            said.append(
                Marked(()).marked(
                    "Beyond a clean submodule's, its git directory holds", laneaction.shown(beyond)
                )
            )
    except Exception as error:  # any, as `work` counts the tree's
        unchecked("what its git directory holds", error)
    if sub.slug is None:
        work.append(
            ("commits steward could not check, as its URL in HEAD's .gitmodules names no GitHub repo",)
        )
    else:
        try:
            url = gitfetch.origin_url(source, sub.slug)
            # Its branches and tags, what "on its remote" means, never a PR's head or merge, which a repo of
            # many PRs holds by the thousand; only the branch tips are fetched, and a tag subtracts only when
            # its commit is in the store; in a shallow clone, a commit subtracts by GitHub's word too (below)
            heads = ("ls-remote", "--heads", "--tags", Written(url))
            listed = owngit.source_git(source, *heads, remote=url).split("\n")
            refs = [line.partition("\t") for line in listed if line]
            tips = sorted({oid for oid, _, _ in refs})
            branches = sorted({oid for oid, _, name in refs if name.startswith("refs/heads/")})
            walk = ("rev-list", "--ignore-missing", "--exclude=refs/remotes/*", "--all", "--stdin")
            revisions = "\n".join(["HEAD", *sorted(ids), *(f"^{tip}" for tip in tips)])
            with changes.scratch_common(source, gitdir) as common:
                lane = functools.partial(owngit.lane_git, source, sub.launch, common=common)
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
                    walked = [line.split() for line in lane(*walk, "--parents", stdin=revisions).splitlines()]
                    below = {parent for _, *parents in walked for parent in parents}
                    reached = []
                    for commit in (commit for commit, *_ in walked if commit not in below):
                        try:
                            asked = github.gh("api", f"repos/{sub.slug}/compare/HEAD...{commit}?per_page=1")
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
    own, marked = laneaction.joined(
        work, "; "
    ).split()  # its nested gitlink paths behind a marker of their own
    held = Marked(("work in a submodule (", *own, ")", *marked))
    return [held.marked("The submodule", Written(sub.path))], said


def could_not_check(what: str, error: Exception) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """`what` steward could not check, as a refusal's parts, with the words of `error` that steward wrote, up
    to its first marker (`Marked`), such as the git that failed, or else to its first part steward did not
    write (`Written`); and apart, the rest, from that marker on, or that part on behind `Git said`, what git
    said, which a lane's files can make say anything, for a refusal to quote only after its whole step
    (`by_hand`, #314)."""
    parts = refusals.parts(error)
    own, quoted = Marked(parts).split()
    if not quoted:
        cut = next((at for at, part in enumerate(parts) if isinstance(part, Written)), len(parts))
        own = (*parts[: cut - 1], parts[cut - 1].removesuffix(": ")) if cut else ()
        quoted = Marked(()).marked("Git said", *parts[cut:])
    return (what, *((" (", *own, ")") if own else ())), quoted


def by_hand(launch: dict, work: list[tuple[str, ...]], said: list[tuple[str, ...]]) -> Marked:
    """The owner's way out of a refusal to remove a lane's tree, as a refusal's parts: first `work`, what
    `work` found there, in steward's words, since the step deletes it, then the removal of the tree's
    directory and its git directory, as the launch record names them (`dispatch.resolved`), so the next
    retire finds no tree to check and removes what git still lists, and only then, behind a fixed marker,
    `said`, what git said (`Marked`, #314). Removing the directory alone leaves the git directory, whose
    HEAD, index and `modules` that retire checks."""
    own, marked = laneaction.joined(
        work, ", "
    ).split()  # a submodule's work, its path behind a marker of its own
    named = ("its removal deletes the work there (", *own, "); ") if work else ()
    step = f"keep what you need; {lanetree.removal(dispatch.resolved(launch))}; then retire the lane"
    return Marked((*named, step, *marked, *laneaction.joined(said)))
