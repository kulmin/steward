"""The link check: why a git of steward's, or a removal by name, would follow a link a lane made out of the
repository and the lane's tree (#183, #187), in steward's own git directory and the shared repository it
links to (`planted`) or at and in a lane's tree and git directory (`followed`), each walk within its bounds
(`walked`)."""

from __future__ import annotations

import errno
import itertools
import os
from collections.abc import Sequence
from pathlib import Path

from steward import dispatch, filesystem, safefiles, samefile
from steward.refusals import Denied, Marked, Written, restorable

# What steward's own git common directory for a repository (`owngit.own_common`) links to in the shared one:
# all a git reads there but its config and `info`, of which only `info/exclude` is linked, so git ignores what
# the lane's git does; a lane can write it, so a retire counts what only it ignores as work
# (`changes.changed`). Never its hooks nor `info/attributes`.
LINKED = "HEAD refs packed-refs reftable objects logs shallow worktrees info/exclude"
# The link check's bound on the entries it reads of a lane's git directory (`followed`), before every git of
# steward's there, a watcher tick's too: 130 ms of reading in the worst run measured, on a loaded host
# (DESIGN). A tree's git directory holds its HEAD, index, logs, its own refs and a rebase's or bisect's
# state, some dozens of entries, and each checked-out submodule's git directory, a clone's some dozens more
# (`submodules.checked_out`).
GIT_DIR_ENTRIES = 10_000
# The link check's bound on depth (`followed`), as a path's length below the git directory: so at most 2,048
# levels. No path git opens is that long (PATH_MAX, 4,096 bytes, is the longest any lookup by name takes),
# and no real tree's or git directory's comes near it.
DEEPEST = 4096
# And its remedy, in words (DESIGN): what lies that deep, no git made.
DEEP_FIX = (
    ": git makes and opens no path that long, so once no lane is live, deleting what lies that deep below it "
    "loses nothing git reads"
)
# What every link refusal says steward itself does about a link it found, or one a directory may hide, never
# what stays: a removal by name, as Orca's, may have deleted through it already (#269), and steward's own
# looks may read through one swapped in before they find it, but delete nothing through one (#277).
FOUND = ", and steward deletes nothing through it"
HIDDEN = ", so it may hide a link, and steward touches nothing through one"
# What of the shared repository every git of steward's reads, through a link too, and a sandboxed lane writes
# (`lanetree.git_dirs`): its loose refs, its reftable and its objects, where a lane may make a link
# (`planted`, #216) or take a bit off what git reads (`bitcheck.unreadable_store`, #104).
STORE = ("refs", "reftable", "objects")
# And what of it a start's gits read and write: the store, and the reflogs `worktree add -b` appends to,
# walked for a bit a lane took off only once one of them failed (`startchecks.denied`, #313).
STARTED = (*STORE, "logs")
# And all of it a Codex lane writes, which cannot write its config (`lanetree.git_dirs`): those, its LFS
# objects and each tree's own git directory.
GIT_WRITTEN = (*STARTED, "lfs", "worktrees")
# The link check's bound on the entries it reads of each: one per loose ref and loose object, some thousands
# in a repository nobody packs, at about 1 µs each (DESIGN).
STORE_ENTRIES = 100_000


def planted(source: Path, *refs: tuple[str, ...], registrations: bool = False) -> tuple[str, ...] | None:
    """Why a git of steward's in the source checkout `source` (`<root>/src/<repo>`), or against steward's own
    common directory for it (`owngit.own_common`), would write or read through a link a lane made (#187,
    #194), as a refusal's parts, or None. Below the owner's `local/` and `src/<repo>`, trusted as they resolve
    now (a retire holds the source to its start's, `followed`): a link at `local/git`, `local/git/<repo>`, its
    `config` or `info`, or at the source's `.git`; a `.git` steward cannot read as git does (`real_common`);
    one of steward's links there (`LINKED`) leading elsewhere than into the common directory that `.git`, or
    the `.git` file and its `commondir`, lead to, or all of them, as once the repository moved; or a link,
    looked for from / down, on the way to or at what of it steward's links lead to, its `config`, or the
    reflog of each of `refs` (`logs/<ref>`, each as its parts, which the git writes), which git appends to
    through one; a link anywhere in what every git of its reads and writes (`STORE`), a loose ref or object, a
    pack, a table, a directory of them, or an `alternates` file, which names other object stores (#216), each
    refusal with its remedy; and, for a git that reads every tree's registration (`registrations`: a fetch,
    `worktree list`, `worktree add` and `worktree remove` read each one's HEAD, gitdir, rebase and bisect
    state; what is no directory there, git ignores), a link in one; or a `commondir` in a registration that
    leads, as git reads it (`_commondir`), elsewhere than to the common directory or through a link, whose
    refs that tree's HEAD would resolve in, each walk within its bounds (`walked`). Each path read from a
    link or `.git` is `Written`, and each a lane's names chose, or a link's target, goes behind a marker of
    its own (`Marked`, #318). Before steward's links are made, only the first. Never raises, on any input
    and any Python: whatever its body raises, from any helper, is its one line, the exception's class and
    message `Written`, while KeyboardInterrupt and SystemExit, no `Exception`, still stop steward."""
    try:
        own = source.parent.parent / "local" / "git" / source.name
        for path in (own.parent, own, own / "config", own / "info", source / ".git"):
            if os.path.islink(path):
                return (f"{path} is a link{FOUND}",)
        if not os.path.lexists(own):
            return None
        try:
            common = real_common(source)
        except OSError as error:
            return (f"{source / '.git'} cannot be read as git reads it ({error.strerror})",)
        try:
            led = {name: os.readlink(own / name) for name in LINKED.split()}
        except OSError as error:
            return (f"{error.filename} is not the link steward made ({error.strerror})",)
        # each leads to its own name in the common directory, a link there left to the walk below: not through
        # a link on the way, as a lane swaps one in at src/<repo>, nor to another link that leads there
        # a link once on the way to each directory they lead into, nearly all into one (#416), and as text, as
        # each git of steward's pays for this check, whose cost was mostly its `Path`s (#591)
        ends = {name: os.path.split(os.path.join(own, to)) for name, to in led.items()}
        through = {parent: linked([parent]) for parent in {parent for parent, _ in ends.values()}}
        wrong = []
        for name, (parent, last) in ends.items():
            beside, its = os.path.split(os.path.join(common, name))
            if through[parent] or last != its or not samefile.same(parent, beside):
                wrong.append(name)
        if len(wrong) == len(led):
            moved = (
                f"{source / '.git'} leads elsewhere than the links of {own} do: if its owner moved it, check "
                f"that no lane of {source.name} is live and that no directory above {own}, from / down, is a "
                f"link, then delete {own} with all it holds, a link there alone, never what it leads to; "
                "steward makes it again"
            )
            return Marked((moved,)).marked("It leads to", Written(common))
        if wrong:
            astray = f"{own / wrong[0]} leads elsewhere than where {source / '.git'} leads"
            return Marked((astray,)).marked("It leads to", Written(led[wrong[0]]))
        paths = [f"{common}/{name}" for name in (*LINKED.split(), "config")]
        paths += [f"{common}/logs/{''.join(ref)}" for ref in refs]
        on = dict.fromkeys(up for path in paths for up in downto(path))
        if link := next(filter(os.path.islink, on), None):
            # its path, a ref's reflog, a name origin or the owner chose: behind its marker (#318)
            return Marked((Written(common), f" holds a link{FOUND}")).marked("The link", Written(link))
        packed = (  # each remedy in steward's own text alone, in words (DESIGN)
            ": git's maintenance packs loose objects and refs, which steward turns off for its gits and "
            f"every lane's; once no lane of {source.name} is live, check that nothing below refs, reftable "
            f"and objects of the repository {source} uses is a link, then pack its loose objects and refs, "
            "which brings all git made there back under the bound"
        )
        for name in STORE:
            if cause := walked(Written(f"{common}/{name}"), STORE_ENTRIES, packed):
                return cause
        if os.path.lexists(alternates := f"{common}/objects/info/alternates"):
            return (  # whoever made it: once a git wrote there, what it found through it is not copied in
                Written(alternates),
                f" names other object stores, so steward uses none: check that no lane of {source.name} is "
                f"live and that objects and objects/info of the repository {source} uses are no links, then, "
                "whoever made it, copy every object it borrows from them into that repository, as a full "
                "repack does, before deleting objects/info/alternates there, or the repository is left "
                "without them",
            )
        if not registrations:
            return None
        registered = Written(f"{common}/worktrees")  # where a step names any tree's registration
        try:
            with os.scandir(registered) as listing:  # what is no directory, git ignores
                held = [
                    (entry.path, entry.is_symlink())
                    for entry in listing
                    if entry.is_symlink() or entry.is_dir(follow_symlinks=False)
                ]
        except (FileNotFoundError, NotADirectoryError):  # no tree left, which git deletes it for
            held = []
        except OSError as error:
            if restorable(error):
                return Denied((registered, f" cannot be read ({error.strerror}){HIDDEN}"), registered)
            return (registered, f" cannot be read ({error.strerror}){HIDDEN}")
        for registration, link in held:
            if link:
                return Marked((registered, f" holds a link{FOUND}")).marked("The link", Written(registration))
            # its name, any tree's, as not steward's: a step names their directory, never it
            if cause := walked(Written(registration), restored=registered):
                return cause
            commondir = Written(os.path.join(registration, "commondir"))
            of_tree = ("the commondir of a tree's registration in ", registered)
            try:  # the ref store git resolves that tree's HEAD in, as git reads it
                led = _commondir(registration)
            except OSError as error:
                why = f" cannot be read as git reads it ({error.strerror})"
                if restorable(error):
                    return Denied((*of_tree, why), registered, "The file", commondir)
                return Marked((*of_tree, why)).marked("The file", commondir)
            if led is None:  # git then takes the registration itself, just walked, for it
                continue
            if link := next(filter(os.path.islink, downto(str(led))), None):
                through = Marked((*of_tree, f" leads through a link{FOUND}")).marked("The file", commondir)
                return through.marked("The link", Written(link))
            if not samefile.same(led, common):
                elsewhere = (
                    " leads to another common directory than the repository's, so steward uses nothing there"
                )
                return Marked((*of_tree, elsewhere)).marked("The file", commondir)
        return None
    except Exception as error:  # from any helper, on any input and any Python: one line, never a traceback
        told = f"steward cannot tell whether a link is in {source}'s git, so it touches nothing through one"
        return Marked((told,)).marked("The error", Written(f"{type(error).__name__}: {error}"))


def real_common(source: Path) -> str:
    """The real path of the common directory of the checkout `source`, found as git finds it: its `.git`
    directory, or the git directory a `.git` file names (`gitdir: `), relative to `source` or not, and the one
    that one's `commondir` names, relative to it or not, if it has one (a linked worktree's). Raises
    OSError, also for a path either names that git cannot use, empty or longer than PATH_MAX."""

    dot = source / ".git"
    if os.path.isdir(dot):  # not `Path.is_dir`, which raises on Python 3.11 on a path it cannot search
        return os.path.realpath(dot)
    named = safefiles.contents(dot).rstrip(b"\r\n")
    if not named.startswith(b"gitdir: "):
        raise OSError(errno.EINVAL, "it names no git directory")
    gitdir = os.path.join(source, _usable(named.removeprefix(b"gitdir: "), "the git directory it names"))
    return os.path.realpath(_commondir(gitdir) or gitdir)


def _commondir(gitdir: str) -> Path | None:
    """The common directory the `commondir` of the git directory `gitdir` names, as git reads it: its trailing
    line ends dropped, relative to `gitdir` or not, unresolved; or None when it has none. Raises OSError, also
    for one git cannot use (`_usable`)."""
    try:
        named = safefiles.contents(Path(gitdir, "commondir"), follow=True).rstrip(b"\r\n")
    except FileNotFoundError:
        return None
    return Path(gitdir, _usable(named, "the commondir there"))


def _usable(value: bytes, what: str) -> str:
    """The path `value` that the file `what` names, refused (OSError) when git cannot use it: empty or longer
    than PATH_MAX."""
    wrong = {
        "is empty": not value,
        "is over 4,096 bytes": len(value) > 4096,  # PATH_MAX
    }
    if why := next((why for why, held in wrong.items() if held), None):
        raise OSError(errno.EINVAL, f"{what} {why}")
    return os.fsdecode(value)


def followed(launch: dict, registrations: bool = False) -> tuple[str, ...] | None:
    """Why a git of steward's, or a removal of the lane's tree by name, would follow a link out of the
    repository and the tree (#176, #183), as a refusal's parts, which name no follower, only what steward
    does (`FOUND`, `HIDDEN`, #277), or None: a link at the tree or its git directory, or at a directory above
    either, looked for from / down, one component at a time, so none is read through, or the tree's recorded
    path leading elsewhere than at its start, through a link of the owner's there then; or a link inside its
    git directory, which a sandboxed lane writes (`lanetree.git_dirs`), as git's checkout and the Orca
    removal's detach append their reflog line to `logs/HEAD` through one, or a directory there steward cannot
    list but git can search, or one steward cannot read to its end, which may hide one that git, opening it by
    name, would follow, or one the walk could not climb back out of, as it changed while steward read it
    (`filesystem.Unclimbed`), which leaves the rest unread; steward's own limit stopping it (open files,
    memory) is named as that, never as the lane's, and so is a git directory past the walk's bounds
    (`GIT_DIR_ENTRIES`, `DEEPEST`), by the bound alone. A git directory that is gone, or is no directory,
    holds none. Only what a lane could change since its start is checked: its real paths then
    (`dispatch.resolved`), so an owner's link on their way, at the root, `local/`, `src/<repo>` or its git
    directory, is trusted. And what leads the git in `src/<repo>`, against steward's own common directory,
    through a link (#187): `src/<repo>` leading elsewhere than at the start, through an owner's link there
    then, or a link a lane made below it or in `local/git`, or in every tree's registration, for a removal
    that reads them all (`planted`). Never raises, as `planted`. Each path a lane's names chose goes behind a
    marker of its own (`Marked`, #318)."""
    try:
        paths = dispatch.resolved(launch)
        if link := linked(paths):
            return (f"{link} is a link{FOUND}",)
        # where a lane's link leads; one longer than the system opens leads nowhere (#853)
        now = named if samefile.too_long(named := launch["worktree"]) else os.path.realpath(named)
        if not samefile.same(now, paths[0]):
            astray = f"{launch['worktree']} leads elsewhere than to {paths[0]}, as at its start"
            return Marked((astray,)).marked("It leads to", Written(now))
        source = Path(launch["worktree"]).parents[2] / "src" / launch["repo"] if launch.get("repo") else None
        recorded = launch.get("source")  # real then: a link on its way now, as a lane's swap, leads elsewhere
        if source and recorded and (linked([Path(recorded)]) or not samefile.same(source, recorded)):
            astray = f"{source} leads elsewhere than to {recorded}, as at its start"
            return Marked((astray,)).marked("It leads to", Written(os.path.realpath(source)))
        if source and (cause := planted(source, registrations=registrations)):
            return cause
        return walked(launch["gitdir"]) if launch.get("gitdir") else None
    except Exception as error:  # as `planted`'s
        told = "steward cannot tell whether the tree leads through a link, so it touches nothing through one"
        return Marked((told,)).marked("The error", Written(f"{type(error).__name__}: {error}"))


def linked(paths: Sequence[Path | str]) -> str | None:
    """The first link at one of `paths` or at a directory above one, looked for from / down, one component at
    a time, so none is read through, or None."""
    downs = [downto(str(path)) for path in paths]
    above = dict.fromkeys(up for down in downs for up in down[:-1])
    return next(filter(os.path.islink, [*above, *(up for down in downs for up in down[-1:])]), None)


def downto(path: str) -> list[str]:
    """Each directory on the way to `path`, from the one below / down, then `path` itself; of one
    longer than the system opens, which names nothing, only as far as it opens one (#853)."""
    names = path[: samefile.PATH_MAX].split("/")
    return [up for up in itertools.accumulate(names, "{}/{}".format) if up]


def walked(
    gitdir: str, most: int = GIT_DIR_ENTRIES, under: str = "", restored: str | None = None
) -> tuple[str, ...] | None:
    """Why a git would follow a link inside the git directory `gitdir`, which a sandboxed lane writes
    (`lanetree.git_dirs`): a lane's tree's registration (`followed`), or the shared one's refs, reftable or
    objects (`planted`), read to at most `most` entries, past which `under` says what brings it back under; as
    a refusal's parts, each that a permission bit caused as `Denied`, naming `restored` (`gitdir` when not
    given) as what holds it, which steward's words name, and each path a lane's names chose behind a marker
    of its own (`Marked`, #318), or None. A git directory that is gone, or is no directory, holds none.
    Never raises."""
    hiding, gone, held = None, (FileNotFoundError, NotADirectoryError), restored or gitdir

    def found(*cause: str, marker: str = "The directory", path: str = "") -> Marked:
        """`cause`, after `held`, then `path` behind `marker`."""
        return Marked((held, *cause)).marked(marker, *((Written(path),) if path else ()))

    def denied(path: str, why: str, error: OSError) -> Marked:
        """The refusal of the directory `path` that cannot be read, `why`: `Denied`, with the owner's bits
        back on `held`, when a permission bit caused it; else for the caller to say what clears it."""
        if restorable(error):
            return Denied((held, f" or a directory in it {why}"), held, "The directory", path)
        return found(f" or a directory in it {why}", path=path)

    for at, _, entries, error, lookup in filesystem.directories(gitdir, most, DEEPEST):
        if isinstance(
            error, filesystem.Bounded
        ):  # steward's own text; `gitdir` behind a marker when not `held`
            what = f" holds {error}, past which steward reads no further"
            fix = DEEP_FIX if isinstance(error, filesystem.Deep) else under
            return found(what, HIDDEN, fix, path=gitdir if restored else "")
        if link := next((entry for entry in entries if entry.is_symlink()), None):
            return found(f" holds a link{FOUND}", marker="The link", path=os.path.join(at(), link.name))
        if error and error.errno in filesystem.OWN_LIMITS:
            return found(f" holds a directory steward could not read ({error.strerror}){HIDDEN}", path=at())
        if isinstance(error, filesystem.Unclimbed):
            return found(" holds a directory that changed as steward read it", HIDDEN, path=error.filename)
        if lookup:  # not one that is gone, or is no directory, nor one git cannot search: none hides a link
            name, parent = lookup  # searched in the one above it: a cost that never grows with the depth
            if hiding is None and not isinstance(error, gone):
                searchable = os.access(name, os.X_OK, dir_fd=parent, follow_symlinks=False)
                hiding = (at(), error) if searchable else None
        elif error:  # listed in part, or an entry that cannot be read
            return denied(at(), f"cannot be read ({error.strerror}){HIDDEN}", error)
    if hiding:
        path, error = hiding
        return denied(path, f"cannot be listed ({error.strerror}){HIDDEN}", error)
    return None
