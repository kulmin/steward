"""`steward init`: make a directory a project root, or register one that already has a `project.toml`."""

from __future__ import annotations

import argparse
import contextlib
import errno
import functools
import itertools
import json
import os
import shlex
import shutil
import stat
import string
import sys
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TypeVar

from steward import config, dispatch, environment, events, log, orca, plain, process, syncthing, watch
from steward.config import ConfigError
from steward.dispatch import Denied, Marked, Refusal, Refused, Written, restorable
from steward.project import ProjectError, register, registered, registry_path, unregister, utf8

LAYOUT = ("state/log", "state/blobs", "rules")
# An allow-list: the code repos are their own clones, the state syncs by Syncthing and the rest (memory/,
# local/, archive/, drop/) is no config, so the root's repository has none of them.
GITIGNORE = "/*\n!/.gitignore\n!/project.toml\n!/rules/\n"
COMMIT = "steward init"
LEFT_OUT = "WARN: left out of steward's block of .stignore: "  # before why, as `init` and `resume` say it
# The machine's attributes and ignore files, which git reads at their default paths even with no config file.
UNSHARED = ("-c", "core.attributesFile=/dev/null", "-c", "core.excludesFile=/dev/null")
# The folder `link_memory` moves a machine's own notes aside into, by host id and UTC date; doctor finds it.
UNMERGED = "unmerged-{host}-{day}"
MOVED = "moved-from"  # in `local/`: the path the root was at as `handoff --here` handed it off to move
# Where to remove a repo from Orca, whose CLI removes none (orca-ide 1.4.245)
ORCA_REMOVE = "remove it in Orca's window (Remove Project), as Orca's CLI removes no repo"
T = TypeVar("T")


def configure(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("dir", nargs="?", help="the project root (default: --project, else the cwd)")
    parser.add_argument(
        "--new",
        action="store_true",
        help="start a project that exists on no other machine yet: write its skeleton project.toml, even in a"
        " Syncthing folder",
    )
    parser.add_argument(
        "--unattended",
        action="store_true",
        help="as install runs it: only add to steward's block of ~/Projects/.stignore the projects' own lines"
        " it lacks, where a person's init writes the block anew",
    )


def run(args: argparse.Namespace) -> int:
    try:
        root = utf8(Path(args.project))  # as `cli` resolved it
        return init(root, dict(os.environ), new=args.new, unattended=args.unattended)
    except (ConfigError, ProjectError, OSError, events.EventError, dispatch.Refused, orca.OrcaError) as error:
        print(log.inert(f"steward init: {log.recordable(*dispatch.parts(error))}"), file=sys.stderr)
        return 1


def init(root: Path, environ: dict[str, str], *, new: bool = False, unattended: bool = False) -> int:
    # One at a time on this host: two inits of any roots would each write the registry without the other's
    # root, and a resume's clone waits for it (`locked`).
    with locked(environ, "steward cannot take its init lock, so it initialises no project"):
        return _init(root, environ, new, unattended)


def locked(environ: Mapping[str, str], cause: str) -> contextlib.AbstractContextManager[bool]:
    """This host's init lock, held by a whole init and by each of resume's calls of `_repository` and `clone`:
    so no two steward processes make a repository or a clone at once, where each would delete or rename the
    other's staging (`.git.partial`, `.<name>.clone`) as one cut off, and a partial one would become the
    checkout (#573). Never taken twice in one process, where the second take blocks."""
    registry = registry_path(environ)
    return watch.locked(registry.with_name("init.lock"), top=registry.parent, cause=cause)


def _init(root: Path, environ: dict[str, str], new: bool, unattended: bool) -> int:
    registered(environ)  # a registry it cannot read refuses the init before anything is written
    # A project root holds no code (decision 22): its code lives in src/<repo> checkouts, and its own
    # repository is the local one below, never a code checkout around it or in it.
    for directory in root.parents:
        if (directory / ".git").exists():
            raise ProjectError(f"{root} is inside the git working tree at {directory}")
    if (root / ".git").exists() and not made_by_steward(root):
        raise ProjectError(f"{root} is a git working tree with no `{COMMIT}` commit git can read")
    toml = root / "project.toml"
    if toml.exists() and new:
        raise ProjectError(
            f"{root} has a project.toml already, so it is no new project; run `steward init {quoted(root)}`"
        )
    if not toml.exists():
        # Only `--new` writes one under ~/Projects or in a Syncthing folder: a second machine waits for the
        # one that syncs in, with steward's block of ~/Projects/.stignore written before it accepts the
        # share, as Syncthing never syncs that file (#471). Each refusal of the root's sync comes first.
        projects = syncthing.projects(environ)
        if under := events.within(root, projects):
            syncthing.planned(projects, root, new=True)
        if under and not new:
            _blocked(projects, root, environ, unattended, new=True)
        wait = "wait for the first sync instead of writing a second one"
        if not new and (
            step := wait if under else syncthing.synced(root, below=True, step=wait, keeps_out=False)
        ):
            raise ProjectError(
                f"{root} has no project.toml yet; {step}, or, for a project on no other machine yet, run "
                f"`steward init --new {quoted(root)}`"
            )
        root.mkdir(parents=True, exist_ok=True)
        with toml.open("x", encoding="utf-8") as file:
            file.write(config.skeleton())
        print(log.inert(f"created: {toml}"))
    # Every directory steward writes to, on a new root and on one that synced in, where nothing is: a link
    # there, `rules` one to shared rules too, is left as it is, and one on the way refuses (#208, #227).
    made = [path for path in LAYOUT if not os.path.lexists(root / path)]
    for path in made:
        os.close(events.beneath(root, root / path, make=True))
    if made:
        print(log.inert(f"created: {', '.join(f'{root / path}/' for path in made)}"))
    try:  # the owner's own folder for files between machines; one there already is left as it is
        (root / "drop").mkdir(mode=0o700)
        print(log.inert(f"created: {root / 'drop'}/"))
    except FileExistsError:
        pass
    project = config.load(root)
    if old := moved_from(root):  # before the registration and the memory link, made at the root's path
        _move(root, old, project, environ)
    _synced(root, environ, unattended)  # before `_repository`, whose `.git.partial` the block excludes
    _resume_sync(root, environ)  # only now, as the block names the root's new path
    _repository(root)
    if register(root, environ):
        print(log.inert(f"registered: {root}"))
    else:
        print(log.inert(f"ok: {root} is registered"))
    events.host_id(root, environ, create=True)  # made here, with the old one beside the registry if any
    link_memory(root, environ)
    for warning in memory_overrides(root, environ):
        print(log.inert(f"WARN: {warning}"))
    for guarded, said in guard_root(root).values():  # at once, before a clone, as it may give full access
        print(log.inert(said if guarded else f"WARN: {said}"), flush=True)
    # Each repo's clone, where none is here yet, as on a new project's machine, so a lease and a lane find it;
    # after the block that excludes it, and before Orca registers it below (#573)
    for repo in project.repos:
        clone(root, repo)
    # Wherever Orca runs, the root is the coordinator's Orca project and each clone a lane-source Orca repo,
    # which only the coordinator registers, from its Orca terminal at the root (#124).
    at, why = orca.coordinator(environ)
    if at is None or not events.same(at, root):
        if orca.cli(environ):  # Orca may run here
            if at is not None:  # the root ORCA_WORKTREE_ID names
                why = ("this is the Orca terminal of ", Written(str(at)))
            said = Marked((f"not registered in Orca: {root}; run `steward init` in an Orca terminal there",))
            print(log.inert(log.recordable(*said.marked("Why", *why))))
    elif orca.probe(environ) is not None:
        for path in (root, *clones(project)):
            outcome = orca.ensure_repo(environ, root, path, show=True, slug=project.primary_slug)
            said = {
                "added": f"registered in Orca: {path}",
                "shown": f"set to show its lane worktrees in Orca: {path}",
            }.get(outcome, f"ok: {path} is in Orca")
            print(log.inert(said))
        for path in orca.repos_under(environ, old) if old else []:
            print(log.inert(f"todo: Orca still has {path}, of {old}, where the root was; {ORCA_REMOVE}"))
        return 0
    if old and orca.cli(environ):
        unasked = f"todo: Orca was not asked, so it may still have a repo of {old}"
        print(log.inert(f"{unasked}; run `steward init` in an Orca terminal at {root}, which names each"))
    return 0


def moving(root: Path) -> None:
    """Record, in `local/`, the path the root is at as `handoff --here` hands it off to move, so that init
    and doctor at its new path find what still leads to this one (`moved_from`)."""
    local = events.local_dir(root)
    events.replace(local / MOVED, str(root), top=local)


def move_record(root: Path) -> Path | None:
    """The path the root was at as `handoff --here` handed it off to move (`moving`); None where none did."""
    local = events.local_dir(root)
    try:
        return Path(events.contents(local / MOVED, whose="steward", top=local).decode())
    except FileNotFoundError:
        return None


def moved_from(root: Path) -> Path | None:
    """The path the root moved from (`moving`), while nothing is there but the root itself under another
    name, as after a case-only rename where the filesystem folds case: None where it never moved, where the
    move never came (that path is the root's still), or where something else is at that path again, as then
    what leads there is no longer the root's."""
    if (old := move_record(root)) is None:
        return None
    return old if not os.path.lexists(old) or (old != root and events.same(old, root)) else None


def claude_dirs(
    old: Path, root: Path, project: config.Config, environ: Mapping[str, str]
) -> list[tuple[Path, Path]]:
    """Claude Code's project directory, the sessions and memory it keys by a path (`claude_memory`), of the
    root and of each clone, at the path the root moved from and at the root's, by pairs: each still to move,
    so never one the new path reaches already, as both paths may share a key (`my_project` and `my-project`)
    or a filesystem that folds case open one directory by both."""
    paths = [Path(), *(Path("src", repo.name) for repo in project.repos)]
    pairs = (
        (claude_memory(old / at, environ).parent, claude_memory(root / at, environ).parent) for at in paths
    )
    return [(gone, new) for gone, new in pairs if os.path.lexists(gone) and not events.same(gone, new)]


def own_gits(root: Path, old: Path) -> list[Path]:
    """Steward's own git directories of the clones (`dispatch.own_common`) whose links lead into `old`."""
    found = []
    for own in sorted((events.local_dir(root) / "git").glob("*")):
        with contextlib.suppress(OSError):  # not one of steward's: `dispatch.planted` names it
            if Path(os.readlink(own / "objects")).is_relative_to(old):
                found.append(own)
    return found


def _move(root: Path, old: Path, project: config.Config, environ: Mapping[str, str]) -> None:
    """What still leads to the path the root moved from (`moved_from`), moved to the root's path or removed,
    each step safe to make again: Claude Code's project directory of the root and of each clone, whole, by a
    rename (`claude_dirs`), refused where one is at the new path already, and while another process works
    in the root, as a Claude session started at the old path keeps writing to the old directory; the old
    path's registration; and steward's own git directories that lead into it (`own_gits`), which steward
    makes again at their first use. Orca's repos at the old path, which Orca's CLI cannot remove, are named
    once the root's are registered. Before any of it, each refusal `_synced` would make of the new path, a
    move out of ~/Projects too, so a move that cannot finish changes nothing."""
    projects = syncthing.projects(environ)
    if events.within(old, projects) or events.within(root, projects):
        syncthing.planned(projects, root)
    pairs = claude_dirs(old, root, project, environ)
    for gone, new in pairs:
        if os.path.lexists(new):
            raise ProjectError(
                f"{root} moved from {old}, but Claude's project directory {new} is there already, so init"
                f" moves {gone} not into it: merge what you need of it there by hand and delete it, then init"
                " again"
            )
    try:
        running, launchers = process.inside(events.real(root)) if pairs else ([], [])
    except OSError as error:
        raise ProjectError(
            f"steward cannot tell whether a process works in {root}, as {error}, and a Claude session started"
            f" at {old} keeps writing to {pairs[0][0]}, which init moves: end each process there, make that"
            " list work (macOS needs lsof on the PATH), then init again"
        ) from None
    if running:
        named = " and ".join(f"process {pid} ({command})" for pid, command in running)
        above = ", ".join(f"{pid} ({command})" for pid, command in launchers) or "none"
        raise ProjectError(
            f"{named} {'works' if len(running) == 1 else 'work'} in {root}, and a Claude session started at"
            f" {old} keeps writing to {pairs[0][0]}, which init moves: end each, then init again (init left"
            f" out its own process {os.getpid()} and each shell directly above it; the processes it looked at"
            f" above it, its parent first: {above})"
        )
    for gone, new in pairs:
        os.rename(gone, new)
        print(log.inert(f"moved: {gone} to {new}"))
    link = claude_memory(root, environ)
    if link.is_symlink() and not link.exists():  # init's link to the old path's memory/, relinked below
        link.unlink()
    if unregister(old, environ):
        print(log.inert(f"unregistered: {old}"))
    for own in own_gits(root, old):
        if failed := dispatch.delete(Path(events.real(own))):
            raise ProjectError(f"{own} leads into {old}, and init cannot delete {failed[0]}: {failed[1]}")
        print(log.inert(f"removed: {own}, which led into {old}; steward makes it again"))


def _synced(root: Path, environ: Mapping[str, str], unattended: bool) -> None:
    """Steward's part of the root's sync (DESIGN §6.3), for a root under ~/Projects: every other project there
    registered, and steward's block of `~/Projects/.stignore` brought up to date
    (`_blocked`), before any share, then ~/Projects made a Syncthing folder of its own where it is
    none and the root then syncs correctly (`syncthing.share`), against the file as written. A root elsewhere
    is synced by nothing of steward's, as doctor's `sync` line says."""
    projects = syncthing.projects(environ)
    if not events.within(root, projects):
        return
    roots, *_ = syncthing.planned(projects, root)
    for found in roots:
        if not events.same(found, root) and register(found, environ):
            print(log.inert(f"registered: {found}"))
    text = _blocked(projects, root, environ, unattended)
    print(log.inert(log.recordable(*syncthing.share(projects, root, (roots, text, text), environ))))


def _blocked(
    projects: Path, root: Path, environ: Mapping[str, str], unattended: bool, *, new: bool = False
) -> bytes:
    """Write steward's block of `projects/.stignore` (`block`), `unattended` what it lacks, each place left
    out said with why, else anew, each line that drops said, and return what the file then holds."""
    plan = syncthing.added if unattended else syncthing.planned
    path = projects / ".stignore"
    found, kept, text = block(projects, environ, functools.partial(plan, projects, root, new=new))
    if kept != text:
        print(log.inert(f"written: steward's block of {path}"))
    elif unattended:  # which checked the projects' own lines alone
        own = f"ok: no project's line to add to steward's block of {path}"
        print(log.inert(f"{own}; `steward init {quoted(root)}` adds each other checkout made since"))
    else:
        print(log.inert(f"ok: steward's block of {path} is as steward writes it"))
    for line, syncs in syncthing.dropped(path, kept, text):
        keep = f"move it out of {projects}, or, where it is a project's src/<name>, list it there as a repo"
        now = f", which is still on this disk and syncs from now on; to keep it here, {keep}" if syncs else ""
        print(log.inert(f"dropped from steward's block: {line}{now}"))
    for fault in found.values() if unattended else ():
        print(log.inert(log.recordable(LEFT_OUT, *dispatch.parts(fault))))
    return text


def block(projects: Path, environ: Mapping[str, str], plan: Callable[[], tuple[T, bytes, bytes]]) -> tuple:
    """Write `projects/.stignore` by `plan` (`syncthing.added`, or a person's init's `planned`), which ends in
    what it holds and is to hold, where the two differ, and return the plan written. Its one writer, under
    this host's lock from the plan to the write, so none puts back a block another has brought up to date
    since (#669). No lock of steward's binds an editor or Syncthing's GUI, so the file is read again right
    before the write, and planned anew where it was saved meanwhile. Taken inside init's lock (`locked`),
    never around it."""
    registry, path = registry_path(environ), projects / ".stignore"
    cause = f"steward cannot take the lock of its block of {path}, so it does not write it"
    with watch.locked(registry.with_name("stignore.lock"), top=registry.parent, cause=cause):
        found, kept, text = plan()
        while kept != text and syncthing.held(path) != kept:
            found, kept, text = plan()
        if kept != text:
            _written(path, stat.S_IFREG, functools.partial(events.replace, path, text, top=projects))
    return found, kept, text


def keep_out(root: Path, project: config.Config, environ: Mapping[str, str]) -> None:
    """Add to steward's block of `~/Projects/.stignore` what it lacks (`syncthing.added`), as `steward watch
    sync` does, so a root that synced in a moment ago, or a repo listed since, sends nothing it keeps here
    (#669); refused, with the file unchanged, for a fault of the root or a folder above it, or of a first
    block, as any other's is `watch sync`'s to tell, and where the whole file as planned does not provably
    ignore what the root, which lists `project`'s repos, keeps here (`syncthing.keeps`), naming the line. A
    root elsewhere syncs by no block."""
    projects = syncthing.projects(environ)

    def plan() -> tuple[dict[Path | str, Refused], bytes, bytes]:
        """`syncthing.added`'s plan, refused before `block` writes it."""
        faults, kept, text = syncthing.added(projects, root)
        for place, fault in faults.items():
            if isinstance(place, Path) and events.within(root, place):
                raise fault
        syncthing.keeps(projects, root, [repo.name for repo in project.repos], text)
        return faults, kept, text

    if events.within(root, projects):
        block(projects, environ, plan)


def _resume_sync(root: Path, environ: Mapping[str, str]) -> None:
    """Resume the Syncthing folders `handoff --here` paused for the move (`syncthing.pause`), once `_synced`
    has written the block, but one that would send what steward excludes of the root, which stays paused
    with the step that clears it. A Syncthing that cannot be asked keeps them paused and the record, for an
    init again that finds it answering: doctor's `moved` line names them. Then waits, WALK_WAIT at most, on a
    scan of each one resumed: until its scan ends Syncthing's index holds the root's old name, which resume
    and doctor would take for another device's (`syncthing.unsynced`); one that does not end has its step."""
    try:
        resumed, kept = syncthing.unpause(root, environ)
        if resumed:
            print(log.inert(f"resumed: Syncthing folders {', '.join(resumed)}, paused for the move"))
        for folder, step in kept.items():
            holds = f"Syncthing folder {folder} stays paused: it holds {root} and reads no block of steward's"
            print(
                log.inert(
                    f"todo: {holds}, so it would send the root's own files; {step}, or move the root out of "
                    "it, then run `steward init`"
                )
            )
    except syncthing.Unreachable as error:
        said = (
            "todo: Syncthing folders stay paused for the move; start Syncthing, then run `steward init`: ",
        )
        print(log.inert(log.recordable(*said, *dispatch.parts(error))))
        return
    for folder in resumed:
        try:
            syncthing.rest(environ, "/rest/db/scan", post=True, folder=folder)
        except syncthing.Unreachable as error:
            said = (
                f"todo: Syncthing did not finish scanning folder {folder}, so `steward resume` may refuse on "
                "the root's old name as another device's; once Syncthing's GUI shows that folder Up to Date, "
                "run `steward resume`: ",
            )
            print(log.inert(log.recordable(*said, *dispatch.parts(error))))


def clones(project: config.Config) -> list[Path]:
    """The `src/<repo>` clones of the project's repos on this machine, the sources of lane worktrees."""
    sources = [project.root / "src" / repo.name for repo in project.repos]
    return [source for source in sources if (source / ".git").exists()]


def clone(root: Path, repo: config.Repo) -> Path:
    """The `[[repos]]` checkout `src/<name>`, cloned from GitHub at its slug when nothing is there, by a clone
    into a dot-name beside it (`syncthing.STAGING`), which `.stignore` excludes, that becomes it whole by a
    rename in one directory, so on one filesystem, and a clone cut off leaves nothing a run again reads as the
    checkout. What a clone cut off left there is deleted, never a link, nor through one: a link there, which
    steward never makes, refuses, and so does what the delete could not remove, with the owner's bits back as
    its step only where they clear the delete's error (`restorable`), and the first entry left behind its
    marker. The clone is bounded by its progress, the growth of what it makes (`dispatch.git`'s `grows`)."""
    checkout = root / "src" / repo.name
    # Handoff's probe of whether a checkout is cloned here, a link at `src` or here refused before it
    # (`syncthing.unlinked`); a rename onto anything else that is there (a file) fails, so it is never
    # replaced
    if not dispatch.probe(stat.S_ISDIR, checkout):
        url = dispatch.https_url(repo.slug)
        staging = checkout.with_name(syncthing.STAGING.format(repo.name))
        _written(checkout.parent, stat.S_IFDIR, lambda: checkout.parent.mkdir(exist_ok=True))
        if dispatch.probe(stat.S_ISLNK, staging, follow=False):
            raise Refused(
                f"{staging} is a link, which steward never makes there, so it neither deletes it nor clones "
                "there; move it away"
            )
        failed = dispatch.delete(Path(events.real(staging.parent)) / staging.name)
        if dispatch.probe(bool, staging, follow=False):  # anything there still, as a mode is never 0
            why = f" ({failed[1].strerror or failed[1]})" if failed else ""
            left = (f"{staging} holds what a clone cut off left, which steward could not delete{why}",)
            restored = failed is not None and restorable(failed[1])
            found = (Denied(left, str(staging)) if restored else Marked((*left, "; clear that"))).then(
                ", or move it away"
            )
            raise Refusal(*(found.marked("The first entry left", Written(failed[0])) if failed else found))
        # Named origin, as every read after it names it, whatever the owner's `clone.defaultRemoteName`
        cloning = ("clone", "--no-recurse-submodules", "--origin", "origin", url, str(staging))
        dispatch.git(*cloning, cwd=checkout.parent, remote=url, grows=staging)
        _written(checkout, stat.S_IFDIR, lambda: os.rename(staging, checkout))
        print(log.inert(f"cloned: {checkout}"), flush=True)
    return checkout


def made_by_steward(root: Path) -> bool:
    """Whether the root's repository is the one `_repository` makes: its history starts at steward's own
    commit, never at a code checkout's or, with no commit at all, at a repository someone else began. A
    history git cannot read (a missing object, a damaged or unreadable .git) is not steward's either."""
    try:
        roots = root_git(root, "log", "--max-parents=0", "--format=%s", "HEAD", "--")
    except dispatch.Refused:
        return False
    return set(roots.splitlines()) == {COMMIT}


def root_git(root: Path, *args: str, check: bool = True, errors: str = "replace") -> str:
    """git on the project root, depending only on the root's own .git: no `GIT_*` variable of the machine's,
    no system or global config file, and none of the machine's attributes or ignore file (`_repository`
    also turns off git's template). So no setting of the user's (a `GIT_DIR`, an author, an output encoding,
    a remote, a hook, an ignore pattern) changes what init makes there or what init and doctor read."""
    env = {"GIT_CONFIG_SYSTEM": os.devnull, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_ATTR_NOSYSTEM": "1"}
    return dispatch.git(*UNSHARED, *args, cwd=root, check=check, env=env, errors=errors)


def _repository(root: Path) -> None:
    """Make the root a local git repository with a first commit, so Orca has a HEAD to host the coordinator
    in (decision 22). It tracks only project.toml and rules/, gets no remote, and a root with a commit is
    left as it is. It is built in a scratch git dir that becomes .git only once it has its commit, so an init
    that stops part way leaves no .git a rerun would refuse, and the rerun starts it again. The commit is
    steward's own: no identity, signing key or hook on this machine applies to it, since the root holds no
    code for a hook to check and a hook that refuses would leave the root without its repository."""
    if (root / ".git").exists():  # init accepted it, so it is one steward made
        return
    partial = root / syncthing.ROOT_STAGING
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
    rules = [] if (root / "rules").is_symlink() else dispatch.walk(root / "rules")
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


def quoted(root: Path) -> str:
    """`root` as one shell word that any POSIX shell reads back as that directory and a terminal shows as it
    is, so a command naming it runs as printed (#175): single-quoted, with each run of characters that do not
    print as themselves (a tab, a control or zero-width character, a byte that is not UTF-8) written by
    printf in octal. A command substitution drops the newlines that end it, so the character after a newline
    joins its run, and a root that ends in one gets a slash, which names the same directory. A root whose
    own text holds a secret stays as it is, so `log.recordable` withholds the line, as it does the
    `project` line: an octal run could split the secret out of the scrub's sight."""
    if log.unrecordable(str(root)):
        return str(root)
    path = str(root) + ("/" if str(root).endswith("\n") else "")
    words = []
    after = itertools.pairwise(" " + path)  # each character of path, with the one before it
    for printf, pairs in itertools.groupby(after, lambda pair: pair[0] == "\n" or not pair[1].isprintable()):
        run = "".join(char for _, char in pairs)
        if printf:
            octal = "".join(f"\\{byte:03o}" for byte in os.fsencode(run))
            words.append(f"\"$(printf '{octal}')\"")
        else:
            words.append(shlex.quote(run))
    return "".join(words)


def guard_root(root: Path, *, write: bool = True) -> dict[str, tuple[bool, str]]:
    """Each agent's guard against interactive questions at the root (`dispatch.NO_ASK_FILES`), which a
    coordinator session there reads from its working directory, and what else Codex's needs to coordinate
    (`dispatch.CODEX_ROOT`): whether the file holds it all, and a line that says so, or what was written and
    gives the agent, then each step that mends the rest. What nothing sets is written, beside what the file
    holds (`dispatch.guarded`), unless the caller only looks (`write`); all else in it stays as it is."""
    found, init = {}, f"run `steward init {quoted(root)}` from a normal shell"
    for agent, name in dispatch.NO_ASK_FILES.items():
        path, text, did, steps = root / name, None, [], []
        lacks: dict[str, str | None] = {}  # none named of a file steward cannot read
        try:
            try:
                held = events.contents(path, whose="owner", top=root)
            except FileNotFoundError:
                held = None
            text = dispatch.guarded(agent, held)
            lacks = dispatch.codex_lacks(held) if agent == "codex" else {}
        # a link, no JSON or TOML as the agent reads it, of another shape, or too deep for Python's json
        except (OSError, ValueError, RecursionError) as error:
            steps.append(f"{path} cannot be read as {agent}'s settings ({error}): mend it, then {init}")
        if text is not None:
            unset = [key for key, by in lacks.items() if by is None]
            lacks = {key: by for key, by in lacks.items() if by}
            why = f"does not set {', '.join(unset)}" if unset else "lets Claude ask the owner interactively"
            try:
                if write:
                    events.replace(path, text, top=root)
                    means = [dispatch.CODEX_ROOT[key][1] for key in unset]
                    gives = ", ".join(means) or "asks the owner nothing interactively"
                    done = "wrote" if held is None else f"added {', '.join(unset) or 'the guard'} to"
                    did.append(f"{done}: {path}, so a {agent} session at the root {gives}")
            except OSError as error:
                why += f", and cannot be written ({error})"
            if not did:
                steps.append(f"{path} {why}: {init}, which adds that")
        owners = "stays, and only the owner changes it, if a Codex is to coordinate here"
        for step, owned in (
            (f"what the owner set in {path} {owners}", True),
            (f"set by hand in {path}", False),  # steward cannot add to the file
        ):
            needs = [
                f"{key} = {json.dumps(dispatch.CODEX_ROOT[key][0])}{f' in place of its {by}' if by else ''}"
                for key, by in lacks.items()
                if bool(by) is owned
            ]
            if needs:
                steps.append(f"{step}: {', '.join(needs)}")
        said = "; ".join(did + steps) or f"ok: {path} holds what a {agent} coordinator needs"
        found[agent] = not steps, said
    return found


def claude_memory(root: Path, environ: Mapping[str, str]) -> Path:
    """Where Claude Code keeps the memory of sessions at the root, as Claude Code 2.1.316 computes it: in
    `environment.claude_dir`, at `projects/<slug>/memory`. The slug is the physical path of
    the session's git root, which for the root is the root itself, with each UTF-16 unit that is not an ASCII
    letter or digit made `-`; past 200 units it is cut there and ends in `-` and the path's 32-bit Java string
    hash, its absolute value in base 36. A lane's session is keyed by its clone's main checkout instead."""
    units = os.fsencode(events.real(root)).decode().encode("utf-16-le")
    codes = [int.from_bytes(units[at : at + 2], "little") for at in range(0, len(units), 2)]
    slug = "".join(chr(code) if chr(code) in string.ascii_letters + string.digits else "-" for code in codes)
    if len(slug) > 200:
        hashed = 0
        for code in codes:
            hashed = (hashed * 31 + code) & 0xFFFFFFFF
        hashed, digits = abs(hashed - (hashed >> 31 << 32)), ""
        while hashed or not digits:
            hashed, digit = divmod(hashed, 36)
            digits = (string.digits + string.ascii_lowercase)[digit] + digits
        slug = f"{slug[:200]}-{digits}"
    return environment.claude_dir(environ) / "projects" / slug / "memory"


def memory_overrides(root: Path, environ: Mapping[str, str]) -> list[str]:
    """A warning for each of Claude Code's own overrides (2.1.316) in effect: each moves its memory for the
    root away from `claude_memory`'s path, so the link there shares nothing. Named, never followed, they are
    `autoMemoryDirectory` in any settings file it reads, and three variables a host may set."""
    link = claude_memory(root, environ)
    named = [
        name
        for name, value in [
            ("CLAUDE_COWORK_MEMORY_PATH_OVERRIDE", environ.get("CLAUDE_COWORK_MEMORY_PATH_OVERRIDE")),
            ("CLAUDE_CODE_REMOTE_MEMORY_DIR", environ.get("CLAUDE_CODE_REMOTE_MEMORY_DIR")),
            (
                "CLAUDE_CODE_PROJECT_DIR_NAME with CLAUDE_CONFIG_DIR",
                environ.get("CLAUDE_CONFIG_DIR") and environ.get("CLAUDE_CODE_PROJECT_DIR_NAME"),
            ),
        ]
        if value
    ]
    for settings in [
        *environment.claude_settings(environ),
        root / ".claude" / "settings.local.json",
        root / ".claude" / "settings.json",
    ]:
        try:
            read, _ = environment.claude_json(settings)
        except environment.ClaudeFileError:  # missing, or no value read finds: Claude skips it
            continue
        if isinstance(read, dict) and read.get("autoMemoryDirectory") is not None:
            named.append(f"autoMemoryDirectory in {settings}")
    return [
        f"{name} moves Claude's memory away from {link}, so it is not shared through {root / 'memory'};"
        " unset it to share it"
        for name in named
    ]


def link_memory(root: Path, environ: Mapping[str, str]) -> None:
    """Make Claude's memory path for the root a link to the root's `memory/`, which syncs, so every machine
    with the root recalls the same notes (DESIGN §6.4). A link there already must lead to it. An empty
    directory there, which Claude makes at each session start, is only removed. One with notes moves whole,
    never note by note, as Syncthing may write into `memory/` at any moment: into an empty `memory/` by one
    rename, else intact to `memory/unmerged-<host>-<UTC date>/`, to be merged by hand; across filesystems
    nothing moves. Only the root's path is linked: a lane's session keys its memory by its clone
    (`claude_memory`)."""
    shared, link = root / "memory", claude_memory(root, environ)
    shared.mkdir(exist_ok=True)
    # By identity, so a path that leads there through a link above it never moves a note onto itself.
    if events.same(link, shared):
        print(log.inert(f"ok: {link} leads to {shared}"))
        return
    link.parent.mkdir(parents=True, exist_ok=True)
    while True:  # until the link is made, as a running Claude session may make its directory again meanwhile
        try:
            link.symlink_to(shared, target_is_directory=True)
            break
        except FileExistsError:
            if link.is_symlink():
                raise ProjectError(
                    f"{link} is a link that does not lead to {shared}: move its notes there, then remove it"
                    " and init again"
                ) from None
        with contextlib.suppress(OSError):  # it removes only an empty directory, which holds no notes
            link.rmdir()
            continue
        try:
            os.rename(link, shared)  # replaces only an empty directory
            print(log.inert(f"moved: {link} to {shared}"))
        except OSError as error:
            if error.errno == errno.EXDEV:  # a copy would lose a note Claude writes during it
                raise ProjectError(
                    f"{link} is on another filesystem than {shared}, so init moves no note: with no Claude"
                    f" session at {root}, copy its notes into {shared}, merging any there, delete it, then"
                    " init again"
                ) from None
            if error.errno not in (errno.ENOTEMPTY, errno.EEXIST):
                raise
            aside = shared / UNMERGED.format(
                host=events.host_id(root, environ, create=True), day=time.strftime("%Y-%m-%d", time.gmtime())
            )
            os.rename(link, aside)
            warning = f"{shared} holds notes, so {link} moved to {aside}: merge its notes, then delete it"
            print(log.inert(f"WARN: {warning}"))
    print(log.inert(f"linked: {link} to {shared}"))


def _written(path: Path, kind: int, write: Callable[[], T]) -> T:
    """`write`, a step of init's or resume's that makes `path` a `kind` or writes it anew, and its result;
    refused on an OSError, never with the system's words alone (B10's rule, a cause only where a check shows
    it): something else there as a look shows it (`dispatch.other`), else the system's words behind
    steward's cause, one the owner's bits clear (`restorable`) with them back as the step (`watch.refused`),
    any other's with the step to correct it. One of steward's own lines (`events.planted`'s) passes as it
    is."""
    try:
        return write()
    except OSError as error:
        if error.errno is None:
            raise
        if (other := dispatch.other(path, kind)) is not None:
            raise other from None
        refusal = Marked(watch.refused(f"steward could not write {path}", path.parent, error))
        if not restorable(error):
            refusal = refusal.then("; correct what the system says")
        raise Refusal(*refusal) from None


# `steward watch sync`: what steward's block lacks, again and again, while a root coordinates here (#669).


def _tick(root: Path, environ: dict[str, str], *_) -> None:
    """Add to steward's block of this machine's `~/Projects/.stignore` what the projects there need and it
    lacks (`syncthing.added`), and say in the log why that cannot be, for all, for a place it left out or for
    an owner's line: each cause (`sync.stuck`) that did not stand at the last tick (`watch.told`), and each
    of that tick's that this one does not find (`sync.cleared`), so one that comes back is said again whatever
    else stands, and one that another fault hid is said once more when it is seen again. For a root elsewhere,
    only where the file holds steward's marker lines, as no one set up the sync there otherwise."""
    projects, told = syncthing.projects(environ), watch.told(root, environ, "sync")
    path, causes = projects / ".stignore", {}
    faults, kept, text = {}, b"", b""
    try:
        if events.within(root, projects) or syncthing.block(path, syncthing.held(path)) is not None:
            faults, kept, text = block(projects, environ, functools.partial(syncthing.added, projects, root))
    except watch.ERRORS as error:
        faults = {path: error}
    for place, error in faults.items():
        lead = f"steward cannot keep all out of the sync that its block of {path} should; clear the cause: "
        why = Marked((lead, *dispatch.parts(error)))
        # An owner's line is told by itself, as its number moves with the lines above it
        cause = plain.fitted(*([dispatch.Written(place)] if isinstance(place, str) else why.split()[0]))
        causes.setdefault(cause, plain.fitted(*why))
    for cause in told - causes.keys():
        _say(root, environ, "sync.cleared", cause=cause)
    for cause, why in causes.items():
        if cause not in told:
            _say(root, environ, "sync.stuck", cause=cause, text=why)
    if kept != text and not faults:
        _say(root, environ, "sync.written", text=f"steward's block of {path} is up to date")


def _say(root: Path, environ: dict[str, str], kind: str, **data: str) -> None:
    """Log `kind` of steward's block, as the watcher."""
    who = {"actor": "monitor:sync", "subject": "sync:.stignore"}
    events.append(root, kind, **who, data=data, environ=environ, inline=("cause",))


watch.WATCHERS["sync"] = watch.Watcher(
    "SYNC once when steward's block of this machine's ~/Projects/.stignore cannot keep out all it should, "
    "with the cause; else it adds the lines of each project that appears there or lists a new repo",
    {"sync.stuck": "SYNC"},
    _tick,
    interval=60.0,
)
