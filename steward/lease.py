"""`steward lease show|take|release`: one coordinating machine per project at a time (DESIGN §6.2).

The arbiter is `refs/steward/lease` on origin of the project's ops repo, else of its primary repo. Each lease
is a commit whose message records its host, epoch and reason, and a release a commit after it that records
`released_at`. Each change pushes a commit whose parent is the current one, never forced, so of two racing
changes origin takes exactly one and the other refuses. Every take, steal and release is also an event, which
the cache's `lease` table is projected from; an event written under an older epoch than the lease before it
is fenced (`cache.FENCED`) unless its own host took that lease. Each commit records its event's clock, and the
next change's event is above it, so a change is after the one it replaced in log order whatever the hosts'
clocks say. Every read but doctor's logs the changes of this host's on origin's lease history that its log
lacks, as their pushes would have (`current`), and raises this host's epoch to that of another host's lease it
finds there (`_seen`). `hold` is the check of every command only the holder runs.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import re
import sqlite3
import sys
import zoneinfo
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import NamedTuple

from steward import cache, clock, config, dispatch, events, lanes, log, scrub
from steward.clock import Hlc
from steward.dispatch import Refusal, Refused, Written, parts
from steward.project import GITHUB_REMOTE, resolve, working_dir

REF = "refs/steward/lease"
EPOCH = re.compile(r"[1-9][0-9]{0,17}")  # below `events.MAX_EPOCH`
DIGEST = re.compile(r"[0-9a-f]{64}")  # a parked lane's start's (`lanecmd.digested`)
TAKE = "take it with `steward lease take`"
RESUME = (  # a lease a machine released
    "take it with `steward resume` after a handoff, which takes over the lanes it parked, else with"
    " `steward lease take`"
)
VOUCHED = "parked"  # in `local/`: the vouch record (`vouched`)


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
    # next machine starts only from (`vouched`), as no lane writes the lease
    parked: tuple[tuple[str, str], ...] = ()
    # Of every release: each owner request open on its host, with its digest, which `resume` takes over from
    # the log (`expect.carry`), as it takes over no request a lane wrote there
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
    """The repo's checkout and origin's URL, which is GitHub's repo of the slug (`dispatch.origin_url`)."""
    source = root / "src" / repo.name
    return source, dispatch.origin_url(source, repo.slug)


def read(source: Path, url: str) -> Lease | None:
    """The lease origin holds now, read by `git ls-remote` and, when the checkout lacks its commit, fetched
    with no ref written; None when origin has no lease ref. Asked of GitHub by https first, as a lane's push
    reaches it (the owner's credential helper), and by `url`, origin's own, only when that fails or gives
    no answer, so an ssh origin whose identities are absent never holds a read until `GIT_WAIT` (#548), while
    a host with no https credentials, or whose https asks hang (a credential helper waiting on a locked
    keyring), still reads by ssh. Where both routes hang, a read refuses after twice `GIT_WAIT`."""
    https = dispatch.https_url(GITHUB_REMOTE.fullmatch(url).group(1))
    try:
        listed = dispatch.source_git(source, "ls-remote", https, REF, remote=https)
        url = https
    except Refusal:
        if url == https:
            raise
        listed = dispatch.source_git(source, "ls-remote", url, REF, remote=url)
    sha = next((line.split("\t")[0] for line in listed.split("\n") if line.endswith(f"\t{REF}")), None)
    if sha is None:
        return None
    if not dispatch.SHA.fullmatch(sha):
        raise Refusal(f"LEASE: origin's {REF} names no commit: ", Written(sha))
    unlike = Refusal(f"LEASE: origin's {REF} is at {sha}, which is no lease commit steward wrote")
    if dispatch.source_git(source, "cat-file", "-t", sha, check=False) != "commit":
        dispatch.source_git(source, *dispatch.FETCH, url, REF, remote=url, registrations=True)
        if dispatch.source_git(source, "cat-file", "-t", sha) != "commit":  # a blob, a tree or a tag
            raise unlike
    lease = _commit(source, sha)
    if lease is None:
        raise unlike
    return lease


def _commit(source: Path, sha: str) -> Lease | None:
    """The commit `sha` of the checkout, as `_parsed` reads it."""
    return _parsed(sha, dispatch.source_git(source, "cat-file", "commit", sha).partition("\n\n")[2])


def _parsed(sha: str, message: str) -> Lease | None:
    """The lease commit `sha` whose message is `message`, or None when steward wrote no such message."""
    fields = dict(line.split(": ", 1) for line in message.splitlines() if ": " in line)
    host, epoch, taken = (fields.get(key, "") for key in ("host", "epoch", "taken_at"))
    hlc = fields.get("hlc")
    if not (events.HOST_ID.fullmatch(host) and EPOCH.fullmatch(epoch) and taken):
        return None
    if hlc is not None and Hlc.parse(hlc) is None:
        return None
    from steward import expect  # which imports what imports this module

    parked, requests = (
        tuple(tuple(entry.split(":")) for entry in fields.get(key, "").split())
        for key in ("parked", "requests")
    )
    if not all(
        len(pair) == 2 and name.fullmatch(pair[0]) and DIGEST.fullmatch(pair[1])
        for pairs, name in ((parked, lanes.NAME), (requests, expect.REQUEST_ID))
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
    (`_seen`): one more read of each host's newest day file on a host that does not hold it."""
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
        _once(root, kind, change, environ)
    _seen(root, lease, here, environ)
    return lease


def _seen(root: Path, lease: Lease | None, here: str, environ: dict[str, str]) -> None:
    """Raise this host's epoch to that of `lease`, read on origin, when another host's lease is above the
    epoch the logs here hold (`events.latest`): with a `log.reserved` floor at that epoch and after the clock
    its commit records (`events.append`'s `reserve`). So every event this host writes after it has seen
    another host's change, by a read or by a push it lost to it, carries that change's epoch and sorts after
    it, and is never fenced by it once its event syncs here (DESIGN §6.2). A lease of this host's own never
    fences its events (`cache.UNDER`)."""
    if lease is None or lease.host == here or lease.epoch <= events.latest(root, environ)[1]:
        return
    after = Hlc.parse(lease.hlc)
    subject = f"lease:{lease.epoch}"
    events.append(
        root, "log.reserved", actor="root", subject=subject, environ=environ, after=after, reserve=lease.epoch
    )


def _once(root: Path, kind: str, change: Lease, environ: dict[str, str]) -> None:
    """Log the landed `change` at the epoch and clock its commit records, unless this host's log holds it,
    checked again under the log's lock: by the push that landed it or by a read's reconcile, whichever is
    first, so it is logged exactly once."""

    def unlogged(_: dict) -> None:  # or another process of this host logged it
        if _logged(root, change):
            raise _Logged

    with contextlib.suppress(_Logged):
        _log(root, kind, change, environ, before=unlogged)


def _own(source: Path, tip: Lease, here: str) -> Iterator[tuple[Lease | None, str]]:
    """The commits of origin's lease ref from `tip` back whose message names the host `here`, newest first,
    each as `_parsed` reads it with its first parent's SHA (empty for none): found by git's own filter, so no
    other host's commit reaches Python, and read in pages of 1, 2, 4 and on, only as far back as the caller
    goes, so a steady read reads one. The pattern's syntax and the message's encoding are named, so no
    `grep.patternType` or `i18n.*` of the owner's changes what is matched or read."""
    skip, count = 0, 1
    while True:
        listed = dispatch.source_git(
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
    place, which no cache read counts. Only a valid line counts (`events.accepted`), whatever its clock, as a
    line the cache skips logs nothing."""
    names = ("host", "epoch", "taken_at", "released_at")
    mark, key = f'"hlc":"{change.hlc}"'.encode(), tuple(getattr(change, name) for name in names)
    first = f"{Hlc.parse(change.hlc).date()}.jsonl"
    for path in events.log_files(root):
        if path.parent.name != change.host or path.name < first:
            continue
        found = (
            events.accepted(line, clock.MAX_WALL)
            for line, _ in events.complete_lines(root, path, 0, last=True)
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


class Moved(Unheld):
    """The LEASE line of a change that origin refused because its lease is no longer the one the change was
    made after: another change, `lease`, came first (`_push`)."""

    def __init__(self, lease: Lease, *parts: str):
        super().__init__(*parts)
        self.lease = lease


class Landed(Refusal):
    """A refusal once a change landed on origin, at its `epoch`: the write of its event here failed (`_once`),
    which the next read writes (`current`)."""

    def __init__(self, epoch: int, *parts: str):
        super().__init__(*parts)
        self.epoch = epoch


def refusal(lease: Lease | None, zone: zoneinfo.ZoneInfo) -> Unheld:
    if lease is None:
        return Unheld(f"LEASE: no machine holds it, as origin has no {REF}: {TAKE}")
    if lease.released_at:
        return Unheld(f"LEASE: {lease.line(zone)}: {RESUME}")
    return Unheld(f"LEASE: {lease.line(zone)}")


def holds(lease: Lease | None, here: str) -> bool:
    """Whether host `here` holds `lease`: taken by it and not released since."""
    return lease is not None and not lease.released_at and lease.host == here


def hold(root: Path, environ: dict[str, str], *, reconcile: bool = True) -> Lease | None:
    """The lease this host holds, read from origin now (`current`), or None for a project with no arbiter;
    refused with the LEASE line (Unheld) on any other host: before each dispatch and merge check, as each
    leased watcher (`watch github`, `inbox`, `checks`) starts and then beside its ticks (`watch._Lease`),
    before `secret set` reads its value, and in `doctor`, which writes nothing, so it reads origin alone (no
    `reconcile`).
    `init` writes `project.toml` only into a root that has none, so with no repo there and no lease, it needs
    no check; a command that writes it into a root that has one must take this check."""
    project = config.load(root)
    repo = arbiter(project)
    if repo is None:
        return None
    (source, url), here = origin(root, repo), events.host_id(root, environ, create=True)
    lease = current(root, source, url, here, environ) if reconcile else read(source, url)
    if not holds(lease, here):
        raise refusal(lease, zoneinfo.ZoneInfo(project.timezone))
    return lease


def configure(parser: argparse.ArgumentParser) -> None:
    from steward.cli import global_options

    actions = parser.add_subparsers(title="actions", dest="action", metavar="<action>", required=True)
    actions.add_parser(
        "show", parents=[global_options()], help="print who holds the lease, as origin has it now"
    )
    take = actions.add_parser(
        "take",
        parents=[global_options()],
        help="take the lease for this machine; one held elsewhere only with --steal",
    )
    take.add_argument(
        "--steal",
        action="store_true",
        help="take it from a machine that holds it, which needs the owner's explicit OK; needs --reason",
    )
    take.add_argument("--reason", default="", metavar="<why>", help="why, recorded with the lease")
    actions.add_parser("release", parents=[global_options()], help="release the lease this machine holds")


def run(args: argparse.Namespace) -> int:
    environ = dict(os.environ)
    if args.action == "take" and args.steal and not args.reason.strip():
        print("steward lease take: usage error: --steal needs --reason <why>", file=sys.stderr)
        return 2
    # The vouch lock's module (`vouching`), loaded before a step that can run out of descriptors (#425)
    if args.action == "take":
        from steward import watch  # noqa: F401 - which imports this module

    try:
        root = resolve(args.project, environ, working_dir()).root
        project = config.load(root)
        repo = arbiter(project)
        if repo is None:
            raise Refused("the project has no lease: project.toml names no ops or primary repo")
        line = _act(root, repo, args, environ, zoneinfo.ZoneInfo(project.timezone))
    except (*log.ERRORS, ValueError) as error:  # a refusal may quote what git or origin said
        print(log.inert(f"steward lease {args.action}: {log.recordable(*parts(error))}"), file=sys.stderr)
        return 1
    print(log.inert(line))
    return 0


def _act(
    root: Path, repo: config.Repo, args: argparse.Namespace, environ: dict[str, str], zone: zoneinfo.ZoneInfo
) -> str:
    source, url = origin(root, repo)
    here = events.host_id(root, environ, create=True)
    lease = current(root, source, url, here, environ)
    if args.action == "show":
        return f"{lease.line(zone)}{', here' if lease.host == here else ''}" if lease else f"no lease: {TAKE}"
    if args.action == "release":
        if not holds(lease, here):
            raise refusal(lease, zone)
        return release(root, source, url, lease, environ, zone)
    return take(root, source, url, lease, args.reason, steal=args.steal, environ=environ, zone=zone)[0]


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
    """Take the lease after `lease`, origin's as the caller read it (`current`), for this host, by a push
    of a commit after exactly `lease` that only a fast-forward passes: `lease take` and `resume`. One held
    here already is kept; one held elsewhere only a `steal` takes, else it refuses with the LEASE line.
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
    with vouching(root) as found:
        found.clear()
    reason = " ".join(reason.split()) or "take"
    # Above origin's epoch and every one the logs hold, so a ref deleted on origin, or an arbiter moved to an
    # ops repo added later, never starts the epochs again under the ones already logged
    epoch = max(lease.epoch if lease else 0, events.latest(root, environ)[1]) + 1
    new = Lease("", here, epoch, reason, clock.iso(clock.now(environ)))
    kind = "lease.stolen" if held else "lease.taken"
    return _change(root, source, url, kind, new, lease, environ, zone), epoch


def vouched(root: Path) -> dict[str, tuple[str, str | None]]:
    """The vouch record, in `local/`, which no lane writes (DESIGN §6.6): lane id → the digest of the start
    (`lanecmd.digested`) of each parked lane a release of `handoff --park` vouched for, as `steward resume`
    took it over, or this host's park vouched for it, and the lane `lane redispatch` started in its place once
    one did, which uses the vouch up: never vouched for again, nor carried on. None before any."""
    top = events.local_dir(root)
    try:
        text = events.contents(top / VOUCHED, whose="steward", top=top).decode()
    except FileNotFoundError:
        return {}
    lines = (line.split(" ") for line in text.splitlines())
    return {lane: (digest, (used or [None])[0]) for lane, digest, *used in lines}


@contextlib.contextmanager
def vouching(root: Path) -> Iterator[dict[str, tuple[str, str | None]]]:
    """The vouch record (`vouched`) to change, under its lock: what the caller leaves in it is written back
    whole, by rename, so a crash leaves it as it was before or after, never between."""
    from steward import watch  # which imports this module

    top = events.local_dir(root)
    cause = "steward cannot take the lock of the record of the lanes it vouches for, so it leaves it as it is"
    with watch.locked(top / f"{VOUCHED}.lock", top=top, cause=cause):
        found = vouched(root)
        yield found
        lines = (f"{lane} {digest}{f' {used}' if used else ''}\n" for lane, (digest, used) in found.items())
        events.replace(top / VOUCHED, "".join(sorted(lines)), top=top)


def release(
    root: Path,
    source: Path,
    url: str,
    lease: Lease,
    environ: dict[str, str],
    zone: zoneinfo.ZoneInfo,
    parked: tuple[tuple[str, str], ...] = (),
) -> str:
    """Release `lease`, the one this host holds as origin has it now (`current`): `lease release` and
    `handoff`, which releases the epoch its `handoff` event carries, vouching for the lanes it `parked`; each
    carries this host's open owner requests (`expect.carry`)."""
    from steward import expect  # which imports what imports this module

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
    lease: Lease | None,
    environ: dict[str, str],
    zone: zoneinfo.ZoneInfo,
) -> str:
    """Log and push `new`, the change `kind` after `lease`, origin's now; returns the line that says so. A
    refusal once the push landed is `Landed`."""
    # The event passes every check and takes its clock under the log's lock, and that clock is written as the
    # floor of this host's later ones (`events.append`'s `reserve`), so a change whose event would refuse
    # never reaches origin, the commit records the event's own clock, and this host's events written while it
    # pushes, or after its process died, sort after it. The push runs with the lock free, as the lock is held
    # for local work alone (#411's agent logs under it by a deadline), and the change is then logged as a
    # read's reconcile logs it, once (`_once`)
    after = Hlc.parse(lease.hlc) if lease else None
    reserved = _log(root, kind, new, environ, after=after, reserve=lease.epoch if lease else 0)
    new = new._replace(hlc=reserved["hlc"])
    _push(root, source, url, new, lease, environ, zone)
    try:
        _once(root, kind, new, environ)
    except (events.EventError, OSError) as error:
        raise Landed(new.epoch, *parts(error)) from None
    return f"{'released' if new.released_at else 'took'} the lease: {new.line(zone)}"


def _log(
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
    (`_seen`). A push that fails once origin took it (the connection dropped after the update) has won; any
    other way its event goes unwritten, the next read logs it (`current`)."""
    message = new.message()
    scrub.check(message)  # origin keeps it
    tree = dispatch.source_git(source, "mktree")  # the empty tree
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
    commit = dispatch.source_git(
        source, *settings, "commit-tree", "--no-gpg-sign", *after, tree, stdin=message
    )
    push = ("push", "--quiet", "--no-signed", "--recurse-submodules=no")
    try:
        dispatch.source_git(source, *push, url, f"{commit}:{REF}", remote=url)
    except dispatch.Failed:
        now = read(source, url)
        _seen(root, now, new.host, environ)
        # Won also when another change is stacked on it already (a steal right after it landed)
        if (
            now is not None
            and dispatch.source_git(source, "merge-base", commit, now.commit, check=False) == commit
        ):
            return
        if now is not None and now.commit != (parent.commit if parent else None):
            raise Moved(now, *refusal(now, zone).args) from None
        raise


# The `lease` table, projected from the events (DESIGN §3). A fenced event never reaches it (`cache._ingest`).
def _project(connection: sqlite3.Connection, event: dict) -> None:
    data = event.get("data") if isinstance(event.get("data"), dict) else {}
    epoch, host = lanes.as_int(data.get("epoch")), lanes.as_text(data.get("host"))
    if epoch is None or host is None:  # a synced line's: foreign input
        return
    if event["kind"] == "lease.released":
        connection.execute(
            "UPDATE lease SET released_at = ? WHERE epoch = ? AND host = ?",
            (lanes.as_text(data.get("released_at")), epoch, host),
        )
    else:
        connection.execute(
            "INSERT OR REPLACE INTO lease VALUES (?, ?, ?, NULL, ?, ?)",
            (
                epoch,
                host,
                lanes.as_text(data.get("taken_at")),
                lanes.as_text(data.get("reason")),
                event["id"],
            ),
        )


def logged(connection: sqlite3.Connection) -> Lease | None:
    """The latest lease the log holds, its highest epoch: `steward now`'s, and `steward alarm`'s while origin
    cannot be read."""
    latest = connection.execute("SELECT * FROM lease ORDER BY epoch DESC LIMIT 1").fetchone()
    if latest is None:
        return None
    return Lease("", *(latest[key] for key in ("host", "epoch", "reason", "taken_at", "released_at")))


def view(connection: sqlite3.Connection, zone: zoneinfo.ZoneInfo) -> list[str]:
    """`steward now`'s lines of the lease: the latest the log holds, then each fenced event."""
    lease = logged(connection)
    if lease is None:
        return []
    fenced = connection.execute(
        f"SELECT *, {cache.UNDER} AS under FROM events WHERE {cache.FENCED} ORDER BY hlc, host, id"
    ).fetchall()
    return [lease.line(zone)] + [
        f"fenced: {log.local(row['ts'], zone)}  {row['host']}  {row['kind']}  {row['subject'] or '-'}: epoch "
        f"{row['epoch']}, written under epoch {row['under']}, never applied"
        for row in fenced
    ]


for _kind in ("lease.taken", "lease.stolen", "lease.released"):
    cache.PROJECTIONS[_kind] = _project
