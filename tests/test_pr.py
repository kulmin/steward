"""`steward pr ready` against a fake gh and a local origin (`lanefixtures`): READY, and a row per blocker;
`steward watch github`, `pr wait` and the PRs `steward now` shows, against the same fake gh."""

import contextlib
import datetime
import json
import os
import re
import subprocess
import sys
import zlib
from pathlib import Path

import pytest
from helpers import CHECKOUT, GITHUB_TOKEN, TIMEOUT, WITHHELD, old_host_id, steward, write_script
from lanefixtures import build, git

from steward import blobs, cache, ci, config, githubwatch, lanerecord, locks, pr, safefiles

# The reads `pr ready` makes, served from $FAKE_GH: each paginated one as its pages, of which a call without
# --paginate gets the first alone. A page that is a string fails the read with it, after the pages before it,
# as gh fails on a later page. The watcher's poll is answered from the PRs `pulls` holds, open or not, for the
# one repo it names, each PR it asks for by number too, the first 100 checks on each head and the last 100
# reviews of each PR, as GitHub answers: a number `pulls` lacks is an error beside the rest, which fails gh,
# and a string fails it all. The checks on a head and the reviews of a PR are paged too, and a check or a
# review that is a string fails that read with it. The base's ref and each comparison are answered from the
# lab's origin repository, $FAKE_ORIGIN, as GitHub answers them: the three-dot diff, renames detected, at most
# 300 files; a read of the base's ref after the first is served `moved` instead, when it is set, as a base
# that moved meanwhile; a `pr view` after the first serves the fields of `later` instead, when it is set, as a
# PR edited meanwhile. A repo's name is answered from `renamed`, the current names by former name, in lower
# case otherwise, as GitHub names it, case aside. `pr merge` writes its arguments to $FAKE_GH.merged as JSON,
# and merges nothing. Every call is logged, one line each, in $FAKE_GH.calls. Any other call, such as another
# write, fails.
FAKE_GH = f"""#!{sys.executable} -IS
import json, os, re, sys
args, served = sys.argv[1:], json.load(open(os.environ["FAKE_GH"]))
with open(os.environ["FAKE_GH"] + ".calls", "a") as calls:
    calls.write(" ".join(args[:2]) + "\\n")
UNRESOLVED = "Could not resolve to a PullRequest with the number of"
def origin(*command):
    import subprocess
    done = subprocess.run(["git", "-C", os.environ["FAKE_ORIGIN"], *command], capture_output=True, text=True)
    if done.returncode:
        sys.exit("gh: Not Found (HTTP 404)")
    return done.stdout
def first(pull):
    pull = json.loads(json.dumps(pull))
    rollup = pull["commits"]["nodes"][0]["commit"]["statusCheckRollup"]
    nodes = rollup["contexts"]["nodes"]
    rollup["contexts"] = {{"pageInfo": {{"hasNextPage": len(nodes) > 100}}, "nodes": nodes[:100]}}
    reviews = pull["reviews"]["nodes"]
    pull["reviews"] = {{"pageInfo": {{"hasPreviousPage": len(reviews) > 100}}, "nodes": reviews[-100:]}}
    return pull
def paged(nodes, connection):
    for node in nodes:
        if isinstance(node, str):
            sys.exit(node)
    for at in range(0, len(nodes), 100):
        info = {{"hasNextPage": at + 100 < len(nodes), "endCursor": str(at + 100)}}
        page = {{"pageInfo": info, "nodes": nodes[at : at + 100]}}
        print(json.dumps({{"data": {{"node": {{connection: page}}}}}}))
node = next((arg.removeprefix("id=") for arg in args if arg.startswith("id=")), None)
if args[:2] == ["api", "graphql"] and "fragment pull " in args[-1]:
    if isinstance(served["pulls"], str):
        sys.exit(served["pulls"])
    pulls = {{pull["number"]: pull for pull in served["pulls"]}}
    numbers = [int(n) for n in re.findall(r"p(\\d+): pullRequest", args[-1])]
    repo = {{"pulls": {{"nodes": [first(pull) for pull in pulls.values() if pull["state"] == "OPEN"]}}}}
    repo |= {{f"p{{n}}": pulls.get(n) and first(pulls[n]) for n in numbers}}
    errors = [
        {{"type": "NOT_FOUND", "path": ["r0", f"p{{n}}"], "message": f"{{UNRESOLVED}} {{n}}."}}
        for n in numbers
        if n not in pulls
    ]
    answer = {{"data": {{"viewer": {{"login": served["login"]}}, "r0": repo}}}}
    print(json.dumps(answer | ({{"errors": errors}} if errors else {{}})))
    if errors:
        sys.exit("gh: GraphQL: " + errors[0]["message"])
elif args[:2] == ["api", "graphql"] and any("on StatusCheckRollup" in arg for arg in args):
    rollups = [pull["commits"]["nodes"][0]["commit"]["statusCheckRollup"] for pull in served["pulls"]]
    paged(next(rollup["contexts"]["nodes"] for rollup in rollups if rollup["id"] == node), "contexts")
elif args[:2] == ["api", "graphql"] and any("on PullRequest" in arg for arg in args):
    paged(next(pull["reviews"]["nodes"] for pull in served["pulls"] if pull["id"] == node), "reviews")
elif args[:2] == ["pr", "view"]:
    view = served["view"]
    if open(os.environ["FAKE_GH"] + ".calls").read().count("pr view") > 1:
        view = {{**view, **served.get("later", {{}})}}
    print(json.dumps(view))
elif args == ["api", "user", "--jq", ".login"]:
    print(served["login"])
elif args[:2] == ["pr", "merge"]:
    with open(os.environ["FAKE_GH"] + ".merged", "w") as merged:
        json.dump(args, merged)
elif args[0] == "api" and "/git/ref/heads/" in args[1]:
    import urllib.parse
    name = "refs/heads/" + urllib.parse.unquote(args[1].split("/git/ref/heads/", 1)[1])
    sha = origin("rev-parse", "--verify", name).strip()
    if served.get("moved") and open(os.environ["FAKE_GH"] + ".calls").read().count("/git/ref/heads/") > 1:
        sha = served["moved"]
    print(json.dumps({{"ref": name, "object": {{"sha": sha}}}}))
elif args[0] == "api" and "/compare/" in args[1]:
    since, tip = args[1].split("/compare/", 1)[1].split("?")[0].split("...")
    merge_base = origin("merge-base", since, tip).strip()
    listed = origin("diff", "-z", "--name-status", "-M", merge_base, tip).split("\\0")[:-1]
    files = []
    while listed:
        status = listed.pop(0)
        names = [listed.pop(0) for _ in range(2 if status[0] in "RC" else 1)]
        renamed = {{"previous_filename": names[0]}} if len(names) == 2 else {{}}
        files.append({{"filename": names[-1], "status": status, **renamed}})
    print(json.dumps({{"merge_base_commit": {{"sha": merge_base}}, "files": files[:300]}}))
elif args[0] == "api" and args[2:] == ["--jq", ".full_name"]:
    name = args[1].removeprefix("repos/").lower()
    print(served.get("renamed", {{}}).get(name, name))
elif args[0] == "api" and "-X" not in args and "--method" not in args:
    path = next(arg for arg in args[1:] if not arg.startswith("-"))
    pages = served[path.split("?")[0].rsplit("/", 1)[-1]]
    for page in pages if "--paginate" in args else pages[:1]:
        if isinstance(page, str):
            sys.exit(page)
        print(json.dumps(page))
else:
    sys.exit(f"the fake gh serves no {{args}}")
"""
LOGIN = "steward-bot"
BODY = "Does the thing.\n\nNet **+3 / \N{MINUS SIGN}1** lines, no new files.\n\nCloses #12\n"
TITLE = 'feat: ships "it" $(touch pwned) `id`'  # a title a shell would run


def linked(*numbers, repo="kulmin/app"):
    """`closingIssuesReferences` as gh serves it: issues `numbers` of `repo`, which GitHub closes as the PR
    merges, linked by its body's closing keywords or by hand."""
    owner, name = repo.split("/")
    return [{"number": number, "repository": {"name": name, "owner": {"login": owner}}} for number in numbers]


def review(verdict, head, login=LOGIN):
    return {
        "user": {"login": login},
        "commit_id": head,
        "state": "COMMENTED",
        "submitted_at": "2026-01-01T00:00:00Z",
        "body": f"Gate verdict for {head}: {verdict}\n\n## REAL",
    }


def threads(*resolved, commits=1):
    connection = {"nodes": [{"isResolved": each} for each in resolved], "pageInfo": {}}
    pull = {"commits": {"totalCount": commits}, "reviewThreads": connection}
    return {"data": {"repository": {"pullRequest": pull}}}


def served(head):
    """GitHub ready to merge PR #7 at `head`: a later CLEAN on page 2 of the reviews overrides an earlier
    verdict, and a review after it that is no verdict does not; CI passed, by a check run and by a status
    whose latest overrides an earlier failure; every commit is verified and every thread, on two pages,
    resolved."""
    reply = {**review("", head), "body": "Thanks, fixed."}
    return {
        "view": {
            "state": "OPEN",
            "url": "https://github.com/kulmin/app/pull/7",
            "headRefOid": head,
            "baseRefName": "main",
            "isDraft": False,
            "body": BODY,
            "title": TITLE,
            "closingIssuesReferences": linked(12),
        },
        "login": LOGIN,
        "reviews": [[review("CHANGES REQUESTED", head)], [review("CLEAN", head), reply]],
        "runs": [{"workflow_runs": []}],
        "check-runs": [{"check_runs": [{"name": "test", "status": "completed", "conclusion": "success"}]}],
        "statuses": [[{"context": "deploy", "state": "success"}, {"context": "deploy", "state": "failure"}]],
        "commits": [[{"sha": head, "commit": {"verification": {"verified": True}}}]],
        "graphql": [threads(True), threads(True)],
    }


@pytest.fixture
def lab(project, tmp_path, fake_bin, monkeypatch, made):
    """PR #7 of kulmin/app at origin's `feature`, a commit ahead of `main`, as GitHub serves it (`served`)."""
    lab = build(project, tmp_path, fake_bin, monkeypatch, made / "lab")
    write_script(fake_bin / "gh", "").write_text(FAKE_GH)
    lab.gh = tmp_path / "gh.json"
    monkeypatch.setenv("FAKE_GH", str(lab.gh))
    monkeypatch.setenv("FAKE_ORIGIN", str(lab.origin))
    lab.head = git("rev-parse", "feature", cwd=lab.seed)
    lab.served = served(lab.head)
    return lab


def commit(lab, branch, *command):
    """Run the git `command` on `branch` in the seed, commit it and push it to origin; then the PR's head is
    origin's `feature`, as GitHub serves it."""
    git("checkout", "--quiet", branch, cwd=lab.seed)
    git(*command, cwd=lab.seed)
    git("commit", "--quiet", "-m", f"change {branch}", cwd=lab.seed)
    git("push", "--quiet", "origin", branch, cwd=lab.seed)
    lab.head = git("rev-parse", "feature", cwd=lab.seed)
    git("update-ref", "refs/pull/7/head", lab.head, cwd=lab.origin)
    lab.served = served(lab.head)


def ready(lab, env=None):
    lab.gh.write_text(json.dumps(lab.served))
    return steward("pr", "ready", "7", cwd=lab.root, env=env)


READY = {
    "as served": lambda lab: None,
    "CI by statuses alone": lambda lab: lab.served.update({"check-runs": [{"check_runs": []}]}),
}


@pytest.mark.parametrize("case", READY)
def test_a_pr_whose_checks_all_pass_on_its_head_is_ready(lab, case):
    READY[case](lab)
    result = ready(lab)
    base = git("rev-parse", "main", cwd=lab.seed)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout == (
        f"READY: PR #7 at {lab.head}, gated CLEAN by a GitHub review, its base at {base}. The base: main\n"
    )


def test_a_pr_behind_a_base_that_changed_only_other_paths_is_ready(lab):
    commit(lab, "main", "rm", "--quiet", ".steward/mcp.json")
    result = ready(lab)
    base = git("rev-parse", "main", cwd=lab.seed)
    assert result.returncode == 0 and f"its base at {base}." in result.stdout, result.stdout + result.stderr


def renamed(lab):
    """The PR renames README, which the base deletes."""
    commit(lab, "feature", "mv", "README", "README.md")
    commit(lab, "main", "rm", "--quiet", "README")


def wide(lab, branch):
    """`branch` adds as many files as GitHub lists of a comparison, none the other side changed, after the
    base moved on."""
    commit(lab, "main", "rm", "--quiet", ".steward/mcp.json")
    git("checkout", "--quiet", branch, cwd=lab.seed)
    for n in range(pr.FILES):
        (lab.seed / f"wide-{n}").write_text("")
    commit(lab, branch, "add", ".")


NO_VERDICT = (
    "no gate verdict is on the head, by the lanes' account on GitHub or recorded. The account: steward-bot"
)
BLOCKERS = {
    "a later verdict": (
        lambda lab: lab.served["reviews"][1].append(review("CHANGES REQUESTED", lab.head)),
        "the last gate verdict on the head, by a GitHub review, is not CLEAN. "
        "It reads: Gate verdict for {head}: CHANGES REQUESTED",
    ),
    "another account's verdict": (
        lambda lab: lab.served.update(reviews=[[review("CLEAN", lab.head, login="someone-else")]]),
        NO_VERDICT,
    ),
    "a verdict on an earlier head": (
        lambda lab: lab.served.update(reviews=[[review("CLEAN", "c" * 40)]]),
        NO_VERDICT,
    ),
    "a pending verdict": (  # GitHub leaves `submitted_at` out of a PENDING review
        lambda lab: lab.served.update(
            reviews=[
                [
                    {key: value for key, value in review("CLEAN", lab.head).items() if key != "submitted_at"}
                    | {"state": "PENDING"}
                ]
            ]
        ),
        NO_VERDICT,
    ),
    "red CI": (
        lambda lab: lab.served["check-runs"].append(
            {"check_runs": [{"name": "lint", "status": "completed", "conclusion": "failure"}]}
        ),
        "CI has not passed on the head. The checks: lint (failure)",
    ),
    "a pending status": (
        lambda lab: lab.served["statuses"].append([{"context": "preview", "state": "pending"}]),
        "CI has not passed on the head. The checks: preview (pending)",
    ),
    "no CI": (
        lambda lab: lab.served.update({"check-runs": [{"check_runs": []}], "statuses": [[]]}),
        "no CI check has run on the head",
    ),
    "a shared path": (
        renamed,
        "the base and the PR both changed paths: update and gate it again. The paths: README",
    ),
    "a base that changed as many files as GitHub lists": (
        lambda lab: wide(lab, "main"),
        f"GitHub lists {pr.FILES} files a side changed, the most it lists: update the PR",
    ),
    "a PR that changed as many files as GitHub lists": (
        lambda lab: wide(lab, "feature"),
        f"GitHub lists {pr.FILES} files a side changed, the most it lists: update the PR",
    ),
    "an unresolved thread on page 2": (
        lambda lab: lab.served["graphql"].append(threads(False)),
        "1 review thread unresolved",
    ),
    "an unsigned commit": (
        lambda lab: lab.served.update(
            commits=[
                *lab.served["commits"],
                [{"sha": "d" * 40, "commit": {"verification": {"verified": False}}}],
            ],
            graphql=[threads(True, commits=2)],
        ),
        f"a commit is not verified. The commits: {'d' * 40}",
    ),
    "more commits than GitHub lists": (
        lambda lab: lab.served.update(graphql=[threads(True, commits=2)]),
        "GitHub lists 1 of the PR's 2 commits: the rest go unchecked",
    ),
    "a closed PR": (
        lambda lab: lab.served["view"].update(state="CLOSED"),
        "the PR is not open. Its state: CLOSED",
    ),
    "a draft": (lambda lab: lab.served["view"].update(isDraft=True), "the PR is a draft"),
    "no issue link": (
        lambda lab: lab.served["view"].update(body=BODY.replace("Closes #12", "About #12")),
        "the body links no issue: it needs a `Closes #N` or `Refs #N` line",
    ),
    "no net lines": (
        lambda lab: lab.served["view"].update(body="Does the thing, with no new files.\n\nCloses #12\n"),
        "the body states no net lines added and removed",
    ),
    "an attribution line": (
        lambda lab: lab.served["view"].update(body=BODY + "\nCo-Authored-By: An Agent <agent@example.com>\n"),
        "the body has an attribution line. The line: Co-Authored-By: An Agent <agent@example.com>",
    ),
}


@pytest.mark.parametrize("case", BLOCKERS)
def test_a_pr_that_fails_one_check_is_blocked_by_it_alone(lab, case):
    change, blocker = BLOCKERS[case]
    change(lab)
    result = ready(lab)
    head = lab.served["view"]["headRefOid"]
    expected = f"BLOCKED: PR #7 at {head}: {blocker.format(head=lab.head)}\n"
    assert (result.returncode, result.stdout) == (1, expected), result.stdout + result.stderr


def test_a_commit_a_lane_forges_in_the_checkout_hides_no_shared_path(lab):
    # A lane writes the shared repository's objects (`lanetree.git_dirs`), and git reads a loose object under
    # any SHA unchecked, as it reads a commit-graph: a commit forged under the PR head's SHA, whose parent is
    # the base's tip, would make the base look merged into the PR, and a fetch by that SHA keeps it (#450).
    renamed(lab)
    base = git("rev-parse", "main", cwd=lab.seed)
    tree = git("rev-parse", "main^{tree}", cwd=lab.seed)
    forged = f"tree {tree}\nparent {base}\nauthor A <a@a> 0 +0000\ncommitter A <a@a> 0 +0000\n\nforged\n"
    objects = Path(git("rev-parse", "--path-format=absolute", "--git-path", "objects", cwd=lab.source))
    loose = objects / lab.head[:2] / lab.head[2:]
    loose.parent.mkdir(exist_ok=True)
    loose.write_bytes(zlib.compress(f"commit {len(forged)}\0{forged}".encode()))
    result = ready(lab)
    shared = "the base and the PR both changed paths: update and gate it again. The paths: README"
    assert (result.returncode, result.stdout) == (1, f"BLOCKED: PR #7 at {lab.head}: {shared}\n")


def gate_lane(lab, kind="gate", pr=7, head=None):
    """A live lane of `kind` on PR #`pr` that checked out `head` (the PR's head), as `lane start` records it
    on this host."""
    lane = f"lane_{kind}_{pr}"
    launch = {"backend": "plain", "kind": kind, "repo": "app", "pr": pr, "checked_out": head or lab.head}
    lanerecord.write_record(lab.root, lane, launch)
    return lane


def record(lab, verdict, head=None, lane=None, clock=None):
    """`gate record` on PR #7 at `head` (the PR's head), by `lane`, or by root when it is None, with the wall
    clock at `clock` when one is given."""
    lab.gh.write_text(json.dumps(lab.served))
    head = head or lab.head
    argv = ("gate", "record", "7", "--head", head, "--verdict", verdict, "--body-file", "-")
    env = {"STEWARD_LANE": lane} if lane else {}
    env |= {"STEWARD_CLOCK": clock} if clock else {}
    return steward(*argv, cwd=lab.root, env=env, stdin=f"Gate verdict for {head}\n\n## REAL\nNone.\n")


# The gate's reviews on the head, the verdict the gate lane records, and what `pr ready` then prints: each
# source's latest verdict counts, and every one there must be CLEAN.
LATEST = {
    "a recorded verdict alone": ((), "clean", "READY by `steward gate record`"),
    "both sources CLEAN": (("CLEAN",), "clean", "READY by a GitHub review and `steward gate record`"),
    "a recorded verdict beside GitHub's CLEAN": (
        ("CLEAN",),
        "changes-requested",
        "the last gate verdict on the head, by `steward gate record`, is not CLEAN. "
        "It reads: changes-requested",
    ),
    "GitHub's verdict beside a recorded CLEAN": (
        ("CHANGES REQUESTED",),
        "clean",
        "the last gate verdict on the head, by a GitHub review, is not CLEAN. "
        "It reads: Gate verdict for {head}: CHANGES REQUESTED",
    ),
}


@pytest.mark.parametrize("case", LATEST)
def test_the_latest_gate_verdict_on_the_head_counts_on_github_or_recorded(lab, case):
    reviews, verdict, expected = LATEST[case]
    lab.served["reviews"] = [[review(said, lab.head) for said in reviews]]
    recorded = record(lab, verdict, lane=gate_lane(lab))
    assert recorded.returncode == 0, recorded.stderr
    steward("now", cwd=lab.root)  # any command between refreshes the cache, which projects the verdict then
    result = ready(lab)
    base = git("rev-parse", "main", cwd=lab.seed)
    if expected.startswith("READY by "):
        line = f"READY: PR #7 at {lab.head}, gated CLEAN {expected[6:]}, its base at {base}. The base: main\n"
    else:
        line = f"BLOCKED: PR #7 at {lab.head}: {expected.format(head=lab.head)}\n"
    assert result.stdout == line, result.stdout + result.stderr


def test_recorded_verdicts_count_in_the_logs_order_whatever_the_wall_clock_says(lab):
    lab.served["reviews"] = [[]]
    assert record(lab, "changes-requested", clock="2026-11-05T12:00:00Z").returncode == 0
    assert (
        record(lab, "clean", clock="2026-11-05T11:58:00Z").returncode == 0
    )  # a clock behind, or stepped back
    result = ready(lab)
    assert result.stdout.startswith(f"READY: PR #7 at {lab.head}, gated CLEAN by `steward gate record`, ")
    shown = steward("gate", "show", "7", cwd=lab.root).stdout.splitlines()
    assert [line.split()[-1] for line in shown] == [f"{lab.head}:", "clean", "changes-requested"]


def test_a_gate_lane_records_as_itself_and_makes_no_host_id(lab):
    # The actor decides whether a write may make the host id (#400), so a lane's verdict logged as root would.
    host_id = lab.root / "local" / "host-id"
    host_id.unlink()
    old_host_id()
    assert record(lab, "clean", lane=gate_lane(lab)).returncode == 0
    with contextlib.closing(cache.refresh(lab.root)) as connection:
        [recorded] = cache.query(connection, kind="gate.recorded")
    assert (recorded["actor"], host_id.exists()) == ("lane:lane_gate_7", False)


def test_a_verdict_recorded_on_an_earlier_head_does_not_count(lab):
    assert record(lab, "clean").returncode == 0
    commit(lab, "feature", "mv", "README", "README.md")
    lab.served["reviews"] = [[]]
    result = ready(lab)
    assert (result.returncode, result.stdout) == (1, f"BLOCKED: PR #7 at {lab.head}: {NO_VERDICT}\n")


def test_gate_show_lists_the_recorded_verdicts_per_head_newest_first(lab):
    earlier = lab.head
    assert record(lab, "changes-requested").returncode == 0
    commit(lab, "feature", "mv", "README", "README.md")
    assert record(lab, "changes-requested", lane=gate_lane(lab)).returncode == 0
    assert record(lab, "clean").returncode == 0
    body = f"Gate verdict for {earlier}\n\n## REAL\nNone.\n".encode()
    blobs.path(lab.root, blobs.ref(body).removeprefix(blobs.PREFIX)).unlink()  # it has not synced here yet
    shown = steward("gate", "show", "7", "--body", cwd=lab.root)
    lines = [
        re.sub(r"\d\d\d\d-\d\d-\d\d \d\d:\d\d:\d\d", "<time>", line) for line in shown.stdout.splitlines()
    ]
    assert lines == [
        f"{lab.head}:",
        "  <time>  root  clean",
        f"    Gate verdict for {lab.head}",
        "",
        "    ## REAL",
        "    None.",
        "  <time>  lane_gate_7  changes-requested",
        f"    Gate verdict for {lab.head}",
        "",
        "    ## REAL",
        "    None.",
        f"{earlier}:",
        "  <time>  root  changes-requested",
        "    (its text is in a blob not readable here yet)",
    ], shown.stderr


REFUSED = {
    "an author lane on the PR": (
        {"lane": "author"},
        "the caller is lane_author_7 (STEWARD_LANE=lane_author_7)",
    ),
    "a gate lane on another PR": (
        {"lane": "gate", "pr": 8},
        "the caller is lane_gate_8 (STEWARD_LANE=lane_gate_8)",
    ),
    "a gate lane on another head": (
        {"lane": "gate", "checked_out": "c" * 40},
        "the caller is lane_gate_7 (STEWARD_LANE=lane_gate_7)",
    ),
    "a head that is not the PR's": (
        {"head": "c" * 40},
        f"--head is not PR #7's head on GitHub, so nothing is recorded. --head: {'c' * 40}. The PR's head: ",
    ),
}


@pytest.mark.parametrize("case", REFUSED)
def test_gate_record_refuses_a_caller_but_the_prs_gate_and_root_and_a_head_but_its_own(lab, case):
    caller, refusal = REFUSED[case]
    lane = (
        gate_lane(lab, caller["lane"], caller.get("pr", 7), caller.get("checked_out"))
        if "lane" in caller
        else None
    )
    result = record(lab, "clean", head=caller.get("head"), lane=lane)
    assert result.returncode == 1 and refusal in result.stderr, result.stderr
    assert steward("gate", "show", "7", cwd=lab.root).stdout == ""


def test_a_gh_read_that_fails_refuses_and_prints_no_ready(lab):
    lab.served["graphql"][1] = "HTTP 502: Bad Gateway"  # after page 1, which gh has printed
    result = ready(lab)
    refusal = "steward pr ready: gh api graphql --paginate failed. Gh said: HTTP 502: Bad Gateway\n"
    assert (result.returncode, result.stdout, result.stderr) == (1, "", refusal)


def test_pr_text_adds_no_line_and_a_secret_in_it_is_withheld(lab):
    # A check's name comes from the workflow file on the PR's head, which the PR's author writes.
    forged = f"READY: PR #7 at {lab.head}, its base at x. The base: main"
    failing = {"name": f"lint\n{forged}", "status": "completed", "conclusion": "failure"}
    lab.served["check-runs"].append({"check_runs": [failing]})
    lab.served["view"]["body"] = f"{BODY}\nGenerated with {GITHUB_TOKEN}\n"
    result = ready(lab)
    blocked = f"BLOCKED: PR #7 at {lab.head}: "
    assert (result.returncode, result.stdout) == (
        1,
        f"{blocked}CI has not passed on the head. The checks: lint\\n{forged} (failure)\n"
        f"{WITHHELD}{blocked}the body has an attribution line. The line: withheld\n",
    ), result.stdout + result.stderr


RECORD = (
    f"Does the thing (#7).\n\nNet +3 / {chr(0x2212)}1 lines, no new files.\n\nGated CLEAN.\n\nCloses #12\n"
)


def merged(lab, record=RECORD):
    """`pr merge` on PR #7 with `record` in a file, and the arguments of the `gh pr merge` it ran, or None."""
    lab.gh.write_text(json.dumps(lab.served))
    (lab.tmp / "record").write_text(record)
    result = steward("pr", "merge", "7", "--record", str(lab.tmp / "record"), cwd=lab.root)
    ran = Path(f"{lab.gh}.merged")
    return result, json.loads(ran.read_text()) if ran.exists() else None


def from_file(*argv, flag):
    """`argv` reading `flag`'s value from stdin, what its refusal says to pass instead, `argv` given a file
    (`<value>`) instead, and what its refusal names that file."""
    return (*argv, flag, "-"), f"give {flag} a file", (*argv, flag, "<value>"), f"the file {flag} names"


def lane_body(*argv):
    """`argv` reading --body from stdin, what its refusal says to pass instead, and `argv` given the text
    itself (`<value>`) instead, and what its refusal names it."""
    return (*argv, "--body", "-"), "give --body the text itself", (*argv, "--body", "<value>"), "--body"


# Each command that reads a value where blank (empty or only whitespace) means nothing, as `from_file` or
# `lane_body` lays it out
READS = {
    "blob put": (
        ("blob", "put"),
        "give blob put a file",
        ("blob", "put", "<value>"),
        "the file blob put names",
    ),
    "lane start": from_file("lane", "start", "--kind", "author", flag="--spec"),
    "gate record": from_file(
        "gate", "record", "7", "--head", "0" * 40, "--verdict", "clean", flag="--body-file"
    ),
    "pr merge": from_file("pr", "merge", "7", flag="--record"),
    "report append": (
        ("report", "append", "<id>"),
        *from_file("report", "append", "<id>", flag="--file")[1:],
    ),
    "lane send": lane_body("lane", "send", "lane_01X"),
    "lane reply": lane_body("lane", "reply", "lane_01X"),
    "lane done": lane_body("lane", "done", "--outcome", "succeeded"),
    "lane escalate": lane_body("lane", "escalate"),
}
BLANK = " \t\n\u00a0\u3000\n"  # ASCII and non-ASCII whitespace
SOURCES = ("closed stdin", "empty stdin", "blank stdin", "blank otherwise")


@pytest.mark.parametrize("source", SOURCES)
@pytest.mark.parametrize("command", READS)
def test_a_value_closed_empty_or_blank_refuses_on_one_line_naming_how_to_pass_it(lab, command, source):
    argv, instead, otherwise, named = READS[command]
    if source == "blank otherwise":
        argv, said = otherwise, f"{named} is empty or only whitespace, so there is nothing to read"
    else:
        state = "closed" if source == "closed stdin" else "empty or only whitespace"
        said = f"stdin is {state}, so there is nothing to read: {instead}"
    if "<id>" in argv:
        opened = steward("report", "write", "--kind", "record", "--title", "Notes", cwd=lab.root)
        argv = tuple(opened.stdout.strip() if part == "<id>" else part for part in argv)
    value = lab.tmp / "value"
    value.write_text("" if source == "empty stdin" else BLANK)
    given = BLANK if named == "--body" else str(value)
    command_line = [
        sys.executable,
        CHECKOUT / "bin" / "steward",
        *(given if p == "<value>" else p for p in argv),
    ]
    if source == "closed stdin":
        # Python itself, not the launcher's `env` shebang: some `env`s open a closed stdin on /dev/null
        command_line = ["sh", "-c", 'exec "$0" "$@" <&-', *command_line]
    with value.open("rb") as piped:
        result = subprocess.run(
            command_line, cwd=lab.root, stdin=piped, capture_output=True, text=True, timeout=TIMEOUT
        )
    assert (result.returncode, result.stderr) == (1, f"steward {command}: {said}\n")


def test_pr_merge_squashes_a_ready_pr_pinned_to_its_head_with_its_title_and_the_record(lab):
    result, ran = merged(lab)
    base = git("rev-parse", "main", cwd=lab.seed)
    assert (result.returncode, result.stdout) == (
        0,
        f"MERGED: PR #7 at {lab.head}, squashed onto its base at {base}. The base: main\n",
    ), result.stderr
    squash = ["--squash", f"--match-head-commit={lab.head}", f"--subject={TITLE} (#7)", f"--body={RECORD}"]
    assert ran == ["pr", "merge", "7", "-R", "kulmin/app", *squash]


PARTLY = "the merge would close {}, which the title, the record or the body only refs"
# A merge record that fails one check, beside the PR's title or body as GitHub serves them, and the blocker
# `pr merge` prints.
UNMERGED = {
    "no issue link": (
        RECORD.replace("Closes #12", "About #12"),
        {},
        "the record links no issue: it needs a `Closes #N` or `Refs #N` line",
    ),
    "no net lines": (
        RECORD.replace("Net +3", "Plus 3"),
        {},
        "the record states no net lines added and removed",
    ),
    "an attribution line": (
        RECORD + "\nGenerated with an agent\n",
        {},
        "the record has an attribution line. The line: Generated with an agent",
    ),
    "a closing keyword in the record for an issue it refs": (
        RECORD.replace("Closes #12", "Refs #12, and fixed: kulmin/app#12"),
        {"body": BODY.replace("Closes #12", "Refs #12"), "closingIssuesReferences": []},
        PARTLY.format("#12"),
    ),
    "a closing keyword in the record for an issue the body refs": (
        RECORD.replace(
            "Closes #12", "Closes #12, Refs #13, resolves https://github.com/kulmin/app/issues/13"
        ),
        {"body": BODY.replace("Closes #12", "Refs #12"), "closingIssuesReferences": []},
        PARTLY.format("#12, #13"),
    ),
    "a closing keyword in the title, the squash's subject": (
        RECORD.replace("Closes #12", "Refs #12"),
        {
            "title": "fix: #12 the parser",
            "body": BODY.replace("Closes #12", "Refs #12"),
            "closingIssuesReferences": [],
        },
        PARTLY.format("#12"),
    ),
    "an issue GitHub links to the PR, by its body or by hand": (
        RECORD.replace("Closes #12", "Closes #12\n\nRefs #13"),
        {
            "body": BODY.replace("Closes #12", "Closes #12\n\nRefs #13"),
            "closingIssuesReferences": linked(12, 13),
        },
        PARTLY.format("#13"),
    ),
    "a closing keyword for the second issue on a Refs line": (
        RECORD.replace("Closes #12", "Refs #12\n\nFixes #13"),
        {"body": BODY.replace("Closes #12", "Refs #12, #13"), "closingIssuesReferences": []},
        PARTLY.format("#13"),
    ),
    "a Refs link by URL": (
        RECORD.replace("Closes #12", "Closes #12\n\nRefs #11, https://github.com/kulmin/app/issues/13"),
        {"closingIssuesReferences": linked(12, 13)},
        PARTLY.format("#13"),
    ),
    "a Refs link by owner/repo#N, its case aside": (
        RECORD.replace("Closes #12", "Closes #12\n\nRefs KULMIN/App#13"),
        {"closingIssuesReferences": linked(12, 13)},
        PARTLY.format("#13"),
    ),
    "a Refs link with a colon": (
        RECORD.replace("Closes #12", "Closes #12\n\nRefs: #13"),
        {"closingIssuesReferences": linked(12, 13)},
        PARTLY.format("#13"),
    ),
    "a Refs link by GH-N after an and": (
        RECORD.replace("Closes #12", "Closes #12\n\nRefs #11 and GH-13"),
        {"closingIssuesReferences": linked(12, 13)},
        PARTLY.format("#13"),
    ),
    "a closing keyword by a number with leading zeros": (
        RECORD.replace("Closes #12", "Closes #12, fixes GH-013\n\nRefs #13"),
        {},
        PARTLY.format("#13"),
    ),
    "a closing keyword by a PR's URL": (
        RECORD.replace("Closes #12", "Closes #12, fixes https://github.com/kulmin/app/pull/13\n\nRefs #13"),
        {},
        PARTLY.format("#13"),
    ),
    "a format character": (
        RECORD.replace("thing", "thi\N{ZERO WIDTH SPACE}ng"),
        {},
        "the record holds a control or format character, at line 1, column 13: U+200B",
    ),
    "a format character in the title": (
        RECORD,
        {"title": "feat: safe \N{RIGHT-TO-LEFT OVERRIDE}gnp.exe"},
        "the title holds a control or format character, at column 12: U+202E",
    ),
}


@pytest.mark.parametrize("case", UNMERGED)
def test_pr_merge_merges_nothing_for_a_record_that_fails_a_check(lab, case):
    record, view, blocker = UNMERGED[case]
    lab.served["view"].update(view)
    result, ran = merged(lab, record)
    expected = f"BLOCKED: PR #7 at {lab.head}: {blocker}\n"
    assert (result.returncode, result.stdout, ran) == (1, expected, None), result.stdout + result.stderr


def test_pr_merge_reads_a_body_of_github_s_longest_with_a_run_of_spacing_in_bounded_time(lab):
    # A link's keyword before a run of spacing a GitHub body may hold (65536 characters), read in seconds,
    # not the minutes a pattern that splits the run two ways takes, well past the run's timeout
    lab.served["view"]["body"] = BODY + "Refs" + " " * (65536 - len(BODY) - 5) + "x"
    result, ran = merged(lab)
    assert (result.returncode, ran is not None) == (0, True), result.stdout + result.stderr


def test_pr_merge_merges_nothing_it_refs_by_a_repo_s_former_name(lab):
    # The configured repo, kulmin/app, and kulmin/lib, renamed: GitHub links the issues it closes by their
    # repos' new names, and a Refs link by #N, or by the former name, names the same issue
    lab.served["renamed"] = {"kulmin/app": "kulmin/app-renamed", "kulmin/lib": "kulmin/lib-renamed"}
    lab.served["view"]["url"] = "https://github.com/kulmin/app-renamed/pull/7"
    issues = linked(12, 13, 14, repo="kulmin/app-renamed") + linked(15, repo="kulmin/lib-renamed")
    lab.served["view"]["closingIssuesReferences"] = issues
    links = "Closes #12\n\nRefs #13, kulmin/app#14, https://github.com/kulmin/lib/issues/15"
    result, ran = merged(lab, RECORD.replace("Closes #12", links))
    blocker = PARTLY.format("#13, #14, kulmin/lib-renamed#15")
    expected = f"BLOCKED: PR #7 at {lab.head}: {blocker}\n"
    assert (result.returncode, result.stdout, ran) == (1, expected, None), result.stdout + result.stderr


def test_pr_merge_refuses_unread_past_ten_repos_to_read_the_names_of(lab):
    refs = ", ".join(f"kulmin/r{n}#12" for n in range(11))
    lab.served["view"]["body"] = BODY + f"\nRefs {refs}\n"
    result, ran = merged(lab)
    refusal = (
        "steward pr merge: refused: the title, the record and the body name 11 repos for an issue number both"
        " closed and refed, more than the 10 whose current names it reads\n"
    )
    assert (result.returncode, result.stderr, ran) == (1, refusal, None)
    assert "api repos/kulmin/r" not in Path(f"{lab.gh}.calls").read_text()


def test_pr_merge_tells_an_issue_from_another_repo_s_of_the_same_number(lab):
    lab.served["view"]["closingIssuesReferences"] = linked(12) + linked(13, repo="kulmin/lib")
    result, ran = merged(lab, RECORD.replace("Closes #12", "Closes #12\n\nRefs #13, kulmin/lib#12"))
    assert (result.returncode, ran is not None) == (0, True), result.stdout + result.stderr


def test_pr_merge_merges_nothing_that_pr_ready_blocks(lab):
    lab.served["view"]["isDraft"] = True
    result, ran = merged(lab)
    assert (result.returncode, result.stdout, ran) == (
        1,
        f"BLOCKED: PR #7 at {lab.head}: the PR is a draft\n",
        None,
    )


# What GitHub reads of the PR as it merges, as the fake gh serves it changed after `pr ready`'s reads: the
# base branch (retargeted to one at the checked SHA), the base's SHA, the head, the title, the body and the
# issues GitHub links to it.
CHANGED = {
    "base branch": {"later": {"baseRefName": "release"}},
    "base branch's SHA": {"moved": "b" * 40},
    "head": {"later": {"headRefOid": "c" * 40}},
    "title": {"later": {"title": "fix: #13 the parser"}},
    "body": {"later": {"body": BODY + "\nIt fixes #13 too.\n"}},
    "linked issues": {"later": {"closingIssuesReferences": linked(12, 13)}},
}


@pytest.mark.parametrize("changed", CHANGED)
def test_pr_merge_refuses_a_pr_that_changed_since_its_check(lab, changed):
    git("branch", "release", "main", cwd=lab.origin)
    lab.served.update(CHANGED[changed])
    result, ran = merged(lab)
    refusal = f"steward pr merge: refused: PR #7's {changed} changed since its check, so nothing is merged\n"
    assert (result.returncode, result.stdout, result.stderr, ran) == (1, "", refusal, None)


def test_pr_merge_refuses_a_record_with_a_secret_before_reading_github(lab):
    result, ran = merged(lab, f"{RECORD}\n{GITHUB_TOKEN}\n")
    assert (result.returncode, ran, Path(f"{lab.gh}.calls").exists()) == (1, None, False)
    assert "refused: the content holds a secret-shaped string" in result.stderr


def test_a_repo_project_toml_does_not_name_is_a_usage_error(lab):
    result = steward("pr", "ready", "7", "--repo", "nosuch", cwd=lab.root)
    refusal = "steward pr ready: no repo 'nosuch' in project.toml (app)\n"
    assert (result.returncode, result.stdout, result.stderr) == (2, "", refusal)


MINUS = chr(0x2212)


@pytest.mark.parametrize(
    ("line", "states"),
    [
        (f"+22 {MINUS}3 lines, so 19 lines net.", True),  # #192
        (f"+43 / {MINUS}1 lines against main", True),  # #52
        ("Net +275 lines (402 added, 127 removed)", True),  # #355
        (f"Net **+73 / {MINUS}17** in 3 files", True),  # #353
        ("Net +22/-16 (+6): one regex group", True),  # #346
        ("No net change to the docs.", False),
        ("The network-2 host, 3 lines", False),
        ("No net change since 2026-11-03.", False),
        ("Lines added +3 in step-2", False),
        ("Shifts the log lines from UTC+2 to UTC -1", False),
        ("- 2 fixes to the net check", False),
    ],
)
def test_the_net_lines_check_takes_each_form_the_owners_bodies_use(line, states):
    assert bool(pr.NET.search(f"Does the thing.\n\n{line}\n\nCloses #12")) is states


# `steward watch github`, `pr wait` and `steward now`'s PRs, against the fake gh's poll answer (`FAKE_GH`).
OLD = "2026-01-01T00:00:00Z"  # long before the settle window ends, at any clock a row runs at
T0 = "2026-11-06T12:00:00Z"
FIRST, SECOND = "a" * 40, "b" * 40
RUNNING = {"queued", "in_progress"}  # the states of a check the rows serve that has not concluded


@pytest.fixture(autouse=True)
def unlimited(monkeypatch):
    """No rate-limited answer an earlier row's watcher met holds this row's back, and no line it said keeps
    this row's from being said."""
    monkeypatch.setattr(githubwatch, "_LIMITED", {"times": 0, "until": 0.0}, raising=False)
    monkeypatch.setattr(githubwatch, "_SAID", set(), raising=False)


def check(name, state="success", at=OLD, workflow=1, suite=1, event="pull_request", app=15368):
    """A check run of app `app` in check suite `suite`, a run of Actions workflow `workflow` on `event` unless
    `workflow` is None, on the head as the watcher's GraphQL reads it, started at `at` and completed then
    unless it waits; with no app, the commit status of context `name` created at `at`."""
    if app is None:
        return {"__typename": "StatusContext", "context": name, "state": state.upper(), "createdAt": at}
    done = state not in RUNNING
    return {
        "__typename": "CheckRun",
        "name": name,
        "status": "COMPLETED" if done else state.upper(),
        "conclusion": state.upper() if done else None,
        "startedAt": at,
        "completedAt": at if done else None,
        "checkSuite": {
            "databaseId": suite,
            "app": {"databaseId": app},
            "workflowRun": workflow and {"event": event, "workflow": {"databaseId": workflow}},
        },
    }


def pull(head, *checks, state="OPEN", reviews=(), number=7):
    """PR `number` of kulmin/app at `head` as the watcher's GraphQL reads it, every check on its head on one
    page, which the fake gh pages as GitHub does."""
    rollup = {"id": f"SCR_{number}_{head}", "contexts": {"nodes": list(checks)}}
    return {
        "id": f"PR_{number}",
        "number": number,
        "title": "Does the thing",
        "state": state,
        "headRefOid": head,
        "mergeCommit": {"oid": "m" * 40} if state == "MERGED" else None,
        "commits": {"nodes": [{"commit": {"statusCheckRollup": rollup}}]},
        "reviews": {"nodes": list(reviews)},
    }


def verdict(said, head, review_id="PRR_1"):
    body = review(said, head)["body"]
    return {
        "id": review_id,
        "state": "COMMENTED",
        "body": body,
        "author": {"login": LOGIN},
        "commit": {"oid": head},
        "submittedAt": "2026-01-01T00:00:00Z",
    }


class Watched:
    """A project whose one repo, kulmin/app, project.toml marks watched, its PRs served by the fake gh."""

    def __init__(self, root, served):
        self.root, self.served, self.calls = root, served, served.with_name(f"{served.name}.calls")

    def serve(self, pulls):
        self.served.write_text(json.dumps({"login": LOGIN, "pulls": pulls}))

    def tick(self, pulls):
        """One tick of the watcher in this process, GitHub answering `pulls`: the PRs, or a failure."""
        self.serve(pulls)
        githubwatch._tick(self.root, dict(os.environ), 10.0)

    def polls(self):
        return self.calls.read_text().count("api graphql") if self.calls.exists() else 0


@pytest.fixture
def watched(project, fake_bin, tmp_path, monkeypatch, made):
    """The lab's project, its one repo watched: the watcher starts where the lab's lease is held."""
    build(project, tmp_path, fake_bin, monkeypatch, made / "lab")
    toml = project / "project.toml"
    toml.write_text(
        toml.read_text().replace('slug = "kulmin/app"\n', 'slug = "kulmin/app"\nwatch = true\n', 1)
    )
    write_script(fake_bin / "gh", "").write_text(FAKE_GH)
    monkeypatch.setenv("FAKE_GH", str(tmp_path / "gh.json"))
    return Watched(project, tmp_path / "gh.json")


@contextlib.contextmanager
def github_runs(root):
    """As a running `steward watch github` holds its lock, which `pr wait` reads."""
    with locks.locked(cache.monitors_dir(root) / "github.lock", top=safefiles.local_dir(root), cause="held"):
        yield


def test_watch_github_writes_each_transition_once_and_now_shows_the_pr_from_the_cache(watched, watching):
    watched.serve([pull(FIRST, check("test", "in_progress"))])
    watcher = watching("github", watched.root)
    assert [watcher.line(), watcher.line()] == ["START github -", f"HEAD app#7 {FIRST}"]
    watcher.quiet()
    watched.serve([pull(FIRST, check("test"), reviews=[verdict("CLEAN", FIRST)])])
    assert [watcher.line(), watcher.line()] == [
        f"REVIEW app#7 COMMENTED by {LOGIN} on {FIRST}: Gate verdict for {FIRST}: CLEAN",
        f"CI app#7 passed on {FIRST}",
    ]
    watcher.quiet()
    watcher.stop()
    calls = watched.calls.read_text()
    with contextlib.closing(cache.refresh(watched.root)) as connection:
        (taken,) = connection.execute("SELECT updated_at FROM prs").fetchone()
    # `now` as the snapshot is taken, and an hour later, long past its stale_at.
    shown = steward("now", cwd=watched.root, env={"STEWARD_CLOCK": taken}).stdout
    assert f"Open PRs\n  app#7  {FIRST}  CI passed  gate CLEAN  Does the thing\n" in shown, shown
    later = datetime.datetime.fromisoformat(taken) + datetime.timedelta(hours=1)
    shown = steward("now", cwd=watched.root, env={"STEWARD_CLOCK": later.isoformat()}).stdout
    line = f"app#7  {FIRST}  CI passed  gate CLEAN  stale, read 1h00m ago  Does the thing"
    assert f"Open PRs\n  {line}\n" in shown, shown
    assert watched.calls.read_text() == calls  # `now` called no gh
    # A rebuild empties the mirror; the transitions are read from the events, so none is written again.
    assert steward("cache", "rebuild", cwd=watched.root).returncode == 0
    rearmed = watching("github", watched.root)
    assert re.fullmatch(r"START github \w{26}", rearmed.line())
    rearmed.quiet()
    watched.serve([pull(SECOND, check("test", "failure"))])
    assert [rearmed.line(), rearmed.line()] == [
        f"HEAD app#7 {SECOND}",
        f"CI app#7 failed on {SECOND}. The checks: test (failure)",
    ]
    watched.serve([pull(SECOND, check("test", "failure"), state="MERGED")])
    assert rearmed.line() == f"MERGED app#7 as {'m' * 40}"
    rearmed.quiet()
    rearmed.stop()
    shown = steward("now", cwd=watched.root).stdout
    assert "Open PRs\n  none\n" in shown, shown


WAITS = {
    "CI passed": ([[pull(FIRST, check("test"))]], FIRST, 0, f"PASSED: PR #7 at {FIRST}"),
    "CI failed": (
        [[pull(FIRST, check("test", "failure"))]],
        FIRST,
        4,
        f"FAILED: PR #7 at {FIRST}: CI has not passed on the head. The checks: test (failure)",
    ),
    "the head moved": (
        [[pull(FIRST, check("test", "in_progress"))], [pull(SECOND)]],
        FIRST,
        5,
        f"MOVED: PR #7 at {FIRST}: the head moved. Its head: {SECOND}",
    ),
    "merged": ([[pull(FIRST)], [pull(FIRST, state="MERGED")]], FIRST, 6, "MERGED: PR #7"),
    "closed": ([[pull(FIRST)], [pull(FIRST, state="CLOSED")]], FIRST, 7, "CLOSED: PR #7"),
    "CI still running": (
        [[pull(FIRST, check("test", "in_progress"))]],
        FIRST,
        8,
        f"TIMEOUT: PR #7 at {FIRST}: CI has neither passed nor failed in 1s",
    ),
    "a head the watcher has not seen yet": (
        [[pull(FIRST, check("test"))]],
        SECOND,
        8,
        f"TIMEOUT: PR #7 at {SECOND}: CI has neither passed nor failed in 1s",
    ),
}


@pytest.mark.parametrize("case", WAITS)
def test_pr_wait_ends_on_each_outcome_with_its_own_exit_code_and_never_calls_github(watched, case):
    ticks, head, code, line = WAITS[case]
    for pulls in ticks:
        watched.tick(pulls)
    calls = watched.calls.read_text()
    with github_runs(watched.root):
        result = steward("pr", "wait", "7", "--head", head, "--timeout", "1s", cwd=watched.root)
    assert (result.returncode, result.stdout) == (code, f"{line}\n"), result.stderr
    assert watched.calls.read_text() == calls


def test_pr_wait_refuses_while_no_github_watcher_runs(watched):
    watched.tick([pull(FIRST, check("test"))])
    result = steward("pr", "wait", "7", "--head", FIRST, cwd=watched.root)
    refusal = (
        "steward pr wait: refused: `steward watch github` does not run on this host, so nothing would tell\n"
    )
    assert (result.returncode, result.stdout, result.stderr) == (1, "", refusal)


def test_pr_wait_takes_only_a_full_sha_as_its_head(watched):
    result = steward("pr", "wait", "7", "--head", FIRST[:7], cwd=watched.root)
    assert result.returncode == 2 and "not a commit's full SHA of 40 hex digits: aaaaaaa" in result.stderr


def at(seconds):
    """`seconds` before T0, as GitHub writes a time."""
    moment = datetime.datetime.fromisoformat(T0) - datetime.timedelta(seconds=seconds)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def seen(name, state="success", seconds=600):
    done = None if state in RUNNING else at(seconds)
    return {"name": name, "source": "app 1", "state": state, "started": done, "at": done}


# Each row: the checks the repo names, the checks on the head, and how CI on it reads at T0.
RULES = {
    "a named check not seen yet": (("test", "build"), [seen("test")], "pending", "build (not seen)"),
    "every named check passed, another still running": (
        ("test", "build"),
        [seen("test"), seen("build"), seen("lint", "in_progress")],
        "passed",
        None,
    ),
    "a check no list names failed": (
        ("test",),
        [seen("test"), seen("lint", "failure")],
        "failed",
        "lint (failure)",
    ),
    "no list, within the settle window": ((), [seen("test", seconds=30)], "pending", "checks_settle"),
    "no list, past the settle window": ((), [seen("test", seconds=61)], "passed", None),
    "no list, a late check appeared": (
        (),
        [seen("test", seconds=120), seen("late", "queued")],
        "pending",
        "late (queued)",
    ),
    "no list, the late check completed within the window": (
        (),
        [seen("test", seconds=120), seen("late", seconds=10)],
        "pending",
        "checks_settle",
    ),
    "no list, no check yet": ((), [], "pending", "no CI check has run on the head"),
}


@pytest.mark.parametrize("case", RULES)
def test_ci_passes_by_the_named_checks_or_once_every_check_seen_has_settled(case):
    named, checks, state, why = RULES[case]
    repo = config.Repo("app", "kulmin/app", "primary", "main", "", watch=True, checks=named, checks_settle=60)
    judged, said = ci.judge(checks, repo, datetime.datetime.fromisoformat(T0).timestamp())
    assert judged == state and (why is None) == (said == ()), said
    assert why is None or why in "".join(said), said


def test_a_rate_limited_poll_backs_off_twice_as_long_each_time_in_a_row_and_says_so(watched, capsys):
    primary, secondary = (
        "GraphQL: API rate limit exceeded",
        "HTTP 403: You have exceeded a secondary rate limit",
    )
    said = "steward watch github: GitHub limits the rate, so it waits {} s: gh api graphql -f failed. "
    said += "Gh said: {}\n"
    watched.tick(primary)
    assert (watched.polls(), capsys.readouterr().err) == (1, said.format(20, primary))
    watched.tick(primary)  # within the wait: no poll, and nothing more said
    assert (watched.polls(), capsys.readouterr().err) == (1, "")
    githubwatch._LIMITED["until"] = 0.0  # the wait passed
    watched.tick(secondary)
    assert (watched.polls(), capsys.readouterr().err) == (2, said.format(40, secondary))
    githubwatch._LIMITED["until"] = 0.0
    watched.tick([pull(FIRST)])
    watched.tick(primary)  # an answer between ends the run of limited ones
    assert (watched.polls(), capsys.readouterr().err) == (4, said.format(20, primary))


def test_a_rate_limited_read_of_checks_past_the_first_100_backs_off_as_a_limited_poll_does(watched, capsys):
    many = [check(f"test{each}") for each in range(100)]
    limited = "GraphQL: API rate limit exceeded"
    pulls = [pull(FIRST), pull(FIRST, *many, limited, number=8), pull(FIRST, *many, number=9)]
    said = "steward watch github: GitHub limits the rate, so it waits {} s: gh api graphql --paginate "
    said += f"failed. Gh said: {limited}\n"
    watched.tick(pulls)  # the poll, and PR #8's checks: PR #9's are not read
    assert (watched.polls(), capsys.readouterr().err) == (2, said.format(20))
    with contextlib.closing(cache.refresh(watched.root)) as connection:
        assert [number for (number,) in connection.execute("SELECT number FROM prs")] == [7]
    watched.tick(pulls)  # within the wait: no poll
    assert watched.polls() == 2
    # The wait passed: the poll answers, and PR #8's checks are limited in a row
    githubwatch._LIMITED["until"] = 0.0
    watched.tick(pulls)
    assert (watched.polls(), capsys.readouterr().err) == (4, said.format(40))


def test_the_latest_gate_verdict_counts_behind_100_later_reviews_and_now_withholds_a_secret_title(watched):
    later = [{**verdict("", "c" * 40, f"PRR_{each}"), "body": "Thanks."} for each in range(2, 102)]
    titled = {**pull(FIRST, check("test"), reviews=[verdict("CLEAN", FIRST), *later]), "title": GITHUB_TOKEN}
    watched.tick([titled])
    with contextlib.closing(cache.refresh(watched.root)) as connection:
        (taken,) = connection.execute("SELECT updated_at FROM prs").fetchone()
        shown = githubwatch.view(watched.root, connection, datetime.datetime.fromisoformat(taken))
    assert shown == [f"{WITHHELD}app#7  {FIRST}  CI passed  gate CLEAN  withheld"]


def test_a_pr_github_cannot_resolve_is_closed_and_said_once_while_the_others_update(watched, capsys):
    watched.tick([pull(FIRST, check("test", "in_progress")), pull(FIRST, number=9)])
    # GitHub no longer has PR #9, which it is asked for by number, and the read of PR #8's checks past the
    # first 100 fails.
    paged = pull(FIRST, *(check(f"test{each}") for each in range(100)), "HTTP 502: Bad Gateway", number=8)
    watched.tick([pull(SECOND, check("test")), paged])
    said = "steward watch github: skipped r0.p9. GitHub said: Could not resolve to a PullRequest with the "
    skipped = "steward watch github: skipped app#8: gh api graphql --paginate failed. Gh said: HTTP 502: Bad"
    assert capsys.readouterr().err == f"{said}number of 9.\n{skipped} Gateway\n"
    watched.tick([pull(SECOND, check("test"))])
    assert capsys.readouterr().err == ""
    with contextlib.closing(cache.refresh(watched.root)) as connection:
        history = githubwatch._history(connection)
        mirrored = connection.execute("SELECT number, head FROM prs").fetchall()
    assert (history[("app", 7)]["head"], history[("app", 9)]["ended"]) == (SECOND, "closed")
    assert [tuple(row) for row in mirrored] == [(7, SECOND)]


def rest(name, state="success", at=OLD, workflow=1, suite=1, event="pull_request", app=15368):
    """What `check` makes, as GitHub's REST API reports it: a check run names no workflow, the workflow run
    of its check suite does, and a status is listed apart."""
    if app is None:
        return {"context": name, "state": state, "created_at": at}
    done = state not in RUNNING
    run = {"name": name, "status": "completed" if done else state, "conclusion": state if done else None}
    run |= {"app": {"id": app}, "check_suite": {"id": suite}}
    return run | {"started_at": at, "completed_at": at if done else None}


LATER = "2026-01-02T00:00:00Z"  # a re-run's start, after OLD and long before the window ends
FAILED = "CI has not passed on the head. The checks: {} (failure)"
# The checks on the head, each as `check` takes it, and what both commands then say of CI at T0.
AGREED = {
    "passed": ([("test",)], "READY", 0),
    "failed": ([("test", "failure")], FAILED.format("test"), 4),
    "running": (
        [("test", "in_progress")],
        "CI has not passed on the head. The checks: test (in_progress)",
        8,
    ),
    "settling": ([("test", "success", at(10))], "checks_settle", 8),
    "a failed namesake in another workflow": (
        [("build", "failure", OLD, 1, 1), ("build", "success", LATER, 2, 2)],
        FAILED.format("build"),
        4,
    ),
    "a failed run, then the same workflow run again in a new suite, as a reopened PR's": (
        [("build", "failure", OLD, 1, 1), ("build", "success", LATER, 1, 2)],
        "READY",
        0,
    ),
    "a failed push run, then a pull_request run of the same workflow": (
        [("build", "failure", OLD, 1, 1, "push"), ("build", "success", LATER, 1, 2)],
        FAILED.format("build"),
        4,
    ),
    "a failed run of one app, then a namesake of another, neither an Actions run": (
        [("lint", "failure", OLD, None, 1, "", 1), ("lint", "success", LATER, None, 2, "", 2)],
        FAILED.format("lint"),
        4,
    ),
    "a passing status, listed before an older failed status of another context": (
        [("preview", "success", LATER, None, 1, "", None), ("deploy", "failure", OLD, None, 1, "", None)],
        FAILED.format("deploy"),
        4,
    ),
    "a re-run, listed before the attempt it supersedes": (
        [("build", "success", LATER), ("build", "failure", OLD)],
        "READY",
        0,
    ),
    "a failure past the first 100 checks": (
        [*((f"test{each}",) for each in range(100)), ("late", "failure")],
        FAILED.format("late"),
        4,
    ),
}


@pytest.mark.parametrize("case", AGREED)
def test_pr_ready_and_pr_wait_judge_ci_alike_from_gh_and_from_the_cache(lab, case):
    specs, said, code = AGREED[case]
    toml = lab.root / "project.toml"
    toml.write_text(toml.read_text().replace('slug = "kulmin/app"\n', 'slug = "kulmin/app"\nwatch = true\n'))
    env = {"STEWARD_CLOCK": T0}
    checks, listed = [check(*spec) for spec in specs], [rest(*spec) for spec in specs]
    workflows = [
        {"check_suite_id": each["checkSuite"]["databaseId"], "event": run["event"]}
        | {"workflow_id": run["workflow"]["databaseId"]}
        for each in checks
        if "checkSuite" in each and (run := each["checkSuite"]["workflowRun"])
    ]
    lab.served |= {
        "runs": [{"workflow_runs": workflows}],
        "check-runs": [{"check_runs": [each for each in listed if "name" in each]}],
        "statuses": [[each for each in listed if "context" in each]],
        "pulls": [pull(lab.head, *checks)],
    }
    direct = ready(lab, env)
    assert said in direct.stdout and direct.stdout.startswith("READY") == (code == 0), (
        direct.stdout + direct.stderr
    )
    githubwatch._tick(lab.root, {**os.environ, **env}, 10.0)
    with github_runs(lab.root):
        waited = steward("pr", "wait", "7", "--head", lab.head, "--timeout", "1s", cwd=lab.root, env=env)
    assert waited.returncode == code, waited.stdout + waited.stderr


# Each row: how the mirror stands beside GitHub, where `test` failed on the head: the head the watcher saw
# `test` pass on and when that check ran, the watcher's interval, the seconds after T0 both commands read at,
# whether the repo stays watched and whether the watcher runs; then `pr wait`'s exit code. `pr ready` blocks
# on GitHub's failed `test` in every row: the mirror is in the cache, which a lane may write (#450).
TRUSTED = {
    "a fresh snapshot of the head, as a lane may forge it": (None, OLD, 10, 0, True, True, 0),
    "a stale snapshot": (None, OLD, 10, 30, True, True, 8),
    "a snapshot within its settle window": (None, at(1), 60, 60, True, True, 8),
    "an unwatched repo": (None, OLD, 10, 0, False, True, 1),
    "no watcher": (None, OLD, 10, 0, True, False, 1),
    "an older head": ("c" * 40, OLD, 10, 0, True, True, 8),
}


@pytest.mark.parametrize("case", TRUSTED)
def test_pr_ready_reads_ci_from_github_and_pr_wait_trusts_only_a_fresh_mirror_of_the_head(lab, case):
    head, ran, interval, later, stays, runs, code = TRUSTED[case]
    toml = lab.root / "project.toml"
    watched = toml.read_text().replace('slug = "kulmin/app"\n', 'slug = "kulmin/app"\nwatch = true\n')
    toml.write_text(watched)
    lab.served |= {
        "check-runs": [{"check_runs": [rest("test", "failure")]}],
        "statuses": [[]],
        "pulls": [pull(head or lab.head, check("test", at=ran))],
    }
    lab.gh.write_text(json.dumps(lab.served))
    githubwatch._tick(lab.root, {**os.environ, "STEWARD_CLOCK": T0}, interval)
    if not stays:
        toml.write_text(watched.replace("watch = true\n", ""))
    env = {"STEWARD_CLOCK": at(-later)}
    with github_runs(lab.root) if runs else contextlib.nullcontext():
        result = ready(lab, env)
        waited = steward("pr", "wait", "7", "--head", lab.head, "--timeout", "1s", cwd=lab.root, env=env)
    assert result.stdout == f"BLOCKED: PR #7 at {lab.head}: {FAILED.format('test')}\n", (
        result.stdout + result.stderr
    )
    assert waited.returncode == code, waited.stdout + waited.stderr
