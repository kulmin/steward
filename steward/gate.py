"""`steward gate record|show`: a gate's verdict kept as a `gate.recorded` event when GitHub refused the gate's
review twice, or the head already holds one (the steward-gate skill), and the verdicts kept; the `gates`
table they project into. Every gate verdict on a PR, from its reviews on GitHub and those recorded, as `pr
ready`, `steward now` and the breaker before a gate's start read them."""

from __future__ import annotations

import argparse
import datetime
import json
import os
import sqlite3
import sys
import zoneinfo
from contextlib import closing
from pathlib import Path

from steward import (
    blobs,
    cache,
    cacheingest,
    cli,
    clock,
    config,
    environment,
    events,
    github,
    laneaction,
    lanerecord,
    lanes,
    log,
    now,
    scrub,
)
from steward.project import resolve, working_dir
from steward.refusals import Marked, Refusal, Written, parts

VERDICTS = ("clean", "changes-requested")  # what `gate record` records: a review's CLEAN or CHANGES REQUESTED
# Gated heads in a row with changes requested, after which no gate starts until an audit of the whole PR
BREAKER = 3


def configure(parser: argparse.ArgumentParser) -> None:
    actions = parser.add_subparsers(title="actions", dest="action", metavar="<action>", required=True)
    record = actions.add_parser(
        "record",
        parents=[cli.global_options()],
        help="record a gate's verdict on a PR's head, when GitHub refused the gate's review twice or the "
        "head already holds a recorded verdict",
        description="Record the verdict of the gate lane on that PR, or of root, on the PR's current head as "
        "a gate.recorded event, its body as a blob: `pr ready` reads it beside the gate's reviews on GitHub. "
        "Reads the head from GitHub, never writes to it.",
    )
    record.add_argument("number", type=int, metavar="<N>", help="the PR's number")
    record.add_argument("--head", required=True, metavar="<sha>", help="the PR's current head, gated")
    record.add_argument("--verdict", required=True, choices=VERDICTS)
    record.add_argument(
        "--body-file", required=True, metavar="<file>", help="the verdict review's body; - reads stdin"
    )
    show = actions.add_parser(
        "show",
        parents=[cli.global_options()],
        help="list a PR's recorded gate verdicts per head, newest first",
        description="List the verdicts `gate record` recorded on the PR, per head, newest first, each with "
        "the lane that recorded it (or root), its time and the verdict.",
    )
    show.add_argument("number", type=int, metavar="<N>", help="the PR's number")
    show.add_argument("--body", action="store_true", help="print each verdict's body too")
    for action in (record, show):
        action.add_argument("--repo", help="the repo, as named in project.toml (default: the only one)")


def run(args: argparse.Namespace) -> int:
    try:
        root = resolve(args.project, os.environ, working_dir()).root
        project = config.load(root)
        repo = laneaction.repo(project, args.repo)
        if args.action == "record":
            lines = [_record(root, repo, args)]
        else:
            lines = _show(root, repo, args.number, args.body, zoneinfo.ZoneInfo(project.timezone))
    except (*log.ERRORS, ValueError) as error:  # a refusal may quote what gh said
        print(log.inert(f"steward gate {args.action}: {log.recordable(*parts(error))}"), file=sys.stderr)
        return 2 if isinstance(error, laneaction.UsageError) else 1
    for line in lines:
        print(log.inert(line))
    return 0


def _record(root: Path, repo: config.Repo, args: argparse.Namespace) -> str:
    """Record the verdict `args` names as a gate.recorded event and return its id. Refused for a caller that
    is neither root nor the gate lane on the PR that checked out `--head`, as this host's launch record names
    it, and for a head that is not the PR's head on GitHub now."""
    number = args.number
    role, lane, why = environment.role(os.environ, working_dir(), root, lanerecord.records(root))
    launch = (lane and lanerecord.record(root, lane)) or {}
    gate = ("gate", number, repo.name, args.head)
    if role != "coordinator" and tuple(map(launch.get, ("kind", "pr", "repo", "checked_out"))) != gate:
        raise Refusal(
            f"refused: only the gate lane on PR #{number} of {repo.name} at --head, or root, records its "
            f"verdict, and the caller is {lane or role} (",
            *why,
            ")",
        )
    body = cli.read(args.body_file, "--body-file")
    scrub.check(body.decode())
    head = json.loads(github.gh("pr", "view", str(number), "-R", repo.slug, "--json", "headRefOid"))[
        "headRefOid"
    ]
    if head != args.head:
        refused = Marked((f"refused: --head is not PR #{number}'s head on GitHub, so nothing is recorded",))
        raise Refusal(*refused.marked("--head", Written(args.head)).marked("The PR's head", Written(head)))
    data = {"repo": repo.name, "pr": number, "head": head, "verdict": args.verdict, "lane": lane}
    event = events.append(
        root,
        "gate.recorded",
        actor=lanes.actor(lane),
        subject=f"pr:{number}",
        data={**data, "body": blobs.ref(body)},
        environ=os.environ,
        inline=tuple(data),
        contents=(body,),
    )
    return event["id"]


def _show(root: Path, repo: config.Repo, number: int, body: bool, zone: zoneinfo.ZoneInfo) -> list[str]:
    """The verdicts recorded on PR `number` of `repo`, grouped by head, newest first in the log's order, with
    their bodies when `body` asks."""
    heads: dict[str | None, list[sqlite3.Row]] = {}
    with closing(cache.refresh(root)) as connection:
        recorded = _recorded(connection, repo, number)
    for row in reversed(recorded):
        heads.setdefault(row["head"], []).append(row)
    lines = []
    for head, verdicts in heads.items():
        lines.append(f"{head}:")
        for row in verdicts:
            lines.append(f"  {log.local(row['created_at'], zone)}  {row['lane'] or 'root'}  {row['verdict']}")
            if body:
                text = now.text(root, row["body_blob"])
                lines += [f"    {line}" if line else "" for line in text.splitlines()]
    return lines


def _recorded(connection: sqlite3.Connection, repo: config.Repo, number: int) -> list[sqlite3.Row]:
    """The verdicts recorded on PR `number` of `repo` in the log's order, (hlc, host, id) as DESIGN §3 orders
    events, which clock skew between hosts cannot change, as it can wall times."""
    return connection.execute(
        "SELECT gates.* FROM gates JOIN events USING (id) WHERE repo_id = ? AND pr = ?"
        " ORDER BY hlc, host, id",
        (repo.name, number),
    ).fetchall()


def verdicts_of(
    connection: sqlite3.Connection, repo: config.Repo, number: int, reviews: list[tuple[str, str, object]]
) -> list[tuple[str, str, bool, str, object]]:
    """Every gate verdict on PR `number` of `repo`, from each source, as (source, head, whether it is CLEAN,
    what it reads, when it came): the gate verdict reviews `reviews` (`verdict_reviews`) in GitHub's order,
    then the verdicts `gate record` recorded in the log's order, which clock skew cannot change. The one place
    a verdict source is read: `pr ready`, `steward now` and the breaker all read verdicts here."""
    return [
        *(
            ("a GitHub review", head, line == f"Gate verdict for {head}: CLEAN", line, at)
            for head, line, at in reviews
        ),
        *(
            (
                "`steward gate record`",
                row["head"],
                row["verdict"] == "clean",
                row["verdict"],
                row["created_at"],
            )
            for row in _recorded(connection, repo, number)
        ),
    ]


def latest_on(verdicts: list[tuple[str, str, bool, str, object]], head: str) -> list[tuple[str, bool, str]]:
    """The latest of `verdicts` (`verdicts_of`) on `head` from each source that has one, as (source, whether
    it is CLEAN, what it reads); no clock is compared across sources."""
    latest = {source: (source, clean, said) for source, on, clean, said, _ in verdicts if on == head}
    return list(latest.values())


def login() -> str:
    """The GitHub account every lane, and so every gate, runs as."""
    return github.gh("api", "user", "--jq", ".login").strip()


def reviews_of(slug: str, number: int) -> list[tuple]:
    """The reviews of PR `number` of `slug`, each as (state, commit, author, body, when GitHub took it)."""
    return [
        (
            review["state"],
            review["commit_id"],
            (review["user"] or {}).get("login"),
            review["body"],
            review.get("submitted_at"),  # GitHub leaves it out of a PENDING review
        )
        for review in github.items(
            github.gh("api", "--paginate", f"repos/{slug}/pulls/{number}/reviews?per_page=100")
        )
    ]


def verdict_reviews(reviews, login: str) -> list[tuple[str, str, object]]:
    """The gate verdicts among `reviews` (`reviews_of`), each as (commit, first line, when GitHub took it), in
    their order: those submitted by `login`, the account every lane, and so every gate, runs as. GitHub lists
    the account's own PENDING reviews too, which no one else sees."""
    return [
        (commit, line, at)
        for state, commit, author, body, at in reviews
        if state != "PENDING" and author == login
        if (line := body.split("\n", 1)[0]).startswith("Gate verdict for ")
    ]


def breaker(root: Path, repo: config.Repo, number: int) -> None:
    """Refuse a gate on PR `number` of `repo` once the last `BREAKER` heads gated since its latest audit (an
    investigate lane on the PR that reported done, counted from when it started) each hold a verdict that is
    not CLEAN, as `pr ready` reads one on a head (`latest_on`). Heads go in the order of their latest
    verdict's time, GitHub's for a review and the recording host's for a recorded one: rounds lie far further
    apart than those clocks ever do. A time a synced line left unreadable places nothing (#452)."""
    reviews = verdict_reviews(reviews_of(repo.slug, number), login())
    with closing(cache.refresh(root)) as connection:
        verdicts = verdicts_of(connection, repo, number, reviews)
        audits = connection.execute(
            "SELECT started_at FROM lanes"
            " WHERE kind = 'investigate' AND repo_id = ? AND pr = ? AND outcome = 'succeeded'",
            (repo.name, number),
        ).fetchall()
    audit = max(filter(None, (clock.aware(started_at) for [started_at] in audits)), default=None)
    gated: dict[str, datetime.datetime] = {}
    for _, head, _, _, at in verdicts:
        if when := clock.aware(at):
            gated[head] = max(when, gated.get(head, when))
    since = sorted((when, head) for head, when in gated.items() if audit is None or when > audit)
    latest = [latest_on(verdicts, head) for _, head in since]
    if len(latest) >= BREAKER and not any(all(clean for _, clean, _ in each) for each in latest[-BREAKER:]):
        raise Refusal(
            f"refused: the last {BREAKER} gated heads of PR #{number} each got CHANGES REQUESTED, and no "
            "audit of the whole PR started since has reported done. Start that audit first (`steward lane "
            f"start --kind investigate --pr {number} --spec <brief>`), fix what it lists in one round, then "
            "gate that head"
        )


# The `gates` table, projected from the events (DESIGN §3).
def _project(connection: sqlite3.Connection, event: dict) -> None:
    data = event.get("data") if isinstance(event.get("data"), dict) else {}
    connection.execute(
        "INSERT OR REPLACE INTO gates(id, repo_id, pr, head, lane, verdict, body_blob, created_at)"
        " VALUES (?,?,?,?,?,?,?,?)",
        (
            event["id"],
            lanes.as_text(data.get("repo")),
            lanes.as_int(data.get("pr")),
            *(lanes.as_text(data.get(key)) for key in ("head", "lane", "verdict", "body")),
            lanes.as_text(event.get("ts")),
        ),
    )


cacheingest.PROJECTIONS["gate.recorded"] = _project
