"""The blob store (DESIGN §3): immutable content at `state/blobs/<sha256[:2]>/<sha256>`, named by its hash."""

from __future__ import annotations

import argparse
import contextlib
import errno
import hashlib
import os
import re
import stat
import sys
from pathlib import Path

from steward import scrub
from steward.project import ProjectError, resolve, working_dir
from steward.refusals import parts, restorable
from steward.scrub import SecretError

SHA256 = re.compile(r"[0-9a-f]{64}")
PREFIX = "blob:"
# bytes: the most a blob may hold, for `put` to store it and `get` to read it. Far above any blob steward
# writes, for the reason of `events.MAX_FILE`: the largest is a launch's argv as JSON, which execve caps at
# 6 MiB grown at most sixfold.
MAX_BLOB = 64 * 2**20
# The remedy of a file under a blob's hash that is not that blob, which came in from outside steward, as the
# store syncs.
FOREIGN = "remove it, and the blob reads as missing until a host that holds it syncs it in"


class BlobError(Exception):
    """A blob reference is malformed or names no stored blob."""


class Missing(BlobError):
    """No blob is stored under the hash: one syncs apart from the event that names it (DESIGN §2)."""


def path(root: Path, sha: str) -> Path:
    return root / "state" / "blobs" / sha[:2] / sha


def ref(content: bytes) -> str:
    """The `blob:<sha256>` reference `put` returns for `content`, without storing it."""
    return PREFIX + hashlib.sha256(content).hexdigest()


def put(root: Path, content: bytes) -> str:
    """Store `content` and return its `blob:<sha256>` reference. Equal content always lands in one file.

    The file is written to a temporary name and renamed into place, so a reader (or Syncthing) never sees a
    partial blob; content another host already stored is left as it is, since its bytes are the same. The
    blob tree is synced, so foreign input: `state/`, the store or a fan-out directory that is a link or not a
    directory is refused (`_directory`), each opened in the one above it from the root (#227), and so is a
    directory under the hash; a file under the hash that is a symlink or holds other bytes is replaced. The
    staging file is made, written and renamed relative to the fan-out directory steward opened, so a lane
    that swaps any of those directories for a link afterwards redirects nothing (#220). Content over MAX_BLOB
    is refused before anything is written. Content holding a secret-shaped string is refused as
    `scrub.check`'s SecretError, and a directory on the way that is a link or not a directory
    (`_directory`), or a directory under the hash, as `events.planted`'s OSError; every other refusal is a
    BlobError. Every caller handles that OSError, as any I/O may raise one; a link's keeps its target
    `Written`.
    """
    if len(content) > MAX_BLOB:
        raise BlobError(f"{len(content)} bytes is over the {MAX_BLOB} a blob may hold, so it is refused")
    scrub.check(content)
    sha = hashlib.sha256(content).hexdigest()
    store = root / "state" / "blobs"
    descriptors = []
    try:
        descriptors.append(os.open(root, os.O_RDONLY | os.O_DIRECTORY))  # the owner's, as it resolves
        descriptors.append(_directory(store.parent, descriptors[-1], make=True))
        descriptors.append(_directory(store, descriptors[-1], make=True))
        descriptors.append(_directory(store / sha[:2], descriptors[-1], make=True))
        fan_out = descriptors[-1]
        try:
            if _read(fan_out, store, sha) == content:
                return PREFIX + sha
        except (BlobError, OSError):  # missing, refused or unreadable: write the right bytes over it
            pass
        # A new name (O_EXCL) no lane can predict, so no FIFO or link a lane plants there takes the write.
        staging = f".{sha[:12]}.{os.urandom(8).hex()}.tmp"
        try:
            descriptor = os.open(
                staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fan_out
            )
        except FileNotFoundError:  # the opened fan-out directory was removed, so nothing can land in it
            raise _removed(store / sha[:2]) from None
        except OSError as error:
            raise _unusable(store / sha[:2] / staging, error) from None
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
        except OSError as error:  # the write or the rename, for want of space, say
            raise _unusable(store / sha[:2] / staging, error) from None
    finally:
        for descriptor in descriptors:
            os.close(descriptor)
    return PREFIX + sha


def get(root: Path, ref: str) -> bytes:
    """The content of a stored blob, by `blob:<sha256>` or the bare hash.

    The blob tree is synced, so foreign input: `state/`, the store or a fan-out directory that is a link or
    not a directory is refused (`_directory`), each opened in the one above it from the root (#227), and so
    is a blob that is a link or anything but a regular file, so a read never leaves the store. A Codex lane
    may write the store, so content that is not its hash's is refused too, and so is content over MAX_BLOB,
    before more of it is read. Every refusal is a BlobError but `_directory`'s of a directory on the way that
    is a link or not a directory, which is `events.planted`'s OSError, as in `put`.
    """
    sha = ref.removeprefix(PREFIX)
    if not SHA256.fullmatch(sha):
        raise BlobError(f"not a blob reference: {ref!r} (expected blob:<sha256> or a sha256)")
    store = root / "state" / "blobs"
    descriptors = []
    try:
        descriptors.append(os.open(root, os.O_RDONLY | os.O_DIRECTORY))  # the owner's, as it resolves
        descriptors.append(_directory(store.parent, descriptors[-1]))
        descriptors.append(_directory(store, descriptors[-1]))
        descriptors.append(_directory(store / sha[:2], descriptors[-1]))
        return _read(descriptors[-1], store, sha)
    except FileNotFoundError:
        raise Missing(f"no blob {sha} in {store}") from None
    finally:
        for descriptor in descriptors:
            os.close(descriptor)


def text_of(root: Path, value: object) -> str:
    """A message's text; long text was moved to a blob when its event was written."""
    text = value if isinstance(value, str) else ""
    if text.startswith(PREFIX) and SHA256.fullmatch(text.removeprefix(PREFIX)):
        return get(root, text).decode(errors="replace")
    return text


def _directory(path: Path, dir_fd: int, *, make: bool = False) -> int:
    """A descriptor of the directory at `path`, by its name in the directory `dir_fd`, made first when `make`
    and it is missing. It is opened never through a link, so what steward then does relative to it stays in
    it whatever a lane swaps at its name later; a link or anything but a directory there refuses (OSError)
    with the remedy of a planted file (`events.planted`). When `make`, a directory removed meanwhile refuses
    as removed (`_removed`): the one it is made in, before the `mkdir`, or itself, before its open. Any other
    OSError refuses as `_unusable`."""
    name = path.name
    if make:
        try:
            os.mkdir(name, dir_fd=dir_fd)
        except FileExistsError:
            pass
        except FileNotFoundError:
            raise _removed(path.parent) from None
        except OSError as error:
            raise _unusable(path, error, directory=True) from None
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
        raise _unusable(path, error, directory=True) from None


def _read(fan_out: int, store: Path, sha: str) -> bytes:
    """The content of blob `sha` in the opened fan-out directory `fan_out` of `store`, as `get` refuses it: a
    missing one as FileNotFoundError, any other refusal as a BlobError."""
    try:
        descriptor = os.open(sha, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fan_out)
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):  # before fdopen, which refuses a directory itself
            os.close(descriptor)
            raise _refused(store, sha)
        with os.fdopen(descriptor, "rb") as file:
            content = file.read(MAX_BLOB + 1)
    except FileNotFoundError:
        raise
    except OSError as error:
        # The type decides first, as in `events.own_file`: a link fails with ELOOP, a socket with ENXIO, a
        # device without a driver with ENODEV, and any of them or a FIFO with EACCES when its mode bars it.
        with contextlib.suppress(OSError):
            if not stat.S_ISREG(os.lstat(sha, dir_fd=fan_out).st_mode):
                raise _refused(store, sha) from None
        raise _unusable(store / sha[:2] / sha, error) from None
    if len(content) > MAX_BLOB:
        raise BlobError(f"blob {sha} in {store} holds over {MAX_BLOB} bytes, so it is refused: {FOREIGN}")
    if hashlib.sha256(content).hexdigest() != sha:
        raise BlobError(f"blob {sha} in {store} holds other content than its hash names: {FOREIGN}")
    return content


def _removed(directory: Path) -> BlobError:
    return BlobError(
        f"{directory} was removed while a blob was written to it, so the blob is not stored: run the command"
        " again"
    )


def _refused(store: Path, sha: str) -> BlobError:
    return BlobError(f"blob {sha} in {store} is a symlink or not a regular file, so it is refused: {FOREIGN}")


def _unusable(path: Path, error: OSError, *, directory: bool = False) -> BlobError:
    """The refusal of `path` in the store, a `directory` or a file, which steward cannot open, make, read or
    write for `error`. Refused where access given back clears it (`refusals.restorable`), its remedy names
    what steward needs: to read and make files in a directory, to read a file, to make it in the directory it
    is in, and to reach that one."""
    remedy = (
        f"give steward's user {'read, write and search' if directory else 'read'} access to it, read, write"
        " and search access to the directory it is in, and search access to every directory above that"
        if restorable(error)
        else "clear that, and run the command again"
    )
    return BlobError(f"steward cannot read or make {path} ({error.strerror}): {remedy}")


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
    from steward.cli import read
    from steward.log import inert, recordable

    try:
        root = resolve(args.project, os.environ, working_dir()).root
        if args.action == "put":
            print(put(root, read(args.file, "blob put")))
        else:
            sys.stdout.buffer.write(get(root, args.ref))
            sys.stdout.buffer.flush()
    except (ProjectError, BlobError, SecretError, OSError) as error:
        print(inert(f"steward blob {args.action}: {recordable(*parts(error))}"), file=sys.stderr)
        return 1
    return 0
