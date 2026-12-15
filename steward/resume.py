"""`steward resume [--steal --reason <why>]`: the machine taking over continues from the synced state (DESIGN
§6.6).

Every run makes every step, in DESIGN's order, each against the state at that moment and each safe to make
again, so a run again after any refusal checks the state as it is then; there is no shortcut: the tool, the
sync, the lease, the code, memory and secrets, the cache, the run and the report. A step refuses at the first
fact it checked that fails, naming it and a remedy that is safe in every state that reaches it, and what
steward cannot look at is never read as absent: every probe is steward's (`dispatch.probe`, `unlooked` and
`handoff._listed`), and so is the sync check's code, its one lookup of the Syncthing folder
(`handoff._folder`) and of the devices sharing it (`handoff._peers`), with `syncthing`'s one needed set
(`needed`) and matcher. No run mixes the tool's old code and its new: when step 1 changes the tool, resume
runs again from the start, in a fresh process on the new code (`_again`), as every step is safe to make again.
Nothing resume makes sits in the synced folder before its exclusion is in effect: step 4's registration and
`.stignore` block come before step 1 (`_projects`), and a clone is made under a name that block excludes
(`syncthing.STAGING`). A refusal once this host holds the lease says so, and how to go on.
"""

from __future__ import annotations

import argparse
import contextlib
import functools
import itertools
import math
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import zoneinfo
from collections.abc import Iterator
from pathlib import Path, PurePosixPath
from typing import NoReturn

from steward import (
    cache,
    clock,
    config,
    dispatch,
    environment,
    events,
    expect,
    handoff,
    init,
    lanes,
    lease,
    log,
    now,
    orca,
    orcabackend,
    plain,
    process,
    secret,
    syncthing,
    watch,
)
from steward.dispatch import Marked, Refusal, Refused, Written, parts
from steward.project import register, registry_path, resolve

INSTALLED = "installed"  # in `local/`: the tool's commit this host last ran `install` at for the project
INSTALL_WAIT = 600  # seconds the tool's `install` may take
LOADING = 60  # seconds its update waits for the stewards that load its code, each a moment
LASTING = 3600  # seconds `watch tool` tries again before it says what keeps failing
SETUP_WAIT = 3600  # seconds a repo's `setup` may take, as long as a lane's whole checkout (`dispatch`)
PAGE = 1000  # files of Syncthing's need list in one answer
AGAIN = "; `steward resume` again is safe"
STEAL = "only with the owner's explicit OK, `steward resume --steal --reason \"<the owner's words>\"`"
WITHOUT = "taken over without it, by --steal"  # the warning of what the owner's steal goes on without
_say = handoff._say
_written = init._written
LOCKED = "steward cannot take its init lock, so it makes no repository here"  # `init.locked`


def configure(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--steal",
        action="store_true",
        help="take over from a machine that did not hand off: only with the owner's explicit OK, in their "
        "own words in --reason (the steward-portability skill)",
    )
    parser.add_argument("--reason", default="", metavar="<why>", help="the owner's words; --steal needs them")


def run(args: argparse.Namespace) -> int:
    environ = dict(os.environ)
    if args.steal and not args.reason.strip():
        print("steward resume: usage error: --steal needs --reason <the owner's words>", file=sys.stderr)
        return 2
    try:
        root = resolve(args.project, environ, Path.cwd()).root
        _resume(root, args, environ)
    except watch.ERRORS as error:  # a refusal may quote what git, Orca or Syncthing said
        refusal = Marked(parts(error)).then(AGAIN)
        print(log.inert(f"steward resume: {log.recordable(*refusal)}"), file=sys.stderr)
        return 1
    return 0


def _resume(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> None:
    project = config.load(root)
    handoff._readable(root)  # first, as the cache, the lanes and every check read what it covers
    zone = zoneinfo.ZoneInfo(project.timezone)
    _projects(root, environ)  # before step 1, which writes `local/`, and the arbiter's clone in step 2
    said, changed, _ = _tool(root)
    _say(said)
    if changed:
        _again(args)
    checked = _synced(root, project, args.steal, environ)
    epoch, previous = _lease(root, project, args, environ, zone, checked)
    try:
        _vouch(root, previous)
        # This machine's own repository, which Syncthing never carries: Orca hosts the root in it
        with init.locked(environ, LOCKED):
            init._repository(root)
        for repo in project.repos:
            with _remade(root, root / "src" / repo.name):
                _repo(root, repo, environ)
        for tree in dispatch.worktrees_dir(root).glob("*"):  # a lane's, where resume runs no setup
            for words in _stale(root, tree).values():
                _say(f"todo: {words}, {_UNMADE}")
        _say("code: every repo is cloned or fetched, its submodules initialised and its setup run")
        _written(init.claude_memory(root, environ), stat.S_IFLNK, lambda: init.link_memory(root, environ))
        for warning in init.memory_overrides(root, environ):
            _say(f"WARN: {warning}")
        # Each agent's guard at the root: Syncthing carries no dot name, and a root made before #448 has none
        for guarded, said in init.guard_root(root).values():
            _say(said if guarded else f"WARN: {said}")
        _secrets(root, project, environ)
        cache.refresh(root, rebuild=True).close()
        above = events.latest(root, environ)[0]
        _say(f"cache: rebuilt from the logs; this host's events take clocks above {above}")
        _run(root, project, previous, environ)
        _report(root, zone, environ)
    except watch.ERRORS as error:
        if epoch is None:
            raise
        raise _held(error, epoch) from None


def _held(error: Exception, epoch: int) -> Refusal:
    """`error` as a refusal once this host holds the lease, at `epoch`: the lease is this host's from then on,
    so the owner corrects what refused here, not where it was."""
    held = f"; this host holds the lease now (epoch {epoch}): correct that on this machine"
    return Refusal(*Marked(parts(error)).then(held))


@contextlib.contextmanager
def _for_now() -> Iterator[None]:
    """Where what fails says nothing of the tool's commit, so it is `watch.Later`."""
    try:
        yield
    except (Refusal, OSError, tarfile.TarError) as error:
        raise watch.Later(*parts(error)) from None


def _tried(checkout: Path, where: str, fix: str) -> None:
    """Refuses the steward in `checkout`, with the `fix`, unless a watcher may go over to it."""
    if said := watch.starts(checkout):
        stays = (
            f"the steward {where} does not start, or takes no hand-over from a running watcher, so what "
            f"runs here stays on its code; {fix}",
        )
        raise Refusal(*Marked(stays).marked("It said", Written(said)))


def _tool(root: Path, output: int | None = None) -> tuple[str, bool, bool]:
    """Step 1, and each tick of `steward watch tool`: the tool's checkout, at its project's `src/<name>`
    (`handoff._tool`), fast-forwarded to its branch on origin, through steward's own git directory for it and
    asked of GitHub at its slug, never by what its own config names; then its `install` runs, its stdout
    `output`, when the commit it is at is not the one this host last installed for the project (`INSTALLED`),
    so a run again after an install that failed installs again. One at a time on this host, whichever project
    runs it, by a lock beside the checkout, in its own project's `local/`. Returns what it found, whether this
    run's code is the old one, as the tool's commit changed since this process looked first or its modules
    since it loaded them, and whether `install` ran."""
    dispatch.repository(dispatch.CHECKOUT)  # an archive copy refuses so, before where it is
    tool, slug = handoff._tool()
    started = dispatch.source_git(tool, "rev-parse", "HEAD")  # before the lock, which another's update holds
    local = events.local_dir(tool.parent.parent)
    cause = "steward cannot take the lock of the tool's update, so it does not update it"
    with watch.locked(
        local / "tool.lock", top=local, cause=cause, timeout=math.inf, until=lambda: process.cancelled
    ) as alone:
        if not alone:
            raise process.Cancelled
        branch, head = _pulled(tool, slug)
        record = (top := events.local_dir(root)) / INSTALLED
        try:
            installed = events.contents(record, whose="steward", top=top)
        except FileNotFoundError:
            installed = None
        except OSError as error:  # a link or a FIFO there refuses with its own line (`events.planted`)
            if error.strerror:
                dispatch.unlooked(error)
            raise
        if installs := installed != f"{head}\n".encode():
            _install(tool, output)
            _written(record, stat.S_IFREG, lambda: events.replace(record, f"{head}\n", top=top))
    ran = "and installed again" if installs else "installed"
    said = f"tool: {tool} holds origin's {branch}, at {head[:12]}, {ran}"
    return said, head != started or bool(watch.changed()), installs


def _pulled(tool: Path, slug: str) -> tuple[str, str]:
    """The branch the tool's checkout `tool` is on and its commit, once that holds origin's, fast-forwarded to
    it when it does not yet. A commit that fails its trial is never merged, as each command of this host runs
    from the checkout: it is tried from a copy of its own first (`_tried`). Each step a refusal names leads
    back to the branch the checkout followed, as it would follow any other it is left on."""
    git = functools.partial(dispatch.source_git, tool)
    if not (branch := handoff._branch(tool)):
        raise Refused(
            f"{tool}, the tool's own checkout, is on no branch, so steward cannot tell what to pull; "
            "finish or abort a rebase or a bisect there, if one is under way; else keep its commits on a "
            "branch (`git branch <name>`), then switch back to the branch it followed (`git switch <branch>`)"
        )
    ref = ("refs/heads/", Written(branch))
    common = dispatch.common_dir(tool)
    url = dispatch.origin_url(tool, slug)
    # ls-remote lists each ref whose tail its pattern matches, a glob (`refs/heads/a/refs/heads/<branch>`):
    # only the line of the exact name is the branch's
    with _for_now():
        listed = [line.partition("\t") for line in git("ls-remote", url, ref, remote=url).split("\n")]
    tip = next((sha for sha, _, name in listed if name == f"refs/heads/{branch}"), "")
    if not tip:
        unknown = (
            f"origin has no branch of the name {tool}'s is, so steward cannot tell what to pull; switch "
            "back to the branch it followed (`git switch <branch>`)"
        )
        raise Refusal(*Marked((unknown,)).marked("Its branch", Written(branch)))
    if git("merge-base", "HEAD", tip, check=False) == tip:  # HEAD holds it: nothing to merge, so to try
        return branch, git("rev-parse", "HEAD")
    with tempfile.TemporaryDirectory(prefix="steward-") as scratch:
        packed, copy = Path(scratch, "tar"), Path(scratch, "steward")
        with _for_now():
            git(*dispatch.FETCH, url, tip, remote=url, grows=common)
            git("archive", "--format=tar", f"--output={packed}", tip)
            with tarfile.open(packed) as files:  # trusted, as what it holds is run: a link leads anywhere
                files.extractall(copy, filter="fully_trusted")
        where = f"at the tip of {tool}'s branch on origin ({tip[:12]})"
        _tried(copy, where, "merge a fix there, which arrives by itself")
    look = functools.partial(git, errors="surrogateescape")  # for paths
    names = look("diff-tree", "-r", "-z", "--name-only", "--no-renames", "HEAD", tip).split("\0")[:-1]
    index = Path(look("rev-parse", "--path-format=absolute", "--git-path", "index"))
    try:
        with _swapping(tool), _restoring(index, *(tool / name for name in names)) as left:
            git("merge", "--ff-only", "--quiet", tip, writes=[ref])
    except dispatch.Failed as failed:  # git's words name the cause: each kind's step is here, no guess at it
        but = ", but for what steward could not put back: first `git restore <file>`, or delete an added one"
        words = (  # in parts, so that none is cut, however long what follows is (`plain.fitted`)
            f"{tool}, the tool's own checkout, cannot fast-forward to its branch on origin, for the cause "
            f"git names, and is as it was{but if left else ''}",
            ". Commits of its own, or a change or a merge there in the way: finish what is under way; commit "
            "your change, if there is one, then rebase onto origin's (`git pull --rebase`), which keeps your "
            "commits; for a change `git status` does not show, first `git update-index --no-skip-worktree "
            "<file>`, then the same with `--no-assume-unchanged`",
            ". A write that failed: clear what stopped it, such as a full disk or a directory without write "
            "permission, and the next try updates it",
        )
        stuck = Marked(words).marked("Not put back", *filter(None, [Written(" ".join(map(str, left)))]))
        raise Refusal(*stuck.marked("Git said", parts(failed)[-1])) from None
    return branch, git("rev-parse", "HEAD")


@contextlib.contextmanager
def _swapping(tool: Path) -> Iterator[None]:
    """Where the merge changes the files of the tool's checkout `tool`: no steward loads its code meanwhile,
    as each holds the same lock, shared, while it does (`bin/steward`), and a stop waits until the block is
    left, so none leaves the checkout half updated."""
    with watch.flocked(os.open(tool, os.O_RDONLY | os.O_DIRECTORY), timeout=LOADING) as alone:
        if not alone:
            raise watch.Later(f"stewards were still loading {tool}'s code after {LOADING} s")
        masked = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT, signal.SIGTERM, signal.SIGHUP})
        try:
            if process.cancelled:  # by a stop before the mask, which would kill the git as it starts
                raise process.Cancelled
            yield
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, masked)


@contextlib.contextmanager
def _restoring(*paths: Path) -> Iterator[list[Path]]:
    """Where a merge that fails leaves each of `paths`, git's index, then each file it may touch, as it was
    before, a hand's change too. By a hard link to each, made beside the index: git replaces a file, never
    writes into it, so a rename puts it back, on a full disk too. Without every link, no merge starts. Under
    `_swapping`'s lock, so links already there are a killed process's. Yields what it could not put back."""

    def behind(path: Path) -> bool:  # a link the merge replaces, so `path` is what that leads to
        return any(above.is_symlink() and above in paths for above in path.parents)

    def there(path: Path) -> bool:
        return not behind(path) and (path.is_symlink() or (path.exists() and not path.is_dir()))

    scratch, kept, left = paths[0].with_name("steward-old"), {}, []
    shutil.rmtree(scratch, ignore_errors=True)
    scratch.mkdir()
    for path in paths:
        if there(path):
            kept[path] = scratch / str(len(kept))
            os.link(path, kept[path], follow_symlinks=False)
    try:
        yield left
    except BaseException:
        for path in sorted(paths, key=kept.__contains__):  # the new first, which may be in the way
            try:
                if path in kept:
                    if there(path) and os.path.samestat(os.lstat(path), os.lstat(kept[path])):
                        continue  # git left it: macOS refuses the rename where its directory is read-only
                    path.parent.mkdir(parents=True, exist_ok=True)
                    kept[path].replace(path)
                elif there(path):
                    path.unlink()
            except OSError:
                left.append(path)
            with contextlib.suppress(OSError):  # then each directory git made for it, if it is empty
                if path not in kept and not behind(path):
                    os.removedirs(next(folder for folder in path.parents if folder.exists()))
        raise
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def _install(tool: Path, output: int | None) -> None:
    """Run the tool's `install`."""
    install = tool / "install"
    try:
        with process.group([str(install)], cwd=tool, stdin=subprocess.DEVNULL, stdout=output) as child:
            code = child.wait(timeout=INSTALL_WAIT)
    except OSError as error:
        cannot = Marked((f"{install} cannot run; check that it is there, its mode bits and its first line",))
        raise Refusal(*cannot.marked("The system said", Written(str(error)))) from None
    except subprocess.TimeoutExpired:  # its group is killed as the block is left
        raise Refused(f"the tool's `install` gave no answer in {INSTALL_WAIT} s; run it yourself") from None
    if code:
        raise Refused(f"the tool's `install` exited {code}; run {install} and correct what it says")


def _again(args: argparse.Namespace) -> NoReturn:
    """Resume again from the start, with the same arguments, in a fresh process on the tool's new code (its
    launcher, `bin/steward`, under this interpreter), once step 1 has changed the tool, as this process runs
    the old code, which it loaded whole. Every step is safe to make again, and step 1 then finds the tool at
    origin's commit, installed, and goes on."""
    argv = ["resume", "--project", args.project, *(["--steal"] if args.steal else [])]
    argv += ["--reason", args.reason] if args.reason else []
    _say("tool: changed, so resume runs again on the new code")
    launcher = str(dispatch.CHECKOUT / "bin" / "steward")
    os.execv(sys.executable, [sys.executable, launcher, *argv])


def _synced(root: Path, project: config.Config, steal: bool, environ: dict[str, str]) -> lease.Lease | None:
    """Step 2: Syncthing has brought here what the previous holder left. No conflict copy is in what syncs
    of the root (`handoff.walk`), the vault's named for the owner to merge (`handoff._vault`); the folder that
    holds the root sends and is not paused (`handoff._folder`); Syncthing's need list holds no file the
    next machine needs (`syncthing.needed`); and when origin's lease is a release of another host's that
    steward made, that host's `lease.released` event is in the log here, the last it wrote before its handoff
    waited for the sync, unless the owner's `steal` takes over without it. A device that shares the folder
    and is offline, the previous holder among them, is a warning. Returns the lease it checked (`_released`),
    the one step 3 takes after."""
    handoff._vault(root)
    repos = {repo.name for repo in project.repos}
    # Its ancestors are what `walk` enters, so `excluded` of the copy alone says whether it syncs
    copies = sorted(path for path, relative in handoff.walk(root, repos) if syncthing.copied(relative, repos))
    if copies:
        raise Refusal(*syncthing.merge(copies[0]))
    scan, folder = handoff._folder(root, environ)
    prefix = f"{scan['sub']}/" if "sub" in scan else ""
    missing = []  # what the owner's `steal` takes over without
    try:
        for page in range(1, sys.maxsize):
            said = syncthing.rest(
                environ, "/rest/db/need", folder=scan["folder"], page=str(page), perpage=str(PAGE)
            )
            names = [str(entry["name"]) for key in ("progress", "queued", "rest") for entry in said[key]]
            for name in names:
                if name.startswith(prefix) and syncthing.needed(PurePosixPath(name[len(prefix) :]), repos):
                    missing.append(root / name[len(prefix) :])
                    if not steal:
                        raise Refused(
                            f"Syncthing has not brought {missing[0]} here yet, which this machine needs; "
                            "wait until Syncthing has synced the folder, or, if the machine that holds it is "
                            f"gone for good, {STEAL}"
                        )
            if len(names) < PAGE:
                break
        offline = sorted(
            name for name, connected in handoff._peers(environ, folder).values() if not connected
        )
    except syncthing.SHAPE:
        raise syncthing.Unreachable(syncthing.UNREAD) from None
    for name in offline:
        _say(f"WARN: sync: {name} shares the folder and is offline, so what it wrote since may not be here")
    for path in missing:
        _say(f"WARN: sync: Syncthing has not brought {path} here, which this machine needs; {WITHOUT}")
    checked = _released(root, project, steal, environ)
    brought = "each file this machine needs" if not missing else "each other file this machine needs"
    _say(f"sync: no conflict copy, and Syncthing has brought {brought}")
    return checked


def _released(root: Path, project: config.Config, steal: bool, environ: dict[str, str]) -> lease.Lease | None:
    """Origin's lease, read once (`lease.current`); refused while it is another host's release that steward
    made (its commit records its event's clock) and the log here lacks that `lease.released` event: Syncthing
    has not brought what that host wrote last. The owner's `steal` takes over without it, as when that host is
    gone for good. None with no arbiter, or no lease on origin."""
    if (arbiter := _arbiter(root, project, environ)) is None:
        return None
    source, url = arbiter
    here = events.host_id(root, environ, create=True)
    held = lease.current(root, source, url, here, environ)
    if held is None or held.host == here or not held.released_at or not held.hlc:
        return held
    connection = cache.refresh(root)
    try:
        found = connection.execute(
            "SELECT 1 FROM events WHERE host = ? AND hlc = ? AND kind = 'lease.released'",
            (held.host, held.hlc),
        ).fetchone()
    finally:
        connection.close()
    if found:
        return held
    late = (
        f"Syncthing has not brought {held.host}'s release of the lease (epoch {held.epoch}) here yet, so "
        f"what it wrote last may be missing; wait until it has synced, or, if {held.host} is gone for good, "
        f"{STEAL}"
    )
    if not steal:
        raise Refused(late)
    _say(f"WARN: sync: {late.partition('; ')[0]}; {WITHOUT}")
    return held


def _lease(
    root: Path,
    project: config.Config,
    args: argparse.Namespace,
    environ: dict[str, str],
    zone: zoneinfo.ZoneInfo,
    checked: lease.Lease | None,
) -> tuple[int | None, lease.Lease | None]:
    """Step 3: take the lease by compare-and-swap (`lease.take`) after exactly `checked`, the lease step 2
    checked, never one read again, so a change that lands on origin after that check refuses the take, by
    name, and a run again checks it again; kept when this host holds it already. One held elsewhere refuses
    with its holder and epoch, unless the owner's `--steal`. Returns the epoch this host holds and the lease
    change it took over from, the parent of its lease commit, whose holder's run step 7 records as ended:
    None for each with no arbiter, and for the change with no change before it. Each refusal once its push
    landed says this host holds the lease (`_held`), but where another host's change came after it, as this
    host then holds none."""
    if (arbiter := _arbiter(root, project, environ)) is None:
        _say("lease: none, as project.toml names no ops or primary repo")
        return None, None
    source, url = arbiter
    here = events.host_id(root, environ, create=True)
    remedy = f"; hand it off there with `steward handoff`, or, if that machine is gone for good, {STEAL}"
    reason = args.reason or "resume"
    try:
        took, epoch = lease.take(
            root, source, url, checked, reason, steal=args.steal, environ=environ, zone=zone
        )
    except lease.Moved as error:
        moved = (
            f"LEASE: it changed on origin after resume checked it, so resume took nothing: it is "
            f"{error.lease.line(zone)} now; run resume again, which checks it again"
        )
        raise Refused(moved) from None
    except lease.Unheld as error:
        raise Refusal(*Marked(parts(error)).then(remedy)) from None
    except lease.Landed as error:
        raise _held(error, error.epoch) from None
    _say(f"lease: {took}")
    try:
        mine = lease.current(root, source, url, here, environ)
        if lease.holds(mine, here):
            listed = ("rev-list", "--parents", "--max-count=1", mine.commit)
            parent = dispatch.source_git(source, *listed).split()[1:]
            return epoch, lease._commit(source, parent[0]) if parent else None
    except watch.ERRORS as error:
        raise _held(error, epoch) from None
    # Another host's change came after it, so this host holds none
    raise Refusal(*Marked(parts(lease.refusal(mine, zone))).then(remedy))


def _vouch(root: Path, previous: lease.Lease | None) -> None:
    """Step 3's last part: record in the vouch record, which no lane writes (`lease.vouching`), which a
    take empties, the lanes that `previous`, the lease change step 3 took over from, by exact ref and
    compare-and-swap, vouched for as parked, each with its start's digest, the only lanes and starts `lane
    redispatch` starts again; none after any change but a release of `handoff --park`'s. A run again, from
    the same change, adds each one it lacks, never one a redispatch used up since."""
    parked = previous.parked if previous else ()

    def vouch() -> None:
        with lease.vouching(root) as found:
            for lane, digest in parked:
                found.setdefault(lane, (digest, None))

    _written(events.local_dir(root) / lease.VOUCHED, stat.S_IFREG, vouch)
    _say(f"parked: the lease's release vouches for {', '.join(lane for lane, _ in parked) or 'no lane'}")
    if previous and previous.released_at:  # a steal takes over no request
        taken, skipped = expect.take(root, previous.requests, previous.released_at)
        _say(f"owner requests: the lease's release carries {', '.join(taken) or 'none this host lacks'}")
        for ident in skipped:
            _say(f"WARN: owner requests: skipped an owner.requested of {ident} in the log, of another shape")


def _projects(root: Path, environ: dict[str, str]) -> None:
    """Step 4's first part, made before step 1, as §6.3 has it before anything is cloned: every project under
    ~/Projects registered and steward's block of `~/Projects/.stignore` written anew from them
    (`syncthing.planned`), so what resume makes after it, `local/` and each clone, its staging name too, is
    excluded from the synced folder before it is there: Syncthing reads `.stignore` again before each scan, on
    Linux and macOS alike. Refused first, as `planned` refuses, and unless the root syncs correctly through
    ~/Projects (`syncthing.unsynced`, by the reason and fix init and doctor give), as no other folder reads
    that `.stignore`; then where the folder that holds it is paused or sends nothing (`handoff._folder`).
    Each `[[repos]]` checkout is then cloned or fetched in step 4 (`_repo`)."""
    projects = syncthing.projects(environ)
    plan = roots, _, text = syncthing.planned(projects, root)
    try:
        folders = syncthing.rest(environ, "/rest/config/folders")
        index = syncthing.indexed(environ, projects, folders)
        reasons = syncthing.unsynced(projects, root, plan, folders, index, "run `steward init` at the root")
    except syncthing.SHAPE:
        raise syncthing.Unreachable(syncthing.UNREAD) from None
    if reasons:
        raise Refusal(*reasons[0])
    handoff._folder(root, environ)
    for found in [*roots, root]:
        if _written(registry_path(environ), stat.S_IFREG, functools.partial(register, found, environ)):
            _say(f"registered: {found}")
    path = projects / ".stignore"
    _written(path, stat.S_IFREG, lambda: events.replace(path, text, top=projects))
    _say(f"projects: {len(roots)} under {projects} registered, and steward's block of .stignore written")


def _arbiter(root: Path, project: config.Config, environ: dict[str, str]) -> tuple[Path, str] | None:
    """The lease's arbiter checkout and origin's URL (`lease.origin`), through which steps 2 and 3 read the
    lease, the checkout cloned first when it is not here (`init.clone`), as on a machine that takes the
    project over for the first time; None with no arbiter."""
    repo = lease.arbiter(project)
    if repo is None:
        return None
    with init.locked(environ, LOCKED):
        init.clone(root, repo)
    return lease.origin(root, repo)


_UNMADE = "and no setup resume runs makes it again; delete it and make it again yourself"


def _aside(env: Path) -> Path:
    """Where `_remade` sets the virtualenv `env` aside, one name for it, which every resume looks for."""
    return env.with_name(f".{env.name}.moved")


def _stale(root: Path, checkout: Path) -> dict[Path, str]:
    """Step 4, after a move (`init.moved_from`): each virtualenv in `checkout`, at any depth, made under the
    path the root moved from, as a file in its `bin/` names a path under it (a script's `#!` line, pip's
    `#!/bin/sh` trampoline for a long path or one with a space, the `VIRTUAL_ENV` of `activate`), none of
    whose scripts runs here (#626): by its place, one set aside (`_aside`) by the place beside it, with the
    words that name it. Never one a link below the root leads to."""
    if (old := init.moved_from(root)) is None:
        return {}
    # A path under `old`, as a whole one: never `/p/` in `/home/u/p/`, a root that moved there from `/p`
    named = re.compile(rb"(?<![^\s!\"'=])" + re.escape(os.fsencode(old)) + rb"/")

    def made(env: Path) -> bool:
        for script in env.glob("bin/*"):
            if script.is_file():
                with script.open("rb") as file:
                    if named.search(file.read(4096)):
                        return True
        return False

    found, real = {}, events.real(root)
    if events.real(checkout) == os.path.join(real, checkout.relative_to(root)):  # else a link, as `delete`
        for top, dirs, files in os.walk(checkout):  # follows no link
            if "pyvenv.cfg" in files and top != str(checkout):
                dirs.clear()  # never into a virtualenv
                if made(env := Path(top)):
                    if aside := re.fullmatch(r"\.(.+)\.moved", env.name):
                        env = env.with_name(aside[1])
                    found[env] = (
                        f"{env}, a virtualenv made under {old}, where the root was, so its scripts fail here"
                    )
            dirs[:] = [name for name in dirs if name != ".git"]
    return dict(sorted(found.items()))


@contextlib.contextmanager
def _remade(root: Path, checkout: Path) -> Iterator[None]:
    """Around a repo's fetch and setup, each of its virtualenvs `_stale` finds is set aside (`_aside`), as a
    setup that makes one again in its place (`python3 -m venv .venv`) writes its `pyvenv.cfg` anew but leaves
    each script as it is (#626); one a resume cut off set aside stays there. Each is put back where its place
    is empty; once the block completed, it is named with the step, or else, the setup having made it again,
    deleted. While the block does not complete, one it made again keeps the old one set aside, which the next
    resume settles."""
    stale = _stale(root, checkout)
    for env in stale:
        if not os.path.lexists(_aside(env)):
            os.rename(env, _aside(env))
    completed = False
    try:
        yield
        completed = True
    finally:
        for env, words in stale.items():
            if not os.path.lexists(kept := _aside(env)):
                continue  # the setup deleted it itself, as `git clean -xdf`
            if not os.path.lexists(env):
                os.rename(kept, env)
                if completed:
                    _say(f"todo: {words}, {_UNMADE}")
            elif not completed:
                _say(
                    f"todo: {words}: its repo's setup did not complete, so the old one stays at {kept}, "
                    "for the next resume to settle"
                )
            elif failed := dispatch.delete(Path(events.real(root), kept.relative_to(root))):
                _say(
                    f"todo: {words}: its repo's setup made it again, but resume cannot delete {failed[0]}, "
                    f"in the old one it set aside at {kept}: {failed[1]}; delete {kept} yourself"
                )
            else:
                _say(f"removed: {words}; its repo's setup made it again")


def _repo(root: Path, repo: config.Repo, environ: dict[str, str]) -> None:
    """One `[[repos]]` checkout, cloned when it is not here (`init.clone`), else, through steward's own git
    directory for it, its default branch fetched into its remote-tracking ref (`dispatch._fetch`); then its
    submodules initialised and updated but for those the owner keeps as they are (`_submodules`), refused
    first where origin has several URLs, and its `setup` run. Its fetch and submodule updates are bounded by
    the growth of its git directory, which holds its submodules' (`modules/`), and each repository either
    makes is whole, as the owner's git needs it (`dispatch.git`'s `grows`)."""
    with init.locked(environ, LOCKED):
        checkout = init.clone(root, repo)
    common = dispatch.common_dir(checkout)  # a checkout with no .git refuses
    url = dispatch.origin_url(checkout, repo.slug)
    branch = Written(repo.default_branch)
    refs = (("refs/heads/", branch), ("refs/remotes/origin/", branch))
    dispatch._fetch(checkout, url, *refs, grows=common)
    # Git resolves a submodule's relative URL against origin's last URL, which of several is no clear choice
    if len(urls := dispatch.settings(root, checkout, r"^remote\.origin\.url$")) > 1:
        raise Refused(
            f"origin has {len(urls)} URLs in the config git reads in {checkout}, so which one a submodule's "
            f"relative URL resolves against is ambiguous; keep one, `git -C {checkout} config --show-origin "
            "--get-all remote.origin.url` naming the file of each"
        )
    _submodules(root, checkout, common)
    if not repo.setup:
        return
    try:
        with process.group(["sh", "-c", repo.setup], cwd=checkout, stdin=subprocess.DEVNULL) as child:
            code = child.wait(timeout=SETUP_WAIT)
    except subprocess.TimeoutExpired:  # its group is killed as the block is left
        code = None
    if code != 0:
        ended = f"gave no answer in {SETUP_WAIT} s" if code is None else f"exited {code}"
        failed = Marked((f"repo {repo.name}'s setup {ended} in {checkout}; correct what it said above",))
        raise Refusal(*failed.marked("Its setup", Written(repo.setup)))
    _say(f"setup: ran repo {repo.name}'s in {checkout}")


def _submodules(root: Path, checkout: Path, common: Path) -> None:
    """The submodules of the checkout `checkout`, of the project `root`, whose git directory is `common`: each
    initialised and checked out at the commit it records by the owner's own git there, which registers it in
    their config as their own `git submodule update --init` does, by their settings (a fork's url, a
    `submodule.active` pathspec, an include, the remote a relative URL resolves against, whatever its name),
    with no remote URL of steward's, bounded by the growth of `common`; then each of theirs the same way, as
    git's `--recursive` goes; but for each the owner keeps as it is, which resume leaves alone and names, with
    why, as git's init would turn one they turned off on again. By the owner's settings, as their git in
    `checkout` reads them (`dispatch.settings`): one they turned off (`submodule.<name>.active` false, or
    `submodule.active` set and not matching it), and one whose update mode, as git's update takes it (their
    `submodule.<name>.update`, else the `.gitmodules` one), is anything but checkout, but for merge or rebase
    on one not yet checked out, which git checks out (`none` keeps it; resume runs no rebase, merge or command
    of theirs), named by the key, its value and the file git reads it from, with no word of who wrote it,
    which git does not record. By its state (`_kept`): one whose HEAD is on a branch, or holds the owner's
    work."""
    git = functools.partial(dispatch.git, cwd=checkout)
    gitmodules = str(checkout / ".gitmodules")  # one file alone, as git never follows its includes
    found = dispatch.settings(root, Path("/"), r"^submodule\..+\.(path|update)$", "--file", gitmodules)
    declared = {key: (value or "", where) for key, value, where in found}
    names = {
        path: key.removeprefix("submodule.").removesuffix(".path")
        for key, (path, _) in declared.items()
        if key.endswith(".path")
    }
    literal = [(":(literal)", Written(path)) for path in names]
    staged = git("ls-files", "--stage", "-z", "--", *literal, errors="surrogateescape") if literal else ""
    recorded = {}
    for entry in filter(None, staged.split("\0")):
        meta, _, path = entry.partition("\t")
        mode, sha, _ = meta.split(" ")
        if mode == "160000":  # a gitlink, which git checks out
            recorded[path] = sha
    bools = dispatch.settings(root, checkout, r"^submodule\..+\.active$", kind="bool-or-str")
    active = {key: value for key, value, *_ in bools}
    updates = dispatch.settings(root, checkout, r"^submodule\..+\.update$")
    modes = {key: (value or "", where) for key, value, where in updates}
    specs = [
        Written(spec) for _, spec, *_ in dispatch.settings(root, checkout, r"^submodule\.active$") if spec
    ]
    matched = git("ls-files", "-z", "--", *specs, errors="surrogateescape").split("\0") if specs else []
    updated = []
    for path, name in sorted(names.items()):
        if (sha := recorded.get(path)) is None:  # no gitlink there: git checks nothing out
            continue
        sub = checkout / path
        fresh = not os.path.lexists(sub / ".git")  # as git's update tells one it clones
        update = f"submodule.{name}.update"  # git's mode: the owner's key, else the .gitmodules one
        mode, where = modes.get(update) or declared.get(update) or ("checkout", None)
        if active.get(key := f"submodule.{name}.active") == "false":
            why = f"the owner turned it off ({key} is false)"
        elif key not in active and specs and path not in matched:
            why = "the owner's submodule.active does not match it"
        elif mode != "checkout" and not (fresh and mode in ("merge", "rebase")):  # git checks those out
            why = f"{update} is {mode} in {where}"  # what git shows, never a guess at who wrote it
        elif fresh or not (why := _kept(sub, sha)):
            updated.append(path)
            continue
        _say(f"submodules: {sub} is left as it is: {why}")
    if not updated:
        return
    paths = ((":(literal)", Written(path)) for path in updated)
    git("submodule", "update", "--init", "--", *paths, remote=True, grows=common)
    for path in updated:  # each of theirs, by its own git, which reads its own config, the owner's settings
        sub = checkout / path
        if os.path.lexists(sub / ".gitmodules"):
            asked = ("rev-parse", "--path-format=absolute", "--git-common-dir")
            own = dispatch.git(*asked, cwd=sub, errors="surrogateescape")
            _submodules(root, sub, Path(own))


def _kept(sub: Path, sha: str) -> str | None:
    """Why the owner keeps the checked-out submodule `sub` at its HEAD, which an update moves to its recorded
    commit `sha`: its HEAD is on a branch of theirs, named by its full ref less `refs/heads/`, never
    `--short`'s, which reads `heads/<name>` when a tag has the branch's name (as `handoff._branch`), or holds
    a commit that neither `sha` nor any remote-tracking branch there holds, their own work; else None."""
    if ref := dispatch.git("symbolic-ref", "--quiet", "HEAD", cwd=sub, ok=(0, 1)):
        return f"its HEAD is on the owner's branch {ref.removeprefix('refs/heads/')}"
    head = dispatch.git("rev-parse", "--verify", "--quiet", "HEAD", cwd=sub, ok=(0, 1))
    listed = ("rev-list", "--max-count=1", "--ignore-missing", head, "--not", "--remotes", sha, "--")
    if head and head != sha and dispatch.git(*listed, cwd=sub):
        return f"its HEAD, {head[:12]}, holds commits no remote-tracking branch there has"
    return None


def _secrets(root: Path, project: config.Config, environ: dict[str, str]) -> None:
    """Step 5's check of the backend `[secrets] backend` names, which never prompts: none is used while
    `secrets.agent_prefix` is empty (doctor's rule). For keepassxc a project with no vault yet is warned of
    (`secret.unmade`, #584); with one, the key file must be here, as it never syncs, and the agent the owner
    unlocks (#373), or one the OS keyring starts (#447), answer for the prefix, else a warning names why none
    does and both remedies, or, for an agent steward cannot ask, as its folder cannot be reached, the cause
    and fix `secret.CAUSES` names for that step's errno; for secret-service, a
    lookup through the owner's desktop keyring, by `secret-tool` where doctor finds it, answer, else a
    warning. The lookup matches no entry and its output goes nowhere, so no value is read."""
    prefix = project.agent_prefix
    if not prefix:
        _say("secrets: none used, as secrets.agent_prefix is empty")
        return
    if project.secret_backend == "keepassxc":
        if secret.unmade(root):
            _say(f"WARN: secrets: {secret.UNMADE}")
            return
        key = root / "local" / "keys" / "agents.keyx"
        if not dispatch.probe(stat.S_ISREG, key):
            raise Refused(
                f"the vault's key file {key} is not here, as it never syncs; copy it from a machine that has "
                "it, out of band, mode 600"
            )
        try:  # each step that reaches the agent refuses by its errno, its cause and fix (`secret.CAUSES`)
            secret._asked(root, {"list": prefix.rstrip("/"), "lane": None}, environ)
        except Refusal as error:
            unlock = "the owner unlocks the vault with `steward secret unlock` at their own terminal"
            if isinstance(error, secret.NoAgent):
                none = "WARN: secrets: no agent holds the vault unlocked, so no lane reads a secret: "
                _say(log.recordable(none, *parts(error)))
            else:
                said = Marked((f"WARN: secrets: the agent does not answer for {prefix}: ", *parts(error)))
                _say(log.recordable(*said.then(f"; {unlock}")))
            return
        _say(f"secrets: keepassxc: the key file is here and the agent answers for {prefix}")
        return
    tool = secret.located("secret-tool", project.secret_tool)
    if tool is None:
        _say("WARN: secrets: secret-tool is not found, so no secret reaches a lane; set secrets.secret_tool")
        return
    argv = [tool, "lookup", "steward-resume", "probe"]  # no entry has it: an answer is no match
    pipes = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.PIPE}
    try:
        with process.group(argv, **pipes) as child:
            _, err = child.communicate(timeout=secret.WAIT)
        said = err.decode(errors="replace").strip() or (None if child.returncode in (0, 1) else "nothing")
    except subprocess.TimeoutExpired:  # its group is killed as the block is left
        said = f"nothing in {secret.WAIT} s: it may be locked or waiting on a prompt"
    except OSError as error:
        said = error.strerror or str(error)
    if said is not None:
        unanswered = Marked(("WARN: secrets: the desktop keyring gave secret-tool no answer",))
        _say(log.recordable(*unanswered.marked("It said", Written(said))))
        return
    _say(f"secrets: secret-service: the desktop keyring answers, through {tool}")


def _run(root: Path, project: config.Config, previous: lease.Lease | None, environ: dict[str, str]) -> None:
    """Step 7: a coordinator run of this host's own at the epoch it holds: under Orca a new Orca Run, made and
    bound to its coordinator terminal (`orca.fresh_run`), never the one the old machine coordinated; kept by a
    run again while that terminal is still bound to it. The old run, the previous holder's at its epoch, is
    recorded ended (`run.ended`), unless a `run.ended` of it is in the log: its own handoff's, or a resume's
    of it. A run of this host's that a `run.ended` after its start ended is never kept: a new one starts. A
    run event whose data holds a key of a type steward never writes there, which the synced logs may hold, is
    an invalid line the cache skips with a warning (`events.SHAPES`), so nothing of it reaches what resume
    writes."""
    here, epoch = events.host_id(root, environ, create=True), events.latest(root, environ)[1]
    connection = cache.refresh(root)
    try:
        rows = connection.execute(
            f"SELECT id, host, epoch, kind, data FROM events WHERE kind IN ('run.started', 'run.ended') AND "
            f"NOT ({cache.FENCED}) ORDER BY hlc, host, id"
        ).fetchall()
    finally:
        connection.close()
    runs = [(row["host"], row["epoch"], row["kind"], lanes.event_data(row)) for row in rows]

    def ends(event: tuple, of: tuple) -> bool:  # a `run.ended` of the run at `of`, (host, epoch)
        # The run its data names, as a resume's names the one it took over from; else its own host's, as a
        # handoff's ends the run of the host that writes it
        host, at, kind, data = event
        named = (data["host"], data.get("epoch")) if "host" in data else (host, at)
        return kind == "run.ended" and named == of

    if previous is not None:
        of = (previous.host, previous.epoch)
        if not any(ends(event, of) for event in runs):
            old = [
                data.get("run") for host, at, kind, data in runs if kind == "run.started" and (host, at) == of
            ]
            data = {"run": old[-1] if old else None, "host": previous.host, "epoch": previous.epoch}
            events.append(root, "run.ended", actor="root", data=data, environ=environ)
        _say(f"run: {previous.host}'s run at epoch {previous.epoch} is recorded as ended")
    kept = None  # this host's last start at its epoch, while no `run.ended` of that run follows it
    for event in runs:
        if event[2] == "run.started" and event[:2] == (here, epoch):
            kept = event[3]
        elif ends(event, (here, epoch)):
            kept = None
    chosen, reason = environment.backend(project.backend, orca.in_terminal(environ, root))
    if chosen == "orca":  # only with the evidence that this is the root's coordinator terminal (#124)
        at, why = orca.coordinator(environ)
        if at is None or not events.same(at, root):
            elsewhere = "the orca backend is chosen, but this is no Orca terminal of the root's coordinator ("
            raise Refusal(elsewhere, *why, f"); run `steward resume` in one at {root}")
        orcabackend.require(environ, reason)
        try:
            run = orca.fresh_run(environ, root, f"steward {root.name}", kept and kept.get("run"))
        except orca.OrcaError as error:
            raise Refusal("Orca: ", *orcabackend.said(error)) from None
    else:
        run = None
    if kept is None or kept.get("run") != run or kept.get("backend") != chosen:
        events.append(
            root, "run.started", actor="root", data={"run": run, "backend": chosen}, environ=environ
        )
        _say(f"run: started a coordinator run here ({chosen}{f', Orca Run {run}' if run else ''})")
    else:
        _say(f"run: this host's coordinator run goes on ({chosen}{f', Orca Run {run}' if run else ''})")


def _report(root: Path, zone: zoneinfo.ZoneInfo, environ: dict[str, str]) -> None:
    """Step 8: `steward now`, whose re-dispatch list names each lane `handoff --park` parked, with its
    `steward lane redispatch` command."""
    connection = cache.refresh(root)
    try:
        found = now.sections(root, connection, zone, environ)
    finally:
        connection.close()
    now.show(found)
    _say("resumed: this machine coordinates the project now")


# `steward watch tool`: step 1 alone, again and again, while a root coordinates here (#585).
# `since`: when (`time.monotonic`) the tries that fail for now began
_FAILING: dict[str, float] = watch.KEPT.setdefault("failing", {})


def _tick(root: Path, environ: dict[str, str], *_) -> None:
    """Update the tool (`_tool`), and say in the log why it cannot be (`tool.stuck`), once per state until it
    holds origin's commit and is installed again (`tool.updated`), whatever fails between: by the log, so a
    watcher started again says nothing twice. A state is the checkout's HEAD, when its code was written, if
    that was tried, and steward's own words, which name the commit tried on origin: never what git or a trial
    said, which may differ each time. What the next try may find gone, any error but a refusal, is a line on
    stderr, as any failed tick's, until it has lasted LASTING: then it is said so too, whatever it is."""
    host = events.host_id(root, environ, create=True)
    connection = cache.refresh(root)
    try:
        rows = cache.query(connection, kind="tool", host=host, actor="monitor:tool")
    finally:
        connection.close()
    since = itertools.takewhile(lambda row: row["kind"] == "tool.stuck", reversed(rows))
    told = {lanes.event_data(row).get("cause") for row in since}
    written = 0
    try:
        said, changed, installs = _tool(root, output=2)  # stdout holds only the watcher's lines
        if changed:  # maybe by a hand, which nothing tried
            written = sum(watch.changed() or ())  # another number after each save
            fix = "undo or correct the change there; if only the hand-over is missing, start the root again"
            _tried(dispatch.CHECKOUT, f"in {dispatch.CHECKOUT}", fix)
    except Exception as error:  # of any kind, as a commit may hold anything: none ends this watcher
        why = Marked(parts(error))
        if isinstance(error, (Refused, config.ConfigError)) and not isinstance(error, watch.Later):
            _FAILING.clear()  # origin answered
        elif time.monotonic() < _FAILING.setdefault("since", time.monotonic()) + LASTING:
            watch.say("tool", error, "tool")
            return
        else:
            lasting = (
                f"{dispatch.CHECKOUT}, the tool's own checkout, could not be updated for "
                f"{clock.span(LASTING)}, so this host may run old code; clear what stops it",
            )
            why = Marked(lasting).marked("The last try said", *map(Written, why))
        head = ""
        with contextlib.suppress(*watch.ERRORS):  # none where the tool has no checkout steward may ask
            shown = ("rev-parse", "HEAD", "--symbolic-full-name", "HEAD")  # its commit, and its branch
            head = dispatch.source_git(handoff._tool()[0], *shown, check=False)
        cause = plain.fitted(Written(head), f" {written}: ", *why.split()[0])
        if cause in told:
            return
        kind, data = "tool.stuck", {"cause": cause, "text": plain.fitted(*why)}
    else:
        _FAILING.clear()
        if not (installs or told):
            return
        kind, data = "tool.updated", {"text": said}
    who = {"actor": "monitor:tool", "subject": f"tool:{dispatch.CHECKOUT.name}"}
    events.append(root, kind, **who, data=data, environ=environ, inline=("cause",))


watch.WATCHERS["tool"] = watch.Watcher(
    "TOOL once when steward's own checkout cannot follow its branch on origin, with the fix; else it "
    "fast-forwards the checkout and runs its install, and the watchers and the relay go on with the new code",
    {"tool.stuck": "TOOL"},
    _tick,
    interval=300.0,
)
