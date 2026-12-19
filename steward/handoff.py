"""`steward handoff [--to <device> | --here] [--park]`: the lease holder gives up the lease and leaves nothing
behind that the next machine needs (DESIGN §6.6); with `--here`, for a root about to move to another directory
of this machine (docs/move-root.md), it keeps the lease, skips the sync's checks and wait, pauses Syncthing
(`move.pause`) and records the root's path for init at the new one (`move.moving`).

Every check runs first, in DESIGN's order, against the truth at that moment (origin, Orca, Syncthing, each
asked then), and refuses at the first that fails, with its reason and remedy, before anything is changed: the
lanes, the code, the inbox, what is left of each lane on this host, the vault and Syncthing; but `--park`,
once every check has passed over every lane but those it parks, first parks each live lane (`_park`), for the
next machine to redispatch, safe to make again, and then makes every check again. Only then does handoff act:
it stops this host's watchers, locks the vault's agent, records the coordinator's run as ended, writes its
`handoff` event, fsyncs the log, checks that Syncthing's index holds it, releases the lease at that event's
epoch (`lease.release`), and last waits, bounded, for Syncthing to report the project's folder in sync. Each
step is safe to run again: every run, a run again too, makes every check against the state then, and then
every step; only the events and the release check their own state: `run.ended` and `handoff` are each written
once for the work this host did at the epoch before them, so a run again writes them again only once this host
logged something else there since, as a watcher it stops again does, with a lease or none (`_done`); and a
lease this host's own handoff released is not released again. Any other host refuses with the LEASE line, so
nothing runs on a non-holder.
"""

from __future__ import annotations

import argparse
import datetime
import functools
import os
import re
import signal
import stat
import sys
import time
import zoneinfo
from collections.abc import Iterator
from pathlib import Path, PurePosixPath

from steward import (
    cache,
    config,
    dispatch,
    events,
    expect,
    filesystem,
    gitfetch,
    gitrun,
    inbox,
    laneaction,
    laneretire,
    lanes,
    lease,
    log,
    move,
    orca,
    owngit,
    plain,
    process,
    secret,
    syncblock,
    syncplan,
    syncrules,
    syncthing,
    watch,
    watchcmd,
)
from steward.orcabackend import said
from steward.park import briefed, unrecorded
from steward.project import resolve, working_dir
from steward.refusals import Marked, Refusal, Refused, Written, parts

STOP_WAIT = 30.0  # seconds a watcher has to end once handoff asked it to
SYNC_WAIT = 600.0  # seconds handoff waits for the folder to be in sync toward the devices
PARK_WAIT = 600.0  # seconds `--park` waits for the lanes it told to report done
POLL = 1.0  # seconds between its looks at the completion, and at the lanes it told to park
# What `--park` tells each live lane (`steward lane send`)
PARK = (
    "`steward handoff --park` parks this lane, so the project can move to another machine: commit your work "
    "in progress and push it to your branch, add what you found and what is left to your report (open one "
    "with `steward report write` if you have none), then `steward lane done`. The next machine starts a lane "
    "on your branch from your brief and that report."
)
SENDS = ("sendreceive", "sendonly")  # the folder types whose local changes Syncthing sends
OWN = ("run.ended", "handoff")  # the events handoff writes, once for the work before them (`_done`)


class Left(Refusal):
    """A failure once the lease is released: its parts say what is left."""


def configure(parser: argparse.ArgumentParser) -> None:
    where = parser.add_mutually_exclusive_group()
    where.add_argument(
        "--to",
        metavar="<device>",
        help="the Syncthing device (its name or ID) taking over; by default every connected one sharing "
        "the project's folder",
    )
    where.add_argument(
        "--here",
        action="store_true",
        help="the project stays on this machine, its root about to move to another directory "
        "(docs/move-root.md): this host keeps the lease, no Syncthing device is checked or waited for, and "
        "Syncthing stays paused until `steward init` at the new path",
    )
    parser.add_argument(
        "--park",
        action="store_true",
        help="park each live lane: tell it to push its work and report done, then record it parked, with its "
        "branch, head, brief and report, for `steward lane redispatch` on the next machine",
    )


def run(args: argparse.Namespace) -> int:
    environ = dict(os.environ)
    try:
        root = resolve(args.project, environ, working_dir()).root
        _handoff(root, args.to, args.park, environ, args.here)
    except Left as error:
        print(log.inert(f"steward handoff: {log.recordable(*parts(error))}"), file=sys.stderr)
        return 1
    except watch.ERRORS as error:  # a refusal may quote what git, Orca or Syncthing said
        refusal = Marked(parts(error)).then("; `steward handoff` again is safe")
        print(log.inert(f"steward handoff: {log.recordable(*refusal)}"), file=sys.stderr)
        return 1
    return 0


def _handoff(root: Path, to: str | None, park: bool, environ: dict[str, str], staying: bool) -> None:
    project = config.load(root)
    _readable(root)  # first, as the lease's state and every check read what it covers
    zone = zoneinfo.ZoneInfo(project.timezone)
    here = events.host_id(root, environ, create=True)
    repo = lease.arbiter(project)
    held = None
    if repo is not None:
        source, url = lease.origin(root, repo)
        held = lease.current(root, source, url, here, environ)
    epoch = held.epoch if held else events.latest(root, environ)[1]
    released = bool(held and held.host == here and held.released_at)
    done = _done(root, here, epoch, released)
    if repo is not None and not (
        held is not None and held.host == here and (not released or ("handoff" in done and not staying))
    ):
        raise lease.refusal(held, zone)
    # Every run makes every step, whatever an earlier one did, so a watcher or an unlocked agent started after
    # the release, which takes no lease, ends again; only the events and the release check their own state
    scan, devices = _checked(root, project, to, park, environ, staying)
    cursors = _stop_watchers(root)
    _inbox(root)  # again: a watcher may have delivered an entry before it stopped
    secret._lock(root, argparse.Namespace(), environ)
    _say("vault: no conflict copy, and no agent holds it unlocked")
    if staying and (folders := move.pause(root, environ)):  # the last that can refuse: none left paused
        _say(f"sync: Syncthing folders {', '.join(folders)} stay paused until `steward init` at the new path")
    if "run.ended" not in done:
        runs = [launch["run"] for launch in lanes.records(root).values() if launch.get("run")]
        data = {"run": runs[-1] if runs else None}
        events.append(root, "run.ended", actor="root", data=data, environ=environ, epoch=epoch)
    _say("inbox: drained and acknowledged; the coordinator's run is recorded as ended")
    if "handoff" not in done:
        data = {"epoch": epoch, "to": to, "cursors": cursors}
        events.append(root, "handoff", actor="root", data=data, environ=environ, epoch=epoch)
    _fsync(root, here)  # before the release, so no power loss after it loses the event
    if staying:
        move.moving(root)
        _say(f"log: the handoff is logged at epoch {epoch} and fsynced")
        _say("lease: kept by this host, as the project stays on this machine")
        _say("handed off: move the root, then run `steward init` and `steward resume` at its new path")
        return
    log_area = events.log_dir(root) / here  # and what it wrote is in Syncthing's index, so a peer gets it
    _held(root, scan, environ, {log_area: _days(log_area)})
    _say(f"log: the handoff is logged at epoch {epoch}, fsynced and in Syncthing's index")
    if held is None:
        _say("lease: none, as project.toml names no ops or primary repo")
    elif released:  # once, by this host's own handoff
        _say(f"lease: {held.line(zone)}")
    else:
        _say(lease.release(root, source, url, held, environ, zone, _vouching(root)))
    _synced(scan, devices, to, environ)
    _say("handed off: the next machine takes over with `steward resume`")


def _checked(
    root: Path, project: config.Config, to: str | None, park: bool, environ: dict[str, str], staying: bool
) -> tuple[dict[str, str], dict[str, str]]:
    """Every check, in DESIGN §6.6's order, before anything changes: each refuses at once, naming what fails
    and the remedy; returns what `_syncing` does. To `park`, every check passes first, over every lane but
    those to park, each live lane of this host's, whose own checks `_live` makes, and each an earlier run told
    to park; only then does the park act (`_park`), the one step that changes anything before handoff's own,
    and every check runs again, over every lane, on what it changed: the parked lanes' own states, and the
    done reports they sent."""
    if not park:
        return _checks(root, project, to, environ, set(), staying)
    live = _live(root, environ)
    # Each an earlier run told to park and did not park yet: not retired, or retired by a park cut off before
    # its `lane.retired` or its `lane.parked`, which `_park` records (`park.unrecorded`)
    told = {
        lane
        for lane, launch in lanes.records(root).items()
        if launch.get("parking") and (not launch.get("retired") or unrecorded(root, lane, launch))
    }
    _checks(root, project, to, environ, {*live, *told}, staying)
    _park(root, live, environ)
    return _checks(root, project, to, environ, set(), staying)


def _checks(
    root: Path,
    project: config.Config,
    to: str | None,
    environ: dict[str, str],
    parking: set[str],
    staying: bool,
) -> tuple[dict[str, str], dict[str, str]]:
    """Every check, in DESIGN §6.6's order, of every lane but those `parking`; but the sync's, when the
    project is `staying` on this machine, as nothing need reach another: then only that no line of
    `.stignore` keeps files of the root here by its old path alone (`move.stranded`), and that
    Syncthing can be paused for the move (`move.pause`)."""
    _lanes(root, parking)
    _code(root, project)
    _inbox(root)
    _resources(root, environ, parking)
    _vault(root)
    if not staying:
        return _syncing(root, project, to, environ)
    move.stranded(root, {repo.name for repo in project.repos}, environ)
    move.pause(root, environ, check=True)
    return {}, {}


def _vouching(root: Path) -> tuple[tuple[str, str], ...]:
    """What the release vouches for (DESIGN §6.6): each lane of the vouch record (`lease.vouched`) no
    redispatch used up, with the digest of its start: this host's parks, and the lanes the lease's last
    release vouched for, which each later release carries on until a redispatch uses it up; never by the
    log, which a lane may write."""
    return tuple((lane, digest) for lane, (digest, used) in sorted(lease.vouched(root).items()) if not used)


def _say(line: str) -> None:
    print(log.inert(line), flush=True)


def _readable(root: Path) -> None:
    """What the helpers handoff relies on read as absent when steward cannot look at it (#421) can be listed
    or opened: the log's host directories (`events.host_dirs`), and this host's launch records
    (`lanes.records`), each one, and the Runs kept (`inbox.kept`), which `events.stored` reads through each
    directory from `local/` on, each opened for reading; `local/monitors/` is listed by `_stop_watchers`,
    before anything changes. Else refused, naming the path and its cause."""
    records = lanes.state_dir(root)
    _listed(events.log_dir(root))
    _listed(events.local_dir(root))
    launches = [records / name for name in _listed(records) if name.endswith(".launch.json")]
    for path in [*launches, cache.monitors_dir(root) / inbox.KEPT]:
        try:
            os.close(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK))
        except OSError as error:
            filesystem.unlooked(error)


def _listed(directory: Path) -> list[str]:
    """The names in `directory`, none when it is not there; one steward cannot list refuses
    (`filesystem.unlooked`)."""
    try:
        return os.listdir(directory)
    except OSError as error:
        filesystem.unlooked(error)
        return []


def _lanes(root: Path, parking: set[str]) -> None:
    """Every lane but those `parking` is settled and retired, or parked: in the log, and on this host's launch
    records."""
    connection = cache.refresh(root)
    try:
        rows = connection.execute("SELECT id, status FROM lanes WHERE status NOT IN ('retired', 'parked')")
        unretired = {row["id"]: row["status"] for row in rows if row["id"] not in parking}
    finally:
        connection.close()
    for lane, launch in lanes.records(root).items():
        if not launch.get("retired") and lane not in parking:
            unretired.setdefault(lane, "not retired on this host")
    if unretired:
        named = ", ".join(f"{lane} ({status})" for lane, status in sorted(unretired.items()))
        step = (
            "lanes are not retired; let each settle, process its worker_done and retire it with `steward "
            "lane retire <lane>`, then hand off"
        )
        raise Refusal(*Marked((step,)).marked("The lanes", Written(named)))
    _say("lanes: every lane is settled and retired, or parked")


def _live(root: Path, environ: dict[str, str]) -> list[str]:
    """Each live lane of this host's that `--park` has not told yet, each refused, by name, unless its record
    and the log show it can be parked: the start its record holds the digest of is in the log, with a brief
    that can be read here (`park.briefed`), which a redispatch starts it again from, so an older steward's
    record, which holds none, refuses; and, but for a gate, it can be told (`deliverable`)."""
    live = []
    for lane, launch in lanes.records(root).items():
        state = lanes.read(root, lane)
        if launch.get("retired") or launch.get("parking") or state is None or state.status in lanes.TERMINAL:
            continue
        unbriefed = "; no redispatch could start it again, so let it finish and retire it, then hand off"
        briefed(root, lane, launch.get("started"), unbriefed)
        if launch["kind"] != "gate":
            try:
                laneaction.owner_backend(root, lane, environ).deliverable(lane, "lane.message")
            except Refused as error:
                raise _untold(lane, error) from None
        live.append(lane)
    return live


def _untold(lane: str, error: Refused) -> Refusal:
    """The refusal of a park that cannot tell the lane, by what `error`, its backend's refusal, says."""
    cannot = Marked((f"lane {lane} cannot be told to park: ",)).then(*parts(error))
    return Refusal(*cannot.then(f"; retire it with `steward lane retire {lane}` instead, then hand off"))


def _park(root: Path, live: list[str], environ: dict[str, str]) -> None:
    """Park each lane of this host's `live` names, and each one an earlier run began to (DESIGN §6.6 step 1):
    record each as `parking` on its launch record, then tell each but a gate, which has nothing to push, to
    push its work and report done (`PARK`), once (`_told`); wait, at most PARK_WAIT, until each lane told has
    settled; then retire each as a park (`laneretire.retire`), a gate as it is: its agent stopped, its tree
    clean and its HEAD on origin's branch, it is recorded `parked` with that branch's tip and its report.
    Safe to make again: a run again tells only the lanes not told yet, waits for those told, and parks each
    settled one, a park cut off after any of its writes too; a lane told that is retired otherwise, or
    parked, is past. One that cannot be told, one that does not settle in time, and one whose park keeps its
    tree, refuse by name."""
    for lane in live:  # recorded before it is told, so a run cut off between the two tells it (below)
        lanes.update_record(root, lane, parking=True)
    # Each to park and not past: not retired, or retired by its park, cut off before its `lane.parked`; and
    # of them each but a gate, whose done it waits for, told while it has not settled and the log holds no
    # park message of root's to it yet, so once
    parks, told = [], []
    for lane, launch in lanes.records(root).items():
        state = lanes.read(root, lane)
        if not launch.get("parking") or not state or state.parked is not None:
            continue
        if launch.get("retired") and not launch.get("parked"):
            continue
        parks.append(lane)
        if launch["kind"] == "gate":
            continue
        told.append(lane)
        if state.status not in lanes.TERMINAL and not _told(root, lane):
            try:
                laneaction.owner_backend(root, lane, environ).send(lane, PARK)
            except Refused as error:  # left as it was: a run again checks it as a live lane (`_live`)
                lanes.update_record(root, lane, parking=False)
                raise _untold(lane, error) from None
            _say(f"lanes: told {lane} to park")
    deadline = time.monotonic() + PARK_WAIT
    while unsettled := {
        lane: status for lane in told if (status := laneaction.state(root, lane).status) not in lanes.TERMINAL
    }:
        if time.monotonic() >= deadline:
            late = (
                f"lanes told to park have not reported done in {PARK_WAIT:g} s; let each finish (`steward "
                "lane show <lane>`), or retire one that cannot (`steward lane retire <lane>`), then `steward "
                "handoff --park` again, which waits for them again"
            )
            named = ", ".join(f"{lane} ({status})" for lane, status in sorted(unsettled.items()))
            raise Refusal(*Marked((late,)).marked("The lanes", Written(named)))
        time.sleep(POLL)
    for lane in parks:
        # As `lane retire` closes them; before the park, as a run again skips a lane recorded parked
        expect.close_lane(root, environ, lane)
        try:
            laneretire.retire(root, lane, False, environ, park=True)
        except laneretire.Kept as kept:
            stopped = (f"lane {lane} is stopped, not parked{kept.held}: ", *parts(kept))
            raise Refusal(
                *Marked(stopped).then("; once that is cleared, `steward handoff --park` parks it")
            ) from None
        if (state := laneaction.state(root, lane)).status == "parked":
            _say(f"lanes: parked {lane} at {state.parked.get('head')}")


def _told(root: Path, lane: str) -> bool:
    """Whether the log holds root's park message to the lane (`PARK`), as its backend's `send` writes it: one
    of the lane's own actor tells it nothing."""
    return any(
        row["kind"] == "lane.message" and row["actor"] == "root" and lanes.event_data(row).get("text") == PARK
        for row in lanes.history(root, lane)
    )


def _code(root: Path, project: config.Config) -> None:
    """Every `[[repos]]` checkout cloned here, and the tool's own, is clean, and origin holds its HEAD now:
    HEAD is in the history of a branch `git ls-remote` reads on origin, never of a remote-tracking ref, which
    a branch deleted or moved on origin since the last fetch leaves behind. A checkout whose origin cannot be
    asked refuses."""
    # Each, the tool's own too, is read through steward's own git directory for it (`source_git`), as a lane
    # may write the config of the repository it shares, and asked of GitHub at its slug's URL (`origin_url`)
    checkouts = [(root / "src" / repo.name, repo.slug) for repo in project.repos]
    if not any(events.same(dispatch.CHECKOUT, path) for path, _ in checkouts):
        owngit.repository(dispatch.CHECKOUT)  # an archive copy refuses so, before where it is
        checkouts.append(_tool())
    for path, slug in checkouts:
        if not filesystem.probe(stat.S_ISDIR, path):  # not cloned here: nothing here to lose
            continue
        owngit.common_dir(path)  # first: a checkout with no repository refuses, named
        git = functools.partial(owngit.source_git, path, registrations=True)
        try:  # git reads a directory it cannot open as one holding nothing, and only warns
            changed = git("status", "--porcelain", "-z", "--untracked-files=normal", quiet=True)
        except gitrun.Warned as warned:
            unseen = f"git cannot see all of {path}, so it may hide changes there"
            step = Marked((f"{unseen}; make it readable by you, then hand off",))
            raise Refusal(*step.marked("Git said", warned.args[-1])) from None
        if changed:
            raise Refused(f"{path} has changes git has not committed; commit and push them, then hand off")
        # Git reads a branch it cannot open as one with no commit yet, so a HEAD with none refuses too
        if not git("rev-parse", "--verify", "--quiet", "HEAD", check=False):
            raise Refused(
                f"the HEAD of {path} names no commit git can read: HEAD's ref cannot be read, which may be a "
                "mode or permission problem; make the ref readable by you, or, if the repository has no "
                "commit yet, make one and push it, then hand off"
            )
        try:
            url = gitfetch.origin_url(path, slug)
            listed = git("ls-remote", url, "refs/heads/*", remote=url)
            # Of HEAD's history, the commits no branch origin has holds: none when one holds HEAD. A tip this
            # checkout lacks holds none of it until it is fetched, with no ref written, as a checkout only
            # behind origin lacks the tip of a branch that holds HEAD now
            # Of the refs whose tail the pattern matches, a glob, the branches alone (`refs/heads/<name>`),
            # never another ref whose name ends in one (`refs/tags/refs/heads/<name>`)
            refs = (line.partition("\t") for line in listed.split("\n"))
            tips = [sha for sha, _, ref in refs if ref.startswith("refs/heads/")]
            unheld = "\n".join(["HEAD", *(f"^{tip}" for tip in tips)])
            held = git("rev-list", "--count", "--ignore-missing", "--stdin", stdin=unheld) == "0"
            if not held and tips:
                git(*gitfetch.FETCH, url, *tips, remote=url)
                held = git("rev-list", "--count", "--stdin", stdin=unheld) == "0"
        except Refusal as error:
            cannot = Marked((f"steward cannot ask origin whether it holds the head of {path}: ",))
            raise Refusal(*cannot.then(*parts(error)).then("; reach origin, then hand off")) from None
        if not held:
            branch = _branch(path)
            unpushed = Marked((f"no branch on origin holds the head of {path}; push it, then hand off",))
            raise Refusal(*unpushed.marked("Its branch", *([Written(branch)] if branch else [])))
    _say("code: every checkout is clean and origin holds its head")


def _branch(checkout: Path) -> str:
    """The branch the checkout is on, through steward's own git directory for it, by HEAD's full ref less
    `refs/heads/`, never `--short`'s, which reads `heads/<name>` when a tag has the branch's name; empty when
    HEAD names no branch."""
    head = owngit.source_git(checkout, "symbolic-ref", "--quiet", "HEAD", check=False)
    return head.removeprefix("refs/heads/") if head.startswith("refs/heads/") else ""


def _tool() -> tuple[Path, str]:
    """The tool's own checkout and its slug, which the project it is a repo of names: at
    `<project>/src/<name>`, that project's `[[repos]]` entry `<name>` (DESIGN §6.6 step 2). Refused anywhere
    else, as then only the checkout's own config names its origin, and a lane may write that (#122, #128)."""
    tool, top = dispatch.CHECKOUT, dispatch.CHECKOUT.parent.parent
    found = tool.parent.name == "src" and filesystem.probe(stat.S_ISREG, top / "project.toml")
    listed = config.load(top).repos if found else ()
    if slug := next((repo.slug for repo in listed if repo.name == tool.name), None):
        return tool, slug
    raise Refused(
        f"{tool}, the tool's own checkout, is no `[[repos]]` entry of a project, so only its own config, "
        "which a lane may write, names its origin; keep it at <project>/src/<name>, listed as that project's "
        "`[[repos]]` entry <name>"
    )


def _inbox(root: Path) -> None:
    """Every entry is delivered and every delivery acknowledged, and no Orca Run may hold an unpulled one."""
    drain = "drain it with `steward inbox drain`, process each delivery and acknowledge it with `--ack`"
    if kept := inbox.kept(root):
        runs = Marked((f"the inbox: kept Orca Runs may hold messages; {drain}",))
        raise Refusal(*runs.marked("The Runs", Written(", ".join(sorted(kept)))))
    connection = cache.refresh(root)
    try:
        pending = [data["id"] for data, _ in inbox._deliveries(root, connection, pending=True)]
    finally:
        connection.close()
    if fresh := len(inbox._fresh(root)):
        raise Refused(f"the inbox: {fresh} entries are not delivered yet; {drain}")
    if pending:
        raise Refused(f"the inbox: deliveries not acknowledged: {', '.join(pending)}; {drain}")


def _resources(root: Path, environ: dict[str, str], parking: set[str]) -> None:
    """Nothing steward records of a lane but those `parking` still runs on this host: a plain lane's
    supervisor, an Orca lane's terminal, which one `terminal list` shows, however many lanes are on record, a
    parked one's too; and no parked lane's worktree is there (DESIGN §6.6 names what `heavy` adds)."""
    records = {lane: launch for lane, launch in lanes.records(root).items() if lane not in parking}
    for lane, launch in records.items():
        if launch["backend"] == "plain" and plain.running(launch):
            pid = (launch.get("supervisor") or {}).get("pid")
            raise Refused(f"lane {lane}'s supervisor (pid {pid}) still runs; end it, then hand off")
    terminals = {
        lane: terminal
        for lane, launch in records.items()
        if launch["backend"] == "orca" and (terminal := launch.get("terminal"))
    }
    for lane, launch in records.items():  # each tree a park removed, once it was clean and pushed
        if (
            launch.get("parked")
            and launch.get("worktree")
            and filesystem.probe(bool, Path(launch["worktree"]), follow=False)
        ):
            raise Refused(
                f"lane {lane} is parked, but its worktree {launch['worktree']} is there again, which steward "
                "does not check; push what it holds to the lane's branch, then remove it and hand off"
            )
    if terminals:
        try:
            live = orca.terminals(environ)
        except orca.OrcaError as error:
            cannot = Marked(("steward cannot tell whether an Orca lane's terminal still runs: ",))
            remedy = "; hand off at the coordinator's terminal while Orca runs"
            raise Refusal(*cannot.then(*said(error)).then(remedy)) from None
        for lane, terminal in sorted(terminals.items()):
            if terminal in live:
                kept = Marked((f"lane {lane}'s Orca terminal still runs; close it, then hand off",))
                raise Refusal(*kept.marked("The terminal", Written(terminal)))
    _say("local resources: no lane's process or terminal runs here")


def _vault(root: Path) -> None:
    """No Syncthing conflict copy of the agent vault exists (§6.5, one writer)."""
    vault = root / "vault" / "agents.kdbx"
    if copies := sorted(name for name in _listed(vault.parent) if syncrules.original(name) == vault.name):
        step = (
            "a Syncthing conflict copy of the vault is there; merge it at your own terminal with "
            f"`keepassxc-cli merge -s {vault} <the copy>`, and archive the copy"
        )
        raise Refusal(*Marked((step,)).marked("The copy", Written(str(vault.parent / copies[0]))))


def _syncing(
    root: Path, project: config.Config, to: str | None, environ: dict[str, str]
) -> tuple[dict[str, str], dict[str, str]]:
    """The scan of the root (`_folder`'s), and the devices the sync waits for, ID → name: `to`, by its name
    or ID, or every connected one. Refused, before anything of the project changes, unless Syncthing can carry
    what handoff writes: a folder that sends this host's changes and is not paused (`_folder`), that Syncthing
    says syncs each file the next machine needs (`_carried`), shared with a connected device that shares it
    back; and unless steward's block of `.stignore` leaves out what it means to (`syncplan.unlinked`),
    brought up to date once every check that does not read it has passed, so a refusal writes nothing, as the
    whole file provably does (`syncplan.keep_out`): where it does not, steward cannot tell which files of a
    delisted clone the next machine needs (`syncblock.unlisted`)."""
    holds = f"the Syncthing folder that holds {root}"
    syncplan.unlinked(root, {repo.name for repo in project.repos})
    scan, folder = _folder(root, environ)
    folder_id = scan["folder"]
    try:
        peers = _peers(environ, folder)
        if to is not None:
            peers = {device: peer for device, peer in peers.items() if to in (device, peer[0])}
            if not peers:
                unknown = Marked((f"no device of that name or ID shares {holds}",))
                raise Refusal(*unknown.marked("The device", Written(to)))
        devices = {device: name for device, (name, connected) in peers.items() if connected}
        if not devices:
            whom = "the device" if to else "no device that shares it"
            unconnected = f"{whom} is not connected, so nothing would receive the log; connect it"
            raise Refused(f"{holds}: {unconnected}, then hand off")
        for device, name in sorted(devices.items()):  # each shares the folder back, as Syncthing sees it
            shown = syncthing.rest(environ, "/rest/db/completion", folder=folder_id, device=device)
            if shown["remoteState"] != "valid":
                back = f"{name} does not share it back, so it would not receive the log; share it on {name}"
                refused = Marked((f"{holds}: {back}, then hand off",))
                raise Refusal(*refused.marked("Its state", Written(str(shown["remoteState"]))))
        syncplan.keep_out(root, project, environ)
        _held(root, scan, environ, _carried(root, project, environ))  # against the block as written
    except syncthing.SHAPE:
        raise syncthing.Unreachable(syncthing.UNREAD) from None
    return scan, devices


def _folder(root: Path, environ: dict[str, str]) -> tuple[dict[str, str], dict]:
    """The scan of the root: the ID of the Syncthing folder that holds it, the deepest of them, matched by
    identity (`events.same`), as a case-insensitive filesystem or a bind mount names it otherwise, and the
    root's path in it (`sub`); and that folder as Syncthing's config has it. Refused unless the folder sends
    this host's changes and is not paused: handoff's and resume's one lookup of it (DESIGN §6.6)."""
    at = Path(events.real(root))
    holds = f"the Syncthing folder that holds {root}"
    try:
        holding = []
        for each in syncthing.rest(environ, "/rest/config/folders"):
            top = Path(each["path"]).expanduser() if each.get("path") else None
            if top is None or not filesystem.probe(stat.S_ISDIR, top):  # one steward cannot look at refuses
                continue
            if (up := next((up for up in (at, *at.parents) if events.same(up, top)), None)) is not None:
                holding.append((len(up.parts), up, each))
        if not holding:
            raise Refused(f"no Syncthing folder holds {root}; share it between the machines")
        _, up, folder = max(holding, key=lambda held: held[0])
        if folder.get("type") not in SENDS:
            only = Marked((f"{holds} sends none of this host's changes; make it send and receive",))
            raise Refusal(*only.marked("Its type", Written(str(folder.get("type")))))
        if folder.get("paused"):
            raise Refused(f"{holds} is paused, so it syncs nothing; resume it in Syncthing")
        sub = at.relative_to(up)
        return {"folder": str(folder["id"]), **({"sub": sub.as_posix()} if sub != Path() else {})}, folder
    except syncthing.SHAPE:
        raise syncthing.Unreachable(syncthing.UNREAD) from None


def _peers(environ: dict[str, str], folder: dict) -> dict[str, tuple[str, bool]]:
    """Each device but this one that shares `folder` (`_folder`'s), by its ID: its name, or its ID where it
    has none, and whether Syncthing is connected to it now. Raises one of `syncthing.SHAPE` on an answer in
    another shape, which each caller refuses as Unreachable."""
    me = syncthing.rest(environ, "/rest/system/status")["myID"]
    names = {
        device["deviceID"]: str(device.get("name") or device["deviceID"])
        for device in syncthing.rest(environ, "/rest/config/devices")
    }
    listed = syncthing.rest(environ, "/rest/system/connections")["connections"]
    return {
        device: (names.get(device, device), bool(listed.get(device, {}).get("connected")))
        for device in (shared["deviceID"] for shared in folder["devices"])
        if device != me
    }


def _held(root: Path, scan: dict[str, str], environ: dict[str, str], areas: dict[Path, list[Path]]) -> None:
    """Syncthing's own word on each file of `areas`, as only it knows what its ignore patterns match: refused
    unless, once it has scanned the project (`scan`), its index holds the file at its size and time here, not
    ignored, nor only another device's copy. A live lane may log meanwhile (#618), so a day file of this
    host's own, which no other host writes, that grew from before the scan to after the listing is held to its
    size alone, any between the two: a clock set back may give it any time. One listing per area, however many
    files: of the root itself, its own entries alone."""
    own = events.log_dir(root) / events.host_id(root, environ, create=False)
    days = (path for files in areas.values() for path in files if path.parent == own)
    before = {path: path.stat().st_size for path in days if events.LOG_FILE.fullmatch(path.name)}
    syncthing.rest(environ, "/rest/db/scan", post=True, **scan)
    try:
        for area, files in areas.items():
            if not files:
                continue
            prefix = "/".join((*PurePosixPath(scan.get("sub", "")).parts, *area.relative_to(root).parts))
            depth = {"levels": "0"} if area == root else {}
            tree = syncthing.rest(environ, "/rest/db/browse", folder=scan["folder"], prefix=prefix, **depth)
            indexed = _indexed(tree)
            for path in sorted(files):
                found, held = path.stat(), indexed.get(path.relative_to(area).as_posix())
                grown = held and path in before and before[path] <= held[0] <= found.st_size != before[path]
                if not grown and held != (found.st_size, found.st_mtime_ns // 10**9):
                    raise Refused(
                        f"the Syncthing folder that holds {root} does not sync {path}, which the next "
                        "machine needs: Syncthing's index has no copy of it as it is here, as an ignore "
                        "pattern matches it or a scan has not caught up; keep it out of the folder's "
                        ".stignore"
                    )
    except syncthing.SHAPE:
        raise syncthing.Unreachable(syncthing.UNREAD) from None


def _carried(root: Path, project: config.Config, environ: dict[str, str]) -> dict[Path, list[Path]]:
    """What of the root the next machine needs, by top-level area (the root itself for its own files): each
    regular file `syncrules.needed` names, so a file steward starts to sync is needed with no change here, but
    below what steward's block keeps here all the same (`syncblock.unlisted`)."""
    repos, areas = {repo.name for repo in project.repos}, {}
    out = syncblock.unlisted(root, environ)
    for path, relative in walk(root, repos):
        needs = syncrules.needed(relative, repos) and out.isdisjoint((relative, *relative.parents))
        if needs and filesystem.probe(stat.S_ISREG, path, follow=False):
            areas.setdefault(root / relative.parts[0] if len(relative.parts) > 1 else root, []).append(path)
    return areas


def walk(root: Path, repos: set[str]) -> Iterator[tuple[Path, PurePosixPath]]:
    """Each file of the root that its sync may carry, by its path and its path relative to the root, in one
    walk: it enters no directory `syncrules.needed` leaves out, refuses one it cannot list
    (`filesystem.unlooked`) and passes by a name that starts with a dot. Its callers pick what they read of it
    by `syncthing`'s rules (handoff's `_carried`, resume's conflict copies), then look at each they picked
    (`filesystem.probe`)."""
    for top, directories, files in filesystem.walk(root, onerror=filesystem.unlooked):
        at = Path(top)
        relative = PurePosixPath(*at.relative_to(root).parts)
        directories[:] = sorted(name for name in directories if syncrules.needed(relative / name, repos))
        yield from ((at / name, relative / name) for name in files if name[0] != ".")


def _days(log: Path) -> list[Path]:
    """A host's day files of the log, as `events` reads them: never a conflict copy Syncthing made of one."""
    return [log / name for name in events._days(log)]


def _indexed(tree: list[dict]) -> dict[str, tuple[int, int]]:
    """Each entry of a `/rest/db/browse` tree by its path in it, with its size and its modification time in
    whole seconds, as Syncthing's index holds it: by a stack, so a tree of any depth is read whole."""
    found, stack = {}, [("", entry) for entry in tree]
    while stack:
        above, entry = stack.pop()
        name = f"{above}{entry['name']}"
        stamp = datetime.datetime.fromisoformat(re.sub(r"\.\d+", "", entry["modTime"]))
        found[name] = (int(entry["size"]), int(stamp.timestamp()))
        stack.extend((f"{name}/", child) for child in entry.get("children", []))
    return found


def _stop_watchers(root: Path) -> dict[str, str | None]:
    """Stop each `steward watch` running on this host, found by the lock it holds, as project.toml may no
    longer name its group, as a Monitor's stop does (SIGTERM, on which it logs its final cursor), and wait
    until its lock is free; returns each one's final cursor."""
    cursors, kinds = {}, watch.names()
    for lock in sorted(_listed(cache.monitors_dir(root))):
        name = lock.removesuffix(".lock")  # `checks <group>` too
        if name == lock or name.partition(" ")[0] not in kinds or not watch.running(root, name):
            continue
        file = cache.monitors_dir(root) / f"{name}.json"
        pid = (events.stored(file, cache.MONITOR, top=events.local_dir(root)) or {}).get("pid")
        argv = (process.command(pid) or "").split() if pid else []
        if not ({"watch", *name.split()} <= set(argv)):
            raise Refused(f"`steward watch {name}` runs, but no process of it is on record; stop it yourself")
        os.kill(pid, signal.SIGTERM)
        deadline = time.monotonic() + STOP_WAIT
        while watch.running(root, name):
            if time.monotonic() >= deadline:
                raise Refused(f"`steward watch {name}` (pid {pid}) did not stop; stop it yourself")
            time.sleep(0.05)
        monitor = events.stored(file, cache.MONITOR, top=events.local_dir(root)) or {}
        cursors[name] = watchcmd._cursor({"last_event": monitor.get("last_event")})
        _say(f"monitor: stopped `steward watch {name}`, its final cursor {cursors[name] or '-'}")
    return cursors


def _done(root: Path, here: str, epoch: int, released: bool) -> set[str]:
    """Which of handoff's own events (`OWN`) this host logged at `epoch` since it last did anything else
    there, so a run again writes neither until this host logs something else there: any other event of this
    host's at that epoch but the lease's release (and the floor its push reserves first, `log.reserved`) is
    new work, which a handoff then hands off anew. Once this host has `released` the lease at `epoch`, so at
    its last release there: its handoff released it only with no other event between, and what it logged
    since counts not (a `steward note` takes no lease)."""
    query = (
        "WITH mine AS (SELECT kind, hlc FROM events WHERE host = ?1 AND epoch = ?2 AND (NOT ?5 OR hlc < ("
        "SELECT max(hlc) FROM events WHERE host = ?1 AND epoch = ?2 AND kind = 'lease.released'))) "
        "SELECT DISTINCT kind FROM mine WHERE kind IN (?3, ?4) AND hlc > coalesce(("
        "SELECT max(hlc) FROM mine WHERE kind NOT IN (?3, ?4, 'log.reserved', 'lease.released')), '')"
    )
    connection = cache.refresh(root)
    try:
        return {row["kind"] for row in connection.execute(query, (here, epoch, *OWN, released))}
    finally:
        connection.close()


def _fsync(root: Path, here: str) -> None:
    """Flush this host's log, each day file and its directory, to disk."""
    directory = events.log_dir(root) / here
    for path in [*_days(directory), directory]:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def _synced(scan: dict[str, str], devices: dict[str, str], to: str | None, environ: dict[str, str]) -> None:
    """Have Syncthing scan the project (`scan`, `_syncing`'s) for what handoff wrote, then wait, at most
    SYNC_WAIT, until the folder is in sync toward each device: 100% complete, and no item or deletion left,
    as Syncthing counts 100% once the peer has the bytes, before it has applied them. Left, naming what is
    left, when it is not, or Syncthing fails: by then the lease is released."""
    again = f"`steward handoff`{' with the same --to' if to else ''} again waits for it"
    names = ", ".join(sorted(devices.values()))
    behind: dict[str, str] = {}
    try:
        syncthing.rest(environ, "/rest/db/scan", post=True, **scan)
        deadline = time.monotonic() + SYNC_WAIT
        while True:
            behind = {}
            for device, name in devices.items():
                shown = syncthing.rest(environ, "/rest/db/completion", folder=scan["folder"], device=device)
                completion, items = (
                    float(shown["completion"]),
                    int(shown["needItems"]) + int(shown["needDeletes"]),
                )
                if completion < 100 or items:
                    behind[name] = f"{name} at {completion:g}% with {items} items left"
            if not behind or time.monotonic() >= deadline:
                break
            time.sleep(POLL)
    except (*watch.ERRORS, KeyError, TypeError) as error:
        failed = Marked(("all but the sync is done; left: the sync, as ",)).then(*parts(error), f"; {again}")
        raise Left(*failed.marked("The devices", Written(names))) from None
    if behind:
        late = Marked((f"all but the sync is done; left: the sync, not done after {SYNC_WAIT:g} s; {again}",))
        raise Left(*late.marked("Behind", Written(", ".join(text for _, text in sorted(behind.items())))))
    _say(f"sync: the Syncthing folder that holds the project is in sync toward {names}")
