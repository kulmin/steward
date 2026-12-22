"""The issues `steward watch github` announces: each one opened or reopened in a repo project.toml marks
`watch = true` once the watcher first read that repo's issues, once each, read in the watcher's one poll
(`ISSUES`)."""

from __future__ import annotations

import datetime
import sqlite3
from pathlib import Path

from steward import cache, clock, config, events, lanes, log
from steward.refusals import Written

ACTOR = "monitor:github"  # the github watcher's, which writes these events
# The open issues GitHub changed last, which hold every one opened or reopened since the last tick, and when
# each was opened and last reopened (`announce`)
ISSUES = """issues: issues(states: OPEN, first: 100, orderBy: {field: UPDATED_AT, direction: DESC}) { nodes {
  number title createdAt timelineItems(itemTypes: [REOPENED_EVENT], last: 1) { nodes { ... on ReopenedEvent {
    createdAt
  } } }
} }"""


def announced(connection: sqlite3.Connection) -> dict[str, tuple[str, set[int]]]:
    """By repo, as the watcher's events left it: when it first read the repo's issues, and each issue it
    announced since, so none is announced twice."""
    seen: dict[str, tuple[str, set[int]]] = {}
    rows = connection.execute(
        "SELECT kind, data FROM events WHERE actor = ?"
        f" AND kind IN ('github.issues', 'github.issue') AND NOT {cache.FENCED} ORDER BY hlc, host, id",
        (ACTOR,),
    )
    for row in rows:
        data = lanes.event_data(row)
        repo, since = lanes.as_text(data.get("repo")), lanes.as_text(data.get("since"))
        if repo is None:
            continue
        if row["kind"] == "github.issues" and since is not None:
            seen.setdefault(repo, (since, set()))
        elif (number := lanes.as_int(data.get("issue"))) is not None and repo in seen:
            seen[repo][1].add(number)
    return seen


def announce(
    root: Path,
    environ: dict[str, str],
    repo: config.Repo,
    nodes: list[dict],
    seen: tuple[str, set[int]] | None,
    moment: datetime.datetime,
) -> None:
    """Announce each issue of `repo` opened or reopened since the watcher first read its issues and not
    announced yet (`seen`, as `announced` read it), its title as recorded (`log.fitted`); on that first read,
    only note when, as an issue open by then is not news."""
    if seen is None:
        data = {"repo": repo.name, "since": clock.iso(moment)}
        subject = f"repo:{repo.name}"
        events.append(root, "github.issues", actor=ACTOR, subject=subject, data=data, environ=environ)
        return
    since, numbers = datetime.datetime.fromisoformat(seen[0]), seen[1]
    for issue in nodes:
        opened = [issue["createdAt"], *(each["createdAt"] for each in issue["timelineItems"]["nodes"])]
        if issue["number"] not in numbers and max(map(datetime.datetime.fromisoformat, opened)) > since:
            number, text = issue["number"], log.fitted(Written(issue["title"]))
            data = {"repo": repo.name, "issue": number, "text": text}
            subject = f"issue:{repo.name}#{number}"
            events.append(root, "github.issue", actor=ACTOR, subject=subject, data=data, environ=environ)
