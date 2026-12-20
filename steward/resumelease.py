"""Origin's lease, as `steward resume` reads and takes it, through the arbiter's checkout, cloned first where
it is not here (`_arbiter`): read once in step 2, where another host's release waits for its event here
(`released`); taken after exactly that in step 3 (`take`), with what its release vouched for recorded
(`record_vouched`); and a refusal once this host holds it (`held_refusal`)."""

from __future__ import annotations

import argparse
import stat
import zoneinfo
from pathlib import Path

from steward import (
    cache,
    config,
    events,
    expect,
    lease,
    leasechange,
    log,
    owngit,
    park,
    repositories,
    resumecode,
    safefiles,
    watch,
)
from steward.refusals import Marked, Refusal, Refused, parts

STEAL = "only with the owner's explicit OK, `steward resume --steal --reason \"<the owner's words>\"`"
WITHOUT = "taken over without it, by --steal"  # the warning of what the owner's steal goes on without
_say = log.say


def held_refusal(error: Exception, epoch: int) -> Refusal:
    """`error` as a refusal once this host holds the lease, at `epoch`: the lease is this host's from then on,
    so the owner corrects what refused here, not where it was."""
    held = f"; this host holds the lease now (epoch {epoch}): correct that on this machine"
    return Refusal(*Marked(parts(error)).then(held))


def released(root: Path, project: config.Config, steal: bool, environ: dict[str, str]) -> lease.Lease | None:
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


def take(
    root: Path,
    project: config.Config,
    args: argparse.Namespace,
    environ: dict[str, str],
    zone: zoneinfo.ZoneInfo,
    checked: lease.Lease | None,
) -> tuple[int | None, lease.Lease | None]:
    """Step 3: take the lease by compare-and-swap (`leasechange.take`) after exactly `checked`, the lease step
    2 checked, never one read again, so a change that lands on origin after that check refuses the take, by
    name, and a run again checks it again; kept when this host holds it already. One held elsewhere refuses
    with its holder and epoch, unless the owner's `--steal`. Returns the epoch this host holds and the lease
    change it took over from, the parent of its lease commit, whose holder's run step 7 records as ended:
    None for each with no arbiter, and for the change with no change before it. Each refusal once its push
    landed says this host holds the lease (`held_refusal`), but where another host's change came after it, as
    this host then holds none."""
    if (arbiter := _arbiter(root, project, environ)) is None:
        _say("lease: none, as project.toml names no ops or primary repo")
        return None, None
    source, url = arbiter
    here = events.host_id(root, environ, create=True)
    remedy = f"; hand it off there with `steward handoff`, or, if that machine is gone for good, {STEAL}"
    reason = args.reason or "resume"
    try:
        took, epoch = leasechange.take(
            root, source, url, checked, reason, steal=args.steal, environ=environ, zone=zone
        )
    except leasechange.Moved as error:
        moved = (
            f"LEASE: it changed on origin after resume checked it, so resume took nothing: it is "
            f"{error.lease.line(zone)} now; run resume again, which checks it again"
        )
        raise Refused(moved) from None
    except lease.Unheld as error:
        raise Refusal(*Marked(parts(error)).then(remedy)) from None
    except leasechange.Landed as error:
        raise held_refusal(error, error.epoch) from None
    _say(f"lease: {took}")
    try:
        mine = lease.current(root, source, url, here, environ)
        if lease.holds(mine, here):
            listed = ("rev-list", "--parents", "--max-count=1", mine.commit)
            parent = owngit.source_git(source, *listed).split()[1:]
            return epoch, lease._commit(source, parent[0]) if parent else None
    except watch.ERRORS as error:
        raise held_refusal(error, epoch) from None
    # Another host's change came after it, so this host holds none
    raise Refusal(*Marked(parts(lease.refusal(mine, zone))).then(remedy))


def record_vouched(root: Path, previous: lease.Lease | None) -> None:
    """Step 3's last part: record in the vouch record, which no lane writes (`park.vouching`), which a
    take empties, the lanes that `previous`, the lease change step 3 took over from, by exact ref and
    compare-and-swap, vouched for as parked, each with its start's digest, the only lanes and starts `lane
    redispatch` starts again; none after any change but a release of `handoff --park`'s. A run again, from
    the same change, adds each one it lacks, never one a redispatch used up since."""
    parked = previous.parked if previous else ()

    def vouch() -> None:
        with park.vouching(root) as found:
            for lane, digest in parked:
                found.setdefault(lane, (digest, None))

    repositories.written(safefiles.local_dir(root) / park.VOUCHED, stat.S_IFREG, vouch)
    _say(f"parked: the lease's release vouches for {', '.join(lane for lane, _ in parked) or 'no lane'}")
    if previous and previous.released_at:  # a steal takes over no request
        taken, skipped = expect.take(root, previous.requests, previous.released_at)
        _say(f"owner requests: the lease's release carries {', '.join(taken) or 'none this host lacks'}")
        for ident in skipped:
            _say(f"WARN: owner requests: skipped an owner.requested of {ident} in the log, of another shape")


def _arbiter(root: Path, project: config.Config, environ: dict[str, str]) -> tuple[Path, str] | None:
    """The lease's arbiter checkout and origin's URL (`lease.origin`), through which steps 2 and 3 read the
    lease, the checkout cloned first when it is not here (`repositories.clone`), as on a machine that takes
    the project over for the first time; None with no arbiter."""
    repo = lease.arbiter(project)
    if repo is None:
        return None
    with repositories.locked(environ, resumecode.LOCKED):
        repositories.clone(root, repo)
    return lease.origin(root, repo)
