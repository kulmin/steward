"""`steward handoff [--to <device>]`: the lease holder gives up the lease and leaves nothing behind that the
next machine needs (DESIGN §6.6).

Every check runs first, in DESIGN's order, and refuses at the first that fails, with its reason and remedy,
before anything is changed: the lanes, the code, the inbox, what is left of each lane on this host, the vault
and Syncthing. Only then does handoff act: it stops this host's watchers, locks the vault's agent, records the
coordinator's run as ended, fsyncs the log, writes its `handoff` event and releases the lease at that event's
epoch (`lease.release`), and last waits, bounded, for Syncthing to report the project's folder complete. Each
step is safe to run again: an event already logged at the lease's epoch is not written twice, and a run on a
host whose own handoff released the lease goes on with the sync alone. Any other host refuses with the LEASE
line, so nothing runs on a non-holder.
"""

from __future__ import annotations

import argparse
import functools
import os
import signal
import sys
import time
import zoneinfo
from pathlib import Path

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
SYNC_WAIT = 600.0  # seconds handoff waits for the folder to be complete toward the devices
POLL = 1.0  # seconds between its looks at the completion
PARK = "--park is B12's and not built yet; settle and retire every lane, then hand off"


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
        mine = held is not None and held.host == here
        if not (mine and (not held.released_at or _logged(root, "handoff", here, held.epoch))):
            raise lease.refusal(held, zone)
    if held is None or not held.released_at:  # else this host's handoff released it: only the sync is left
        folder, devices = _checked(root, project, to, environ)
        cursors = _stop_watchers(root)
        _inbox(root)  # again: a watcher may have delivered an entry before it stopped
        secret._lock(root, argparse.Namespace(), environ)
        _say("vault: no conflict copy, and no agent holds it unlocked")
        epoch = held.epoch if held else events.latest(root)[1]
        if held is None or not _logged(root, "run.ended", here, epoch):
            runs = [launch["run"] for launch in lanes.records(root).values() if launch.get("run")]
            data = {"run": runs[-1] if runs else None}
            events.append(root, "run.ended", actor="root", data=data, environ=environ, epoch=epoch)
        _say("inbox: drained and acknowledged; the coordinator's run is recorded as ended")
        _fsync(root, here)
        if held is None or not _logged(root, "handoff", here, epoch):
            data = {"epoch": epoch, "to": to, "cursors": cursors}
            events.append(root, "handoff", actor="root", data=data, environ=environ, epoch=epoch)
        _say(f"log: fsynced, and the handoff is logged at epoch {epoch}")
        if held is not None:
            _say(lease.release(root, source, url, held, environ, zone))
        else:
            _say("lease: none, as project.toml names no ops or primary repo")
    else:
        folder, devices = _syncing(root, to, environ)
    _synced(root, folder, devices, to, environ)
    _say("handed off: the next machine takes over with `steward resume`")


def _checked(
    root: Path, project: config.Config, to: str | None, environ: dict[str, str]
) -> tuple[dict, dict[str, str]]:
    """Every check, in DESIGN §6.6's order, before anything changes: each refuses at once, naming what fails
    and the remedy. Returns the Syncthing folder and the devices the sync waits for."""
    _lanes(root)
    _code(root, project)
    _inbox(root)
    _resources(root, environ)
    _vault(root)
    return _syncing(root, to, environ)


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
    """Every `[[repos]]` checkout here, and the tool's own, is clean, and its HEAD is on a remote branch."""
    # A checkout lanes share is read through steward's own git directory for it (`source_git`)
    checkouts = [
        *(
            (root / "src" / repo.name, functools.partial(dispatch.source_git, root / "src" / repo.name))
            for repo in project.repos
        ),
        (dispatch.CHECKOUT, functools.partial(dispatch.git, cwd=dispatch.CHECKOUT)),
    ]
    for path, git in checkouts:
        if not path.is_dir():  # not cloned here: nothing here to lose
            continue
        if git("status", "--porcelain", "-z", "--untracked-files=normal"):
            raise Refused(f"{path} has changes git has not committed; commit and push them, then hand off")
        if not git("rev-parse", "--verify", "--quiet", "HEAD", check=False):
            continue  # no commit yet
        if not git("for-each-ref", "--contains", "HEAD", "--count=1", "--format=%(refname)", "refs/remotes/"):
            branch = git("symbolic-ref", "--quiet", "--short", "HEAD", check=False)
            unpushed = Marked((f"no remote holds the head of {path}; push it, then hand off",))
            raise Refusal(*unpushed.marked("Its branch", *([Written(branch)] if branch else [])))
    _say("code: every checkout is clean and its head pushed")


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
    terminal (DESIGN §6.6 names what B12 and `heavy` add)."""
    for lane, launch in lanes.records(root).items():
        if launch["backend"] == "plain" and plain.running(launch):
            pid = (launch.get("supervisor") or {}).get("pid")
            raise Refused(f"lane {lane}'s supervisor (pid {pid}) still runs; end it, then hand off")
        if launch["backend"] == "orca" and (terminal := launch.get("terminal")):
            try:
                gone = orca.terminal_worktree(environ, terminal) is None
            except orca.OrcaError as error:
                cannot = f"Orca cannot say whether lane {lane}'s terminal still runs: "
                raise Refusal(cannot, *said(error)) from None
            if not gone:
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


def _syncing(root: Path, to: str | None, environ: dict[str, str]) -> tuple[dict, dict[str, str]]:
    """The Syncthing folder that holds the root and the devices the sync waits for, ID → name: `to`, by its
    name or ID, or every connected one; refused when none shares the folder or is connected."""
    folder = syncthing.folder(environ, root)
    try:
        me = syncthing.rest(environ, "/rest/system/status")["myID"]
        names = {
            device["deviceID"]: str(device.get("name") or device["deviceID"])
            for device in syncthing.rest(environ, "/rest/config/devices")
        }
        listed = syncthing.rest(environ, "/rest/system/connections")["connections"]
        connected = {device for device, state in listed.items() if state.get("connected")}
        shared = [device["deviceID"] for device in folder["devices"] if device["deviceID"] != me]
    except (KeyError, TypeError, AttributeError):
        raise syncthing.Unreachable("Syncthing answers in a shape steward does not read") from None
    if to is not None:
        shared = [device for device in shared if to in (device, names.get(device))]
        if not shared:
            unknown = Marked((f"no device of that name or ID shares the Syncthing folder that holds {root}",))
            raise Refusal(*unknown.marked("The device", Written(to)))
    devices = {device: names.get(device, device) for device in shared if device in connected}
    if not devices:
        whom = "the device" if to else "no device that shares it"
        raise Refused(
            f"the Syncthing folder that holds {root}: {whom} is not connected, so nothing would receive the "
            "log; connect it, then hand off"
        )
    return folder, devices


def _stop_watchers(root: Path) -> dict[str, str | None]:
    """Stop each `steward watch` running on this host, as a Monitor's stop does (SIGTERM, on which it logs
    its final cursor), and wait until its lock is free; returns each one's final cursor."""
    cursors = {}
    for name in watch.instances(root):
        if not watch.running(root, name):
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


def _logged(root: Path, kind: str, here: str, epoch: int) -> bool:
    """Whether this host logged a `kind` event at `epoch`: a run again after a failure writes none twice."""
    connection = cache.refresh(root)
    try:
        query = "SELECT 1 FROM events WHERE kind = ? AND host = ? AND epoch = ? LIMIT 1"
        return connection.execute(query, (kind, here, epoch)).fetchone() is not None
    finally:
        connection.close()


def _fsync(root: Path, here: str) -> None:
    """Flush this host's log, each day file and its directory, to disk."""
    directory = events.log_dir(root) / here
    for path in [*sorted(directory.glob("*.jsonl")), directory]:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def _synced(
    root: Path, folder: dict, devices: dict[str, str], to: str | None, environ: dict[str, str]
) -> None:
    """Have Syncthing scan the project for what handoff wrote, then wait, at most SYNC_WAIT, until the folder
    is 100% complete toward each device. Left, naming what is left, when it is not, or Syncthing fails: by
    then the lease is released."""
    again = f"`steward handoff`{' with the same --to' if to else ''} again waits for it"
    names = ", ".join(sorted(devices.values()))
    behind: dict[str, float] = {}
    try:
        top = Path(folder["path"]).expanduser()
        sub = Path(events.real(root)).relative_to(events.real(top)).as_posix()
        scan = {"folder": folder["id"], **({"sub": sub} if sub != "." else {})}
        syncthing.rest(environ, "/rest/db/scan", post=True, timeout=SCAN_WAIT, **scan)
        deadline = time.monotonic() + SYNC_WAIT
        while True:
            behind = {}
            for device, name in devices.items():
                shown = syncthing.rest(environ, "/rest/db/completion", folder=folder["id"], device=device)
                if float(shown["completion"]) < 100:
                    behind[name] = float(shown["completion"])
            if not behind or time.monotonic() >= deadline:
                break
            time.sleep(POLL)
    except (*watch.ERRORS, KeyError, TypeError) as error:
        failed = Marked(("all but the sync is done; left: the sync, as ",)).then(*parts(error), f"; {again}")
        raise Left(*failed.marked("The devices", Written(names))) from None
    if behind:
        now = ", ".join(f"{name} at {completion:g}%" for name, completion in sorted(behind.items()))
        late = Marked(
            (f"all but the sync is done; left: the sync, not complete after {SYNC_WAIT:g} s; {again}",)
        )
        raise Left(*late.marked("Behind", Written(now)))
    _say(f"sync: the Syncthing folder that holds the project is 100% complete toward {names}")
