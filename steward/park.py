"""A parked lane: the digest of the start its park vouches for (`digested`), the record of the lanes vouched
for (`vouched`, `vouching`), whether its park is recorded (`unrecorded`) and its retire over
(`retire_ended`), and what a redispatch starts it again from (`briefed`, `Redispatch`)."""

from __future__ import annotations

import contextlib
import hashlib
import json
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import NamedTuple

from steward import blobs, lanes, locks, refusals, safefiles
from steward.refusals import Marked, Refusal, Refused

# What `redispatch.redispatch` reads of a root `lane.started`, each also None, as `lanestart.start` writes it
STARTED = {
    **dict.fromkeys(("repo", "branch", "base", "head", "model", "effort"), str),
    "pr": int,
    "issue": int,
}
VOUCHED = "parked"  # in `local/`: the vouch record (`vouched`)


def digested(started: Mapping) -> str:
    """The digest of what a redispatch starts a lane from, of all its `lane.started` holds (DESIGN §2): its
    kind, agent and brief, and each field of STARTED, as canonical JSON. `lanestart.start` records it on the
    launch record, and the release of `handoff --park` carries it to the next machine in the lease
    (`lease.Lease`)."""
    fields = {key: started.get(key) for key in ("kind", "agent", "spec", *STARTED)}
    return hashlib.sha256(json.dumps(fields, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def unrecorded(root: Path, lane: str, launch: Mapping | None) -> bool:
    """Whether a park (`laneretire.retire`) recorded on this host's launch record, `launch`, the tip it
    checked, and the log holds no `lane.parked` of root's for the lane yet: a park cut off before its event,
    which `laneretire._parked` records."""
    return bool(launch and launch.get("parked")) and not lanes.logged(root, lane, "lane.parked")


def retire_ended(root: Path, lane: str, launch: Mapping) -> bool:
    """Whether the lane is retired with nothing of that left for another retire to end: on this host's launch
    record, `launch`, in the log, and, where a park retired it, recorded parked."""
    logged = launch.get("retired") and lanes.logged(root, lane, "lane.retired")
    return bool(logged) and not unrecorded(root, lane, launch)


class Redispatch(NamedTuple):
    """What `redispatch.redispatch` gives `lanestart.start` of the parked lane it starts a lane in place
    of."""

    lane: str  # the parked lane, whose vouch the start uses up (`vouching`)
    digest: str  # the digest of its start the vouch carries
    spec: str  # its brief, as its root `lane.started` names it, which the new lane's records as its own
    preamble: str  # the redispatch preamble, which the new lane's brief holds before `spec`
    head: str  # the commit its branch, or a gate's PR, must be at on origin (`resolve_target`'s `at`)


def briefed(root: Path, lane: str, digest: str | None, remedy: str) -> tuple[dict, str]:
    """The lane's `lane.started` whose `digested` is `digest`, the one its start wrote, and the brief it
    names, read from its blob, whose content the store checks against its hash: what a redispatch starts the
    lane again from, never what a lane wrote, which may be a start of root's in form, backdated (DESIGN §2).
    Refused, naming the lane, then `remedy`, when there is no such event or its brief cannot be read here."""
    rows = lanes.history(root, lane)
    started = next(
        (
            data
            for row in rows
            if row["kind"] == "lane.started" and digested(data := lanes.event_data(row)) == digest
        ),
        None,
    )
    try:
        if started is None or not isinstance(started.get("spec"), str):
            raise Refused("no `lane.started` in the log here is the start steward recorded of it")
        return started, blobs.get(root, started["spec"]).decode(errors="surrogateescape")
    except (Refused, blobs.BlobError) as error:
        unread = Marked((f"lane {lane}'s brief cannot be read here: ",)).then(*refusals.parts(error))
        raise Refusal(*unread.then(remedy)) from None


def vouched(root: Path) -> dict[str, tuple[str, str | None]]:
    """The vouch record, in `local/`, which no lane writes (DESIGN §6.6): lane id → the digest of the start
    (`digested`) of each parked lane a release of `handoff --park` vouched for, as `steward resume`
    took it over, or this host's park vouched for it, and the lane `lane redispatch` started in its place once
    one did, which uses the vouch up: never vouched for again, nor carried on. None before any."""
    top = safefiles.local_dir(root)
    try:
        text = safefiles.contents(top / VOUCHED, whose="steward", top=top).decode()
    except FileNotFoundError:
        return {}
    lines = (line.split(" ") for line in text.splitlines())
    return {lane: (digest, (used or [None])[0]) for lane, digest, *used in lines}


@contextlib.contextmanager
def vouching(root: Path) -> Iterator[dict[str, tuple[str, str | None]]]:
    """The vouch record (`vouched`) to change, under its lock: what the caller leaves in it is written back
    whole, by rename, so a crash leaves it as it was before or after, never between."""
    top = safefiles.local_dir(root)
    cause = "steward cannot take the lock of the record of the lanes it vouches for, so it leaves it as it is"
    with locks.locked(top / f"{VOUCHED}.lock", top=top, cause=cause):
        found = vouched(root)
        yield found
        lines = (f"{lane} {digest}{f' {used}' if used else ''}\n" for lane, (digest, used) in found.items())
        safefiles.replace(top / VOUCHED, "".join(sorted(lines)), top=top)
