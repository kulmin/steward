"""`steward resume [--steal --reason <why>]`: the machine taking over continues from the synced state (DESIGN
§6.6).

Every run makes every step, in DESIGN's order, each against the state at that moment and each safe to make
again, so a run again after any refusal checks the state as it is then; there is no shortcut: the tool, the
sync, the lease, the code, memory and secrets, the cache, the run and the report. A step refuses at the first
fact it checked that fails, naming it and a remedy that is safe in every state that reaches it, and what
steward cannot look at is never read as absent: every probe is handoff's (`handoff._is`, `_listed` and
`_unlooked`), and so is the sync check's code, its one lookup of the Syncthing folder (`handoff._folder`) and
of the devices sharing it (`handoff._peers`), with `syncthing`'s one needed set (`needed`) and matcher. No
run mixes the tool's old code and its new: when step 1 changes the tool, resume runs again from the start, in
a fresh process on the new code (`_again`), as every step is safe to make again. Nothing resume makes sits in
the synced folder before its exclusion is in effect: step 4's registration and `.stignore` block come before
step 1 (`_projects`), and a clone is made under a name that block excludes (`syncthing.STAGING`). A refusal
once this host holds the lease says so, and how to go on.
"""

from __future__ import annotations

import argparse
import functools
import os
import stat
import subprocess
import sys
import zoneinfo
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from typing import NoReturn, TypeVar

from steward import (
    cache,
    config,
    dispatch,
    environment,
    events,
    handoff,
    init,
    lanecmd,
    lanes,
    lease,
    log,
    now,
    orca,
    orcabackend,
    process,
    secret,
    syncthing,
    watch,
)
from steward.config import ConfigError
from steward.dispatch import Denied, Marked, Refusal, Refused, Written, parts
from steward.project import register, registry_path, resolve

INSTALLED = "installed"  # in `local/`: the tool's commit this host last ran `install` at for the project
INSTALL_WAIT = 600  # seconds the tool's `install` may take
SETUP_WAIT = 3600  # seconds a repo's `setup` may take, as long as a lane's whole checkout (`dispatch`)
PAGE = 1000  # files of Syncthing's need list in one answer
STOPS = frozenset({".git", "node_modules", "src"})  # what the scan of ~/Projects never enters
AGAIN = "; `steward resume` again is safe"
STEAL = "only with the owner's explicit OK, `steward resume --steal --reason \"<the owner's words>\"`"
WITHOUT = "taken over without it, by --steal"  # the warning of what the owner's steal goes on without
# The lines around steward's block in ~/Projects/.stignore (DESIGN §6.3); each line outside is the owner's
BEGIN = b"// steward: its block begins; steward writes it anew from each project.toml under ~/Projects"
END = b"// steward: its block ends; every line outside the block is the owner's, kept as it is"
KINDS = {stat.S_IFDIR: "a directory", stat.S_IFREG: "a file", stat.S_IFLNK: "a link"}
# The types of the data keys of a `run.started` and a `run.ended` that steward reads (`_run`)
SHAPES = {"run": (str, type(None)), "backend": (str,), "host": (str,), "epoch": (int,)}
_say = handoff._say
T = TypeVar("T")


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
        print(log.inert(f"steward resume: {lanecmd.recordable(*refusal)}"), file=sys.stderr)
        return 1
    return 0


def _resume(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> None:
    project = config.load(root)
    handoff._readable(root)  # first, as the cache, the lanes and every check read what it covers
    zone = zoneinfo.ZoneInfo(project.timezone)
    _projects(root, environ)  # before step 1, which writes `local/`, and the arbiter's clone in step 2
    if _tool(root, environ):
        _again(args)
    checked = _synced(root, project, args.steal, environ)
    epoch, previous = _lease(root, project, args, environ, zone, checked)
    try:
        _vouch(root, previous)
        init._repository(root)  # this machine's own, which Syncthing never carries: Orca hosts the root in it
        for repo in project.repos:
            _repo(root, repo)
        _say("code: every repo is cloned or fetched, its submodules initialised and its setup run")
        _written(init.claude_memory(root, environ), stat.S_IFLNK, lambda: init.link_memory(root, environ))
        for warning in init.memory_overrides(root, environ):
            _say(f"WARN: {warning}")
        _secrets(root, project)
        cache.refresh(root, rebuild=True).close()
        _say(f"cache: rebuilt from the logs; this host's events take clocks above {events.latest(root)[0]}")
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


def _tool(root: Path, environ: dict[str, str]) -> bool:
    """Step 1: the tool's checkout, at its project's `src/<name>` (`handoff._tool`), fast-forwarded to its
    branch on origin, through steward's own git directory for it and asked of GitHub at its slug, never by
    what its own config names; then its `install` runs when the commit it is at is not the one this host last
    installed for the project (`INSTALLED`), so a run again after an install that failed installs again.
    Whether the fast-forward changed the tool's commit, so this run's code is the old one."""
    dispatch.repository(dispatch.CHECKOUT)  # an archive copy refuses so, before where it is
    tool, slug = handoff._tool()
    git = functools.partial(dispatch.source_git, tool)
    if not (branch := handoff._branch(tool)):
        raise Refused(
            f"{tool}, the tool's own checkout, is on no branch, so steward cannot tell what to pull; put its "
            "commits on a branch (`git switch -c <name>`), or switch to the branch that holds them"
        )
    ref = ("refs/heads/", Written(branch))
    common = dispatch.common_dir(tool)
    url = dispatch.origin_url(common, slug)
    # ls-remote lists each ref whose tail its pattern matches, a glob (`refs/heads/a/refs/heads/<branch>`):
    # only the line of the exact name is the branch's
    listed = (line.partition("\t") for line in git("ls-remote", url, ref, remote=url).split("\n"))
    tip = next((sha for sha, _, name in listed if name == f"refs/heads/{branch}"), "")
    if not tip:
        unknown = Marked(
            (f"origin has no branch of the name {tool}'s is, so steward cannot tell what to pull; push it",)
        )
        raise Refusal(*unknown.marked("Its branch", Written(branch)))
    git(*dispatch.FETCH, url, tip, remote=url, grows=common)
    started = git("rev-parse", "HEAD")
    try:
        git("merge", "--ff-only", "--quiet", tip, writes=[ref])
    except dispatch.Failed as failed:
        stuck = (
            f"{tool}, the tool's own checkout, cannot fast-forward to its branch on origin: they have "
            "diverged, or a change there is in the way; rebase it onto origin's (`git pull --rebase`), or "
            "commit your change, which keeps your commits"
        )
        raise Refusal(*Marked((stuck,)).marked("Git said", parts(failed)[-1])) from None
    head = git("rev-parse", "HEAD")
    record = events.local_dir(root) / INSTALLED
    try:
        installed = events.contents(record, whose="steward", top=events.local_dir(root)).decode(
            errors="replace"
        )
    except FileNotFoundError:
        installed = None
    except OSError as error:  # a link or a FIFO there refuses with its own line (`events.planted`)
        if error.strerror:
            handoff._unlooked(error)
        raise
    if installed == f"{head}\n":
        _say(f"tool: {tool} is at origin's {branch}, {head[:12]}, installed")
        return head != started
    try:
        with process.group([str(tool / "install")], cwd=tool, stdin=subprocess.DEVNULL) as child:
            code = child.wait(timeout=INSTALL_WAIT)
    except FileNotFoundError:
        raise Refused(f"{tool}, the tool's own checkout, has no `install`; check it out whole") from None
    except subprocess.TimeoutExpired:  # its group is killed as the block is left
        raise Refused(f"the tool's `install` gave no answer in {INSTALL_WAIT} s; run it yourself") from None
    if code:
        raise Refused(f"the tool's `install` exited {code}; correct what it said above")
    _written(record, stat.S_IFREG, lambda: events.replace(record, f"{head}\n", top=events.local_dir(root)))
    _say(f"tool: {tool} is at origin's {branch}, {head[:12]}, and installed again")
    return head != started


def _again(args: argparse.Namespace) -> NoReturn:
    """Resume again from the start, with the same arguments, in a fresh process on the tool's new code (its
    launcher, `bin/steward`, under this interpreter), once step 1 has changed the tool: so no module of the
    old code runs beside one of the new, which this process would import later. Every step is safe to make
    again, and step 1 then finds the tool at origin's commit, installed, and goes on."""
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
    copies = sorted(
        path
        for path, relative in handoff.walk(root, repos)
        if syncthing.CONFLICT in relative.name and not syncthing.excluded(relative, repos)
    )
    if copies:
        two = "a Syncthing conflict copy is there, as two machines wrote one file; merge it into that file"
        raise Refusal(*Marked((f"{two}, then remove the copy",)).marked("The copy", Written(str(copies[0]))))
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
    except handoff.SHAPE:
        raise syncthing.Unreachable(handoff.UNREAD) from None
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
    if (arbiter := _arbiter(root, project)) is None:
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
    if (arbiter := _arbiter(root, project)) is None:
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
        if mine is not None and mine.host == here and not mine.released_at:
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


def _projects(root: Path, environ: dict[str, str]) -> None:
    """Step 4's first part, made before step 1, as §6.3 has it before anything is cloned: every project under
    ~/Projects registered and steward's block of `~/Projects/.stignore` written anew from them (`_scan`,
    `_ignored`), so what resume makes after it, `local/` and each clone, its staging name too, is excluded
    from the synced folder before it is there: Syncthing reads `.stignore` again before each scan, on Linux
    and macOS alike. Refused first unless the Syncthing folder that holds the root is ~/Projects itself
    (`handoff._folder`, DESIGN §6.1), as no other folder reads that `.stignore`, and unless the scan reaches
    the root, as no block would exclude what resume makes in a root it does not, nor where a project's `src`,
    `local` or `src/<repo>` is a link, as the block excludes each by its path alone (`handoff.unlinked`),
    steward's own project too. Each `[[repos]]` checkout is
    then cloned or fetched in step 4 (`_repo`)."""
    projects = Path(environ.get("HOME") or Path.home()) / "Projects"
    shared = Path(handoff._folder(root, environ)[1]["path"]).expanduser()
    if not events.same(shared, projects):
        elsewhere = (
            f"the Syncthing folder that holds {root} is not {projects}, whose .stignore steward writes, so "
            f"what resume makes there would sync; share {projects} as the folder instead"
        )
        raise Refusal(*Marked((elsewhere,)).marked("The folder", Written(str(shared))))
    roots, others = _scan(projects)
    if not any(events.same(found, root) for found in roots):  # so no block would exclude what resume makes
        raise Refused(
            f"steward's scan of {projects} does not reach {root}, as it enters no project, checkout, .git, "
            "node_modules or src/ on its way, so no block of .stignore would exclude what resume makes "
            "there; move the project where the scan reaches it"
        )
    blocks: dict[PurePosixPath, set[str]] = {PurePosixPath("steward"): {"steward"}}  # steward's always
    for found in [*roots, root]:
        if _written(registry_path(environ), stat.S_IFREG, functools.partial(register, found, environ)):
            _say(f"registered: {found}")
    for found in roots:  # each validated whole, as its own commands read it, refusing by file and key
        try:
            names = {repo.name for repo in config.load(found).repos}
        except ConfigError as error:
            raise Refusal(
                f"steward cannot read the repos of {found / 'project.toml'}: ", *parts(error)
            ) from None
        blocks.setdefault(PurePosixPath(*found.relative_to(projects).parts), set()).update(names)
    for at, names in blocks.items():  # each path the block excludes is the one steward writes to
        handoff.unlinked(projects / at, names)
    others = [PurePosixPath(*other.relative_to(projects).parts) for other in others]
    _ignored(projects / ".stignore", blocks, others)
    _say(f"projects: {len(roots)} under {projects} registered, and steward's block of .stignore written")


def _scan(projects: Path) -> tuple[list[Path], list[Path]]:
    """The project roots under `projects` (each directory that holds a project.toml) and the other git
    checkouts there (each that holds a `.git` and no project.toml), by one walk, bounded: it enters neither,
    since a project's root holds its own (§5) and a checkout is excluded whole, nor a `.git`, a `node_modules`
    or a `src/` anywhere (`STOPS`), nor Syncthing's own (`syncthing.own`), whose `.stversions` keeps old
    copies of projects. A directory steward cannot list refuses (`handoff._unlooked`), and so does
    a project or a checkout with a line break in a name of its path under `projects`, an ancestor's too, as
    no `.stignore` line can hold one."""
    roots, others = [], []
    for top, directories, files in dispatch.walk(projects, onerror=handoff._unlooked):
        at = Path(top)
        if "project.toml" in files and handoff._is(stat.S_ISREG, at / "project.toml"):
            roots.append(at)
        elif ".git" in (*directories, *files) and at != projects:
            others.append(at)
        else:
            directories[:] = sorted(n for n in directories if n not in STOPS and not syncthing.own(n))
            continue
        directories[:] = []
        # Each name of its path under ~/Projects is in its .stignore line, an ancestor's too
        names = at.relative_to(projects).parts
        if broken := next((n for n, name in enumerate(names, 1) if any(c in name for c in "\r\n")), None):
            named = projects.joinpath(*names[:broken])
            raise Refused(
                f"{named} holds a line break in its name, which no .stignore line can hold; rename it"
            )
    return roots, others


def _ignored(path: Path, blocks: dict[PurePosixPath, set[str]], others: list[PurePosixPath]) -> None:
    """`~/Projects/.stignore` with steward's block (`syncthing.ignores` of `blocks` and `others`) between its
    marker lines (`BEGIN`, `END`) written anew, by a rename, never through a link, and every other line the
    owner's, kept byte for byte (DESIGN §6.3): a file without the markers keeps all it holds, after the block,
    so the block's exclusions come before any `!` line of the owner's. Markers out of their one pair refuse,
    naming the fix; so does anything there but a file. Before it is written, the whole file it will be is
    read as Syncthing's first match reads it (`syncthing.decides`) against one probe of each exclusion §6.3
    requires: each whole-tree name wherever it is, each name with a whole-tree suffix as a class, which only
    a line that excludes every such name proves (`suffix`), each project's block (`blocked`) and each
    other checkout, each with all below it. A probe the file does not provably ignore refuses, naming the
    line that decides it, an owner's above the block, as the block ignores each probe; or, where none
    does, the checkout whose name no line can hold, as Syncthing reads each line without the spaces at its
    ends."""
    if (other := _other(path, stat.S_IFREG)) is not None:
        raise other
    try:
        kept = events.contents(path)
    except OSError as error:  # none there holds no line; any other look that fails refuses
        handoff._unlooked(error)
        kept = b""
    lines = kept.splitlines(keepends=True)
    begins, ends = (
        [n for n, line in enumerate(lines) if line.rstrip(b"\r\n") == marker] for marker in (BEGIN, END)
    )
    block = syncthing.ignores(blocks, others).encode(errors="surrogateescape")
    ours = b"".join((BEGIN, b"\n", block, END, b"\n"))
    if not begins and not ends:
        text = ours + kept
    elif len(begins) == len(ends) == 1 and begins[0] < ends[0]:
        text = b"".join(lines[: begins[0]]) + ours + b"".join(lines[ends[0] + 1 :])
    else:
        raise Refused(
            f"{path} holds {len(begins)} begin and {len(ends)} end lines of steward's block, where it keeps "
            "one of each, in that order; remove the stray marker lines, or the block whole with its markers, "
            "and steward writes it anew"
        )
    read = [line.decode(errors="surrogateescape") for line in text.split(b"\n")]
    probes = [
        *(
            (str(path.parent / each), each.parts, False, False)
            for each in [*syncthing.blocked(blocks), *others]
        ),
        *((f"each {name} under {path.parent}", (name,), True, False) for name in (".git", *syncthing.TREE)),
        *((f"each *{end} file under {path.parent}", (end,), True, True) for end in syncthing.SUFFIXES),
    ]
    for what, names, anywhere, suffix in probes:
        if (decided := syncthing.decides(read, names, anywhere, suffix)) is not None and decided[1]:
            continue
        if decided is None or decided[0] >= (begins[0] if begins else 0):  # the block's own line is no match
            raise Refused(
                f"no line of {path} can exclude {what}, as Syncthing reads each line without the spaces at "
                "its ends; rename it so no space ends its name"
            )
        before = (
            f"{path} line {decided[0] + 1}, above steward's block, may let {what} back into the sync, as "
            "Syncthing's first matching line decides; move that line below the block"
        )
        raise Refusal(*Marked((before,)).marked("The line", Written(read[decided[0]].strip())))
    _written(path, stat.S_IFREG, lambda: events.replace(path, text, top=path.parent))


def _arbiter(root: Path, project: config.Config) -> tuple[Path, str] | None:
    """The lease's arbiter checkout and origin's URL (`lease.origin`), through which steps 2 and 3 read the
    lease, the checkout cloned first when it is not here (`_cloned`), as on a machine that takes the project
    over for the first time; None with no arbiter."""
    repo = lease.arbiter(project)
    if repo is None:
        return None
    _cloned(root, repo)
    return lease.origin(root, repo)


def _cloned(root: Path, repo: config.Repo) -> Path:
    """The `[[repos]]` checkout `src/<name>`, cloned from GitHub at its slug when nothing is there, by a clone
    into a dot-name beside it (`syncthing.STAGING`), which `.stignore` excludes, that becomes it whole by a
    rename in one directory, so on one filesystem, and a clone cut off leaves nothing a run again reads as the
    checkout. What a clone cut off left there is deleted, never a link, nor through one: a link there, which
    steward never makes, refuses, and so does what the delete could not remove. The clone is bounded by its
    progress, the growth of what it makes (`dispatch.git`'s `grows`)."""
    checkout = root / "src" / repo.name
    # Handoff's probe of whether a checkout is cloned here, a link at `src` or here refused before it
    # (`handoff.unlinked`); a rename onto anything else that is there (a file) fails, so it is never replaced
    if not handoff._is(stat.S_ISDIR, checkout):
        url = f"https://github.com/{repo.slug}.git"
        staging = checkout.with_name(syncthing.STAGING.format(repo.name))
        _written(checkout.parent, stat.S_IFDIR, lambda: checkout.parent.mkdir(exist_ok=True))
        if handoff._is(stat.S_ISLNK, staging, follow=False):
            raise Refused(
                f"{staging} is a link, which steward never makes there, so it neither deletes it nor clones "
                "there; move it away"
            )
        dispatch.delete(Path(events.real(staging.parent)) / staging.name)
        if handoff._is(bool, staging, follow=False):  # anything there still, as a mode is never 0
            left = f"{staging} holds what a clone cut off left, which steward could not delete"
            raise Refusal(*Denied((left,), str(staging)).then(", or move it away"))
        # Named origin, as every read after it names it, whatever the owner's `clone.defaultRemoteName`
        clone = ("clone", "--no-recurse-submodules", "--origin", "origin", url, str(staging))
        dispatch.git(*clone, cwd=checkout.parent, remote=url, grows=staging)
        _written(checkout, stat.S_IFDIR, lambda: os.rename(staging, checkout))
        _say(f"cloned: {checkout}")
    return checkout


def _repo(root: Path, repo: config.Repo) -> None:
    """One `[[repos]]` checkout, cloned when it is not here (`_cloned`), else, through steward's own git
    directory for it, its default branch fetched into its remote-tracking ref (`dispatch._fetch`); then its
    submodules initialised and updated but for those the owner keeps as they are (`_submodules`), refused
    first where origin has several URLs, and its `setup` run. Its fetch and submodule updates are bounded by
    the growth of its git directory, which holds its submodules' (`modules/`), and each repository either
    makes is whole, as the owner's git needs it (`dispatch.git`'s `grows`)."""
    checkout = _cloned(root, repo)
    common = dispatch.common_dir(checkout)  # a checkout with no .git refuses
    url = dispatch.origin_url(common, repo.slug)
    branch = Written(repo.default_branch)
    refs = (("refs/heads/", branch), ("refs/remotes/origin/", branch))
    dispatch._fetch(checkout, url, *refs, grows=common)
    # Git resolves a submodule's relative URL against origin's last URL, which of several is no clear choice
    if len(urls := _config(checkout, r"^remote\.origin\.url$")) > 1:
        raise Refused(
            f"origin has {len(urls)} URLs in the config git reads in {checkout}, so which one a submodule's "
            f"relative URL resolves against is ambiguous; keep one, `git -C {checkout} config --show-origin "
            "--get-all remote.origin.url` naming the file of each"
        )
    _submodules(checkout, common)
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


def _submodules(checkout: Path, common: Path) -> None:
    """The submodules of the checkout `checkout`, whose git directory is `common`: each initialised and
    checked out at the commit it records by the owner's own git there, which registers it in their config as
    their own `git submodule update --init` does, by their settings (a fork's url, a `submodule.active`
    pathspec, an include, the remote a relative URL resolves against, whatever its name), with no remote URL
    of steward's, bounded by the growth of `common`; then each of theirs the same way, as git's
    `--recursive` goes; but for each the owner keeps as it is, which resume leaves alone and names, with why,
    as git's init would turn one they turned off on again. By the owner's settings, as their git in
    `checkout` reads them (`_config`): one they turned off (`submodule.<name>.active` false, or
    `submodule.active` set and not matching it), and one whose update mode, as git's update takes it (their
    `submodule.<name>.update`, else the `.gitmodules` one), is anything but checkout, but for merge or rebase
    on one not yet checked out, which git checks out (`none` keeps it; resume runs no rebase, merge or command
    of theirs), named by the key, its value and the file git reads it from, with no word of who wrote it,
    which git does not record. By its state (`_kept`): one whose HEAD is on a branch, or holds the owner's
    work."""
    git = functools.partial(dispatch.git, cwd=checkout)
    gitmodules = str(checkout / ".gitmodules")  # one file alone, as git never follows its includes
    found = _config(Path("/"), r"^submodule\..+\.(path|update)$", "--file", gitmodules)
    declared = {key: (value, where) for key, value, where in found}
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
    active = {key: value for key, value, _ in _config(checkout, r"^submodule\..+\.active$", "--type=bool")}
    modes = {key: (value, where) for key, value, where in _config(checkout, r"^submodule\..+\.update$")}
    specs = [Written(spec) for _, spec, _ in _config(checkout, r"^submodule\.active$") if spec]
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
            own = dispatch.git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=sub)
            _submodules(sub, Path(own))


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


def _config(at: Path, pattern: str, *how: str) -> list[tuple[str, str, Path]]:
    """Each key that `pattern` matches, its value and the file git reads it from (`--show-origin`'s, which
    names the repository's own config relative to `at`, its top level), in git's order, as git in `at` reads
    it `how` (`--type=bool`): the owner's settings by git's own resolution, of every file their git there
    reads, the repository's config and each file an include or a conditional include of theirs names too, so
    its last value is the one git takes; or of one file alone (`--file <f>`), steward's own config or a
    `.gitmodules`, none for a file that is not there. A lane may write the repository's config, so an
    include of a lane's, but it can set each key there itself: what its includes add is what a lane's line
    there could say, read by a git that runs nothing, bounded (`dispatch.git`)."""
    shown = ("config", "-z", "--show-origin", *how, "--get-regexp", pattern)
    found = dispatch.git(*shown, cwd=at, ok=(0, 1), errors="surrogateescape").split("\0")[:-1]
    # Each entry is its origin, `file:<path>` (steward's git takes no `-c` or GIT_CONFIG_* of anyone's), then
    # the key and value
    return [
        (*entry.partition("\n")[::2], at / origin.removeprefix("file:"))
        for origin, entry in zip(found[::2], found[1::2], strict=True)
    ]


def _secrets(root: Path, project: config.Config) -> None:
    """Step 5's check of the backend `[secrets] backend` names, which never prompts: none is used while
    `secrets.agent_prefix` is empty (doctor's rule). For keepassxc the key file must be here, as it never
    syncs, and the agent the owner unlocks (#373) answer for the prefix, else a warning names `steward secret
    unlock`, or, for an agent steward cannot ask, as its folder cannot be reached, the cause and fix
    `secret.CAUSES` names for that step's errno; for secret-service, a lookup through the owner's desktop
    keyring, by `secret-tool` where doctor finds it, answer, else a warning. The lookup matches no entry and
    its output goes nowhere, so no value is read."""
    prefix = project.agent_prefix
    if not prefix:
        _say("secrets: none used, as secrets.agent_prefix is empty")
        return
    if project.secret_backend == "keepassxc":
        key = root / "local" / "keys" / "agents.keyx"
        if not handoff._is(stat.S_ISREG, key):
            raise Refused(
                f"the vault's key file {key} is not here, as it never syncs; copy it from a machine that has "
                "it, out of band, mode 600"
            )
        try:  # each step that reaches the agent refuses by its errno, its cause and fix (`secret.CAUSES`)
            secret._asked(root, {"list": prefix.rstrip("/"), "lane": None})
        except Refusal as error:
            unlock = "the owner unlocks the vault with `steward secret unlock` at their own terminal"
            if isinstance(error, secret.NoAgent):
                _say(f"WARN: secrets: no agent holds the vault unlocked, so no lane reads a secret; {unlock}")
            else:
                said = Marked((f"WARN: secrets: the agent does not answer for {prefix}: ", *parts(error)))
                _say(lanecmd.recordable(*said.then(f"; {unlock}")))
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
        _say(lanecmd.recordable(*unanswered.marked("It said", Written(said))))
        return
    _say(f"secrets: secret-service: the desktop keyring answers, through {tool}")


def _run(root: Path, project: config.Config, previous: lease.Lease | None, environ: dict[str, str]) -> None:
    """Step 7: a coordinator run of this host's own at the epoch it holds: under Orca a new Orca Run, made and
    bound to its coordinator terminal (`orca.fresh_run`), never the one the old machine coordinated; kept by a
    run again while that terminal is still bound to it. The old run, the previous holder's at its epoch, is
    recorded ended (`run.ended`), unless a `run.ended` of it is in the log: its own handoff's, or a resume's
    of it. A run of this host's that a `run.ended` after its start ended is never kept: a new one starts. A
    run event whose data holds a key of a type steward never writes there (`SHAPES`), which the synced logs
    may hold, is no run event, named in a warning, so nothing of it reaches what resume writes."""
    here, epoch = events.host_id(root, environ, create=True), events.latest(root)[1]
    connection = cache.refresh(root)
    try:
        rows = connection.execute(
            f"SELECT id, host, epoch, kind, data FROM events WHERE kind IN ('run.started', 'run.ended') AND "
            f"NOT ({cache.FENCED}) ORDER BY hlc, host, id"
        ).fetchall()
    finally:
        connection.close()
    runs = []
    for row in rows:
        data = lanes.event_data(row)
        if wrong := next(
            (key for key, kinds in SHAPES.items() if key in data and type(data[key]) not in kinds), None
        ):
            log_of = events.log_dir(root) / row["host"]
            _say(
                f"WARN: run: the {row['kind']} event {row['id']} in {log_of} holds a {wrong} that is a "
                f"{type(data[wrong]).__name__}, which steward never writes, so it counts as no run event"
            )
            continue
        runs.append((row["host"], row["epoch"], row["kind"], data))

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


def _other(path: Path, kind: int) -> Refused | None:
    """The refusal of what is at `path` where steward writes a `kind` (`KINDS`) and a look (lstat) shows
    something else, which steward writes nothing over: moving it away loses nothing. None when the look shows
    nothing there or that kind; one steward cannot make refuses (`handoff._unlooked`)."""
    try:
        found = stat.S_IFMT(os.lstat(path).st_mode)
    except OSError as error:
        handoff._unlooked(error)
        return None
    if found == kind:
        return None
    there = KINDS.get(found, "a FIFO, a socket or a device")
    return Refused(f"{path} is {there}, not {KINDS[kind]}, so steward writes nothing over it; move it away")


def _written(path: Path, kind: int, write: Callable[[], T]) -> T:
    """`write`, a step of resume's that makes `path` a `kind` or writes it anew, and its result; refused on an
    OSError, never with the system's words alone (B10's rule, a cause only where a check shows it): something
    else there as a look shows it (`_other`), else the system's words behind steward's cause, a permission
    bit's with the owner's bits back as the step (`watch.refused`), any other's with the step to correct it.
    One of steward's own lines (`events.planted`'s) passes as it is."""
    try:
        return write()
    except OSError as error:
        if error.errno is None:
            raise
        if (other := _other(path, kind)) is not None:
            raise other from None
        refusal = Marked(watch.refused(f"steward could not write {path}", path.parent, error))
        if not isinstance(error, PermissionError):
            refusal = refusal.then("; correct what the system says")
        raise Refusal(*refusal) from None
