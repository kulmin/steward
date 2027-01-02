"""The fake Orca's repos and worktrees (`fakeorca.py`).

`worker-start`, `worktree show` and `worktree rm` answer `selector_not_found` for a path that is no git
worktree of a repo Orca has, or one git made less than FAKE_ORCA_SCAN_DELAY seconds ago, which Orca has not
discovered yet (it rescans every 30 s).

FAKE_ORCA_RM_FAILS fails `worktree rm`, which otherwise answers once its removal is done, as orca-ide 1.4.269
on waits for Orca's removal, and a removal git refused with Orca's error, Orca keeping its record of the tree,
as orca-ide 1.4.305 does. A tree whose `.git` does not name its git directory, or is a link to it, Orca
refuses before it touches it, as 1.4.322 does (recorded: `worktree-rm-refused.json`,
`worktree-rm-linked.json`); one whose `.git` is gone it drops from git and answers removed, what is in it
left, and one whose `.git` git's removal left it moves aside to `.orca-trash-<uuid>`, deletes there and names
what it could not delete (recorded: `worktree-rm-trashed.json`); it deletes no branch. The removal runs apart
from the CLI, as Orca's own, so it goes on when its caller stops waiting; with FAKE_ORCA_RM_GATE it starts
only once the file that names exists, the state's `removing` naming the tree from when the removal runs apart
from the CLI until it is done. `worktree set` keeps the name and links it is given, which `worktree show` then
answers.

`repo list` names the FAKE_ORCA_REPOS paths and those `repo add` added, which refuses a path that is not a git
repository as Orca does; each hides its non-Orca worktrees, as a new Orca repo does, until `repo set` shows
them. Each has an id of its own and is named by its folder, as Orca names one, until `project setup-update
--setup <its id> --display-name` names it: orca-ide 1.4.245's source writes a repo-backed setup's name onto
the repo, whose id the setup's is. It answers the repo's row alone, of which steward reads nothing: no
recording, since one would rename a repo in the owner's Orca. A `path:` repo selector names the repo held by
that text, NFC-normalized, case and all, else none (`repo_not_found`), as orca-ide 1.4.245 compares them on
Linux and macOS.
"""

import json
import os
import re
import time
import unicodedata
from pathlib import Path

from fakeorcastate import awaited, emit, fixture, mark, ok, overlap, refuse, state
from fakeorcaterminals import close

LINKS = {"pr": "linkedPR", "issue": "linkedIssue"}  # `worktree set`'s flags and the fields they set


def git(*args, cwd):
    import subprocess  # only where it is used, as the suite starts the fake thousands of times; shutil too

    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def repos():
    with state() as data:
        return [*json.loads(os.environ.get("FAKE_ORCA_REPOS", "[]")), *data["repos"]]


def repo_row(path):
    with state() as data:
        shown, name = path in data["shown"], data["names"].get(path, os.path.basename(path))
        ident = path.encode().hex()  # its own, never its path
        fields = data["fields"].get(ident, {})
    return fixture("repo-add")["result"]["repo"] | {
        **fields,
        "id": ident,
        "path": path,
        "displayName": name,
        "externalWorktreeVisibility": "show" if shown else "hide",
    }


def repo_list(args):
    paths = repos()
    overlap("repo-list")
    ok({"repos": [repo_row(path) for path in paths]})


def repo_add(args):
    import subprocess

    path = args["path"]
    if subprocess.run(["git", "-C", path, "rev-parse"], capture_output=True).returncode != 0:
        refuse("runtime_error", f"Not a valid git repository: {path}")
    with state() as data:
        data["repos"].append(path)
    ok({"repo": repo_row(path)})


def selected(selector):
    """The repo a `path:` selector names: the one held by its text, NFC-normalized, as Orca matches it."""
    text = unicodedata.normalize("NFC", os.path.normpath(selector.removeprefix("path:")))
    held = [path for path in repos() if unicodedata.normalize("NFC", os.path.normpath(path)) == text]
    if not held:
        refuse("repo_not_found", "repo_not_found")
    return held[0]


def repo_set(args):
    path = selected(args["repo"])
    with state() as data:
        shown = [other for other in data["shown"] if other != path]
        data["shown"] = [*shown, path] if args["external-worktree-visibility"] == "show" else shown
    ok({"repo": fixture("repo-set")["result"]["repo"] | repo_row(path)})


def setup_update(args):
    path = next((path for path in repos() if repo_row(path)["id"] == args["setup"]), None)
    if path is None:
        refuse("runtime_error", "setup not found")
    with state() as data:
        data["names"][path] = args["display-name"]
    ok({"repo": repo_row(path)})


def discovered(path):
    """The git directory of the worktree at `path` once Orca has found it, else None. Orca lists what `git
    worktree list` lists in a repo it has, a tree whose directory is gone too until git prunes it, once
    FAKE_ORCA_SCAN_DELAY seconds have passed since git made it, as Orca rescans a repo's worktrees only every
    30 s. Its record of a tree it found (`worktrees`) outlives git's and drops only in its `worktree rm`."""
    delay = float(os.environ.get("FAKE_ORCA_SCAN_DELAY", 0))
    for repo in repos():
        for link in Path(repo, ".git", "worktrees").glob("*/gitdir"):
            if (
                Path(link.read_text().strip()).parent == Path(path)
                and time.time() - link.stat().st_mtime >= delay
            ):
                with state() as data:
                    found = str(path) in data["worktrees"] or awaited("scan", Path(path).name)
                    if found and str(path) not in data["worktrees"]:
                        data["worktrees"].append(str(path))
                return link.parent if found else None
    return None


def worktree_show(args):
    path = args["worktree"].removeprefix("path:")
    if not discovered(path):
        mark("scan", Path(path).name).touch()
        emit(fixture("worktree-not-found"), 1)
    result = fixture("worktree-show")["result"]
    with state() as data:
        result["worktree"] |= {"path": path, **data["labels"].get(path, {})}
    ok(result)


def worktree_set(args):
    path = args["worktree"].removeprefix("path:")
    if not discovered(path):
        emit(fixture("worktree-not-found"), 1)
    label = {row: int(args[link]) for link, row in LINKS.items() if link in args}
    if "display-name" in args:
        label |= {"displayName": args["display-name"], "displayNameMode": "fixed"}
    with state() as data:
        data["labels"].setdefault(path, {}).update(label)
    worktree_show(args)


def worktree_rm(args):
    if os.environ.get("FAKE_ORCA_RM_FAILS"):
        emit(fixture("error"), 1)
    path = Path(args["worktree"].removeprefix("path:"))
    gitdir = discovered(path)
    if not gitdir:
        emit(fixture("worktree-not-found"), 1)
    link = path / ".git"
    if os.path.lexists(link) and (link.is_symlink() or not names(link, gitdir)):
        own = link.is_symlink() and os.path.realpath(link) == os.path.realpath(gitdir)
        answer = fixture("worktree-rm-linked" if own else "worktree-rm-refused")
        said = answer["error"]["message"]
        answer["error"]["message"] = re.sub(r"/[^ ]*/local/worktrees/[^ ,]+", lambda _: str(path), said)
        emit(answer, 1)
    refused = mark("refused", path.name)
    refused.unlink(missing_ok=True)
    removal = os.fork()
    if removal == 0:  # Orca's, which goes on when the CLI waiting for it is killed
        os.setsid()
        null = os.open(os.devnull, os.O_RDWR)
        for descriptor in (0, 1, 2):
            os.dup2(null, descriptor)
        import shutil
        import subprocess

        # Only now, apart from the CLI, the removal shows in the state: a caller that sees it there and
        # kills the CLI leaves a removal that goes on, never one that did not start.
        with state() as data:
            for dispatch in [*data["dispatches"].values(), *data["terminals"].values()]:
                if dispatch["worktree"] == str(path):  # Orca closes the worktree's terminals
                    close(dispatch)
            data["worktrees"].remove(str(path))
            data["removing"].append(str(path))
        failed = None
        try:
            gate = os.environ.get("FAKE_ORCA_RM_GATE")
            while gate and not os.path.exists(gate):  # late, as under a load or behind Orca's queue
                time.sleep(0.02)
            # When git finds no such tree, Orca takes it for an orphan and prunes the repo, every tree whose
            # directory is gone. A tree whose `.git` is gone it drops from git and answers removed, all in it
            # left. Else git removes it; a removal git refuses fails, Orca's record of the tree kept, and one
            # git ran that left the tree's `.git`, Orca moves aside to delete there, and leaves what it
            # cannot. It deletes no branch.
            common = gitdir.parent.parent
            git_rm = ["git", "worktree", "remove", "--force", str(path)]
            gone = path.is_dir() and not os.path.lexists(path / ".git")
            removed = None if gone else subprocess.run(git_rm, cwd=common, capture_output=True, text=True)
            if removed is None:
                shutil.rmtree(gitdir)
            elif "is not a working tree" in removed.stderr:
                git("worktree", "prune", cwd=common)
            elif removed.returncode and os.path.lexists(path / ".git") and not gitdir.exists():
                failed = trashed(path)
            elif removed.returncode:
                failed = f"Failed to force delete worktree at {path}. {removed.stderr.strip()}"
        finally:
            if failed is not None:
                refused.write_text(failed)
            with state() as data:
                data["removing"].remove(str(path))
                data["worktrees"] += [str(path)] if failed is not None else []
            os._exit(0)
    os.waitpid(removal, 0)
    if refused.exists():
        answer = fixture("worktree-rm-trashed")
        answer["error"]["message"] = refused.read_text()
        emit(answer, 1)
    ok(fixture("worktree-rm")["result"])


def names(link, gitdir):
    """Whether a tree's `.git` is the file git writes there, naming the tree's git directory."""
    named = link.read_text().strip().removeprefix("gitdir: ") if link.is_file() else ""
    return os.path.realpath(link.parent / named) == os.path.realpath(gitdir)


def trashed(path):
    """Delete the tree at `path` as orca-ide 1.4.305 deletes one whose `.git` git's removal left: moved aside
    to `.orca-trash-<uuid>` first, then deleted there, which leaves what it cannot delete and says so, as its
    error answers it (recorded: `worktree-rm-trashed.json`). None once it deleted it all."""
    import shutil
    import uuid  # which imports platform

    trash = path.with_name(f".orca-trash-{uuid.uuid4()}")
    os.rename(path, trash)
    shutil.rmtree(trash, ignore_errors=True)
    if not os.path.lexists(trash):
        return None
    said = fixture("worktree-rm-trashed")["error"]["message"]
    recorded_path = re.search(r"worktree at ([^ ]*)\. ", said)[1]
    recorded_trash = re.search(r"[^ ]*/\.orca-trash-[0-9a-f-]{36}", said)[0]
    return said.replace(recorded_trash, str(trash)).replace(recorded_path, str(path))
