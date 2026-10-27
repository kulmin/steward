"""The blob store (DESIGN §3): immutable content at `state/blobs/<sha256[:2]>/<sha256>`, named by its hash."""

from __future__ import annotations

import argparse
import errno
import hashlib
import os
import re
import stat
import sys
import tempfile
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
    blob tree is synced, so foreign input: a symlinked store or fan-out directory is refused, and so is a
    directory under the hash or a non-directory under the fan-out name; a file under the hash that is a
    symlink or holds other bytes is replaced. Content over MAX_BLOB is refused before anything is written.
    """
    if len(content) > MAX_BLOB:
        raise BlobError(f"{len(content)} bytes is over the {MAX_BLOB} a blob may hold, so it is refused")
    scrub.check(content)
    sha = hashlib.sha256(content).hexdigest()
    store, target = root / "state" / "blobs", path(root, sha)
    if store.is_symlink() or target.parent.is_symlink():
        raise _refused(store, sha)
    if (target.parent.exists() and not target.parent.is_dir()) or (
        target.is_dir() and not target.is_symlink()
    ):
        raise _refused(store, sha)
    try:
        stored = get(root, sha) == content
    except (BlobError, OSError):  # missing, refused or unreadable: write the right bytes over it
        stored = False
    if not stored:
        target.parent.mkdir(parents=True, exist_ok=True)
        descriptor, staging = tempfile.mkstemp(dir=target.parent, prefix=f".{sha[:12]}.", suffix=".tmp")
        try:
            with os.fdopen(descriptor, "wb") as file:
                file.write(content)
                file.flush()
                os.fsync(file.fileno())
            os.chmod(staging, 0o644)
            os.replace(staging, target)
        except BaseException:
            Path(staging).unlink(missing_ok=True)
            raise
    return PREFIX + sha


def get(root: Path, ref: str) -> bytes:
    """The content of a stored blob, by `blob:<sha256>` or the bare hash.

    The blob tree is synced, so foreign input: a symlink in it (the store, its fan-out directory or the blob
    itself) is refused rather than followed, and so is anything but a regular file, so a read never leaves
    the store. A Codex lane may write the store, so content that is not its hash's is refused too, and so is
    content over MAX_BLOB, before more of it is read.
    """
    sha = ref.removeprefix(PREFIX)
    if not SHA256.fullmatch(sha):
        raise BlobError(f"not a blob reference: {ref!r} (expected blob:<sha256> or a sha256)")
    store = root / "state" / "blobs"
    refused = _refused(store, sha)
    nofollow = os.O_RDONLY | os.O_NOFOLLOW
    descriptors = []
    try:
        descriptors.append(os.open(store, nofollow | os.O_DIRECTORY))
        descriptors.append(os.open(sha[:2], nofollow | os.O_DIRECTORY, dir_fd=descriptors[-1]))
        descriptors.append(os.open(sha, nofollow | os.O_NONBLOCK, dir_fd=descriptors[-1]))
        if not stat.S_ISREG(os.fstat(descriptors[-1]).st_mode):
            raise refused
        with os.fdopen(descriptors.pop(), "rb") as file:
            content = file.read(MAX_BLOB + 1)
        if len(content) > MAX_BLOB:
            raise BlobError(f"blob {sha} in {store} holds over {MAX_BLOB} bytes, so it is refused")
        if hashlib.sha256(content).hexdigest() != sha:
            raise BlobError(f"blob {sha} in {store} holds other content than its hash names")
        return content
    except FileNotFoundError:
        raise Missing(f"no blob {sha} in {store}") from None
    except OSError as error:
        if error.errno in (errno.ELOOP, errno.ENOTDIR):
            raise refused from None
        raise
    finally:
        for descriptor in descriptors:
            os.close(descriptor)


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
