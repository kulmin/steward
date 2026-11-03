"""`steward pr ready <N>`: the merge-readiness checks of the steward-merge skill, all on one head, as one
command that writes nothing to GitHub. It prints READY with the head and the base it checked, or one line per
blocker; any text of the PR's it quotes goes behind a fixed marker, `Written`."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

from steward import config, dispatch, lanecmd, log, process
from steward.dispatch import Marked, Refusal, Written, parts
from steward.project import resolve

GH_WAIT = 60  # seconds a gh read may take
PASSED = {"success", "neutral", "skipped"}  # the conclusions of a check run that let a PR merge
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

    verdicts = [  # the first line of each submitted gate verdict on the head by that account, in order
        line  # the list holds the account's own PENDING reviews too, which no one else sees
        for review in _items(_gh("api", "--paginate", f"{pull}/reviews?per_page=100"))
        if review["state"] != "PENDING"
        if review["commit_id"] == head and (review["user"] or {}).get("login") == login
        if (line := review["body"].split("\n", 1)[0]).startswith("Gate verdict for ")
    ]
    if not verdicts:
        blockers.append(
            Marked(("no gate verdict by the lanes' account is on the head",)).marked(
                "The account", Written(login)
            )
        )
    elif verdicts[-1] != f"Gate verdict for {head}: CLEAN":
        verdict = Marked(("the last gate verdict on the head is not CLEAN",))
        blockers.append(verdict.marked("It reads", Written(verdicts[-1])))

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
    return [
        Marked((f"READY: PR #{number} at {head}, its base at {base_sha}",)).marked("The base", Written(base))
    ]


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
