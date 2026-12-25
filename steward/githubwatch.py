"""`steward watch github`: the project's one GitHub poller, one GraphQL request a tick for the open PRs of
every repo project.toml marks `watch = true`, which writes each PR's transitions as events and fills the
cache's `prs` mirror, and for its issues (`githubissues`); and the readers of both, never GitHub: `steward
pr wait <N> --head <sha>` (`wait`) and `steward now` (`view`)."""

from __future__ import annotations

import datetime
import json
import os
import re
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path

from steward import cache, ci, clock, config, events, github, githubissues, lanes, log, renewal, watch
from steward.gate import latest_on, verdict_reviews, verdicts_of
from steward.refusals import Marked, Refusal, Written, parts

LIMITED = re.compile(r"rate limit", re.IGNORECASE)  # gh's words for GitHub's primary and secondary limits
BACKOFF = 3600.0  # the most seconds the watcher waits after a rate-limited answer
POLL = 1.0  # seconds between `pr wait`'s reads of the cache
GITHUB = ("github.head", "github.ci", "github.review", "github.merged", "github.closed")
# What the watcher reads of each check on a head and of each review on a PR, of each PR in one request for
# every watched repo (`_query`), and of every check or review once there are more than 100 (`_transitions`).
CONTEXT = """__typename
    ... on CheckRun {
      name status conclusion startedAt completedAt
      checkSuite { app { databaseId slug } workflowRun { event workflow { databaseId } } }
    }
    ... on StatusContext { context state createdAt }"""
REVIEW = "id state body submittedAt author { login } commit { oid }"
PULL = f"""id number title state headRefOid mergeCommit {{ oid }}
  commits(last: 1) {{ nodes {{ commit {{ statusCheckRollup {{ id contexts(first: 100) {{
    pageInfo {{ hasNextPage }} nodes {{ {CONTEXT} }}
  }} }} }} }} }}
  reviews(last: 100) {{ pageInfo {{ hasPreviousPage }} nodes {{ {REVIEW} }} }}"""
CONTEXTS = f"""query($id: ID!, $endCursor: String) {{ node(id: $id) {{ ... on StatusCheckRollup {{
  contexts(first: 100, after: $endCursor) {{ pageInfo {{ hasNextPage endCursor }} nodes {{ {CONTEXT} }} }}
}} }} }}"""
REVIEWS = f"""query($id: ID!, $endCursor: String) {{ node(id: $id) {{ ... on PullRequest {{
  reviews(first: 100, after: $endCursor) {{ pageInfo {{ hasNextPage endCursor }} nodes {{ {REVIEW} }} }}
}} }} }}"""
INT = 2**31  # GraphQL's Int is 32 bits: a PR number at or past it cannot be asked for
# The rate-limited answers in a row, and the monotonic time to wait for
_LIMITED = renewal.KEPT.setdefault("limited", {"times": 0, "until": 0.0})
_SAID: set[str] = set()  # the lines the watcher said of a part of a poll it skipped, each said once


def _tick(root: Path, environ: dict[str, str], interval: float, *_) -> None:
    """Poll the open PRs of every watched repo, and those the watcher's events leave open, in one GraphQL
    request; write each transition the events do not hold yet, and the mirror, each row fresh for two
    intervals. A rate-limited answer, to the poll or to a read of a PR's checks or reviews past the first
    100, backs off, twice as long each time in a row up to BACKOFF, said in one line, and the tick reads no
    more, keeping the PRs it read. A part of the answer GitHub gives an error for instead, a PR or a repo, is
    skipped and the error said once, and a PR asked for by number that GitHub does not find is closed; every
    other PR is written as ever. The issues come last, so nothing their read meets costs a PR its events."""
    if time.monotonic() < _LIMITED["until"]:
        return
    repos = [repo for repo in config.load(root).repos if repo.watch]
    if not repos:
        return
    with closing(cache.refresh(root)) as connection:
        history, (kept, announced) = _history(connection), githubissues.recorded(connection)

    def limited(error: Refusal) -> bool:
        """Whether `error` is a rate-limited answer, which it backs off from and says so."""
        if not LIMITED.search(str(error)):
            return False
        wait = min(interval * 2 ** (_LIMITED["times"] + 1), BACKOFF)
        _LIMITED.update(times=_LIMITED["times"] + 1, until=time.monotonic() + wait)
        said = f"steward watch github: GitHub limits the rate, so it waits {wait:g} s: "
        print(log.shown(said + log.recordable(*parts(error))), file=sys.stderr, flush=True)
        return True

    try:
        answer = json.loads(
            github.gh("api", "graphql", "-f", f"query={_query(repos, history, kept)}", partial=True)
        )
    except Refusal as error:
        if limited(error):
            return
        raise
    errors = answer.get("errors") or []
    for error in errors:
        where = ".".join(map(str, error.get("path") or ["the poll"]))
        _say(*Marked((f"skipped {where}",)).marked("GitHub said", Written(str(error.get("message")))))
    named = [tuple(error.get("path") or ()) for error in errors]
    unfound = {path for path, error in zip(named, errors, strict=True) if error.get("type") == "NOT_FOUND"}
    moment, rows, gone, held = clock.now(environ), [], [], False
    stale = clock.iso(moment + datetime.timedelta(seconds=2 * interval))
    for index, repo in enumerate(repos):
        alias, found = f"r{index}", answer["data"][f"r{index}"]
        if found is None:  # GitHub could not answer for the repo: an error said why
            continue
        listed = [
            ((alias, "pulls", "nodes", place), pull) for place, pull in enumerate(found.pop("pulls")["nodes"])
        ]
        pulls = {}
        for path, pull in [*listed, *(((alias, key), pull) for key, pull in found.items())]:
            if not any(error[: len(path)] == path for error in named):
                pulls[pull["number"]] = pull
            elif path in unfound:  # one the events leave open, by number, which GitHub does not have
                gone.append((repo.name, int(path[1].removeprefix("p"))))
                _write(root, environ, repo, gone[-1][1], "github.closed", "as GitHub finds no such PR")
        for number, pull in pulls.items():
            prior = history.get((repo.name, number))
            try:
                row = _transitions(
                    root, environ, repo, pull, prior, answer["data"]["viewer"]["login"], moment
                )
            except Refusal as error:  # the read of its checks or reviews past the first 100 failed
                if held := limited(error):
                    break
                _say(f"skipped {repo.name}#{number}: ", *parts(error))
                continue
            rows.append((*row, stale))
        if held:
            break
    if not held:
        _LIMITED["times"] = 0
    with closing(cache.refresh(root)) as connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.executemany("INSERT OR REPLACE INTO prs VALUES (?,?,?,?,?,?,?,?,?)", rows)
        connection.executemany("DELETE FROM prs WHERE repo_id = ? AND number = ?", gone)
        connection.execute("COMMIT")
    for index, repo in enumerate(repos):
        page = (answer["data"][f"i{index}"] or {}).get("issues")
        githubissues.announce(root, environ, repo, page, kept.get(repo.name), announced)


def _say(*said: str) -> None:
    """One line on stderr of what a tick skipped, said once in the watcher's life, as the next tick may meet
    the same error."""
    line = f"steward watch github: {log.recordable(*said)}"
    if line not in _SAID:
        _SAID.add(line)
        print(log.shown(line), file=sys.stderr, flush=True)


def _query(repos: list[config.Repo], history: dict, kept: dict[str, dict]) -> str:
    """One request for every repo's open PRs, the first 100, and each PR the events leave open, by number:
    the one whose state says merged or closed. A slug is only what `config.SLUG` admits, a number an int. Its
    issues (`githubissues.asked`) are under a name of their own, as an error on them nulls all it holds."""
    queried = []
    for index, repo in enumerate(repos):
        owner, name = repo.slug.split("/")
        known = "".join(
            f" p{number}: pullRequest(number: {number}) {{ ...pull }}"
            for (each, number), prior in history.items()
            if each == repo.name and not prior["ended"]
        )
        pulls = f"pulls: pullRequests(states: OPEN, first: 100) {{ nodes {{ ...pull }} }}{known}"
        of = f'repository(owner: "{owner}", name: "{name}")'
        issues = githubissues.asked(kept.get(repo.name))
        queried.append(f"r{index}: {of} {{ {pulls} }} i{index}: {of} {{ {issues} }}")
    return f"query {{ viewer {{ login }} {' '.join(queried)} }}\nfragment pull on PullRequest {{ {PULL} }}"


def _history(connection: sqlite3.Connection) -> dict[tuple[str, int], dict]:
    """Each PR's state as the watcher's events left it, in the log's order: its head, every head it had, CI
    on its head, the reviews said, and `merged` or `closed` once it ended. The transitions are read from the
    events, never the mirror, which a rebuild empties, so none is written twice."""
    history: dict[tuple[str, int], dict] = {}
    rows = connection.execute(
        "SELECT kind, data FROM events WHERE actor = ?"
        f" AND kind IN ({','.join('?' * len(GITHUB))}) AND NOT {cache.FENCED} ORDER BY hlc, host, id",
        (githubissues.ACTOR, *GITHUB),
    )
    for row in rows:
        data = lanes.event_data(row)
        repo, number = lanes.as_text(data.get("repo")), lanes.as_int(data.get("pr"))
        if repo is None or number is None or not 0 < number < INT:  # a synced line's: never one to query
            continue
        fresh = {"head": None, "heads": set(), "ci": "pending", "reviews": set(), "ended": None}
        prior = history.setdefault((repo, number), fresh)
        if row["kind"] == "github.head":
            prior.update(head=data.get("head"), ci="pending", ended=None)
            prior["heads"].add(data.get("head"))
        elif row["kind"] == "github.ci":
            prior["ci"] = data.get("ci")
        elif row["kind"] == "github.review":
            prior["reviews"].add(data.get("review"))
        else:
            prior["ended"] = row["kind"].removeprefix("github.")
    return history


def _transitions(
    root: Path,
    environ: dict[str, str],
    repo: config.Repo,
    pull: dict,
    prior: dict | None,
    login: str,
    moment: datetime.datetime,
) -> tuple:
    """Write what changed on `pull` since the events' state of it, `prior`: a new head (a PR seen open the
    first time, or again), a review on the head, a CI change on it, its merge or close. Its mirror row."""
    number, head, state = pull["number"], pull["headRefOid"], pull["state"]

    def write(kind: str, text: str, **data) -> None:
        _write(root, environ, repo, number, kind, text, **data)

    commits = pull["commits"]["nodes"]
    rollup = commits and commits[0]["commit"]["statusCheckRollup"]
    nodes = rollup["contexts"]["nodes"] if rollup else []
    if rollup and rollup["contexts"]["pageInfo"]["hasNextPage"]:  # more than 100: every page of them
        paged = ("api", "graphql", "--paginate", "-f", f"query={CONTEXTS}", "-f", f"id={rollup['id']}")
        nodes = [
            node
            for page in github.pages(github.gh(*paged))
            for node in page["data"]["node"]["contexts"]["nodes"]
        ]
    checks = [
        {
            "name": check["name"],
            "source": ci.source(
                ((suite := check["checkSuite"])["app"] or {}).get("databaseId"),
                (run := suite["workflowRun"]) and (run["workflow"]["databaseId"], run["event"]),
            ),
            "app": (suite["app"] or {}).get("slug"),
            "state": (check["conclusion"] or check["status"]).lower(),
            "started": check["startedAt"],
            "at": check["completedAt"],
        }
        if check["__typename"] == "CheckRun"
        else {
            "name": check["context"],
            "source": None,
            "app": None,
            "state": check["state"].lower(),
            "started": check["createdAt"],
            "at": check["createdAt"],
        }
        for check in nodes
    ]
    nodes = pull["reviews"]["nodes"]
    if pull["reviews"]["pageInfo"]["hasPreviousPage"]:  # more than 100: every page, so the latest gate's too
        paged = ("api", "graphql", "--paginate", "-f", f"query={REVIEWS}", "-f", f"id={pull['id']}")
        nodes = [
            node
            for page in github.pages(github.gh(*paged))
            for node in page["data"]["node"]["reviews"]["nodes"]
        ]
    reviews = [
        (
            node["state"],
            (node["commit"] or {}).get("oid"),
            (node["author"] or {}).get("login"),
            node["body"],
            node["submittedAt"],
        )
        for node in nodes
    ]
    if state == "OPEN":
        if prior is None or prior["ended"] or prior["head"] != head:
            write("github.head", head, head=head)
            prior = {"ci": "pending", "reviews": prior["reviews"] if prior else set()}
        for node, (said, commit, author, body, _) in zip(nodes, reviews, strict=True):
            if said != "PENDING" and commit == head and node["id"] not in prior["reviews"]:
                line = Written(body.split("\n", 1)[0])
                text = log.fitted(f"{said} by ", Written(author), f" on {head}: ", line)
                write("github.review", text, head=head, review=node["id"])
        judged, said = ci.judge(checks, repo, moment.timestamp())
        if judged != prior["ci"]:
            write(
                "github.ci",
                log.fitted(f"{judged} on {head}", *said[1:] if judged == "failed" else ()),
                head=head,
                ci=judged,
            )
    elif prior and not prior["ended"]:
        merged = (pull["mergeCommit"] or {}).get("oid")
        write(f"github.{state.lower()}", f"as {merged}" if state == "MERGED" else f"at {head}")
    gate = [None, *(line for commit, line, _ in verdict_reviews(reviews, login) if commit == head)][-1]
    return repo.name, number, pull["title"], state, head, json.dumps(checks), gate, clock.iso(moment)


def _write(root: Path, environ: dict[str, str], repo: config.Repo, number: int, kind: str, text: str, **data):
    """Write the watcher's event of `kind` on PR `number` of `repo`."""
    data = {"repo": repo.name, "pr": number, "text": text, **data}
    actor, subject = githubissues.ACTOR, f"pr:{repo.name}#{number}"
    events.append(root, kind, actor=actor, subject=subject, data=data, environ=environ)


def _mirrored(
    connection: sqlite3.Connection, repo: config.Repo, number: int, head: str, moment: datetime.datetime
) -> tuple[str, tuple[str, ...]] | None:
    """CI on `head` of PR `number` by the prs mirror (`ci.judge`), judged at the time of its snapshot, while
    that is still fresh at `moment` (`stale_at`, two of the watcher's intervals after it); else None."""
    row = connection.execute(
        "SELECT checks, updated_at FROM prs WHERE repo_id = ? AND number = ? AND head = ? AND stale_at > ?",
        (repo.name, number, head, clock.iso(moment)),
    ).fetchone()
    if row is None:
        return None
    return ci.judge(
        json.loads(row["checks"]), repo, datetime.datetime.fromisoformat(row["updated_at"]).timestamp()
    )


def wait(root: Path, repo: config.Repo, number: int, head: str, timeout: int) -> tuple[str, tuple[str, ...]]:
    """How PR `number` of `repo` ended the wait for CI on `head`, and the line that says so, read from the
    github watcher's events and the prs mirror alone, a fresh snapshot of it (`_mirrored`). A head the events
    never named is the watcher's to see yet, not one that moved."""
    if not repo.watch:
        raise Refusal(
            f"refused: project.toml does not mark {repo.name} `watch = true`, so no watcher polls it"
        )
    deadline, at = time.monotonic() + timeout, f"PR #{number} at {head}"
    while True:
        if not watch.running(root, "github"):
            raise Refusal("refused: `steward watch github` does not run on this host, so nothing would tell")
        with closing(cache.refresh(root)) as connection:
            prior = _history(connection).get((repo.name, number))
            mirrored = _mirrored(connection, repo, number, head, clock.now(os.environ))
        if prior and prior["ended"]:
            return prior["ended"], (f"{prior['ended'].upper()}: PR #{number}",)
        if prior and head in prior["heads"] and prior["head"] != head:
            moved = Marked((f"MOVED: {at}: the head moved",)).marked("Its head", Written(str(prior["head"])))
            return "moved", moved
        if prior and mirrored and mirrored[0] != "pending":
            judged, said = mirrored
            return judged, (f"{judged.upper()}: {at}", *((": ", *said) if said else ()))
        if time.monotonic() >= deadline:
            return "timeout", (f"TIMEOUT: {at}: CI has neither passed nor failed in {clock.span(timeout)}",)
        time.sleep(POLL)


def view(root: Path, connection: sqlite3.Connection, moment: datetime.datetime) -> list[str]:
    """`steward now`'s open PRs of the watched repos, from the cache alone: each one's head, CI on it by
    `ci.judge` at the time of its snapshot and the gate's verdict on it (`latest_on`); a snapshot no longer
    fresh at `moment` (`stale_at`) says so, and how old it is. Its title shows no secret
    (`log.recordable`)."""
    watched = {repo.name: repo for repo in config.load(root).repos if repo.watch}
    lines = []
    for row in connection.execute("SELECT * FROM prs WHERE state = 'OPEN' ORDER BY repo_id, number"):
        if (repo := watched.get(row["repo_id"])) is None:
            continue
        taken = datetime.datetime.fromisoformat(row["updated_at"]).timestamp()
        judged, _ = ci.judge(json.loads(row["checks"]), repo, taken)
        mirrored = [(row["head"], row["gate"], None)] if row["gate"] else []
        latest = latest_on(verdicts_of(connection, repo, row["number"], mirrored), row["head"])
        gate = (
            "CLEAN" if latest and all(clean for _, clean, _ in latest) else "not CLEAN" if latest else "none"
        )
        age = clock.span(moment.timestamp() - taken)
        old = f"  stale, read {age} ago" if row["stale_at"] <= clock.iso(moment) else ""
        line = f"{repo.name}#{row['number']}  {row['head']}  CI {judged}  gate {gate}{old}  "
        lines.append(log.recordable(line, Written(row["title"])))  # as the PR's author wrote it
    return lines


watch.WATCHERS["github"] = watch.Watcher(
    "HEAD, REVIEW, CI, MERGED and CLOSED for the PRs of each repo project.toml marks `watch = true`, and "
    "ISSUE for each issue opened or reopened there, polled in one GraphQL request a tick into the cache's "
    "prs mirror, which `steward now` and `pr wait` read",
    {
        "github.head": "HEAD",
        "github.review": "REVIEW",
        "github.ci": "CI",
        "github.merged": "MERGED",
        "github.closed": "CLOSED",
        "github.issue": "ISSUE",
    },
    _tick,
    interval=60.0,
    leased=True,
)
