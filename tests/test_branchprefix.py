"""A project's lane-branch prefix (`[lanes] branch_prefix`, `config.lane_branch`, #738): a new lane's branch
is the prefix and its id, a `--branch` must start with it, and a redispatch keeps the branch its parked lane
started on."""

import os

import pytest
import resumefixtures
from helpers import steward
from lanefixtures import git, stop
from plainfixtures import worktree_of
from resumefixtures import vouched

from steward import blobs, config, lanerecord, lanes

# The fixtures of resume's tests, where a parked lane is redispatched
lab = resumefixtures.lab


def prefixed(lab, prefix):
    """The lab's project.toml with `prefix` as its lanes' branch prefix."""
    toml = lab.root / "project.toml"
    text = toml.read_text()
    assert "[lanes]\n" in text
    toml.write_text(text.replace("[lanes]\n", f'[lanes]\nbranch_prefix = "{prefix}"\n'))


def test_a_projects_branch_prefix_makes_retires_and_finds_its_lane_branches(lab):
    # A project whose public names hold no tooling word sets its own prefix: a new lane's branch is the
    # prefix and its id, its retire removes its worktree, and a --branch under the prefix finds the branch
    # that lane left, while one outside it is refused, naming the rule, before anything is made: no lane, no
    # ref.
    lab.configure()
    prefixed(lab, "fix/")
    lane = lab.started("--kind", "author")
    branch = f"fix/{lane.lower()}"
    assert git("branch", "--show-current", cwd=worktree_of(lab, lane)) == branch
    lab.wait_unlocked(lane, "lane.exited")
    assert steward("lane", "retire", lane, cwd=lab.root).returncode == 0 and lab.status(lane) == "retired"
    again = lab.started("--kind", "author", "--branch", branch)
    assert git("branch", "--show-current", cwd=worktree_of(lab, again)) == branch
    made = lanerecord.records(lab.root), git("for-each-ref", cwd=lab.source)
    refused = lab.start("--kind", "author", "--branch", "steward/fix")
    rule = config.lane_branch("fix/")[1]
    assert refused.returncode == 1 and f"--branch is not a new lane branch: {rule}" in refused.stderr
    assert (lanerecord.records(lab.root), git("for-each-ref", cwd=lab.source)) == made


@pytest.mark.parametrize(
    ("prefix", "blocker", "args", "told"),
    [
        # A tool's namespace git reads before a branch, as GitHub clones fetch refs/pull/
        pytest.param(
            "pull/",
            ("update-ref", "refs/pull/1/head", "main"),
            (),
            "The prefix: pull/. The ref: refs/pull/1/head",
            id="a-tools-namespace",
        ),
        # A branch at the prefix's directory: git makes no steward/<lane id> beside a branch steward
        pytest.param(
            "steward/",
            ("branch", "steward", "main"),
            (),
            "The prefix: steward/. The ref: refs/heads/steward",
            id="a-branch-at-the-prefixs-directory",
        ),
        # And one below a --branch, which git makes no branch at either
        pytest.param(
            "fix/",
            ("branch", "fix/x/y", "main"),
            ("--branch", "fix/x"),
            "The branch: fix/x. The ref: refs/heads/fix/x/y",
            id="a-branch-below-the-branch",
        ),
    ],
)
def test_a_lane_branch_without_room_in_the_repo_is_refused_naming_what_blocks_it(
    lab, prefix, blocker, args, told
):
    # Before anything is made: no lane, no record, no ref
    lab.configure()
    prefixed(lab, prefix)
    git(*blocker, cwd=lab.source)
    before = lanerecord.records(lab.root), git("for-each-ref", cwd=lab.source)
    refused = lab.start("--kind", "author", *args)
    assert refused.returncode == 1 and "the lane branch has no room in this repo" in refused.stderr
    assert told in refused.stderr
    assert (
        lab.events() == [] and (lanerecord.records(lab.root), git("for-each-ref", cwd=lab.source)) == before
    )


def test_a_redispatch_keeps_its_lanes_branch_after_the_project_changes_its_prefix(lab):
    # A lane parked on steward/parked, and the project's prefix fix/ since: the redispatched lane starts on
    # the branch the parked lane pushed, never refused for the prefix it started under.
    lane, branch = "lane_01PARKED", "steward/parked"
    tip = git("rev-parse", "main", cwd=lab.origin)
    git("push", "--quiet", "origin", f"{tip}:refs/heads/{branch}", cwd=lab.seed)
    environ = dict(os.environ)
    started = {"lane": lane, "kind": "author", "repo": "app", "backend": "plain", "branch": branch}
    started |= {"agent": "claude", "spec": blobs.put(lab.root, b"Carry on.\n")}
    lanes.append(lab.root, lane, "lane.started", started, environ, by="root")
    lanes.append(lab.root, lane, "lane.retired", {}, environ, by="root")
    lanes.append(lab.root, lane, "lane.parked", {"head": tip}, environ, by="root")
    vouched(lab.root, started)
    prefixed(lab, "fix/")
    try:
        redone = steward("lane", "redispatch", lane, cwd=lab.root)
        assert redone.returncode == 0, redone.stderr
        call = lab.wait(lambda: lab.call(1), what="the redispatched lane's agent")
        assert git("branch", "--show-current", cwd=call["cwd"]) == branch
        assert steward("lane", "retire", redone.stdout.strip(), cwd=lab.root).returncode == 0
    finally:
        stop(lab)
