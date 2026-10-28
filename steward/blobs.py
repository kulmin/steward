"""The blob store (DESIGN §3): immutable content at `state/blobs/<sha256[:2]>/<sha256>`, named by its hash."""

from __future__ import annotations

import argparse
import contextlib
import errno
import hashlib
import os
import re
import secrets
import stat
import sys
from pathlib import Path

from steward import scrub
from steward.project import ProjectError, resolve
from steward.scrub import SecretError

SHA256 = re.compile(r"[0-9a-f]{64}")
PREFIX = "blob:"
# bytes: the most a blob may hold, for `put` to store it and `get` to read it. Far above any blob steward
# writes, for the reason of `events.MAX_FILE`: the largest is a launch's argv as JSON, which execve caps at
# 6 MiB grown at most sixfold.
MAX_BLOB = 64 * 2**20


class BlobError(Exception):
    """A blob reference is malformed or names no stored blob."""


class Missing(BlobError):
    """No blob is stored under the hash: one syncs apart from the event that names it (DESIGN §2)."""


def path(root: Path, sha: str) -> Path:
    return root / "state" / "blobs" / sha[:2] / sha


def put(root: Path, content: bytes) -> str:
    """Store `content` and return its `blob:<sha256>` reference. Equal content always lands in one file.

    The file is written to a temporary name and renamed into place, so a reader (or Syncthing) never sees a
    partial blob; content another host already stored is left as it is, since its bytes are the same. The
    blob tree is synced, so foreign input: a store or fan-out directory that is a link or not a directory is
    refused (`_directory`), and so is a directory under the hash; a file under the hash that is a symlink or
    holds other bytes is replaced. The staging file is made, written and renamed relative to the fan-out
    directory steward opened, so a lane that swaps either directory for a link afterwards redirects nothing
    (#220). Content over MAX_BLOB is refused before anything is written.
    """
    if len(content) > MAX_BLOB:
        raise BlobError(f"{len(content)} bytes is over the {MAX_BLOB} a blob may hold, so it is refused")
    scrub.check(content)
    sha = hashlib.sha256(content).hexdigest()
    store = root / "state" / "blobs"
    store.parent.mkdir(parents=True, exist_ok=True)
    descriptors = []
    try:
        descriptors.append(_directory(store, make=True))
        descriptors.append(_directory(store / sha[:2], descriptors[-1], make=True))
        fan_out = descriptors[-1]
        try:
            if _read(fan_out, store, sha) == content:
                return PREFIX + sha
        except (BlobError, OSError):  # missing, refused or unreadable: write the right bytes over it
            pass
        # A new name (O_EXCL) no lane can predict, so no FIFO or link a lane plants there takes the write.
        staging = f".{sha[:12]}.{secrets.token_hex(8)}.tmp"
        try:
            descriptor = os.open(
                staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fan_out
            )
        except FileNotFoundError:  # the opened fan-out directory was removed, so nothing can land in it
            raise _removed(store / sha[:2]) from None
        try:
            try:
                with os.fdopen(descriptor, "wb") as file:
                    file.write(content)
                    file.flush()
                    os.fsync(file.fileno())
                    os.fchmod(file.fileno(), 0o644)
                os.replace(staging, sha, src_dir_fd=fan_out, dst_dir_fd=fan_out)
            except BaseException:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(staging, dir_fd=fan_out)
                raise
        except IsADirectoryError:  # the rename, onto a directory under the hash
            from steward.events import planted  # which imports this module

            raise planted(store / sha[:2] / sha) from None
        except FileNotFoundError:  # the rename, of a staging file a lane removed
            raise BlobError(
                f"{store / sha[:2] / staging} was removed before it was renamed to {sha}, so the blob is not"
                " stored: run the command again"
            ) from None
    finally:
        for descriptor in descriptors:
            os.close(descriptor)
    return PREFIX + sha


def get(root: Path, ref: str) -> bytes:
    """The content of a stored blob, by `blob:<sha256>` or the bare hash.

    The blob tree is synced, so foreign input: a store or fan-out directory that is a link or not a directory
    is refused (`_directory`), and so is a blob that is a link or anything but a regular file, so a read never
    leaves the store. A Codex lane may write the store, so content that is not its hash's is refused too, and
    so is content over MAX_BLOB, before more of it is read.
    """
    sha = ref.removeprefix(PREFIX)
    if not SHA256.fullmatch(sha):
        raise BlobError(f"not a blob reference: {ref!r} (expected blob:<sha256> or a sha256)")
    store = root / "state" / "blobs"
    descriptors = []
    try:
        descriptors.append(_directory(store))
        descriptors.append(_directory(store / sha[:2], descriptors[-1]))
        return _read(descriptors[-1], store, sha)
    except FileNotFoundError:
        raise Missing(f"no blob {sha} in {store}") from None
    finally:
        for descriptor in descriptors:
            os.close(descriptor)


def _directory(path: Path, dir_fd: int | None = None, *, make: bool = False) -> int:
    """A descriptor of the directory at `path` (by its name in `dir_fd` when given), made first when `make`
    and it is missing. It is opened never through a link, so what steward then does relative to it stays in
    it whatever a lane swaps at its name later; a link or anything but a directory there refuses (OSError)
    with the remedy of a planted file (`events.planted`). When `make`, a directory removed meanwhile refuses
    as removed (`_removed`): the one it is made in, before the `mkdir`, or itself, before its open."""
    name = path if dir_fd is None else path.name
    if make:
        try:
            os.mkdir(name, dir_fd=dir_fd)
        except FileExistsError:
            pass
        except FileNotFoundError:
            raise _removed(path.parent) from None
    try:
        return os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
    except FileNotFoundError:
        if make:
            raise _removed(path) from None
        raise
    except OSError as error:
        if error.errno in (errno.ELOOP, errno.ENOTDIR):
            from steward.events import planted  # which imports this module

            raise planted(path) from None
        raise


def _read(fan_out: int, store: Path, sha: str) -> bytes:
    """The content of blob `sha` in the opened fan-out directory `fan_out` of `store`, as `get` refuses it."""
    try:
        descriptor = os.open(sha, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fan_out)
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise _refused(store, sha) from None
        raise
    if not stat.S_ISREG(os.fstat(descriptor).st_mode):  # before fdopen, which refuses a directory itself
        os.close(descriptor)
        raise _refused(store, sha)
    with os.fdopen(descriptor, "rb") as file:
        content = file.read(MAX_BLOB + 1)
    if len(content) > MAX_BLOB:
        raise BlobError(f"blob {sha} in {store} holds over {MAX_BLOB} bytes, so it is refused")
    if hashlib.sha256(content).hexdigest() != sha:
        raise BlobError(f"blob {sha} in {store} holds other content than its hash names")
    return content


def _removed(directory: Path) -> BlobError:
    return BlobError(
        f"{directory} was removed while a blob was written to it, so the blob is not stored: run the command"
        " again"
    )


def _refused(store: Path, sha: str) -> BlobError:
    return BlobError(f"blob {sha} in {store} is a symlink or not a regular file, so it is refused")


def configure(parser: argparse.ArgumentParser) -> None:
    from steward.cli import global_options

    actions = parser.add_subparsers(title="actions", dest="action", metavar="<action>", required=True)
    put_parser = actions.add_parser(
        "put",
        parents=[global_options()],
        help="store a file (or stdin) and print its blob:<sha256> reference",
        description="Store a file, or stdin, and print its blob:<sha256> reference. Content holding a "
        "secret-shaped string is refused.",
    )
    put_parser.add_argument("file", nargs="?", default="-", help="the file to store (default: stdin)")
    cat_parser = actions.add_parser(
        "cat",
        parents=[global_options()],
        help="write a stored blob to stdout",
        description="Write a stored blob's bytes to stdout.",
    )
    cat_parser.add_argument("ref", help="blob:<sha256>, or the bare sha256")


def run(args: argparse.Namespace) -> int:
    from steward.dispatch import parts
    from steward.lanecmd import recordable  # which imports this module
    from steward.log import inert

    try:
        root = resolve(args.project, os.environ, Path.cwd()).root
        if args.action == "put":
            content = sys.stdin.buffer.read() if args.file == "-" else Path(args.file).read_bytes()
            print(put(root, content))
        else:
            sys.stdout.buffer.write(get(root, args.ref))
            sys.stdout.buffer.flush()
    except (ProjectError, BlobError, SecretError, OSError) as error:
        print(inert(f"steward blob {args.action}: {recordable(*parts(error))}"), file=sys.stderr)
        return 1
    return 0
