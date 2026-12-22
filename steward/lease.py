"""The project lease: one coordinating machine per project at a time (DESIGN §6.2).

The arbiter is `refs/steward/lease` on origin of the project's ops repo, else of its primary repo. Each lease
is a commit whose message records its host, epoch and reason, and a release a commit after it that records
`released_at`. Each change pushes a commit whose parent is the current one, never forced, so of two racing
changes origin takes exactly one and the other refuses. Every take, steal and release is also an event, which
the cache's `lease` table is projected from; an event written under an older epoch than the lease before it
is fenced (`cache.FENCED`) unless its own host took that lease. Each commit records its event's clock, and the
next change's event is above it, so a change is after the one it replaced in log order whatever the hosts'
clocks say. Every read but doctor's logs the changes of this host's on origin's lease history that its log
lacks, as their pushes would have (`current`), and raises this host's epoch to that of another host's lease it
finds there (`seen`). `hold` is the check of every command only the holder runs.

`steward lease` is `leasecmd`; a take and a release push in `leasechange`; the `lease` table is `leaselog`'s;
the vouch record of parked lanes is `park`'s (`park.vouching`).
"""

from __future__ import annotations

import contextlib
import re
import zoneinfo
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import NamedTuple

from steward import clock, config, eventread, events, gitfetch, gitrun, lanerecord, log, owner, owngit
from steward.clock import Hlc
from steward.project import GITHUB_REMOTE
from steward.refusals import Refusal, Written

REF = "refs/steward/lease"
EPOCH = re.compile(r"[1-9][0-9]{0,17}")  # below `eventread.MAX_EPOCH`
DIGEST = re.compile(r"[0-9a-f]{64}")  # a parked lane's start's (`park.digested`)
TAKE = "take it with `steward lease take`"
RESUME = (  # a lease a machine released
    "take it with `steward resume` after a handoff, which takes over the lanes it parked, else with"
    " `steward lease take`"
)


class Lease(NamedTuple):
    """A lease commit on origin: `commit` is its SHA, empty for one not pushed yet."""

    commit: str
    host: str
    epoch: int
    reason: str
    taken_at: str
    released_at: str | None = None
    hlc: str | None = None  # its event's clock: none on a commit not steward's own push made
    # Of a release by `handoff --park`: each lane parked, with its start's digest, which a redispatch on the
    # next machine starts only from (`park.vouched`), as no lane writes the lease
    parked: tuple[tuple[str, str], ...] = ()
    # Of every release: each owner request open on its host, with its digest, which `resume` takes over from
    # the log (`owner.carry`), as it takes over no request a lane wrote there
    requests: tuple[tuple[str, str], ...] = ()

    def line(self, zone: zoneinfo.ZoneInfo) -> str:
        if self.released_at:
            return f"released by {self.host} at {log.local(self.released_at, zone)} (epoch {self.epoch})"
        return f"held by {self.host} since {log.local(self.taken_at, zone)} (epoch {self.epoch})"

    def message(self) -> str:
        """The commit message, the record origin keeps of it: a title, then one `key: value` line each."""
        state = f"released by {self.host}" if self.released_at else f"held by {self.host}"
        fields = {
            "host": self.host,
            "epoch": self.epoch,
            "reason": self.reason,
            "taken_at": self.taken_at,
            "released_at": self.released_at,
            "hlc": self.hlc,
            "parked": " ".join(f"{lane}:{digest}" for lane, digest in self.parked) or None,
            "requests": " ".join(f"{ident}:{digest}" for ident, digest in self.requests) or None,
        }
        lines = (f"{key}: {value}" for key, value in fields.items() if value is not None)
        return f"steward lease: epoch {self.epoch}, {state}\n\n" + "\n".join(lines) + "\n"


def arbiter(project: config.Config) -> config.Repo | None:
    """The repo whose origin holds the lease: the ops repo, else the primary one. A project with neither has
    no lease, and its lease checks pass: it has nothing to dispatch, merge or poll on GitHub."""
    for role in ("ops", "primary"):
        if found := next((repo for repo in project.repos if repo.role == role), None):
            return found
    return None


def origin(root: Path, repo: config.Repo) -> tuple[Path, str]:
    """The repo's checkout and origin's URL, which is GitHub's repo of the slug (`gitfetch.origin_url`)."""
    source = root / "src" / repo.name
    return source, gitfetch.origin_url(source, repo.slug)


def read(source: Path, url: str) -> Lease | None:
    """The lease origin holds now, read by `git ls-remote` and, when the checkout lacks its commit, fetched
    with no ref written; None when origin has no lease ref. Asked of GitHub by https first, as a lane's push
    reaches it (the owner's credential helper), and by `url`, origin's own, only when that fails or gives
    no answer, so an ssh origin whose identities are absent never holds a read until `GIT_WAIT` (#548), while
    a host with no https credentials, or whose https asks hang (a credential helper waiting on a locked
    keyring), still reads by ssh. Where both routes hang, a read refuses after twice `GIT_WAIT`."""
    https = gitfetch.https_url(GITHUB_REMOTE.fullmatch(url).group(1))
    try:
        listed = owngit.source_git(source, "ls-remote", https, REF, remote=https)
        url = https
    except Refusal:
        if url == https:
            raise
        listed = owngit.source_git(source, "ls-remote", url, REF, remote=url)
    sha = next((line.split("\t")[0] for line in listed.split("\n") if line.endswith(f"\t{REF}")), None)
    if sha is None:
        return None
    if not gitrun.SHA.fullmatch(sha):
        raise Refusal(f"LEASE: origin's {REF} names no commit: ", Written(sha))
    unlike = Refusal(f"LEASE: origin's {REF} is at {sha}, which is no lease commit steward wrote")
    if owngit.source_git(source, "cat-file", "-t", sha, check=False) != "commit":
        owngit.source_git(source, *gitfetch.FETCH, url, REF, remote=url, registrations=True)
        if owngit.source_git(source, "cat-file", "-t", sha) != "commit":  # a blob, a tree or a tag
            raise unlike
    lease = _commit(source, sha)
    if lease is None:
        raise unlike
    return lease


def _commit(source: Path, sha: str) -> Lease | None:
    """The commit `sha` of the checkout, as `_parsed` reads it."""
    return _parsed(sha, owngit.source_git(source, "cat-file", "commit", sha).partition("\n\n")[2])


def _parsed(sha: str, message: str) -> Lease | None:
    """The lease commit `sha` whose message is `message`, or None when steward wrote no such message."""
    fields = dict(line.split(": ", 1) for line in message.splitlines() if ": " in line)
    host, epoch, taken = (fields.get(key, "") for key in ("host", "epoch", "taken_at"))
    hlc = fields.get("hlc")
    if not (events.HOST_ID.fullmatch(host) and EPOCH.fullmatch(epoch) and taken):
        return None
    if hlc is not None and Hlc.parse(hlc) is None:
        return None
    parked, requests = (
        tuple(tuple(entry.split(":")) for entry in fields.get(key, "").split())
        for key in ("parked", "requests")
    )
    if not all(
        len(pair) == 2 and name.fullmatch(pair[0]) and DIGEST.fullmatch(pair[1])
        for pairs, name in ((parked, lanerecord.NAME), (requests, owner.REQUEST_ID))
        for pair in pairs
    ):
        return None
    reason, released = fields.get("reason", ""), fields.get("released_at")
    return Lease(sha, host, int(epoch), reason, taken, released, hlc, parked, requests)


class _Logged(Exception):
    """The change is logged already: another process of this host logged it first."""


def current(root: Path, source: Path, url: str, here: str, environ: dict[str, str]) -> Lease | None:
    """The lease origin holds now (`read`), once each change this host pushed and its log lacks is logged,
    oldest first, as its push would have written it: at the epoch and clock its commit records, whether or not
    another host's change replaced it since. So a change that landed on origin while its own event was never
    written (a read-back that failed, a push that timed out, a signal or a crash after the push, a write that
    failed) is logged at the next read, exactly once: only by the host it names, whose log is its own, and
    checked again under the log's lock. Its host's events written while it held the change then stay under
    it, as in the push world, and are applied. The walk back from the tip reads this host's changes alone
    (`_own`), and stops at the first one its log holds, or one with no `hlc`: as every push reads first, an
    unlogged change of this host only follows its newest logged one, and other hosts' changes are never this
    host's to log. A commit with no `hlc`, which no steward push makes, is a hand-made state with no event to
    reconcile (#336). Each unlogged change's kind is read from its parent, whoever made it. So a steady read
    is the ref's read, one `git log` that returns this host's newest change, and the day files of this host's
    log from that change's clock's day to the one that holds its event (`_logged`), however long the lease's
    history and whoever made it. Then this host's epoch rises to the lease's, when another host's is above it
    (`seen`): one more read of each host's newest day file on a host that does not hold it."""
    lease = read(source, url)
    walked = []
    for change, parent in _own(source, lease, here) if lease else ():
        if change is None or not change.hlc or _logged(root, change):
            break
        walked.append((change, parent))
    for change, parent in reversed(walked):
        prior = _commit(source, parent) if parent else None
        if change.released_at:
            kind = "lease.released"
        else:
            kind = "lease.stolen" if prior and not prior.released_at else "lease.taken"
        log_once(root, kind, change, environ)
    seen(root, lease, here, environ)
    return lease


def seen(root: Path, lease: Lease | None, here: str, environ: dict[str, str]) -> None:
    """Raise this host's epoch to that of `lease`, read on origin, when another host's lease is above the
    epoch the logs here hold (`eventread.latest`): with a `log.reserved` floor at that epoch and after the
    clock its commit records (`events.append`'s `reserve`). So every event this host writes after it has seen
    another host's change, by a read or by a push it lost to it, carries that change's epoch and sorts after
    it, and is never fenced by it once its event syncs here (DESIGN §6.2). A lease of this host's own never
    fences its events (`cache.UNDER`)."""
    if lease is None or lease.host == here or lease.epoch <= eventread.latest(root, environ)[1]:
        return
    after = Hlc.parse(lease.hlc)
    subject = f"lease:{lease.epoch}"
    events.append(
        root, "log.reserved", actor="root", subject=subject, environ=environ, after=after, reserve=lease.epoch
    )


def log_once(root: Path, kind: str, change: Lease, environ: dict[str, str]) -> None:
    """Log the landed `change` at the epoch and clock its commit records, unless this host's log holds it,
    checked again under the log's lock: by the push that landed it or by a read's reconcile, whichever is
    first, so it is logged exactly once."""

    def unlogged(_: dict) -> None:  # or another process of this host logged it
        if _logged(root, change):
            raise _Logged

    with contextlib.suppress(_Logged):
        log_change(root, kind, change, environ, before=unlogged)


def _own(source: Path, tip: Lease, here: str) -> Iterator[tuple[Lease | None, str]]:
    """The commits of origin's lease ref from `tip` back whose message names the host `here`, newest first,
    each as `_parsed` reads it with its first parent's SHA (empty for none): found by git's own filter, so no
    other host's commit reaches Python, and read in pages of 1, 2, 4 and on, only as far back as the caller
    goes, so a steady read reads one. The pattern's syntax and the message's encoding are named, so no
    `grep.patternType` or `i18n.*` of the owner's changes what is matched or read."""
    skip, count = 0, 1
    while True:
        listed = owngit.source_git(
            source,
            "log",
            "-z",
            "--basic-regexp",
            f"--grep=^host: {here}$",
            "--encoding=UTF-8",
            f"--skip={skip}",
            "-n",
            str(count),
            "--format=%H%n%P%n%B",
            tip.commit,
        )
        records = [record.strip("\n") for record in listed.split("\0") if record.strip("\n")]
        for record in records:
            sha, parents, message = record.split("\n", 2)
            yield _parsed(sha, message), parents.partition(" ")[0]
        if len(records) < count:
            return
        skip, count = skip + count, count * 2


def _logged(root: Path, change: Lease) -> bool:
    """Whether the log of the host `change` names holds its event, fenced or not: in the day file of its
    clock, where its push writes it, or a later one, the host's newest when its reconcile wrote it
    (`events.append`), so only the files from its clock's day to the one that holds it are read. The last
    line counts too, as an event there that lacks only its newline is whole and the next append ends it in
    place, which no cache read counts. Only a valid line counts (`eventread.accepted`), whatever its clock, as
    a line the cache skips logs nothing."""
    names = ("host", "epoch", "taken_at", "released_at")
    mark, key = f'"hlc":"{change.hlc}"'.encode(), tuple(getattr(change, name) for name in names)
    first = f"{Hlc.parse(change.hlc).date()}.jsonl"
    for path in eventread.log_files(root):
        if path.parent.name != change.host or path.name < first:
            continue
        found = (
            eventread.accepted(line, clock.MAX_WALL)
            for line, _ in eventread.complete_lines(root, path, 0, last=True)
            if line and mark in line
        )
        if any(
            event is not None
            and event["kind"].startswith("lease.")
            and isinstance(event.get("data"), dict)
            and tuple(event["data"].get(name) for name in names) == key
            for event in found
        ):
            return True
    return False


class Unheld(Refusal):
    """The LEASE line of a command only the holder runs, on a host that does not hold the lease."""


def refusal(lease: Lease | None, zone: zoneinfo.ZoneInfo) -> Unheld:
    if lease is None:
        return Unheld(f"LEASE: no machine holds it, as origin has no {REF}: {TAKE}")
    if lease.released_at:
        return Unheld(f"LEASE: {lease.line(zone)}: {RESUME}")
    return Unheld(f"LEASE: {lease.line(zone)}")


def holds(lease: Lease | None, here: str) -> bool:
    """Whether host `here` holds `lease`: taken by it and not released since."""
    return lease is not None and not lease.released_at and lease.host == here


def hold(
    root: Path, environ: dict[str, str], *, reconcile: bool = True, home: tuple[str, int] | None = None
) -> Lease | None:
    """The lease this host holds, read from origin now (`current`), or None for a project with no arbiter;
    refused with the LEASE line (Unheld) on any other host: before each dispatch and merge check, as each
    leased watcher (`watch github`, `inbox`, `checks`) starts and then beside its ticks (`watchcmd._Lease`),
    before `secret set` reads its value, and in `doctor`, which writes nothing, so it reads origin alone (no
    `reconcile`).
    `init` writes `project.toml` only into a root that has none, so with no repo there and no lease, it needs
    no check; a command that writes it into a root that has one must take this check.
    With `home`, a hosted start's (`hostedstart`), the lease must be that host's at that epoch instead, and a
    project with no arbiter refuses, as nothing says who its home is."""
    project = config.load(root)
    repo = arbiter(project)
    if repo is None:
        if home:
            raise Unheld("LEASE: this project has none, so no machine starts a lane here for another")
        return None
    (source, url), here = origin(root, repo), events.host_id(root, environ, create=True)
    lease = current(root, source, url, here, environ) if reconcile else read(source, url)
    zone = zoneinfo.ZoneInfo(project.timezone)
    if home and not (holds(lease, home[0]) and lease.epoch == home[1]):
        now = lease.line(zone) if lease else "no machine holds it"
        raise Unheld(f"LEASE: {now}, and this start is for {home[0]} at epoch {home[1]}")
    if not home and not holds(lease, here):
        raise refusal(lease, zone)
    return lease


def log_change(
    root: Path,
    kind: str,
    change: Lease,
    environ: dict[str, str],
    *,
    after: Hlc | None = None,
    before: Callable[[dict], None] | None = None,
    reserve: int | None = None,
) -> dict:
    """Log the lease change as its event, at its epoch, after the clock `after`, or at its own when its commit
    records one (`current`); `before` and `reserve` as `events.append` takes them, under the log's lock."""
    data = {key: getattr(change, key) for key in ("host", "epoch", "reason", "taken_at", "released_at")}
    return events.append(
        root,
        kind,
        actor="root",
        subject=f"lease:{change.epoch}",
        data=data,
        environ=environ,
        inline=tuple(data),
        epoch=change.epoch,
        after=after,
        at=Hlc.parse(change.hlc),
        before=before,
        reserve=reserve,
    )
