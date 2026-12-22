"""The issues `steward watch github` announces: each one opened or reopened in a repo project.toml marks
`watch = true` once the watcher first read that repo's issues, once each. Every time compared is GitHub's, a
whole second that sorts as text, so neither a poll's own duration nor this host's clock hides an issue."""

from __future__ import annotations

import contextlib
import json
import sqlite3
from pathlib import Path

from steward import cache, clock, config, events, lanes, log
from steward.refusals import Written

ACTOR = "monitor:github"  # the github watcher's, on every event it writes
EPOCH = "1970-01-01T00:00:00Z"  # before any issue's change


def asked(kept: dict | None) -> str:
    """What a poll asks of a repo's open issues, the one changed longest ago first: on its first read the 100
    changed last, then the next 100 from where the last read ended (`kept`, as `recorded` read it)."""
    page = f"first: 100, after: {json.dumps(kept.get('cursor'))}" if kept else "last: 100"
    return f"""issues(states: OPEN, {page}, orderBy: {{field: UPDATED_AT, direction: ASC}}) {{
  pageInfo {{ hasNextPage endCursor }}
  edges {{ cursor node {{ number title createdAt updatedAt
    timelineItems(itemTypes: [REOPENED_EVENT], last: 1) {{ nodes {{ ... on ReopenedEvent {{ createdAt }} }} }}
  }} }}
}}"""


def recorded(connection: sqlite3.Connection) -> tuple[dict[str, dict], set[tuple[str, int]]]:
    """What the watcher's events hold: by repo, how its reads stand (`github.issues`), and each issue it
    announced. How they stand: the second GitHub last changed an issue in before the first read (`since`), the
    issues opened in that very second (`held`), and where the next read goes on from (`cursor`, None for the
    start). One with no time as its `since`, as a synced line may hold any text, counts as none."""
    kept, announced = {}, set()
    rows = connection.execute(
        "SELECT kind, data FROM events WHERE actor = ?"
        f" AND kind IN ('github.issues', 'github.issue') AND NOT {cache.FENCED} ORDER BY hlc, host, id",
        (ACTOR,),
    )
    for row in rows:  # each field None or of its type (`eventread.SHAPES`)
        data = lanes.event_data(row)
        if row["kind"] == "github.issue":
            announced.add((data.get("repo"), data.get("issue")))
        elif clock.aware(data.get("since")):
            kept[data.get("repo")] = data
    return kept, announced


def announce(
    root: Path,
    environ: dict[str, str],
    repo: config.Repo,
    page: dict | None,
    kept: dict | None,
    announced: set[tuple[str, int]],
) -> None:
    """Announce each issue on `page`, what GitHub answered `asked`, that was opened or reopened since the
    first read of `repo` and not announced yet, its title as recorded (`log.fitted`); then keep where the next
    read goes on from: on the last page, before the issues changed in its newest second, as another may still
    change in that second and sort among them. With no answer, which GitHub also gives for a cursor it does
    not take, that is the start: what is read again is not announced again."""
    edges, read = page and page["edges"], []
    for edge in edges or ():
        # An issue GitHub could not read, a null somewhere, is skipped: waiting for it would hold back all
        # later ones, and its next change brings it back
        with contextlib.suppress(TypeError):
            issue = edge["node"]
            reopened = [each["createdAt"] for each in issue["timelineItems"]["nodes"]]
            read.append((edge["cursor"], issue, max([issue["createdAt"], *reopened])))
    if not (kept or read or edges == []):  # a first read that failed: the next poll makes it
        return
    newest = max((issue["updatedAt"] for _, issue, _ in read), default=EPOCH)
    held = [issue["number"] for _, issue, opened in read if opened == newest]
    now = dict(kept or {"repo": repo.name, "since": newest, "held": held, "cursor": None})
    for _, issue, opened in read:
        number = issue["number"]
        news = opened > now["since"] or (opened == now["since"] and number not in (now.get("held") or ()))
        if news and (repo.name, number) not in announced:
            data = {"repo": repo.name, "issue": number, "text": log.fitted(Written(issue["title"]))}
            subject = f"issue:{repo.name}#{number}"
            events.append(root, "github.issue", actor=ACTOR, subject=subject, data=data, environ=environ)
    if edges is None:
        now["cursor"] = None
    elif page["pageInfo"]["hasNextPage"]:
        now["cursor"] = page["pageInfo"]["endCursor"]
    elif older := [cursor for cursor, issue, _ in read if issue["updatedAt"] < newest]:
        now["cursor"] = older[-1]
    if now != kept:
        subject = f"repo:{repo.name}"
        events.append(root, "github.issues", actor=ACTOR, subject=subject, data=now, environ=environ)
