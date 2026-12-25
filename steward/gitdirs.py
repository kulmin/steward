"""What a lane's git directory holds beyond a clean tree's (`unclean`): its files, by an allowlist, and the
object ids its own refs and reflogs name, on files or in a reftable, read as the files hold them, never
through git."""

from __future__ import annotations

import os
import re
import stat
import zlib
from collections.abc import Iterable
from pathlib import Path

from steward import filesystem, linkcheck, owngit
from steward.refusals import Refusal

# What git and steward leave in a clean tree's git directory on either ref format, by path below it, probed
# on both with every git feature that writes there, run to its end (#334): an allowlist, as none of it holds
# uncommitted content. FETCH_HEAD names fetched commits, COMMIT_EDITMSG holds the last commit's message,
# MERGE_RR a rerere merge's conflict ids (its resolutions are in the shared `rr-cache`), EDIT_DESCRIPTION the
# text `branch --edit-description` saved in the shared config, REPLACE_EDITOBJ the object `replace --edit`
# stored, gc.log what a detached `gc --auto` warned of, gc.log.lock its stderr while it still runs (#343),
# `info/sparse-checkout` the patterns `git sparse-checkout` left, even once disabled, `sharedindex.<id>` the
# base of a split index (core.splitIndex), kept after it is rewritten until git expires it,
# `fsmonitor--daemon.ipc` the socket of the core.fsmonitor daemon, which outlives the lane's agent, and the
# rest is git's bookkeeping. And what steward refuses on apart: the lock of a tree git keeps (`locked`,
# `laneremove.remove`) and a stale index.lock, which no git reads, a detach naming it (`orcatree`); and all
# below `modules` (`submodules.checked_out`). `..git.<hex>` is the tree's `.git` that a retire wrote and was
# killed before it renamed it into the tree (`orcatree._relink`).
CLEAN = re.compile(
    r"FETCH_HEAD|COMMIT_EDITMSG|MERGE_RR|EDIT_DESCRIPTION|REPLACE_EDITOBJ|gc\.log(\.lock)?"
    r"|info/sparse-checkout|index|commondir|gitdir|config\.worktree|sharedindex\.([0-9a-f]{40}|[0-9a-f]{64})"
    r"|fsmonitor--daemon\.ipc|locked|index\.lock|modules/.+|\.\.git\.[0-9a-f]{16}"
)
# The refs a tree's own ref store keeps, whatever the format: HEAD, ORIG_HEAD, AUTO_MERGE (the tree a merge, a
# rebase or a stash pop wrote out), REBASE_HEAD, which a rebase that stopped leaves once continued or skipped,
# and refs/worktree, refs/bisect and refs/rewritten, each by a name git's `check_refname_format` takes, as git
# writes no other. On files, one by any other name counts, whatever it holds: git's walk of loose refs skips
# one below a dot or ending in .lock unread and fails on any other, and its walk of reflogs skips each unread
# (probed on git 2.56). Each is a file below the git directory, its reflog one below `logs`; on reftable, a
# ref in the tables `reftable/tables.list` lists (`_table`), beside the stubs `HEAD` and `refs/heads` git
# writes for older gits. `lanework.work` counts each by the objects steward reads in it itself (`unclean`):
# git's own count reads no pseudo-ref, nor, on files, a reflog line dated 0. On reftable, steward counts each
# log record whatever its name, as git puts one in the tree's table under `worktrees/<tree>/…` too and never
# reads it back there.
OWN_REF = re.compile(
    r"HEAD|ORIG_HEAD|AUTO_MERGE|REBASE_HEAD"
    r"|(?!.*(\.\.|@\{))refs/(worktree|bisect|rewritten)"
    r"(/(?!\.)[^/\x00-\x20\x7f~^:?*\[\\]+(?<!\.lock))+(?<!\.)"
)
# A name `reftable/tables.list` lists, as git writes it: its update indexes, a random part, `.ref`.
TABLE = re.compile(rb"0x[0-9a-f]{12,16}-0x[0-9a-f]{12,16}-[0-9a-f]{8}\.ref")


def unclean(source: Path, launch: dict) -> tuple[set[str], set[str]]:
    """What the git directory of a lane's tree holds beyond a clean tree's, which `git status` never shows and
    the removal deletes (#334): a pending operation's state, a rebase's or merge's autostash, an am's patches,
    a notes merge's resolution, or what no git names, as paths below it and, in a reftable, ref names; and
    apart, the object ids the tree's own refs and their reflogs name there, and in a reftable those of every
    log record, one under a name not the tree's own too, which git never reads back, for `lanework.work` to
    count. An allowlist at every depth, as a list of the states known to hold work misses the next, and a name
    on it admits nothing below it: each file the walk finds (`filesystem.directories`), whatever it holds,
    unless it is a clean tree's (`CLEAN`) or what the repository's ref format reads there of the tree's own
    refs (`OWN_REF`), so `refs`, `logs` and `reftable` admit only that; and on reftable each ref the tables
    hold, MERGE_AUTOSTASH or a name git lists for no command (`WIP_STASH`) too, unless `OWN_REF`. Each own ref
    is read as its file or record holds it, every object id in it, a reflog's old ones too, never through git,
    whose count reads no pseudo-ref. Empty directories hold nothing. Any error raises, for `lanework.work` to
    count as work."""
    gitdir = launch["gitdir"]
    files = {path for path in files_below(gitdir) if not CLEAN.fullmatch(path)}
    storage = owngit.lane_git(
        source, launch, "config", "--local", "--get", "extensions.refstorage", ok=(0, 1)
    ).strip()
    if storage in ("", "files"):  # a ref, or its reflog, as a file below `logs`
        own = {path for path in files if OWN_REF.fullmatch(path.removeprefix("logs/"))}
        return files - own, object_ids(gitdir, own)
    if storage != "reftable":
        raise Refusal("a ref format steward does not read")
    # The tables the list names, read as git reads it: a line each, and a list git would refuse, or read
    # otherwise, raises.
    *names, last = _read(Path(gitdir, "reftable/tables.list")).split(b"\n")
    if last or not all(TABLE.fullmatch(name) for name in names):
        raise Refusal("a reftable table list steward cannot read")
    tables = [f"reftable/{name.decode()}" for name in names]
    refs: dict[str, str | None] = {}
    logs: dict[tuple[str, bytes], tuple[str, str] | None] = {}
    for table in tables:
        table_refs, table_logs = _table(Path(gitdir, table))
        refs.update(table_refs)
        logs.update(table_logs)
    held = files - {"HEAD", "refs/heads", "reftable/tables.list", *tables}
    held |= {name for name, oid in refs.items() if oid is not None and not OWN_REF.fullmatch(name)}
    own = {oid for name, oid in refs.items() if oid and OWN_REF.fullmatch(name)}
    # Every live log record's ids count, whatever its name: `reflog write` also puts one here under
    # `worktrees/<tree>/…`, which git never reads back.
    own |= {oid for ids in logs.values() if ids for oid in ids}
    return held, own


def files_below(gitdir: str | Path) -> set[str]:
    """Each file below the git directory `gitdir`, by its path there, found by a walk that follows no link and
    stops at steward's bounds (`filesystem.directories`); empty directories hold none. Any error raises."""
    files = set()
    for at, _, entries, error, _ in filesystem.directories(
        str(gitdir), linkcheck.GIT_DIR_ENTRIES, linkcheck.DEEPEST
    ):
        if error:
            raise error
        below = os.path.relpath(at(), gitdir)
        files.update(
            os.path.normpath(os.path.join(below, entry.name))
            for entry in entries
            if not entry.is_dir(follow_symlinks=False)
        )
    return files


def object_ids(gitdir: str | Path, paths: Iterable[str]) -> set[str]:
    """Every object id the files `paths` below `gitdir` hold, a reflog's old ones too, as the files hold them,
    never through git."""
    return {
        oid.decode() for path in paths for oid in re.findall(rb"[0-9a-fA-F]{40,}", _read(Path(gitdir, path)))
    }


def _table(table: Path) -> tuple[dict[str, str | None], dict[tuple[str, bytes], tuple[str, str] | None]]:
    """What the reftable `table` holds, read as git's own reader (v2.56) reads its documented format
    (`reftable.adoc`), version 1 or 2, so that no record it holds, one no git command lists too, is missed:
    each ref name, with the object id it names, the tag's for a peeled one, "" for a symref and None for a
    deletion; and each log record, by its name and update index, with its old and new object ids, or None for
    a deletion. A later table in the list overrides both as git reads them. A table git would refuse, or
    that this walk reads otherwise than git's lookup by name, raises (`Refusal`): a block longer than the
    block size, a restart at no record the walk decoded, a ref index whose footer position or entry offsets
    name a block the walk did not read, a prefix longer than the last name, names out of order or holding a
    NUL, a log block that does not inflate to its length, a footer that does not repeat the header or fails
    its CRC, as does one that is no file (`_read`). The keys and order of a ref index's entries are not
    checked: git writes them in order, and a lane that forged them could as well delete its commits."""
    data, refs, logs, pos = _read(table), dict[str, str | None](), {}, 0

    def varint(block: bytes) -> int:
        nonlocal pos
        value = block[pos] & 0x7F
        while block[pos] & 0x80:
            pos += 1
            value = (value + 1) << 7 | block[pos] & 0x7F
        pos += 1
        return value

    try:
        header, footer = {1: (24, 68), 2: (28, 72)}[data[4]]
        tail = data[-footer:]
        if data[:4] != b"REFT" or len(data) < header + footer or tail[:header] != data[:header]:
            raise ValueError("no reftable")
        if zlib.crc32(tail[:-4]) != int.from_bytes(tail[-4:], "big"):
            raise ValueError("a footer git refuses")
        size, index = int.from_bytes(data[5:8], "big"), int.from_bytes(tail[header : header + 8], "big")
        hashed = 20 if data[4] == 1 else {b"sha1": 20, b"s256": 32}[data[24:28]]
        end, at, last, walked, pointed = len(data) - footer, 0, b"", {ord("r"): set(), ord("i"): set()}, set()
        # The ref blocks, then, where the footer names a ref index, which git writes past 3 ref blocks, the
        # index blocks after them, every level's: a lookup follows its entries, a walk does not.
        for block in b"ri" if index else b"r":
            while at < end and data[start := at + (header if at == 0 else 0)] == block:
                walked[block].add(at)
                # Its length, from `at`, the file's header too.
                length = int.from_bytes(data[start + 1 : start + 4], "big")
                if not start + 4 < at + length <= end or (size and length > size):
                    raise ValueError("a block past its table or its block size")
                restarts = int.from_bytes(data[at + length - 2 : at + length], "big")
                stop, pos, name, fresh = at + length - 2 - 3 * restarts, start + 4, b"", set()
                while pos < stop:
                    record, prefix, suffixed = pos - at, varint(data), varint(data)
                    if not prefix:
                        fresh.add(record)
                    elif prefix > len(name):
                        raise ValueError("a prefix past the last name")
                    name, pos = name[:prefix] + data[pos : pos + (suffixed >> 3)], pos + (suffixed >> 3)
                    if block == ord("i"):  # the last name of a block, and that block's offset
                        if suffixed & 7:
                            raise ValueError("an index record of a value type no git writes")
                        pointed.add(varint(data))
                        continue
                    if name <= last or b"\0" in name:
                        raise ValueError("a name out of order, or one git reads as another")
                    varint(data)  # its update index
                    kind, last = suffixed & 7, name
                    oid = data[pos : pos + hashed].hex() if kind in (1, 2) else "" if kind == 3 else None
                    if kind == 3:  # a symref: its target
                        target = varint(data)  # read before `pos` is, which it moves
                        pos += target
                    elif kind in (1, 2):  # one object id, or a tag's and the one it peels to
                        pos += kind * hashed
                    elif kind:
                        raise ValueError("a value type no git writes")
                    refs[name.decode("utf-8", "surrogateescape")] = oid
                starts = {
                    int.from_bytes(data[stop + 3 * i : stop + 3 * i + 3], "big") for i in range(restarts)
                }
                if pos != stop or not starts <= fresh:
                    raise ValueError("a record past its block, or a restart at none the walk read")
                # The next block: past the padding to the block size, or right after this one where none
                # follows, as git's reader finds it.
                at += size if size and (at + length >= end or not data[at + length]) else length
        # A lookup starts at the index the footer names and lands only on blocks the walk read.
        if index and (index not in walked[ord("i")] or not pointed <= walked[ord("r")] | walked[ord("i")]):
            raise ValueError("a ref index that leads a lookup to a block the walk did not read")
        # The log blocks, from where the footer names them, or right after the header in a table of logs
        # alone: each deflated after its first 4 bytes, the next right after it, as git's reader finds it.
        at = int.from_bytes(tail[header + 24 : header + 32], "big")
        while at < end and data[start := at + (header if at == 0 else 0)] == ord("g"):
            inflated, length = zlib.decompressobj(), int.from_bytes(data[start + 1 : start + 4], "big")
            block = inflated.decompress(data[start + 4 : end])
            # Its length, from `at`, the file's header too, its own 4 bytes inflated.
            if not inflated.eof or start - at + 4 + len(block) != length:
                raise ValueError("a log block git refuses")
            at, restarts = end - len(inflated.unused_data), int.from_bytes(block[-2:], "big")
            stop, pos, key = len(block) - 2 - 3 * restarts, 0, b""
            while pos < stop:
                prefix, suffixed = varint(block), varint(block)
                key, pos = key[:prefix] + block[pos : pos + (suffixed >> 3)], pos + (suffixed >> 3)
                ids = None
                if suffixed & 7 == 1:  # an update: the old and new ids, then who, when and why
                    ids = (block[pos : pos + hashed].hex(), block[pos + hashed : pos + 2 * hashed].hex())
                    pos += 2 * hashed
                    for _ in ("name", "email"):
                        field = varint(block)  # read before `pos` is, which it moves
                        pos += field
                    varint(block)  # the time, then its zone
                    pos += 2
                    field = varint(block)  # the message
                    pos += field
                elif suffixed & 7:
                    raise ValueError("a log value type no git writes")
                logs[key[:-9].decode("utf-8", "surrogateescape"), key[-8:]] = ids
            if pos != stop:
                raise ValueError("a log record past its block")
    except (LookupError, ValueError, zlib.error):
        raise Refusal("a reftable table steward cannot read") from None
    return refs, logs


def _read(path: Path) -> bytes:
    """The file `path` in a lane's git directory, whole, opened through no link and without blocking, so a
    FIFO there never stops the retire; one that is no regular file raises (`Refusal`). A file of gigabytes a
    lane wrote costs as much memory, and at worst fails, which `lanework.work` counts as work."""
    with open(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as file:
        if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
            raise Refusal("a file in its git directory that is no file steward can read")
        return file.read()
