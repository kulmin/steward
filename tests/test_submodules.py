"""The submodules checked out in a lane's tree (`submodules.checked_out`): a gitlink path as the
filesystem reports it, a refusal that names what `modules` holds and what a lane chose only after steward's
step, and a check whose time is linear in a lane-written index."""

import hashlib
import os
import subprocess
import sys
import time

import pytest
from gitfixtures import RESTORE
from helpers import CHECKOUT, TIMEOUT
from lanefixtures import GIT_ENV, git
from plainfixtures import AS_STEP
from systemfixtures import needs

from steward import changes, lanetree, refusals, submodules


@pytest.mark.parametrize(
    ("gitlinks", "held"),
    [
        pytest.param(["ü.git", "deps/第三方.git"], None, id="names no rule compares"),
        pytest.param(["A", "a/b"], "(A)", id="under another in another case", marks=pytest.mark.folding),
        pytest.param(
            ["\u00e9", "e\u0301/b"],
            "(\u00e9)",
            id="under another in another normalization",
            marks=pytest.mark.folding,
        ),
    ],
)
def test_a_gitlink_path_is_clear_as_the_filesystem_reports_it(tmp_path, monkeypatch, request, gitlinks, held):
    # Uninitialised gitlinks, each an empty directory once the tree is made, its paths in index order. Only
    # the tree's filesystem says what a name reaches: one that folds case or Unicode normalization (macOS's,
    # or Linux casefold's) puts a/b in A, which then holds it.
    if held:
        request.getfixturevalue("folding")
    if "\u00e9" in gitlinks:
        needs("names apart by normal form")
    for name, value in GIT_ENV.items():
        monkeypatch.setenv(name, value)
    tree = """git init -q src/r && git -C src/r commit -q --allow-empty -m base
git -C src/r worktree add -q ../../t
for path; do git -C t update-index --add --cacheinfo "160000,$(git -C src/r rev-parse HEAD),$path"; done
for path; do mkdir -p "t/$path"; done
exec "$PYTHON" -c 'from pathlib import Path; from steward import submodules
tree = {"gitdir": str(Path("src/r/.git/worktrees/t").absolute()), "worktree": Path("t").absolute()}
submodules.checked_out(Path("src/r").absolute(), "lane_X", tree, "o/r")'"""
    env = {**os.environ, "PYTHON": sys.executable, "PYTHONPATH": str(CHECKOUT)}
    checked = subprocess.run(
        ["sh", "-ec", tree, "sh", *gitlinks],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        env=env,
        timeout=TIMEOUT,
    )
    if held is None:
        assert checked.returncode == 0, checked.stderr
    else:
        assert (
            "It holds: gitlink paths that are neither submodules steward checks nor readable, empty "
            f"directories {held}" in checked.stderr
        )


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads and searches any directory")
@pytest.mark.parametrize("shape", ["a directory", "a file"])
@pytest.mark.parametrize("what", ["tree", "git directory"])
def test_a_directory_git_cannot_read_refuses_naming_what_modules_holds_after_the_step(tmp_path, what, shape):
    # Whatever else refuses, the refusal names the submodules' git directories in `modules`, which the retire
    # removes with the git directory: so for a directory git cannot read in the tree or in the git directory
    # (#104), whose step keeps the lane. Their names a lane chose, one that reads as a step too, so they show
    # only after steward's step and its marker (#311). A file planted as `modules` is steward's own finding,
    # said before the marker, never after the path a lane chose (#314).
    worktree, gitdir = tmp_path / "tree", tmp_path / "gitdir"
    modules, at = gitdir / "modules", {"tree": worktree, "git directory": gitdir / "refs"}[what]
    if shape == "a file":
        gitdir.mkdir()
        modules.write_text("a file\n")
    else:
        (modules / AS_STEP).mkdir(parents=True)
    at.mkdir()
    at.chmod(0)
    try:
        with pytest.raises(refusals.Refusal) as refused:
            submodules.checked_out(tmp_path, "lane_X", {"worktree": worktree, "gitdir": gitdir}, "o/r")
    finally:
        at.chmod(0o700)
    top = worktree if what == "tree" else gitdir
    step = f"; make {top}{RESTORE}, then retire or resume the lane again"
    held = f"The directory: {at}. Also there: submodules' git directories in {modules} ({AS_STEP})"
    if shape == "a file":
        held = f"{modules} is not a directory. The directory: {at}"
    assert str(refused.value).endswith(f"searchable by you{step}. {held}"), refused.value


@pytest.mark.parametrize(
    "refusal",
    [
        "held",
        "in modules",
        "planted",
        "unlisted",
        "unseen",
        "held, modules planted",
        "unlisted, modules planted",
        "unseen, modules planted",
    ],
)
def test_a_submodule_refusal_names_what_a_lane_chose_only_after_stewards_step(tmp_path, monkeypatch, refusal):
    # A tree that holds a gitlink path that is no empty directory, or submodules' git directories, refuses
    # with steward's cause and whole step first, and only then, behind a fixed marker, the names a lane chose,
    # one that reads as a step too (#311): so too when git cannot list the tree, and when git cannot see all
    # of it (`Unseen`), which names them still (#314). So too what git says checking the work the step
    # deletes, which a line a lane writes in the shared repository's `shallow` makes read as a step, in
    # `git status` and `git rev-list` both (#314). A file planted as `modules` is steward's own cause, and
    # beside another its own finding, before the first marker, never after git's words or a lane's names.
    refusal, _, planted = refusal.partition(", ")
    for name, value in GIT_ENV.items():
        monkeypatch.setenv(name, value)
    repo, tree, origin = tmp_path / "src" / "r", tmp_path / "t", tmp_path / "origin.git"
    git("init", "--quiet", str(repo), cwd=tmp_path)
    git("commit", "--quiet", "--allow-empty", "-m", "base", cwd=repo)
    # so `lanework.work` reaches rev-list
    git("clone", "--quiet", "--bare", str(repo), str(origin), cwd=tmp_path)
    git("config", "remote.origin.url", "https://github.com/o/r.git", cwd=repo)
    git("config", "--global", f"url.{origin}.insteadOf", "https://github.com/o/r.git", cwd=tmp_path)
    git("worktree", "add", "--quiet", "--detach", str(tree), cwd=repo)
    gitdir = repo / ".git" / "worktrees" / "t"
    modules = gitdir / "modules"
    marker = ". Also there: " if refusal in ("unlisted", "unseen") else ". It holds: "
    if refusal in ("held", "unseen"):
        head = git("rev-parse", "HEAD", cwd=repo)
        git("update-index", "--add", "--cacheinfo", f"160000,{head},{AS_STEP}", cwd=tree)
        (tree / AS_STEP / "d").mkdir(parents=True)
        ends = (
            f"{marker}gitlink paths that are neither submodules steward checks nor readable, empty "
            f"directories ({AS_STEP})"
        )
    elif refusal == "planted":
        modules.write_text("a file\n")
        ends = (
            f"lane lane_X's worktree {tree} holds {modules}, which is not a directory, and steward does not "
            f"check submodules; inspect them and keep what you need; {lanetree.removal([modules])}; then "
            "retire or resume the lane again"
        )
    elif planted:  # nothing in `modules` to name
        ends = f"bad shallow line: {AS_STEP}"
    else:
        (modules / AS_STEP).mkdir(parents=True)
        ends = f"{marker}submodules' git directories in {modules} ({AS_STEP})"
    if refusal == "unlisted":  # an index extension git must understand to read it, and does not
        index = (gitdir / "index").read_bytes()[:-20] + b"\xe9abc" + bytes(4)
        (gitdir / "index").write_bytes(index + hashlib.sha1(index).digest())
    if refusal in ("held", "unlisted"):
        (repo / ".git" / "shallow").write_text(f"{AS_STEP}\n")
    if refusal == "unseen":
        git("update-ref", "refs/tags/HEAD", "HEAD", cwd=tree)  # of which git status warns
    if planted:
        modules.write_text("a file\n")
    with pytest.raises(refusals.Refusal) as refused:
        submodules.checked_out(repo, "lane_X", {"gitdir": str(gitdir), "worktree": tree}, "o/r")
    told = str(refused.value)
    first = min((told.find(m) for m in (". Git said: ", marker) if m in told), default=len(told))
    step = "then retire " + ("the lane" if refusal in ("held", "unlisted") else "or resume the lane again")
    step += f". {modules} is not a directory" if planted else ""
    assert told[:first].endswith(step) and AS_STEP not in told[:first] and told.endswith(ends), told
    assert (f"bad shallow line: {AS_STEP}" in told) == (refusal in ("held", "unlisted")), told
    assert isinstance(refused.value, changes.Unseen) == (refusal == "unseen"), told


def test_a_lane_written_index_costs_its_check_time_linear_in_it(tmp_path, monkeypatch):
    # A lane writes its index and its tree: 100 gitlinks under one chain a/a/…/a, nothing at them. A chain
    # four times as deep costs the coordinator's retire or resume about four times the time, never the
    # sixteen of a lookup of every prefix (161 s at 1,900 deep, on the walk that did). Both sizes are timed
    # on the same run, alternately, each at its fastest, so a slow or busy runner slows both alike.
    needs("paths past 1024 bytes")
    for name, value in GIT_ENV.items():
        monkeypatch.setenv(name, value)
    repo = tmp_path / "src" / "repo"
    git("init", "--quiet", str(repo), cwd=tmp_path)
    git("commit", "--quiet", "--allow-empty", "-m", "base", cwd=repo)
    head = git("rev-parse", "HEAD", cwd=repo)
    shallow, scale = 475, 4
    launches = {}
    for depth in (shallow, shallow * scale):
        tree, chain = tmp_path / f"tree{depth}", "/".join(["a"] * depth)
        git("worktree", "add", "--quiet", "--detach", str(tree), cwd=repo)
        subprocess.run(["mkdir", "-p", chain], cwd=tree, check=True)
        index = "".join(f"160000 {head}\t{chain}/x{i}\n" for i in range(100))
        subprocess.run(["git", "update-index", "--index-info"], cwd=tree, input=index, text=True, check=True)
        launches[depth] = {"gitdir": str(repo / ".git" / "worktrees" / tree.name), "worktree": tree}
    fastest = dict.fromkeys(launches, float("inf"))
    for _ in range(3):
        for depth, launch in launches.items():
            start = time.monotonic()
            with pytest.raises(refusals.Refused):
                submodules.checked_out(repo, "lane_X", launch, "o/r")
            fastest[depth] = min(fastest[depth], time.monotonic() - start)
    # Between linear (scale) and a lookup of every prefix (scale ** 2), so one change keeps both apart.
    assert fastest[shallow * scale] < scale**1.5 * fastest[shallow], fastest
