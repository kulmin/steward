"""Syncthing: what steward's own rules sync of a project (`excluded`, DESIGN §6.3), whether a folder syncs a
path, read from the `.stfolder` markers and the `.stignore` files, and its REST API (`rest`), the one way
steward asks Syncthing anything (DESIGN §6.6)."""

from __future__ import annotations

import http.client
import ipaddress
import json
import os
import ssl
import sys
import urllib.parse
import xml.etree.ElementTree as ElementTree
from collections.abc import Collection, Mapping
from pathlib import Path, PurePosixPath

from steward import events
from steward.dispatch import Marked, Refusal, Written

WILDCARDS = frozenset("*?[]{}\\")
TIMEOUT = 5.0  # seconds a REST call may take, so a Syncthing that hangs never hangs steward
# A GUI that listens on every address is asked at its loopback one
UNSPECIFIED = {"0.0.0.0": "127.0.0.1", "::": "::1", "": "127.0.0.1"}
# §6.3's whole-tree exclusions, which `.stignore` writes first: each name at any depth (`(?d)**/<name>`), and
# each file that ends in a suffix (`**/*<suffix>`)
TREE = (
    "node_modules",
    "dist",
    ".turbo",
    ".angular",
    ".nx",
    "coverage",
    ".pnpm-store",
    "target",
    ".venv",
    "__pycache__",
)
SUFFIXES = (".db-wal", ".db-shm")
# The dot-name beside `src/<name>` that a repo's clone is made in, then renamed to it (`resume._cloned`), and
# the one at the root that its local repository is made in, then renamed to `.git` (`init._repository`)
STAGING, ROOT_STAGING = ".{}.clone", ".git.partial"
GO_LOWER = {0x130: "i"}  # where Go's `unicode.ToLower` lowers a character other than `str.lower` does alone


def excluded(path: PurePosixPath, repos: Collection[str]) -> bool:
    """Whether steward's own sync rules (DESIGN §6.3) keep `path`, relative to a project's root whose
    `[[repos]]` are named `repos`, out of Syncthing: a whole-tree exclusion (`TREE`, `SUFFIXES`), or the
    project's block, its `local`, each repo's clone under `src/` and the name it is made in (`STAGING`), the
    name the root's repository is made in (`ROOT_STAGING`), and every `.git`, the root's own included. The one
    definition of what steward syncs: `.stignore`'s generation writes it as lines, and handoff needs each file
    it leaves (§6.6 step 6). Each name is compared as Syncthing's matcher compares it (`folded`): steward's
    own are lowercase, so the path's and the repos' alone are folded."""
    parts = [folded(part) for part in path.parts]
    return (
        not {".git", *TREE}.isdisjoint(parts)
        or folded(path.name).endswith(SUFFIXES)
        or parts[:1] in (["local"], [ROOT_STAGING])
        or (len(parts) > 1 and parts[0] == "src" and parts[1] in {folded(name) for name in _clones(repos)})
    )


def needed(path: PurePosixPath, repos: Collection[str]) -> bool:
    """Whether the next machine needs `path`, relative to a project's root whose `[[repos]]` are named
    `repos`: what steward's own sync rules leave to Syncthing (`excluded`, at each level of it, as a pattern
    that matches a directory ignores all below it), but what steward never reads: a name that starts with a
    dot (a .DS_Store, steward's staging files, Syncthing's own; `init` writes the root's .gitignore anew) and
    a Syncthing conflict copy (`<name>.sync-conflict-…`, which doctor asks the owner to merge). The one
    definition of the needed set: handoff needs each such file of the root (§6.6 step 6), and resume each that
    Syncthing has yet to bring (step 2)."""
    parts = path.parts
    return ".sync-conflict-" not in path.name and not any(
        part[0] == "." or excluded(PurePosixPath(*parts[: at + 1]), repos) for at, part in enumerate(parts)
    )


def ignores(blocks: Mapping[PurePosixPath, Collection[str]], others: Collection[PurePosixPath]) -> str:
    """Steward's block of `~/Projects/.stignore`, as §6.3 generates it from `excluded`'s rules, which resume
    writes between its marker lines (`resume._ignored`): the whole-tree exclusions first,
    every `.git` among them, then each project's block (`blocks`: its path under ~/Projects and the names of
    its repos), its root's `.git` and the name it is made in, its listed clones under `src/`, each beside the
    name it is made in, and its `local`, then each other checkout under ~/Projects whole (`others`). It has no
    `!` include, so nothing comes back into what an exclusion drops. Each name is written literally, each
    character Syncthing reads as a pattern's escaped."""
    lines = [
        "// 1. whole-tree exclusions, all before any `!` line",
        *(f"(?d)**/{name}" for name in TREE),
        "**/.git",
        *(f"**/*{suffix}" for suffix in SUFFIXES),
        "// 2. each project's block",
    ]
    lines += map(_literal, blocked(blocks))
    lines += ["// 3. each other git checkout under ~/Projects, whole", *map(_literal, sorted(others))]
    return "\n".join(lines) + "\n"


def blocked(blocks: Mapping[PurePosixPath, Collection[str]]) -> list[PurePosixPath]:
    """What each project's block excludes (`blocks`: its path under ~/Projects and the names of its repos),
    project by project: its root's `.git` and the name it is made in, its listed clones under `src/`, each
    beside the name it is made in, and its `local`. A repo's name is config.NAME's, so no `/` among them."""
    return [
        path / name
        for path, repos in sorted(blocks.items())
        for name in (".git", ROOT_STAGING, *(f"src/{clone}" for clone in _clones(sorted(repos))), "local")
    ]


def _clones(repos: Collection[str]) -> list[str]:
    """The names under `src/` that `repos`' clones take: each repo's, then the one it is made in."""
    return [name for repo in repos for name in (repo, STAGING.format(repo))]


def _literal(path: PurePosixPath) -> str:
    """`path` as an anchored `.stignore` pattern that matches it alone: `/` before each of its names, each
    character Syncthing reads as a pattern's (`WILDCARDS`) escaped by a backslash, as it reads one on every
    platform but Windows; the folder's own top, with no name, as nothing, so a project there has `/local`,
    never `/./local`, which matches nothing. A name with a line break the caller refuses first
    (`resume._scan`)."""
    anchored = "".join(f"/{name}" for name in path.parts)
    return "".join(f"\\{char}" if char in WILDCARDS else char for char in anchored)


def folded(name: str, fold: bool = False) -> str:
    """`name` as Syncthing's matcher compares a pattern and a path: lowercased for a `(?i)` pattern (`fold`)
    and for every pattern on macOS, where they are always case-insensitive (stignore(5)); else as it is, as on
    Linux. The one case rule of each comparison steward makes of whether Syncthing carries a path. Lowered as
    Go's `strings.ToLower` lowers it, each character alone, by its one-character mapping: so with no final
    sigma, which `str.lower` writes at a word's end, and U+0130 to `i` (`GO_LOWER`), the one character
    `str.lower` lowers to two."""
    if fold or sys.platform == "darwin":
        return "".join(char.lower() for char in name.translate(GO_LOWER))
    return name


class Unreachable(Refusal):
    """Syncthing cannot be asked: its config.xml is not found or not read, its GUI listens on no loopback
    address, or it does not answer as its REST API does."""


def _config_file(environ: Mapping[str, str]) -> Path | None:
    """Syncthing's own config.xml, found as Syncthing finds it by default (lib/locations,
    `darwinConfigDataDir` and `unixConfigDir`, at v2.1.7, d6d0181, as at v1.27.0 and main): on macOS in
    `~/Library/Application Support/Syncthing`; on Linux in `$XDG_CONFIG_HOME/syncthing` when that is set, then
    `~/.config/syncthing` (where an install before 1.27 keeps it), each only when it holds one, else in
    `$XDG_STATE_HOME/syncthing` when that is an absolute path, else in `~/.local/state/syncthing`. Each is
    cleaned as Go's `filepath.Join` cleans it, lexically (`os.path.normpath`), so a `..` drops the name before
    it whether that is there or a link, and looked at by lstat, as Syncthing does, so a link to nothing is the
    one found, and reading it refuses. Only one not there is passed by: one steward cannot look at refuses,
    naming its path and cause, so an older config.xml beyond it is never asked in its place (DESIGN §6.6)."""
    home = Path(environ.get("HOME") or Path.home())
    if sys.platform == "darwin":
        found = [home / "Library" / "Application Support" / "Syncthing"]
    else:
        config, state = environ.get("XDG_CONFIG_HOME"), Path(environ.get("XDG_STATE_HOME", ""))
        found = [Path(config, "syncthing")] if config else []
        state = state if state.is_absolute() else home / ".local" / "state"
        found += [home / ".config" / "syncthing", state / "syncthing"]
    for file in (Path(os.path.normpath(folder / "config.xml")) for folder in found):
        try:
            file.lstat()
        except FileNotFoundError:
            continue
        except OSError as error:
            raise Unreachable(
                f"steward cannot look at {error.filename} ({error.strerror}), so it cannot tell which "
                "config.xml Syncthing keeps; make it readable by you"
            ) from None
        return file
    return None


def rest(
    environ: Mapping[str, str],
    path: str,
    *,
    post: bool = False,
    timeout: float = TIMEOUT,
    **query: str,
) -> object:
    """What Syncthing's REST API answers to `path` with `query`, as JSON (None for an empty answer). The API
    key is read from config.xml for this call alone and sent only to a loopback address, never printed,
    logged or put in argv; a GUI that listens on any other address refuses, naming it. Unreachable for
    whatever stops the call, within `timeout`."""
    file = _config_file(environ)
    if file is None:
        raise Unreachable("Syncthing's config.xml is not found, so steward cannot ask Syncthing")
    try:
        gui = ElementTree.parse(file).getroot().find("gui")
        address, key = gui.findtext("address", "").strip(), gui.findtext("apikey", "").strip()
        tls = gui.get("tls") == "true"
    except (OSError, ElementTree.ParseError, AttributeError) as error:
        cannot = Marked((f"steward cannot read Syncthing's {file}",))
        raise Unreachable(*cannot.marked("The system said", Written(str(error)))) from None
    host, _, port = address.rpartition(":")
    host = UNSPECIFIED.get(host.strip("[]"), host.strip("[]"))
    try:
        loopback = host == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = False
    if not (loopback and port.isdigit() and key):
        refused = Marked(
            ("Syncthing's GUI address is no loopback address with an API key, so steward sends it no key",)
        )
        raise Unreachable(*refused.marked("Its address", Written(address)))
    if tls:  # Syncthing's own certificate, self-signed, on a loopback address
        connection = http.client.HTTPSConnection(
            host, int(port), timeout=timeout, context=ssl._create_unverified_context()
        )
    else:
        connection = http.client.HTTPConnection(host, int(port), timeout=timeout)
    called = f"{'POST' if post else 'GET'} {path}"
    try:
        target = f"{path}?{urllib.parse.urlencode(query)}" if query else path
        connection.request("POST" if post else "GET", target, headers={"X-API-Key": key})
        answer = connection.getresponse()
        body = answer.read()
    except (OSError, http.client.HTTPException) as error:
        silent = Marked((f"Syncthing does not answer {called}",))
        raise Unreachable(*silent.marked("The system said", Written(str(error)))) from None
    finally:
        connection.close()
    if answer.status != 200:
        said = Written(body.decode(errors="replace").strip())
        raise Unreachable(
            *Marked((f"Syncthing answered {called} with HTTP {answer.status}",)).marked("It said", said)
        )
    try:
        return json.loads(body) if body.strip() else None
    except ValueError:
        raise Unreachable(f"Syncthing answered {called} with no JSON") from None


def synced(path: Path) -> bool:
    """True unless every Syncthing folder holding `path` provably ignores it.

    A folder's root holds a `.stfolder` marker. Proof is deliberately narrow: a literal `/a/b` line naming
    `path` or one of its ancestors, or a literal single-name line matching one of its components, and no `!`
    include that could reach back into it. Anything this reader cannot prove (wildcards, `#include`) counts
    as synced, so a doubtful path is treated as one that may already have a `project.toml` on its way.
    """
    for folder in (path, *path.parents):
        if (folder / ".stfolder").exists() and not _ignored(folder, path.relative_to(folder).parts):
            return True
    return False


def _ignored(folder: Path, parts: tuple[str, ...]) -> bool:
    try:
        # Through a link, as Syncthing reads it; one under `local/` a lane may have made, so never blocking
        lines = events.contents(folder / ".stignore", follow=True).decode().splitlines()
    except (OSError, UnicodeDecodeError):
        return False
    excluded = False
    for line in lines:
        line = line.strip()
        if not line or line.startswith("//"):
            continue
        if line.startswith("#include"):
            return False
        pattern, include, fold = _strip_prefixes(line)
        if include:
            if _may_reach(pattern, parts, fold):
                return False
        elif _excludes(pattern, parts, fold):
            excluded = True
    return excluded


def decides(lines: list[str], parts: tuple[str, ...]) -> tuple[int, bool] | None:
    """The line of `lines`, a `.stignore`'s, that decides `parts`, a path relative to its folder, by its
    index, as Syncthing's first matching pattern decides a path, and whether it provably ignores it: a literal
    exclusion of it or an ancestor does; an include that could reach it, or an `#include`, which this reader
    does not follow, makes it unprovable, so it counts as synced. None where no line decides it: synced. The
    same patterns `synced` reads, by the rule Syncthing applies, where `synced` asks for more: no include at
    all that could reach the path."""
    for at, line in enumerate(lines):
        line = line.strip()
        if not line or line.startswith("//"):
            continue
        if line.startswith("#include"):
            return at, False
        pattern, include, fold = _strip_prefixes(line)
        if include:
            if _may_reach(pattern, parts, fold):
                return at, False
        elif _excludes(pattern, parts, fold):
            return at, True
    return None


def _strip_prefixes(pattern: str) -> tuple[str, bool, bool]:
    """The pattern bare of its `!`, `(?i)` and `(?d)` prefixes, which Syncthing takes once each, any order."""
    seen: set[str] = set()
    while prefix := next((p for p in ("!", "(?i)", "(?d)") if p not in seen and pattern.startswith(p)), ""):
        seen.add(prefix)
        pattern = pattern.removeprefix(prefix)
    return pattern, "!" in seen, "(?i)" in seen


def _excludes(pattern: str, parts: tuple[str, ...], fold: bool) -> bool:
    if WILDCARDS & set(pattern):
        return False
    pattern, parts = folded(pattern, fold), tuple(folded(part, fold) for part in parts)
    if pattern.startswith("/"):
        names = tuple(pattern.strip("/").split("/"))
        return parts[: len(names)] == names
    return "/" not in pattern and pattern in parts


def _may_reach(pattern: str, parts: tuple[str, ...], fold: bool) -> bool:
    """Whether an include could re-include `parts`, an ancestor of it, or something below it."""
    if not pattern.startswith("/"):
        return True
    literal = []
    for name in pattern.strip("/").split("/"):
        if WILDCARDS & set(name):
            break
        literal.append(folded(name, fold))
    names = [folded(part, fold) for part in parts]
    shorter = min(len(literal), len(names))
    return literal[:shorter] == names[:shorter]
