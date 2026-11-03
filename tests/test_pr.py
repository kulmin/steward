"""`steward pr ready` against a fake gh and a local origin (`lanefixtures`): READY, and a row per blocker."""

import json
import sys

import pytest
from helpers import steward, write_script
from lanefixtures import build, git

# The reads `pr ready` makes, served from $FAKE_GH: each paginated one as its pages, of which a call without
# --paginate gets the first alone. Any other call, such as a write, fails.
FAKE_GH = f"""#!{sys.executable}
import json, os, sys
args, served = sys.argv[1:], json.load(open(os.environ["FAKE_GH"]))
if args[:2] == ["pr", "view"]:
    print(json.dumps(served["view"]))
elif args == ["api", "user", "--jq", ".login"]:
    print(served["login"])
elif args[0] == "api" and "-X" not in args and "--method" not in args:
    path = next(arg for arg in args[1:] if not arg.startswith("-"))
    pages = served[path.split("?")[0].rsplit("/", 1)[-1]]
    for page in pages if "--paginate" in args else pages[:1]:
        print(json.dumps(page))
else:
    sys.exit(f"the fake gh serves no {{args}}")
"""
LOGIN = "steward-bot"
BODY = "Does the thing.\n\nNet **+3 / \N{MINUS SIGN}1** lines, no new files.\n\nCloses #12\n"


def review(verdict, head, login=LOGIN):
    return {
        "user": {"login": login},
        "commit_id": head,
        "body": f"Gate verdict for {head}: {verdict}\n\n## REAL",
    }


def threads(*resolved):
    connection = {"nodes": [{"isResolved": each} for each in resolved], "pageInfo": {}}
    return {"data": {"repository": {"pullRequest": {"reviewThreads": connection}}}}


def served(head):
    """GitHub ready to merge PR #7 at `head`: a later CLEAN on page 2 of the reviews overrides an earlier
    verdict, and a review after it that is no verdict does not; CI passed, every commit is verified and every
    thread, on two pages, resolved."""
    reply = {**review("", head), "body": "Thanks, fixed."}
    return {
        "view": {"headRefOid": head, "baseRefName": "main", "isDraft": False, "body": BODY},
        "login": LOGIN,
        "reviews": [[review("CHANGES REQUESTED", head)], [review("CLEAN", head), reply]],
        "check-runs": [{"check_runs": [{"name": "test", "status": "completed", "conclusion": "success"}]}],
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


def ready(lab):
    lab.gh.write_text(json.dumps(lab.served))
    return steward("pr", "ready", "7", cwd=lab.root)


def test_a_pr_whose_checks_all_pass_on_its_head_is_ready(lab):
    result = ready(lab)
    base = git("rev-parse", "main", cwd=lab.seed)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout == f"READY: PR #7 at {lab.head}, its base at {base}. The base: main\n"


def test_a_pr_behind_a_base_that_changed_only_other_paths_is_ready(lab):
    commit(lab, "main", "rm", "--quiet", ".steward/mcp.json")
    result = ready(lab)
    base = git("rev-parse", "main", cwd=lab.seed)
    assert result.returncode == 0 and f"its base at {base}." in result.stdout, result.stdout + result.stderr


def renamed(lab):
    """The PR renames README, which the base deletes."""
    commit(lab, "feature", "mv", "README", "README.md")
    commit(lab, "main", "rm", "--quiet", "README")


def moved(lab):
    """GitHub names a head that origin's PR ref is not."""
    lab.served = served("c" * 40)


BLOCKERS = {
    "a later verdict": (
        lambda lab: lab.served["reviews"][1].append(review("CHANGES REQUESTED", lab.head)),
        "the last gate verdict on the head is not CLEAN. "
        "It reads: Gate verdict for {head}: CHANGES REQUESTED",
    ),
    "another account's verdict": (
        lambda lab: lab.served.update(reviews=[[review("CLEAN", lab.head, login="someone-else")]]),
        "no gate verdict by the lanes' account is on the head. The account: steward-bot",
    ),
    "a verdict on an earlier head": (
        lambda lab: lab.served.update(reviews=[[review("CLEAN", "c" * 40)]]),
        "no gate verdict by the lanes' account is on the head. The account: steward-bot",
    ),
    "red CI": (
        lambda lab: lab.served["check-runs"].append(
            {"check_runs": [{"name": "lint", "status": "completed", "conclusion": "failure"}]}
        ),
        "CI has not passed on the head. The checks: lint (failure)",
    ),
    "no CI": (
        lambda lab: lab.served.update({"check-runs": [{"check_runs": []}]}),
        "no CI check has run on the head",
    ),
    "a shared path": (
        renamed,
        "the base and the PR both changed paths: update and gate it again. The paths: README",
    ),
    "a moved head": (
        moved,
        "the head moved while steward checked it: run it again. Origin's head: {head}",
    ),
    "an unresolved thread on page 2": (
        lambda lab: lab.served["graphql"].append(threads(False)),
        "1 review thread unresolved",
    ),
    "an unsigned commit": (
        lambda lab: lab.served["commits"].append(
            [{"sha": "d" * 40, "commit": {"verification": {"verified": False}}}]
        ),
        f"a commit is not verified. The commits: {'d' * 40}",
    ),
    "a draft": (lambda lab: lab.served["view"].update(isDraft=True), "the PR is a draft"),
    "no issue link": (
        lambda lab: lab.served["view"].update(body=BODY.replace("Closes #12", "About #12")),
        "the body links no issue: it needs a `Closes #N` or `Refs #N` line",
    ),
    "no net lines": (
        lambda lab: lab.served["view"].update(body=BODY.replace("Net", "About")),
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
