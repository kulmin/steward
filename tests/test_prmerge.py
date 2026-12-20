"""`steward pr merge` against a fake gh and a local origin (`prfixtures`): the squash pinned to the head, and
nothing merged for a merge record that fails a check, a PR `pr ready` blocks or one that changed since."""

import json
from pathlib import Path

import prfixtures
import pytest
from helpers import steward
from lanefixtures import git
from prfixtures import BODY, TITLE, linked
from wording import GITHUB_TOKEN

# The fixtures of the PR tests
lab = prfixtures.lab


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
