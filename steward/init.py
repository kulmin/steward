"""`steward init`: make a directory a project root, or register one that already has a `project.toml`."""

from __future__ import annotations

import argparse
import os
import shutil
import sys
from pathlib import Path

from steward import config, dispatch, orca, syncthing
from steward.config import ConfigError
from steward.project import ProjectError, register

HELP = "create a project root (project.toml, state/, rules/, a local git repository) or register one"
LAYOUT = ("state/log", "state/blobs", "rules")
# An allow-list: the code repos are their own clones, the state syncs by Syncthing and the rest (memory/,
# local/, archive/) is no config, so the root's repository has none of them.
GITIGNORE = "/*\n!/.gitignore\n!/project.toml\n!/rules/\n"
COMMIT = "steward init"


def configure(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("dir", nargs="?", help="the project root (default: --project, else the cwd)")


def run(args: argparse.Namespace) -> int:
    root = Path(os.path.expanduser(args.dir or args.project or ".")).resolve()
    try:
        return init(root, dict(os.environ))
    except (ConfigError, ProjectError, OSError, dispatch.Refused, orca.OrcaError) as error:
        print(f"steward init: {error}", file=sys.stderr)
        return 1


def init(root: Path, environ: dict[str, str]) -> int:
    # A project root holds no code (decision 22): its code lives in src/<repo> checkouts, and its own
    # repository is the local one below, never a code checkout around it or in it.
    for directory in root.parents:
        if (directory / ".git").exists():
            raise ProjectError(f"{root} is inside the git working tree at {directory}")
    if (root / ".git").exists() and not made_by_steward(root):
        raise ProjectError(f"{root} is a git working tree steward did not make: it has no `{COMMIT}` commit")
    toml = root / "project.toml"
    if not toml.exists():
        if syncthing.synced(root):
            raise ProjectError(
                f"{root} is in a Syncthing folder and has no project.toml yet; wait for the first sync"
                " instead of writing a second one"
            )
        for path in LAYOUT:
            (root / path).mkdir(parents=True, exist_ok=True)
        with toml.open("x") as file:
            file.write(config.skeleton())
        print(f"created: {toml}, {', '.join(f'{path}/' for path in LAYOUT)}")
    project = config.load(root)
    _repository(root)
    if register(root, tuple(repo.slug for repo in project.repos), environ):
        print(f"registered: {root}")
    else:
        print(f"ok: {root} is registered")
    if orca.probe(environ) is not None:  # the root is the coordinator's Orca project, wherever Orca runs
        print(f"registered in Orca: {root}" if orca.ensure_repo(environ, root) else f"ok: {root} is in Orca")
    return 0


def made_by_steward(root: Path) -> bool:
    """Whether the root's repository is the one `_repository` makes: its history starts at steward's own
    commit, never at a code checkout's or, with no commit at all, at a repository someone else began. A
    history git cannot read (a missing object, a damaged or unreadable .git) is not steward's either."""
    try:
        roots = dispatch.git("log", "--max-parents=0", "--format=%s", "HEAD", cwd=root)
    except dispatch.Refused:
        return False
    return set(roots.splitlines()) == {COMMIT}


def _repository(root: Path) -> None:
    """Make the root a local git repository with a first commit, so Orca has a HEAD to host the coordinator
    in (decision 22). It tracks only project.toml and rules/, gets no remote, and a root with a commit is
    left as it is. It is built in a scratch git dir that becomes .git only once it has its commit, so an init
    that stops part way leaves no .git a rerun would refuse, and the rerun starts it again. The commit is
    steward's own: no identity, signing key or hook on this machine applies to it, since the root holds no
    code for a hook to check and a hook that refuses would leave the root without its repository."""
    if (root / ".git").exists():  # init accepted it, so it is one steward made
        return
    partial = root / ".git.partial"
    if partial.exists():  # left by an init that stopped part way
        shutil.rmtree(partial)
    ignore = root / ".gitignore"
    if not ignore.exists():  # a synced root may already have the other machine's
        ignore.write_text(GITIGNORE)
    tracked = [name for name in ("project.toml", "rules", ".gitignore") if (root / name).exists()]
    pinned = ("--git-dir", str(partial), "--work-tree", str(root))
    own = ("-c", "user.name=steward", "-c", "user.email=steward@localhost", "-c", "commit.gpgsign=false")
    dispatch.git(*pinned, "init", "--quiet", cwd=root)
    dispatch.git(*pinned, "add", "--", *tracked, cwd=root)
    dispatch.git(*pinned, *own, "-c", "core.hooksPath=/dev/null", "commit", "--quiet", "-m", COMMIT, cwd=root)
    dispatch.git(*pinned, "config", "--unset", "core.worktree", cwd=root)  # as .git, it finds its root itself
    partial.rename(root / ".git")
    print(f"created: {root / '.git'}, a local repository tracking {', '.join(tracked)}")
