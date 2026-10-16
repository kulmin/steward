"""Which project a command acts on: the registry in `projects.toml` and the resolution order of DESIGN §2."""

from __future__ import annotations

import os
import re
import subprocess
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

# The git remote forms GitHub hands out: git@github.com:o/r.git, ssh://git@github.com/o/r, https://github.com/o/r
GITHUB_REMOTE = re.compile(
    r"(?:git@github\.com:|(?:ssh|https)://(?:[^@/]+@)?github\.com/)([^/]+/[^/]+?)(?:\.git)?/?"
)


class ProjectError(Exception):
    """No project resolves, or the source that should name one does not."""


@dataclass(frozen=True)
class Resolution:
    root: Path
    source: str  # "--project", "STEWARD_PROJECT", "cwd" or "git remote"


def registry_path(environ: Mapping[str, str]) -> Path:
    config_home = environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return Path(config_home) / "steward" / "projects.toml"


def registered(environ: Mapping[str, str]) -> dict[Path, tuple[str, ...]]:
    """Project root → the GitHub slugs of its repos, as `steward init` registered them on this machine."""
    path = registry_path(environ)
    try:
        with path.open("rb") as file:
            data = tomllib.load(file)
    except FileNotFoundError:
        return {}
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise ProjectError(f"{path}: {error}") from error
    return {Path(entry["root"]): tuple(entry.get("slugs", ())) for entry in data.get("projects", [])}


def register(root: Path, slugs: tuple[str, ...], environ: Mapping[str, str]) -> bool:
    """Record `root` and its slugs in the registry; False when it was already recorded exactly so."""
    projects = registered(environ)
    if projects.get(root) == slugs:
        return False
    projects[root] = slugs
    path = registry_path(environ)
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = ["# Machine-local: the projects `steward init` registered here and their repos' GitHub slugs.\n"]
    for project_root, project_slugs in sorted(projects.items()):
        lines.append(f"\n[[projects]]\nroot = {_string(str(project_root))}\n")
        lines.append(f"slugs = [{', '.join(_string(slug) for slug in project_slugs)}]\n")
    staging = path.with_name(f"{path.name}.{os.getpid()}")
    staging.write_text("".join(lines))
    os.replace(staging, path)
    return True


def _string(text: str) -> str:
    """A TOML basic string: backslash, quote and every control character escaped."""
    escaped = text.replace("\\", "\\\\").replace('"', '\\"')
    return '"' + re.sub(r"[\x00-\x1f\x7f]", lambda match: f"\\u{ord(match.group()):04x}", escaped) + '"'


def resolve(flag: str | None, environ: Mapping[str, str], cwd: Path) -> Resolution:
    """The first source that is present decides; a present source that names no project is an error."""
    for source, value in (("--project", flag), ("STEWARD_PROJECT", environ.get("STEWARD_PROJECT"))):
        if value:
            root = (cwd / os.path.expanduser(value)).resolve()
            if not (root / "project.toml").is_file():
                raise ProjectError(f"{source} names {root}, which has no project.toml")
            return Resolution(root, source)
    for directory in (cwd, *cwd.parents):
        if (directory / "project.toml").is_file():
            return Resolution(directory, "cwd")
    slug = remote_slug(cwd)
    if slug is None:
        raise ProjectError(
            f"no project: no --project or STEWARD_PROJECT, no project.toml at or above {cwd}, "
            "and no GitHub origin remote here"
        )
    # A root whose project.toml is gone moved away; its stale entry never shadows where it went.
    roots = [
        root
        for root, slugs in registered(environ).items()
        if slug.lower() in map(str.lower, slugs) and (root / "project.toml").is_file()
    ]
    if len(roots) > 1:  # one GitHub repo in several projects: the one whose clone this checkout belongs to
        common = _common_dir(cwd)
        owners = [root for root in roots if common and common in map(_common_dir, (root / "src").glob("*"))]
        roots = owners if len(owners) == 1 else roots
    if len(roots) != 1:
        where = f"is registered for {', '.join(map(str, roots))}" if roots else "is in no registered project"
        raise ProjectError(f"the origin remote's repo {slug} {where}; pass --project")
    return Resolution(roots[0], "git remote")


def _common_dir(path: Path) -> Path | None:
    """The git directory shared by every worktree of the clone at `path`, or None outside a git checkout."""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
            cwd=path,
            capture_output=True,
            text=True,
        )
    except OSError:
        return None
    return Path(result.stdout.strip()).resolve() if result.returncode == 0 else None


def remote_slug(cwd: Path) -> str | None:
    """The GitHub owner/name of the cwd's `origin` remote, or None outside a GitHub checkout."""
    try:
        url = subprocess.run(
            ["git", "config", "--get", "remote.origin.url"], cwd=cwd, capture_output=True, text=True
        ).stdout.strip()
    except OSError:
        return None
    match = GITHUB_REMOTE.fullmatch(url)
    return match.group(1) if match else None
