"""The commits a retire counts as a lane's work (`lanework.work`): those only refs private to its tree,
an own ref git never reads or a symref from its resumed branch hold, never those a ref or config the lane
wrote saves, a gate's head origin holds only as the PR's, and against every tip origin holds."""

import os
import re
import subprocess
from pathlib import Path

import plainfixtures
import pytest
from gitfixtures import ref_format
from helpers import CHECKOUT, TIMEOUT, steward
from lanefixtures import git
from plainfixtures import worktree_of

from steward import lanerecord

# The fixtures of the plain lane tests
lab = plainfixtures.lab


MINE = '"$(git commit-tree -m mine HEAD^{tree} -p HEAD)"'
OWN = "1 commits not pushed that only the worktree's own refs and reflogs hold)"
DETACHED_COMMIT = "git checkout --quiet --detach && git commit --quiet --allow-empty -m mine"


@pytest.mark.parametrize(
    ("work", "refused"),
    [
        (f"git update-ref refs/worktree/kept {MINE}", OWN),
        (f"git update-ref refs/bisect/bad {MINE}", OWN),
        (f"git update-ref refs/rewritten/kept {MINE}", OWN),
        (f"{DETACHED_COMMIT} && git checkout --quiet -", OWN),
        (
            f"git update-ref --create-reflog refs/worktree/kept {MINE} && "
            "git update-ref refs/worktree/kept HEAD",
            OWN,
        ),
        (
            f"git update-ref refs/worktree/kept {MINE} && git -c core.logAllRefUpdates=false symbolic-ref "
            'refs/heads/forged "worktrees/$(basename "$(git rev-parse --git-dir)")/refs/worktree/kept"',
            OWN,
        ),
        (DETACHED_COMMIT, "1 commits not pushed, at HEAD {head})"),
        (
            'mkdir -p "$(git rev-parse --git-dir)/refs/worktree" && '
            f'echo {MINE} > "$(git rev-parse --git-dir)/refs/worktree/bad..name"',
            "commits steward could not check (git rev-list --no-walk --single-worktree --all --reflog ",
        ),
        (
            f"{DETACHED_COMMIT} && git push --quiet origin HEAD:refs/heads/mine && "
            "git update-ref -d refs/remotes/origin/mine && git checkout --quiet -",
            None,
        ),
        (
            "git commit --quiet --allow-empty -m mine && "
            "git commit --quiet --amend --allow-empty -m amended && git push --quiet origin HEAD",
            None,
        ),
        (
            "git worktree add --quiet --detach ../other && "
            "git -C ../other commit --quiet --allow-empty -m other",
            None,
        ),
        (f"git update-ref refs/worktree/kept {MINE} && git tag kept refs/worktree/kept", None),
    ],
    ids=[
        "a commit only a refs/worktree ref holds",
        "a commit only a refs/bisect ref holds",
        "a commit only a refs/rewritten ref holds",
        "a commit only HEAD's reflog holds",
        "a commit only a refs/worktree ref's reflog holds",
        "a commit only a shared symref into its refs/worktree ref holds",
        "a commit HEAD holds, counted once",
        "a commit only a private ref with a broken name holds",
        "a commit only HEAD's reflog and origin hold",
        "an amended commit its branch's reflog holds",
        "a commit only another tree's HEAD holds",
        "a commit a shared tag holds too",
    ],
)
def test_retire_counts_the_commits_only_refs_private_to_the_lanes_tree_hold(lab, work, refused):
    # A lane's tree holds commits by refs of its own, which its removal deletes with its git directory:
    # refs/worktree/*, refs/bisect/*, refs/rewritten/* and its reflogs, HEAD's too. A retire counts each such
    # commit that no shared ref or reflog, which the removal keeps, nor origin holds, and refuses, keeping the
    # tree; a private ref it cannot read counts as work too (#328).
    lab.set_behaviour(f"{work}\nsteward lane done --outcome succeeded --body done")
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.done")
    worktree = worktree_of(lab, lane)
    head = git("rev-parse", "HEAD", cwd=worktree)
    kept = steward("lane", "retire", lane, cwd=lab.root)
    if refused:
        # Among the reasons, after any other: a broken name is also a file no ref git reads (`OWN_REF`).
        shown = re.search(rf"there \((.+, )?{re.escape(refused.format(head=head))}", kept.stderr)
        assert kept.returncode == 1 and shown, kept.stderr
        assert lab.status(lane) == "stopped" and os.path.isdir(worktree)
    else:
        assert kept.returncode == 0 and lab.status(lane) == "retired", kept.stderr


@pytest.mark.parametrize(
    ("work", "fmt"),
    [
        (f"git update-ref ORIG_HEAD {MINE}", "files"),
        (f"git update-ref ORIG_HEAD {MINE}", "reftable"),
        (f"git update-ref REBASE_HEAD {MINE}", "reftable"),
        (
            'd="$(git rev-parse --git-dir)/logs/refs/worktree" && mkdir -p "$d" && '
            f'printf "%s %s t <t@e> 0 +0000\\tkept\\n" "$(git rev-parse HEAD)" {MINE} > "$d/kept"',
            "files",
        ),
        (
            'git reflog write "worktrees/$(basename "$(git rev-parse --git-dir)")/refs/worktree/kept" '
            f'{MINE} "$(git rev-parse HEAD)" kept',
            "reftable",
        ),
    ],
    ids=[
        "ORIG_HEAD",
        "ORIG_HEAD in a reftable",
        "REBASE_HEAD in a reftable",
        "a reflog line dated 0",
        "a log record in a reftable under the tree's worktrees/ name",
    ],
)
def test_retire_counts_the_commits_only_an_own_ref_git_never_reads_holds(lab, work, fmt):
    # git's count of a tree's own refs reads no pseudo-ref, ORIG_HEAD or REBASE_HEAD, nor, on files, a
    # reflog line dated 0, nor, on reftable, the log record `reflog write` puts in the tree's table under
    # `worktrees/<tree>/…`, here as its old id. steward reads each itself, so a commit only one of them holds
    # is work, and the retire keeps the tree (#334).
    ref_format(lab, fmt)
    lab.set_behaviour(f"{work}\nsteward lane done --outcome succeeded --body done")
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.done")
    kept = steward("lane", "retire", lane, cwd=lab.root)
    assert kept.returncode == 1 and f"there ({OWN}" in kept.stderr, kept.stderr
    assert lab.status(lane) == "stopped" and os.path.isdir(worktree_of(lab, lane))


@pytest.mark.parametrize(
    ("work", "target", "refused"),
    [
        (f"git update-ref refs/worktree/kept {MINE}", "worktrees/{id}/refs/worktree/kept", OWN),
        (
            "git commit --quiet --allow-empty -m mine",
            "worktrees/{id}/HEAD",
            "(1 commits not pushed, at HEAD ",
        ),
        ("git commit --quiet --allow-empty -m mine && git branch kept", "refs/heads/kept", None),
    ],
    ids=[
        "a commit only its refs/worktree ref holds",
        "a commit its HEAD holds",
        "a commit a shared ref holds",
    ],
)
def test_retire_counts_what_a_resumed_lanes_branch_reaches_through_a_symref(lab, work, target, refused):
    # A resumed lane's branch holds its commits for the lane that took it over, but a lane may make that
    # branch a symref into the stopped tree's own refs or HEAD, which go with the tree, and leave no reflog
    # line that names them: what it reaches only so is still the stopped lane's work, in HEAD's count and in
    # that of its private refs. One into a shared ref holds as that ref, which the removal keeps (#328).
    lab.set_behaviour(f"{work}\nsteward lane done --outcome succeeded --body paused")
    paused = lab.started("--kind", "author", "--pr", "7")
    lab.wait_kind(paused, "lane.done")
    lab.set_behaviour("exec sleep 60")
    lab.started("--kind", "author", "--pr", "7", "--resume", paused)
    gitdir = Path(lanerecord.owned(lab.root, paused)["gitdir"])
    (lab.source / ".git/refs/heads/feature").write_text(f"ref: {target.format(id=gitdir.name)}\n")
    kept = steward("lane", "retire", paused, cwd=lab.root)
    if refused:
        assert kept.returncode == 1 and refused in kept.stderr, kept.stderr
    else:
        assert kept.returncode == 0 and lab.status(paused) == "retired", kept.stderr


SHARED = '"$(git rev-parse --path-format=absolute --git-common-dir)"'


@pytest.mark.parametrize(
    ("work", "refused"),
    [
        (
            "echo staged > staged && git add staged && git replace HEAD^{tree} $(git write-tree)",
            "(uncommitted changes)",
        ),
        (
            "git commit --quiet --allow-empty -m mine && git update-ref refs/remotes/origin/forged HEAD",
            "(1 commits not pushed, at HEAD ",
        ),
        (
            f"git commit --quiet --allow-empty -m mine && git config remote.origin.url {SHARED}",
            "is no https or ssh URL of GitHub's)",
        ),
        (
            "git commit --quiet --allow-empty -m mine && "
            "git config remote.origin.url 'https://127.0.0.1:1?@github.com/kulmin/app'",
            "(1 commits not pushed, at HEAD ",
        ),
        (
            "git commit --quiet --allow-empty -m mine && git config remote.origin.url "
            "\"$(printf 'https://steward:hunter2@example.invalid/\\n\\033[31mkulmin/app')\"",
            "is no https or ssh URL of GitHub's)",
        ),
        (
            "git commit --quiet --allow-empty -m mine && "
            f'git config url.{SHARED}.insteadOf "$(git config remote.origin.url)"',
            "(1 commits not pushed, at HEAD ",
        ),
        (
            'git commit --quiet --allow-empty -m mine && mkdir -p "$(git rev-parse --git-common-dir)/info" '
            '&& echo "$(git rev-parse origin/main) $(git rev-parse HEAD)" '
            '> "$(git rev-parse --git-common-dir)/info/grafts"',
            "(1 commits not pushed, at HEAD ",
        ),
        (
            "printf 'tree %s\\nparent %s\\nauthor a <a@a> 0 +0000\\ncommitter a <a@a> 0 +0000\\n\\nlost\\n' "
            f'"$(git rev-parse HEAD^{{tree}})" {"1" * 40} > lost && '
            'git update-ref HEAD "$(git hash-object -t commit -w lost)" && rm lost',
            "rev-list --count --ignore-missing ",
        ),
        (
            "git commit --quiet --allow-empty -m mine && git config core.repositoryformatversion 1 && "
            "git config extensions.partialClone lazy && git config remote.lazy.promisor true && git config "
            f"protocol.ext.allow always && git config remote.lazy.url 'ext::sh -c touch% '{SHARED}/ran",
            "(1 commits not pushed, at HEAD ",
        ),
    ],
    ids=[
        "a staged change a replace ref hides",
        "a commit only a forged remote-tracking ref holds",
        "a commit only a remote it points origin at holds",
        "a commit only another host a GitHub-shaped URL reaches holds",
        "a commit only a URL with a password and control bytes names",
        "a commit only a remote it rewrites origin's URL to holds",
        "a commit a graft makes origin's main hold",
        "a commit whose parent is missing",
        "a commit beside a promisor whose fetch runs a command",
    ],
)
def test_retire_never_counts_work_saved_by_refs_a_lane_writes(lab, work, refused):
    # A lane may write any ref or config of the shared repository: a replace ref, which shows its HEAD's tree
    # as its index; a remote-tracking ref, which no remote need hold; origin's URL, or a rewrite of it, at the
    # shared repository itself, whose branches hold the lane's own; or a graft, which makes origin's tip the
    # child of the lane's HEAD. A retire reads none of them, so it refuses as it would without them, and
    # keeps the tree (#122). It asks GitHub's own URL, by origin's transport, so another host behind a URL of
    # GitHub's shape is never asked; and it says so in one line, with nothing of that URL nor git's advice.
    # Origin holds a commit never fetched here, as GitHub's refs/pull/* do, which no promisor the lane
    # configured is asked for, so no command it names runs.
    lab.set_behaviour(f"{work}\nsteward lane done --outcome succeeded --body done")
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.done")
    unfetched = git("commit-tree", "-m", "a PR's merge", "HEAD^{tree}", cwd=lab.origin)
    git("update-ref", "refs/pull/8/merge", unfetched, cwd=lab.origin)
    kept = steward("lane", "retire", lane, cwd=lab.root)
    assert not (lab.source / ".git" / "ran").exists()
    assert kept.returncode == 1 and refused in kept.stderr, kept.stderr
    assert kept.stderr.count("\n") == 1, kept.stderr
    assert not any(leak in kept.stderr for leak in ("hunter2", "\x1b", "hint:")), kept.stderr
    assert lab.status(lane) == "stopped" and os.path.isdir(worktree_of(lab, lane))


@pytest.mark.parametrize(
    "pr", [9, 7], ids=["a fork PR, which no branch of origin's holds", "a branch deleted"]
)
def test_retire_counts_a_gates_head_pushed_while_origin_holds_it_only_as_the_prs(lab, pr):
    # Origin holds a PR's head at refs/pull/<n>/head, whatever holds it as a branch: a fork's PR has none
    # there, and a merged PR's branch may be deleted while its gate runs. A gate that committed nothing has
    # nothing to lose, so its retire removes the tree.
    head = git("commit-tree", "-m", "fork work", "HEAD^{tree}", cwd=lab.origin)
    if pr == 9:
        git("update-ref", "refs/pull/9/head", head, cwd=lab.origin)
    else:
        head = git("rev-parse", "refs/pull/7/head", cwd=lab.origin)
    lab.set_behaviour("steward lane done --outcome succeeded --body done")
    lane = lab.started("--kind", "gate", "--pr", str(pr), "--head", head)
    lab.wait_kind(lane, "lane.done")
    if pr == 7:
        git("update-ref", "-d", "refs/heads/feature", cwd=lab.origin)
    retired = steward("lane", "retire", lane, cwd=lab.root)
    assert retired.returncode == 0 and lab.status(lane) == "retired", retired.stderr
    assert not os.path.exists(worktree_of(lab, lane))


def test_retire_counts_against_every_tip_origin_holds_however_many(lab):
    # More tips than an argv holds, as a repo with tens of thousands of PRs has (a head and a merge each); a
    # lane with nothing to lose retires all the same. The retire runs with a 512 KiB stack, so an argv of the
    # programs it starts holds 128 KiB, about 2,600 tips, rather than the 2 MiB of the usual 8 MiB stack.
    # They are blobs never fetched here, one pack's worth to make, which the count leaves out.
    lab.set_behaviour("steward lane done --outcome succeeded --body done")
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.done")
    blobs = "".join(f"blob\nmark :{n}\ndata {len(str(n))}\n{n}\n" for n in range(1, 5001))
    marks = lab.tmp / "marks"
    fast_import = ["git", "fast-import", "--quiet", f"--export-marks={marks}"]
    subprocess.run(fast_import, cwd=lab.origin, input=blobs, text=True, check=True)
    git("pack-refs", "--all", cwd=lab.origin)
    packed = lab.origin / "packed-refs"
    refs = [line for line in packed.read_text().splitlines() if not line.startswith("#")]
    tips = [
        f"{sha} refs/pull/{mark[1:]}/merge" for mark, sha in map(str.split, marks.read_text().splitlines())
    ]
    packed.write_text("\n".join([*refs, *tips]) + "\n")  # no header, so git sorts them
    small_stack = ["sh", "-c", 'ulimit -s 512 && exec "$0" "$@"', CHECKOUT / "bin" / "steward"]
    retired = subprocess.run(
        [*small_stack, "lane", "retire", lane], cwd=lab.root, capture_output=True, text=True, timeout=TIMEOUT
    )
    assert retired.returncode == 0 and lab.status(lane) == "retired", retired.stderr
