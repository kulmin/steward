"""The issues `steward watch github` announces: each one opened or reopened in a repo project.toml marks
`watch = true` once the watcher first read that repo's issues, once each, read in the watcher's one poll
(`ISSUES`) and, when more than 100 changed since its last read, the pages after (`LATER`). Every time compared
is GitHub's, so neither the poll's own duration nor this host's clock hides an issue."""

from __future__ import annotations

import datetime
import json
import sqlite3
from pathlib import Path

from steward import cache, config, events, github, lanes, log, renewal
from steward.refusals import Written

ACTOR = "monitor:github"  # the github watcher's, which writes these events
# The open issues GitHub changed last, a page of them, each with when it was opened and last reopened
PAGE = """(states: OPEN, first: 100{after}, orderBy: {{field: UPDATED_AT, direction: DESC}}) {{
  pageInfo {{ hasNextPage endCursor }}
  nodes {{ number title createdAt updatedAt timelineItems(itemTypes: [REOPENED_EVENT], last: 1) {{
    nodes {{ ... on ReopenedEvent {{ createdAt }} }}
  }} }}
}}"""
ISSUES = "issues: issues" + PAGE.format(after="")
LATER = f"""query($owner: String!, $name: String!, $endCursor: String!) {{
  repository(owner: $owner, name: $name) {{ issues{PAGE.format(after=", after: $endCursor")} }}
}}"""
# By repo, the time of the issue changed last that the watcher's last read saw, kept as it goes on with new
# code; at its start, the time its first read of the repo began from (`announced`)
_NEWEST = renewal.KEPT.setdefault("issues", {})


def announced(connection: sqlite3.Connection) -> dict[str, tuple[str | None, set[int]]]:
    """By repo, as the watcher's events left it: the time an issue had to be opened or reopened after
    to be news on its first read of the repo's issues, None when none was open, and each issue it held open
    then or announced since, so none is announced twice."""
    seen: dict[str, tuple[str | None, set[int]]] = {}
    rows = connection.execute(
        "SELECT kind, data FROM events WHERE actor = ?"
        f" AND kind IN ('github.issues', 'github.issue') AND NOT {cache.FENCED} ORDER BY hlc, host, id",
        (ACTOR,),
    )
    for row in rows:
        data = lanes.event_data(row)
        if (repo := lanes.as_text(data.get("repo"))) is None:
            continue
        if row["kind"] == "github.issues" and isinstance(data.get("issues"), list):
            held = {number for number in map(lanes.as_int, data["issues"]) if number is not None}
            seen.setdefault(repo, (lanes.as_text(data.get("since")), held))
        elif (number := lanes.as_int(data.get("issue"))) is not None and repo in seen:
            seen[repo][1].add(number)
    return seen


def announce(
    root: Path,
    environ: dict[str, str],
    repo: config.Repo,
    page: dict,
    seen: tuple[str | None, set[int]] | None,
) -> None:
    """Announce each issue of `repo` opened or reopened since the watcher first read its issues and not
    announced yet (`seen`, as `announced` read it), its title as recorded (`log.fitted`), from `page`, the
    poll's, and every page after it while the one before was full and changed since the last read. On that
    first read, `page` alone, only note what was open then and since when: an issue the page lacks was last
    changed before its oldest, and one opened or reopened after the read was not changed before it."""
    nodes = page["nodes"]
    if seen is None:
        since = min((issue["updatedAt"] for issue in nodes), key=_time, default=None)
        data = {"repo": repo.name, "since": since, "issues": [issue["number"] for issue in nodes]}
        subject = f"repo:{repo.name}"
        events.append(root, "github.issues", actor=ACTOR, subject=subject, data=data, environ=environ)
    else:
        since, numbers = seen
        newest, owner, name = _NEWEST.get(repo.name, since), *repo.slug.split("/")
        while page["pageInfo"]["hasNextPage"] and (
            newest is None or _time(nodes[-1]["updatedAt"]) >= _time(newest)
        ):
            cursor = f"endCursor={page['pageInfo']['endCursor']}"
            later = ("api", "graphql", "-f", f"query={LATER}", "-f", f"owner={owner}", "-f", f"name={name}")
            page = json.loads(github.gh(*later, "-f", cursor))["data"]["repository"]["issues"]
            nodes = [*nodes, *page["nodes"]]
        for issue in nodes:
            opened = [issue["createdAt"], *(each["createdAt"] for each in issue["timelineItems"]["nodes"])]
            if issue["number"] not in numbers and (since is None or max(map(_time, opened)) > _time(since)):
                number, text = issue["number"], log.fitted(Written(issue["title"]))
                data = {"repo": repo.name, "issue": number, "text": text}
                subject = f"issue:{repo.name}#{number}"
                events.append(root, "github.issue", actor=ACTOR, subject=subject, data=data, environ=environ)
                numbers.add(number)
    if nodes:
        _NEWEST[repo.name] = max((issue["updatedAt"] for issue in nodes), key=_time)


def _time(text: str) -> datetime.datetime:
    """A time GitHub gave."""
    return datetime.datetime.fromisoformat(text)
