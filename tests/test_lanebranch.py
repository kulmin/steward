"""A lane branch's name (`startchecks.check_names`): a new branch is the project's prefix, steward/ unless
set, and lowercase words, a PR's branch is origin's and never a base, a refusal names what a lane or origin
chose only after its cause, and a lane starts on its branch whatever else has that short name."""

import argparse
import functools
import types

import plainfixtures
import pytest
from gitfixtures import NOT_A_LANE_BRANCH
from helpers import steward
from lanefixtures import git
from plainfixtures import AS_STEP, STEP, worktree_of
from systemfixtures import needs
from wording import GITHUB_TOKEN, WITHHELD

from steward import config, gitfetch, lanecmd, lanerecord, refusals, startchecks

# The fixtures of the plain lane tests
lab = plainfixtures.lab


IS_A_BASE = "is a base branch; a lane never works on one"


def names_lab(lab):
    """The names table's lab: on origin, trunk (the default_branch), TRUNK, HOTFIX, -x, stash, HEAD and a
    token, each a commit of its own and the head of PR #8, #10, #9, #12, #13, #14 and #15, and main's tip PR
    #11's head. The source clone fetches only trunk, so a ref a start writes or moves shows. In the source
    clone the ref refs/stash and the tag origin/stash at trunk's tip, and the branches stash, steward/kept
    and the token in upper case at main, behind origin's stash and trunk. Returns the source's refs and
    worktrees."""
    named = ((8, "trunk"), (10, "TRUNK"), (9, "HOTFIX"), (12, "-x"), (13, "stash"), (14, "HEAD"))
    needs("names apart by case", lab.tmp)
    for pr, name in (*named, (15, GITHUB_TOKEN)):
        tip = git("commit-tree", "main^{tree}", "-p", "main", "-m", name, cwd=lab.seed)
        git("push", "--quiet", "origin", f"{tip}:refs/heads/{name}", cwd=lab.seed)
        git("update-ref", f"refs/pull/{pr}/head", tip, cwd=lab.origin)
    git("update-ref", "refs/pull/11/head", "main", cwd=lab.origin)
    lab.configure()
    toml = lab.root / "project.toml"
    toml.write_text(
        toml.read_text().replace('slug = "kulmin/app"\n', 'slug = "kulmin/app"\ndefault_branch = "trunk"\n')
    )
    git("checkout", "--quiet", "-b", "elsewhere", cwd=lab.source)  # @{-1} is main
    git("fetch", "--quiet", "origin", "+refs/heads/trunk:refs/remotes/origin/trunk", cwd=lab.source)
    git("update-ref", "refs/stash", "refs/remotes/origin/trunk", cwd=lab.source)
    git("tag", "origin/stash", "refs/remotes/origin/trunk", cwd=lab.source)
    git("branch", "stash", "main", cwd=lab.source)
    git("branch", "steward/kept", "main", cwd=lab.source)
    git("branch", GITHUB_TOKEN.upper(), "main", cwd=lab.source)
    return git("for-each-ref", cwd=lab.source), git("worktree", "list", cwd=lab.source)


@pytest.mark.parametrize(
    ("args", "reason"),
    [
        # A base branch, in any case, whether --branch or a PR names it.
        pytest.param(("--pr", "11"), f"PR #11's branch {IS_A_BASE}. The branch: main", id="base-origin-head"),
        pytest.param(("--pr", "8"), f"PR #8's branch {IS_A_BASE}. The branch: trunk", id="base-default"),
        pytest.param(("--pr", "10"), f"PR #10's branch {IS_A_BASE}. The branch: TRUNK", id="base-any-case"),
        pytest.param(("--base", "steward/b", "--branch", "steward/b"), "is a base branch", id="base-option"),
        # A base or PR branch git rewrites or refuses, or an empty base.
        pytest.param(
            ("--base", "@{-1}"),
            "--base is not taken as given. The branch: @{-1}. Git reads it as: main",
            id="as-given-base",
        ),
        pytest.param(("--base", ""), "'' is not a valid branch name", id="empty-base"),
        # One git takes but the agent's input cannot carry, which the preamble would name (#193).
        pytest.param(
            ("--base", "ma" + chr(0x202E) + "in"), "--base holds U+202E at line 1, column 3", id="bidi-base"
        ),
        # Scrubbed as its bytes, before the escape's last digit could hide the token from its pattern (#110).
        pytest.param(
            ("--base", "\udce9" + GITHUB_TOKEN),
            "--base is not UTF-8. The branch: withheld",
            id="not-utf8-base-beside-a-token",
        ),
        # A withheld name leaves steward's reason, and what a lane branch is, in place.
        pytest.param(
            ("--branch", GITHUB_TOKEN),
            f"--branch {NOT_A_LANE_BRANCH}, at most 100 characters. The branch: withheld",
            id="a-token-branch",
        ),
        # And one that differs only in case from a local branch keeps that reason.
        pytest.param(
            ("--pr", "15"),
            f"steward lane start: {WITHHELD}PR #15's branch differs only in case or normalization from a "
            "local branch. The branch: withheld. The local branch: withheld\n",
            id="a-token-case-twin",
        ),
        pytest.param(("--pr", "12"), "'-x' is not a valid branch name", id="as-given-pr-branch"),
        # origin's branch HEAD: fetched to origin/HEAD, it would move origin/main, the symref's target.
        pytest.param(("--pr", "14"), "'HEAD' is not a valid branch name", id="as-given-pr-branch-head"),
        # A new branch outside the allowlist, matched whole (the pattern's edges: LANE_BRANCH's table below).
        pytest.param(("--branch", "steward/v1.0"), NOT_A_LANE_BRANCH, id="not-a-lane-branch"),
    ],
)
def test_a_lane_branch_outside_the_allowlist_or_a_base_is_refused(lab, args, reason):
    # A new branch (--branch) must be a lane branch, steward/ and lowercase words; a PR's branch is origin's,
    # and only a base or a name git rewrites is refused. A refused start writes nothing and moves no ref, not
    # even the PR branch's origin/<name>, which the lab never fetched.
    refs = names_lab(lab)
    result = lab.start("--kind", "author", *args)
    assert result.returncode == 1 and reason in result.stderr
    assert lab.events() == [] and lanerecord.records(lab.root) == {}
    assert (git("for-each-ref", cwd=lab.source), git("worktree", "list", cwd=lab.source)) == refs


@pytest.mark.parametrize(
    ("refusal", "told"),
    [
        pytest.param(
            "several-heads",
            "PR #9's head is the tip of several branches on origin, so its branch is unknown. "
            "The head: {pushed}. Its branches: {step}, {step}2",
            id="several-heads",
        ),
        pytest.param(
            "held",
            "the lane's branch is checked out in a worktree. The branch: {step}. The worktree: {tree}",
            id="held",
        ),
        pytest.param(
            "unpushed",
            "the local branch has commits that origin's branch lacks; it is left as is. The branch: {step}. "
            "Origin's branch: {step}",
            id="unpushed",
        ),
        pytest.param(
            "resumed-branch",
            "PR #9's branch is not the branch of the lane it resumes. The PR's branch: {step}. The lane's "
            "branch: feature",
            id="resumed-branch",
        ),
        pytest.param(
            "resumed-tip",
            "origin's branch of PR #9 has commits that the resumed lane's tip lacks. The branch: {step}. "
            "The tip: {main}",
            id="resumed-tip",
        ),
        pytest.param(
            "not-a-lane-branch",
            "--branch is not a new lane branch: {rule}. The branch: steward/{step}",
            id="not-a-lane-branch",
        ),
        pytest.param("not-utf8", "--base is not UTF-8. The branch: {step}\\xff", id="not-utf8"),
        pytest.param(
            "as-given",
            "--base is not taken as given. The branch: @{{-1}}. Git reads it as: {step}",
            id="as-given",
        ),
        pytest.param("base", "PR #9's branch " + IS_A_BASE + ". The branch: {step}", id="base"),
        pytest.param(
            "case-twin",
            "PR #9's branch differs only in case or normalization from a local branch. The branch: {step}. "
            "The local branch: {twin}",
            id="case-twin",
        ),
    ],
)
def test_a_refusal_with_no_step_names_what_a_lane_or_origin_chose_only_after_its_cause(lab, refusal, told):
    # A branch origin or a lane chose, or a worktree path `worktree list` reads from a registration a lane
    # writes, may read as a step: each refusal of the start's checks gives steward's whole cause first, and
    # that text only behind a fixed marker, though no step follows (#326).
    url, main = "https://github.com/kulmin/app.git", git("rev-parse", "main", cwd=lab.source)
    pushed = git("commit-tree", "main^{tree}", "-p", "main", "-m", "pr 9", cwd=lab.seed)
    git("push", "--quiet", "origin", f"{pushed}:refs/heads/{STEP}", cwd=lab.seed)
    git("update-ref", "refs/pull/9/head", pushed, cwd=lab.origin)
    repo = types.SimpleNamespace(default_branch="main")
    resumed = functools.partial(
        gitfetch.resolve_target, lab.source, repo, url, kind="author", pr=9, head=None, base=None, branch=STEP
    )

    def checked(origins=STEP, **args):
        """`startchecks.check_names` of a start with `args`, PR #9's by default, whose branch on origin is
        `origins`."""
        named = argparse.Namespace(**{"kind": "author", "pr": 9, "branch": None, "base": None, **args})
        startchecks.check_names(lab.source, repo, named, origins, config.DEFAULT_BRANCH_PREFIX)

    calls = {
        "several-heads": functools.partial(gitfetch.pr_branch, lab.source, url, 9),
        "held": functools.partial(gitfetch._local, lab.source, STEP, STEP, main),
        "unpushed": functools.partial(gitfetch._local, lab.source, STEP, STEP, main),
        "resumed-branch": functools.partial(resumed, adopt=("feature", main)),
        "resumed-tip": functools.partial(resumed, adopt=(STEP, main)),
        "not-a-lane-branch": functools.partial(checked, None, pr=None, branch=f"steward/{STEP}"),
        "not-utf8": functools.partial(checked, base=f"{STEP}\udcff"),
        "as-given": functools.partial(checked, base="@{-1}"),
        "base": functools.partial(checked, base=STEP),
        "case-twin": checked,
    }
    if refusal == "several-heads":
        git("push", "--quiet", "origin", f"{pushed}:refs/heads/{STEP}2", cwd=lab.seed)
    elif refusal == "held":
        git("worktree", "add", "--quiet", "-b", STEP, str(lab.tmp / AS_STEP), "main", cwd=lab.source)
    elif refusal == "unpushed":
        git(
            "branch",
            STEP,
            git("commit-tree", "main^{tree}", "-p", "main", "-m", "local", cwd=lab.source),
            cwd=lab.source,
        )
    elif refusal == "as-given":
        git("checkout", "--quiet", "-b", STEP, cwd=lab.source)
        git("checkout", "--quiet", "main", cwd=lab.source)
    elif refusal == "case-twin":
        git("branch", STEP.upper(), "main", cwd=lab.source)
    with pytest.raises(refusals.Refused) as refused:
        calls[refusal]()
    shown = told.format(
        step=STEP,
        twin=STEP.upper(),
        tree=lab.tmp / AS_STEP,
        pushed=pushed,
        main=main,
        rule=config.lane_branch(config.DEFAULT_BRANCH_PREFIX)[1],
    )
    assert lanecmd.recordable(*refusals.parts(refused.value)) == shown


@pytest.mark.parametrize(
    ("args", "branch"),
    [
        pytest.param(("--branch", "steward/kept"), "steward/kept", id="kept-beside-a-tag"),
        pytest.param(("--pr", "9"), "HOTFIX", id="pr-branch-any-name"),
        pytest.param(("--pr", "13"), "stash", id="pr-branch-beside-refs-stash"),
    ],
)
def test_a_lane_starts_on_its_branch_whatever_else_has_that_short_name(lab, args, branch):
    # Steward names the branch fully qualified, or where git reads only a branch name, so a ref or a tag of
    # the same short name never moves the lane: refs/stash beside the kept local branch stash, the tag
    # origin/stash beside origin's, and a tag steward/kept beside the kept branch steward/kept.
    names_lab(lab)
    git("tag", "steward/kept", "refs/remotes/origin/trunk", cwd=lab.source)
    lane = lab.started("--kind", "author", *args)
    worktree = worktree_of(lab, lane)
    tip = git("rev-parse", f"refs/heads/{branch if args[0] == '--pr' else 'trunk'}", cwd=lab.origin)
    assert git("branch", "--show-current", cwd=worktree) == branch
    assert git("rev-parse", "HEAD", cwd=worktree) == tip


@pytest.mark.parametrize(
    ("name", "allowed"),
    [
        # Every name an earlier round or gate found shadowing a ref, a file in .git or an object, or in real
        # use, that a pattern without its steward/ prefix would let through.
        *(
            pytest.param(name, False, id=name)
            for name in (
                *["main", "trunk", "feature", "s8-viewer", "fix-inbox-orca-consumer"],
                *["kulmin/steward-26-retire-retained", "fix-origin", "origin/main", "origin/x", "heads/main"],
                *["team/upstream/main", "orig_head", "head", "fetch_head", "origin", "fix-login", "refs"],
                *["patrick/fix-login", "heads", "headsup", "tags", "tagsfix", "v1", "remotes"],
                *["remotes/origin/feature", "heads/feature", "notes", "notes/commits", "team"],
                *["team/upstream", "origin-fix", "x/y", "stash", "bisect/bad", "bisect/good-0123abc"],
                *["rewritten/onto", "prefetch/remotes/origin/main", "original/refs/heads/main"],
                *["replace/0123456789abcdef0123456789abcdef01234567", "worktrees/lane_1/refs/bisect/bad"],
                *["main-worktree/refs/bisect/bad", "fix_head", "detached_head", "update-readme_head"],
                *["deadbeef", "cafe", "0123456789abcdef0123456789abcdef01234567", "shallow", "info/refs"],
                *["logs/refs/heads/x", "worktrees/foo", "main-worktree/foo", "config", "refs/later"],
                *["heads/later", "tags/later", "remotes/later", "team/upstream/later", "feature/x"],
                *["feature-x", "release", "steward", "xsteward/x"],
            )
        ),
        # The pattern's edges.
        pytest.param("steward/Fix", False, id="uppercase"),
        pytest.param("steward/v1.0", False, id="dot"),
        pytest.param("steward/-x", False, id="leading-joiner"),
        pytest.param("steward/x/", False, id="trailing-joiner"),
        pytest.param("steward/" + "a" * 93, False, id="101-characters"),
        pytest.param("steward/" + "a" * 92, True, id="100-characters"),
        pytest.param("steward/fix-53", True, id="dash"),
        pytest.param("steward/lane_01abc", True, id="underscore-as-steward-lane"),
        pytest.param("steward/team/fix", True, id="slash"),
    ],
)
def test_a_new_lane_branch_is_steward_and_lowercase_words_at_most_100_characters(name, allowed):
    assert bool(config.lane_branch(config.DEFAULT_BRANCH_PREFIX)[0].fullmatch(name)) is allowed


# An object id, as the gate found a 40-hex name to fail the checkout and leave its branch behind (#738)
OBJECT_ID = "0123456789abcdef0123456789abcdef01234567"


@pytest.mark.parametrize(
    ("prefix", "outside"), [("fix/", "steward/fix"), ("", OBJECT_ID)], ids=["custom-prefix", "no-prefix"]
)
def test_a_projects_branch_prefix_makes_retires_and_finds_its_lane_branches(lab, prefix, outside):
    # A project whose public names hold no tooling word sets its own prefix, or none (#738): a new lane's
    # branch is the prefix and its id, its retire removes its worktree, and a --branch under the prefix
    # finds the branch that lane left, while one outside it is refused, naming the rule, before anything is
    # made: no lane, no ref.
    lab.configure()
    toml = lab.root / "project.toml"
    toml.write_text(toml.read_text().replace("[lanes]\n", f'[lanes]\nbranch_prefix = "{prefix}"\n'))
    lane = lab.started("--kind", "author")
    branch = f"{prefix}{lane.lower()}"
    assert git("branch", "--show-current", cwd=worktree_of(lab, lane)) == branch
    lab.wait_unlocked(lane, "lane.exited")
    assert steward("lane", "retire", lane, cwd=lab.root).returncode == 0 and lab.status(lane) == "retired"
    again = lab.started("--kind", "author", "--branch", branch)
    assert git("branch", "--show-current", cwd=worktree_of(lab, again)) == branch
    made = lanerecord.records(lab.root), git("for-each-ref", cwd=lab.source)
    refused = lab.start("--kind", "author", "--branch", outside)
    rule = config.lane_branch(prefix)[1]
    assert refused.returncode == 1 and f"--branch is not a new lane branch: {rule}" in refused.stderr
    assert (lanerecord.records(lab.root), git("for-each-ref", cwd=lab.source)) == made


@pytest.mark.parametrize(
    ("name", "allowed"),
    [
        # What steward/ kept out (the table above) a branch's own first word now may hold: refused where git
        # reads it as an object id, a ref, a ref namespace, a file in .git or the remote
        *(
            pytest.param(name, False, id=name)
            for name in (
                *[OBJECT_ID, "deadbeef", "cafe", "head", "fetch_head", "fix_head", "refs", "refs/later"],
                *["heads/main", "tags/later", "remotes/origin/feature", "notes/commits", "stash"],
                *["bisect/bad", "rewritten/onto", "prefetch/remotes/origin/main", "original/refs/heads/main"],
                *["replace/0123456789abcdef0123456789abcdef01234567", "worktrees/foo", "main-worktree/foo"],
                *["logs/refs/heads/x", "info/refs", "config", "shallow", "objects/x", "hooks/x", "origin/x"],
            )
        ),
        # and allowed where it only begins like one
        *(
            pytest.param(name, True, id=name)
            for name in ("fix-login", "team/fix", "headsup", "tagsfix", "origin-fix", "cafe-x", "head-x")
        ),
    ],
)
def test_with_no_prefix_a_lane_branch_never_begins_with_a_word_git_reads_as_its_own(name, allowed):
    assert bool(config.lane_branch("")[0].fullmatch(name)) is allowed
