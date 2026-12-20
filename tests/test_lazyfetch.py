"""What a git of steward's fetches on its own (`gitrun.git`): a partial clone's lazy fetch, from origin
at steward's URL, so a lane at a commit its clone lacks objects of starts, retires and resumes (#144), and
no LFS content, so no host a committed `.lfsconfig` names is asked (#132)."""

import os
import shutil
import socket
import subprocess
from pathlib import Path

import plainfixtures
import pytest
from gitfixtures import APP
from helpers import steward
from lanefixtures import git
from plainfixtures import worktree_of

from steward import owngit

# The fixtures of the plain lane tests
lab = plainfixtures.lab


@pytest.mark.parametrize("partial", ["blob:none", "tree:0"])
def test_a_start_checks_out_and_retires_in_a_partial_clone_that_lacks_its_bases_objects(lab, partial):
    # The owner's own fetch brought main's new commit without its blobs or trees, and origin's main moved on
    # again, changing one file of a directory big enough that origin sends its tree as a delta against that
    # commit's, a base the source lacks: the start's fetch resolves it, and its checkout fetches what is
    # missing, from origin at steward's URL (#144), writing nothing into steward's own config, which a held
    # lock would refuse and DESIGN §2 keeps steward's.
    git("config", "uploadpack.allowFilter", "true", cwd=lab.origin)
    shutil.rmtree(lab.source)
    git("clone", "--quiet", f"--filter={partial}", f"file://{lab.origin}", str(lab.source), cwd=lab.tmp)
    git("remote", "set-url", "origin", APP, cwd=lab.source)
    git("checkout", "--quiet", "main", cwd=lab.seed)
    (lab.seed / "src").mkdir()
    for name in range(200):
        (lab.seed / "src" / str(name)).write_text(f"{name}\n")
    git("add", "src", cwd=lab.seed)
    git("commit", "--quiet", "-m", "src", cwd=lab.seed)
    git("push", "--quiet", "origin", "main", cwd=lab.seed)
    git("fetch", "--quiet", "origin", cwd=lab.source)
    assert "?" in git("rev-list", "--objects", "--missing=print", "origin/main", cwd=lab.source)
    (lab.seed / "src" / "0").write_text("new\n")
    git("commit", "--quiet", "-am", "new", cwd=lab.seed)
    git("push", "--quiet", "origin", "main", cwd=lab.seed)
    config = owngit.own_common(lab.source) / "config"
    own = config.read_bytes()
    lane = lab.started("--kind", "author")
    tree = Path(worktree_of(lab, lane))
    assert (tree / "src" / "0").read_text() == "new\n"
    assert config.read_bytes() == own
    lab.wait_kind(lane, "lane.exited")
    retired = steward("lane", "retire", lane, cwd=lab.root)
    assert retired.returncode == 0 and not tree.exists(), retired.stderr


@pytest.mark.parametrize("journey", ["retire", "gone", "resume"])
def test_a_lane_at_a_commit_its_own_fetch_brought_treeless_retires_and_resumes(either_lab, journey):
    # The lane's own fetch brought origin's next commit of its branch without its trees, as the shared
    # config's tree:0 filter asks, and HEAD moved there with no checkout, its index and tree already holding
    # that commit's files. It holds no work, so a retire removes it, its directory gone too, and a resume
    # takes it over, each fetching HEAD's trees from origin at steward's URL to see so (#144), writing nothing
    # into steward's own config.
    lab = either_lab
    git("config", "uploadpack.allowFilter", "true", cwd=lab.origin)
    shutil.rmtree(lab.source)
    git("clone", "--quiet", "--filter=tree:0", f"file://{lab.origin}", str(lab.source), cwd=lab.tmp)
    git("remote", "set-url", "origin", APP, cwd=lab.source)
    lab.set_behaviour("steward lane done --outcome succeeded --body done")
    paused = lab.started("--kind", "author", "--pr", "7")
    lab.wait_kind(paused, "lane.done")
    git("fetch", "--quiet", "origin", "feature", cwd=lab.seed)
    git("checkout", "--quiet", "--detach", "FETCH_HEAD", cwd=lab.seed)
    (lab.seed / "next").write_text("next\n")
    git("add", "next", cwd=lab.seed)
    git("commit", "--quiet", "-m", "next", cwd=lab.seed)
    git("push", "--quiet", "origin", "HEAD:feature", "HEAD:refs/pull/7/head", cwd=lab.seed)
    tree = Path(worktree_of(lab, paused))
    (tree / "next").write_text("next\n")
    git("add", "next", cwd=tree)
    git("fetch", "--quiet", "origin", cwd=tree)
    git("reset", "--quiet", "--soft", "origin/feature", cwd=tree)
    assert "?" in git("rev-list", "--objects", "--missing=print", "--no-walk", "HEAD", cwd=tree)
    config = owngit.own_common(lab.source) / "config"
    own = config.read_bytes()
    if journey == "gone":  # so only what its index stages is read, against HEAD's tree
        shutil.rmtree(tree)
    if journey != "resume":
        retired = steward("lane", "retire", paused, cwd=lab.root)
        assert retired.returncode == 0 and not tree.exists(), retired.stderr
    else:
        lane = lab.started("--kind", "author", "--pr", "7", "--resume", paused)
        tip = git("rev-parse", "feature", cwd=lab.origin)
        assert git("rev-parse", "HEAD", cwd=worktree_of(lab, lane)) == tip
    assert config.read_bytes() == own


def test_a_retire_whose_lazy_fetch_would_warn_refuses_for_the_work_alone(lab):
    # A blob:none source; the lane's own fetch brought a commit with a new .gitattributes without its blob,
    # and HEAD moved there with no checkout, so the tree lacks that file. git status reads its attributes from
    # the index, a blob the clone lacks, whose lazy fetch would say what origin's side says (a renamed repo's
    # redirect, here a hook's line): no part of the tree git cannot see. The retire refuses for the missing
    # file alone, its step to commit and push it or delete it (#144).
    git("config", "uploadpack.allowFilter", "true", cwd=lab.origin)
    shutil.rmtree(lab.source)
    git("clone", "--quiet", "--filter=blob:none", f"file://{lab.origin}", str(lab.source), cwd=lab.tmp)
    git("remote", "set-url", "origin", APP, cwd=lab.source)
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.exited")
    git("checkout", "--quiet", "main", cwd=lab.seed)
    (lab.seed / ".gitattributes").write_text("* text=auto\n")
    git("add", ".gitattributes", cwd=lab.seed)
    git("commit", "--quiet", "-m", "attributes", cwd=lab.seed)
    git("push", "--quiet", "origin", "main", cwd=lab.seed)
    tree = Path(worktree_of(lab, lane))
    git("fetch", "--quiet", "origin", cwd=tree)
    git("reset", "--quiet", "--soft", "origin/main", cwd=tree)
    assert "?" in git("rev-list", "--objects", "--missing=print", "--no-walk", "HEAD", cwd=tree)
    hook = lab.tmp / "warns"
    hook.write_text(
        '#!/bin/sh\necho "warning: redirecting to https://github.com/kulmin/renamed/" >&2\nexec "$@"\n'
    )
    hook.chmod(0o755)
    git("config", "--global", "uploadpack.packObjectsHook", str(hook), cwd=lab.tmp)
    retired = steward("lane", "retire", lane, cwd=lab.root)
    assert retired.returncode == 1 and tree.exists()
    assert " there (uncommitted changes); keep " in retired.stderr, retired.stderr


def test_a_clean_lane_at_a_commit_whose_links_blob_it_lacks_retires(lab):
    # A blob:none source; origin's main gains a symlink, which the lane wrote by hand, and the lane's own
    # fetch, a restore of its index from that commit and a soft reset moved HEAD there, reading no blob, so
    # the clone lacks the link's, which git status compares the link to. It holds no work, so a retire removes
    # it, as a full clone's does, fetching that blob from origin at steward's URL (#144).
    git("config", "uploadpack.allowFilter", "true", cwd=lab.origin)
    shutil.rmtree(lab.source)
    git("clone", "--quiet", "--filter=blob:none", f"file://{lab.origin}", str(lab.source), cwd=lab.tmp)
    git("remote", "set-url", "origin", APP, cwd=lab.source)
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.exited")
    git("checkout", "--quiet", "main", cwd=lab.seed)
    os.symlink("target", lab.seed / "link")
    git("add", "link", cwd=lab.seed)
    git("commit", "--quiet", "-m", "link", cwd=lab.seed)
    git("push", "--quiet", "origin", "main", cwd=lab.seed)
    tree = Path(worktree_of(lab, lane))
    os.symlink("target", tree / "link")
    git("fetch", "--quiet", "origin", cwd=tree)
    git("restore", "--staged", "--source=origin/main", "--", ".", cwd=tree)
    git("reset", "--quiet", "--soft", "origin/main", cwd=tree)
    missing = git("rev-list", "--objects", "--missing=print", "--no-walk", "HEAD", cwd=tree).split()
    assert "?" + git("rev-parse", "HEAD:link", cwd=tree) in missing
    retired = steward("lane", "retire", lane, cwd=lab.root)
    assert retired.returncode == 0 and not tree.exists(), retired.stderr


@pytest.mark.skipif(shutil.which("git-lfs") is None, reason="needs git-lfs")
def test_an_lfs_repo_starts_with_pointers_its_lane_fetches_and_no_filtered_file_counts_as_work(lab):
    # The owner's git-lfs still runs in steward's git, which fetches no content: a start checks out a tracked
    # file's pointer, which the lane's setup replaces with its content, and a retire counts a stat-dirty
    # tracked file as no uncommitted work.
    git("lfs", "install", "--skip-repo", cwd=lab.tmp)
    git("lfs", "track", "*.bin", cwd=lab.seed)
    content = os.urandom(1000)
    (lab.seed / "big.bin").write_bytes(content)
    git("add", ".gitattributes", "big.bin", cwd=lab.seed)
    git("commit", "--quiet", "-m", "lfs", cwd=lab.seed)
    git("lfs", "push", "origin", "feature", cwd=lab.seed)
    git("push", "--quiet", "origin", "feature:main", "feature", "feature:refs/pull/7/head", cwd=lab.seed)
    lab.set_behaviour("grep -q git-lfs.github.com/spec big.bin && git lfs pull")
    lane = lab.started("--kind", "author")
    worktree = Path(worktree_of(lab, lane))
    lab.wait_kind(lane, "lane.exited")
    assert (worktree / "big.bin").read_bytes() == content
    os.utime(worktree / "big.bin", ns=(1, 1))  # same size, other stat: git must filter it to compare
    result = steward("lane", "retire", lane, cwd=lab.root)
    assert result.returncode == 0, result.stderr
    assert not worktree.exists()


@pytest.mark.skipif(shutil.which("git-lfs") is None, reason="needs git-lfs")
def test_a_start_asks_no_host_a_committed_lfsconfig_names_and_leaves_pointers(lab):
    # A commit's `.lfsconfig` names the LFS host of the trees that check it out, and a lane may commit one:
    # steward's own checkout of that commit, as the owner, fetches no content, so it asks no host at all,
    # neither the one that file names nor origin (#132). That host refuses every connection, so asking it
    # fails the checkout.
    git("lfs", "install", "--skip-repo", cwd=lab.tmp)
    with socket.socket() as host:  # bound, never listening
        host.bind(("127.0.0.1", 0))
        lfsconfig = f"git config -f .lfsconfig lfs.url http://127.0.0.1:{host.getsockname()[1]}/lfs"
        commit = (
            "git lfs track '*.bin' && head -c 1000 /dev/urandom > big.bin && git add -A && "
            f"git commit -qm lfs && {lfsconfig} && git add .lfsconfig && git commit -qm lfsconfig"
        )
        subprocess.run(commit, shell=True, cwd=lab.seed, check=True, capture_output=True)
        # Without git-lfs's pre-push hook, which asks the host the `.lfsconfig` names.
        no_hook = ("-c", "core.hooksPath=/dev/null")
        git(*no_hook, "push", "--quiet", "origin", "feature", "feature:refs/pull/7/head", cwd=lab.seed)
        lane = lab.started("--kind", "author", "--pr", "7")
        assert Path(worktree_of(lab, lane), "big.bin").read_bytes().startswith(b"version https://git-lfs")
