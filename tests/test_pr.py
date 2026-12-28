"""`steward pr ready` against a fake gh and a local origin (`prfixtures`): READY, and a row per blocker; and
the forms of net lines a body states."""

import json
import zlib
from pathlib import Path

import prfixtures
import pytest
from helpers import steward
from lanefixtures import git
from prfixtures import BODY, NO_VERDICT, PASSED, check, commit, pull, ready, review, threads
from wording import GITHUB_TOKEN, WITHHELD

from steward import cli, github, pr

# The fixtures of the PR tests
lab = prfixtures.lab


def merged_main(lab):
    """The PR merged its base, whose own commit is unsigned, into its branch."""
    commit(lab, "main", "rm", "--quiet", ".steward/mcp.json")
    commit(lab, "feature", "merge", "--quiet", "--no-commit", "--no-ff", "main")
    lab.served["verification"] = {git("rev-parse", "main", cwd=lab.seed): {"verified": False}}


READY = {
    "as served": lambda lab: None,
    "an unsigned commit of the base merged in": merged_main,
    "CI by statuses alone": lambda lab: lab.served.update(pulls=[pull(lab.head, PASSED[1])]),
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
        lambda lab: lab.served.update(pulls=[pull(lab.head, *PASSED, check("lint", "failure"))]),
        "CI has not passed on the head. The checks: lint (failure)",
    ),
    "a pending status": (
        lambda lab: lab.served.update(pulls=[pull(lab.head, *PASSED, check("preview", "pending", app=None))]),
        "CI has not passed on the head. The checks: preview (pending)",
    ),
    "no CI": (
        lambda lab: lab.served.update(pulls=[pull(lab.head)]),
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
        lambda lab: lab.served.update(verification={lab.head: {"verified": False}}),
        "a commit is not verified. The commits: {head}",
    ),
    "a commit GitHub says nothing of": (
        lambda lab: lab.served.update(verification={lab.head: None}),
        "a commit is not verified. The commits: {head}",
    ),
    "more commits than GitHub lists": (
        lambda lab: lab.served.update(ahead=2),
        "GitHub lists 1 of the PR's 2 commits, so the rest go unchecked: "
        f"split a PR of more than {pr.COMMITS}, the most it lists",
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


def test_each_of_300_commits_is_checked(lab):
    git("checkout", "--quiet", "feature", cwd=lab.seed)
    tree, tips = git("rev-parse", "HEAD^{tree}", cwd=lab.seed), [lab.head]
    while len(tips) < 299:  # the first is all `feature` has ahead of `main`; `commit` adds the last
        tips.append(git("commit-tree", tree, "-p", tips[-1], "-m", "more", cwd=lab.seed))
    git("reset", "--quiet", "--hard", tips[-1], cwd=lab.seed)
    commit(lab, "feature", "rm", "--quiet", "README")
    signed = ready(lab)
    assert signed.returncode == 0, signed.stdout + signed.stderr
    lab.served["verification"] = {tips[270]: {"verified": False}}
    unsigned = ready(lab)
    blocked = f"BLOCKED: PR #7 at {lab.head}: a commit is not verified. The commits: {tips[270]}\n"
    assert (unsigned.returncode, unsigned.stdout) == (1, blocked), unsigned.stderr
    commit(lab, "main", "rm", "--quiet", "README")  # GitHub lists the files on the first of the pages alone
    shared = ready(lab)
    blocked = f"BLOCKED: PR #7 at {lab.head}: {BLOCKERS['a shared path'][1]}\n"
    assert (shared.returncode, shared.stdout) == (1, blocked), shared.stderr


def test_a_pr_whose_commits_github_does_not_list_in_time_is_refused_with_a_step(lab, monkeypatch, capsys):
    gh = github.gh
    monkeypatch.setattr(github, "gh", lambda *args: gh(*args, wait=0 if "/compare/" in args[-1] else None))
    lab.gh.write_text(json.dumps(lab.served))
    monkeypatch.chdir(lab.root)
    code, said = cli.main(["pr", "ready", "7"]), capsys.readouterr()
    step = "gave no answer in 0 s: run it again, or split the PR if it has thousands of commits\n"
    assert (code, said.out) == (1, "") and said.err.endswith(step), said.err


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


@pytest.mark.parametrize(
    ("failure", "withheld", "said"),
    [
        ("HTTP 502: Bad Gateway", "", "HTTP 502: Bad Gateway"),
        (f'{{"message": "Bad credentials:\\n{GITHUB_TOKEN}"}}', WITHHELD, "withheld"),
    ],
    ids=["text", "JSON with a token right after an escaped line break"],
)
def test_a_gh_read_that_fails_refuses_and_prints_no_ready(lab, failure, withheld, said):
    lab.served["graphql"][1] = failure  # after page 1, which gh has printed
    result = ready(lab)
    refusal = f"steward pr ready: {withheld}gh api graphql --paginate failed. Gh said: {said}\n"
    assert (result.returncode, result.stdout, result.stderr) == (1, "", refusal)


def test_pr_text_adds_no_line_and_a_secret_in_it_is_withheld(lab):
    # A check's name comes from the workflow file on the PR's head, which the PR's author writes.
    forged = f"READY: PR #7 at {lab.head}, its base at x. The base: main"
    lab.served["pulls"] = [pull(lab.head, *PASSED, check(f"lint\n{forged}", "failure"))]
    lab.served["view"]["body"] = f"{BODY}\nGenerated with {GITHUB_TOKEN}\n"
    result = ready(lab)
    blocked = f"BLOCKED: PR #7 at {lab.head}: "
    assert (result.returncode, result.stdout) == (
        1,
        f"{blocked}CI has not passed on the head. The checks: lint\\n{forged} (failure)\n"
        f"{WITHHELD}{blocked}the body has an attribution line. The line: withheld\n",
    ), result.stdout + result.stderr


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
