"""What a lane has that GitHub does not, saved there as one ref per lane, `refs/keep/<lane>` (#827): what it
holds, how to take it back and when it goes is in DESIGN. Everything is made in a scratch directory
(`changes.scratch_common`), so the lane's index, refs, stash list and config stay as they are."""

from __future__ import annotations

import functools
import hashlib
import os
import stat
from collections.abc import Callable, Iterator
from pathlib import Path

from steward import (
    changes,
    config,
    gitfetch,
    github,
    gitrun,
    laneaction,
    lanerecord,
    lanes,
    log,
    owngit,
    refusals,
    renewal,
    safefiles,
    scrub,
    submodules,
)
from steward.refusals import Marked, Refusal, Refused, Written

REF = "refs/keep/"
EVERY = 10 * 60  # seconds from one look at a lane to its next
PACE = 60  # seconds from one write to GitHub to the next look, which may write too
MOST = 5 * 2**20  # bytes a saved file may have
LOOK = 20 * 2**20  # bytes of files one look saves, and scans, which takes about 10 s
OVER, PAST = "over 5 MB", "past the 20 MB steward reads at one look"
NAMED = 10  # files one UNPUSHED names, so its text holds each whole
PUSH = ("push", "--quiet", "--no-signed", "--no-follow-tags", "--recurse-submodules=no")
# What the lane's own git reads of the repository's config and steward's does not (`owngit.own_common`)
READS = r"^core\.(excludesfile|attributesfile)$|^status\.showuntrackedfiles$"
# Why each lane's work is not saved, and since when that holds uncommitted work back (None: it holds none)
UNSAVED: dict[str, tuple[str, float | None]] = renewal.KEPT.setdefault("unsaved", {})
# When each lane was last looked at, and under "" when steward last wrote to GitHub here
_LOOKED: dict[str, float] = renewal.KEPT.setdefault("looked", {})
_CLEAN: set[str] = set()  # the objects a look scanned and found clean

Git = Callable[..., str]  # `owngit.lane_git` on the scratch index
Left = list[tuple[str, ...]]  # what is not saved with the rest, each as its path and why
# Each path that is not as at HEAD, with its mode and object there and its object now; then the commit of all
# of it and that commit's parents: HEAD, and the branch's tip while HEAD lacks it, as in a rebase
Taken = tuple[dict[str, tuple[str, str, str]], list[str]]


def tick(root: Path, environ: dict[str, str], now: float) -> bool:
    """Look at one lane, the one whose last look is longest ago, once that is EVERY seconds: so a GitHub that
    does not answer holds a tick up for one lane's calls alone. Each lane this host launched and has not
    retired, by its launch record, or whose ref may have to go. Returns whether the project saves work."""
    if not (saves := config.load(root).save_work):
        UNSAVED.clear()
    due = {
        lane: launch
        for lane, launch in lanerecord.records(root).items()
        if (launch.get("kept") or (saves and not launch.get("retired")))
        and (launch.get("launched", True) and launch.get("gitdir") and launch.get("slug"))
        and abs(now - _LOOKED.get(lane, 0)) >= EVERY
    }
    if not due or abs(now - _LOOKED.get("", 0)) < PACE:
        return saves
    lane = min(due, key=lambda each: _LOOKED.get(each, 0))
    _LOOKED[lane] = now
    launch, taken, dirty = due[lane], None, False
    source, left = root / "src" / launch["repo"], []
    try:
        with changes.scratch_common(source, owngit.own_common(source)) as common:
            how = {"common": common, "index": str(common.parent / "index"), "errors": "surrogateescape"}
            git = functools.partial(owngit.lane_git, source, launch, **how)
            if saves and not launch.get("retired") and Path(launch["worktree"]).is_dir():
                taken = _taken(git, root, launch, lane, common, left)
            why = _saved(git, root, launch, lane, taken, left, now, saves)
        if left and not why:
            _name(root, environ, lane, left)
    except Exception as error:  # any is this lane's alone, and the next look tries again
        why, dirty = log.fitted(*refusals.parts(error)), not taken or bool(taken[0] or left)
    if saves and why and not (taken and taken[1] == launch.get("saved")):  # else the ref holds it all
        UNSAVED[lane] = (why, (UNSAVED.get(lane, ("", None))[1] or now) if dirty else None)
    else:
        UNSAVED.pop(lane, None)
    return saves


def _taken(git: Git, root: Path, launch: dict, lane: str, common: Path, left: Left) -> Taken:
    """What the lane's tree holds, but what steward cannot save as git would (`left`). The scratch index is a
    copy of the lane's, dated as it is, so git reads only the files that changed since that was written."""
    worktree, own, index = Path(launch["worktree"]), Path(launch["gitdir"], "index"), common.parent / "index"
    source, head, written = root / "src" / launch["repo"], git("rev-parse", "HEAD"), os.stat(own).st_mtime_ns
    index.write_bytes(safefiles.contents(own))
    os.utime(index, ns=(written, written))
    # An entry in conflict, or marked so that git ignores its file's edits, becomes a plain one
    plain, marked = [], set()
    staged = git("ls-files", "-v", "--stage", "-z")
    for info, _, path in (entry.partition("\t") for entry in staged.split("\0")[:-1]):
        tag, mode, oid, _ = info.split(" ")
        if tag == "M" or (tag != "H" and os.path.lexists(worktree / path)):
            plain.append((path, mode, oid))
            marked |= {path} if tag != "M" else set()
    _put(git, plain)
    theirs = {key: value or "" for key, value, _ in owngit.settings(root, worktree, READS, kind="path")}
    asked = [each for pair in theirs.items() for each in ("-c", "=".join(pair))]
    listing = [*asked, "ls-files", "-z", "-m"]
    if theirs.get("status.showuntrackedfiles") not in ("no", "false"):  # Claude's lock is no work of the lane
        listing += ["-o", "--exclude-standard", f"--exclude=/{changes.CLAUDE_LOCK}"]
    try:
        listed = git(*listing, quiet=True)
    except gitrun.Warned as warned:
        left.append(("what git cannot read: ", warned.args[-1]))
        listed = git(*listing)
    adds, gone, total, real = [], [], 0, functools.cache(os.path.realpath)
    for path in reversed(dict.fromkeys(listed.split("\0")[:-1])):  # the tracked files first
        at = worktree / path
        try:  # below a link, git holds nothing
            entry = os.lstat(at) if real(at.parent) == str(Path(real(worktree), path).parent) else None
        except OSError as error:
            entry = None if isinstance(error, FileNotFoundError | NotADirectoryError) else error
        mode, size, why = getattr(entry, "st_mode", 0), getattr(entry, "st_size", 0), None
        if not entry or (stat.S_ISDIR(mode) and not os.path.lexists(at / ".git")):
            gone.append((path, "0", head))
        elif stat.S_ISDIR(mode):  # a submodule at another commit too
            why = "a git repository of its own"
        elif not (stat.S_ISLNK(mode) or (stat.S_ISREG(mode) and os.access(at, os.R_OK))):
            why = "steward cannot read it"
        elif size > MOST or total + size > LOOK:
            why = OVER if size > MOST else PAST
        else:
            total += size
            adds.append(path)
        left += [(Written(path), f" ({why})")] if why else []
    left += _inside(source, lane, launch) if "160000 " in staged else []
    attributes, theirs = common / "info/attributes", owngit.common_dir(source) / "info/attributes"
    attributes.write_text("* -text -ident -filter -working-tree-encoding\n")  # each file as its bytes are
    _put(git, gone)
    git("update-index", "--add", "--remove", "--replace", "-z", "--stdin", stdin="\0".join(adds))
    fields = git("diff-index", "--cached", "--raw", "--no-renames", "-r", "-z", head, "--").split("\0")
    infos = (info[1:].split(" ") for info in fields[:-1:2])
    held = {path: (mode, old, new) for (mode, _, old, new, _), path in zip(infos, fields[1::2], strict=True)}
    # What git stores in another form, encrypted or in Git LFS, by the attributes the lane's own git reads
    attributes.write_bytes(theirs.read_bytes() if theirs.is_file() else b"")
    said = git(*asked, "check-attr", "-z", "--stdin", "filter", stdin="\0".join(held)).split("\0")
    filters = dict(zip(said[::3], said[2::3], strict=False))
    out = {path: what for path in held if (what := _secret(os.fsencode(path)))}
    out |= dict.fromkeys(marked & held.keys(), "marked assume-unchanged or skip-worktree")
    out |= {
        path: "stored through a git filter" for path in held if filters[path] not in ("unspecified", "unset")
    }
    out = {path: why for path, why in out.items() if held[path][2].strip("0")}  # a deletion is saved
    _leave(git, held, out, left)
    parents = [head]
    if launch.get("branch") and not launch.get("resumed_by"):
        tip = git("rev-parse", "--verify", "--quiet", ("refs/heads/", Written(launch["branch"])), ok=(0, 1))
        parents += [tip] if tip and git("rev-list", "-n1", tip, f"^{head}", "--") else []
    return held, [_commit(git, lane, parents), *parents]


def _put(git: Git, entries: list[tuple[str, str, str]]) -> None:
    """Set each path of the scratch index to a mode and object, or drop it for mode 0."""
    lines = "".join(f"{mode} {oid}\t{path}\0" for path, mode, oid in entries)
    git("update-index", "-z", "--index-info", stdin=lines)


def _leave(git: Git, held: dict, out: dict[str, str], left: Left) -> None:
    """Take each path of `out` from `held` to `left`, with its reason, back to what HEAD has of it."""
    left += [(Written(path), f" ({why})") for path, why in out.items()]
    _put(git, [(path, *held.pop(path)[:2]) for path in out])


def _secret(content: bytes) -> str | None:
    return f"with a secret-shaped string, {what}" if (what := scrub.found(content)) else None


def _commit(git: Git, lane: str, parents: list[str]) -> str:
    """The commit of the scratch index, dated as HEAD is, so the same work makes the same commit."""
    who = f"steward <steward@localhost> {git('log', '-1', '--format=%ct', parents[0], '--')} +0000"
    lines = [f"tree {git('write-tree', '--missing-ok')}", *(f"parent {each}" for each in parents)]
    lines += [f"author {who}", f"committer {who}", "", f"What lane {lane} has not pushed", ""]
    return git("hash-object", "-t", "commit", "-w", "--stdin", stdin="\n".join(lines))


def _saved(
    git: Git, root: Path, launch: dict, lane: str, taken: Taken | None, left: Left, now: float, saves: bool
) -> str | None:
    """Bring the lane's ref on GitHub up to `taken`, or delete it once GitHub holds the work or may no longer
    have it; why steward saves nothing of this repository, or None. A ref steward did not put there stays."""
    source, slug, ref = root / "src" / launch["repo"], launch["slug"], REF + lane
    kept, why = launch.get("kept") or [], None
    if saves and github.gh("api", f"repos/{slug}", "--jq", ".visibility").strip() != "private":
        why = f"steward saves work to private repositories alone, and GitHub does not call {slug} one"
    if not kept and (why or not taken):
        return why
    made = "" if why or not saves or (launch.get("retired") and not launch.get("lost")) else None
    if made is None and not taken:
        left.append((f"what its worktree held when it was lost ({ref} on GitHub keeps the last save)",))
        return None
    url = gitfetch.origin_url(source, slug)
    listed = owngit.source_git(source, "ls-remote", url, remote=url).split("\n")
    tips = {name: sha for sha, _, name in (line.partition("\t") for line in listed) if name}
    tip = tips.get(ref, "")
    if made is None and (made := _made(git, root, launch, lane, taken, tips, url, left)) is None:
        return None
    if made and tip not in ("", made, *kept):
        raise Refusal(f"{ref} on GitHub is not what steward put there, so steward leaves it as it is")
    if made != tip and (made or tip in kept):
        _LOOKED[""] = now
        if made:  # recorded first, so a push cut off after GitHub took it is still known as steward's
            lanerecord.update_record(root, lane, kept=[*filter(None, [tip]), made], saved=None)
        run = git if made else functools.partial(owngit.source_git, source)
        run(*PUSH, f"--force-with-lease={ref}:{tip}", url, f"{made}:{ref}", remote=url)
    if made or kept:
        lanerecord.update_record(root, lane, **({"saved": taken[1]} if made else {"kept": [], "saved": None}))
    return why


def _made(
    git: Git, root: Path, launch: dict, lane: str, taken: Taken, tips: dict[str, str], url: str, left: Left
) -> str | None:
    """The commit that holds the lane's work; "" when GitHub, whose refs are `tips`, holds all of it, or None
    when only `left` has what it lacks. A file that holds a secret goes to `left`; a commit of the lane's that
    holds one, or a file too large, refuses, as it cannot be sent without it."""
    source, held, (made, *parents) = root / "src" / launch["repo"], *taken
    # The branches the lane works on, once they moved on: else all of their history would count as its own.
    # Into no ref, so the lane sees none move
    default = laneaction.repo(config.load(root), launch["repo"]).default_branch
    names = (default, launch.get("branch"), lanes.read(root, lane).started.get("base"))
    heads = {sha for name in names if (sha := tips.get(f"refs/heads/{name}"))}
    here = owngit.source_git(source, "cat-file", "--batch-check", check=False, stdin="\n".join(heads))
    if lacks := [sha for sha in heads if f"{sha} commit" not in here]:
        owngit.source_git(source, *gitfetch.FETCH, url, *lacks, remote=url, registrations=True)
    own = [f"^{sha}" for name, sha in tips.items() if not name.startswith(REF)]
    revisions = "\n".join([*parents, *owngit.unpushed(launch)[1:], *own])
    ahead = git("rev-list", "--ignore-missing", "--stdin", "-n1", stdin=revisions)
    known = taken[1] == launch.get("saved") and tips.get(REF + lane) in launch["kept"]
    if known and (held or ahead):  # as at the last look, which scanned it
        return tips[REF + lane]
    # What a push leaves out, by the refs it is told of: not a PR's, which GitHub may keep from it
    sent = [f"^{sha}" for name, sha in tips.items() if name.startswith(("refs/heads/", "refs/tags/"))]
    while held or ahead:
        bad = _bad(git, made, parents, sent, left)
        ours = {path: bad[new][0] for path, (_, _, new) in held.items() if new in bad}
        if theirs := bad.keys() - {held[path][2] for path in ours}:
            what, path = bad[min(theirs)]
            refusal = Marked((f"a commit it would push holds something {what}, so none of it can be",))
            raise Refusal(*refusal.marked("It is", Written(path or min(theirs))))
        if not ours:
            return made
        _leave(git, held, ours, left)
        made = _commit(git, lane, parents)
    return None if left else ""


def _bad(git: Git, made: str, parents: list[str], sent: list[str], left: Left) -> dict[str, tuple[str, str]]:
    """What of `made` may not leave this machine, with what it holds and its path: each object GitHub lacks
    that holds a secret steward recognises, a commit's message too, or is a file too large, and each such name
    its `parents` add. The rest is never read again; a file in Git LFS among it goes to `left`."""
    listed = git("rev-list", "--objects", "--ignore-missing", "--stdin", stdin="\n".join([made, *sent]))
    paths = {line.split(" ")[0]: line.partition(" ")[2] for line in listed.split("\n")}
    paths = {oid: path for oid, path in paths.items() if oid not in _CLEAN}
    names = ("log", "-c", "--no-renames", "--diff-filter=A", "--name-only", "--format=", "-z")
    added = git(*names, "--ignore-missing", "--stdin", stdin="\n".join([*parents, *sent])).split("\0")
    bad = {name: (what, name) for name in added if (what := _secret(os.fsencode(name)))}
    read, total, about = [], 0, "--batch-check=%(objectname) %(objecttype) %(objectsize)"
    # The oldest first, so the files of the tree are what a look has no room for
    for line in reversed(git("cat-file", about, stdin="\n".join(paths)).splitlines()):
        oid, kind, size = line.split(" ")
        total += int(size) if kind == "blob" and int(size) <= MOST else 0
        if int(size) > MOST or (kind == "blob" and total > LOOK):
            bad[oid] = (OVER if int(size) > MOST else PAST, paths[oid])
        elif kind != "tree":
            read.append(oid)
    said, at = git("cat-file", "--batch", stdin="\n".join(read)).encode(errors="surrogateescape"), 0
    for oid in read:
        start = said.index(b"\n", at) + 1
        end = start + int(said[at:start].split()[2])
        if what := _secret(said[start:end]):
            bad[oid] = (what, paths[oid])
        elif said.startswith(b"version https://git-lfs.github.com/spec/", start):
            left.append((Written(paths[oid]), " (its content, which is in Git LFS)"))
        else:
            _CLEAN.add(oid)
        at = end + 1  # past the newline after it
    return bad


def _inside(source: Path, lane: str, launch: dict) -> Iterator[tuple[str, ...]]:
    """The submodules checked out in the lane's tree that hold work, of which the ref has a commit's id."""
    try:
        for sub in submodules.checked_out(source, lane, launch, launch["slug"]):
            with changes.scratch_common(source, Path(sub.launch["gitdir"])) as common:
                unsent = ("rev-list", "-n1", "HEAD", "--not", "--remotes", "--")
                ahead = owngit.lane_git(source, sub.launch, *unsent, common=common)
            if ahead or changes.changed(source, launch, None, sub=sub):
                yield Written(sub.path), " (work inside a submodule)"
    except Refused:
        yield ("its submodules (steward cannot check them)",)


def _name(root: Path, environ: dict[str, str], lane: str, left: Left) -> None:
    """UNPUSHED for what a save left out, each with its reason once, by its digest, NAMED at a look."""
    rows = [row for row in lanes.history(root, lane) if row["kind"] == "lane.unpushed"]
    said = {key for row in rows for key in lanes.event_data(row).get("left") or []}
    named = {hashlib.sha256((text := log.recordable(*each)).encode()).hexdigest()[:16]: text for each in left}
    if new := [key for key in named if key not in said][:NAMED]:
        text = log.fitted("not saved with the rest: ", Written(", ".join(named[key] for key in new)))
        lanes.append(root, lane, "lane.unpushed", {"text": text, "left": new}, environ, by="monitor:lanes")
