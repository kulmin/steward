"""What a lane has that GitHub does not, saved there by the lane itself as it reports (`lanerun._report`), to
one ref per lane, `refs/keep/<lane>` (#827): what its own `git add -A` takes, by its own config, filters and
ignore rules, on a copy of its index; new objects go to a scratch store. DESIGN says how to take it back."""

from __future__ import annotations

import datetime
import functools
import os
import shutil
import sys
import tempfile
from collections.abc import Callable, Iterator
from pathlib import Path

from steward import clock, config, gitfetch, github, gitrun, lanerecord, lanes, locks, log, owngit, scrub
from steward.refusals import Refusal, Written, parts

REF = "refs/keep/"
EVERY = 10 * 60  # seconds from one save, or try, to the next heartbeat's
WAIT = 30  # seconds each git of a save may take, so an agent's tool does not cut its heartbeat off
MOST, ALL = 5 * 2**20, 20 * 2**20  # bytes one uncommitted file, and all of them or all commits, may have
SHOWN = 20  # files a save names; the next names what is left once these are dealt with
PUSH = ("push", "--quiet", "--force", "--no-signed", "--no-follow-tags", "--recurse-submodules=no")
Left = list[tuple[str, ...]]  # what a save left out, each as its path and why


def last(rows: list, key: str) -> str:
    """`key` of the lane's last `lane.saved` with one: `saved`, a HEAD, `text`, what was not, or its `ts`."""
    data = ({**lanes.event_data(row), "ts": row["ts"]} for row in rows[::-1] if row["kind"] == "lane.saved")
    return next((each[key] for each in data if each.get(key) is not None), "")


def save(root: Path, environ: dict[str, str], lane: str, kind: str) -> None:
    """Save the lane's work, at a `lane done` always, else once its last try is EVERY seconds old; log what
    came of it, and tell the lane what was not saved. No error here fails the report, on record by then."""
    text = ""
    try:
        if not config.load(root).save_work:
            return
        launch = lanerecord.owned(root, lane)
        with locks.flocked(os.open(launch["gitdir"], os.O_RDONLY), timeout=WAIT):  # one save at a time
            rows, now = lanes.history(root, lane), clock.now(environ)
            tried = datetime.datetime.fromisoformat(last(rows, "ts") or "1970-01-01T00:00:00Z")
            if kind != "lane.done" and abs((now - tried).total_seconds()) < EVERY:
                return
            try:
                with tempfile.TemporaryDirectory(prefix="steward-keep.") as scratch:
                    head, left = _saved(root, launch, lane, Path(scratch), last(rows, "saved"))
            except Exception as error:
                head, left = None, [parts(error)]
            text = "; ".join(log.recordable(*each) for each in left[:SHOWN])
            text += f"; and {len(left) - SHOWN} more" if left[SHOWN:] else ""
            if head or text:
                data = {"saved": head, "text": text and log.fitted("not saved on GitHub: ", Written(text))}
                lanes.append(root, lane, "lane.saved", data, environ, by=lanes.actor(lane))
    except Exception as error:
        text = text or log.recordable(*parts(error))
    if text:
        print(log.inert(f"steward lane: not saved on GitHub: {text}"), file=sys.stderr)


def _saved(root: Path, launch: dict, lane: str, scratch: Path, before: str) -> tuple[str | None, Left]:
    """The HEAD the lane's work was saved on, None when GitHub lacks nothing, and each path that was not;
    `before` is the HEAD of its last save, whose commits that one read."""
    gitdir, tree, slug = Path(launch["gitdir"]), Path(launch["worktree"]), launch["slug"]
    shutil.copy2(gitdir / "index", scratch / "index")  # dated as it is, so git reads only what changed
    (scratch / "objects").mkdir()
    env = {
        "GIT_INDEX_FILE": str(scratch / "index"),
        "GIT_OBJECT_DIRECTORY": str(scratch / "objects"),
        "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(gitdir.parent.parent / "objects"),
    }
    how = {"cwd": tree, "env": env, "errors": "surrogateescape", "wait": WAIT}
    own = ("core.splitIndex=false", "user.name=steward", "user.email=steward@localhost")
    git = functools.partial(gitrun.git, *(word for each in own for word in ("-c", each)), **how)
    head = git("rev-parse", "HEAD")
    # In a rebase the branch still holds commits HEAD lacks
    tip = git("rev-parse", "--verify", "--quiet", f"refs/heads/{launch.get('branch')}", ok=(0, 1)) or head
    known = ["--not", "--remotes", *filter(None, [before]), "--"]
    ahead = _ahead(git, ["--ignore-missing", *owngit.unpushed(launch), tip, *known])
    left = _add(git, tree, head)
    taken = git("write-tree", "--missing-ok")
    if not (before or ahead or taken != git("rev-parse", f"{head}^{{tree}}")):
        return None, left
    if github.gh("api", f"repos/{slug}", "--jq", ".visibility").strip() != "private":
        raise Refusal(f"steward saves to private repositories alone, and GitHub does not call {slug} one")
    onto = [word for parent in dict.fromkeys((head, tip)) for word in ("-p", parent)]
    made = git("commit-tree", taken, *onto, "-m", f"What lane {lane} has not pushed")
    # ssh does not start in Codex's sandbox, where the files of its config have no owner it trusts
    sandboxed = launch.get("agent") == "codex" and launch.get("backend") == "plain"
    url = gitfetch.https_url(slug) if sandboxed else gitfetch.origin_url(root / "src" / launch["repo"], slug)
    git(*PUSH, url, f"{made}:{REF}{lane}", remote=url)
    return head, left


def _ahead(git: Callable[..., str], revisions: list[str]) -> bool:
    """Whether the lane has commits among `revisions`, none of which holds a secret: one that does refuses."""
    listed = git("rev-list", "--objects", *revisions).split("\n")
    paths = {oid: path for oid, _, path in (line.partition(" ") for line in listed) if oid}
    about = git("cat-file", "--batch-check=%(objecttype) %(objectsize) %(objectname)", stdin="\n".join(paths))
    sizes = {oid: int(size) for kind, size, oid in map(str.split, about.splitlines()) if kind != "tree"}
    if sum(sizes.values()) > ALL:
        raise Refusal("the commits not saved yet hold more than 20 MB: push them, then `git fetch`")
    for oid, content in _contents(git, {oid: oid for oid in sizes}):
        finds = ("log", "--reverse", "--format=%h", f"--find-object={oid}")
        if (what := scrub.found(content)) and not git(*finds, "--remotes", "--"):
            commit = git(*finds, "-m", *revisions).split("\n")[0] or oid[:10]
            why = f"all of it, as commit {commit} holds a secret-shaped string, {what}: amend it. It is in "
            raise Refusal(why, Written(paths[oid] or "its message"))
    return bool(paths)


def _add(git: Callable[..., str], tree: Path, head: str) -> Left:
    """Bring the scratch index up to the lane's tree, and return each path it lacks, with why."""
    shows = git("config", "--type=bool-or-str", "--default=all", "--get", "status.showUntrackedFiles")
    which, how = ("no", "-u") if shows == "false" else ("all", "-A")
    status = ("status", "--porcelain", "--no-renames", "--ignore-submodules=none", "-z", f"-u{which}")
    paths = [entry[3:].rstrip("/") for entry in git(*status).split("\0")[:-1]]
    # Measured before `add` copies any of it
    sizes = {path: os.lstat(tree / path).st_size for path in paths if os.path.lexists(tree / path)}
    out = {path: "over 5 MB: commit, ignore or remove it" for path in sizes if sizes[path] > MOST}
    if sum(sizes.values()) - sum(sizes[path] for path in out) > ALL:
        raise Refusal("the uncommitted files hold more than 20 MB: commit, ignore or remove some")
    # The filters the lane's attributes name, and, past an `attr.tree`, those its tree's and its index's do
    named = set()
    for view in ("check-attr", "-c attr.tree= check-attr", "-c attr.tree= check-attr --cached"):
        said = git(*view.split(), "-z", "--stdin", "filter", stdin="\0".join(paths)).split("\0")
        pairs = {*zip(said[:-1:3], said[2::3], strict=True)}
        named |= {(path, name) for path, name in pairs if name not in ("unspecified", "unset")}
    but = (f":(exclude,literal){path}" for path in out)
    git("add", how, "--ignore-errors", "--", ".", *but, check=False)  # `status` below shows what it left
    raw = git("diff-index", "--cached", "--raw", "--no-renames", "-r", "-z", head, "--").split("\0")
    new = {path: info[1:].split(" ") for info, path in zip(raw[:-1:2], raw[1::2], strict=True)}
    now = {entry[3:].rstrip("/"): entry[:2] for entry in git(*status).split("\0")[:-1]}
    why = {path: "`git add` does not take it as it is" for path in paths if now.get(path, "--")[0] in " ?"}
    # What git stores of each without its filter: the same is plain text, whatever kept the filter out
    plain = [path for path in dict(named) if path in new and new[path][1][:2] == "10"]
    quoted = ('"' + "".join(f"\\{byte:03o}" for byte in os.fsencode(path)) + '"' for path in plain)
    off = {f"filter.{name}.{key}" for _, name in named for key in ("clean=", "process=", "required=false")}
    bare = [word for each in off for word in ("-c", each)]
    oids = git(*bare, "hash-object", "--stdin-paths", stdin="\n".join(quoted), check=False).split("\n")
    for path, oid in zip(plain, oids + [""] * len(plain), strict=False):
        if oid in ("", new[path][3]) or now.get(path, "--")[1] not in " -":  # or gone or written since
            out[path] = "a git filter is named for it and did not change it, so it would go as plain text"
    out |= dict.fromkeys(new.keys() - {*paths}, "written during this save: the next has it")  # not measured
    files = {path: new[path][3] for path in new.keys() - out.keys() if new[path][1][:2] in ("10", "12")}
    for path, content in _contents(git, files):
        name = os.fsencode(path) if new[path][0] == "000000" else b""  # one HEAD has goes with its commits
        if what := scrub.found(content) or scrub.found(name):
            out[path] = f"it, or its name, holds a secret-shaped string, {what}"
        elif content.startswith(b"version https://git-lfs.github.com/spec/"):
            why[path] = "in Git LFS: its content is not"
    why |= {path: "a repository of its own" for path in new if new[path][1] == "160000"} | out
    back = (f"{new[path][0]} {new[path][2]}\t{path}\0" for path in out if path in new)
    git("update-index", "-z", "--index-info", stdin="".join(back))
    return [(Written(path), f" ({reason})") for path, reason in why.items()]


def _contents(git: Callable[..., str], oids: dict[str, str]) -> Iterator[tuple[str, bytes]]:
    """Each key of `oids` with what the object it names holds."""
    said, at = git("cat-file", "--batch", stdin="\n".join(oids.values())).encode(errors="surrogateescape"), 0
    for key in oids:
        start = said.index(b"\n", at) + 1
        end = start + int(said[at:start].split()[2])
        yield key, said[start:end]
        at = end + 1  # past the newline after it


def drop(root: Path, launch: dict, lane: str) -> None:
    """Delete the ref of a lane whose tree a retire found to hold nothing GitHub lacks, and removed."""
    if last(lanes.history(root, lane), "saved"):
        source = root / "src" / launch["repo"]
        url = gitfetch.origin_url(source, launch["slug"])
        owngit.source_git(source, "push", "--quiet", url, f":{REF}{lane}", remote=url)
