"""What a lane has that GitHub does not, saved there as one ref per lane, `refs/keep/<lane>` (#827): a commit
on the lane's HEAD that holds its tree's uncommitted and untracked files, pushed by `steward watch lanes`
(`tick`) to private repositories alone. Two commands take it back, in a clone of the repository:

    git fetch origin refs/keep/<lane> && git switch -C <branch> FETCH_HEAD
    git reset HEAD^

Everything is made in a scratch directory (`changes.scratch_common`), so the lane's index, refs, stash list,
config and the repository's objects stay as they are."""

from __future__ import annotations

import functools
import hashlib
import os
import stat
from collections.abc import Callable, Iterable, Iterator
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
NAMED = 10  # files one UNPUSHED names, so its text holds each whole
READ = 32 * 2**20  # bytes of objects one git prints for the scan
PUSH = ("push", "--quiet", "--no-signed", "--no-follow-tags", "--recurse-submodules=no")
# Files as their bytes are, by no filter of the owner's: an LFS file whole, where its pointer alone would name
# content no push here sends
RAW = "* -text -ident -filter -working-tree-encoding\n"
# Why each lane's work is not saved, and since when that holds uncommitted work back that would be (None: it
# would not be, or there is none)
UNSAVED: dict[str, tuple[str, float | None]] = renewal.KEPT.setdefault("unsaved", {})
# When each lane was last looked at, and under "" when steward last wrote to GitHub here
_LOOKED: dict[str, float] = renewal.KEPT.setdefault("looked", {})


def tick(root: Path, environ: dict[str, str], now: float) -> None:
    """Look at one lane, the one whose last look is longest ago, once that is EVERY seconds: so a GitHub that
    does not answer holds a tick up for one lane's calls alone. Each lane this host launched and has not
    retired, by its launch record, which no other machine or project has; and a retired one's ref, to go."""
    if abs(now - _LOOKED.get("", 0)) < PACE:
        return
    due = {
        lane: launch
        for lane, launch in lanerecord.records(root).items()
        if (launch.get("kept") or not launch.get("retired"))
        and (launch.get("launched", True) and launch.get("gitdir") and launch.get("slug"))
        and abs(now - _LOOKED.get(lane, 0)) >= EVERY
    }
    if not due:
        return
    lane = min(due, key=lambda each: _LOOKED.get(each, 0))
    _LOOKED[lane] = now
    launch, dirty, why = due[lane], True, None
    source = root / "src" / launch["repo"]
    there = not launch.get("retired") and Path(launch["worktree"]).is_dir()
    left: list[tuple[str, ...]] = []
    try:
        with changes.scratch_common(source, owngit.own_common(source)) as common:
            git = functools.partial(
                owngit.lane_git,
                source,
                launch,
                common=common,
                index=str(common.parent / "index"),
                errors="surrogateescape",
            )
            taken = _taken(git, launch, common, left) if there else None
            dirty = bool(taken and (taken[1] or left))
            why = _saved(root, lane, launch, git, taken, left, now)
        if why:
            dirty = False
        elif left := [*left, *(_inside(source, lane, launch) if there else ())]:
            _name(root, environ, lane, left)
    except Exception as error:  # any is this lane's alone, and the next look tries again
        why = log.fitted(*refusals.parts(error))
    if why:
        UNSAVED[lane] = (why, (UNSAVED.get(lane, ("", None))[1] or now) if dirty else None)
    else:
        UNSAVED.pop(lane, None)


def _taken(
    git: Callable[..., str], launch: dict, common: Path, left: list[tuple[str, ...]]
) -> tuple[str, dict[str, tuple[str, str, str]]]:
    """The lane's HEAD, and what its tree holds beside it, in the scratch index: each path's mode and object
    at HEAD, and its object now. Files too large or unreadable, and repositories of their own, go to `left`.
    The index is a copy of the lane's, for its stat data, so an unchanged file is not read again. It is dated
    no later than the lane's, as git reads a file again only if it changed since its index was written."""
    worktree, own, index = Path(launch["worktree"]), Path(launch["gitdir"], "index"), common.parent / "index"
    head = git("rev-parse", "HEAD")
    written = os.stat(own).st_mtime_ns
    index.write_bytes(safefiles.contents(own))
    os.utime(index, ns=(written, written))
    # Untracked files too, but for Claude's lock, which is none of the lane's work
    listing = ("ls-files", "-z", "-m", "-o", "--exclude-standard", f"--exclude=/{changes.CLAUDE_LOCK}")
    try:
        listed = git(*listing, quiet=True)
    except gitrun.Warned as warned:
        left.append(("what git cannot read: ", warned.args[-1]))
        listed = git(*listing)
    found, gone = [], []
    for path in dict.fromkeys(filter(None, listed.split("\0"))):
        try:
            entry = os.lstat(worktree / path)
        except OSError:  # deleted, which git records
            found.append(path)
            continue
        if path.endswith("/"):
            left.append((Written(path), " (a git repository of its own)"))
        elif stat.S_ISDIR(entry.st_mode):  # a submodule (`_inside`), or a directory in a file's place
            if not os.path.lexists(worktree / path / ".git"):
                gone.append(path)
        elif stat.S_ISLNK(entry.st_mode) or (
            stat.S_ISREG(entry.st_mode) and entry.st_size <= MOST and os.access(worktree / path, os.R_OK)
        ):
            found.append(path)
        else:
            why = "over 5 MB" if entry.st_size > MOST else "steward cannot read it"
            left.append((Written(path), f" ({why})"))
    (common / "info" / "attributes").write_text(RAW)
    _put(git, ((path, "0", head) for path in gone))
    git("update-index", "--add", "--remove", "--replace", "-z", "--stdin", stdin="\0".join(found))
    fields = git("diff-index", "--cached", "--raw", "--no-renames", "-r", "-z", head, "--").split("\0")
    entries = (entry.removeprefix(":").split(" ") for entry in fields[:-1:2])
    return head, {
        path: (mode, old, new) for (mode, _, old, new, _), path in zip(entries, fields[1::2], strict=True)
    }


def _put(git: Callable[..., str], entries: Iterable[tuple[str, str, str]]) -> None:
    """Set each path of the scratch index to a mode and object, or drop it for mode 0."""
    lines = "".join(f"{mode} {oid}\t{path}\0" for path, mode, oid in entries)
    git("update-index", "-z", "--index-info", stdin=lines)


def _saved(
    root: Path,
    lane: str,
    launch: dict,
    git: Callable[..., str],
    taken: tuple[str, dict[str, tuple[str, str, str]]] | None,
    left: list[tuple[str, ...]],
    now: float,
) -> str | None:
    """Bring the lane's ref on GitHub up to `taken`, or delete it once GitHub holds the lane's work or may no
    longer have it; why steward saves nothing of this repository, or None. A ref that is not at a commit
    steward recorded pushing there (`kept`) is left as it is."""
    source, slug, ref = root / "src" / launch["repo"], launch["slug"], REF + lane
    project, kept, why = config.load(root), launch.get("kept") or [], None
    if not project.save_work:
        why = "`[lanes] save_work` in project.toml switches saving work off"
    elif github.gh("api", f"repos/{slug}", "--jq", ".visibility").strip() != "private":
        why = f"steward saves work to private repositories alone, and GitHub does not call {slug} one"
    if why and not kept:
        return why
    url = gitfetch.origin_url(source, slug)
    listed = owngit.source_git(source, "ls-remote", url, remote=url).split("\n")
    tips = {name: sha for sha, _, name in (line.partition("\t") for line in listed) if name}
    tip, made = tips.get(ref, ""), ""
    if not why and not launch.get("retired"):
        if taken is None:  # its tree is gone, which is what the ref is for
            return None
        base = ("refs/heads/", Written(laneaction.repo(project, launch["repo"]).default_branch))
        if (main := tips.get("".join(base))) and not owngit.source_git(
            source, "cat-file", "-t", main, check=False
        ):  # else all history to it would count as the lane's; into no ref, so the lane sees none move
            gitfetch.fetch(source, url, base)
        made = _made(git, lane, launch, taken, tips, left)
    if made and made == tip:
        return None
    if made and tip and tip not in kept:
        raise Refusal(f"{ref} on GitHub is not what steward put there, so steward leaves it as it is")
    to = (f"--force-with-lease={ref}:{tip}", url, f"{made}:{ref}")
    if made or tip in kept:
        _LOOKED[""] = now
    if made:  # recorded first, so a push cut off after GitHub took it is still known as steward's
        lanerecord.update_record(root, lane, kept=[*filter(None, [tip]), made])
        git(*PUSH, *to, remote=url)
    elif kept:
        if tip in kept:
            owngit.source_git(source, *PUSH, *to, remote=url)
        lanerecord.update_record(root, lane, kept=[])
    return why


def _made(
    git: Callable[..., str],
    lane: str,
    launch: dict,
    taken: tuple[str, dict[str, tuple[str, str, str]]],
    tips: dict[str, str],
    left: list[tuple[str, ...]],
) -> str:
    """The commit that holds the lane's work, or "" when GitHub, whose refs are `tips`, holds all of it. The
    same work makes the same commit, dated as its HEAD is. A file that holds a secret goes to `left`; a commit
    of the lane's that holds one, or a file too large, refuses, as it cannot be sent without it."""
    head, held = taken[0], dict(taken[1])
    parents, own = [head], [f"^{sha}" for name, sha in tips.items() if not name.startswith(REF)]
    unsent = ("rev-list", "--ignore-missing", "--stdin")
    # The branch's tip too while HEAD lacks it, as in a rebase, or a save then would drop its commits
    if launch.get("branch") and not launch.get("resumed_by"):
        name = ("refs/heads/", Written(launch["branch"]))
        branch = git("rev-parse", "--verify", "--quiet", name, ok=(0, 1))
        if branch and git(*unsent, "-n1", stdin="\n".join([branch, f"^{head}", *own])):
            parents.append(branch)
    revisions = [head, *owngit.unpushed(launch)[1:], *parents[1:], *own]
    ahead = git(*unsent, "-n1", stdin="\n".join(revisions))
    # What a push leaves out, by the refs it is told of: not a PR's, which GitHub may keep from it
    sent = [f"^{sha}" for name, sha in tips.items() if name.startswith(("refs/heads/", "refs/tags/"))]
    date = git("log", "-1", "--format=%ct", head, "--")
    who = f"steward <steward@localhost> {date} +0000"
    clean: set[str] = set()
    while held or ahead:
        lines = [f"tree {git('write-tree', '--missing-ok')}", *(f"parent {each}" for each in parents)]
        lines += [f"author {who}", f"committer {who}", "", f"What lane {lane} has not pushed", ""]
        made = git("hash-object", "-t", "commit", "-w", "--stdin", stdin="\n".join(lines))
        bad = _bad(git, "\n".join([made, *sent]), clean)
        ours = {path: entry for path, entry in held.items() if entry[2] in bad}
        if theirs := bad.keys() - {new for _, _, new in ours.values()}:
            what, path = bad[min(theirs)]
            refusal = Marked((f"a commit it would push holds something {what}, so none of it can be",))
            raise Refusal(*refusal.marked("It is", Written(path or min(theirs))))
        if not ours:
            return made
        left += [(Written(path), f" ({bad[new][0]})") for path, (_, _, new) in ours.items()]
        _put(git, ((path, mode, old) for path, (mode, old, _) in ours.items()))
        held = {path: entry for path, entry in held.items() if path not in ours}
    return ""


def _bad(git: Callable[..., str], revisions: str, clean: set[str]) -> dict[str, tuple[str, str]]:
    """Each object of `revisions` that may not leave this machine, with what it holds and its path: one that
    holds a secret steward recognises (`scrub.found`), a commit's message and a tree's names too, or a file
    over MOST. The others go to `clean`, never read again."""
    listed = git("rev-list", "--objects", "--ignore-missing", "--stdin", stdin=revisions).split("\n")
    paths = {oid: path for oid, _, path in (line.partition(" ") for line in listed) if oid not in clean}
    if not paths:
        return {}
    sizes = git("cat-file", "--batch-check=%(objectname) %(objectsize)", stdin="\n".join(paths))
    bad, batch, held = {}, [], 0
    for oid, size in (line.split(" ") for line in [*sizes.split("\n"), " 0"]):
        if int(size) > MOST:
            bad[oid] = ("over 5 MB", paths[oid])
            continue
        if batch and (not oid or held + int(size) > READ):
            for each, content in _contents(git, batch):
                if what := scrub.found(content):
                    bad[each] = (f"with a secret-shaped string, {what}", paths[each])
            batch, held = [], 0
        batch.append(oid)
        held += int(size)
    clean |= paths.keys() - bad.keys()
    return bad


def _contents(git: Callable[..., str], oids: list[str]) -> Iterator[tuple[str, bytes]]:
    """Each object's bytes, as git holds them."""
    said, at = git("cat-file", "--batch", stdin="\n".join(oids)).encode(errors="surrogateescape"), 0
    for oid in oids:
        start = said.index(b"\n", at) + 1
        at = start + int(said[at:start].split()[2])
        yield oid, said[start:at]
        at += 1  # the newline after it


def _inside(source: Path, lane: str, launch: dict) -> Iterator[tuple[str, ...]]:
    """The submodules checked out in the lane's tree that hold work, which the ref has no more of than a
    commit's id."""
    if "160000 " not in owngit.lane_git(source, launch, "ls-files", "--stage"):
        return
    try:
        for sub in submodules.checked_out(source, lane, launch, launch["slug"]):
            with changes.scratch_common(source, Path(sub.launch["gitdir"])) as common:
                unsent = ("rev-list", "-n1", "HEAD", "--not", "--remotes", "--")
                ahead = owngit.lane_git(source, sub.launch, *unsent, common=common)
            if ahead or changes.changed(source, launch, None, sub=sub):
                yield Written(sub.path), " (work inside a submodule)"
    except Refused:
        yield ("its submodules (steward cannot check them)",)


def _name(root: Path, environ: dict[str, str], lane: str, left: list[tuple[str, ...]]) -> None:
    """UNPUSHED for what of the lane's work a save left out, each file with its reason once, by its digest,
    and at most NAMED at a look."""
    rows = [row for row in lanes.history(root, lane) if row["kind"] == "lane.unpushed"]
    said = {key for row in rows for key in lanes.event_data(row).get("left") or []}
    named = {hashlib.sha256((text := log.recordable(*each)).encode()).hexdigest()[:16]: text for each in left}
    if new := [key for key in named if key not in said][:NAMED]:
        text = log.fitted("not saved with the rest: ", Written(", ".join(named[key] for key in new)))
        lanes.append(root, lane, "lane.unpushed", {"text": text, "left": new}, environ, by="monitor:lanes")
