"""`steward handoff [--to <device>]`: the lease holder gives up the lease and leaves nothing behind that the
next machine needs (DESIGN §6.6).

Every check runs first, in DESIGN's order, against the truth at that moment (origin, Orca, Syncthing, each
asked then), and refuses at the first that fails, with its reason and remedy, before anything is changed: the
lanes, the code, the inbox, what is left of each lane on this host, the vault and Syncthing. Only then does
handoff act: it stops this host's watchers, locks the vault's agent, records the coordinator's run as ended,
writes its `handoff` event, fsyncs the log, checks that Syncthing's index holds it, releases the lease at
that event's epoch (`lease.release`), and last waits, bounded, for Syncthing to report the project's folder
in sync. Each step is safe to run again: every run, a run again too, makes every check against the state
then, and only then acts; an event already logged at the epoch is not written twice, with a lease or none
(`_done`), and on a host whose own handoff released the lease only the sync is left. Any other host refuses
with the LEASE line, so nothing runs on a non-holder.
"""

from __future__ import annotations

import argparse
import datetime
import functools
import os
import re
import signal
import sys
import time
import zoneinfo
from pathlib import Path, PurePosixPath

from steward import (
    cache,
    config,
    dispatch,
    events,
    inbox,
    lanecmd,
    lanes,
    lease,
    log,
    orca,
    plain,
    process,
    secret,
    syncthing,
    watch,
)
from steward.dispatch import Marked, Refusal, Refused, Written, parts
from steward.orcabackend import said
from steward.project import resolve

STOP_WAIT = 30.0  # seconds a watcher has to end once handoff asked it to
SCAN_WAIT = 120.0  # seconds Syncthing has to scan the project for what handoff wrote
SYNC_WAIT = 600.0  # seconds handoff waits for the folder to be in sync toward the devices
POLL = 1.0  # seconds between its looks at the completion
PARK = "--park is B12's and not built yet; settle and retire every lane, then hand off"
SENDS = ("sendreceive", "sendonly")  # the folder types whose local changes Syncthing sends
OWN = ("run.ended", "handoff")  # the events handoff writes, once per epoch
SHAPE = (KeyError, TypeError, AttributeError, ValueError)  # what an answer in another shape raises
UNREAD = "Syncthing answers in a shape steward does not read"


class Left(Refusal):
    """A failure once the lease is released: its parts say what is left."""


def configure(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--to",
        metavar="<device>",
        help="the Syncthing device (its name or ID) taking over; by default every connected one sharing "
        "the project's folder",
    )
    parser.add_argument("--park", action="store_true", help="park live lanes for re-dispatch (B12; refused)")


def run(args: argparse.Namespace) -> int:
    environ = dict(os.environ)
    if args.park:
        print(f"steward handoff: refused: {PARK}", file=sys.stderr)
        return 1
    try:
        root = resolve(args.project, environ, Path.cwd()).root
        _handoff(root, args.to, environ)
    except Left as error:
        print(log.inert(f"steward handoff: {lanecmd.recordable(*parts(error))}"), file=sys.stderr)
        return 1
    except watch.ERRORS as error:  # a refusal may quote what git, Orca or Syncthing said
        refusal = Marked(parts(error)).then("; `steward handoff` again is safe")
        print(log.inert(f"steward handoff: {lanecmd.recordable(*refusal)}"), file=sys.stderr)
        return 1
    return 0


def _handoff(root: Path, to: str | None, environ: dict[str, str]) -> None:
    project = config.load(root)
    zone = zoneinfo.ZoneInfo(project.timezone)
    here = events.host_id(root, environ, create=True)
    repo = lease.arbiter(project)
    held = None
    if repo is not None:
        source, url = lease.origin(root, repo)
        held = lease.current(root, source, url, here, environ)
    epoch = held.epoch if held else events.latest(root)[1]
    released = bool(held and held.host == here and held.released_at)
    done = _done(root, here, epoch, released)
    if repo is not None and not (
        held is not None and held.host == here and (not released or "handoff" in done)
    ):
        raise lease.refusal(held, zone)
    # Every run checks the state now, whatever an earlier one did or where it refused, as with no lease a
    # refusal after the `handoff` event leaves the same log as a handoff that only the sync failed
    scan, devices = _checked(root, project, to, environ)
    if not released:  # else this host's own handoff released the lease, and only the sync is left
        cursors = _stop_watchers(root)
        _inbox(root)  # again: a watcher may have delivered an entry before it stopped
        secret._lock(root, argparse.Namespace(), environ)
        _say("vault: no conflict copy, and no agent holds it unlocked")
        if "run.ended" not in done:
            runs = [launch["run"] for launch in lanes.records(root).values() if launch.get("run")]
            data = {"run": runs[-1] if runs else None}
            events.append(root, "run.ended", actor="root", data=data, environ=environ, epoch=epoch)
        _say("inbox: drained and acknowledged; the coordinator's run is recorded as ended")
        if "handoff" not in done:
            data = {"epoch": epoch, "to": to, "cursors": cursors}
            events.append(root, "handoff", actor="root", data=data, environ=environ, epoch=epoch)
        _fsync(root, here)  # before the release, so no power loss after it loses the event
        log_area = events.log_dir(root) / here  # and what it wrote is in Syncthing's index, so a peer gets it
        _held(root, scan, environ, {log_area: _days(log_area)})
        _say(f"log: the handoff is logged at epoch {epoch}, fsynced and in Syncthing's index")
        if held is not None:
            _say(lease.release(root, source, url, held, environ, zone))
        else:
            _say("lease: none, as project.toml names no ops or primary repo")
    _synced(scan, devices, to, environ)
    _say("handed off: the next machine takes over with `steward resume`")


def _checked(
    root: Path, project: config.Config, to: str | None, environ: dict[str, str]
) -> tuple[dict[str, str], dict[str, str]]:
    """Every check, in DESIGN §6.6's order, before anything changes: each refuses at once, naming what fails
    and the remedy. Returns what `_syncing` does."""
    _lanes(root)
    _code(root, project)
    _inbox(root)
    _resources(root, environ)
    _vault(root)
    return _syncing(root, project, to, environ)


def _say(line: str) -> None:
    print(log.inert(line), flush=True)


def _lanes(root: Path) -> None:
    """Every lane is settled and retired: in the log, and on this host's launch records."""
    connection = cache.refresh(root)
    try:
        rows = connection.execute("SELECT id, status FROM lanes WHERE status IS NOT 'retired'").fetchall()
    finally:
        connection.close()
    unretired = {row["id"]: row["status"] for row in rows}
    for lane, launch in lanes.records(root).items():
        if not launch.get("retired"):
            unretired.setdefault(lane, "not retired on this host")
    if unretired:
        named = ", ".join(f"{lane} ({status})" for lane, status in sorted(unretired.items()))
        step = (
            "lanes are not retired; let each settle, process its worker_done and retire it with `steward "
            "lane retire <lane>`, then hand off"
        )
        raise Refusal(*Marked((step,)).marked("The lanes", Written(named)))
    _say("lanes: every lane is settled and retired")


def _code(root: Path, project: config.Config) -> None:
    """Every `[[repos]]` checkout cloned here, and the tool's own, is clean, and origin holds its HEAD now:
    HEAD is in the history of a branch `git ls-remote` reads on origin, never of a remote-tracking ref, which
    a branch deleted or moved on origin since the last fetch leaves behind. A checkout whose origin cannot be
    asked refuses."""
    # A checkout lanes share is read through steward's own git directory for it (`source_git`), and asked of
    # GitHub at its slug's URL (`origin_url`); the tool's own, unless it is one of them, at its origin's URL
    checkouts = [
        (
            root / "src" / repo.name,
            functools.partial(dispatch.source_git, root / "src" / repo.name, registrations=True),
            repo.slug,
        )
        for repo in project.repos
    ]
    if not any(events.same(dispatch.CHECKOUT, path) for path, _, _ in checkouts):
        checkouts.append((dispatch.CHECKOUT, functools.partial(dispatch.git, cwd=dispatch.CHECKOUT), None))
    for path, git, slug in checkouts:
        if not path.is_dir():  # not cloned here: nothing here to lose
            continue
        if git("status", "--porcelain", "-z", "--untracked-files=normal"):
            raise Refused(f"{path} has changes git has not committed; commit and push them, then hand off")
        if not git("rev-parse", "--verify", "--quiet", "HEAD", check=False):
            continue  # no commit yet
        try:
            if slug:
                url = dispatch.origin_url(dispatch.common_dir(path), slug)
            else:
                url = git("config", "--get", "remote.origin.url")
            listed = git("ls-remote", url, "refs/heads/*", remote=url)
            # Of HEAD's history, the commits no branch origin has holds: none when one holds HEAD. A tip this
            # checkout lacks holds none of it until it is fetched, with no ref written, as a checkout only
            # behind origin lacks the tip of a branch that holds HEAD now
            tips = [line.split("\t")[0] for line in listed.split("\n") if line]
            unheld = "\n".join(["HEAD", *(f"^{tip}" for tip in tips)])
            held = git("rev-list", "--count", "--ignore-missing", "--stdin", stdin=unheld) == "0"
            if not held and tips:
                git(*dispatch.FETCH, url, *tips, remote=url)
                held = git("rev-list", "--count", "--stdin", stdin=unheld) == "0"
        except Refusal as error:
            cannot = Marked((f"steward cannot ask origin whether it holds the head of {path}: ",))
            raise Refusal(*cannot.then(*parts(error)).then("; reach origin, then hand off")) from None
        if not held:
            branch = git("symbolic-ref", "--quiet", "--short", "HEAD", check=False)
            unpushed = Marked((f"no branch on origin holds the head of {path}; push it, then hand off",))
            raise Refusal(*unpushed.marked("Its branch", *([Written(branch)] if branch else [])))
    _say("code: every checkout is clean and origin holds its head")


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


def _resources(root: Path, environ: dict[str, str]) -> None:
    """Nothing steward records of a lane still runs on this host: a plain lane's supervisor, an Orca lane's
    terminal, which one `terminal list` shows, however many lanes are on record (DESIGN §6.6 names what B12
    and `heavy` add)."""
    records = lanes.records(root)
    for lane, launch in records.items():
        if launch["backend"] == "plain" and plain.running(launch):
            pid = (launch.get("supervisor") or {}).get("pid")
            raise Refused(f"lane {lane}'s supervisor (pid {pid}) still runs; end it, then hand off")
    terminals = {
        lane: terminal
        for lane, launch in records.items()
        if launch["backend"] == "orca" and (terminal := launch.get("terminal"))
    }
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
    if copies := sorted(vault.parent.glob("agents.sync-conflict-*")):
        step = (
            "a Syncthing conflict copy of the vault is there; merge it at your own terminal with "
            f"`keepassxc-cli merge -s {vault} <the copy>`, archive the copy, then hand off"
        )
        raise Refusal(*Marked((step,)).marked("The copy", Written(str(copies[0]))))


def _syncing(
    root: Path, project: config.Config, to: str | None, environ: dict[str, str]
) -> tuple[dict[str, str], dict[str, str]]:
    """The scan of the root (the ID of the Syncthing folder that holds it, the deepest of them, matched by
    identity (`events.same`), as a case-insensitive filesystem or a bind mount names it otherwise, and the
    root's path in it), and the devices the sync waits for, ID → name: `to`, by its name or ID, or every
    connected one. Refused, before anything of the project changes, unless Syncthing can carry what handoff
    writes: a folder that sends this host's changes and is not paused, that Syncthing says syncs each file
    the next machine needs (`_carried`), shared with a connected device that shares it back."""
    at = Path(events.real(root))
    holds = f"the Syncthing folder that holds {root}"
    try:
        holding = []
        for each in syncthing.rest(environ, "/rest/config/folders"):
            top = Path(each["path"]).expanduser() if each.get("path") else None
            up = next((up for up in (at, *at.parents) if top and events.same(up, top)), None)
            if up is not None:
                holding.append((len(up.parts), up, each))
        if not holding:
            raise Refused(f"no Syncthing folder holds {root}; share it with the next machine, then hand off")
        _, up, folder = max(holding, key=lambda held: held[0])
        folder_id = str(folder["id"])
        if folder.get("type") not in SENDS:
            only = Marked(
                (f"{holds} sends none of this host's changes; make it send and receive, then hand off",)
            )
            raise Refusal(*only.marked("Its type", Written(str(folder.get("type")))))
        if folder.get("paused"):
            raise Refused(f"{holds} is paused, so it syncs nothing; resume it, then hand off")
        sub = at.relative_to(up)
        scan = {"folder": folder_id, **({"sub": sub.as_posix()} if sub != Path() else {})}
        _held(root, scan, environ, _carried(root, project))
        me = syncthing.rest(environ, "/rest/system/status")["myID"]
        names = {
            device["deviceID"]: str(device.get("name") or device["deviceID"])
            for device in syncthing.rest(environ, "/rest/config/devices")
        }
        listed = syncthing.rest(environ, "/rest/system/connections")["connections"]
        connected = {device for device, state in listed.items() if state.get("connected")}
        shared = [device["deviceID"] for device in folder["devices"] if device["deviceID"] != me]
        if to is not None:
            shared = [device for device in shared if to in (device, names.get(device))]
            if not shared:
                unknown = Marked((f"no device of that name or ID shares {holds}",))
                raise Refusal(*unknown.marked("The device", Written(to)))
        devices = {device: names.get(device, device) for device in shared if device in connected}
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
    except SHAPE:
        raise syncthing.Unreachable(UNREAD) from None
    return scan, devices


def _held(root: Path, scan: dict[str, str], environ: dict[str, str], areas: dict[Path, list[Path]]) -> None:
    """Syncthing's own word on each file of `areas`, as only it knows what its ignore patterns match: refused
    unless, once it has scanned the project (`scan`), its index holds the file at its size and time here, not
    ignored, nor only another device's copy. One listing per area, however many files: of the root itself, its
    own entries alone."""
    syncthing.rest(environ, "/rest/db/scan", post=True, timeout=SCAN_WAIT, **scan)
    try:
        for area, files in areas.items():
            if not files:
                continue
            prefix = "/".join((*PurePosixPath(scan.get("sub", "")).parts, *area.relative_to(root).parts))
            depth = {"levels": "0"} if area == root else {}
            tree = syncthing.rest(environ, "/rest/db/browse", folder=scan["folder"], prefix=prefix, **depth)
            indexed = _indexed(tree)
            for path in sorted(files):
                stat = path.stat()
                kept = (stat.st_size, stat.st_mtime_ns // 10**9)
                if indexed.get(path.relative_to(area).as_posix()) != kept:
                    raise Refused(
                        f"the Syncthing folder that holds {root} does not sync {path}, which the next "
                        "machine needs: Syncthing's index has no copy of it as it is here, as an ignore "
                        "pattern matches it or a scan has not caught up; keep it out of the folder's "
                        ".stignore, then hand off"
                    )
    except SHAPE:
        raise syncthing.Unreachable(UNREAD) from None


def _carried(root: Path, project: config.Config) -> dict[Path, list[Path]]:
    """What of the root the next machine needs, by top-level area (the root itself for its own files): each
    regular file that steward's own sync rules leave to Syncthing (`syncthing.excluded`), so a file steward
    starts to sync is needed with no change here, but what steward never reads: a name that starts with a dot
    (a .DS_Store, steward's staging files, Syncthing's own; `init` writes the root's .gitignore anew) and a
    Syncthing conflict copy (`<name>.sync-conflict-…`, which doctor asks the owner to merge)."""
    repos, areas = {repo.name for repo in project.repos}, {}
    for top, directories, files in os.walk(root):
        at = Path(top)
        relative = PurePosixPath(*at.relative_to(root).parts)
        directories[:] = sorted(
            name for name in directories if name[0] != "." and not syncthing.excluded(relative / name, repos)
        )
        areas.setdefault(root / relative.parts[0] if relative.parts else root, []).extend(
            at / name
            for name in files
            if not (name[0] == "." or ".sync-conflict-" in name or syncthing.excluded(relative / name, repos))
            and (at / name).is_file()
            and not (at / name).is_symlink()
        )
    return areas


def _days(log: Path) -> list[Path]:
    """A host's day files of the log, as `events` reads them: never a conflict copy Syncthing made of one."""
    return [log / name for name in events._days(log)]


def _indexed(tree: list[dict]) -> dict[str, tuple[int, int]]:
    """Each entry of a `/rest/db/browse` tree by its path in it, with its size and its modification time in
    whole seconds, as Syncthing's index holds it."""
    found = {}
    for entry in tree:
        stamp = datetime.datetime.fromisoformat(re.sub(r"\.\d+", "", entry["modTime"]))
        found[entry["name"]] = (int(entry["size"]), int(stamp.timestamp()))
        below = _indexed(entry.get("children", []))
        found |= {f"{entry['name']}/{name}": held for name, held in below.items()}
    return found


def _stop_watchers(root: Path) -> dict[str, str | None]:
    """Stop each `steward watch` running on this host, found by the lock it holds, as project.toml may no
    longer name its group, as a Monitor's stop does (SIGTERM, on which it logs its final cursor), and wait
    until its lock is free; returns each one's final cursor."""
    cursors, kinds = {}, watch.names()
    for lock in sorted(cache.monitors_dir(root).glob("*.lock")):
        name = lock.stem  # `checks <group>` too
        if name.partition(" ")[0] not in kinds or not watch.running(root, name):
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
        cursors[name] = watch._cursor({"last_event": monitor.get("last_event")})
        _say(f"monitor: stopped `steward watch {name}`, its final cursor {cursors[name] or '-'}")
    return cursors


def _done(root: Path, here: str, epoch: int, released: bool) -> set[str]:
    """Which of handoff's own events (`OWN`) this host logged at `epoch` since it last did anything else
    there, so a run again writes none twice: any other event of this host's at that epoch but the lease's
    release (and the floor its push reserves first, `log.reserved`) is new work, which a handoff then hands
    off anew. Once this host has `released` the lease at `epoch`, so at its last release there: its handoff
    released it only with no other event between, and what it logged since counts not (a `steward note`
    takes no lease)."""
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
        syncthing.rest(environ, "/rest/db/scan", post=True, timeout=SCAN_WAIT, **scan)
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
