"""`steward cache rebuild`: the cache dropped and made anew from every event log (`cache.refresh`)."""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import time

from steward import cache
from steward.log import inert, recordable
from steward.project import ProjectError, resolve, working_dir
from steward.refusals import parts


def configure(parser: argparse.ArgumentParser) -> None:
    from steward.cli import global_options

    actions = parser.add_subparsers(title="actions", dest="action", metavar="<action>", required=True)
    actions.add_parser(
        "rebuild",
        parents=[global_options()],
        help="rebuild the cache from the event logs",
        description="Drop the cache and rebuild it from every event log. Every command refreshes it "
        "incrementally on its own, so this is only needed to start over.",
    )


def run(args: argparse.Namespace) -> int:
    started = time.perf_counter()
    try:
        root = resolve(args.project, os.environ, working_dir()).root
        connection = cache.refresh(root, rebuild=True)
        count = connection.execute("SELECT count(*) FROM events").fetchone()[0]
        files = connection.execute("SELECT count(*) FROM files").fetchone()[0]
    except (ProjectError, OSError, sqlite3.Error) as error:
        print(inert(f"steward cache {args.action}: {recordable(*parts(error))}"), file=sys.stderr)
        return 1
    elapsed = time.perf_counter() - started
    print(inert(f"rebuilt {cache.path(root)}: {count} events from {files} files in {elapsed:.2f}s"))
    return 0
