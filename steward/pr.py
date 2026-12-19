"""`steward pr ready <N>`: the merge-readiness checks of the steward-merge skill, all on one head, as one
command that writes nothing to GitHub. It prints READY with the head and the base it checked, or one line per
blocker; any text of the PR's it quotes goes behind a fixed marker, `Written`. `steward pr merge <N> --record
<file>`: the same checks, and the coordinator's merge record's, then the squash, pinned to the head and the
base they read.

`steward watch github`: the project's one GitHub poller, one GraphQL request a tick for the open PRs of every
repo project.toml marks `watch = true`, which writes each PR's transitions as events and fills the cache's
`prs` mirror; `steward pr wait <N> --head <sha>` and `steward now` read them, never GitHub. CI on a head is
judged by one rule (`ci`), from the mirror there and from gh alone in `pr ready`.

`steward gate record|show`: a gate's verdict kept as a `gate.recorded` event when GitHub refused the gate's
review twice, or the head already holds one (the steward-gate skill), which `pr ready` reads beside the
reviews; and the verdicts kept."""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import urllib.parse
import zoneinfo
from contextlib import closing, suppress
from pathlib import Path

from steward import (
    blobs,
    cache,
    clock,
    config,
    environment,
    events,
    laneaction,
    lanes,
    lease,
    log,
    now,
    plain,
    process,
    renewal,
    scrub,
    watch,
)
from steward.dispatch import Marked, Refusal, Written, parts
from steward.expect import _duration
from steward.project import resolve, working_dir

GH_WAIT = 60  # seconds a gh read may take
PASSED = {"success", "neutral", "skipped"}  # the conclusions of a check run that let a PR merge
FILES = 300  # the most files GitHub's compare API lists of a comparison, with no count of the rest
# The states of a check, a check run's or a commit status's, that has not concluded yet.
WAITING = {"queued", "in_progress", "pending", "waiting", "requested", "expected"}
LIMITED = re.compile(r"rate limit", re.IGNORECASE)  # gh's words for GitHub's primary and secondary limits
BACKOFF = 3600.0  # the most seconds the watcher waits after a rate-limited answer
POLL = 1.0  # seconds between `pr wait`'s reads of the cache
# `pr wait`'s outcomes and their exit codes, none of which another steward command exits with: 1 refuses (and
# is the launcher's under a Python older than 3.11.5, and a traceback's), 2 is a usage error, 3 `lane ask`'s.
WAITED = {"passed": 0, "failed": 4, "moved": 5, "merged": 6, "closed": 7, "timeout": 8}
GITHUB = ("github.head", "github.ci", "github.review", "github.merged", "github.closed")
# What the watcher reads of each check on a head and of each review on a PR, of each PR in one request for
# every watched repo (`_query`), and of every check or review once there are more than 100 (`_transitions`).
CONTEXT = """__typename
    ... on CheckRun {
      name status conclusion startedAt completedAt
      checkSuite { app { databaseId } workflowRun { event workflow { databaseId } } }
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
# The repos `pr merge` reads GitHub's current name of, one request each while the lease is held: a link names
# them, and a text anyone who can edit the PR writes may name thousands
LOOKUPS = 10
VERDICTS = ("clean", "changes-requested")  # what `gate record` records: a review's CLEAN or CHANGES REQUESTED
# Gated heads in a row with changes requested, after which no gate starts until an audit of the whole PR
BREAKER = 3
LINKS = re.compile(r"\b(?:Closes|Refs) #\d+\b")
# An issue or a PR as GitHub links one: #N, GH-N, <owner>/<repo>#N or its URL; the groups are the repo, of
# the URL or before the #, none for the PR's own, and the number.
ISSUE = re.compile(
    r"(?:https?://github\.com/([\w.-]+/[\w.-]+)/(?:issues|pull)/|([\w.-]+/[\w.-]+)?#|GH-)(\d+)\b", re.I
)
# A keyword, a colon or not, and the issues it links (`ISSUE`), a list joined by commas, `&` or `and`: one of
# GitHub's closing keywords, by which it closes an issue the merge commit's message links, and the Refs link,
# which marks one partly done. Read loosely, case and spacing aside, and a list after a closing keyword too,
# so a variant GitHub may take is caught. Each run of spacing splits only one way, so the scan stays linear.
CLOSING, REFS = (
    re.compile(rf"\b{keyword}\s*(?::\s*)?{ISSUE.pattern}(?:(?:[\s,&]|\band\b)*{ISSUE.pattern})*", re.I)
    for keyword in (r"(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)", "refs")
)
# What GitHub reads of a PR when it squashes it, beside its base branch's SHA, by `pr view` field and name:
# `merge` refuses when any differs from what `ready` checked. `closingIssuesReferences` is the issues GitHub
# closes as the PR merges, beside those the squash commit's message closes: those its body links by a closing
# keyword, and those linked to it by hand (the Development sidebar, or a branch made from an issue).
MERGE_READS = {
    "baseRefName": "base branch",
    "headRefOid": "head",
    "title": "title",
    "body": "body",
    "closingIssuesReferences": "linked issues",
}
# A line that states the net lines, in a form the owner's merged bodies use, with a hyphen or a minus sign
# (U+2212): the word net and a signed count, in either order ("Net +36 / -4", "+22 -3 lines, so 19 lines
# net"), or a count added and one removed beside the word lines ("+43 / -1 lines"). A sign follows no word
# character, dot or hyphen and comes directly before its digit, so the hyphen in a date, in step-2 or of a
# bullet is none. The check is a heuristic aid: the coordinator reads every body when writing the merge
# record.
NET = re.compile(
    r"^(?:(?=.*\bnet\b).*(?<![\w.-])[-+\N{MINUS SIGN}]\d"
    r"|(?=.*\blines\b)(?=.*(?<![\w.-])\+\d).*(?<![\w.-])[-\N{MINUS SIGN}]\d)",
    re.IGNORECASE | re.MULTILINE,
)
# A trailer or footer that names an author other than the owner: the owner's rule allows none, anywhere.
ATTRIBUTION = re.compile(
    r"^[^\w\n]*(?:co-authored-by:|generated (?:with|by)\b).*$", re.IGNORECASE | re.MULTILINE
)
THREADS = """query($owner: String!, $name: String!, $number: Int!, $endCursor: String) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      commits { totalCount }
      reviewThreads(first: 100, after: $endCursor) { nodes { isResolved } pageInfo { hasNextPage endCursor } }
    }
  }
}"""


def configure(parser: argparse.ArgumentParser) -> None:
    from steward.cli import global_options

    actions = parser.add_subparsers(title="actions", dest="action", metavar="<action>", required=True)
    ready = actions.add_parser(
        "ready",
        parents=[global_options()],
        help="check that a PR may merge: READY with its head and base, or each blocker",
        description="Check, on the PR's current head, that it is open, its gate verdict, CI, conflict with "
        "its base, review threads, signatures, draft state, issue link, net lines and attribution. Prints "
        "READY with the head and base SHAs it checked and exits 0, or prints each blocker and exits 1; a "
        "read that fails refuses. Reads GitHub, never writes to it, and reads no git data of the repo's "
        "checkout.",
    )
    wait = actions.add_parser(
        "wait",
        parents=[global_options()],
        help="wait for CI on a PR's head, reading only what `steward watch github` wrote",
        description="Wait until CI on the PR's head --head has passed or failed, the head moved, the PR was "
        "merged or closed, or --timeout passed, reading the github watcher's events and the cache's prs "
        "mirror, never GitHub; CI is judged as `pr ready` judges it. Prints one line and exits "
        + ", ".join(f"{code} {outcome}" for outcome, code in WAITED.items())
        + "; refuses (1) when the repo is not watched or `steward watch github` does not run on this host. "
        "A head the watcher has not seen yet is waited for.",
    )
    merge = actions.add_parser(
        "merge",
        parents=[global_options()],
        help="run `pr ready`'s checks and the merge record's, then squash the PR pinned to the head and base "
        "they read",
        description="Run `pr ready`'s checks, and check the merge record: an issue link, net lines, no "
        "attribution line, no issue the merge closes (those GitHub links to the PR, and those a closing "
        "keyword in the record or the title links) that the record, the title or the body only refs, no "
        "control or format character in the record or the title, no secret. When all pass, squash the PR "
        "with --match-head-commit at the head they read, its title and number the subject (never through a "
        "shell) and the record the body, unless its base branch or that branch's SHA, its head, title, body "
        "or linked issues changed since. Prints MERGED and exits 0, or each blocker and exits 1; a refusal "
        "exits 1 too.",
    )
    merge.add_argument(
        "--record", required=True, metavar="<file>", help="the merge record, the commit's body; - reads stdin"
    )
    for action in (ready, wait, merge):
        action.add_argument("number", type=int, metavar="<N>", help="the PR's number")
        action.add_argument("--repo", help="the repo, as named in project.toml (default: the only one)")
    wait.add_argument(
        "--head", required=True, type=_sha, metavar="<sha>", help="the head whose CI to wait for, all 40 hex"
    )
    wait.add_argument(
        "--timeout", type=_duration, default="30m", metavar="<d>", help="how long to wait: 90s, 10m (30m)"
    )


def _sha(text: str) -> str:
    """A commit's full SHA, the only form the watcher's events and mirror name a head by."""
    if not re.fullmatch(r"[0-9a-f]{40}", text):
        raise argparse.ArgumentTypeError(f"not a commit's full SHA of 40 hex digits: {text}")
    return text


def run(args: argparse.Namespace) -> int:
    try:
        root = resolve(args.project, os.environ, working_dir()).root
        repo = laneaction.repo(config.load(root), args.repo)
        if args.action == "wait":
            outcome, line = _wait(root, repo, args.number, args.head, args.timeout)
            print(log.inert(log.recordable(*line)))
            return WAITED[outcome]
        lease.hold(root, dict(os.environ))  # the merge check: re-read from origin each time
        if args.action == "merge":
            lines = merge(root, repo, args.number, _read(args.record).decode())
        else:
            lines = ready(root, repo, args.number)[2]
    except (*log.ERRORS, ValueError) as error:  # a refusal may quote what gh, git or the PR said
        print(log.inert(f"steward pr {args.action}: {log.recordable(*parts(error))}"), file=sys.stderr)
        return 2 if isinstance(error, laneaction.UsageError) else 1
    for line in lines:
        print(log.inert(log.recordable(*line)))
    return 0 if lines[0][0].startswith(("READY", "MERGED")) else 1


def _read(name: str) -> bytes:
    """The file `name`'s bytes, or stdin's for -."""
    return sys.stdin.buffer.read() if name == "-" else Path(name).read_bytes()


def configure_gate(parser: argparse.ArgumentParser) -> None:
    from steward.cli import global_options

    actions = parser.add_subparsers(title="actions", dest="action", metavar="<action>", required=True)
    record = actions.add_parser(
        "record",
        parents=[global_options()],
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
        parents=[global_options()],
        help="list a PR's recorded gate verdicts per head, newest first",
        description="List the verdicts `gate record` recorded on the PR, per head, newest first, each with "
        "the lane that recorded it (or root), its time and the verdict.",
    )
    show.add_argument("number", type=int, metavar="<N>", help="the PR's number")
    show.add_argument("--body", action="store_true", help="print each verdict's body too")
    for action in (record, show):
        action.add_argument("--repo", help="the repo, as named in project.toml (default: the only one)")


def run_gate(args: argparse.Namespace) -> int:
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
    role, lane, why = environment.role(os.environ, working_dir(), root, lanes.records(root))
    launch = (lane and lanes.record(root, lane)) or {}
    gate = ("gate", number, repo.name, args.head)
    if role != "coordinator" and tuple(map(launch.get, ("kind", "pr", "repo", "checked_out"))) != gate:
        raise Refusal(
            f"refused: only the gate lane on PR #{number} of {repo.name} at --head, or root, records its "
            f"verdict, and the caller is {lane or role} (",
            *why,
            ")",
        )
    body = _read(args.body_file)
    scrub.check(body.decode())
    head = json.loads(_gh("pr", "view", str(number), "-R", repo.slug, "--json", "headRefOid"))["headRefOid"]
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


def _verdicts(
    connection: sqlite3.Connection, repo: config.Repo, number: int, reviews: list[tuple[str, str, object]]
) -> list[tuple[str, str, bool, str, object]]:
    """Every gate verdict on PR `number` of `repo`, from each source, as (source, head, whether it is CLEAN,
    what it reads, when it came): the gate verdict reviews `reviews` (`_gate_reviews`) in GitHub's order, then
    the verdicts `gate record` recorded in the log's order, which clock skew cannot change. The one place a
    verdict source is read: `pr ready`, `steward now` and the breaker all read verdicts here."""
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


def _latest(verdicts: list[tuple[str, str, bool, str, object]], head: str) -> list[tuple[str, bool, str]]:
    """The latest of `verdicts` (`_verdicts`) on `head` from each source that has one, as (source, whether it
    is CLEAN, what it reads); no clock is compared across sources."""
    latest = {source: (source, clean, said) for source, on, clean, said, _ in verdicts if on == head}
    return list(latest.values())


def _login() -> str:
    """The GitHub account every lane, and so every gate, runs as."""
    return _gh("api", "user", "--jq", ".login").strip()


def _reviews(slug: str, number: int) -> list[tuple]:
    """The reviews of PR `number` of `slug`, each as (state, commit, author, body, when GitHub took it)."""
    return [
        (
            review["state"],
            review["commit_id"],
            (review["user"] or {}).get("login"),
            review["body"],
            review.get("submitted_at"),  # GitHub leaves it out of a PENDING review
        )
        for review in _items(_gh("api", "--paginate", f"repos/{slug}/pulls/{number}/reviews?per_page=100"))
    ]


def _gate_reviews(reviews, login: str) -> list[tuple[str, str, object]]:
    """The gate verdicts among `reviews` (`_reviews`), each as (commit, first line, when GitHub took it), in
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
    not CLEAN, as `pr ready` reads one on a head (`_latest`). Heads go in the order of their latest verdict's
    time, GitHub's for a review and the recording host's for a recorded one: rounds lie far further apart
    than those clocks ever do. A time a synced line left unreadable places nothing (#452)."""
    reviews = _gate_reviews(_reviews(repo.slug, number), _login())
    with closing(cache.refresh(root)) as connection:
        verdicts = _verdicts(connection, repo, number, reviews)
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
    latest = [_latest(verdicts, head) for _, head in since]
    if len(latest) >= BREAKER and not any(all(clean for _, clean, _ in each) for each in latest[-BREAKER:]):
        raise Refusal(
            f"refused: the last {BREAKER} gated heads of PR #{number} each got CHANGES REQUESTED, and no "
            "audit of the whole PR started since has reported done. Start that audit first (`steward lane "
            f"start --kind investigate --pr {number} --spec <brief>`), fix what it lists in one round, then "
            "gate that head"
        )


def ci(checks: list[dict], repo: config.Repo, now: float) -> tuple[str, tuple[str, ...]]:
    """CI on a head by the expected-checks rule (DESIGN §2), from its checks as {name, source, state, started,
    at}, of which only the latest attempt of each check counts, a check being its name and source (`_source`),
    a key at least as fine as `gh pr checks`'s, which takes a workflow by its name and reads no app, so it
    never merges two checks gh keeps apart: an attempt drops only for one of the same check that started
    later or has not started yet. `failed` once a check completed otherwise than PASSED; `passed` once every
    check `repo` names completed in PASSED, or, when it names none, once every check seen did and none
    appeared or completed (`at`, GitHub's time) within the last `checks_settle` seconds before `now`; else
    `pending`.
    With what keeps it from passing, as `pr ready` says it."""
    # GitHub's times, in the one form that sorts as the time does; "~" sorts after every one of them.
    started = [((check["name"], check["source"]), check["started"] or "~") for check in checks]
    newest: dict[tuple, str] = {}
    for key, at in started:
        newest[key] = max(newest.get(key, ""), at)
    latest = [check for check, (key, at) in zip(checks, started, strict=True) if at == newest[key]]
    failed = [(check["name"], check["state"]) for check in latest if check["state"] not in PASSED | WAITING]
    if repo.checks:
        named = [(check["name"], check["state"]) for check in latest if check["name"] in repo.checks]
        unseen = [(name, "not seen") for name in repo.checks if name not in {each for each, _ in named}]
        waiting = [(name, state) for name, state in named if state in WAITING] + unseen
    else:
        waiting = [(check["name"], check["state"]) for check in latest if check["state"] in WAITING]
    if blocking := failed + waiting:
        listed = ", ".join(f"{name} ({state})" for name, state in blocking)
        said = Marked(("CI has not passed on the head",)).marked("The checks", Written(listed))
        return ("failed" if failed else "pending"), said
    if not latest:
        return "pending", ("no CI check has run on the head",)
    times = [datetime.datetime.fromisoformat(check["at"]).timestamp() for check in latest if check["at"]]
    if not repo.checks and times and now - max(times) < repo.checks_settle:
        settling = f"a check appeared or completed on the head within its last {repo.checks_settle} s"
        return "pending", (f"CI may still start a check: {settling} (checks_settle)",)
    return "passed", ()


def ready(
    root: Path, repo: config.Repo, number: int, record: str | None = None
) -> tuple[dict, str, list[tuple[str, ...]]]:
    """PR `number` of `repo` as GitHub names it now (its head, base and title, and the subject its squash
    takes), its base's SHA, and READY as one line's parts, or each blocker's, as the checklist of the
    steward-merge skill finds it on that head; with `record`, a merge record, its own checks' too
    (`_merge_record`)."""
    slug, pull = repo.slug, f"repos/{repo.slug}/pulls/{number}"
    fields = ",".join(("state", "isDraft", "url", *MERGE_READS))
    pr = json.loads(_gh("pr", "view", str(number), "-R", slug, "--json", fields))
    pr["subject"] = f"{pr['title']} (#{number})"  # the squash commit's
    head, base, body = pr["headRefOid"], pr["baseRefName"], pr["body"]
    login = _login()
    blockers: list[tuple[str, ...]] = []
    if pr["state"] != "OPEN":
        blockers.append(Marked(("the PR is not open",)).marked("Its state", Written(pr["state"])))

    reviews = _gate_reviews(_reviews(slug, number), login)
    # A recorded verdict is in the cache, which a lane may write, but it grants no more than a review any
    # lane can post on GitHub as the account; CI, below, is read from GitHub alone (#450).
    with closing(cache.refresh(root)) as connection:
        latest = _latest(_verdicts(connection, repo, number, reviews), head)
    if not latest:
        blockers.append(
            Marked(("no gate verdict is on the head, by the lanes' account on GitHub or recorded",)).marked(
                "The account", Written(login)
            )
        )
    for source, clean, said in latest:
        if not clean:
            verdict = Marked((f"the last gate verdict on the head, by {source}, is not CLEAN",))
            blockers.append(verdict.marked("It reads", Written(said)))

    # From GitHub, never the watcher's mirror: that is in the cache, which a lane may write (#450).
    state, said = ci(_checks(slug, head), repo, clock.now(os.environ).timestamp())
    if state != "passed":
        blockers.append(said)

    threads = ("api", "graphql", "--paginate", "-f", f"query={THREADS}", "-f", f"owner={slug.split('/')[0]}")
    pages = _pages(_gh(*threads, "-f", f"name={slug.split('/')[1]}", "-F", f"number={number}"))
    pulls = [page["data"]["repository"]["pullRequest"] for page in pages]
    commits = _items(_gh("api", "--paginate", f"{pull}/commits?per_page=100"))
    if len(commits) != (total := pulls[0]["commits"]["totalCount"]):  # the list stops at 250
        blockers.append((f"GitHub lists {len(commits)} of the PR's {total} commits: the rest go unchecked",))
    if unverified := [c["sha"] for c in commits if not c["commit"]["verification"]["verified"]]:
        blockers.append(
            Marked(("a commit is not verified",)).marked("The commits", Written(", ".join(unverified)))
        )
    if unresolved := sum(not node["isResolved"] for each in pulls for node in each["reviewThreads"]["nodes"]):
        blockers.append((f"{unresolved} review thread{'s' * (unresolved > 1)} unresolved",))

    if pr["isDraft"]:
        blockers.append(("the PR is a draft",))
    blockers += _stated(body, "the body")
    if record is not None:
        blockers += _merge_record(pr, record)

    base_sha, conflict = _conflict(slug, head, base)
    blockers += conflict
    if blockers:
        return pr, base_sha, [(f"BLOCKED: PR #{number} at {head}: ", *blocker) for blocker in blockers]
    sources = " and ".join(source for source, _, _ in latest)
    line = f"READY: PR #{number} at {head}, gated CLEAN by {sources}, its base at {base_sha}"
    return pr, base_sha, [Marked((line,)).marked("The base", Written(base))]


def _stated(text: str, what: str) -> list[tuple[str, ...]]:
    """The blockers of `text`, `what` names (a PR's body or a merge record): it links no issue, states no net
    lines, or has an attribution line."""
    blockers: list[tuple[str, ...]] = []
    if not LINKS.search(text):
        blockers.append((f"{what} links no issue: it needs a `Closes #N` or `Refs #N` line",))
    if not NET.search(text):
        blockers.append((f"{what} states no net lines added and removed",))
    if line := ATTRIBUTION.search(text):
        blockers.append(Marked((f"{what} has an attribution line",)).marked("The line", Written(line[0])))
    return blockers


def _merge_record(pr: dict, record: str) -> list[tuple[str, ...]]:
    """The blockers of a merge `record`, the squash commit's body, for `ready`'s read `pr`: those of
    `_stated`; an issue the merge would close though the record, the subject or the PR's body only refs it
    (any issue on a Refs line), as partly done, the merge closing each issue GitHub links to the PR and each a
    closing keyword (`CLOSING`) in the subject or the record links; and a control or format character
    (`log.control`) in the record or the subject, which makes the commit read as other than it is, the
    subject being one line. Issues compare by their number and their repo's name as GitHub names it now,
    which follows a rename or a transfer: the PR's own repo by its `url`, and any repo a link names, when an
    issue of that number is both closed and refed, by GitHub's answer for that name, a refusal when it has
    none or past `LOOKUPS` such repos."""
    blockers = _stated(record, "the record")
    subject, own = pr["subject"], "/".join(pr["url"].split("/")[3:5])
    linked = {
        (f"{i['repository']['owner']['login']}/{i['repository']['name']}", i["number"])
        for i in pr["closingIssuesReferences"]
    }
    closing, refs = _linked(CLOSING, (subject, record)), _linked(REFS, (subject, record, pr["body"]))
    both = {number for _, number in linked | closing} & {number for _, number in refs}
    named = {repo for repo, number in closing | refs if repo and number in both}
    if len(named) > LOOKUPS:
        raise Refusal(
            f"refused: the title, the record and the body name {len(named)} repos for an issue number both "
            f"closed and refed, more than the {LOOKUPS} whose current names it reads"
        )
    names = {repo: _gh("api", f"repos/{repo}", "--jq", ".full_name").strip() for repo in named}

    def current(issues: set[tuple[str, int]]) -> set[tuple[str, int]]:
        return {(names[repo] if repo else own, number) for repo, number in issues if number in both}

    if partly := sorted((linked | current(closing)) & current(refs)):
        issues = ", ".join(f"{'' if repo == own else repo}#{number}" for repo, number in partly)
        blockers.append(
            (f"the merge would close {issues}, which the title, the record or the body only refs",)
        )
    if found := next(((column, char) for column, char in enumerate(subject, 1) if log.control(char)), None):
        column, char = found
        blockers.append(
            (f"the title holds a control or format character, at column {column}: U+{ord(char):04X}",)
        )
    if found := next(log.controls(record), None):
        line, column, char = found
        at = f"line {line}, column {column}: U+{ord(char):04X}"
        blockers.append((f"the record holds a control or format character, at {at}",))
    return blockers


def _linked(keyword: re.Pattern, texts: tuple[str, ...]) -> set[tuple[str, int]]:
    """Each issue `keyword` (`CLOSING` or `REFS`) links in any of `texts`: the repo it names, empty for the
    PR's own, and its number as a number (#013 is #13)."""
    return {
        (url or named, int(number))
        for text in texts
        for link in keyword.finditer(text)
        for url, named, number in ISSUE.findall(link[0])
    }


def merge(root: Path, repo: config.Repo, number: int, record: str) -> list[tuple[str, ...]]:
    """Squash PR `number` of `repo`, `record` the commit's body, once `ready` finds it READY with `record`:
    pinned to the head `ready` read (`--match-head-commit`, so GitHub refuses a head that moves later), and
    refused when what GitHub reads of the PR as it merges (`MERGE_READS`), or its base branch's SHA, changed
    from what `ready` read. The subject is `ready`'s, passed as one argument, never through a shell. MERGED
    as one line's parts, or `ready`'s blockers."""
    scrub.check(record)  # the record goes into the base's history, in the open
    pr, base_sha, lines = ready(root, repo, number, record)
    if not lines[0][0].startswith("READY"):
        return lines
    head, base = pr["headRefOid"], pr["baseRefName"]
    now = json.loads(_gh("pr", "view", str(number), "-R", repo.slug, "--json", ",".join(MERGE_READS)))
    changed = [name for field, name in MERGE_READS.items() if now[field] != pr[field]]
    if _base(repo.slug, now["baseRefName"]) != base_sha:
        changed.append("base branch's SHA")
    if changed:
        raise Refusal(
            f"refused: PR #{number}'s {', '.join(changed)} changed since its check, so nothing is merged"
        )
    squash = ("--squash", f"--match-head-commit={head}", f"--subject={pr['subject']}", f"--body={record}")
    _gh("pr", "merge", str(number), "-R", repo.slug, *squash)
    line = f"MERGED: PR #{number} at {head}, squashed onto its base at {base_sha}"
    return [Marked((line,)).marked("The base", Written(base))]


def _checks(slug: str, head: str) -> list[dict]:
    """CI on `head` as GitHub's REST API reports it, check runs and commit statuses, each as {name, source,
    state, started, at}, as `_transitions` makes them of the watcher's GraphQL; a check run's workflow and
    event are its check suite's workflow run's. The combined /status reads "pending" when there is no
    status, so the list itself is read: of each context, the latest status, which GitHub lists first."""
    runs = _pages(_gh("api", "--paginate", f"repos/{slug}/actions/runs?head_sha={head}&per_page=100"))
    workflows = {
        run["check_suite_id"]: (run["workflow_id"], run["event"])
        for page in runs
        for run in page["workflow_runs"]
    }
    pages = _pages(_gh("api", "--paginate", f"repos/{slug}/commits/{head}/check-runs?per_page=100"))
    checks = [
        {
            "name": run["name"],
            "source": _source(
                (run.get("app") or {}).get("id"), workflows.get((run.get("check_suite") or {}).get("id"))
            ),
            "state": run["conclusion"] or run["status"],
            "started": run.get("started_at"),
            "at": run.get("completed_at"),
        }
        for page in pages
        for run in page["check_runs"]
    ]
    statuses: dict[str, dict] = {}
    for status in _items(_gh("api", "--paginate", f"repos/{slug}/commits/{head}/statuses?per_page=100")):
        context, at = status["context"], status.get("created_at")
        statuses.setdefault(
            context, {"name": context, "source": None, "state": status["state"], "started": at, "at": at}
        )
    return checks + list(statuses.values())


def _source(app: int | None, run: tuple[int, str] | None) -> str:
    """Where a check run comes from, half of its identity (`ci`): the GitHub Actions workflow and event of
    its `run`, when it has one, else its app; so a run started again on the head, in a new check suite,
    supersedes the last, and a namesake in another workflow does not."""
    return f"workflow {run[0]} on {run[1]}" if run else f"app {app}"


def _conflict(slug: str, head: str, base: str) -> tuple[str, list[tuple[str, ...]]]:
    """The SHA of the branch `base` on GitHub, and the blocker GitHub's compare API finds there: the base
    and the PR's `head` both changed a path since their merge base, a rename counting as both its paths: a
    clean textual merge proves nothing of the two together. All from GitHub by SHA, never from the shared
    checkout's refs or objects, which a lane may write, forging a ref, a commit's parents or a tree (#450).
    GitHub lists at most FILES files of a comparison, and no count of the rest, so a side that lists FILES
    blocks too."""
    base_sha = _base(slug, base)

    def compared(since: str, tip: str) -> dict:
        # per_page: one commit, of the commits nothing here reads; the files are on that first page
        return json.loads(_gh("api", f"repos/{slug}/compare/{since}...{tip}?per_page=1"))

    pr = compared(base_sha, head)
    merge_base = pr["merge_base_commit"]["sha"]
    if merge_base == base_sha:
        return base_sha, []
    sides = [pr["files"], compared(merge_base, base_sha)["files"]]
    if any(len(files) >= FILES for files in sides):
        return base_sha, [(f"GitHub lists {FILES} files a side changed, the most it lists: update the PR",)]
    pr_paths, base_paths = (
        {path for each in files for path in (each["filename"], each.get("previous_filename")) if path}
        for files in sides
    )
    if shared := sorted(pr_paths & base_paths):
        both = Marked(("the base and the PR both changed paths: update and gate it again",))
        return base_sha, [both.marked("The paths", Written(", ".join(shared)))]
    return base_sha, []


def _base(slug: str, base: str) -> str:
    """The SHA of the branch `base` on GitHub: this exact ref, or a 404."""
    return json.loads(_gh("api", f"repos/{slug}/git/ref/heads/{urllib.parse.quote(base)}"))["object"]["sha"]


def _gh(*args: str, partial: bool = False) -> str:
    """What `gh <args>` printed, a read or `merge`'s one write. It runs in a process group of its own, which
    never outlives the call, and refuses once `GH_WAIT` seconds pass or when gh fails, quoting gh behind a
    marker; with `partial`, a GraphQL answer gh fails for that still holds data, beside errors for some of
    it, is what it printed too."""
    named = " ".join(args[:3])
    try:
        with process.group(
            ["gh", *args], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE
        ) as child:
            try:
                out, err = child.communicate(timeout=GH_WAIT)
            except subprocess.TimeoutExpired:
                raise Refusal(f"gh {named} gave no answer in {GH_WAIT} s") from None
    except OSError as error:
        raise Refusal(f"gh {named} could not run: {error.strerror}") from None
    answered = False
    if child.returncode and partial:
        with suppress(ValueError, AttributeError):  # no JSON object: gh's own failure
            answered = bool(json.loads(out).get("data"))
    if child.returncode and not answered:
        said = (err.strip() or out.strip()).decode(errors="replace")
        raise Refusal(*Marked((f"gh {named} failed",)).marked("Gh said", Written(said)))
    return out.decode(errors="replace")


def _pages(text: str) -> list:
    """Each JSON value `gh api --paginate` printed, one per page, one after another."""
    decoder, pages, text = json.JSONDecoder(), [], text.strip()
    at = 0
    while at < len(text):
        page, at = decoder.raw_decode(text, at)
        pages.append(page)
        at = len(text) - len(text[at:].lstrip())
    return pages


def _items(text: str) -> list:
    """The items of a REST list that `gh api --paginate` printed, every page's."""
    return [item for page in _pages(text) for item in page]


# `steward watch github`, its `prs` mirror, and the readers of both: `pr wait` and `steward now`.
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
    other PR is written as ever."""
    if time.monotonic() < _LIMITED["until"]:
        return
    repos = [repo for repo in config.load(root).repos if repo.watch]
    if not repos:
        return
    with closing(cache.refresh(root)) as connection:
        history = _history(connection)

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
        answer = json.loads(_gh("api", "graphql", "-f", f"query={_query(repos, history)}", partial=True))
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


def _say(*said: str) -> None:
    """One line on stderr of what a tick skipped, said once in the watcher's life, as the next tick may meet
    the same error."""
    line = f"steward watch github: {log.recordable(*said)}"
    if line not in _SAID:
        _SAID.add(line)
        print(log.shown(line), file=sys.stderr, flush=True)


def _query(repos: list[config.Repo], history: dict) -> str:
    """One request for every repo's open PRs, the first 100, and each PR the events leave open, by number:
    the one whose state says merged or closed. A slug is only what `config.SLUG` admits, a number an int."""
    queried = []
    for index, repo in enumerate(repos):
        owner, name = repo.slug.split("/")
        known = "".join(
            f" p{number}: pullRequest(number: {number}) {{ ...pull }}"
            for (each, number), prior in history.items()
            if each == repo.name and not prior["ended"]
        )
        pulls = f"pulls: pullRequests(states: OPEN, first: 100) {{ nodes {{ ...pull }} }}{known}"
        queried.append(f'r{index}: repository(owner: "{owner}", name: "{name}") {{ {pulls} }}')
    return f"query {{ viewer {{ login }} {' '.join(queried)} }}\nfragment pull on PullRequest {{ {PULL} }}"


def _history(connection: sqlite3.Connection) -> dict[tuple[str, int], dict]:
    """Each PR's state as the watcher's events left it, in the log's order: its head, every head it had, CI
    on its head, the reviews said, and `merged` or `closed` once it ended. The transitions are read from the
    events, never the mirror, which a rebuild empties, so none is written twice."""
    history: dict[tuple[str, int], dict] = {}
    rows = connection.execute(
        "SELECT kind, data FROM events WHERE actor = 'monitor:github'"
        f" AND kind IN ({','.join('?' * len(GITHUB))}) AND NOT {cache.FENCED} ORDER BY hlc, host, id",
        GITHUB,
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
        nodes = [node for page in _pages(_gh(*paged)) for node in page["data"]["node"]["contexts"]["nodes"]]
    checks = [
        {
            "name": check["name"],
            "source": _source(
                ((suite := check["checkSuite"])["app"] or {}).get("databaseId"),
                (run := suite["workflowRun"]) and (run["workflow"]["databaseId"], run["event"]),
            ),
            "state": (check["conclusion"] or check["status"]).lower(),
            "started": check["startedAt"],
            "at": check["completedAt"],
        }
        if check["__typename"] == "CheckRun"
        else {
            "name": check["context"],
            "source": None,
            "state": check["state"].lower(),
            "started": check["createdAt"],
            "at": check["createdAt"],
        }
        for check in nodes
    ]
    nodes = pull["reviews"]["nodes"]
    if pull["reviews"]["pageInfo"]["hasPreviousPage"]:  # more than 100: every page, so the latest gate's too
        paged = ("api", "graphql", "--paginate", "-f", f"query={REVIEWS}", "-f", f"id={pull['id']}")
        nodes = [node for page in _pages(_gh(*paged)) for node in page["data"]["node"]["reviews"]["nodes"]]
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
                text = plain.fitted(f"{said} by ", Written(author), f" on {head}: ", line)
                write("github.review", text, head=head, review=node["id"])
        judged, said = ci(checks, repo, moment.timestamp())
        if judged != prior["ci"]:
            write(
                "github.ci",
                plain.fitted(f"{judged} on {head}", *said[1:] if judged == "failed" else ()),
                head=head,
                ci=judged,
            )
    elif prior and not prior["ended"]:
        merged = (pull["mergeCommit"] or {}).get("oid")
        write(f"github.{state.lower()}", f"as {merged}" if state == "MERGED" else f"at {head}")
    gate = [None, *(line for commit, line, _ in _gate_reviews(reviews, login) if commit == head)][-1]
    return repo.name, number, pull["title"], state, head, json.dumps(checks), gate, clock.iso(moment)


def _write(root: Path, environ: dict[str, str], repo: config.Repo, number: int, kind: str, text: str, **data):
    """Write the watcher's event of `kind` on PR `number` of `repo`."""
    data = {"repo": repo.name, "pr": number, "text": text, **data}
    events.append(
        root, kind, actor="monitor:github", subject=f"pr:{repo.name}#{number}", data=data, environ=environ
    )


def _mirrored(
    connection: sqlite3.Connection, repo: config.Repo, number: int, head: str, moment: datetime.datetime
) -> tuple[str, tuple[str, ...]] | None:
    """CI on `head` of PR `number` by the prs mirror (`ci`), judged at the time of its snapshot, while that
    is still fresh at `moment` (`stale_at`, two of the watcher's intervals after it); else None."""
    row = connection.execute(
        "SELECT checks, updated_at FROM prs WHERE repo_id = ? AND number = ? AND head = ? AND stale_at > ?",
        (repo.name, number, head, clock.iso(moment)),
    ).fetchone()
    if row is None:
        return None
    return ci(json.loads(row["checks"]), repo, datetime.datetime.fromisoformat(row["updated_at"]).timestamp())


def _wait(root: Path, repo: config.Repo, number: int, head: str, timeout: int) -> tuple[str, tuple[str, ...]]:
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
    """`steward now`'s open PRs of the watched repos, from the cache alone: each one's head, CI on it by `ci`
    at the time of its snapshot and the gate's verdict on it (`_latest`); a snapshot no longer fresh at
    `moment` (`stale_at`) says so, and how old it is. Its title shows no secret (`log.recordable`)."""
    watched = {repo.name: repo for repo in config.load(root).repos if repo.watch}
    lines = []
    for row in connection.execute("SELECT * FROM prs WHERE state = 'OPEN' ORDER BY repo_id, number"):
        if (repo := watched.get(row["repo_id"])) is None:
            continue
        taken = datetime.datetime.fromisoformat(row["updated_at"]).timestamp()
        judged, _ = ci(json.loads(row["checks"]), repo, taken)
        mirrored = [(row["head"], row["gate"], None)] if row["gate"] else []
        latest = _latest(_verdicts(connection, repo, row["number"], mirrored), row["head"])
        gate = (
            "CLEAN" if latest and all(clean for _, clean, _ in latest) else "not CLEAN" if latest else "none"
        )
        age = clock.span(moment.timestamp() - taken)
        old = f"  stale, read {age} ago" if row["stale_at"] <= clock.iso(moment) else ""
        line = f"{repo.name}#{row['number']}  {row['head']}  CI {judged}  gate {gate}{old}  "
        lines.append(log.recordable(line, Written(row["title"])))  # as the PR's author wrote it
    return lines


watch.WATCHERS["github"] = watch.Watcher(
    "HEAD, REVIEW, CI, MERGED and CLOSED for the PRs of each repo project.toml marks `watch = true`, polled "
    "in one GraphQL request a tick into the cache's prs mirror, which `steward now` and `pr wait` read",
    {
        "github.head": "HEAD",
        "github.review": "REVIEW",
        "github.ci": "CI",
        "github.merged": "MERGED",
        "github.closed": "CLOSED",
    },
    _tick,
    interval=60.0,
    leased=True,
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


cache.PROJECTIONS["gate.recorded"] = _project
