"""The blob store (DESIGN §3): immutable content at `state/blobs/<sha256[:2]>/<sha256>`, named by its hash."""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import sys
import tempfile
from pathlib import Path

from steward import scrub
from steward.project import ProjectError, resolve
from steward.scrub import SecretError

HELP = "store content in the project's blob store, or print a stored blob"
SHA256 = re.compile(r"[0-9a-f]{64}")
PREFIX = "blob:"


class BlobError(Exception):
    """A blob reference is malformed or names no stored blob."""


def path(root: Path, sha: str) -> Path:
    return root / "state" / "blobs" / sha[:2] / sha


def put(root: Path, content: bytes) -> str:
    """Store `content` and return its `blob:<sha256>` reference. Equal content always lands in one file.

    The file is written to a temporary name and renamed into place, so a reader (or Syncthing) never sees a
    partial blob; content another host already stored is left as it is, since its bytes are the same.
    """
    scrub.check(content)
    sha = hashlib.sha256(content).hexdigest()
    target = path(root, sha)
    if not target.exists():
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
    """The content of a stored blob, by `blob:<sha256>` or the bare hash."""
    sha = ref.removeprefix(PREFIX)
    if not SHA256.fullmatch(sha):
        raise BlobError(f"not a blob reference: {ref!r} (expected blob:<sha256> or a sha256)")
    try:
        return path(root, sha).read_bytes()
    except FileNotFoundError:
        raise BlobError(f"no blob {sha} in {root / 'state' / 'blobs'}") from None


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
    try:
        root = resolve(args.project, os.environ, Path.cwd()).root
        if args.action == "put":
            content = sys.stdin.buffer.read() if args.file == "-" else Path(args.file).read_bytes()
            print(put(root, content))
        else:
            sys.stdout.buffer.write(get(root, args.ref))
            sys.stdout.buffer.flush()
    except (ProjectError, BlobError, SecretError, OSError) as error:
        print(f"steward blob {args.action}: {error}", file=sys.stderr)
        return 1
    return 0
