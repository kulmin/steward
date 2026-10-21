"""Which project a command acts on: the registry in `projects.toml` and the resolution order of DESIGN §2."""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from steward import process
from steward.config import ConfigError, read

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

    def __post_init__(self) -> None:
        # whatever the source: a registered root as it is spelled, and the path it links to
        utf8(self.root)
        utf8(self.root.resolve())


def utf8(root: Path) -> Path:
    """`root`, refused when its path is not UTF-8, or is but the locale reads it as other text (Latin-1, or
    ASCII in the C locale without Python's UTF-8 mode): projects.toml and every lane's brief hold it as UTF-8
    text, so such a root is refused before anything is written, rather than carried by its bytes, or as
    another root, through each. The refusal is inert on one line wherever it is printed: each byte that is
    not UTF-8 and each control character (`log.inert`) shows as its backslash escape."""
    from steward.log import inert  # which imports this module

    name = os.fsencode(root)  # its bytes, under any locale
    try:
        text = name.decode()
    except UnicodeDecodeError:
        raise ProjectError(
            f"{inert(name.decode(errors='backslashreplace'))} is not UTF-8, as a project root must be"
        ) from None
    if text != str(root):
        raise ProjectError(
            f"{inert(text)} is UTF-8, which this locale reads as {sys.getfilesystemencoding()}; "
            "run steward under a UTF-8 locale, such as C.UTF-8"
        )
    return root


def registry_path(environ: Mapping[str, str]) -> Path:
    config_home = environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return Path(config_home) / "steward" / "projects.toml"


def registered(environ: Mapping[str, str]) -> list[Path]:
    """The project roots `steward init` registered on this machine, each the path its UTF-8 text names, so a
    locale that reads UTF-8 as other text meets the refusal of `utf8` for a registered root as for any other,
    rather than an encoding error or another path."""
    path = registry_path(environ)
    try:
        with path.open("rb") as file:
            data = tomllib.load(file)
    except FileNotFoundError:
        return []
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise ProjectError(f"{path}: {error}") from error
    try:
        roots = [Path(os.fsdecode(str.encode(entry["root"]))) for entry in data.get("projects", [])]
    except (KeyError, TypeError):
        roots = None
    # a NUL, which TOML can escape, makes every path call raise ValueError
    if roots is None or any("\0" in str(root) for root in roots):
        raise ProjectError(f"{path}: not a list of [[projects]] tables, each with a root path")
    return roots


def register(root: Path, environ: Mapping[str, str]) -> bool:
    """Record `root` in the registry; False when it was already recorded."""
    projects = registered(environ)
    if root in projects:
        return False
    path = registry_path(environ)
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = ["# Machine-local: the project roots `steward init` registered here.\n"]
    for project_root in sorted({*projects, root}):
        lines.append(f"\n[[projects]]\nroot = {_string(os.fsencode(project_root).decode())}\n")
    staging = path.with_name(f"{path.name}.{os.getpid()}")
    staging.write_text("".join(lines), encoding="utf-8")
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
    roots = [root for root in registered(environ) if slug.lower() in _slugs(root)]
    if len(roots) > 1:  # one GitHub repo in several projects: the one whose clone this checkout belongs to
        common = _common_dir(cwd)
        owners = [root for root in roots if common and common in map(_common_dir, (root / "src").glob("*"))]
        roots = owners if len(owners) == 1 else roots
    if len(roots) != 1:
        where = f"is a repo of {', '.join(map(str, roots))}" if roots else "is in no registered project"
        raise ProjectError(f"the origin remote's repo {slug} {where}; pass --project")
    return Resolution(roots[0], "git remote")


def _slugs(root: Path) -> set[str]:
    """The lowercased GitHub slugs of the project's repos, read from its project.toml at every lookup, so a
    repo added there after `steward init` resolves too. Only the slugs are read: a project.toml that is gone
    (the root moved away) or does not parse names none, and one that parses but does not validate still names
    its slugs, so the project resolves and its own commands report the error."""
    try:
        repos = read(root).get("repos")
    except ConfigError:
        return set()
    if not isinstance(repos, list):
        return set()
    return {
        repo["slug"].lower() for repo in repos if isinstance(repo, dict) and isinstance(repo.get("slug"), str)
    }


def _common_dir(path: Path) -> Path | None:
    """The git directory shared by every worktree of the clone at `path`, or None outside a git checkout."""
    out = _git(path, "rev-parse", "--path-format=absolute", "--git-common-dir", errors="surrogateescape")
    return Path(out.strip()).resolve() if out is not None else None


def remote_slug(cwd: Path) -> str | None:
    """The GitHub owner/name of the cwd's `origin` remote, or None outside a GitHub checkout."""
    match = GITHUB_REMOTE.fullmatch((_git(cwd, "config", "--get", "remote.origin.url") or "").strip())
    return match.group(1) if match else None


def _git(cwd: Path, *args: str, errors: str = "strict") -> str | None:
    """The output of git `args` at `cwd`, decoded by `errors` (a path keeps bytes that are not UTF-8 with
    `surrogateescape`), or None where git cannot run or fails. It refuses once `GIT_WAIT` seconds pass, so no
    file a lane made (a FIFO a lane-written `include.path` names, in a clone under a project's `src/`) blocks
    a command (#141), and runs in a process group of its own, which never outlives the call
    (`process.group`)."""
    from steward.dispatch import GIT_WAIT  # which imports this module

    try:
        with process.group(
            ["git", *args], cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors=errors
        ) as child:
            try:
                out, _ = child.communicate(timeout=GIT_WAIT)
            except subprocess.TimeoutExpired:
                raise ProjectError(f"git {' '.join(args)} in {cwd} gave no answer in {GIT_WAIT} s") from None
    except OSError:
        return None
    return out if child.returncode == 0 else None
