"""A lane branch's case (`startchecks.check_names`, `gitfetch.unfolded`): where the filesystem folds case
and normalization, a start never takes or opens a ref that differs only in case, refuses naming the twin
only after its cause and leaves it to a person, and a name that is not UTF-8 is taken by its own bytes."""

import os
import re
import shutil
import subprocess

import plainfixtures
import pytest
from gitfixtures import FOUND
from lanefixtures import GIT_ENV, git
from plainfixtures import AWS, STEP, worktree_of
from systemfixtures import needs, write_script
from wording import WITHHELD

from steward import filesystem, gitfetch, lanerecord, refusals

# The fixtures of the plain lane tests
lab = plainfixtures.lab


CAFE, CAFE_NFD = "caf\u00e9", "cafe\u0301"  # two names to git, one file where the filesystem folds


@pytest.mark.parametrize(
    ("start", "twin", "setup", "said"),
    [
        pytest.param(["--branch", "steward/fix"], "Steward/Fix", "packed", None, id="packed"),
        # Packed, its file's name the same bytes: another ref, which the loose steward/fix -b writes shadows.
        pytest.param(["--branch", "steward/fix"], "Steward/fix", "packed", None, id="packed-directory"),
        pytest.param(["--branch", "steward/fix"], "Steward/Fix", "loose", None, id="loose"),
        # Loose, its file's name the same bytes: where the filesystem folds, refs/heads/steward/fix opens it.
        pytest.param(["--branch", "steward/fix"], "Steward/fix", "loose", None, id="loose-directory"),
        pytest.param(["--branch", "steward/fix"], "Steward/Fix", "held", None, id="held-packed"),
        pytest.param(["--pr", "7"], "Feature", "packed", None, id="pr-branch"),
        pytest.param(["--pr", "8"], CAFE_NFD, "packed", None, id="pr-branch-nfd"),
        # Held on an unborn branch, which no ref lists: the holder scan, after the lane id, finds it.
        pytest.param(
            ["--pr", "8"],
            CAFE_NFD,
            "unborn",
            f"is checked out in a worktree. The branch: {CAFE}.",
            id="unborn-nfd",
        ),
        pytest.param(["--pr", "8", "--base", CAFE_NFD], None, "base", "is a base branch", id="base-nfd"),
    ],
)
def test_a_lane_branch_never_takes_a_local_branch_that_differs_only_in_case(lab, start, twin, setup, said):
    # Where the filesystem folds case and normalization, refs/heads/steward/fix is the file of a kept
    # Steward/Fix: -b would replace its tip. Packed, Steward/Fix is not found by a lookup of steward/fix there
    # either. PR #8's branch is café, NFC.
    if twin == CAFE_NFD and setup == "packed":
        needs("names apart by normal form")
    if "8" in start:
        tip = git("commit-tree", "main^{tree}", "-p", "main", "-m", CAFE, cwd=lab.seed)
        git("push", "--quiet", "origin", f"{tip}:refs/heads/{CAFE}", cwd=lab.seed)
        git("update-ref", "refs/pull/8/head", tip, cwd=lab.origin)
    git("commit", "--quiet", "--allow-empty", "-m", "unpushed", cwd=lab.source)
    kept = str(lab.tmp / "kept")
    if setup == "held":
        git("worktree", "add", "--quiet", "-b", twin, kept, "main", cwd=lab.source)
    elif setup == "unborn":
        git("worktree", "add", "--quiet", "--orphan", "-b", twin, kept, cwd=lab.source)
    elif twin:
        git("branch", twin, "main", cwd=lab.source)
    if setup in ("packed", "held"):
        git("pack-refs", "--all", cwd=lab.source)
    heads, worktrees = (
        git("for-each-ref", "refs/heads/", cwd=lab.source),
        git("worktree", "list", cwd=lab.source),
    )
    result = lab.start("--kind", "author", *start)
    (line,) = result.stderr.splitlines()
    assert (
        result.returncode == 1
        and (said or "differs only in case or normalization from a local branch. The branch: ") in line
        and (said or f". The local branch: {twin}") in line
    )
    if setup != "unborn":  # refused by the name check, before the lane id
        assert lab.events() == [] and lanerecord.records(lab.root) == {}
    assert git("for-each-ref", "refs/heads/", cwd=lab.source) == heads
    assert git("worktree", "list", cwd=lab.source) == worktrees


@pytest.mark.parametrize(
    ("start", "branch", "name", "where"),
    [
        # Names a lane branch's twin only when split on whitespace other than NUL or \n.
        pytest.param(["--branch", "steward/fix"], "steward/fix", "Steward/Fix\u00a0old", "source", id="nbsp"),
        pytest.param(
            ["--branch", "steward/fix"], "steward/fix", "steward/fix\u2028old", "held", id="held-ls"
        ),
        pytest.param(["--pr", "7"], "feature", "feature\u2028old", "origin", id="origin-ls"),
    ],
)
def test_a_lane_starts_beside_a_branch_that_only_looks_like_its_twin(
    lab, fake_bin, start, branch, name, where
):
    # On a git as old as MIN_GIT, whose `worktree list` has no -z (2.36).
    real = shutil.which("git")
    write_script(
        fake_bin / "git",
        f'case " $* " in *" worktree list "*" -z "*) echo "error: unknown switch" >&2; exit 129;; esac\n'
        f'exec "{real}" "$@"',
    )
    # Packed and with no reflog, so no loose Steward/ is there, which a folding filesystem opens for steward/.
    unlogged = ["-c", "core.logAllRefUpdates=false"]
    if where == "held":
        git(
            *unlogged, "worktree", "add", "--quiet", "-b", name, str(lab.tmp / "kept"), "main", cwd=lab.source
        )
    else:
        git(*unlogged, "branch", name, "main", cwd=lab.origin if where == "origin" else lab.source)
    git("pack-refs", "--all", cwd=lab.source)
    lane = lab.started("--kind", "author", *start)
    assert git("branch", "--show-current", cwd=worktree_of(lab, lane)) == branch


def left_to_a_person(refusal, read):
    """Asserts that a case twin's `refusal`, after what it found, names only `read`, the paths the start reads
    that open a twin, and leaves the twin to a person, with no remedy."""
    where = f", read at {', '.join(map(str, read))}" if read else ""
    unresolved = (
        "; steward starts no lane that needs such a ref until a person resolves the twin (DESIGN §2, known "
        "limits: case twins)"
    )
    assert refusal.rstrip("\n").partition("which folds case")[2].partition(". Steward needs: ")[0] == (
        where + unresolved
    )


@pytest.mark.folding
@pytest.mark.parametrize(
    ("start", "twin", "meant", "opened"),
    [
        # The default steward/<lane> beside a kept, loose branch in Steward/: written into Steward/, it is
        # unborn once the refs are packed, as a packed ref keeps the name it was listed by. Its reflog stays
        # where it is, so the lane's would be written into Steward/'s too.
        pytest.param(
            ["investigate"],
            "Steward/kept",
            "refs/heads/steward",
            "refs/heads/Steward",
            id="lane-branch-directory",
        ),
        pytest.param(
            ["author", "--branch", "steward/fix"],
            "Steward/fix(1)",
            "refs/heads/steward/fix",
            "refs/heads/Steward",
            id="branch",
        ),
        # Packed, a branch Steward keeps its reflog file, which no lane's reflog directory can be made beside.
        pytest.param(
            ["investigate"], "packed", "logs/refs/heads/steward", "logs/refs/heads/Steward", id="reflog"
        ),
        # A symbolic ref, as a file and as the symlink core.preferSymlinkRefs makes.
        pytest.param(["investigate"], "symbolic", "refs/heads/steward", "refs/heads/Steward", id="symbolic"),
        pytest.param(["investigate"], "symlink", "refs/heads/steward", "refs/heads/Steward", id="symlink"),
        # An empty directory, which a crash leaves.
        pytest.param(["investigate"], "empty", "refs/heads/steward", "refs/heads/Steward", id="empty"),
        # origin/steward/<lane>, which the lane's push writes under the upstream the start sets, beside an
        # owner's fetched, loose origin/Steward/wip.
        pytest.param(
            ["investigate"],
            "upstream",
            "refs/remotes/origin/steward",
            "refs/remotes/origin/Steward",
            id="upstream",
        ),
        pytest.param(
            ["author", "--branch", "steward/fix"],
            "upstream",
            "refs/remotes/origin/steward/fix",
            "refs/remotes/origin/Steward",
            id="upstream-branch",
        ),
        # origin, case-sensitive as GitHub is, holds feature (PR #7's head) and Feature, which an owner's
        # fetch wrote loose beside the packed origin/feature: read through Feature's file, the fix round would
        # check out Feature's commit. The path the start reads holds origin's name, so the refusal names none.
        pytest.param(
            ["author", "--pr", "7"],
            "remote",
            "refs/remotes/origin/feature",
            "refs/remotes/origin/Feature",
            id="remote-twin",
        ),
    ],
)
def test_a_start_never_opens_another_refs_file_where_the_filesystem_folds_case(
    lab, folding, start, twin, meant, opened
):
    # Refused before it makes anything, naming the files, and the path the start reads where it is steward's
    # own text, and leaving the twin to a person.
    common = lab.source / ".git"
    if twin == "remote":
        needs("a folder that keeps case apart")
        sensitive = lab.tmp / "sensitive"
        sensitive.mkdir()
        subprocess.run(["chattr", "-F", str(sensitive)], check=True)
        origin = sensitive / "origin.git"
        git("clone", "--quiet", "--bare", str(lab.origin), str(origin), cwd=lab.tmp)
        git("update-ref", "refs/pull/7/head", "feature", cwd=origin)
        commit = git("commit-tree", "main^{tree}", "-p", "main", "-m", "the twin's own", cwd=origin)
        git("update-ref", "refs/heads/Feature", commit, cwd=origin)
        # The whole URL, which outranks the lab's shorter rewrite: the owner's config, as a start reads it.
        rewrite = f"url.{origin.with_suffix('')}.insteadOf"
        git("config", "--global", rewrite, "https://github.com/kulmin/app.git", cwd=lab.tmp)
        git("fetch", "--quiet", "origin", cwd=lab.source)
    elif twin == "upstream":
        git("branch", "Steward/wip", "main", cwd=lab.origin)
        git("fetch", "--quiet", "origin", cwd=lab.source)
    elif twin in ("symbolic", "symlink"):
        symlink = f"core.preferSymlinkRefs={twin == 'symlink'}"
        git("-c", symlink, "symbolic-ref", "refs/heads/Steward", "refs/heads/main", cwd=lab.source)
        assert (common / "refs/heads/Steward").is_symlink() == (twin == "symlink")
    elif twin == "empty":
        (common / "refs/heads/Steward").mkdir()
    else:  # a loose branch of that name, or Steward packed
        git("branch", "Steward" if twin == "packed" else twin, "main", cwd=lab.source)
        if twin == "packed":
            git("pack-refs", "--all", cwd=lab.source)
    refs = git("for-each-ref", cwd=lab.source), git("worktree", "list", cwd=lab.source)
    result = lab.start("--kind", *start)
    left = [opened] if twin in ("packed", "empty") else [f"logs/{opened}", opened]  # and its reflog's twin
    # A symlink ref, which a lane may plant, as every link where every git of steward's reads (#216)
    told = f". Steward needs: {meant}. It opens: {opened}"
    if twin == "symlink":  # its path behind the marker (#318)
        told = f"{common / 'refs'} holds a link{FOUND}. The link: {common / opened}"
    assert result.returncode == 1 and told in result.stderr and result.stderr.count("\n") == 1, result.stderr
    assert lab.events() == [] and lanerecord.records(lab.root) == {}
    assert (git("for-each-ref", cwd=lab.source), git("worktree", "list", cwd=lab.source)) == refs
    if twin != "symlink":
        read = (
            [] if twin == "remote" else [common / each.replace(opened, meant[: len(opened)]) for each in left]
        )
        left_to_a_person(result.stderr, read)


@pytest.mark.folding
def test_a_withheld_twin_is_refused_without_its_name(lab, folding):
    # steward/<akia…> beside a kept Steward/, which steward's own steward/ opens, and origin's fetched
    # steward/<AKIA…>/x, a secret-shaped twin only the branch's own name opens. The twins are withheld, and
    # the refusal holds none of their names, in any case: it names Steward/'s by steward/, not the other.
    git("branch", "Steward/kept", "main", cwd=lab.source)
    git("branch", f"steward/{AWS}/x", "main", cwd=lab.origin)
    git("pack-refs", "--all", cwd=lab.origin)
    git("fetch", "--quiet", "origin", cwd=lab.source)
    result = lab.start("--kind", "author", "--branch", f"steward/{AWS.lower()}")
    withheld = WITHHELD.replace("GitHub token", "AWS access key id")
    assert result.returncode == 1 and result.stderr.startswith(f"steward lane start: {withheld}")
    assert filesystem.folded(AWS) not in filesystem.folded(result.stderr)
    common = lab.source / ".git"
    left_to_a_person(result.stderr, [common / "logs/refs/heads/steward", common / "refs/heads/steward"])


@pytest.mark.folding
def test_a_repository_path_of_any_bytes_is_walked_by_them(tmp_path, folding, monkeypatch):
    # Under a path with bytes that are not UTF-8, the walk finds the twin, and the refusal names that path as
    # its bytes, once for the two refs it opens. A start that needs no such ref goes ahead.
    needs("names of any bytes", tmp_path)
    for each, value in GIT_ENV.items():
        monkeypatch.setenv(each, value)
    source = tmp_path / os.fsdecode(b"\xff") / "app"
    git("init", "--quiet", str(source), cwd=tmp_path)
    git("commit", "--quiet", "--allow-empty", "-m", "first", cwd=source)
    git("branch", "Steward/wip", cwd=source)
    gitfetch.unfolded(source, [("refs/heads/fix",)])
    told = ". Steward needs: refs/heads/steward. It opens: refs/heads/Steward"
    with pytest.raises(refusals.Refused, match=re.escape(told)) as refused:
        gitfetch.unfolded(source, [("refs/heads/steward",), ("refs/heads/steward/wip",)])
    read = [source / ".git/logs/refs/heads/steward", source / ".git/refs/heads/steward"]
    left_to_a_person(str(refused.value), read)


@pytest.mark.folding
def test_a_case_twin_of_a_name_steward_did_not_write_is_named_only_after_the_cause(
    tmp_path, folding, monkeypatch
):
    # The ref steward needs and its twin, which a lane or origin may name as a step, come only behind their
    # markers, after the cause and the word that leaves the twin to a person (#326).
    for each, value in GIT_ENV.items():
        monkeypatch.setenv(each, value)
    source = tmp_path / "app"
    git("init", "--quiet", str(source), cwd=tmp_path)
    git("commit", "--quiet", "--allow-empty", "-m", "first", cwd=source)
    git("branch", STEP.upper(), cwd=source)
    with pytest.raises(refusals.Refused) as refused:
        gitfetch.unfolded(source, [("refs/heads/", refusals.Written(STEP))])
    found = "".join(
        f". Steward needs: {path}{STEP}. It opens: {path}{STEP.upper()}"
        for path in ("refs/heads/", "logs/refs/heads/")
    )
    assert str(refused.value).endswith(f"known limits: case twins){found}"), refused.value
    left_to_a_person(str(refused.value), [])


FIX = "fix\ufffd"  # valid UTF-8: U+FFFD itself, which a name that is not UTF-8 read with replacement shows


@pytest.mark.parametrize(
    "setup",
    [
        pytest.param(["branch", b"Fix\xff", "main"], id="local"),
        pytest.param(
            ["worktree", "add", "--quiet", "--orphan", "-b", b"Fix\xff", "{kept}"], id="held-unborn"
        ),
        pytest.param(
            ["symbolic-ref", "refs/remotes/origin/HEAD", b"refs/remotes/origin/Fix\xff"], id="origin-head"
        ),
    ],
)
def test_a_name_that_is_not_utf8_is_never_taken_for_another(lab, setup):
    # Linux casefold compares a name that is not UTF-8 byte for byte, so the source's Fix\xff is never PR #8's
    # fix\ufffd, where the filesystem folds or not: neither its twin, nor held, nor the base.
    needs("names of any bytes", lab.tmp)
    work = git("commit-tree", "main^{tree}", "-p", "main", "-m", "pr 8", cwd=lab.origin)
    git("update-ref", f"refs/heads/{FIX}", work, cwd=lab.origin)
    git("update-ref", "refs/pull/8/head", work, cwd=lab.origin)
    setup = [str(lab.tmp / "kept") if each == "{kept}" else each for each in setup]
    subprocess.run(["git", *setup], cwd=lab.source, check=True, capture_output=True)
    worktree = worktree_of(lab, lab.started("--kind", "author", "--pr", "8"))
    assert git("rev-parse", "HEAD", cwd=worktree) == work


def test_a_pr_branch_that_is_not_utf8_is_refused_by_its_own_bytes(lab):
    needs("names of any bytes", lab.tmp)
    work = git("commit-tree", "main^{tree}", "-p", "main", "-m", "pr 8", cwd=lab.origin)
    subprocess.run(["git", "update-ref", b"refs/heads/fix\xff", work], cwd=lab.origin, check=True)
    git("update-ref", "refs/pull/8/head", work, cwd=lab.origin)
    result = lab.start("--kind", "author", "--pr", "8")
    assert result.returncode == 1 and "PR #8's branch is not UTF-8. The branch: fix\\xff" in result.stderr
    assert lab.events() == [] and lanerecord.records(lab.root) == {}
