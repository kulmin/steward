"""Which project a command acts on: the registry in `projects.toml` and the resolution order of DESIGN §2."""

from __future__ import annotations

import os
import re
import stat
import subprocess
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
        from steward.events import real  # which imports this module

        utf8(Path(real(self.root)))  # whatever the source, a registered root that links to such a path too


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
    planted at the registry's name refuses (`events.planted`), as does a file with another name too
    (`events.linked`), so no command hangs on it or reads through it. Each refusal's remedy, for every reader,
    leaves the registry listing every root again: steward makes a removed one anew with the root of the next
    `steward init` alone, so the step to list them comes with it (#421). A mode or a failing disk keeps the
    system's words, as no rewrite clears it, and a file with another name too keeps its copy's remedy, which
    keeps the roots."""
    from steward.dispatch import Marked, Planted
    from steward.events import Linked, contents  # which imports this module

    path, roots = registry_path(environ), "so it lists each project's root as `steward init` writes it"
    try:
        data = tomllib.loads(contents(path, whose="steward").decode())
    except FileNotFoundError:
        return []
    except OSError as error:  # planted's line names the path itself and keeps its parts (`dispatch.parts`)
        if error.errno is None and not isinstance(error, Linked):  # planted, whose remedy removes it
            step = f"{roots}, or run `steward init <root>` again for each"
            error = Planted(
                *Marked(error.args).then(
                    f"; steward makes it anew with the next init's root alone, so then write it {step}"
                )
            )
        raise ProjectError(f"{path}: {error}" if error.strerror else str(error)) from error
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise ProjectError(f"{path}: {error}; correct it, {roots}") from error
    try:
        listed = [Path(entry["root"]) for entry in data.get("projects", [])]
    except (KeyError, TypeError):
        listed = None
    # a NUL, which TOML can escape, makes every path call raise ValueError
    if listed is None or any("\0" in str(root) for root in listed):
        shape = "not a list of [[projects]] tables, each with a root path"
        raise ProjectError(f"{path}: {shape}; correct it, {roots}")
    return listed


def register(root: Path, environ: Mapping[str, str]) -> bool:
    """Record `root` in the registry; False when it was already recorded, in any name for it (`events.same`),
    as an earlier steward recorded a root in the case it was given; a root steward cannot stat is not `root`
    (`events.names`)."""
    from steward.events import names, replace  # which imports this module

    projects = registered(environ)
    if any(names(project, root) for project in projects):
        return False
    path = registry_path(environ)
    lines = ["# Machine-local: the project roots `steward init` registered here.\n"]
    for project_root in sorted({*projects, root}):
        lines.append(f"\n[[projects]]\nroot = {_string(str(project_root))}\n")
    replace(path, "".join(lines), top=path.parent)  # steward's config directory, which it makes
    return True


def _string(text: str) -> str:
    """A TOML basic string: backslash, quote and every control character escaped."""
    escaped = text.replace("\\", "\\\\").replace('"', '\\"')
    return '"' + re.sub(r"[\x00-\x1f\x7f]", lambda match: f"\\u{ord(match.group()):04x}", escaped) + '"'


def holds_project(directory: Path) -> bool:
    """Whether `directory` holds a project.toml file, by `events.exists`, which raises on one steward cannot
    look at, naming it, never read as none there (#421)."""
    from steward.events import exists  # which imports this module

    found = exists(directory / "project.toml")
    return found is not None and stat.S_ISREG(found.st_mode)


def resolve(flag: str | None, environ: Mapping[str, str], cwd: Path) -> Resolution:
    """The first source that is present decides; a present source that names no project is an error."""
    from steward.events import same  # which imports this module

    for source, value in (("--project", flag), ("STEWARD_PROJECT", environ.get("STEWARD_PROJECT"))):
        if value:
            root = stored(cwd / os.path.expanduser(value))
            if not holds_project(root):
                raise ProjectError(f"{source} names {root}, which has no project.toml")
            return Resolution(root, source)
    for directory in (cwd, *cwd.parents):
        if holds_project(directory):
            return Resolution(stored(directory), "cwd")
    slug = remote_slug(cwd)
    if slug is None:
        raise ProjectError(
            f"no project: no --project or STEWARD_PROJECT, no project.toml at or above {cwd}, "
            "and no GitHub origin remote here"
        )
    roots: list[Path] = []
    for root in registered(environ):  # each root once, whatever names an earlier steward recorded it by
        if slug.lower() in _slugs(root) and not any(same(root, kept) for kept in roots):
            roots.append(root)
    if len(roots) > 1:  # one GitHub repo in several projects: the one whose clone this checkout belongs to
        common = _common_dir(cwd)
        owners = [
            root
            for root in roots
            if common
            and any(theirs and same(common, theirs) for theirs in map(_common_dir, (root / "src").glob("*")))
        ]
        roots = owners if len(owners) == 1 else roots
    if len(roots) != 1:
        where = f"is a repo of {', '.join(map(str, roots))}" if roots else "is in no registered project"
        raise ProjectError(f"the origin remote's repo {slug} {where}; pass --project")
    return Resolution(stored(roots[0]), "git remote")


def stored(path: Path) -> Path:
    """`path`'s real path (`events.real`), each directory named as the listing of the one above it holds it
    (`dispatch.listed`), down to the deepest that exists and can be listed, the rest as given. Steward
    compares paths by identity (`events.same`), but git and Orca are handed them as text (a lane's worktree,
    which its launch record keeps, and the plain backend's tmux server with it), as is the registry: so a
    root given in any case or normalization on a filesystem that folds them (macOS's APFS, a casefold ext4 or
    tmpfs) is handed on in one name, run after run. Never getcwd's, which a casefold ext4 takes from the case
    of a lookup, which a later one may change (#228)."""
    from steward.dispatch import Refused, listed  # which imports this module
    from steward.events import real

    at = Path(real(path))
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
    (`process.group`). Nor does it read such a file endless to its end: it takes at most the heap of every
    git of steward's (`dispatch.bounded`), past which it fails at once (#216). A git that cannot be set up
    refuses in one line too."""
    from steward.dispatch import GIT_WAIT, bounded  # which imports this module

    try:
        with process.group(
            ["git", *args],
            starting=bounded,
            cwd=cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors=errors,
        ) as child:
            try:
                out, _ = child.communicate(timeout=GIT_WAIT)
            except subprocess.TimeoutExpired:
                raise ProjectError(f"git {' '.join(args)} in {cwd} gave no answer in {GIT_WAIT} s") from None
    except OSError:
        return None
    except subprocess.SubprocessError as error:  # its start failed (`bounded`)
        raise ProjectError(f"git {' '.join(args)} could not be set up in {cwd}: {error}") from None
    return out if child.returncode == 0 else None
