"""`steward pr ready <N>`: the merge-readiness checks of the steward-merge skill, all on one head, as one
command that writes nothing to GitHub. It prints READY with the head and the base it checked, or one line per
blocker; any text of the PR's it quotes goes behind a fixed marker, `Written`.

`steward gate record|show`: a gate's verdict kept as a `gate.recorded` event when GitHub refused the gate's
review twice, or the head already holds one (the steward-gate skill), which `pr ready` reads beside the
reviews; and the verdicts kept."""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys
import zoneinfo
from contextlib import closing
from pathlib import Path

from steward import (
    blobs,
    cache,
    config,
    dispatch,
    environment,
    events,
    lanecmd,
    lanes,
    log,
    now,
    process,
    scrub,
)
from steward.dispatch import Marked, Refusal, Written, parts
from steward.project import resolve

GH_WAIT = 60  # seconds a gh read may take
PASSED = {"success", "neutral", "skipped"}  # the conclusions of a check run that let a PR merge
VERDICTS = ("clean", "changes-requested")  # what `gate record` records: a review's CLEAN or CHANGES REQUESTED
LINKS = re.compile(r"\b(?:Closes|Refs) #\d+\b")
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
        "read that fails refuses. Reads GitHub, never writes to it; fetches the base and the PR's head into "
        "the repo's checkout.",
    )
    ready.add_argument("number", type=int, metavar="<N>", help="the PR's number")
    ready.add_argument("--repo", help="the repo, as named in project.toml (default: the only one)")


def run(args: argparse.Namespace) -> int:
    try:
        root = resolve(args.project, os.environ, Path.cwd()).root
        lines = ready(root, lanecmd._repo(config.load(root), args.repo), args.number)
    except (*lanecmd.ERRORS, ValueError) as error:  # a refusal may quote what gh, git or the PR said
        print(log.inert(f"steward pr ready: {lanecmd.recordable(*parts(error))}"), file=sys.stderr)
        return 2 if isinstance(error, lanecmd.UsageError) else 1
    for line in lines:
        print(log.inert(lanecmd.recordable(*line)))
    return 0 if lines[0][0].startswith("READY") else 1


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
        root = resolve(args.project, os.environ, Path.cwd()).root
        project = config.load(root)
        repo = lanecmd._repo(project, args.repo)
        if args.action == "record":
            lines = [_record(root, repo, args)]
        else:
            lines = _show(root, repo, args.number, args.body, zoneinfo.ZoneInfo(project.timezone))
    except (*lanecmd.ERRORS, ValueError) as error:  # a refusal may quote what gh said
        print(log.inert(f"steward gate {args.action}: {lanecmd.recordable(*parts(error))}"), file=sys.stderr)
        return 2 if isinstance(error, lanecmd.UsageError) else 1
    for line in lines:
        print(log.inert(line))
    return 0


def _record(root: Path, repo: config.Repo, args: argparse.Namespace) -> str:
    """Record the verdict `args` names as a gate.recorded event and return its id. Refused for a caller that
    is neither root nor the gate lane on the PR that checked out `--head`, as this host's launch record names
    it, and for a head that is not the PR's head on GitHub now."""
    number = args.number
    role, lane, why = environment.role(os.environ, Path.cwd(), root, lanes.records(root))
    launch = (lane and lanes.record(root, lane)) or {}
    gate = ("gate", number, repo.name, args.head)
    if role != "coordinator" and tuple(map(launch.get, ("kind", "pr", "repo", "checked_out"))) != gate:
        raise Refusal(
            f"refused: only the gate lane on PR #{number} of {repo.name} at --head, or root, records its "
            f"verdict, and the caller is {lane or role} (",
            *why,
            ")",
        )
    body = sys.stdin.buffer.read() if args.body_file == "-" else Path(args.body_file).read_bytes()
    scrub.check(body.decode())
    head = json.loads(_gh("pr", "view", str(number), "-R", repo.slug, "--json", "headRefOid"))["headRefOid"]
    if head != args.head:
        refused = Marked((f"refused: --head is not PR #{number}'s head on GitHub, so nothing is recorded",))
        raise Refusal(*refused.marked("--head", Written(args.head)).marked("The PR's head", Written(head)))
    data = {"repo": repo.name, "pr": number, "head": head, "verdict": args.verdict, "lane": lane}
    event = events.append(
        root,
        "gate.recorded",
        actor=lanes.actor(lane) if lane else "root",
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
    for row in reversed(_recorded(root, repo, number)):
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


def _recorded(root: Path, repo: config.Repo, number: int) -> list[sqlite3.Row]:
    """The verdicts recorded on PR `number` of `repo` in the log's order, (hlc, host, id) as DESIGN §3 orders
    events, which clock skew between hosts cannot change, as it can wall times."""
    with closing(cache.refresh(root)) as connection:
        return connection.execute(
            "SELECT gates.* FROM gates JOIN events USING (id) WHERE repo_id = ? AND pr = ?"
            " ORDER BY hlc, host, id",
            (repo.name, number),
        ).fetchall()


def ready(root: Path, repo: config.Repo, number: int) -> list[tuple[str, ...]]:
    """READY as one line's parts, or each blocker's, for PR `number` of `repo`, as the checklist of the
    steward-merge skill finds it on the head GitHub names now."""
    slug, pull = repo.slug, f"repos/{repo.slug}/pulls/{number}"
    pr = json.loads(
        _gh("pr", "view", str(number), "-R", slug, "--json", "state,headRefOid,baseRefName,isDraft,body")
    )
    head, base, body = pr["headRefOid"], pr["baseRefName"], pr["body"]
    login = _gh("api", "user", "--jq", ".login").strip()  # the account every lane, and so every gate, runs as
    blockers: list[tuple[str, ...]] = []
    if pr["state"] != "OPEN":
        blockers.append(Marked(("the PR is not open",)).marked("Its state", Written(pr["state"])))

    # The latest gate verdict on the head from each source that has one, as (source, whether it is CLEAN,
    # what it reads); no clock is compared across sources. Of the submitted reviews by that account, the last
    # in GitHub's order, by its first line; the list holds the account's own PENDING reviews too, which no
    # one else sees. Of the verdicts `gate record` recorded, the last in the log's order, which clock skew
    # cannot change.
    reviews = [
        line
        for review in _items(_gh("api", "--paginate", f"{pull}/reviews?per_page=100"))
        if review["state"] != "PENDING"
        if review["commit_id"] == head and (review["user"] or {}).get("login") == login
        if (line := review["body"].split("\n", 1)[0]).startswith("Gate verdict for ")
    ]
    recorded = [row["verdict"] for row in _recorded(root, repo, number) if row["head"] == head]
    latest = []
    if reviews:
        latest.append(("a GitHub review", reviews[-1] == f"Gate verdict for {head}: CLEAN", reviews[-1]))
    if recorded:
        latest.append(("`steward gate record`", recorded[-1] == "clean", recorded[-1]))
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

    # CI reports as check runs and as commit statuses. The combined /status reads "pending" when there is no
    # status, so the list itself is read: of each context, the latest status, which GitHub lists first.
    pages = _pages(_gh("api", "--paginate", f"repos/{slug}/commits/{head}/check-runs?per_page=100"))
    checks = [check for page in pages for check in page["check_runs"]]
    statuses: dict[str, str] = {}
    for status in _items(_gh("api", "--paginate", f"repos/{slug}/commits/{head}/statuses?per_page=100")):
        statuses.setdefault(status["context"], status["state"])
    failing = [
        f"{c['name']} ({c['conclusion'] or c['status']})" for c in checks if c["conclusion"] not in PASSED
    ]
    failing += [f"{context} ({state})" for context, state in statuses.items() if state != "success"]
    if not checks and not statuses:
        blockers.append(("no CI check has run on the head",))
    elif failing:
        blockers.append(
            Marked(("CI has not passed on the head",)).marked("The checks", Written(", ".join(failing)))
        )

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
    if not LINKS.search(body):
        blockers.append(("the body links no issue: it needs a `Closes #N` or `Refs #N` line",))
    if not NET.search(body):
        blockers.append(("the body states no net lines added and removed",))
    if line := ATTRIBUTION.search(body):
        blockers.append(Marked(("the body has an attribution line",)).marked("The line", Written(line[0])))

    base_sha, conflict = _conflict(root / "src" / repo.name, slug, number, head, base)
    blockers += conflict
    if blockers:
        return [(f"BLOCKED: PR #{number} at {head}: ", *blocker) for blocker in blockers]
    sources = " and ".join(source for source, _, _ in latest)
    line = f"READY: PR #{number} at {head}, gated CLEAN by {sources}, its base at {base_sha}"
    return [Marked((line,)).marked("The base", Written(base))]


def _conflict(
    source: Path, slug: str, number: int, head: str, base: str
) -> tuple[str, list[tuple[str, ...]]]:
    """The base's SHA, fetched from origin into the checkout `source`, and the blockers git finds: the PR's
    head on origin is not `head`, or the base and the PR both changed a path since their merge base, a
    rename counting as both its paths (`--no-renames`): a clean textual merge proves nothing of the two
    together."""
    url = dispatch.origin_url(dispatch.common_dir(source), slug)
    base_ref, head_ref = ("refs/remotes/origin/", Written(base)), (f"refs/remotes/origin/pr/{number}",)
    dispatch.unfolded(source, {base_ref, head_ref})  # as `lane start` checks the same refs (`_check_names`)
    dispatch._fetch(source, url, ("refs/heads/", Written(base)), base_ref)
    # Read before the head's fetch: a base named pr/<N> is the head's ref, which that fetch moves.
    base_sha = dispatch.source_git(source, "rev-parse", (*base_ref, "^{commit}"))
    dispatch._fetch(source, url, (f"refs/pull/{number}/head",), head_ref)
    fetched = dispatch.source_git(source, "rev-parse", (*head_ref, "^{commit}"))
    if fetched != head:
        moved = Marked(("the head moved while steward checked it: run it again",))
        return base_sha, [moved.marked("Origin's head", Written(fetched))]
    merge_base = dispatch.source_git(source, "merge-base", base_sha, head)
    if merge_base == base_sha:
        return base_sha, []

    def changed(tip: str) -> set[str]:
        # fetching from origin the trees a partial clone lacks (#144)
        diff = ("diff", "--no-renames", "--name-only", "-z", merge_base, tip, "--")
        listed = dispatch.source_git(source, *diff, errors="surrogateescape", remote=url)
        return set(listed.split("\0")) - {""}

    if shared := sorted(changed(base_sha) & changed(head)):
        both = Marked(("the base and the PR both changed paths: update and gate it again",))
        return base_sha, [both.marked("The paths", Written(", ".join(shared)))]
    return base_sha, []


def _gh(*args: str) -> str:
    """What the read `gh <args>` printed. It runs in a process group of its own, which never outlives the
    call, and refuses once `GH_WAIT` seconds pass or when gh fails, quoting gh behind a marker."""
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
    if child.returncode:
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
