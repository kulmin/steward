"""A checked-out submodule's work (`submodules.checked_out`, `lanework.submodule_work`): a clean one
goes with the tree, and one that holds work keeps the tree, the refusal naming the submodule and its work."""

import os
import shlex
import subprocess
import sys
from pathlib import Path

import plainfixtures
import pytest
from helpers import steward
from lanefixtures import git
from plainfixtures import worktree_of
from systemfixtures import write_script

from steward import cli, lanerecord

# The fixtures of the plain lane tests
lab = plainfixtures.lab


# 200 open PRs on the submodule's GitHub repo, each a head and a merge ref at a commit on no branch
PULLS = """main=$(git -C "$SEED" rev-parse HEAD); n=1
while [ $n -le 200 ]; do
  printf 'commit refs/pull/%s/head\nmark :%s\ncommitter t <t@t> 0 +0000\ndata 0\nfrom %s\n' $n $n $main
  printf 'M 644 inline pr.txt\ndata 7\n%06d\n\n' $n
  printf 'commit refs/pull/%s/merge\ncommitter t <t@t> 0 +0000\ndata 0\nfrom %s\nmerge :%s\n\n' $n $main $n
  n=$((n + 1))
done | git -C "$SEED" fast-import --quiet
git -C "$SEED" push --quiet origin 'refs/pull/*:refs/pull/*'"""

# The submodule cloned again at depth 1, at the commit the tree records, once lib's main moved past it: the
# clone holds main's tip without its history, so no tip reaches the recorded commit (#470). By a file:// URL,
# as a clone by a local path ignores the depth.
SHALLOW = """git -C "$SEED" commit --quiet --allow-empty -m more
git -C "$SEED" push --quiet origin HEAD:main
rm -rf deps/lib "$(git rev-parse --git-dir)/modules/deps/lib" && mkdir deps/lib
git -c protocol.file.allow=always -c submodule.active=. -c "submodule.deps/lib.url=file://$REMOTE" \\
  submodule update --quiet --depth 1
test -s "$(git rev-parse --git-dir)/modules/deps/lib/shallow"
"""

# A commit of the lane's own in the submodule, which the tree records and pushes
MINE = (
    "git -C deps/lib commit --quiet --allow-empty -m mine && git commit --quiet -am mine"
    " && git push --quiet origin HEAD:refs/heads/mine"
)

# GitHub's compare API for lib's repo, from the local bare repo, each call logged: whether its default branch
# reaches a commit, or a 404 for a commit it lacks
FAKE_GH = """echo "$*" >> "$ASKED"
case "$2" in repos/kulmin/lib/compare/HEAD...*\\?per_page=1) ;; *) exit 2 ;; esac
commit=${2#repos/kulmin/lib/compare/HEAD...}; commit=${commit%%\\?*}
if ! git -C "$REMOTE" cat-file -e "$commit^{commit}" 2>/dev/null; then
  echo "gh: Not Found (HTTP 404)" >&2; exit 1
fi
status=diverged
git -C "$REMOTE" merge-base --is-ancestor "$commit" HEAD && status=behind
[ "$commit" = "$(git -C "$REMOTE" rev-parse HEAD)" ] && status=identical
printf '{"status": "%s"}\\n' "$status"
"""


# What a lane did in its submodule, and what of it a retire's refusal names
SUBMODULE = {
    # A filter its own config sets for every file, which no git of steward's runs
    "clean": (
        'echo "* filter=mark" > "$MARK.attributes"; '
        'git -C deps/lib config core.attributesFile "$MARK.attributes"; '
        'git -C deps/lib config filter.mark.clean "touch $MARK; cat"',
        None,
    ),
    # Its GitHub repo gained commits after the clone, which the submodule's git directory lacks, and a tag
    # on a commit of its own, which counts as pushed though the check never fetches its history
    "remote moved": (
        'git -C "$SEED" commit --quiet --allow-empty -m more; '
        'git -C "$SEED" tag later "$(git -C "$SEED" commit-tree -p HEAD -m later "HEAD^{tree}")"; '
        'git -C "$SEED" push --quiet origin HEAD:main later',
        None,
    ),
    "dirty": ("echo edit > deps/lib/lib.txt", "uncommitted changes"),
    "untracked": ("echo new > deps/lib/new.txt", "uncommitted changes"),
    "unpushed": (MINE, "1 commits not pushed"),
    "shallow": (SHALLOW, None),
    "shallow, recorded only its own": (f"{SHALLOW}\n{MINE}", "2 commits not pushed"),
    # The tree records a bump to lib's main: the HEAD reflog holds the commit it recorded before, which
    # lib's main reaches and no tip in the shallow clone does
    "shallow, bumped": (
        f"{SHALLOW}\ngit -C deps/lib checkout --quiet --detach main && git commit --quiet -am bump"
        " && git push --quiet origin HEAD:refs/heads/bump",
        None,
    ),
    # A file in its own gitlink path, which no `status` lists
    "nested gitlink": (
        "echo draft > deps/lib/vendor/x/irreplaceable.txt",
        "gitlink paths that are not empty directories",
    ),
    "many pull refs": (PULLS, None),
}


# On macOS only the removal takes another way, which a refusal never reaches and no clean row's state changes
@pytest.mark.parametrize(("system", "did"), [*(("linux", did) for did in SUBMODULE), ("darwin", "clean")])
def test_retire_removes_a_clean_checked_out_submodule_with_the_tree_and_keeps_one_that_holds_work(
    lab, monkeypatch, capsys, system, did
):
    # A lane whose setup checked out a submodule (#464): a clean one goes with the tree, its git directory in
    # the tree's with it, and nothing is left; one that holds work keeps the tree, the refusal naming the
    # submodule and what it holds. On macOS, which has no O_PATH, the removal takes its other way. The
    # submodule, at deps/lib on the PR branch, is at the tip of main of its own GitHub repo kulmin/lib, by a
    # URL relative to the app's, which the test HOME's git config sends to a local bare repo. It has a
    # submodule of its own at vendor/x, which the setup leaves uninitialised, an empty directory.
    work, held = SUBMODULE[did]
    remote, work_tree = lab.tmp / "lib.git", lab.tmp / "lib-seed"
    git("init", "--quiet", "--bare", "--initial-branch=main", str(remote), cwd=lab.tmp)
    rewrite = f"url.{remote.with_suffix('')}.insteadOf"
    git("config", "--global", rewrite, "https://github.com/kulmin/lib", cwd=lab.tmp)
    git("clone", "--quiet", str(remote), str(work_tree), cwd=lab.tmp)
    (work_tree / "lib.txt").write_text("lib\n")
    (work_tree / ".gitmodules").write_text('[submodule "x"]\n\tpath = vendor/x\n\turl = ../x.git\n')
    git("add", ".", cwd=work_tree)
    git("update-index", "--add", "--cacheinfo", f"160000,{'a' * 40},vendor/x", cwd=work_tree)
    git("commit", "--quiet", "-m", "lib", cwd=work_tree)
    # A release tag on a root commit no branch reaches, which the clone holds as its GitHub repo does; it
    # reaches no commit of main, so once main moves past the clone, only a fetch of its tip shows `lib` pushed
    released = git("commit-tree", "HEAD^{tree}", "-m", "release", cwd=work_tree).strip()
    git("tag", "--annotate", "-m", "v1", "v1", released, cwd=work_tree)
    git("push", "--quiet", "origin", "HEAD:main", "v1", cwd=work_tree)
    add = ("-c", "protocol.file.allow=always", "submodule", "add", "--quiet")
    git(*add, "../lib.git", "deps/lib", cwd=lab.seed)
    git("commit", "--quiet", "-m", "lib", cwd=lab.seed)
    git("push", "--quiet", "origin", "feature", "feature:refs/pull/7/head", cwd=lab.seed)
    # Checked out as a project's setup checks out a submodule it needs, with no write to the shared config,
    # which a Codex lane cannot make
    lab.set_behaviour("git -c protocol.file.allow=always -c submodule.active=. submodule update --quiet")
    lane = lab.started("--kind", "author", "--pr", "7")
    lab.wait_kind(lane, "lane.exited")
    worktree, gitdir = Path(worktree_of(lab, lane)), Path(lanerecord.record(lab.root, lane)["gitdir"])
    modules = gitdir / "modules" / "deps" / "lib"
    assert (worktree / "deps" / "lib" / ".git").is_file() and (modules / "HEAD").is_file()
    assert not any((worktree / "deps" / "lib" / "vendor" / "x").iterdir())
    marker, wants = lab.tmp / "filtered", lab.tmp / "wants"
    subprocess.run(
        ["sh", "-ec", work],
        cwd=worktree,
        check=True,
        env={**os.environ, "SEED": str(work_tree), "MARK": str(marker), "REMOTE": str(remote)},
    )
    calls = lab.tmp / "gh-calls"
    fake = FAKE_GH.replace("$REMOTE", shlex.quote(str(remote))).replace("$ASKED", shlex.quote(str(calls)))
    write_script(lab.bin / "gh", fake)
    shallow = (modules / "shallow").exists()
    # What the retire's fetch asks lib's repo for, as its pack-objects reads it
    hook = lab.tmp / "pack-objects"
    hook.write_text(f'#!/bin/sh\ntee -a "{wants}" | "$@"\n')
    hook.chmod(0o755)
    git("config", "--global", "uploadpack.packObjectsHook", str(hook), cwd=lab.tmp)
    if system == "darwin":
        monkeypatch.setattr(sys, "platform", "darwin")
        monkeypatch.delattr(os, "O_PATH", raising=False)
        monkeypatch.setattr(os, "O_NOFOLLOW_ANY", 0, raising=False)  # Linux has none; the paths are real
        monkeypatch.chdir(lab.root)
        code, stderr = cli.main(["lane", "retire", lane]), capsys.readouterr().err
    else:
        retired = steward("lane", "retire", lane, cwd=lab.root)
        code, stderr = retired.returncode, retired.stderr
    if held is None:
        assert code == 0, stderr
        assert not any(map(os.path.lexists, (worktree, gitdir))), "the retire left part of the tree"
        assert "lane.retired" in lab.kinds(lane)
    else:
        assert (
            code == 1
            and f"work in a submodule ({held})" in stderr
            and stderr.endswith(". The submodule: deps/lib\n")
        ), stderr
        assert "gitlink" not in held or ". The gitlink paths: vendor/x. " in stderr, stderr
        assert (worktree / "deps" / "lib" / ".git").is_file() and (modules / "HEAD").is_file()
    assert not marker.exists(), "a git of steward's ran a filter the submodule's config sets"
    # GitHub is asked only of a shallow clone, as a full one holds every branch's history
    assert shallow or not calls.exists(), calls.read_text()
    # Only its branches are fetched: no PR's commits, nor those of a tag the clone lacks
    lacked = git("for-each-ref", "--format=%(objectname)", "refs/pull", "refs/tags/later", cwd=remote).split()
    asked = wants.read_text() if wants.exists() else ""
    assert not any(oid in asked for oid in lacked), "the retire fetched commits of the repo's PRs or tags"
