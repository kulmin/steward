"""What a lane saved on GitHub, taken over by the lane that resumes it once its worktree is gone
(`keep.taken`): a row for each promise DESIGN makes."""

import shutil
import subprocess

import keepfixtures
import pytest
from helpers import steward
from keepfixtures import author, ref, told, work
from lanefixtures import CHOSEN, git
from systemfixtures import write_script

from steward import blobs, cli, gitrun, lanerecord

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
BISECT = "git bisect start HEAD HEAD~2"
EDITS = """
echo changed > edited; rm gone; chmod +x mode; mv moved renamed; mkdir new; echo new > new/file
echo ignored > a.log; echo forced > b.log; git add -f b.log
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
    """What `git status` shows, and where HEAD is."""
    return git("status", "--porcelain", "--untracked-files=all", cwd=tree), git("rev-parse", "HEAD", cwd=tree)


def unstaged(tree):
    """The same once nothing is staged and git knows of each new file, as a resume leaves them."""
    git("reset", "--quiet", cwd=tree)
    new = git("ls-files", "--others", "--exclude-standard", cwd=tree).splitlines()
    git("add", "--intent-to-add", "--force", "--", *new, "b.log", cwd=tree)  # though ignored, as it was added
    return shown(tree)


def brief(lab, lane):
    return blobs.get(lab.root, lanerecord.owned(lab.root, lane)["brief"]).decode()


@pytest.mark.parametrize("registration", [True, False], ids=["and its registration", "tree alone"])
@pytest.mark.parametrize(
    ("on", "amid"),
    [("--pr", ""), ("--issue", ""), ("--pr", REBASE), ("--issue", BISECT)],
    ids=["pr", "issue", "pr, rebase", "issue, bisect"],
)
def test_a_resume_brings_back_what_a_lost_tree_held_until_its_work_is_pushed(
    lab, capsys, on, amid, registration
):
    first, tree = author(lab, "\n".join(["set -e", COMMITS, amid, EDITS]), on, "7")
    (tree / "huge").write_bytes(bytes(5 * 2**20 + 1))
    assert "huge (over 5 MB" in told(lab, first, capsys)
    branch = lanerecord.owned(lab.root, first)["branch"]
    tip, saved = git("rev-parse", branch, cwd=lab.source), ref(lab, first)
    when = git("show", "--no-patch", "--format=%cI", saved, cwd=lab.origin)
    for left_out in ("huge", "a.log"):
        (tree / left_out).unlink()
    status, held = unstaged(tree), work(tree)
    assert (git("branch", "--show-current", cwd=tree) == "") == bool(amid)
    lost(lab, first, tree, registration)

    lane = first
    for dies in (True, False):  # the lane that took it dies too, before a save of its own
        lane, tree = author(lab, "true", on, "7", "--resume", lane)
        assert (shown(tree), work(tree)) == (status, held)
        assert git("rev-parse", branch, cwd=lab.source) == tip
        assert git("branch", "--show-current", cwd=tree) == ("" if amid else branch)
        said = brief(lab, lane)
        assert f"what lane {first} last saved on GitHub, at {when}: " in said
        assert "Its last save said: not saved on GitHub: huge (over 5 MB" in said
        assert (f"detached at {status[1]}" in said) == bool(amid)
        if dies:
            lost(lab, lane, tree, registration)
    assert ref(lab, first) == saved

    assert steward("lane", "retire", lane, cwd=lab.root).returncode == 1 and ref(lab, first) == saved
    does = f"git checkout -q -B {branch}; git add -A; git commit -qm all; git push -q origin {branch}"
    subprocess.run(["sh", "-ec", does], cwd=tree, check=True, capture_output=True)
    git("update-ref", "refs/pull/7/head", f"refs/heads/{branch}", cwd=lab.origin)
    # With all of it pushed, its first save still replaces what it took, so a resume brings back nothing older
    assert told(lab, lane, capsys) == "" and ref(lab, lane)
    status = shown(tree)
    lost(lab, lane, tree, registration)
    lane, tree = author(lab, "true", on, "7", "--resume", lane)
    assert shown(tree) == status and git("branch", "--show-current", cwd=tree) == branch
    retired = steward("lane", "retire", lane, cwd=lab.root)
    assert retired.returncode == 0, retired.stderr
    assert git("for-each-ref", "refs/keep", cwd=lab.origin) == ""


@pytest.mark.parametrize(("given", "base"), [((), "release"), (("--base", "main"), "main")])
def test_commits_made_since_the_last_save_are_on_the_branch_and_its_base_stays(lab, capsys, given, base):
    git("branch", "release", "main", cwd=lab.origin)
    lane, tree = author(lab, COMMITS + EDITS, "--issue", "3", "--base", "release")
    told(lab, lane, capsys)
    (tree / "a.log").unlink()
    status = unstaged(tree)
    git("commit", "--quiet", "--allow-empty", "-m", "since", cwd=tree)
    since = git("rev-parse", "HEAD", cwd=tree)
    lost(lab, lane, tree, False)
    lane, tree = author(lab, "true", "--issue", "3", *given, "--resume", lane)
    said = brief(lab, lane)
    assert shown(tree) == status and f"the branch's tip, {since}" in said and f"from origin/{base}" in said
    assert git("rev-parse", lanerecord.owned(lab.root, lane)["branch"], cwd=tree) == since


def test_a_raw_file_under_an_lfs_rule_stops_no_resume(lab, capsys):
    # With git-lfs set up, whose pointer such a file should have been, git calls it changed in every checkout.
    git("config", "--global", "filter.lfs.clean", "echo pointer", cwd=lab.tmp)
    commits = """
    echo '*.bin filter=lfs' > .gitattributes; echo raw > a.bin
    git -c filter.lfs.clean=cat add .; git -c filter.lfs.clean=cat commit -qm raw; echo new > new
    """
    lane, tree = author(lab, commits, "--issue", "3")
    told(lab, lane, capsys)
    lost(lab, lane, tree, False)
    _, tree = author(lab, "true", "--issue", "3", "--resume", lane)
    assert (tree / "new").read_text() == "new\n" and git("show", "HEAD:a.bin", cwd=tree) == "raw"


@pytest.mark.parametrize(
    ("does", "says"),
    [
        ("nothing saved", "has no worktree here and no saved work on GitHub to take over"),
        ("pushed since", "has commits that the resumed lane's tip lacks"),
        (
            "another machine's",
            "`git fetch origin refs/keep/{lane} && git switch -C <branch> FETCH_HEAD`, then `",
        ),
    ],
)
def test_a_resume_refuses_what_it_cannot_take_over_whole(lab, capsys, does, says):
    lane, tree = author(lab, COMMITS, "--issue", "3")
    branch = lanerecord.owned(lab.root, lane)["branch"]
    if does != "nothing saved":
        told(lab, lane, capsys)
    if does == "pushed since":
        push = (
            f"git commit -q --allow-empty -m since; git push -q origin {branch}; git reset -q --hard HEAD~1"
        )
        subprocess.run(["sh", "-ec", push], cwd=tree, check=True, capture_output=True)
    lost(lab, lane, tree, True)
    if does == "another machine's":
        lanerecord.record_path(lab.root, lane).unlink()
    refused = lab.start("--kind", "author", "--issue", "3", "--resume", lane)
    assert refused.returncode == 1 and says.format(lane=lane) in refused.stderr, refused.stderr
    assert not (lanerecord.record(lab.root, lane) or {}).get("resumed_by")


def test_saved_work_outlives_a_start_cut_off_before_it_filled_the_tree(lab, capsys, monkeypatch):
    # Also of a lane retired since, its tree lost: what it had not committed is on GitHub alone.
    first, tree = author(lab, "echo draft > draft", "--pr", "7")
    told(lab, first, capsys)
    saved = ref(lab, first)
    lost(lab, first, tree, True)
    assert steward("lane", "retire", first, cwd=lab.root).returncode == 0
    called = gitrun.git

    def cut_off(*args, **how):
        if args[0] == "read-tree":
            raise KeyboardInterrupt
        return called(*args, **how)

    resume = ("--pr", "7", "--resume", first)
    (lab.tmp / "spec.md").write_text("Do the thing.")
    with monkeypatch.context() as patched, pytest.raises(KeyboardInterrupt):
        patched.setattr(gitrun, "git", cut_off)
        patched.chdir(lab.root)
        cli.main(["lane", "start", *CHOSEN, "--kind", "author", *resume, "--spec", str(lab.tmp / "spec.md")])
    (second,) = set(lanerecord.records(lab.root)) - {first}
    assert steward("lane", "retire", second, cwd=lab.root).returncode == 0 and ref(lab, first) == saved
    _, tree = author(lab, "true", *resume)
    assert (tree / "draft").read_text() == "draft\n"


def test_only_a_lane_that_took_work_over_and_is_there_keeps_a_second_one_off_its_branch(lab, capsys):
    # Both worktrees are off the branch's tip, so git would let another lane have the branch.
    did = COMMITS + "git push -q origin HEAD; git checkout -q --detach HEAD~1; echo new > new"
    first, tree = author(lab, did, "--pr", "7")
    git("update-ref", "refs/pull/7/head", "refs/heads/feature", cwd=lab.origin)
    told(lab, first, capsys)
    beside, _ = author(lab, "true", "--pr", "7")
    assert steward("lane", "retire", beside, cwd=lab.root).returncode == 0
    lost(lab, first, tree, False)
    second, tree = author(lab, "true", "--pr", "7", "--resume", first)
    says = f"lane {second} is on this branch"
    for more in ((), ("--resume", first)):
        refused = lab.start("--kind", "author", "--pr", "7", *more)
        assert refused.returncode == 1 and says in refused.stderr, refused.stderr
        lanerecord.update_record(lab.root, first, resumed_by=None)  # as until the second one's agent runs
    lost(lab, second, tree, True)
    author(lab, "true", "--pr", "7")
