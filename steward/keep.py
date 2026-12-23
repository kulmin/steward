"""What a lane has that GitHub lacks, saved by the lane as it reports (`lanerun._report`) to refs/keep/<lane>
(#827), by its own git, on a scratch store and a copy of its index, as old, so git reads only what changed;
and what a resume takes from there once the lane's worktree is gone (`taken`)."""

from __future__ import annotations

import datetime
import os
import re
import shutil
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from io import BytesIO
from pathlib import Path

from steward import (
    clock,
    config,
    dispatch,
    gitfetch,
    github,
    gitrun,
    lanerecord,
    lanes,
    locks,
    log,
    owngit,
    scrub,
)
from steward.refusals import Refusal, Refused, Written, parts

EVERY = 10 * 60  # seconds from one save, or try, to the next heartbeat's
LONGEST, WAIT = 90, 20  # seconds a save may take, and a heartbeat waits for one: an agent's tool gives 120
MOST, ALL = 5 * 2**20, 20 * 2**20  # bytes one uncommitted file, and all of them or all commits, may have
PUSH = ("push", "--quiet", "--force", "--no-signed", "--no-follow-tags", "--recurse-submodules=no")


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
        launch, wait = lanerecord.owned(root, lane), LONGEST if kind == "lane.done" else WAIT
        with locks.flocked(os.open(launch["gitdir"], os.O_RDONLY), timeout=wait) as held:
            rows, now = lanes.history(root, lane), clock.now(environ)
            tried = datetime.datetime.fromisoformat(last(rows, "ts") or "1970-01-01T00:00:00Z")
            if kind != "lane.done" and abs((now - tried).total_seconds()) < EVERY:
                return
            try:
                if not held:
                    raise Refusal("what changed since another save began, which still runs")
                with tempfile.TemporaryDirectory(prefix="steward-keep.") as scratch:
                    head, left = _saved(root, launch, lane, Path(scratch), last(rows, "saved"))
            except Exception as error:
                head, left = None, [parts(error)]
            text = "; ".join(log.recordable(*each) for each in left)
            data = {"saved": head, "text": text and log.fitted("not saved on GitHub: ", Written(text))}
            if head or text:
                lanes.append(root, lane, "lane.saved", data, environ, by=lanes.actor(lane))
    except Exception as error:
        text = text or log.recordable(*parts(error))
    if text:
        print(log.inert(f"steward lane: not saved on GitHub: {text}"), file=sys.stderr)


def taken(root: Path, source: Path, url: str, took: list[str], branch: str, own: bool) -> dispatch.Adopted:
    """What a resume takes over of `took[0]`, whose worktree is gone: the last save of the first of `took`
    that has one, as a lane that died before its first save left only what it took. `own`: whether `branch`
    was that lane's on this host, so the commits there that the save lacks were made since: taken too."""
    listed = owngit.source_git(source, "ls-remote", url, "refs/keep/*", remote=url).split("\n")
    there = {line.partition("\trefs/keep/")[2] for line in listed}
    lane = next((each for each in took if each in there), None)
    if lane is None:
        raise Refused(f"lane {took[0]} has no worktree here and no saved work on GitHub to take over")
    saved = gitfetch.fetch(source, url, (f"refs/keep/{lane}",))
    head, *rest = owngit.source_git(source, "rev-parse", f"{saved}^@").split()
    tip, ref = rest[0] if rest else head, ("refs/heads/", Written(branch))
    local = own and owngit.source_git(source, "rev-parse", "--verify", "--quiet", ref, check=False)
    if local and not gitfetch.contains(source, tip, local):
        tip = local
    when = owngit.source_git(source, "show", "--no-patch", "--format=%cI", saved, "--")
    told = f"the worktree of lane {took[0]} is gone. This one holds what lane {lane} last saved on GitHub, "
    told += f"at {when}: its commits and, as uncommitted changes, none of them staged, the rest"
    if head != tip:
        told += (
            f". Its HEAD was not at its branch's tip, as in the middle of a rebase or before a later commit: "
            f"yours is detached at {head}, as it was, and the branch is at {tip}. Git no longer knows of a "
            "rebase (no `--continue`) or a conflict, which only the markers in a file show: finish it "
            "yourself, by putting the branch's commits that HEAD lacks onto HEAD, or drop HEAD's and go back "
            "to the branch"
        )
    if text := last(lanes.history(root, lane), "text"):
        told += f". Its last save said: {log.shown(log.recordable(Written(text)))}"
    return dispatch.Adopted(branch, tip, took, saved, told)


def _saved(root: Path, launch: dict, lane: str, scratch: Path, before: str) -> tuple[str | None, list]:
    """The HEAD saved, None when GitHub has all, and what was left out; `before`: the last save's HEAD."""
    gitdir, tree, ends = Path(launch["gitdir"]), Path(launch["worktree"]), time.monotonic() + LONGEST
    if any(tree.samefile(up) for up in scratch.resolve().parents):  # the next save would take a killed one's
        raise Refusal("the temporary directory lies in the lane's tree: set TMPDIR to one outside it")
    index, shared = shutil.copy2(gitdir / "index", scratch), str(gitdir.parent.parent / "objects")
    store = {"GIT_OBJECT_DIRECTORY": str(scratch), "GIT_ALTERNATE_OBJECT_DIRECTORIES": shared}
    store["GIT_GRAFT_FILE"] = str(scratch / "none")  # a graft would hide commits from the scan, not the push
    settings = {name: value for name, value in os.environ.items() if name.startswith("GIT_CONFIG_")}
    how = {"cwd": tree, "env": settings | store | {"GIT_INDEX_FILE": index}, "errors": "surrogateescape"}
    own = ("-c", "core.splitIndex=false", "-c", "user.name=steward", "-c", "user.email=steward@localhost")

    def git(*args: str, **more) -> str:
        return gitrun.git(*own, *args, wait=max(0, int(ends - time.monotonic())), **(how | more))

    head = git("rev-parse", "HEAD")  # once, so what is read is what is sent
    tip = git("rev-parse", "--verify", "--quiet", f"refs/heads/{launch.get('branch')}", ok=(0, 1)) or head
    known = [*owngit.unpushed(launch, {})[1:], "--not", "--remotes=origin", *filter(None, [before]), "--"]
    ahead = _ahead(git, ["--ignore-missing", head, tip, *known])
    left = _add(git, tree, head, tip, ahead)
    taken = git("write-tree", "--missing-ok")
    if not (before or ahead or taken != git("rev-parse", f"{head}^{{tree}}")):
        return None, left
    slug, wait = launch["slug"], max(0, int(ends - time.monotonic()))
    if github.gh("api", f"repos/{slug}", "--jq", ".visibility", wait=wait).strip() != "private":
        raise Refusal(f"steward saves to private repositories alone, and GitHub does not call {slug} one")
    onto = [word for parent in dict.fromkeys((head, tip)) for word in ("-p", parent)]  # both in a rebase
    made = git("commit-tree", taken, *onto, "-m", f"What lane {lane} has not pushed")
    sandboxed = launch.get("agent") == "codex" and launch.get("backend") == "plain"  # no ssh starts there
    source = root / "src" / launch["repo"]
    url = gitfetch.https_url(slug) if sandboxed else gitfetch.origin_url(source, slug)
    store["GIT_COMMON_DIR"] = str(owngit.own_common(source))  # the lane's config may lead `url` elsewhere
    git(*PUSH, url, f"{made}:refs/keep/{lane}", cwd=source, env=store, remote=url)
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
        if (what := scrub.found(content)) and not git(*finds, "--remotes=origin", "--"):
            commit = git(*finds, "-m", *revisions).split("\n")[0] or oid[:10]
            why = f"all of it, as commit {commit} holds a secret-shaped string, {what}: amend it. It is in "
            raise Refusal(why, Written(paths[oid] or "its message"))
    return bool(paths)


def _add(git: Callable[..., str], tree: Path, head: str, tip: str, ahead: bool) -> list[tuple[str, ...]]:
    """Bring the scratch index up to the lane's tree, and return each path it lacks, with why."""
    shows = git("config", "--type=bool-or-str", "--default=all", "--get", "status.showUntrackedFiles")
    which, how = ("no", "-u") if shows == "false" else ("all", "-A")
    status = ("status", "--porcelain", "--no-renames", "--ignore-submodules=none", "-z", f"-u{which}")
    paths = [entry[3:].rstrip("/") for entry in git(*status).split("\0")[:-1]]
    for name, text in _attributes(git, tree, head, tip).items() if paths or ahead else ():
        if re.search(r"filter=(?!lfs([ \t\r\n]|$))", text):
            raise Refusal("all, until a push, as a git filter other than Git LFS is named in ", Written(name))
    sizes = {path: os.lstat(tree / path).st_size for path in paths if os.path.lexists(tree / path)}
    out = {path: "over 5 MB: commit, ignore or remove it" for path in sizes if sizes[path] > MOST}
    if sum(sizes.values()) - sum(sizes[path] for path in out) > ALL:
        raise Refusal("the uncommitted files hold more than 20 MB: commit, ignore or remove some")
    git("add", how, "--ignore-errors", "--", ".", *(f":(exclude,literal){path}" for path in out), check=False)
    left = {entry[3:].rstrip("/") for entry in git(*status).split("\0")[:-1] if entry[0] in " ?"}
    why = {path: "`git add` does not take it as it is" for path in paths if path in left}
    listed = ("diff-index", "--cached", "--raw", "--no-renames", "--ignore-submodules=none", "-r", "-z")
    raw = git(*listed, head, "--").split("\0")
    new = {path: info[1:].split(" ") for info, path in zip(raw[:-1:2], raw[1::2], strict=True)}
    out |= dict.fromkeys(new.keys() - {*paths}, "written during this save: the next has it")  # not measured
    files = {path: new[path][3] for path in new.keys() - out.keys() if new[path][1][:2] in ("10", "12")}
    for path, content in _contents(git, files):
        if what := scrub.found(content) or (new[path][0] == "000000" and scrub.found(os.fsencode(path))):
            out[path] = f"it, or its name, holds a secret-shaped string, {what}"  # its name, when it is new
        elif content.startswith(b"version https://git-lfs.github.com/spec/"):
            why[path] = "in Git LFS: its content is not"
    why |= {path: "a repository of its own" for path in new if new[path][1] == "160000"} | out
    back = (f"{new[path][0]} {new[path][2]}\t{path}\0" for path in out if path in new)
    git("update-index", "-z", "--index-info", stdin="".join(back))
    return [(Written(path), f" ({reason})") for path, reason in why.items()]


def _attributes(git: Callable[..., str], tree: Path, *commits: str) -> dict[str, str]:
    """What each file that git may read attributes from says, or its `filter=` lines, by where it is."""
    at = [*git("config", "--get", "attr.tree", ok=(0, 1)).split(), *os.getenv("GIT_ATTR_SOURCE", "").split()]
    look, of = ("grep", "--no-color", "-haFe", "filter="), ("--", ":(icase,glob)**/.gitattributes")
    asked = ("var GIT_ATTR_GLOBAL", "var GIT_ATTR_SYSTEM", "rev-parse --git-path info/attributes")
    files = git("ls-files", "-z", "-c", "-o", *of).split("\0")[:-1] + [git(*each.split()) for each in asked]
    files = [name for name in files if os.path.isfile(tree / name) and os.access(tree / name, os.R_OK)]
    said = {name: (tree / name).read_text(errors="replace") for name in files}
    kept = {"the index": ["--cached"], "HEAD, the branch, `attr.tree` or `GIT_ATTR_SOURCE`": [*commits, *at]}
    return said | {name: git(*look, *kept[name], *of, ok=(0, 1), quiet=True) for name in kept}


def _contents(git: Callable[..., str], oids: dict[str, str]) -> Iterator[tuple[str, bytes]]:
    """Each key of `oids` with what the object it names holds."""
    said = BytesIO(
        git("cat-file", "--batch", stdin="\n".join(oids.values())).encode(errors="surrogateescape")
    )
    for key in oids:
        yield key, said.read(int(said.readline().split()[2]))
        said.readline()  # the newline after it
