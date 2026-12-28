"""Steward's own sync rules (DESIGN §6.3): `~/Projects`, the Syncthing folder that holds every project
(`projects`), what of a project's root they keep out of the sync (`excluded`, and `blocked` by its path
there, as the disk spells it, `spelled`), what of it the next machine needs (`needed`), and Syncthing's own
names, its conflict copies among them (`own`, `original`)."""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping
from pathlib import Path, PurePosixPath

from steward import filesystem, ignorefile, samefile
from steward.refusals import Marked, Written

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
# The dot-name beside `src/<name>` that a repo's clone is made in, then renamed to it (`repositories.clone`),
# and the one at the root that its local repository is made in, then renamed to `.git`
# (`repositories.make_root`)
STAGING, ROOT_STAGING = ".{}.clone", ".git.partial"
# The one name Syncthing gives a conflict copy of `<stem><ext>` (`conflictName`, v2.1.7): the date and time it
# made it, the 7 base32 characters of the device that wrote the other version, and Go's `filepath.Ext`, which
# is empty or one dot and no other; `[0-9]`, as Python's `\d` takes other scripts' digits too
CONFLICT = re.compile(r"(?s)(?P<stem>.*)\.sync-conflict-[0-9]{8}-[0-9]{6}-[A-Z2-7]{7}(?P<ext>(?:\.[^.]*)?)")


def excluded(path: PurePosixPath, repos: Collection[str]) -> bool:
    """Whether steward's own sync rules (DESIGN §6.3) keep `path`, relative to a project's root whose
    `[[repos]]` are named `repos`, out of Syncthing: a whole-tree exclusion (`TREE`, `SUFFIXES`), or the
    project's block, its `local`, each repo's clone under `src/` and the name it is made in (`STAGING`), the
    name the root's repository is made in (`ROOT_STAGING`), and every `.git`, the root's own included. The one
    definition of what steward syncs: `.stignore`'s generation writes it as lines, and handoff needs each file
    it leaves (§6.6 step 6). Each name is compared as Syncthing's matcher compares it (`ignorefile.folded`):
    steward's own are lowercase, so the path's and the repos' alone are folded."""
    parts = [ignorefile.folded(part) for part in path.parts]
    return (
        not {".git", *TREE}.isdisjoint(parts)
        or ignorefile.folded(path.name).endswith(SUFFIXES)
        or parts[:1] in (["local"], [ROOT_STAGING])
        or (
            len(parts) > 1
            and parts[0] == "src"
            and parts[1] in {ignorefile.folded(name) for name in _clones(repos)}
        )
    )


def needed(path: PurePosixPath, repos: Collection[str]) -> bool:
    """Whether the next machine needs `path`, relative to a project's root whose `[[repos]]` are named
    `repos`: what steward's own sync rules leave to Syncthing (`excluded`, at each level of it, as a pattern
    that matches a directory ignores all below it), but what steward never reads: a name that starts with a
    dot (a .DS_Store, steward's staging files; `init` writes the root's .gitignore anew) and Syncthing's own
    (`own`). The one definition of the needed set: handoff needs each such file of the root (§6.6 step 6),
    and resume each that Syncthing has yet to bring (step 2). `excluded` at each level is `excluded` of the
    whole path and each name's suffix, so a check costs the path's depth, not its square."""
    return not excluded(path, repos) and not any(
        part[0] == "." or own(part) or ignorefile.folded(part).endswith(SUFFIXES) for part in path.parts
    )


def copied(path: PurePosixPath, repos: Collection[str]) -> bool:
    """Whether `path`, relative to a project's root whose `[[repos]]` are named `repos`, is a conflict copy
    (`original`) that syncs (`excluded`): the one test of resume's refusal, over all that syncs of the root,
    and of doctor's, its FAIL over the log, whose copies no view reads (#496), and its WARN over memory."""
    return original(path.name) is not None and not excluded(path, repos)


def original(name: str) -> str | None:
    """The name of the file that `name` is Syncthing's conflict copy of, or None when it is no conflict copy
    (`CONFLICT`): the one test of a conflict copy, whatever else holds `.sync-conflict-` in its name."""
    match = CONFLICT.fullmatch(name)
    return match["stem"] + match["ext"] if match else None


def merge(copy: Path) -> Marked:
    """The step for a conflict copy (`copied`), in the words resume's refusal and doctor's FAIL share."""
    two = "a Syncthing conflict copy is there, as two machines wrote one file; merge it into that file"
    return Marked((f"{two}, then remove the copy",)).marked("The copy", Written(str(copy)))


def own(name: str) -> bool:
    """Whether `name` is one of Syncthing's own, which steward never takes for a project or a file the next
    machine needs: the folder's marker (`.stfolder`), its versions (`.stversions`, which keeps each old copy
    under its own names, a project.toml too), a conflict copy (`original`, which resume refuses until the
    owner merges it) and a file a pull writes before its rename (`.syncthing.<name>.tmp`). The one
    definition of Syncthing's names, which the needed set (`needed`) and resume's scan of ~/Projects read."""
    return (
        name in (".stfolder", ".stversions")
        or original(name) is not None
        or (name.startswith(".syncthing.") and name.endswith(".tmp"))
    )


def blocked(top: Path, blocks: Mapping[PurePosixPath, Collection[str]]) -> list[PurePosixPath]:
    """What each project's block excludes (`blocks`: its path under `top`, ~/Projects, and the names of its
    repos), project by project, each as the disk spells it (`spelled`): its root's `.git` and the name it is
    made in, its listed clones under `src/`, each beside the name it is made in, and its `local`. A repo's
    name is config.NAME's, so no `/` among them."""
    return [
        spelled(top, path / name)
        for path, repos in sorted(blocks.items())
        for name in (".git", ROOT_STAGING, *(f"src/{clone}" for clone in _clones(sorted(repos))), "local")
    ]


def spelled(top: Path, at: PurePosixPath) -> PurePosixPath:
    """The path `at` under `top` as the disk spells it (`filesystem.spelled`), as given where nothing is
    there: the one spelling steward's block has a path in. A disk that folds case opens a folder by another
    spelling too, so only the disk tells whether two are one folder, never their text (#894)."""
    return PurePosixPath(filesystem.spelled(top, at.parts).relative_to(top))


def _clones(repos: Collection[str]) -> list[str]:
    """The names under `src/` that `repos`' clones take: each repo's, then the one it is made in."""
    return [name for repo in repos for name in (repo, STAGING.format(repo))]


def projects(environ: Mapping[str, str]) -> Path:
    """`~/Projects`, the Syncthing folder that holds every project (DESIGN §6.1)."""
    return Path(environ.get("HOME") or Path.home()) / "Projects"


def under(projects: Path, path: Path) -> Path:
    """`path`, `projects` or below it, by its path under `projects`, as the walk names each directory."""
    real = Path(samefile.real(path))
    return projects / real.relative_to(
        next(up for up in (real, *real.parents) if samefile.same(up, projects))
    )
