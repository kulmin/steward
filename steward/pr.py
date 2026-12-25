"""`steward pr ready <N>`: the merge-readiness checks of the steward-merge skill, all on one head, as one
command that writes nothing to GitHub. It prints READY with the head and the base it checked, or one line per
blocker; any text of the PR's it quotes goes behind a fixed marker, `Written`. `steward pr merge <N> --record
<file>`: the same checks, and the coordinator's merge record's, then the squash, pinned to the head and the
base they read. `steward pr wait <N> --head <sha>`: CI on the head as the github watcher saw it
(`githubwatch.wait`)."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.parse
from contextlib import closing
from pathlib import Path

from steward import cache, ci, cli, clock, config, gate, github, githubwatch, laneaction, lease, log, scrub
from steward.expect import duration
from steward.project import resolve, working_dir
from steward.refusals import Marked, Refusal, Written, parts

FILES = 300  # the most files GitHub's compare API lists of a comparison, with no count of the rest
# `pr wait`'s outcomes and their exit codes, none of which another steward command exits with: 1 refuses (and
# is the launcher's under a Python older than 3.11.5, and a traceback's), 2 is a usage error, 3 `lane ask`'s.
WAITED = {"passed": 0, "failed": 4, "moved": 5, "merged": 6, "closed": 7, "timeout": 8}
# The repos `pr merge` reads GitHub's current name of, one request each while the lease is held: a link names
# them, and a text anyone who can edit the PR writes may name thousands
LOOKUPS = 10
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
    actions = parser.add_subparsers(title="actions", dest="action", metavar="<action>", required=True)
    ready = actions.add_parser(
        "ready",
        parents=[cli.global_options()],
        help="check that a PR may merge: READY with its head and base, or each blocker",
        description="Check, on the PR's current head, that it is open, its gate verdict, CI, conflict with "
        "its base, review threads, signatures, draft state, issue link, net lines and attribution. Prints "
        "READY with the head and base SHAs it checked and exits 0, or prints each blocker and exits 1; a "
        "read that fails refuses. Reads GitHub, never writes to it, and reads no git data of the repo's "
        "checkout.",
    )
    wait = actions.add_parser(
        "wait",
        parents=[cli.global_options()],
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
        parents=[cli.global_options()],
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
        "--timeout", type=duration, default="30m", metavar="<d>", help="how long to wait: 90s, 10m (30m)"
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
            outcome, line = githubwatch.wait(root, repo, args.number, args.head, args.timeout)
            print(log.inert(log.recordable(*line)))
            return WAITED[outcome]
        lease.hold(root, dict(os.environ))  # the merge check: re-read from origin each time
        if args.action == "merge":
            lines = merge(root, repo, args.number, cli.read(args.record, "--record").decode())
        else:
            lines = ready(root, repo, args.number)[2]
    except (*log.ERRORS, ValueError) as error:  # a refusal may quote what gh, git or the PR said
        print(log.inert(f"steward pr {args.action}: {log.recordable(*parts(error))}"), file=sys.stderr)
        return 2 if isinstance(error, laneaction.UsageError) else 1
    for line in lines:
        print(log.inert(log.recordable(*line)))
    return 0 if lines[0][0].startswith(("READY", "MERGED")) else 1


def ready(
    root: Path, repo: config.Repo, number: int, record: str | None = None
) -> tuple[dict, str, list[tuple[str, ...]]]:
    """PR `number` of `repo` as GitHub names it now (its head, base and title, and the subject its squash
    takes), its base's SHA, and READY as one line's parts, or each blocker's, as the checklist of the
    steward-merge skill finds it on that head; with `record`, a merge record, its own checks' too
    (`_merge_record`)."""
    slug, pull = repo.slug, f"repos/{repo.slug}/pulls/{number}"
    fields = ",".join(("state", "isDraft", "url", *MERGE_READS))
    pr = json.loads(github.gh("pr", "view", str(number), "-R", slug, "--json", fields))
    pr["subject"] = f"{pr['title']} (#{number})"  # the squash commit's
    head, base, body = pr["headRefOid"], pr["baseRefName"], pr["body"]
    login = gate.login()
    blockers: list[tuple[str, ...]] = []
    if pr["state"] != "OPEN":
        blockers.append(Marked(("the PR is not open",)).marked("Its state", Written(pr["state"])))

    reviews = gate.verdict_reviews(gate.reviews_of(slug, number), login)
    # A recorded verdict is in the cache, which a lane may write, but it grants no more than a review any
    # lane can post on GitHub as the account; CI, below, is read from GitHub alone (#450).
    with closing(cache.refresh(root)) as connection:
        latest = gate.latest_on(gate.verdicts_of(connection, repo, number, reviews), head)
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
    state, said = ci.judge(_checks(slug, head), repo, clock.now(os.environ).timestamp())
    if state != "passed":
        blockers.append(said)

    threads = ("api", "graphql", "--paginate", "-f", f"query={THREADS}", "-f", f"owner={slug.split('/')[0]}")
    pages = github.pages(github.gh(*threads, "-f", f"name={slug.split('/')[1]}", "-F", f"number={number}"))
    pulls = [page["data"]["repository"]["pullRequest"] for page in pages]
    commits = github.items(github.gh("api", "--paginate", f"{pull}/commits?per_page=100"))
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
    names = {repo: github.gh("api", f"repos/{repo}", "--jq", ".full_name").strip() for repo in named}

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
    now = json.loads(github.gh("pr", "view", str(number), "-R", repo.slug, "--json", ",".join(MERGE_READS)))
    changed = [name for field, name in MERGE_READS.items() if now[field] != pr[field]]
    if _base(repo.slug, now["baseRefName"]) != base_sha:
        changed.append("base branch's SHA")
    if changed:
        raise Refusal(
            f"refused: PR #{number}'s {', '.join(changed)} changed since its check, so nothing is merged"
        )
    squash = ("--squash", f"--match-head-commit={head}", f"--subject={pr['subject']}", f"--body={record}")
    github.gh("pr", "merge", str(number), "-R", repo.slug, *squash)
    line = f"MERGED: PR #{number} at {head}, squashed onto its base at {base_sha}"
    return [Marked((line,)).marked("The base", Written(base))]


def _checks(slug: str, head: str) -> list[dict]:
    """CI on `head` as GitHub's REST API reports it, check runs and commit statuses, each as {name, source,
    app, state, started, at}, as `githubwatch._transitions` makes them of the watcher's GraphQL; a check run's
    workflow and event are its check suite's workflow run's. The combined /status reads "pending" when there
    is no status, so the list itself is read: of each context, the latest status, which GitHub lists first."""
    runs = github.pages(
        github.gh("api", "--paginate", f"repos/{slug}/actions/runs?head_sha={head}&per_page=100")
    )
    workflows = {
        run["check_suite_id"]: (run["workflow_id"], run["event"])
        for page in runs
        for run in page["workflow_runs"]
    }
    pages = github.pages(
        github.gh("api", "--paginate", f"repos/{slug}/commits/{head}/check-runs?per_page=100")
    )
    checks = [
        {
            "name": run["name"],
            "source": ci.source(
                (run.get("app") or {}).get("id"), workflows.get((run.get("check_suite") or {}).get("id"))
            ),
            "app": (run.get("app") or {}).get("slug"),
            "state": run["conclusion"] or run["status"],
            "started": run.get("started_at"),
            "at": run.get("completed_at"),
        }
        for page in pages
        for run in page["check_runs"]
    ]
    statuses: dict[str, dict] = {}
    for status in github.items(
        github.gh("api", "--paginate", f"repos/{slug}/commits/{head}/statuses?per_page=100")
    ):
        context, at = status["context"], status.get("created_at")
        statuses.setdefault(
            context,
            {"name": context, "source": None, "app": None, "state": status["state"], "started": at, "at": at},
        )
    return checks + list(statuses.values())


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
        return json.loads(github.gh("api", f"repos/{slug}/compare/{since}...{tip}?per_page=1"))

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
    return json.loads(github.gh("api", f"repos/{slug}/git/ref/heads/{urllib.parse.quote(base)}"))["object"][
        "sha"
    ]
