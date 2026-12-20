"""`steward lease show|take|release`: who holds the project lease, as origin has it now, and its take and
release for this machine (`leasechange`)."""

from __future__ import annotations

import argparse
import os
import sys
import zoneinfo
from pathlib import Path

from steward import config, events, leasechange, log
from steward.lease import TAKE, arbiter, current, holds, origin, refusal
from steward.project import resolve, working_dir
from steward.refusals import Refused, parts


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
        return leasechange.release(root, source, url, lease, environ, zone)
    return leasechange.take(
        root, source, url, lease, args.reason, steal=args.steal, environ=environ, zone=zone
    )[0]
