"""A lane's worktree (`lanetree`): its checkout, which makes or fast-forwards a branch only from what the
start checked and deletes its registration never through a link, and its removal (`remove_worktree`,
`laneremove.remove`), which names what a build left and keeps what a link holds, naming it with its remedy."""

import contextlib
import os
import shutil
from pathlib import Path

import plainfixtures
import pytest
from gitfixtures import APP, FOUND, UNCHECKED
from lanefixtures import GIT_ENV, git

from steward import dispatch, filesystem, laneaction, lanerecord, laneremove, lanetree, linkcheck, refusals

# The fixtures of the plain lane tests
lab = plainfixtures.lab


@pytest.mark.parametrize("object_format", ["sha1", "sha256"])
def test_a_branch_is_made_or_fast_forwarded_only_from_what_the_start_checked(
    tmp_path, monkeypatch, object_format
):
    # Two starts on one new branch, or a commit landing on a reused branch, between the check and the
    # checkout: the start refuses and never resets it.
    for name, value in GIT_ENV.items():
        monkeypatch.setenv(name, value)
    source = tmp_path / "src" / "source"
    git("init", "--quiet", f"--object-format={object_format}", str(source), cwd=tmp_path)
    git("commit", "--quiet", "--allow-empty", "-m", "base", cwd=source)
    base = git("rev-parse", "HEAD", cwd=source)
    git("commit", "--quiet", "--allow-empty", "-m", "work", cwd=source)
    work = git("rev-parse", "HEAD", cwd=source)
    lanetree.add_worktree(source, tmp_path / "made", dispatch.Target(base, "made", "main", "new-branch", APP))
    git("branch", "reused", base, cwd=source)
    lanetree.add_worktree(
        source, tmp_path / "reused", dispatch.Target(work, "reused", "main", "new-branch", APP, base)
    )
    assert git("rev-parse", "made", "reused", cwd=source).split() == [base, work]
    git("branch", "changed", work, cwd=source)
    for checked in (None, base):  # it appeared since the check, or moved on since
        with pytest.raises(refusals.Refused):
            target = dispatch.Target(base, "changed", "main", "new-branch", APP, checked)
            lanetree.add_worktree(source, tmp_path / f"changed-{checked}", target)
        assert git("rev-parse", "changed", cwd=source) == work


@pytest.mark.parametrize("check", ["finds the link", "raises"])
def test_a_refused_checkout_deletes_its_registration_never_through_a_link_swapped_in_meanwhile(
    lab, monkeypatch, check
):
    # A link swapped in at the repository's `worktrees` after the checkout's own check, and before
    # `worktree add`'s, which finds it or raises: the start deletes the registration it was making at its real
    # path (`delete`), so what that link leads to stays, as the refusal says (#277).
    common, elsewhere = Path(os.path.realpath(lab.source / ".git")), lab.tmp / "elsewhere"
    (elsewhere / "x").mkdir(parents=True)
    (elsewhere / "x" / "precious").write_text("kept\n")
    looks = linkcheck.planted

    def transient(source):
        raise RuntimeError("transient")

    def swapped(source, *refs, registrations=False):
        if registrations:  # `worktree add`'s
            (common / "worktrees").rename(lab.tmp / "moved")
            (common / "worktrees").symlink_to(elsewhere)
            if check == "raises":
                monkeypatch.setattr(linkcheck, "real_common", transient)
        return looks(source, *refs, registrations=registrations)

    monkeypatch.setattr(linkcheck, "planted", swapped)
    target = dispatch.Target(git("rev-parse", "HEAD", cwd=lab.source), None, None, "detached", APP)
    with pytest.raises(refusals.Refused) as refused:
        lanetree.add_worktree(lab.source, lab.root / "local" / "worktrees" / "x", target)
    told = {
        "finds the link": f"{common} holds a link{FOUND}. The link: {common / 'worktrees'}",
        "raises": UNCHECKED.format(source=lab.source) + "RuntimeError: transient",
    }
    assert str(refused.value) == told[check]
    assert (elsewhere / "x" / "precious").read_text() == "kept\n"


@pytest.mark.skipif(os.geteuid() == 0, reason="root deletes in any directory")
@pytest.mark.parametrize(
    ("recorded", "unwritable"),
    [("its own tree", "top"), ("another tree that is there", "build"), ("another tree that is there", "top")],
)
def test_a_removal_names_what_a_build_left_in_the_tree_first(tmp_path, recorded, unwritable):
    # A lane's build may leave a directory in its tree read-only, its top too, which keeps the tree's `.git`:
    # the removal names what is left and the remedy that fits, whether its git link is whole or not. The git
    # directory goes when git records it at this tree, as `git worktree remove` took it, and stays when the
    # lane rewrote its `gitdir` to name another tree that is there, which a later retire names once the tree
    # is gone.
    real = Path(os.path.realpath(tmp_path))
    tree, gitdir, other = real / "worktrees" / "lane", real / "git" / "worktrees" / "lane", real / "other"
    for each in (tree / "build", gitdir, other):
        each.mkdir(parents=True)
    (tree / "build" / "out").write_text("x\n")
    (other / ".git").write_text(f"gitdir: {gitdir}\n")
    (tree / ".git").write_text(f"gitdir: {gitdir}\n")
    own = recorded == "its own tree"
    (gitdir / "HEAD").write_text("ref: refs/heads/lane\n")  # as every tree's git directory holds
    (gitdir / "gitdir").write_text(f"{(tree if own else other) / '.git'}\n")
    kept = tree if unwritable == "top" else tree / "build"
    kept.chmod(0o555)
    try:
        left = lanetree.remove_worktree({"worktree": str(tree), "resolved": str(tree), "gitdir": str(gitdir)})
    finally:
        kept.chmod(0o700)
    link = "whole" if not own and unwritable == "top" else "gone"  # `.git` kept, and the git directory
    why = "steward could not delete all of it (Permission denied); make what is left deletable, then retire "
    ((said, entry),) = ("".join(each).split(". The first entry left: ") for each in left)
    assert said == f"the worktree {tree}, its git link {link}: {why}the lane" and Path(entry).parent == kept
    assert gitdir.exists() != own and (tree / "build").exists()


@pytest.mark.parametrize(
    ("tree_is", "gitdir_is", "kept", "named"),  # what holds its content after, and the link the refusal names
    [
        ("there", "there", "", ""),
        ("there", "gone", "", ""),
        ("there", "not on record", "gitdir", ""),
        ("there", "a dangling link", "tree", "gitdir"),
        ("there", "swapped first", "gitdir", "gitdir"),
        ("there", "swapped last", "gitdir", "gitdir"),
        ("gone", "there", "", ""),
        ("gone", "gone", "", ""),
        ("gone", "not on record", "gitdir", ""),
        ("gone", "a dangling link", "", "gitdir"),
        ("gone", "swapped first", "gitdir", "gitdir"),
        ("a link", "there", "tree gitdir", "tree"),
        ("a link", "gone", "tree", "tree"),
        ("a link", "not on record", "tree gitdir", "tree"),
        ("a link", "a dangling link", "tree", "tree"),
        ("swapped first", "there", "tree gitdir", "tree"),
        ("swapped first", "gone", "tree", "tree"),
        ("swapped first", "not on record", "tree gitdir", "tree"),
        ("swapped last", "there", "", "tree"),
    ],
)
def test_a_removal_keeps_what_a_link_holds_and_names_it_with_its_remedy_whatever_else_is_gone(
    tmp_path, monkeypatch, tree_is, gitdir_is, kept, named
):
    # The removal meets its tree and git directory in any of these states: there, gone (Orca's `worktree rm`
    # takes the git directory), not on record (an older steward's launch record), a link a lane made, or one
    # a process the lane left swaps in after the removal's look, before its first deletion or its last. It
    # deletes what it can, never through a link, and a link keeps the git directory while the tree is there;
    # the refusal names the link, with the remedy that fits it, whatever else is gone. What a swap moved
    # away is untouched, byte for byte (#214).
    real = Path(os.path.realpath(tmp_path))
    tree, gitdir, other = real / "worktrees" / "lane", real / "git" / "worktrees" / "lane", real / "other"
    for each in (tree, gitdir, other / "empty"):
        each.mkdir(parents=True)
    (tree / ".git").write_text(f"gitdir: {gitdir}\n")
    (gitdir / "gitdir").write_text(f"{tree / '.git'}\n")
    places, states, held = {"tree": tree, "gitdir": gitdir}, {"tree": tree_is, "gitdir": gitdir_is}, {}

    def link(name):  # moves it away, if it is there, and links an empty directory in its place
        with contextlib.suppress(FileNotFoundError):
            places[name].rename(other / name)
        places[name].symlink_to(other / "empty")
        held.update({path: path.read_bytes() for path in other.rglob("*") if path.is_file()})

    for name, state in states.items():
        if state in ("gone", "a dangling link"):
            shutil.rmtree(places[name])
        if state == "a dangling link":
            places[name].symlink_to(real / "nowhere")
        elif state == "a link":
            link(name)
    deletes, delete = [], filesystem.delete

    def deleting(path):
        deletes.append(path)
        for name, state in states.items():
            if state == ("swapped first", "swapped last")[len(deletes) - 1]:
                link(name)
        delete(path)

    monkeypatch.setattr(filesystem, "delete", deleting)
    launch = {"worktree": str(tree), "resolved": str(tree), "gitdir": str(gitdir)}
    if gitdir_is == "not on record":
        launch = {"worktree": str(tree)}
    left = lanetree.remove_worktree(launch)
    refused = f"is a link{FOUND}; clear that, then retire the lane"
    assert ["".join(each) for each in left] == [
        f"the worktree {tree}: {places[at]} {refused}" for at in named.split()
    ]
    marks = {"tree": ".git", "gitdir": "gitdir"}  # in place, or where a swap moved it
    assert {
        name
        for name, mark in marks.items()
        if (places[name] / mark).exists() or (other / name / mark).exists()
    } == set(kept.split())
    assert {path: path.read_bytes() for path in held} == held


@pytest.mark.parametrize(
    ("backend", "gitdir_is"),
    [
        ("orca", "there"),
        ("orca", "gone"),
        ("plain", "there"),
        ("plain", "not on record"),
        ("plain", "removing"),
    ],
)
def test_a_link_at_the_tree_is_refused_in_words_true_whatever_would_run_there(tmp_path, backend, gitdir_is):
    # A link a lane made at its tree keeps it, on either backend, with its git directory there, gone, never on
    # record (an older steward's record), or taken by a removal (`removing`). What would follow the link
    # differs with each, as Orca's detach and `worktree rm` run only while the git directory is there and no
    # git of steward's runs in a tree without one, so the refusal names none, nor what stays, which a removal
    # by name may have deleted through it: only that steward deletes nothing through it, and the remedy
    # (#277). Nothing is removed, and the record is left as it was.
    root = Path(os.path.realpath(tmp_path))
    tree, gitdir, other = root / "local" / "worktrees" / "lane", root / "git" / "lane", root / "other"
    for each in (tree.parent, gitdir, other):
        each.mkdir(parents=True)
    (other / "file").write_text("kept\n")
    tree.symlink_to(other)
    record = {"backend": backend, "kind": "author", "worktree": str(tree), "resolved": str(tree)}
    record |= {} if gitdir_is == "not on record" else {"gitdir": str(gitdir)}
    record |= {"removing": "f" * 40} if gitdir_is == "removing" else {}
    if gitdir_is in ("gone", "removing"):
        gitdir.rmdir()
    lanerecord.write_record(root, "lane_01L", record)
    left = laneremove.remove(root, "lane_01L", laneaction.BACKENDS[backend](root, {}), record, None)
    assert ["".join(each) for each in left] == [
        f"the worktree {tree}: {tree} is a link{FOUND}; clear that, then retire the lane"
    ]
    assert lanerecord.owned(root, "lane_01L") == record and (other / "file").read_text() == "kept\n"
