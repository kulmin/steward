"""`steward init`: make a directory a project root, or register one that already has a `project.toml`."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from steward import config, orca, syncthing
from steward.config import ConfigError
from steward.project import ProjectError, register

HELP = "create a project root (project.toml, state/, rules/) or register an existing one"
LAYOUT = ("state/log", "state/blobs", "rules")


def configure(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("dir", nargs="?", help="the project root (default: --project, else the cwd)")


def run(args: argparse.Namespace) -> int:
    root = Path(os.path.expanduser(args.dir or args.project or ".")).resolve()
    try:
        return init(root, dict(os.environ))
    except (ConfigError, ProjectError, OSError, orca.OrcaError) as error:
        print(f"steward init: {error}", file=sys.stderr)
        return 1


def init(root: Path, environ: dict[str, str]) -> int:
    # A project root is never a repo (decision 22); its code lives in src/<repo> checkouts.
    for directory in (root, *root.parents):
        if (directory / ".git").exists():
            raise ProjectError(f"{root} is inside the git working tree at {directory}")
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
    if register(root, environ):
        print(f"registered: {root}")
    else:
        print(f"ok: {root} is registered")
    if orca.probe(environ) is not None:  # each clone is a lane-source Orca repo, wherever Orca runs
        for source in clones(project):
            added = orca.ensure_repo(environ, source)
            print(f"registered in Orca: {source}" if added else f"ok: {source} is in Orca")
    return 0


def clones(project: config.Config) -> list[Path]:
    """The `src/<repo>` clones of the project's repos on this machine, the sources of lane worktrees."""
    sources = [project.root / "src" / repo.name for repo in project.repos]
    return [source for source in sources if (source / ".git").exists()]
