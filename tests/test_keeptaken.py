"""What a lane saved on GitHub, taken over by the lane that resumes it once its worktree is gone
(`keep.taken`): a row for each promise DESIGN makes."""

import shutil
import subprocess
from pathlib import Path

import keepfixtures
import pytest
from helpers import steward
from keepfixtures import author, ref, told, work
from lanefixtures import git
from systemfixtures import write_script

from steward import blobs, lanerecord

# The fixture of the tests of saved work
lab = keepfixtures.lab

COMMITS = """
for each in gone mode moved edited f; do echo $each > $each; done; echo '*.log' > .gitignore
git add . && git commit -qm one; echo two > f; git commit -qam two
"""
REBASE = """
git checkout -q --detach HEAD~2; echo other > f; git add f; git commit -qm other; onto=$(git rev-parse HEAD)
git checkout -q -; ! git rebase -q $onto
"""
EDITS = """
echo changed > edited; rm gone; chmod +x mode; mv moved renamed; mkdir new; echo new > new/file
echo ignored > a.log
"""


@pytest.fixture(autouse=True)
def github(lab):
    """GitHub, as a save and a retire ask it."""
    write_script(lab.bin / "gh", 'case "$*" in *visibility) echo private ;; *) echo "[]" ;; esac')


def lost(lab, lane, tree, registration):
    """The lane's worktree is deleted, and what git keeps of it in the clone, its `registration`, too."""
    shutil.rmtree(tree)
    if registration:
        shutil.rmtree(lanerecord.owned(lab.root, lane)["gitdir"])


def shown(tree):
    """What `git status` shows with nothing staged, as a save keeps no index, and where HEAD is."""
    git("reset", "--quiet", cwd=tree)
    return git("status", "--porcelain", "--untracked-files=all", cwd=tree), git("rev-parse", "HEAD", cwd=tree)


def brief(lab, lane):
    return blobs.get(lab.root, lanerecord.owned(lab.root, lane)["brief"]).decode()


@pytest.mark.parametrize("registration", [True, False], ids=["and its registration", "tree alone"])
@pytest.mark.parametrize(("on", "rebase"), [("--pr", False), ("--issue", False), ("--pr", True)])
def test_a_resume_brings_back_what_a_lost_tree_held_until_its_work_is_pushed(
    lab, capsys, on, rebase, registration
):
    first, tree = author(lab, "\n".join(["set -e", COMMITS, REBASE if rebase else "", EDITS]), on, "7")
    (tree / "huge").write_bytes(bytes(5 * 2**20 + 1))
    assert "huge (over 5 MB" in told(lab, first, capsys)
    branch = lanerecord.owned(lab.root, first)["branch"]
    tip, saved = git("rev-parse", branch, cwd=lab.source), ref(lab, first)
    when = git("show", "--no-patch", "--format=%cI", saved, cwd=lab.origin)
    for left_out in ("huge", "a.log"):
        (tree / left_out).unlink()
    status, held = shown(tree), work(tree)
    assert (git("branch", "--show-current", cwd=tree) == "") == rebase
    lost(lab, first, tree, registration)

    lane = first
    for dies in (True, False):  # the lane that took it dies too, before a save of its own
        lane, tree = author(lab, "true", on, "7", "--resume", lane)
        assert (shown(tree), work(tree)) == (status, held)
        assert git("rev-parse", branch, cwd=lab.source) == tip
        assert git("branch", "--show-current", cwd=tree) == ("" if rebase else branch)
        said = brief(lab, lane)
        assert f"what lane {first} last saved on GitHub, at {when}: " in said
        assert "Its last save said: not saved on GitHub: huge (over 5 MB" in said
        assert (f"detached at {status[1]}" in said) == rebase
        if dies:
            lost(lab, lane, tree, registration)
    assert ref(lab, first) == saved

    assert told(lab, lane, capsys) == "" and ref(lab, lane)
    assert steward("lane", "retire", lane, cwd=lab.root).returncode == 1 and ref(lab, first) == saved
    does = f"git checkout -q -B {branch}; git add -A; git commit -qm all; git push -q origin {branch}"
    subprocess.run(["sh", "-ec", does], cwd=tree, check=True, capture_output=True)
    retired = steward("lane", "retire", lane, cwd=lab.root)
    assert retired.returncode == 0, retired.stderr
    assert git("for-each-ref", "refs/keep", cwd=lab.origin) == ""


def test_commits_made_since_the_last_save_are_on_the_branch(lab, capsys):
    lane, tree = author(lab, COMMITS + EDITS, "--issue", "3")
    told(lab, lane, capsys)
    status = shown(tree)
    git("commit", "--quiet", "--allow-empty", "-m", "since", cwd=tree)
    since = git("rev-parse", "HEAD", cwd=tree)
    lost(lab, lane, tree, False)
    lane, tree = author(lab, "true", "--issue", "3", "--resume", lane)
    assert shown(tree) == status and f"the branch is at {since}" in brief(lab, lane)
    assert git("rev-parse", lanerecord.owned(lab.root, lane)["branch"], cwd=tree) == since


@pytest.mark.parametrize(
    ("does", "says"),
    [
        ("nothing saved", "has no worktree here and no saved work on GitHub to take over"),
        ("pushed since", "has commits that the resumed lane's tip lacks"),
    ],
)
def test_a_resume_refuses_with_nothing_saved_or_less_than_origin_has(lab, capsys, does, says):
    lane, tree = author(lab, COMMITS, "--issue", "3")
    branch = lanerecord.owned(lab.root, lane)["branch"]
    if does == "pushed since":
        told(lab, lane, capsys)
        push = (
            f"git commit -q --allow-empty -m since; git push -q origin {branch}; git reset -q --hard HEAD~1"
        )
        subprocess.run(["sh", "-ec", push], cwd=tree, check=True, capture_output=True)
    lost(lab, lane, tree, True)
    refused = lab.start("--kind", "author", "--issue", "3", "--resume", lane)
    assert refused.returncode == 1 and says in refused.stderr, refused.stderr
    assert not lanerecord.owned(lab.root, lane).get("resumed_by")


@pytest.mark.parametrize("here", [True, False], ids=["retired", "another machine's"])
def test_a_retired_lanes_saved_work_is_taken_on_its_machine_and_on_another(lab, capsys, here):
    lane, tree = author(lab, COMMITS + EDITS, "--pr", "7")
    told(lab, lane, capsys)
    status, held = shown(tree), work(tree)
    held.pop("a.log")
    lost(lab, lane, tree, True)
    resume = ("--pr", "7", "--resume", lane)
    if not here:
        lanerecord.record_path(lab.root, lane).unlink()
        git("branch", "--quiet", "-D", "feature", cwd=lab.source)
        assert "has no launch record on this host" in lab.start("--kind", "author", *resume).stderr
    retired = steward("lane", "retire", lane, *(() if here else ("--by-hand",)), cwd=lab.root)
    assert retired.returncode == 0, retired.stderr
    _, tree = author(lab, "true", *resume)
    assert (shown(tree), work(Path(tree))) == (status, held)
