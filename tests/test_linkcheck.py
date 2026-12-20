"""The link check in the shared repository and steward's own git directory (`linkcheck.planted`,
`real_common`): no git of steward's reads or writes through a link, a registration or a git file a lane
made or rewrote, and a registration git reads as the repository's own is never refused."""

import os
import shutil
from pathlib import Path

import plainfixtures
import pytest
from gitfixtures import FOUND, HIDDEN, RESTORE, UNCHECKED, denied
from helpers import steward
from lanefixtures import git
from plainfixtures import AS_STEP
from systemfixtures import chained

from steward import gitfetch, linkcheck, owngit, refusals

# The fixtures of the plain lane tests
lab = plainfixtures.lab


@pytest.mark.parametrize("place", ["local/git", "local/git/app", "src/app, re-pointed"])
def test_a_retire_runs_no_git_in_the_source_or_its_common_directory_through_a_lanes_link(lab, place):
    # The removal's `git worktree remove`, as Orca's `worktree rm`, runs in src/app, and every git of
    # steward's on the lane's repository against steward's own common directory local/git/app (#187): a link
    # a lane made at local/git or local/git/app, or an owner's link at src/app it re-points, would lead that
    # git into another repository. The retire refuses, naming where, and what it leads to is untouched.
    if "re-pointed" in place:
        (lab.tmp / "owners").mkdir()
        lab.source.rename(lab.tmp / "owners" / "app")
        lab.source.symlink_to(lab.tmp / "owners" / "app")
    lab.set_behaviour("steward lane done --outcome succeeded --body done")
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.exited")  # its supervisor's last write under local/, which a row moves
    at, other = lab.root / place.partition(",")[0], lab.tmp / "other"
    shutil.copytree(at, other, symlinks=True)
    at.unlink() if at.is_symlink() else shutil.rmtree(at)
    at.symlink_to(other)
    held = {path: path.read_bytes() for path in other.rglob("*") if path.is_file()}
    kept = steward("lane", "retire", lane, cwd=lab.root)
    told = f"{at} leads elsewhere than to " if "re-pointed" in place else f"{at} is a link{FOUND}"
    assert kept.returncode == 1 and told in kept.stderr and kept.stderr.count("\n") == 1, kept.stderr
    assert "re-pointed" not in place or kept.stderr.endswith(f". It leads to: {other}\n"), kept.stderr
    assert {path: path.read_bytes() for path in other.rglob("*") if path.is_file()} == held
    assert lab.status(lane) == "stopped"


@pytest.mark.parametrize(
    "place",
    [
        "created",
        "fast-forwarded",
        "fetched",
        "fetched, through refs/remotes",
        "fetched, through objects/<xx>",
        "fetched, through objects/pack",
    ],
)
def test_a_start_writes_no_ref_nor_reflog_through_a_lanes_link_in_the_repository(lab, place):
    # A lane may make a link in the repository's common directory src/app/.git, whose objects, refs and
    # reflogs a sandboxed lane writes (`git_dirs`): the start's git, as the owner, would append a reflog line
    # through it (#194), to the branch `worktree add -b` creates or `update-ref` fast-forwards, or to origin's
    # branch its fetch moves, or write that ref, or the objects it fetches, loose or packed, through a link on
    # their way (#187). The start refuses in one line before that git runs, and what the link leads to is
    # untouched, byte for byte, with nothing added.
    common, other = Path(os.path.realpath(lab.source / ".git")), Path(os.path.realpath(lab.tmp)) / "other"
    start = ("--kind", "author", "--branch", "steward/next")
    if place == "fast-forwarded":  # a local branch behind origin's feature
        git("branch", "steward/next", "origin/main", cwd=lab.source)
        start += ("--base", "feature")
    elif place.startswith("fetched"):  # so the fetch moves origin/main
        moved = git("commit-tree", "-p", "origin/main", "-m", "moved", "origin/main^{tree}", cwd=lab.seed)
        git("push", "--quiet", "origin", f"{moved}:refs/heads/main", cwd=lab.seed)
    if "through" in place:  # a directory the fetch writes into: the moved commit's fanout one, or a pack's
        at = common / place.partition("through ")[2].replace("<xx>", moved[:2])
        at.mkdir(exist_ok=True)
        shutil.copytree(at, other / at.name, symlinks=True)
        shutil.rmtree(at)
        at.symlink_to(other / at.name)
    else:
        branch = "remotes/origin/main" if place == "fetched" else "heads/steward/next"
        at = common / "logs" / "refs" / branch
        other.mkdir()
        (other / "victim").write_text("victim\n")
        at.parent.mkdir(parents=True, exist_ok=True)
        at.unlink(missing_ok=True)
        at.symlink_to(other / "victim")
    held = {path: path.read_bytes() for path in other.rglob("*") if path.is_file()}
    kept = lab.start(*start)
    told = f"{common} holds a link{FOUND}. The link: {at}"  # behind its marker: a ref's reflog (#318)
    if "through" in place:  # a link the walk of the store finds, its path behind the marker (#318)
        told = f"{common / at.relative_to(common).parts[0]} holds a link{FOUND}. The link: {at}"
    assert kept.returncode == 1 and told in kept.stderr and kept.stderr.count("\n") == 1, kept.stderr
    assert {path: path.read_bytes() for path in other.rglob("*") if path.is_file()} == held


@pytest.mark.parametrize(
    "by, held",
    [
        ("start", "a link"),
        ("retire", "a link"),
        ("start", "a linked registration"),
        ("start", "unreadable"),
        ("start", "an unreadable commondir"),
        ("start", "a secret-named unreadable commondir"),
        ("start", "a step-named unreadable commondir"),
    ],
)
def test_no_git_of_stewards_that_reads_every_trees_registration_follows_a_link_in_one(lab, by, held):
    # A fetch, `worktree add` and `worktree remove`, as Orca's `worktree rm`, read every tree's registration
    # in the repository's common directory (its HEAD, gitdir, rebase and bisect state), and a sandboxed lane
    # writes its own (`git_dirs`): through a link there, or a registration that is one, the start's or the
    # retire's git would read out of the repository. Each refuses in one line, naming the link, before that
    # git runs; and so for a `worktrees` directory steward cannot list, which may hide one. A registration's
    # name is any lane's to choose: a secret-shaped one is withheld alone, never the cause or the remedy, and
    # one that reads as a step shows only after steward's whole step, behind its marker (#311).
    if by == "retire":
        lab.set_behaviour("steward lane done --outcome succeeded --body done")
        lane = lab.started("--kind", "author")
        lab.wait_kind(lane, "lane.exited")
    another = "ghp_" + "A1b2" * 9 if held.startswith("a secret") else "another"  # a stand-in secret
    git("worktree", "add", "--quiet", "--detach", str(lab.tmp / another), cwd=lab.source)  # another lane's
    worktrees = Path(os.path.realpath(lab.source / ".git")) / "worktrees"
    if held.startswith("a step-named"):  # renamed by the lane, as git makes no such name
        (worktrees / another).rename(worktrees / AS_STEP)
        another = AS_STEP
    if held == "a link":
        at = worktrees / "another" / "HEAD"
        (lab.tmp / "victim").write_text("ref: refs/heads/victim\n")
        at.unlink()
        at.symlink_to(lab.tmp / "victim")
    elif held == "a linked registration":
        at = worktrees / "another"
        shutil.move(at, lab.tmp / "outside")
        at.symlink_to(lab.tmp / "outside")
    else:  # another lane's bits, which the owner gives back, never a removal, which would end that lane
        if os.geteuid() == 0:
            pytest.skip("root reads any file and lists a mode-300 directory")
        at = worktrees if held == "unreadable" else worktrees / another / "commondir"
        bits = at.stat().st_mode
        at.chmod(0o300 if held == "unreadable" else 0o000)
    try:
        retire = ("lane", "retire", lane) if by == "retire" else ()
        kept = steward(*retire, cwd=lab.root) if retire else lab.start("--kind", "author")
    finally:
        if not at.is_symlink():  # whose target a chmod would change
            at.chmod(bits)
    unread = "the commondir of a tree's registration in {} cannot be read as git reads it (Permission denied)"
    told = {
        "unreadable": f"{worktrees} cannot be read (Permission denied){HIDDEN}; make {worktrees}{RESTORE}\n",
        "an unreadable commondir": denied(unread.format(worktrees), worktrees, "", at, "The file"),
        "a secret-named unreadable commondir": (
            "steward withheld what it did not write, which holds a secret-shaped string (GitHub token): "
            + denied(unread.format("withheld"), "withheld", "", "withheld", "The file")
        ),
        "a step-named unreadable commondir": denied(unread.format(worktrees), worktrees, "", at, "The file"),
    }.get(held, f"{worktrees} holds a link{FOUND}")
    assert kept.returncode == 1 and told in kept.stderr and kept.stderr.count("\n") == 1, kept.stderr
    assert "link" not in held or kept.stderr.endswith(f". The link: {at}\n"), kept.stderr


@pytest.mark.parametrize(
    "place",
    [
        "refs/heads/planted",
        "refs/heads/x",
        "a loose object",
        "a pack's index",
        "reftable/tables.list",
        "objects/info/alternates",
        "a registration's commondir",
        "a commondir through a link",
        "refs past the bound",
        "refs past the depth bound",
    ],
)
def test_no_git_of_stewards_reads_through_what_a_lane_planted_where_every_git_reads(lab, monkeypatch, place):
    # Every git of steward's reads the shared refs, reftable and objects, which a sandboxed lane writes
    # (`git_dirs`), and a git that resolves every tree's HEAD, as `worktree list`, reads each registration's
    # `commondir`: through a link a lane made there, to a directory or a file, an `alternates` file naming
    # other object stores, or a `commondir` leading to another common directory or through a link, it would
    # read out of the repository (#216). It refuses in one line before it runs, and so past the walk's bound,
    # each refusal of what the owner may have made with its remedy in words.
    owngit.own_common(lab.source)
    common, outside = Path(os.path.realpath(lab.source / ".git")), lab.tmp / "outside"
    outside.mkdir()
    (outside / "file").write_text("ref: refs/heads/main\n")
    # each link's path behind its marker, the last part: its name a lane's, not steward's (#318)
    told, remedy, marked = f"{common / place.split('/')[0]} holds a link{FOUND}", "", ". The link: {at}"
    if place == "refs/heads/planted":
        at = common / place
        at.symlink_to(outside)
    elif place in ("refs/heads/x", "reftable/tables.list"):
        at = common / place
        at.parent.mkdir(exist_ok=True)
        at.symlink_to(outside / "file")
    elif place in ("a loose object", "a pack's index"):
        at = (
            common
            / "objects"
            / ("ab/" + "c" * 38 if place == "a loose object" else f"pack/pack-{'c' * 40}.idx")
        )
        at.parent.mkdir(exist_ok=True)
        at.symlink_to(outside / "file")
        told = f"{common / 'objects'} holds a link{FOUND}"
    elif place == "objects/info/alternates":
        at = common / place
        at.parent.mkdir(exist_ok=True)
        at.write_text(f"{outside}\n")
        told, marked = "{at} names other object stores, so steward uses none", ""
        remedy = (
            "check that no lane of app is live and that objects and objects/info of the repository "
            f"{lab.source} uses are no links, then, whoever made it, copy every object it borrows from them "
            "into that repository, as a full repack does, before deleting objects/info/alternates there, or "
            "the repository is left without them"
        )
    elif place in ("a registration's commondir", "a commondir through a link"):
        git("worktree", "add", "--quiet", "--detach", str(lab.tmp / "another"), cwd=lab.source)
        commondir = common / "worktrees" / "another" / "commondir"
        told = f"the commondir of a tree's registration in {common / 'worktrees'} leads "
        if place == "a registration's commondir":
            at = commondir
            told += "to another common directory than the repository's, so steward uses nothing there"
            marked = ". The file: {at}"
        else:  # to the common directory itself, through a link a lane may re-point
            at = lab.tmp / "link"
            at.symlink_to(common)
            told, marked = f"{told}through a link{FOUND}", f". The file: {commondir}. The link: {{at}}"
        commondir.write_text(f"{outside if at == commondir else at}\n")
    elif place == "refs past the bound":
        monkeypatch.setattr(linkcheck, "STORE_ENTRIES", 3)
        at, marked = common / "refs", ""
        told = "{at} holds more than 3 entries, past which steward reads no further" + HIDDEN
        remedy = (
            f"of the repository {lab.source} uses is a link, then pack its loose objects and refs, which "
            "brings all git made there back under the bound"
        )
    else:  # a chain of directories no ref of git's lies in, which packing leaves where it is
        monkeypatch.setattr(linkcheck, "DEEPEST", 64)
        at, marked = common / "refs", ""
        (at / "heads" / ("d" * 70)).mkdir()
        told = (
            "{at} holds a path more than 64 characters below it, past which steward reads no further"
            + HIDDEN
            + ": git makes and opens no path that long, so once no lane is live, deleting what lies that "
            "deep below it loses nothing git reads"
        )
    with pytest.raises(refusals.Refused) as refused:
        gitfetch._local(lab.source, "x", "main", "main")
    said = str(refused.value)
    assert said.startswith(told.format(at=at)) and remedy in said and "\n" not in said, said
    assert said.endswith(marked.format(at=at)), said


@pytest.mark.parametrize("entry", ["an absolute commondir", "a file in worktrees"])
def test_a_registration_git_reads_as_the_repositorys_own_is_never_refused(lab, entry):
    # A tree a libgit2 tool made (GitKraken, gitui) names the common directory by its absolute path, with a
    # trailing slash, and a file among the registrations, such as a `.DS_Store`, git ignores: git reads the
    # repository's own refs for each, so `worktree list`, as every git that reads every registration, runs.
    owngit.own_common(lab.source)
    common = Path(os.path.realpath(lab.source / ".git"))
    git("worktree", "add", "--quiet", "--detach", str(lab.tmp / "another"), cwd=lab.source)
    if entry == "an absolute commondir":
        (common / "worktrees" / "another" / "commondir").write_text(f"{common}/\n")
    else:
        (common / "worktrees" / ".DS_Store").write_bytes(b"\0")
    assert gitfetch._local(lab.source, "x", "main", "main") is None


UNREAD = "{dot} cannot be read as git reads it "


@pytest.mark.parametrize(
    "where, value, told",
    [
        (".git", b"gitdir: <it>" + bytes(1) + b"more\n", UNCHECKED + "ValueError: "),
        (".git", b"gitdir: \n", UNREAD + "(the git directory it names is empty)"),
        (".git", b"nothing\n", UNREAD + "(it names no git directory)"),
        ("commondir", b"." + bytes(1) + b"more\n", UNCHECKED + "ValueError: "),
        ("commondir", b"a/" * 2049, UNREAD + "(the commondir there is over 4,096 bytes)"),
        ("commondir", b"<chain>\n", ""),
    ],
    ids=[
        *("gitdir with a NUL", "gitdir empty", "no gitdir", "commondir with a NUL", "commondir over-long"),
        "commondir through a chain of links",
    ],
)
def test_a_git_file_steward_cannot_use_is_refused_in_one_line(lab, where, value, told):
    # src/app/.git as a file (`--separate-git-dir`) names the git directory, and its `commondir` the common
    # one (`linkcheck.real_common`): either a lane may rewrite. A value git cannot use, empty or over
    # PATH_MAX, is refused in one line, before any git of steward's runs there, and so is one that makes
    # Python raise: a NUL byte, on which `os` raises ValueError, or a chain of links past the recursion limit,
    # which Python 3.11's `realpath` recurses through, each said by `planted`'s own boundary; a retire's and a
    # watcher's check never raises either (`followed`).
    shutil.rmtree(lab.source)
    gitdir = lab.tmp / "app-git"
    clone = ["clone", "--quiet", f"--separate-git-dir={gitdir}", f"file://{lab.origin}"]
    git(*clone, str(lab.source), cwd=lab.tmp)
    git("remote", "set-url", "origin", "https://github.com/kulmin/app.git", cwd=lab.source)
    owngit.own_common(lab.source)  # as a first start makes it
    if value == b"<chain>\n":
        (lab.tmp / "chain").mkdir()
        value = os.fsencode(chained(lab.tmp / "chain", lab.tmp)) + b"\n"
    at = lab.source / ".git" if where == ".git" else gitdir / "commondir"
    at.write_bytes(value.replace(b"<it>", os.fsencode(gitdir)))
    told = told.format(dot=lab.source / ".git", source=lab.source)
    kept = lab.start("--kind", "author")
    assert kept.returncode == 1 and kept.stderr.startswith(f"steward lane start: {told}"), kept.stderr
    assert kept.stderr.count("\n") == 1, kept.stderr
    cause = linkcheck.planted(lab.source)
    assert "".join(cause).startswith(told) and "\n" not in "".join(cause), cause
