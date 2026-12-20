"""Taking and releasing the project lease by a push to origin (DESIGN §6.2): `take`, which `lease take`,
`resume` and an adopted session push, and `release`, which `lease release` and `handoff` push. Each change is
a commit after exactly the lease the caller read, never forced, so of two racing changes origin takes exactly
one and the other refuses (`Moved`); its event is logged once (`lease.log_once`), and a refusal once it landed
is `Landed`."""

from __future__ import annotations

import zoneinfo
from pathlib import Path

from steward import clock, eventread, events, expect, gitrun, lease, owngit, park, scrub
from steward.clock import Hlc
from steward.lease import Lease, Unheld, holds, refusal
from steward.refusals import Refusal, parts


class Moved(Unheld):
    """The LEASE line of a change that origin refused because its lease is no longer the one the change was
    made after: another change, `lease`, came first (`_push`)."""

    def __init__(self, lease: Lease, *parts: str):
        super().__init__(*parts)
        self.lease = lease


class Landed(Refusal):
    """A refusal once a change landed on origin, at its `epoch`: the write of its event here failed
    (`lease.log_once`), which the next read writes (`lease.current`)."""

    def __init__(self, epoch: int, *parts: str):
        super().__init__(*parts)
        self.epoch = epoch


def take(
    root: Path,
    source: Path,
    url: str,
    lease: Lease | None,
    reason: str,
    *,
    steal: bool,
    environ: dict[str, str],
    zone: zoneinfo.ZoneInfo,
) -> tuple[str, int]:
    """Take the lease after `lease`, origin's as the caller read it (`lease.current`), for this host, by a
    push of a commit after exactly `lease` that only a fast-forward passes: `lease take` and `resume`. One
    held here already is kept; one held elsewhere only a `steal` takes, else it refuses with the LEASE line.
    Returns the line that says what it did and the epoch this host holds."""
    here = events.host_id(root, environ, create=True)
    if holds(lease, here):
        return f"{lease.line(zone)}, here already", lease.epoch
    held = lease is not None and not lease.released_at
    if held and not steal:
        raise refusal(lease, zone)
    # Each take is a new lease, which vouches for no lane an earlier one did (`resume` records what the
    # release it took over from vouched for), emptied before the push, so a take cut off after it keeps none
    # either; a steal takes one held elsewhere
    with park.vouching(root) as found:
        found.clear()
    reason = " ".join(reason.split()) or "take"
    # Above origin's epoch and every one the logs hold, so a ref deleted on origin, or an arbiter moved to an
    # ops repo added later, never starts the epochs again under the ones already logged
    epoch = max(lease.epoch if lease else 0, eventread.latest(root, environ)[1]) + 1
    new = Lease("", here, epoch, reason, clock.iso(clock.now(environ)))
    kind = "lease.stolen" if held else "lease.taken"
    return _change(root, source, url, kind, new, lease, environ, zone), epoch


def release(
    root: Path,
    source: Path,
    url: str,
    lease: Lease,
    environ: dict[str, str],
    zone: zoneinfo.ZoneInfo,
    parked: tuple[tuple[str, str], ...] = (),
) -> str:
    """Release `lease`, the one this host holds as origin has it now (`lease.current`): `lease release` and
    `handoff`, which releases the epoch its `handoff` event carries, vouching for the lanes it `parked`; each
    carries this host's open owner requests (`expect.carry`)."""
    released = clock.iso(clock.now(environ))
    new = lease._replace(
        commit="", released_at=released, hlc=None, parked=parked, requests=expect.carry(root)
    )
    return _change(root, source, url, "lease.released", new, lease, environ, zone)


def _change(
    root: Path,
    source: Path,
    url: str,
    kind: str,
    new: Lease,
    parent: Lease | None,
    environ: dict[str, str],
    zone: zoneinfo.ZoneInfo,
) -> str:
    """Log and push `new`, the change `kind` after `parent`, origin's now; returns the line that says so. A
    refusal once the push landed is `Landed`."""
    # The event passes every check and takes its clock under the log's lock, and that clock is written as the
    # floor of this host's later ones (`events.append`'s `reserve`), so a change whose event would refuse
    # never reaches origin, the commit records the event's own clock, and this host's events written while it
    # pushes, or after its process died, sort after it. The push runs with the lock free, as the lock is held
    # for local work alone (#411's agent logs under it by a deadline), and the change is then logged as a
    # read's reconcile logs it, once (`lease.log_once`)
    after = Hlc.parse(parent.hlc) if parent else None
    reserved = lease.log_change(root, kind, new, environ, after=after, reserve=parent.epoch if parent else 0)
    new = new._replace(hlc=reserved["hlc"])
    _push(root, source, url, new, parent, environ, zone)
    try:
        lease.log_once(root, kind, new, environ)
    except (events.EventError, OSError) as error:
        raise Landed(new.epoch, *parts(error)) from None
    return f"{'released' if new.released_at else 'took'} the lease: {new.line(zone)}"


def _push(
    root: Path,
    source: Path,
    url: str,
    new: Lease,
    parent: Lease | None,
    environ: dict[str, str],
    zone: zoneinfo.ZoneInfo,
) -> None:
    """Push `new` as a commit after `parent`, never forced; refuse with the LEASE line (`Moved`) when another
    change came first, as origin then refuses this push, once this host's epoch has risen to that change's
    (`lease.seen`). A push that fails once origin took it (the connection dropped after the update) has won;
    any other way its event goes unwritten, the next read logs it (`lease.current`)."""
    message = new.message()
    scrub.check(message)  # origin keeps it
    tree = owngit.source_git(source, "mktree")  # the empty tree
    # No `encoding` header of the owner's `i18n.commitEncoding`: every reader takes the message as UTF-8
    settings = (
        "-c",
        "user.name=steward",
        "-c",
        f"user.email=steward@{new.host}",
        "-c",
        "i18n.commitEncoding=UTF-8",
    )
    after = ("-p", parent.commit) if parent else ()
    commit = owngit.source_git(source, *settings, "commit-tree", "--no-gpg-sign", *after, tree, stdin=message)
    push = ("push", "--quiet", "--no-signed", "--recurse-submodules=no")
    try:
        owngit.source_git(source, *push, url, f"{commit}:{lease.REF}", remote=url)
    except gitrun.Failed:
        now = lease.read(source, url)
        lease.seen(root, now, new.host, environ)
        # Won also when another change is stacked on it already (a steal right after it landed)
        if (
            now is not None
            and owngit.source_git(source, "merge-base", commit, now.commit, check=False) == commit
        ):
            return
        if now is not None and now.commit != (parent.commit if parent else None):
            raise Moved(now, *refusal(now, zone).args) from None
        raise
