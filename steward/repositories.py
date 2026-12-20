"""The git repositories init makes, under this host's init lock (`locked`): the root's own local one
(`make_root`, decision 22), each `[[repos]]` clone under `src/` (`clone`), and git run on the root alone
(`root_git`); and the refusal of a write of theirs, resume's too, in steward's words (`written`)."""

from __future__ import annotations

import contextlib
import os
import shutil
import stat
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TypeVar

from steward import config, filesystem, gitfetch, gitrun, locks, log, refusals, samefile, syncrules
from steward.project import ProjectError, registry_path
from steward.refusals import Denied, Marked, Refusal, Refused, Written, restorable

# An allow-list: the code repos are their own clones, the state syncs by Syncthing and the rest (memory/,
# local/, archive/, drop/) is no config, so the root's repository has none of them.
GITIGNORE = "/*\n!/.gitignore\n!/project.toml\n!/rules/\n"
COMMIT = "steward init"
# The machine's attributes and ignore files, which git reads at their default paths even with no config file.
UNSHARED = ("-c", "core.attributesFile=/dev/null", "-c", "core.excludesFile=/dev/null")
T = TypeVar("T")


def locked(environ: Mapping[str, str], cause: str) -> contextlib.AbstractContextManager[bool]:
    """This host's init lock, held by a whole init and by each of resume's calls of `make_root` and `clone`:
    so no two steward processes make a repository or a clone at once, where each would delete or rename the
    other's staging (`.git.partial`, `.<name>.clone`) as one cut off, and a partial one would become the
    checkout (#573). Never taken twice in one process, where the second take blocks."""
    registry = registry_path(environ)
    return locks.locked(registry.with_name("init.lock"), top=registry.parent, cause=cause)


def clones(project: config.Config) -> list[Path]:
    """The `src/<repo>` clones of the project's repos on this machine, the sources of lane worktrees."""
    sources = [project.root / "src" / repo.name for repo in project.repos]
    return [source for source in sources if (source / ".git").exists()]


def clone(root: Path, repo: config.Repo) -> Path:
    """The `[[repos]]` checkout `src/<name>`, cloned from GitHub at its slug when nothing is there, by a clone
    into a dot-name beside it (`syncrules.STAGING`), which `.stignore` excludes, that becomes it whole by a
    rename in one directory, so on one filesystem, and a clone cut off leaves nothing a run again reads as the
    checkout. What a clone cut off left there is deleted, never a link, nor through one: a link there, which
    steward never makes, refuses, and so does what the delete could not remove, with the owner's bits back as
    its step only where they clear the delete's error (`restorable`), and the first entry left behind its
    marker. The clone is bounded by its progress, the growth of what it makes (`gitrun.git`'s `grows`)."""
    checkout = root / "src" / repo.name
    # Handoff's probe of whether a checkout is cloned here, a link at `src` or here refused before it
    # (`syncplan.unlinked`); a rename onto anything else that is there (a file) fails, so it is never
    # replaced
    if not filesystem.probe(stat.S_ISDIR, checkout):
        url = gitfetch.https_url(repo.slug)
        staging = checkout.with_name(syncrules.STAGING.format(repo.name))
        written(checkout.parent, stat.S_IFDIR, lambda: checkout.parent.mkdir(exist_ok=True))
        if filesystem.probe(stat.S_ISLNK, staging, follow=False):
            raise Refused(
                f"{staging} is a link, which steward never makes there, so it neither deletes it nor clones "
                "there; move it away"
            )
        failed = filesystem.delete(Path(samefile.real(staging.parent)) / staging.name)
        if filesystem.probe(bool, staging, follow=False):  # anything there still, as a mode is never 0
            why = f" ({failed[1].strerror or failed[1]})" if failed else ""
            left = (f"{staging} holds what a clone cut off left, which steward could not delete{why}",)
            restored = failed is not None and restorable(failed[1])
            found = (Denied(left, str(staging)) if restored else Marked((*left, "; clear that"))).then(
                ", or move it away"
            )
            raise Refusal(*(found.marked("The first entry left", Written(failed[0])) if failed else found))
        # Named origin, as every read after it names it, whatever the owner's `clone.defaultRemoteName`
        cloning = ("clone", "--no-recurse-submodules", "--origin", "origin", url, str(staging))
        gitrun.git(*cloning, cwd=checkout.parent, remote=url, grows=staging)
        written(checkout, stat.S_IFDIR, lambda: os.rename(staging, checkout))
        print(log.inert(f"cloned: {checkout}"), flush=True)
    return checkout


def made_by_steward(root: Path) -> bool:
    """Whether the root's repository is the one `make_root` makes: its history starts at steward's own
    commit, never at a code checkout's or, with no commit at all, at a repository someone else began. A
    history git cannot read (a missing object, a damaged or unreadable .git) is not steward's either."""
    try:
        roots = root_git(root, "log", "--max-parents=0", "--format=%s", "HEAD", "--")
    except refusals.Refused:
        return False
    return set(roots.splitlines()) == {COMMIT}


def root_git(root: Path, *args: str, check: bool = True, errors: str = "replace") -> str:
    """git on the project root, depending only on the root's own .git: no `GIT_*` variable of the machine's,
    no system or global config file, and none of the machine's attributes or ignore file (`make_root`
    also turns off git's template). So no setting of the user's (a `GIT_DIR`, an author, an output encoding,
    a remote, a hook, an ignore pattern) changes what init makes there or what init and doctor read."""
    env = {"GIT_CONFIG_SYSTEM": os.devnull, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_ATTR_NOSYSTEM": "1"}
    return gitrun.git(*UNSHARED, *args, cwd=root, check=check, env=env, errors=errors)


def make_root(root: Path) -> None:
    """Make the root a local git repository with a first commit, so Orca has a HEAD to host the coordinator
    in (decision 22). It tracks only project.toml and rules/, gets no remote, and a root with a commit is
    left as it is. It is built in a scratch git dir that becomes .git only once it has its commit, so an init
    that stops part way leaves no .git a rerun would refuse, and the rerun starts it again. The commit is
    steward's own: no identity, signing key or hook on this machine applies to it, since the root holds no
    code for a hook to check and a hook that refuses would leave the root without its repository."""
    if (root / ".git").exists():  # init accepted it, so it is one steward made
        return
    partial = root / syncrules.ROOT_STAGING
    if partial.is_dir() and not partial.is_symlink():  # left by an init that stopped part way
        shutil.rmtree(partial)
    try:  # so a link or FIFO a lane planted at its name refuses the init, never leads git (#208)
        partial.mkdir()
    except FileExistsError:
        raise ProjectError(
            f"{partial} is a link or another file init did not make: remove it, then init again"
        ) from None
    try:  # created new, so never through a link a lane planted (#208); a synced root may have one already
        with (root / ".gitignore").open("x", encoding="utf-8") as file:
            file.write(GITIGNORE)
    except FileExistsError:
        pass
    # git add reads the ignore and attributes files of each directory it walks, and the files of a repository
    # inside one, without O_NONBLOCK: a FIFO a lane planted at one would hang it, and a link lead it (#208).
    # It adds a link under rules/ as a link, so neither walks the directory one names: a clone of shared
    # rules, which main added as a repository, inits once it is linked there instead.
    rules = [] if (root / "rules").is_symlink() else filesystem.walk(root / "rules")
    for directory in [root, *(Path(top) for top, _, _ in rules)]:
        if directory != root and os.path.lexists(directory / ".git"):  # of any kind, a link to nothing too
            raise ProjectError(
                f"{directory} is a git repository, which init's git add would read: move it out of the root"
                f" and make {directory} a link to it, then init again"
            )
        for entry in (directory / ".gitignore", directory / ".gitattributes"):
            if os.path.lexists(entry) and not stat.S_ISREG(entry.lstat().st_mode):
                raise ProjectError(
                    f"{entry} is not a regular file, which init's git add would read: make it one or remove"
                    " it, then init again"
                )
    tracked = [name for name in ("project.toml", "rules", ".gitignore") if (root / name).exists()]
    pinned = ("--git-dir", str(partial), "--work-tree", str(root))
    own = ("-c", "user.name=steward", "-c", "user.email=steward@localhost")  # root_git leaves git no identity
    # No template: no hooks, config or excludes; and `main`, whatever git's own default is
    root_git(root, *pinned, "init", "--quiet", "--template=", "--initial-branch=main")
    root_git(root, *pinned, "add", "--", *tracked)
    root_git(root, *pinned, *own, "commit", "--quiet", "-m", COMMIT)
    root_git(root, *pinned, "config", "--unset", "core.worktree")  # as .git, it finds its root itself
    partial.rename(root / ".git")
    print(log.inert(f"created: {root / '.git'}, a local repository tracking {', '.join(tracked)}"))


def written(path: Path, kind: int, write: Callable[[], T]) -> T:
    """`write`, a step of init's or resume's that makes `path` a `kind` or writes it anew, and its result;
    refused on an OSError, never with the system's words alone (B10's rule, a cause only where a check shows
    it): something else there as a look shows it (`filesystem.other`), else the system's words behind
    steward's cause, one the owner's bits clear (`restorable`) with them back as the step (`locks.refused`),
    any other's with the step to correct it. One of steward's own lines (`safefiles.planted`'s) passes as it
    is."""
    try:
        return write()
    except OSError as error:
        if error.errno is None:
            raise
        if (other := filesystem.other(path, kind)) is not None:
            raise other from None
        refusal = Marked(locks.refused(f"steward could not write {path}", path.parent, error))
        if not restorable(error):
            refusal = refusal.then("; correct what the system says")
        raise Refusal(*refusal) from None
