"""`steward lane list` and `steward lane show`: the lanes as the logs here hold them."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from steward import cache, lanerecord, lanes, log, plaintmux, shapes
from steward.refusals import Refused


def list_lanes(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    connection = cache.refresh(root)
    try:
        where = "" if args.all else "WHERE status != 'retired'"
        rows = [
            dict(row) for row in connection.execute(f"SELECT * FROM lanes {where} ORDER BY started_at, id")
        ]
    finally:
        connection.close()
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    for row in rows:  # a lane.started may lack any of these (#483)
        where = f"PR #{row['pr']}" if row["pr"] else row["branch"] or "-"
        kind, repo, agent = (row[key] or "-" for key in ("kind", "repo_id", "agent"))
        line = f"{row['id']}  {kind:<11}  {row['status']:<8}  {repo}  {where}  {agent}"
        print(log.shown(line))
    return 0


def show(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    ident = lanerecord.resolve(root, args.lane, owner=False)
    connection = cache.refresh(root)
    try:
        row = connection.execute("SELECT * FROM lanes WHERE id = ?", (ident,)).fetchone()
        history = [
            dict(event) for event in cache.query(connection, subject=lanes.subject(ident), fenced=True)
        ]
    finally:
        connection.close()
    if row is None and not history:
        raise Refused(f"no lane {args.lane} in {root}")
    lane = dict(row) if row else {"id": ident}
    launch = lanerecord.record(root, ident) or {}
    if (launch.get("supervisor") or {}).get("tmux"):  # its server, an earlier steward's lane's too (#228)
        lane["server"] = str(plaintmux.socket(launch, environ))
    # Each fenced event marked (`cache.FENCED`), as `steward log` and the viewer mark it: never applied
    if args.json:
        shown = [{**shapes.parsed(event["line"]), "fenced": bool(event["fenced"])} for event in history]
        print(json.dumps({"lane": lane, "events": shown}, indent=2))
        return 0
    for key, value in lane.items():
        if value is not None:
            print(log.shown(f"{key}: {value}"))
    for event in history:
        kind = f"{event['kind']} (fenced)" if event["fenced"] else event["kind"]
        print(log.shown(f"{event['ts']}  {event['actor']}  {kind}  {event['data']}"))
    return 0
