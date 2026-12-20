"""Steward's own git common directory for a repository (`owngit.own_common`): made only as steward
makes it, through no link a lane made or swapped in, tied to the repository it is for, in any case the
root is named in, and the gits that run against it, which run no command the repository's config names."""

import os
import shutil
import subprocess
from pathlib import Path

import plainfixtures
import pytest
from gitfixtures import APP, FOUND
from helpers import steward
from lanefixtures import GIT_ENV, git
from plainfixtures import worktree_of
from wording import GITHUB_TOKEN, WITHHELD

from steward import dispatch, lanetree, linkcheck, owngit, refusals
from steward.safefiles import REMEDY

# The fixtures of the plain lane tests
lab = plainfixtures.lab


@pytest.mark.folding
def test_a_root_given_in_another_case_than_the_disks_starts_and_retires_a_lane(lab, folding):
    # Named in a case the disk does not store, the root is still the same directory: steward's links into the
    # common directory git names lead where it expects, so neither the start nor the retire refuses the
    # repository as moved (#228).
    env = {"STEWARD_PROJECT": str(lab.root.with_name(lab.root.name.upper()))}
    lane = lab.started("--kind", "author", env=env)
    lab.wait_unlocked(lane, "lane.exited")
    retired = steward("lane", "retire", lane, cwd=lab.root, env=env)
    assert retired.returncode == 0 and lab.status(lane) == "retired", retired.stderr


@pytest.mark.folding
def test_links_and_a_commondir_written_in_another_case_still_lead_into_the_repository(lab, folding):
    # Steward's links into the common directory and a registration's commondir, written under another name of
    # the root than git gives now (a casefold ext4's getcwd follows its first lookup, an owner's libgit2 tool
    # writes an absolute commondir), lead into the same repository: the retire, which reads every
    # registration, refuses neither as moved (#228).
    lane = lab.started("--kind", "author")
    lab.wait_unlocked(lane, "lane.exited")
    common = lab.root.with_name(lab.root.name.upper()) / "src" / "app" / ".git"
    own = lab.root / "local" / "git" / "app"
    for name in linkcheck.LINKED.split():
        (own / name).unlink()
        (own / name).symlink_to(common / name)
    (lab.source / ".git" / "worktrees" / lane / "commondir").write_text(f"{common}\n")
    retired = steward("lane", "retire", lane, cwd=lab.root)
    assert retired.returncode == 0 and lab.status(lane) == "retired", retired.stderr


@pytest.mark.parametrize(
    "place", ["local/git/app/refs", "local/git/app/refs, hop", "src/app", "src/app, swapped", "src/app/.git"]
)
def test_a_start_runs_no_git_in_another_repository_than_the_one_stewards_links_lead_to(lab, place):
    # Steward's own common directory local/git/app links into the repository src/app/.git leads to
    # (`own_common`): one of those links a lane re-points, or points at a link of its own beside the entry,
    # leading to it for now (#228), an owner's link at src/app a lane re-points, a link to another repository
    # a lane swaps in for a plain src/app, which steward's links lead through (#228), or a `.git` file
    # (`--separate-git-dir`) a lane rewrites would lead the start's git, which writes refs and the branch's
    # config, into another repository (#187). The start refuses in one line, naming what
    # disagrees, each path a link or `.git` gave marked as not steward's, so a secret-shaped one is withheld
    # alone; once the repository moved, as the owner may move it too, with the remedy in words. The other
    # repository is untouched.
    own, other = lab.root / "local" / "git" / "app", lab.tmp / GITHUB_TOKEN / "app"
    if place == "src/app":
        (lab.tmp / "owners").mkdir()
        lab.source.rename(lab.tmp / "owners" / "app")
        lab.source.symlink_to(lab.tmp / "owners" / "app")
    elif place == "src/app/.git":
        shutil.rmtree(lab.source)
        clone = ["clone", "--quiet", f"--separate-git-dir={lab.tmp}/app-git", f"file://{lab.origin}"]
        git(*clone, str(lab.source), cwd=lab.tmp)
        git("remote", "set-url", "origin", "https://github.com/kulmin/app.git", cwd=lab.source)
    owngit.own_common(lab.source)  # as a first start makes it
    moved = f"{lab.source / '.git'} leads elsewhere than the links of {own} do: "
    remedy = (
        "if its owner moved it, check that no lane of app is live and that no directory above "
        f"{own}, from / down, is a link, then delete {own} with all it holds, a link there alone, never "
        "what it leads to; steward makes it again. It leads to: withheld"
    )
    if place == "local/git/app/refs":
        shutil.copytree(os.path.realpath(lab.source / ".git"), other, symlinks=True)
        (own / "refs").unlink()
        (own / "refs").symlink_to(other / "refs")
        told = f"{own / 'refs'} leads elsewhere than where {lab.source / '.git'} leads. It leads to: withheld"
    elif place == "local/git/app/refs, hop":
        (hop := Path(os.path.realpath(lab.source / ".git"), GITHUB_TOKEN)).symlink_to("refs")
        (own / "refs").unlink()
        (own / "refs").symlink_to(hop)
        told = f"{own / 'refs'} leads elsewhere than where {lab.source / '.git'} leads. It leads to: withheld"
    elif place in ("src/app", "src/app, swapped"):
        shutil.copytree(os.path.realpath(lab.source), other, symlinks=True)
        lab.source.rename(lab.tmp / "moved") if place.endswith("swapped") else lab.source.unlink()
        lab.source.symlink_to(other)
        told = moved + remedy
    else:
        shutil.copytree(lab.tmp / "app-git", other, symlinks=True)
        (lab.source / ".git").write_text(f"gitdir: {other}\n")
        told = moved + remedy
    held = {path: path.read_bytes() for path in other.rglob("*") if path.is_file()}
    kept = lab.start("--kind", "author")
    assert kept.returncode == 1 and kept.stderr == f"steward lane start: {WITHHELD}{told}\n", kept.stderr
    assert {path: path.read_bytes() for path in other.rglob("*") if path.is_file()} == held


def test_a_stopped_lane_leaves_the_remedy_for_a_moved_repository_open_and_keeps_its_work(lab):
    # The owner moved app's git directory (`--separate-git-dir`) while a lane of app that has exited holds
    # work in its tree: its retire stops it and refuses with the remedy, which only a live lane blocks, as
    # `local/git/app` holds no lane's work. Followed, the next retire names the work and keeps the tree, and
    # once the owner removes the tree by hand, as that refusal says, retires the lane; a start makes
    # `local/git/app` again (#429).
    lab.set_behaviour("echo draft > notes.txt")
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.exited")
    own, notes = lab.root / "local" / "git" / "app", Path(worktree_of(lab, lane), "notes.txt")
    (lab.source / ".git").rename(lab.tmp / "app-git")
    (lab.source / ".git").write_text(f"gitdir: {lab.tmp / 'app-git'}\n")
    refused = steward("lane", "retire", lane, cwd=lab.root)
    remedy = f"check that no lane of app is live and that no directory above {own}, from / down, is a link"
    assert refused.returncode == 1 and remedy in refused.stderr, refused.stderr
    assert lab.status(lane) == "stopped"
    shutil.rmtree(own)
    kept = steward("lane", "retire", lane, cwd=lab.root)
    assert kept.returncode == 1 and "its removal deletes the work there" in kept.stderr, kept.stderr
    assert notes.read_text() == "draft\n"
    shutil.rmtree(notes.parent)
    assert steward("lane", "retire", lane, cwd=lab.root).returncode == 0 and lab.status(lane) == "retired"
    assert lab.start("--kind", "author").returncode == 0 and own.is_dir()


def test_a_checkout_makes_nothing_through_a_link_at_stewards_common_directory(lab):
    # The checkout makes the shared `worktrees` directory, which git deletes once no tree is left, through
    # steward's own links (`add_worktree`): with local/git/app a link a lane made, to a directory whose
    # `worktrees` link names one outside the repository, it refuses before making that directory (#187).
    owngit.own_common(lab.source)
    own, crafted, outside = lab.root / "local" / "git" / "app", lab.tmp / "crafted", lab.tmp / "outside"
    crafted.mkdir()
    outside.mkdir()
    (crafted / "worktrees").symlink_to(outside / "worktrees")
    shutil.rmtree(own)
    own.symlink_to(crafted)
    target = dispatch.Target(git("rev-parse", "HEAD", cwd=lab.source), None, None, "detached", APP)
    with pytest.raises(refusals.Refused, match=f"is a link{FOUND}"):
        lanetree.add_worktree(lab.source, lab.root / "local" / "worktrees" / "x", target)
    assert not (outside / "worktrees").exists()


@pytest.mark.parametrize("at", ["config", "info", "HEAD"])
def test_stewards_own_common_directory_is_refused_unless_as_steward_made_it(lab, at):
    # local/git/app's `config` and `info` are steward's own, the rest its links into the repository
    # (`own_common`): a link a lane made at either, or anything but steward's link in place of one, would
    # lead steward's git elsewhere, and is refused (#187).
    owngit.own_common(lab.source)
    path = lab.root / "local" / "git" / "app" / at
    shutil.rmtree(path) if at == "info" else path.unlink()
    if at == "HEAD":
        path.write_text("ref: refs/heads/main\n")
        told = f"{path} is not the link steward made (Invalid argument)"
    else:
        path.symlink_to(lab.tmp)
        told = f"{path} is a link{FOUND}"
    assert linkcheck.planted(lab.source) == (told,)


@pytest.mark.parametrize("held", ["src/app/.git", "local/git"])
def test_a_first_start_makes_no_common_directory_of_stewards_it_cannot_tie_to_the_repository(lab, held):
    # A first start makes local/git/app (`own_common`) from the repository src/app/.git leads to: with that
    # `.git` a link a lane made, it refuses before making anything there (#187); with local/git no directory,
    # it says it could not make it. Each in one line.
    own = lab.root / "local" / "git" / "app"
    if held == "src/app/.git":
        at = lab.source / ".git"
        at.rename(lab.tmp / "elsewhere")
        at.symlink_to(lab.tmp / "elsewhere")
        told = f"{at} is a link{FOUND}"
    else:
        own.parent.parent.mkdir(exist_ok=True)
        own.parent.write_text("")
        told = f"steward's git directory {own} could not be made: {own.parent} is a link, a FIFO or another"
        told += " file steward did not make: remove it, and steward makes it anew"
    kept = lab.start("--kind", "author")
    assert kept.returncode == 1 and kept.stderr == f"steward lane start: {told}\n", kept.stderr
    assert not os.path.lexists(own)


def test_steward_makes_its_common_directory_through_no_link_swapped_in_after_its_check(lab, monkeypatch):
    # `own_common` makes local/git/app once `common_dir` found no link at local/git (`planted`): on main a
    # link a lane swapped in after that check led steward's config and links into its target (#227). It makes
    # the directory with no link on the way, so that link refuses, and nothing is made there.
    at, other = lab.root / "local" / "git", lab.tmp / "other"
    other.mkdir()
    common_dir = owngit.common_dir

    def swapped(source):
        found = common_dir(source)
        at.parent.mkdir(exist_ok=True)
        at.symlink_to(other)
        return found

    monkeypatch.setattr(owngit, "common_dir", swapped)
    with pytest.raises(refusals.Refusal) as refused:
        owngit.own_common(lab.source)
    assert str(refused.value) == (
        f"steward's git directory {at / 'app'} could not be made: {at} is a link, so steward does not use it:"
        f" {REMEDY}. It leads to: {other}"
    )
    assert list(other.iterdir()) == []


@pytest.mark.skipif(os.geteuid() == 0, reason="root searches a mode-600 directory")
def test_a_source_steward_cannot_search_is_refused_in_one_line(lab):
    # Python 3.11's `Path.exists` and `Path.is_dir` raise on a path they cannot search: the start's own check
    # of src/app, and the one before every git of steward's there, a retire's and a watcher's too
    # (`followed`), each say why instead, and never raise (#187). A `.git` that may be there is never told
    # to be replaced by a clone, as one that is absent is (`owngit.repository`, before every `common_dir`).
    owngit.own_common(lab.source)
    lab.source.chmod(0o600)
    try:
        kept = lab.start("--kind", "author")
        cause = linkcheck.planted(lab.source)
    finally:
        lab.source.chmod(0o755)
    unread = f"{lab.source / '.git'} cannot be read as git reads it (Permission denied)"
    assert kept.returncode == 1 and kept.stderr == f"steward lane start: {unread}\n", kept.stderr
    assert cause == (unread,)


@pytest.mark.parametrize(
    "plant, args, reached",
    [
        ("git config diff.external {planted}", ["diff", "HEAD~"], "diff --git"),
        (
            "echo '* diff=planted' > .gitattributes && git config diff.planted.textconv {planted}",
            ["log", "-p"],
            "diff --git",
        ),
        (
            "echo '* merge=planted' > .gitattributes && git config merge.planted.driver {planted}",
            ["-c", "user.name=Test", "-c", "user.email=test@example.com", "merge", "side"],
            "CONFLICT (content)",
        ),
        (
            "git config log.showSignature true && git config gpg.program {planted}",
            ["log", "--format=%s"],
            "main",
        ),
    ],
    ids=["an external diff", "a textconv", "a merge driver", "a gpg program"],
)
def test_no_git_of_stewards_runs_a_command_config_names(tmp_path, monkeypatch, plant, args, reached):
    # What no start, retire or resume runs yet, a diff, a merge or a signed commit's log, runs nothing the
    # repository's config names either, even where the tree's attributes pick it: every git of steward's on a
    # lane's repository runs against a common directory of steward's own (`owngit.source_git`, #132). Each
    # gets as far as the command would run: a merge as far as its conflict.
    for name, value in GIT_ENV.items():
        monkeypatch.setenv(name, value)
    marker, planted, repo = tmp_path / "planted-ran", tmp_path / "planted.sh", tmp_path / "src" / "repo"
    planted.write_text(f"#!/bin/sh\ntouch {marker}\n")
    planted.chmod(0o755)
    # Main and a side branch that both change README, and HEAD signed, as far as its header says, so a check
    # of it runs the gpg program.
    signature = 'print "gpgsig -----BEGIN PGP SIGNATURE-----"; print " -----END PGP SIGNATURE-----"'
    made = f"""
        git init --quiet --initial-branch=main {repo} && cd {repo}
        echo base > README && git add README && git commit --quiet -m base
        git checkout --quiet -b side && echo side > README && git commit --quiet -am side
        git checkout --quiet main && echo main > README && git commit --quiet -am main
        git cat-file commit HEAD | awk '1; /^committer /{{{signature}}}' > signed
        git update-ref HEAD "$(git hash-object -t commit -w signed)" && rm signed
    """
    subprocess.run(made + plant.format(planted=planted), shell=True, cwd=tmp_path, check=True)
    assert reached in owngit.source_git(repo, *args, check=False)
    assert not marker.exists()
