"""Which project a command acts on: the registry in `projects.toml` and the resolution order of DESIGN §2."""

from __future__ import annotations

import itertools
import os
import re
import subprocess
import tomllib
from collections.abc import Mapping
from pathlib import Path

from steward import children, gitrun, safefiles, samefile
from steward.config import ConfigError, read
from steward.filesystem import listed
from steward.refusals import Refused

# The git remote forms GitHub hands out: git@github.com:o/r.git, ssh://git@github.com/o/r, https://github.com/o/r
GITHUB_REMOTE = re.compile(
    r"(?:git@github\.com:|(?:ssh|https)://(?:[^@/]+@)?github\.com/)([^/]+/[^/]+?)(?:\.git)?/?"
)


class ProjectError(Exception):
    """No project resolves, or the source that should name one does not."""


class Resolution:
    def __init__(self, root: Path, source: str) -> None:
        # whatever the source, a registered root that links to such a path too
        utf8(Path(samefile.real(root)))
        self.root = root
        self.source = source  # "--project", "STEWARD_PROJECT", "cwd" or "git remote"


def utf8(root: Path) -> Path:
    """`root`, refused when its path is not UTF-8: projects.toml and every lane's brief hold it as UTF-8 text,
    so such a root is refused before anything is written, rather than carried by its bytes through each. The
    refusal is inert on one line wherever it is printed: each byte that is not UTF-8 and each control
    character (`log.inert`) shows as its backslash escape."""
    from steward.log import inert  # which imports this module

    name = os.fsencode(root)  # its bytes, under any locale
    try:
        name.decode()
    except UnicodeDecodeError:
        raise ProjectError(
            f"{inert(name.decode(errors='backslashreplace'))} is not UTF-8, as a project root must be"
        ) from None
    return root


def registry_path(environ: Mapping[str, str]) -> Path:
    config_home = environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return Path(config_home) / "steward" / "projects.toml"


def registered(environ: Mapping[str, str]) -> list[Path]:
    """The project roots `steward init` registered on this machine. A link, a FIFO or any other file a lane
    planted at the registry's name refuses (`safefiles.planted`), as does a file with another name too
    (`safefiles.linked`), so no command hangs on it or reads through it."""
    path = registry_path(environ)
    try:
        data = tomllib.loads(safefiles.contents(path, whose="steward").decode())
    except FileNotFoundError:
        return []
    except OSError as error:  # planted's line names the path itself and keeps its parts (`refusals.parts`)
        raise ProjectError(f"{path}: {error}" if error.strerror else str(error)) from error
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise ProjectError(f"{path}: {error}") from error
    try:
        roots = [Path(entry["root"]) for entry in data.get("projects", [])]
    except (KeyError, TypeError):
        roots = None
    # a NUL, which TOML can escape, makes every path call raise ValueError
    if roots is None or any("\0" in str(root) for root in roots):
        raise ProjectError(f"{path}: not a list of [[projects]] tables, each with a root path")
    return roots


def register(root: Path, environ: Mapping[str, str]) -> bool:
    """Record `root` in the registry; False when it was already recorded, in any name for it
    (`samefile.same`), as an earlier steward recorded a root in the case it was given."""
    projects = registered(environ)
    if any(samefile.same(root, project) for project in projects):
        return False
    _write(environ, {*projects, root})
    return True


def unregister(root: Path, environ: Mapping[str, str]) -> bool:
    """Drop `root` from the registry, by its real path's text, as a root that moved away is no longer there to
    compare by identity; False when it was not recorded."""
    projects = registered(environ)
    if not (gone := {project for project in projects if samefile.real(project) == samefile.real(root)}):
        return False
    _write(environ, set(projects) - gone)
    return True


def _write(environ: Mapping[str, str], roots: set[Path]) -> None:
    path = registry_path(environ)
    lines = ["# Machine-local: the project roots `steward init` registered here.\n"]
    for project_root in sorted(roots):
        lines.append(f"\n[[projects]]\nroot = {_string(str(project_root))}\n")
    safefiles.replace(path, "".join(lines), top=path.parent)  # steward's config directory, which it makes


def _string(text: str) -> str:
    """A TOML basic string: backslash, quote and every control character escaped."""
    escaped = text.replace("\\", "\\\\").replace('"', '\\"')
    return '"' + re.sub(r"[\x00-\x1f\x7f]", lambda match: f"\\u{ord(match.group()):04x}", escaped) + '"'


CWD: Path | None = None  # the cwd `cli.main` read before its command's first step, for that command


def working_dir() -> Path:
    """The cwd: `CWD` while `cli.main` runs a command, else as getcwd reads it now. macOS's getcwd opens a
    descriptor, which the open-file limit refuses, so a refusal there would word only that (#425, #621)."""
    return CWD or Path.cwd()


def resolve(flag: str | None, environ: Mapping[str, str], cwd: Path) -> Resolution:
    """The first source that is present decides; a present source that names no project is an error."""
    for source, value in (("--project", flag), ("STEWARD_PROJECT", environ.get("STEWARD_PROJECT"))):
        if value:
            root = given(value, cwd)
            if not (root / "project.toml").is_file():
                raise ProjectError(f"{source} names {root}, which has no project.toml")
            return Resolution(root, source)
    for directory in (cwd, *cwd.parents):
        if (directory / "project.toml").is_file():
            return Resolution(stored(directory), "cwd")
    slug = remote_slug(cwd)
    if slug is None:
        raise ProjectError(
            f"no project: no --project or STEWARD_PROJECT, no project.toml at or above {cwd}, "
            "and no GitHub origin remote here; run it in a project's folder, or name one by --project"
        )
    roots: list[Path] = []
    for root in registered(environ):  # each root once, whatever names an earlier steward recorded it by
        if slug.lower() in _slugs(root) and not any(samefile.same(root, kept) for kept in roots):
            roots.append(root)
    if len(roots) > 1:  # one GitHub repo in several projects: the one whose clone this checkout belongs to
        common = _common_dir(cwd)
        owners = [
            root
            for root in roots
            if common
            and any(
                theirs and samefile.same(common, theirs)
                for theirs in map(_common_dir, (root / "src").glob("*"))
            )
        ]
        roots = owners if len(owners) == 1 else roots
    if len(roots) != 1:
        where = f"is a repo of {', '.join(map(str, roots))}" if roots else "is in no registered project"
        raise ProjectError(f"the origin remote's repo {slug} {where}; pass --project")
    return Resolution(stored(roots[0]), "git remote")


def given(value: str, cwd: Path) -> Path:
    """The path a flag or a variable names from `cwd` (`stored`). Each `..` it starts with goes up the text
    of the cwd, which is physical, so a cwd deeper than the system opens by name leads up to its root too
    (#853)."""
    parts = Path(os.path.expanduser(value)).parts
    ups = len(list(itertools.takewhile("..".__eq__, parts)))
    return stored(Path(os.path.normpath(cwd.joinpath(*parts[:ups])), *parts[ups:]))


def stored(path: Path) -> Path:
    """`path`'s real path (`samefile.real`), each directory named as the listing of the one above it holds it
    (`filesystem.listed`), down to the deepest that exists and can be listed, the rest as given. Steward
    compares paths by identity (`samefile.same`), but git and Orca are handed them as text (a lane's worktree,
    which its launch record keeps, and the plain backend's tmux server with it), as is the registry: so a
    root given in any case or normalization on a filesystem that folds them (macOS's APFS, a casefold ext4 or
    tmpfs) is handed on in one name, run after run. Never getcwd's, which a casefold ext4 takes from the case
    of a lookup, which a later one may change (#228)."""
    at = Path(samefile.real(path))
    named = Path(at.anchor)
    for index, part in enumerate(at.parts[1:], 1):
        try:
            entry = listed(named, part)
        except Refused:
            entry = None
        if entry is None:
            return Path(named, *at.parts[index:])
        named /= entry
    return named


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
    return Path(out.strip()) if out is not None else None


def remote_slug(cwd: Path) -> str | None:
    """The GitHub owner/name of the cwd's `origin` remote, or None outside a GitHub checkout: of its first URL
    as configured, which `insteadOf` may send elsewhere (`ssh.github.com:443`, a mirror), never the last one,
    which `git config --get` reads (a push mirror's). A byte of it that is not UTF-8 is replaced, so it names
    no registered repo."""
    urls = _git(cwd, "config", "-z", "--get-all", "remote.origin.url", errors="replace")
    match = GITHUB_REMOTE.fullmatch((urls or "").partition("\0")[0].strip())
    return match.group(1) if match else None


def _git(cwd: Path, *args: str, errors: str) -> str | None:
    """The output of git `args` at `cwd`, decoded by `errors` (a path keeps bytes that are not UTF-8 with
    `surrogateescape`), or None where git cannot run or fails. It refuses once `GIT_WAIT` seconds pass, so no
    file a lane made (a FIFO a lane-written `include.path` names, in a clone under a project's `src/`) blocks
    a command (#141), and runs in a process group of its own, which never outlives the call
    (`children.group`). Nor does it read such a file endless to its end: it takes at most the heap of every
    git of steward's (`gitrun.bounded`), past which it fails at once (#216). A git that cannot be set up
    refuses in one line too."""
    try:
        with children.group(
            ["git", *args],
            starting=gitrun.bounded,
            cwd=cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors=errors,
        ) as child:
            try:
                out, _ = child.communicate(timeout=gitrun.GIT_WAIT)
            except subprocess.TimeoutExpired:
                raise ProjectError(
                    f"git {' '.join(args)} in {cwd} gave no answer in {gitrun.GIT_WAIT} s"
                ) from None
    except OSError:
        return None
    except subprocess.SubprocessError as error:  # its start failed (`bounded`)
        raise ProjectError(f"git {' '.join(args)} could not be set up in {cwd}: {error}") from None
    return out if child.returncode == 0 else None
