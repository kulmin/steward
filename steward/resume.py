"""`steward resume [--steal --reason <why>]`: the machine taking over continues from the synced state (DESIGN
§6.6).

Every run makes every step, in DESIGN's order, each against the state at that moment and each safe to make
again, so a run again after any refusal checks the state as it is then; there is no shortcut: the tool, the
sync, the lease, the code, memory and secrets, the cache, the run and the report. A step refuses at the first
fact it checked that fails, naming it and a remedy that is safe in every state that reaches it, and what
steward cannot look at is never read as absent: every probe is handoff's (`handoff._is`, `_listed` and
`_unlooked`), and so is the sync check's code, its one lookup of the Syncthing folder (`handoff._folder`) and
of the devices sharing it (`handoff._peers`), with `syncthing`'s one needed set (`needed`) and matcher. Each
module resume runs is imported before step 1 pulls the tool, so the run is the tool as it started, whole.
"""

from __future__ import annotations

import argparse
import functools
import os
import stat
import subprocess
import sys
import zoneinfo
from pathlib import Path, PurePosixPath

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
from steward.dispatch import Marked, Refusal, Refused, Written, parts
from steward.project import register, resolve

INSTALLED = "installed"  # in `local/`: the tool's commit this host last ran `install` at for the project
INSTALL_WAIT = 600  # seconds the tool's `install` may take
SETUP_WAIT = 3600  # seconds a repo's `setup` may take, as long as a lane's whole checkout (`dispatch`)
PAGE = 1000  # files of Syncthing's need list in one answer
STOPS = frozenset({".git", "node_modules", "src"})  # what the scan of ~/Projects never enters
AGAIN = "; `steward resume` again is safe"
STEAL = "only with the owner's explicit OK, `steward resume --steal --reason \"<the owner's words>\"`"
_say = handoff._say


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
    _tool(root, environ)
    _synced(root, project, args.steal, environ)
    previous = _lease(root, project, args, environ, zone)
    _code(root, project, environ)
    init.link_memory(root, environ)
    for warning in init.memory_overrides(root, environ):
        _say(f"WARN: {warning}")
    _secrets(root, project)
    cache.refresh(root, rebuild=True).close()
    _say(f"cache: rebuilt from the logs; this host's events take clocks above {events.latest(root)[0]}")
    _run(root, project, previous, environ)
    _report(root, zone, environ)


def _tool(root: Path, environ: dict[str, str]) -> None:
    """Step 1: the tool's checkout, at its project's `src/<name>` (`handoff._tool`), fast-forwarded to its
    branch on origin, through steward's own git directory for it and asked of GitHub at its slug, never by
    what its own config names; then its `install` runs when the commit it is at is not the one this host last
    installed for the project (`INSTALLED`), so a run again after an install that failed installs again."""
    dispatch.repository(dispatch.CHECKOUT)  # an archive copy refuses so, before where it is
    tool, slug = handoff._tool()
    git = functools.partial(dispatch.source_git, tool)
    branch = git("symbolic-ref", "--quiet", "--short", "HEAD", check=False)
    if not branch:
        raise Refused(
            f"{tool}, the tool's own checkout, is on no branch, so steward cannot tell what to pull; put its "
            "commits on a branch (`git switch -c <name>`), or switch to the branch that holds them"
        )
    ref = ("refs/heads/", Written(branch))
    url = dispatch.origin_url(dispatch.common_dir(tool), slug)
    tip = git("ls-remote", url, ref, remote=url).partition("\t")[0]
    if not tip:
        unknown = Marked(
            (f"origin has no branch of the name {tool}'s is, so steward cannot tell what to pull; push it",)
        )
        raise Refusal(*unknown.marked("Its branch", Written(branch)))
    git(*dispatch.FETCH, url, tip, remote=url)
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
        return
    try:
        with process.group([str(tool / "install")], cwd=tool, stdin=subprocess.DEVNULL) as child:
            code = child.wait(timeout=INSTALL_WAIT)
    except FileNotFoundError:
        raise Refused(f"{tool}, the tool's own checkout, has no `install`; check it out whole") from None
    except subprocess.TimeoutExpired:  # its group is killed as the block is left
        raise Refused(f"the tool's `install` gave no answer in {INSTALL_WAIT} s; run it yourself") from None
    if code:
        raise Refused(f"the tool's `install` exited {code}; correct what it said above")
    events.replace(record, f"{head}\n", top=events.local_dir(root))
    _say(f"tool: {tool} is at origin's {branch}, {head[:12]}, and installed again")


def _synced(root: Path, project: config.Config, steal: bool, environ: dict[str, str]) -> None:
    """Step 2: Syncthing has brought here what the previous holder left. No conflict copy is in what syncs
    of the root (`handoff.walk`), the vault's named for the owner to merge (`handoff._vault`); the folder that
    holds the root sends and is not paused (`handoff._folder`); Syncthing's need list holds no file the
    next machine needs (`syncthing.needed`); and when origin's lease is a release of another host's that
    steward made, that host's `lease.released` event is in the log here, the last it wrote before its handoff
    waited for the sync, unless the owner's `steal` takes over without it. A device that shares the folder
    and is offline, the previous holder among them, is a warning."""
    handoff._vault(root)
    repos = {repo.name for repo in project.repos}
    # Its ancestors are what `walk` enters, so `excluded` of the copy alone says whether it syncs
    copies = sorted(
        path
        for path, relative in handoff.walk(root, repos)
        if ".sync-conflict-" in relative.name and not syncthing.excluded(relative, repos)
    )
    if copies:
        two = "a Syncthing conflict copy is there, as two machines wrote one file; merge it into that file"
        raise Refusal(*Marked((f"{two}, then remove the copy",)).marked("The copy", Written(str(copies[0]))))
    scan, folder = handoff._folder(root, environ)
    prefix = f"{scan['sub']}/" if "sub" in scan else ""
    try:
        for page in range(1, sys.maxsize):
            said = syncthing.rest(
                environ, "/rest/db/need", folder=scan["folder"], page=str(page), perpage=str(PAGE)
            )
            names = [str(entry["name"]) for key in ("progress", "queued", "rest") for entry in said[key]]
            for name in names:
                if name.startswith(prefix) and syncthing.needed(PurePosixPath(name[len(prefix) :]), repos):
                    raise Refused(
                        f"Syncthing has not brought {root / name[len(prefix) :]} here yet, which this "
                        "machine needs; wait until Syncthing has synced the folder"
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
    _released(root, project, steal, environ)
    _say("sync: no conflict copy, and Syncthing has brought each file this machine needs")


def _released(root: Path, project: config.Config, steal: bool, environ: dict[str, str]) -> None:
    """Refused while origin's lease is another host's release that steward made (its commit records its
    event's clock) and the log here lacks that `lease.released` event: Syncthing has not brought what that
    host wrote last. The owner's `steal` takes over without it, as when that host is gone for good."""
    if (arbiter := _arbiter(root, project)) is None:
        return
    source, url = arbiter
    here = events.host_id(root, environ, create=True)
    held = lease.current(root, source, url, here, environ)
    if held is None or held.host == here or not held.released_at or not held.hlc:
        return
    connection = cache.refresh(root)
    try:
        found = connection.execute(
            "SELECT 1 FROM events WHERE host = ? AND hlc = ? AND kind = 'lease.released'",
            (held.host, held.hlc),
        ).fetchone()
    finally:
        connection.close()
    if found:
        return
    late = (
        f"Syncthing has not brought {held.host}'s release of the lease (epoch {held.epoch}) here yet, so "
        f"what it wrote last may be missing; wait until it has synced, or, if {held.host} is gone for good, "
        f"{STEAL}"
    )
    if not steal:
        raise Refused(late)
    _say(f"WARN: sync: {late.partition('; ')[0]}; taken over without it, by --steal")


def _lease(
    root: Path,
    project: config.Config,
    args: argparse.Namespace,
    environ: dict[str, str],
    zone: zoneinfo.ZoneInfo,
) -> lease.Lease | None:
    """Step 3: take the lease by compare-and-swap (`lease.take`), kept when this host holds it already. One
    held elsewhere refuses with its holder and epoch, unless the owner's `--steal`. Returns the lease change
    this host's took over from, the parent of its lease commit, whose holder's run step 7 records as ended:
    None with no arbiter, or no change before it."""
    if (arbiter := _arbiter(root, project)) is None:
        _say("lease: none, as project.toml names no ops or primary repo")
        return None
    source, url = arbiter
    here = events.host_id(root, environ, create=True)
    try:
        held = lease.current(root, source, url, here, environ)
        reason = args.reason or "resume"
        took = lease.take(root, source, url, held, reason, steal=args.steal, environ=environ, zone=zone)
        _say(f"lease: {took}")
        mine = lease.current(root, source, url, here, environ)
        if mine is None or mine.host != here or mine.released_at:  # another host's change came first
            raise lease.refusal(mine, zone)
    except lease.Unheld as error:
        remedy = f"; hand it off there with `steward handoff`, or, if that machine is gone for good, {STEAL}"
        raise Refusal(*Marked(parts(error)).then(remedy)) from None
    parent = dispatch.source_git(source, "rev-list", "--parents", "--max-count=1", mine.commit).split()[1:]
    return lease._commit(source, parent[0]) if parent else None


def _code(root: Path, project: config.Config, environ: dict[str, str]) -> None:
    """Step 4: every project under ~/Projects registered and `~/Projects/.stignore` written anew from them
    (`_scan`, `syncthing.ignores`), then each `[[repos]]` checkout cloned when it is not here, else its
    default branch fetched, its submodules initialised and its `setup` run."""
    projects = Path(environ.get("HOME") or Path.home()) / "Projects"
    roots, others = _scan(projects)
    blocks: dict[PurePosixPath, set[str]] = {PurePosixPath("steward"): {"steward"}}  # steward's always
    for found in [*roots, root]:
        if register(found, environ):
            _say(f"registered: {found}")
    for found in roots:
        try:
            listed = config.read(found).get("repos")
        except ConfigError as error:
            raise Refusal(
                f"steward cannot read the repos of {found / 'project.toml'}: ", *parts(error)
            ) from None
        names = (
            {repo.get("name") for repo in listed if isinstance(repo, dict)}
            if isinstance(listed, list)
            else ()
        )
        relative = PurePosixPath(*found.relative_to(projects).parts)
        blocks.setdefault(relative, set()).update(
            n for n in names if isinstance(n, str) and config.NAME.fullmatch(n)
        )
    if handoff._is(stat.S_ISDIR, projects):  # written anew whole, by a rename, never through a link there
        others = [PurePosixPath(*other.relative_to(projects).parts) for other in others]
        events.replace(projects / ".stignore", syncthing.ignores(blocks, others), top=projects)
        _say(f"projects: {len(roots)} under {projects} registered, and {projects / '.stignore'} written")
    else:
        _say(f"projects: {projects} is not here, so no project is registered from it, nor .stignore written")
    for repo in project.repos:
        _repo(root, repo)
    _say("code: every repo is cloned or fetched, its submodules initialised and its setup run")


def _scan(projects: Path) -> tuple[list[Path], list[Path]]:
    """The project roots under `projects` (each directory that holds a project.toml) and the other git
    checkouts there (each that holds a `.git` and no project.toml), by one walk, bounded: it enters neither,
    since a project's root holds its own (§5) and a checkout is excluded whole, nor a `.git`, a `node_modules`
    or a `src/` anywhere (`STOPS`). A directory steward cannot list refuses (`handoff._unlooked`), and so does
    a project or a checkout whose name holds a line break, which no `.stignore` line can hold."""
    roots, others = [], []
    for top, directories, files in os.walk(projects, onerror=handoff._unlooked):
        at = Path(top)
        if "project.toml" in files and handoff._is(stat.S_ISREG, at / "project.toml"):
            roots.append(at)
        elif ".git" in (*directories, *files) and at != projects:
            others.append(at)
        else:
            directories[:] = sorted(name for name in directories if name not in STOPS)
            continue
        directories[:] = []
        if any(char in at.name for char in "\r\n"):
            raise Refused(f"{at} holds a line break in its name, which no .stignore line can hold; rename it")
    return roots, others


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
    into a dot-name beside it that becomes it whole, so a clone cut off leaves nothing a run again reads as
    the checkout."""
    checkout = root / "src" / repo.name
    # Handoff's probe of whether a checkout is cloned here, past its link; a rename onto anything else that is
    # there (a file, a link to nothing) fails, so it is never replaced
    if not handoff._is(stat.S_ISDIR, checkout):
        url = f"https://github.com/{repo.slug}.git"
        staging = checkout.with_name(f".{repo.name}.clone")
        checkout.parent.mkdir(exist_ok=True)
        dispatch.delete(Path(events.real(staging)))  # what a clone cut off left, never through a link
        clone = ("clone", "--quiet", "--no-recurse-submodules", url, str(staging))
        dispatch.git(*clone, cwd=checkout.parent, remote=url)
        # Onto a file, or a link that leads nowhere, which the stat past it found no directory: refused
        try:
            os.rename(staging, checkout)
        except OSError as error:
            raise Refused(
                f"{checkout} is there and is no directory ({error.strerror}), so steward clones nothing over "
                "it; move it away"
            ) from None
        _say(f"cloned: {checkout}")
    return checkout


def _repo(root: Path, repo: config.Repo) -> None:
    """One `[[repos]]` checkout, cloned when it is not here (`_cloned`), else, through steward's own git
    directory for it, its default branch fetched into its remote-tracking ref (`dispatch._fetch`); then its
    submodules initialised and its `setup` run."""
    checkout = _cloned(root, repo)
    url = dispatch.origin_url(dispatch.common_dir(checkout), repo.slug)  # a checkout with no .git refuses
    branch = Written(repo.default_branch)
    dispatch._fetch(checkout, url, ("refs/heads/", branch), ("refs/remotes/origin/", branch))
    dispatch.source_git(checkout, "submodule", "update", "--init", "--recursive", remote=url)
    # Its init registers each submodule in steward's own config, which no git of the owner's reads: the same,
    # by value, in the repository's, so theirs sees each as initialised too, as it is
    own, shared = (
        str(path / "config") for path in (dispatch.own_common(checkout), dispatch.common_dir(checkout))
    )
    found = dispatch.git(
        "config", "--file", own, "-z", "--get-regexp", r"^submodule\.", cwd=Path("/"), ok=(0, 1)
    )
    for key, _, value in (entry.partition("\n") for entry in found.split("\0") if entry):
        dispatch.git("config", "--file", shared, Written(key), Written(value), cwd=Path("/"))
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


def _secrets(root: Path, project: config.Config) -> None:
    """Step 5's check of the backend `[secrets] backend` names, which never prompts: none is used while
    `secrets.agent_prefix` is empty (doctor's rule). For keepassxc the key file must be here, as it never
    syncs, and the agent the owner unlocks (#373) answer for the prefix, else a warning names `steward secret
    unlock`; for secret-service, a lookup through the owner's desktop keyring, by `secret-tool` where doctor
    finds it, answer, else a warning. The lookup matches no entry and its output goes nowhere, so no value is
    read."""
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
        try:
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
    of it."""
    here, epoch = events.host_id(root, environ, create=True), events.latest(root)[1]
    connection = cache.refresh(root)
    try:
        rows = connection.execute(
            f"SELECT host, epoch, kind, data FROM events WHERE kind IN ('run.started', 'run.ended') AND NOT "
            f"({cache.FENCED}) ORDER BY hlc, host, id"
        ).fetchall()
    finally:
        connection.close()
    runs = [(row["host"], row["epoch"], row["kind"], lanes.event_data(row)) for row in rows]
    if previous is not None:
        of = (previous.host, previous.epoch)
        ended = any(
            kind == "run.ended" and of in ((host, at), (data.get("host"), data.get("epoch")))
            for host, at, kind, data in runs
        )
        if not ended:
            old = [
                data.get("run") for host, at, kind, data in runs if kind == "run.started" and (host, at) == of
            ]
            data = {"run": old[-1] if old else None, "host": previous.host, "epoch": previous.epoch}
            events.append(root, "run.ended", actor="root", data=data, environ=environ)
        _say(f"run: {previous.host}'s run at epoch {previous.epoch} is recorded as ended")
    started = [data for host, at, kind, data in runs if kind == "run.started" and (host, at) == (here, epoch)]
    kept = started[-1] if started else None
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
    """Step 8: `steward now`, then the lanes parked for re-dispatch, each with its branch (B12 parks them and
    `steward lane redispatch` starts them again, #396)."""
    connection = cache.refresh(root)
    try:
        found = now.sections(root, connection, zone, environ)
        parked = connection.execute(
            "SELECT id, branch FROM lanes WHERE status = 'parked' ORDER BY started_at, id"
        ).fetchall()
    finally:
        connection.close()
    found["Re-dispatch"] = [f"{row['id']} on {row['branch'] or '-'}" for row in parked]
    now.show(found)
    _say("resumed: this machine coordinates the project now")
