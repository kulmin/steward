"""What `steward handoff` asks Syncthing (DESIGN §6.6): the folder that holds the root and the devices that
share it (`folder_of`, `peers_of`), which resume and doctor look up here too; before anything changes, that
the folder would carry what the next machine needs (`syncing`); that its index holds what handoff wrote
(`index_holds`); and, once the lease is released, the wait for the folder to be in sync (`synced`)."""

from __future__ import annotations

import datetime
import re
import stat
import time
from collections.abc import Iterator
from pathlib import Path, PurePosixPath

from steward import (
    config,
    eventread,
    events,
    filesystem,
    log,
    samefile,
    syncblock,
    syncplan,
    syncrules,
    syncthing,
    watch,
)
from steward.refusals import Marked, Refusal, Refused, Written, parts

SYNC_WAIT = 600.0  # seconds handoff waits for the folder to be in sync toward the devices
POLL = 1.0  # seconds between its looks at the completion, and at the lanes it told to park (`handoffpark`)
SENDS = ("sendreceive", "sendonly")  # the folder types whose local changes Syncthing sends


class Left(Refusal):
    """A failure once the lease is released: its parts say what is left."""


def syncing(
    root: Path, project: config.Config, to: str | None, environ: dict[str, str]
) -> tuple[dict[str, str], dict[str, str]]:
    """The scan of the root (`folder_of`'s), and the devices the sync waits for, ID → name: `to`, by its name
    or ID, or every connected one. Refused, before anything of the project changes, unless Syncthing can carry
    what handoff writes: a folder that sends this host's changes and is not paused (`folder_of`), that
    Syncthing says syncs each file the next machine needs (`_carried`), shared with a connected device that
    shares it back; and unless steward's block of `.stignore` leaves out what it means to
    (`syncplan.unlinked`), brought up to date once every check that does not read it has passed, so a refusal
    writes nothing, as the whole file provably does (`syncplan.keep_out`): where it does not, steward cannot
    tell which files of a delisted clone the next machine needs (`syncblock.unlisted`)."""
    holds = f"the Syncthing folder that holds {root}"
    syncplan.unlinked(root, {repo.name for repo in project.repos})
    scan, folder = folder_of(root, environ)
    folder_id = scan["folder"]
    try:
        peers = peers_of(environ, folder)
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
        index_holds(root, scan, environ, _carried(root, project, environ))  # against the block as written
    except syncthing.SHAPE:
        raise syncthing.Unreachable(syncthing.UNREAD) from None
    return scan, devices


def folder_of(root: Path, environ: dict[str, str]) -> tuple[dict[str, str], dict]:
    """The scan of the root: the ID of the Syncthing folder that holds it, the deepest of them, matched by
    identity (`samefile.same`), as a case-insensitive filesystem or a bind mount names it otherwise, and the
    root's path in it (`sub`); and that folder as Syncthing's config has it. Refused unless the folder sends
    this host's changes and is not paused: handoff's and resume's one lookup of it (DESIGN §6.6)."""
    at = Path(samefile.real(root))
    holds = f"the Syncthing folder that holds {root}"
    try:
        holding = []
        for each in syncthing.rest(environ, "/rest/config/folders"):
            top = Path(each["path"]).expanduser() if each.get("path") else None
            if top is None or not filesystem.probe(stat.S_ISDIR, top):  # one steward cannot look at refuses
                continue
            if (up := next((up for up in (at, *at.parents) if samefile.same(up, top)), None)) is not None:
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


def peers_of(environ: dict[str, str], folder: dict) -> dict[str, tuple[str, bool]]:
    """Each device but this one that shares `folder` (`folder_of`'s), by its ID: its name, or its ID where it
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


def index_holds(
    root: Path, scan: dict[str, str], environ: dict[str, str], areas: dict[Path, list[Path]]
) -> None:
    """Syncthing's own word on each file of `areas`, as only it knows what its ignore patterns match: refused
    unless, once it has scanned the project (`scan`), its index holds the file at its size and time here, not
    ignored, nor only another device's copy. A live lane may log meanwhile (#618), so a day file of this
    host's own, which no other host writes, that grew from before the scan to after the listing is held to its
    size alone, any between the two: a clock set back may give it any time. One listing per area, however many
    files: of the root itself, its own entries alone."""
    own = eventread.log_dir(root) / events.host_id(root, environ, create=False)
    days = (path for files in areas.values() for path in files if path.parent == own)
    before = {path: path.stat().st_size for path in days if eventread.LOG_FILE.fullmatch(path.name)}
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


def synced(scan: dict[str, str], devices: dict[str, str], to: str | None, environ: dict[str, str]) -> None:
    """Have Syncthing scan the project (`scan`, `syncing`'s) for what handoff wrote, then wait, at most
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
    log.say(f"sync: the Syncthing folder that holds the project is in sync toward {names}")
