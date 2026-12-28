"""Step 1 of `steward resume`, each tick of `steward watch tool` (`toolwatch`) and `steward update`, which a
user timer runs (`tooltimer`): the tool's own checkout fast-forwarded to its branch on origin, each new commit
tried from a copy of its own before it is merged and merged while no steward loads the checkout's code, then
its `install` run when this host has not installed that commit for the project."""

from __future__ import annotations

import contextlib
import functools
import math
import os
import shutil
import stat
import subprocess
import tarfile
import tempfile
from collections.abc import Iterator
from pathlib import Path

from steward import (
    children,
    dispatch,
    filesystem,
    gitfetch,
    gitrun,
    handoffchecks,
    locks,
    move,
    owngit,
    renewal,
    repositories,
    safefiles,
)
from steward.refusals import Marked, Refusal, Refused, Written, parts

INSTALLED = "installed"  # in `local/`: the tool's commit this host last ran `install` at for the project
INSTALL_WAIT = 600  # seconds the tool's `install` may take
PUBLIC = gitfetch.https_url(gitfetch.STEWARD)
# How git asks for that one without a login (#902): no credential helper, and no `insteadOf` of the owner's
# that sends all of GitHub elsewhere, to ssh say, nor a header or a login they set for it, which may be stale:
# git takes the longest match, and this is the whole URL
ANONYMOUS = {
    "GIT_CONFIG_COUNT": "4",
    "GIT_CONFIG_KEY_0": "credential.helper",
    "GIT_CONFIG_VALUE_0": "",
    "GIT_CONFIG_KEY_1": f"url.{PUBLIC}.insteadOf",
    "GIT_CONFIG_VALUE_1": PUBLIC,
    "GIT_CONFIG_KEY_2": f"http.{PUBLIC}.extraHeader",
    "GIT_CONFIG_VALUE_2": "",
    "GIT_CONFIG_KEY_3": f"http.{PUBLIC}.proactiveAuth",
    "GIT_CONFIG_VALUE_3": "none",
}
LOADING = 60  # seconds its update waits for the stewards that load its code, each a moment


@contextlib.contextmanager
def _for_now() -> Iterator[None]:
    """Where what fails says nothing of the tool's commit, so it is `renewal.Later`."""
    try:
        yield
    except (Refusal, OSError, tarfile.TarError) as error:
        raise renewal.Later(*parts(error)) from None


def tried(checkout: Path, where: str, fix: str) -> None:
    """Refuses the steward in `checkout`, with the `fix`, unless a watcher may go over to it."""
    if said := renewal.starts(checkout):
        stays = (
            f"the steward {where} does not start, or takes no hand-over from a running watcher, so what "
            f"runs here stays on its code; {fix}",
        )
        raise Refusal(*Marked(stays).marked("It said", Written(said)))


@contextlib.contextmanager
def alone(home: Path) -> Iterator[None]:
    """Where no update of the tool's checkout in the project `home` runs, by the lock each takes: another ends
    first."""
    local = safefiles.local_dir(home)
    cause = "steward cannot take the lock of the tool's update, so it does not update it"
    with locks.locked(
        local / "tool.lock", top=local, cause=cause, timeout=math.inf, until=lambda: children.cancelled
    ) as held:
        if not held:
            raise children.Cancelled
        yield


def update(root: Path, output: int | None = None) -> tuple[str, bool, bool]:
    """One update, whoever asks for it: the tool's checkout, at its project's `src/<name>`
    (`handoffchecks.tool_checkout`), fast-forwarded to its branch on origin, through steward's own git
    directory for it and asked of GitHub at its slug, never by what its own config names; then its `install`
    runs, its stdout `output`, when the commit it is at is not the one this host last installed for the
    project (`INSTALLED`), so a run again after an install that failed installs again. One at a time on this
    host, whichever project runs it, by a lock beside the checkout, in its own project's `local/` (`alone`).
    Returns what it found, whether this run's code is the old one, as the tool's commit changed since this
    process looked first or its modules since it loaded them, and whether `install` ran."""
    owngit.repository(dispatch.CHECKOUT)  # an archive copy refuses so, before where it is
    tool, slug = handoffchecks.tool_checkout()
    started = owngit.source_git(tool, "rev-parse", "HEAD")  # before the lock, which another's update holds
    with alone(home := tool.parent.parent):
        # Its `install` runs init, which at the old path would resume the sync before the root moves
        if move.paused(home) and move.moved_from(home) is None:
            raise Refused(
                f"{home} is handed off to move and holds Syncthing paused, so steward is not updated: "
                "move it, then run `steward init` at its new path, or run that here to abandon the move"
            )
        branch, head = _pulled(tool, slug)
        record = (top := safefiles.local_dir(root)) / INSTALLED
        try:
            installed = safefiles.contents(record, whose="steward", top=top)
        except FileNotFoundError:
            installed = None
        except OSError as error:  # a link or a FIFO there refuses with its own line (`safefiles.planted`)
            if error.strerror:
                filesystem.unlooked(error)
            raise
        if installs := installed != f"{head}\n".encode():
            _install(tool, output)
            repositories.written(
                record, stat.S_IFREG, lambda: safefiles.replace(record, f"{head}\n", top=top)
            )
    ran = "and installed again" if installs else "installed"
    said = f"tool: {tool} holds origin's {branch}, at {head[:12]}, {ran}"
    return said, head != started or bool(renewal.changed()), installs


def _pulled(tool: Path, slug: str) -> tuple[str, str]:
    """The branch the tool's checkout `tool` is on and its commit, once that holds origin's, fast-forwarded to
    it when it does not yet. A commit that fails its trial is never merged, as each command of this host runs
    from the checkout: it is tried from a copy of its own first (`tried`). Each step a refusal names leads
    back to the branch the checkout followed, as it would follow any other it is left on."""
    git = functools.partial(owngit.source_git, tool)
    if not (branch := handoffchecks.branch_of(tool)):
        raise Refused(
            f"{tool}, the tool's own checkout, is on no branch, so steward cannot tell what to pull; "
            "finish or abort a rebase or a bisect there, if one is under way; else keep its commits on a "
            "branch (`git branch <name>`), then switch back to the branch it followed (`git switch <branch>`)"
        )
    ref = ("refs/heads/", Written(branch))
    common = owngit.common_dir(tool)
    # Steward's own needs no login, whatever form origin has; another's is fetched as its owner set it
    own = slug == gitfetch.STEWARD
    url, how = (PUBLIC, ANONYMOUS) if own else (gitfetch.origin_url(tool, slug), None)
    # ls-remote lists each ref whose tail its pattern matches, a glob (`refs/heads/a/refs/heads/<branch>`):
    # only the line of the exact name is the branch's
    with _for_now():
        listed = [
            line.partition("\t") for line in git("ls-remote", url, ref, remote=url, env=how).split("\n")
        ]
    tip = next((sha for sha, _, name in listed if name == f"refs/heads/{branch}"), "")
    if not tip:
        unknown = (
            f"origin has no branch of the name {tool}'s is, so steward cannot tell what to pull; switch "
            "back to the branch it followed (`git switch <branch>`)"
        )
        raise Refusal(*Marked((unknown,)).marked("Its branch", Written(branch)))
    if git("merge-base", "HEAD", tip, check=False) == tip:  # HEAD holds it: nothing to merge, so to try
        return branch, git("rev-parse", "HEAD")
    with tempfile.TemporaryDirectory(prefix="steward-") as scratch:
        packed, copy = Path(scratch, "tar"), Path(scratch, "steward")
        with _for_now():
            git(*gitfetch.FETCH, url, tip, remote=url, grows=common, env=how)
            git("archive", "--format=tar", f"--output={packed}", tip)
            with tarfile.open(packed) as files:  # trusted, as what it holds is run: a link leads anywhere
                files.extractall(copy, filter="fully_trusted")
        where = f"at the tip of {tool}'s branch on origin ({tip[:12]})"
        tried(copy, where, "merge a fix there, which arrives by itself")
    look = functools.partial(git, errors="surrogateescape")  # for paths
    names = look("diff-tree", "-r", "-z", "--name-only", "--no-renames", "HEAD", tip).split("\0")[:-1]
    index = Path(look("rev-parse", "--path-format=absolute", "--git-path", "index"))
    try:
        with _swapping(tool), _restoring(index, *(tool / name for name in names)) as left:
            git("merge", "--ff-only", "--quiet", tip, writes=[ref])
    except gitrun.Failed as failed:  # git's words name the cause: each kind's step is here, no guess at it
        but = ", but for what steward could not put back: first `git restore <file>`, or delete an added one"
        words = (  # in parts, so that none is cut, however long what follows is (`log.fitted`)
            f"{tool}, the tool's own checkout, cannot fast-forward to its branch on origin, for the cause "
            f"git names, and is as it was{but if left else ''}",
            ". Commits of its own, or a change or a merge there in the way: finish what is under way; commit "
            "your change, if there is one, then rebase onto origin's (`git pull --rebase`), which keeps your "
            "commits; for a change `git status` does not show, first `git update-index --no-skip-worktree "
            "<file>`, then the same with `--no-assume-unchanged`",
            ". A write that failed: clear what stopped it, such as a full disk or a directory without write "
            "permission, and the next try updates it",
        )
        stuck = Marked(words).marked("Not put back", *filter(None, [Written(" ".join(map(str, left)))]))
        raise Refusal(*stuck.marked("Git said", parts(failed)[-1])) from None
    return branch, git("rev-parse", "HEAD")


@contextlib.contextmanager
def _swapping(tool: Path) -> Iterator[None]:
    """Where the merge changes the files of the tool's checkout `tool`: no steward loads its code meanwhile,
    as each holds the same lock, shared, while it does (`bin/steward`), and a stop waits until the block is
    left, so none leaves the checkout half updated."""
    with locks.flocked(os.open(tool, os.O_RDONLY | os.O_DIRECTORY), timeout=LOADING) as alone:
        if not alone:
            raise renewal.Later(f"stewards were still loading {tool}'s code after {LOADING} s")
        with children.unstopped():
            if children.cancelled:  # by a stop before the mask, which would kill the git as it starts
                raise children.Cancelled
            yield


@contextlib.contextmanager
def _restoring(*paths: Path) -> Iterator[list[Path]]:
    """Where a merge that fails leaves each of `paths`, git's index, then each file it may touch, as it was
    before, a hand's change too. By a hard link to each, made beside the index: git replaces a file, never
    writes into it, so a rename puts it back, on a full disk too. Without every link, no merge starts. Under
    `_swapping`'s lock, so links already there are a killed process's. Yields what it could not put back."""

    def behind(path: Path) -> bool:  # a link the merge replaces, so `path` is what that leads to
        return any(above.is_symlink() and above in paths for above in path.parents)

    def there(path: Path) -> bool:
        return not behind(path) and (path.is_symlink() or (path.exists() and not path.is_dir()))

    scratch, kept, left = paths[0].with_name("steward-old"), {}, []
    shutil.rmtree(scratch, ignore_errors=True)
    scratch.mkdir()
    for path in paths:
        if there(path):
            kept[path] = scratch / str(len(kept))
            os.link(path, kept[path], follow_symlinks=False)
    try:
        yield left
    except BaseException:
        for path in sorted(paths, key=kept.__contains__):  # the new first, which may be in the way
            try:
                if path in kept:
                    if there(path) and os.path.samestat(os.lstat(path), os.lstat(kept[path])):
                        continue  # git left it: macOS refuses the rename where its directory is read-only
                    path.parent.mkdir(parents=True, exist_ok=True)
                    kept[path].replace(path)
                elif there(path):
                    path.unlink()
            except OSError:
                left.append(path)
            with contextlib.suppress(OSError):  # then each directory git made for it, if it is empty
                if path not in kept and not behind(path):
                    os.removedirs(next(folder for folder in path.parents if folder.exists()))
        raise
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def _install(tool: Path, output: int | None) -> None:
    """Run the tool's `install`."""
    install = tool / "install"
    try:
        with children.group([str(install)], cwd=tool, stdin=subprocess.DEVNULL, stdout=output) as child:
            code = child.wait(timeout=INSTALL_WAIT)
    except OSError as error:
        cannot = Marked((f"{install} cannot run; check that it is there, its mode bits and its first line",))
        raise Refusal(*cannot.marked("The system said", Written(str(error)))) from None
    except subprocess.TimeoutExpired:  # its group is killed as the block is left
        raise Refused(f"the tool's `install` gave no answer in {INSTALL_WAIT} s; run it yourself") from None
    if code:
        raise Refused(f"the tool's `install` exited {code}; run {install} and correct what it says")
