"""What steward asks origin: its URL (`origin_url`), one ref fetched by its SHA (`fetch`), the branch of a PR
(`pr_branch`), and the checkout a lane starts on (`resolve_target`), refused where a local branch holds
work origin lacks (`_local`) or where a ref steward needs opens another's on a filesystem that folds case
(`unfolded`)."""

from __future__ import annotations

import itertools
from collections.abc import Iterable
from pathlib import Path

from steward import dispatch, filesystem, owngit
from steward.config import PR_READERS, Repo
from steward.project import GITHUB_REMOTE
from steward.refusals import Marked, Refusal, Refused, Written

# A fetch that writes no ref but those its refspecs name: no tag, no FETCH_HEAD, no submodule's
FETCH = ("fetch", "--quiet", "--no-tags", "--no-write-fetch-head", "--no-recurse-submodules")
MOVED = (
    "has moved from the head the lane was parked at; redispatch it with `--head <its head now>` once you "
    "have checked what that holds"
)


STEWARD = "kulmin/steward"  # steward's own repository, which is public


def https_url(slug: str) -> str:
    """GitHub's https URL of the repo `slug`."""
    return f"https://github.com/{slug}.git"


def origin_url(source: Path, slug: str) -> str:
    """GitHub's URL of the repo `slug`, by the transport of origin's first URL in the config git reads in the
    checkout `source` (`owngit.settings`, the files it includes too), https or ssh: the one thing of that
    config, which a lane may write (#122, #128), that picks what steward asks. Nothing else of it reaches git
    or a refusal. Of several URLs, the first, which git fetches from; none refuses, naming the command that
    sets one. A checkout with no repository, or a link a lane made in its git, refuses first
    (`owngit.common_dir`), as git there would read another repository's config, or the owner's global config
    alone. Read in `source` alone, never in a lane's tree: it is the repository's one origin, which each fetch
    of steward's for it asks, a lane tree's lazy one too (`owngit.lane_git`), whatever URL that tree's own git
    would take."""
    owngit.common_dir(source)
    urls = owngit.settings(source.parent.parent, source, r"^remote\.origin\.url$")
    if not urls:
        raise Refused(
            f"the config git reads in {source} names no URL for origin, which steward asks GitHub by; set "
            f"GitHub's, `git -C {source} config remote.origin.url {https_url(slug)}`"
        )
    url = urls[0][1] or ""
    if GITHUB_REMOTE.fullmatch(url) is None:
        raise Refusal(
            f"origin's first URL in the config git reads in {source} is no https or ssh URL of GitHub's"
        )
    return https_url(slug) if url.startswith("https:") else f"git@github.com:{slug}.git"


def resolve_target(
    source: Path,
    repo: Repo,
    url: str,
    *,
    kind: str,
    pr: int | None,
    head: str | None,
    base: str | None,
    branch: str,
    adopt: dispatch.Adopted | None = None,
    at: str | None = None,
) -> dispatch.Target:
    """Fetch what the lane needs from origin, at `url` (`origin_url`), and decide its checkout, refusing what
    would be wrong: a gate's PR head that is not `head`, and a PR branch or `branch` that another worktree
    holds or that holds commits the remote branch lacks. An investigate lane with `pr` starts as a gate, at
    whatever head origin has; any other lane with `pr` works on `branch`, the PR's (`pr_branch`).
    `adopt`: the branch and tip a stopped lane left (`lane start --resume`), which the new lane takes over as
    they are, once `branch` is that branch and the tip holds all of `origin`'s, which without `pr` may have
    none yet. `at`: the commit a parked lane's `branch`, or a parked PR reader's PR, is at on origin (`lane
    redispatch`), with or without `pr`, refused unless the fetched tip, the one checked out, is exactly it;
    one without `pr` keeps the `base` it started from, as one resumed without a `base` does. Nothing in the
    source checkout's branches changes here."""
    if pr is not None and kind in PR_READERS:
        # Into no ref: steward keeps none of its own among origin's branches, where one at
        # refs/remotes/origin/pr/<N> leaves no room for a branch pr/<N>/x (#771). The lane's worktree holds
        # the commit.
        sha = fetch(source, url, (f"refs/pull/{pr}/head",))
        if at is not None and sha != at:
            gated = (
                "has moved from the head the gate was parked at, which its brief names; gate its head now "
                "with a brief of its own (`steward lane start --kind gate`)"
            )
            moved = Marked((f"PR #{pr} {gated if kind == 'gate' else MOVED}",))
            raise Refusal(*moved.marked("Its head", Written(sha)).marked("The head", Written(at)))
        if kind == "gate" and sha != head:
            raise Refusal(f"PR #{pr}'s head is ", Written(sha), ", not --head ", Written(head))
        return dispatch.Target(sha, None, None, "detached", url)
    if pr is not None or at is not None or adopt is not None:
        name = Written(branch)
        refs = (("refs/heads/", name), ("refs/remotes/origin/", name))
        remote = fetch(source, url, *refs, absent=adopt is not None and pr is None)
        if at is not None and remote != at:
            moved = Marked((f"origin's branch {MOVED}",)).marked("The branch", name)
            moved = moved.marked("Its head", Written(remote))
            raise Refusal(*moved.marked("The head", Written(at)))
        if adopt is None:
            kept = base if pr is None else None  # a parked lane's, which a PR has in its own
            return dispatch.Target(
                remote, branch, kept, "pr-branch", url, _local(source, branch, branch, remote)
            )
        stopped, tip = adopt.launch["branch"], adopt.tip
        if stopped != branch:
            refusal = Marked((f"PR #{pr}'s branch is not the branch of the lane it resumes",))
            refusal = refusal.marked("The PR's branch", name)
            raise Refusal(*refusal.marked("The lane's branch", Written(stopped)))
        if remote and not contains(source, tip, remote):
            refusal = Marked(("origin's branch has commits that the resumed lane's tip lacks",))
            raise Refusal(*refusal.marked("The branch", name).marked("The tip", Written(tip)))
        local = _local(source, branch, branch, tip)
        kept = None if pr else base or adopt.launch.get("base")
        return dispatch.Target(tip, branch, kept, "pr-branch", url, local, adopt.saved)
    base = base or repo.default_branch
    name = Written(base)
    sha = fetch(source, url, ("refs/heads/", name), ("refs/remotes/origin/", name))
    return dispatch.Target(sha, branch, base, "new-branch", url, _local(source, branch, base, sha))


def fetch(
    source: Path,
    url: str,
    remote: tuple[str, ...],
    ref: tuple[str, ...] = (),
    grows: Path | None = None,
    absent: bool = False,
) -> str:
    """Origin's ref of exactly the name `remote`, at `url`, as the ref `ref`, forced, or into no ref without
    `ref`, each given as its parts, refused when origin has none, or "" where it may be `absent`: fetched by
    the SHA of its line in `ls-remote`, as a refspec's source is taken by git's rev-parse rules, so where
    origin lacks `refs/heads/<b>` it takes `refs/tags/refs/heads/<b>`, and ls-remote lists each ref whose tail
    its pattern matches. The one ref this writes, if any, never through a link a lane made on its way or its
    reflog's (`linkcheck.planted`), no tag it would follow, no FETCH_HEAD and no submodule's ref, so a fetch
    never moves a ref steward does not name and walk (`unfolded`). As every git of steward's in the source,
    against steward's own common directory (`owngit.source_git`), so it reads none of the source's config,
    which a lane may write (#128, #132), and with the source's objects, refs and shallow file: origin sends
    only what is new, and a shallow source gets what its boundary needs. With `grows`, bounded by its growth
    (`gitrun.git`), not by `gitrun.GIT_WAIT`. Returns that SHA, origin's, which a lane cannot change as it may
    the ref (#450)."""
    # Lines split on \n alone, which no ref name holds; names keep their bytes, as `pr_branch` reads them
    listed = owngit.source_git(source, "ls-remote", url, remote, errors="surrogateescape", remote=url).split(
        "\n"
    )
    name = "".join(remote)
    tip = next((sha for sha, _, each in (line.partition("\t") for line in listed) if each == name), "")
    if not tip and absent:
        return ""
    if not tip:
        missing = Marked(
            ("origin has no ref of the exact name steward fetches; push it, or name one origin has",)
        )
        raise Refusal(*missing.marked("The ref", *remote))
    refspec, writes = (("+", tip, ":", *ref), [ref]) if ref else ((tip,), [])
    owngit.source_git(
        source, *FETCH, url, refspec, remote=url, writes=writes, registrations=True, grows=grows
    )
    return tip


def pr_branch(source: Path, url: str, pr: int) -> str:
    """The branch on `origin` whose tip is PR #`pr`'s head: the branch a lane with `pr` works on, but
    for `config.PR_READERS`. Read from origin, never fetched: no ref moves before the start has checked the
    name (`resolve_target` fetches it). Refused when no branch, or more than one, has that tip."""
    pull = f"refs/pull/{pr}/head"
    # Lines split on \n alone, which no ref name holds: one may hold any other line break. Names keep their
    # bytes, so one that is not UTF-8 is never taken for another.
    listed = owngit.source_git(
        source, "ls-remote", url, pull, "refs/heads/*", errors="surrogateescape", remote=url
    )
    lines = listed.split("\n")
    refs = {ref: sha for sha, ref in (line.split("\t", 1) for line in lines if line)}
    if pull not in refs:
        raise Refused(f"origin has no {pull}, PR #{pr}'s head")
    sha = refs[pull]
    heads = [
        ref.removeprefix("refs/heads/")
        for ref, tip in refs.items()
        if tip == sha and ref.startswith("refs/heads/")
    ]
    if len(heads) != 1:
        where = "the tip of several branches" if heads else "the tip of no branch"
        refusal = Marked((f"PR #{pr}'s head is {where} on origin, so its branch is unknown",))
        found = (Written(", ".join(heads)),) if heads else ()
        raise Refusal(*refusal.marked("The head", Written(sha)).marked("Its branches", *found))
    (name,) = heads
    return name


def _local(source: Path, name: str, remote: str, tip: str) -> str | None:
    """The tip of the local branch `name`, which the lane may reuse (a fix round's PR branch, or a branch an
    earlier lane kept), or None when there is none. Refused while another worktree holds it, in any case, or
    while it holds a commit that `tip`, origin's branch `remote` as `fetch` read it, lacks: that is someone's
    work, left as is."""
    # Before the lookup, which is case-sensitive for a packed ref, so a held Fix is found whether or not fix
    # resolves.
    # Lines split on \n alone, which no branch name holds: -z needs git 2.36. A path that holds a \n reads as
    # more lines, never fewer, so at worst a name made of its tail is refused as held.
    # The first tree is the source, which git names by the common directory it runs with.
    path = None
    listed = owngit.source_git(
        source, "worktree", "list", "--porcelain", errors="surrogateescape", registrations=True
    )
    for line in listed.split("\n"):
        if line.startswith("worktree "):
            path = line.removeprefix("worktree ") if path is not None else str(source)
        # Folded, whatever the filesystem: where it folds, refs/heads/Fix is fix's file.
        elif filesystem.folded(line) == filesystem.folded(f"branch refs/heads/{name}"):
            refusal = Marked(("the lane's branch is checked out in a worktree",))
            raise Refusal(*refusal.marked("The branch", Written(name)).marked("The worktree", Written(path)))
    ref = ("refs/heads/", Written(name))
    local = owngit.source_git(source, "rev-parse", "--verify", "--quiet", ref, check=False) or None
    if local is None:
        return None
    if not contains(source, tip, local):
        refusal = Marked(("the local branch has commits that origin's branch lacks; it is left as is",))
        refusal = refusal.marked("The branch", Written(name))
        raise Refusal(*refusal.marked("Origin's branch", Written(remote)))
    return local


def unfolded(source: Path, refs: Iterable[tuple[str, ...]]) -> None:
    """Refuse unless the filesystem opens each of `refs`, each as its parts (`Written` for a name steward did
    not write), and the reflog git writes beside it, by the loose path of its bytes, as a case-sensitive store
    does. Where it folds case and normalization, a loose file or directory of another case (a
    refs/heads/Steward/ that refs/heads/steward/x opens) stands in for it to every git that reads or writes
    it, while git's packed lookup and its listings go by the bytes. Asked of the filesystem itself, so a store
    that folds nothing never refuses. The refusal says what it found and leaves it to a person, with no
    remedy: every git command that repairs a twin follows a link a lane can plant (DESIGN §2, known limits).
    It names the path the start reads, which opens the twin there, only where that path is steward's own
    text, and each ref it needs and the twin that ref opens only after its cause, behind fixed markers
    (`Marked`, #326)."""
    common = owngit.common_dir(source)
    opened = {}  # each path, as its parts, that opens another's file or directory: what it reads, and that
    for path in (each for ref in sorted(refs, key="".join) for each in (ref, ("logs/", *ref))):
        at = common
        for part in "".join(path).split("/"):
            if (
                twin := filesystem.listed(at, part)
            ) is None:  # nor below it: git reads a packed ref by its bytes
                break
            if twin != part:
                opened[path] = (at / part, at / twin)
                break
            at /= part
    if not opened:
        return
    found, read = Marked(()), set()
    for path, (at, twin) in opened.items():
        found = found.marked("Steward needs", *path).marked("It opens", Written(twin.relative_to(common)))
        own = "".join(itertools.takewhile(lambda part: not isinstance(part, Written), path))
        if len(str(at.relative_to(common))) <= len(own):
            read.add(str(at))
    where = [", read at ", ", ".join(sorted(read))] if read else []
    raise Refusal(
        "a ref or reflog steward needs opens another's, which differs only in case or normalization from it, "
        "on this filesystem, which folds case",
        *where,
        "; steward starts no lane that needs such a ref until a person resolves the twin (DESIGN §2, known "
        "limits: case twins)",
        *found,
    )


def contains(source: Path, tip: str | tuple[str, ...], commit: str) -> bool:
    return owngit.source_git(source, "rev-list", "--count", commit, "--not", tip, "--") == "0"
