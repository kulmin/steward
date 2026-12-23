"""What a lane has not pushed, saved to `refs/keep/<lane>` (`keep`): that it is taken back whole, when the ref
comes and goes, and that the lane notices nothing (what it leaves out: `test_keep_leaves`)."""

import contextlib
import errno
import os
import re
import shutil
import stat
import subprocess
import threading
from pathlib import Path

import keepfixtures
import pytest
from helpers import steward
from keepfixtures import TOKEN, author, called, look, ref, said, saving
from lanefixtures import git
from systemfixtures import write_script

from steward import gitrun, keep, lanerecord

lab = keepfixtures.lab
DESIGN = Path(__file__).parents[1] / "docs" / "design" / "DESIGN.md"


def files(top):
    """Every file, link and directory below `top`: its mode and its bytes."""
    found = {}
    for at, names, entries in os.walk(top):
        for name in [*names, *entries]:
            path = os.path.join(at, name)
            mode = os.lstat(path).st_mode
            if os.path.islink(path):
                held = os.readlink(path)
            else:
                held = None if os.path.isdir(path) else Path(path).read_bytes()
            found[os.path.relpath(path, top)] = (mode, held)
    return found


def work(tree):
    """The files of `tree` as git keeps them: each one's kind, whether it is executable, and its bytes."""
    return {
        name: (stat.S_IFMT(mode), bool(mode & 0o100), held)
        for name, (mode, held) in files(tree).items()
        if name.split("/")[0] != ".git"
    }


def taken_back(lab, lane, name="back"):
    """The tree a new clone has after the two commands DESIGN gives."""
    back = lab.tmp / name
    git("clone", "--quiet", f"file://{lab.origin}", str(back), cwd=lab.tmp)
    commands = re.search(r"(?m)^ +git fetch origin refs/keep/.+\n +git .+$", DESIGN.read_text())
    script = commands[0].replace("<lane>", lane).replace("<branch>", "taken/back")
    subprocess.run(["sh", "-ec", script], cwd=back, check=True, capture_output=True)
    return back


def test_what_a_lane_has_not_pushed_is_taken_back_whole_and_the_lane_sees_nothing_change(lab, monkeypatch):
    lane, tree = author(
        lab,
        "printf 'one\\r\\n' > crlf; echo x > gone; echo x > swapped; echo '*.txt text eol=crlf' >"
        " .gitattributes; mkdir moved; echo x > moved/a; git add . && git commit --quiet -m local",
    )
    (tree / "README").write_text("stashed\n")
    git("stash", "push", "--quiet", cwd=tree)
    (tree / "README").write_text("changed, not staged\n")
    (tree / "crlf").write_bytes(b"one\r\ntwo\r\n")
    (tree / "gone").unlink()
    (tree / "swapped").unlink()
    (tree / "swapped").mkdir()
    (tree / "swapped" / "inside").write_text("a directory in a file's place\n")
    (tree / "staged").write_text("staged\n")
    git("add", "staged", cwd=tree)
    (tree / "dir with space").mkdir()
    (tree / "dir with space" / "new\nline").write_bytes(b"\0\xff\r\n")
    (tree / "moved").rename(tree / "real")
    (tree / "moved").symlink_to("real")  # through which git holds nothing
    (tree / "run").write_text("#!/bin/sh\n")
    (tree / "run").chmod(0o755)
    (tree / "link").symlink_to("nowhere/at all")

    before = files(tree), files(lab.source)
    look(lab)
    assert (files(tree), files(lab.source)) == before
    assert said(lab) == [] and keep.UNSAVED == {}

    back = taken_back(lab, lane)
    assert work(back) == work(tree)
    assert git("rev-parse", "HEAD", cwd=back) == git("rev-parse", "HEAD", cwd=tree)
    status = git("status", "--porcelain", "--untracked-files=all", cwd=back).splitlines()
    assert {line[-6:] for line in status} >= {"README", "D gone", "staged"}

    first, scanned = ref(lab, lane), []
    monkeypatch.setattr(keep, "_bad", lambda *_: scanned.append(1) or {})
    look(lab, 10)
    # The same work is the same commit, so it is neither pushed nor scanned again
    assert ref(lab, lane) == first and scanned == [] and keep.UNSAVED == {}


def test_a_lane_that_commits_stages_rebases_and_collects_garbage_meanwhile_notices_nothing(lab):
    lane, tree = author(lab, "echo 0 > work; git add work; git commit --quiet -m first")
    failed, stop = [], threading.Event()

    def works():
        number = 0
        while not stop.is_set():
            number += 1
            (tree / "work").write_text(f"{number}\n" * 2000)
            (tree / f"new{number % 5}").write_text(f"{number}\n")
            for command in (
                ("add", "-A"),
                ("commit", "--quiet", "-m", f"work {number}"),
                ("rebase", "--quiet", "--force-rebase", "HEAD~1"),
                ("gc", "--quiet", "--prune=now"),
            )[: 4 if number % 5 == 0 else 3]:
                done = subprocess.run(["git", *command], cwd=tree, capture_output=True, text=True)
                if done.returncode:
                    failed.append((command, done.stderr))

    worker = threading.Thread(target=works)
    worker.start()
    try:
        saves = set()
        for turn in range(12):
            look(lab, 10 * turn)
            saves.add(ref(lab, lane))
    finally:
        stop.set()
        worker.join()
    assert failed == []
    assert len(saves - {""}) > 1
    assert git("fsck", "--no-dangling", cwd=tree) == ""
    look(lab, 200)
    assert (taken_back(lab, lane) / "work").read_text() == (tree / "work").read_text()


@pytest.mark.parametrize("says", ["echo public", "echo internal", "exit 1", "switched off"])
def test_a_repository_not_private_or_switched_off_is_never_pushed_to_and_loses_what_was_saved(lab, says):
    lane, tree = author(lab)
    (tree / "new").write_text("x\n")
    look(lab)
    assert ref(lab, lane)
    if says == "switched off":
        saving(lab, "false")
    else:
        called(lab, says)
    (tree / "new").write_text("y\n")
    look(lab, 10)
    gone = ref(lab, lane)
    # Only what GitHub said ends a save: while it does not answer, what it holds stays, and nothing is pushed
    assert (gone != "") == (says == "exit 1")
    look(lab, 20)
    assert ref(lab, lane) == gone
    assert says in ("exit 1", "switched off") or "private" in keep.UNSAVED[lane][0]


def test_one_lane_is_looked_at_a_tick_and_github_is_written_to_at_most_once_a_minute(lab):
    made = [author(lab) for _ in range(2)]
    for _, tree in made:
        (tree / "new").write_text("x\n")
    saved = []
    for minutes in (0, 0.5, 1):
        look(lab, minutes)
        saved.append(sum(ref(lab, lane) != "" for lane, _ in made))
    assert saved == [1, 1, 2]


def test_a_ref_another_wrote_is_never_overwritten(lab):
    lane, tree = author(lab)
    (tree / "new").write_text("x\n")
    look(lab)
    theirs = git("rev-parse", "main", cwd=lab.origin)
    git("update-ref", f"refs/keep/{lane}", theirs, cwd=lab.origin)
    (tree / "new").write_text("y\n")
    look(lab, 10)
    assert ref(lab, lane) == theirs
    assert "is not what steward put there" in keep.UNSAVED[lane][0]


@pytest.mark.parametrize("ends", ["pushed", "retired", "stopped", "lost", "left out"])
def test_the_ref_goes_once_github_holds_the_work_or_the_lane_is_retired_and_stays_while_it_may_not(lab, ends):
    lane, tree = author(lab, "echo x > work; git add work; git commit --quiet -m work")
    (tree / "work").write_text("more\n")
    look(lab)
    kept = ref(lab, lane)
    assert kept
    if ends == "stopped":  # a retire keeps the tree, as it holds work
        refused = steward("lane", "retire", lane, cwd=lab.root)
        assert refused.returncode == 1 and lab.status(lane) == "stopped"
    elif ends == "lost":  # with the ref the only copy
        git("push", "--quiet", f"file://{lab.origin}", "HEAD:refs/heads/up", cwd=tree)
        shutil.rmtree(tree)
        assert steward("lane", "retire", lane, cwd=lab.root).returncode == 0
    else:
        git("commit", "--quiet", "-am", "more", cwd=tree)
        branch = lanerecord.record(lab.root, lane)["branch"]
        git("push", "--quiet", f"file://{lab.origin}", f"HEAD:refs/heads/{branch}", cwd=tree)
        if ends == "retired":
            assert steward("lane", "retire", lane, cwd=lab.root).returncode == 0
        elif ends == "left out":
            (tree / "work").write_text(TOKEN)
    for minutes in (10, 20):
        look(lab, minutes)
        assert ref(lab, lane) == ("" if ends in ("pushed", "retired") else kept)
    lost = f"what its worktree held when it was lost (refs/keep/{lane} on GitHub keeps the last save)"
    assert [lost in text for text in said(lab)] == {"lost": [True], "left out": [False]}.get(ends, [])


@pytest.mark.parametrize("work", ["committed", "uncommitted"])
def test_unpushed_never_names_work_the_ref_holds_while_github_does_not_answer(lab, work):
    lane, tree = author(lab, "echo x > work; git add work; git commit --quiet -m work")
    if work == "uncommitted":
        (tree / "new").write_text("x\n")
    look(lab)
    called(lab, "exit 1")
    for turn in range(1, 6):
        look(lab, 10 * turn)
    assert said(lab) == [] and ref(lab, lane)
    (tree / "more").write_text("since\n")
    for turn in range(6, 10):
        look(lab, 10 * turn)
    (text,) = said(lab)
    assert text.startswith("uncommitted work not saved for 30m: gh api ")


def test_a_push_cut_off_after_github_took_it_is_known_as_stewards(lab, monkeypatch):
    lane, tree = author(lab)
    (tree / "new").write_text("x\n")
    hook = lab.origin / "hooks" / "post-receive"
    with monkeypatch.context() as slow:
        write_script(hook, "exec sleep 60")
        slow.setattr(gitrun, "GIT_WAIT", 1)
        look(lab)
    hook.unlink()
    first = ref(lab, lane)
    (tree / "new").write_text("y\n")
    look(lab, 10)
    assert first and ref(lab, lane) not in ("", first) and keep.UNSAVED == {}


@pytest.mark.parametrize("fails", ["hangs", "is refused", "no network", "full disk"])
def test_a_save_that_fails_ends_no_tick_is_said_once_with_its_cause_and_is_tried_again(
    lab, monkeypatch, fails
):
    lane, tree = author(lab)
    (tree / "new").write_text("x\n")
    hook = lab.origin / "hooks" / "pre-receive"
    with monkeypatch.context() as broken:
        if fails == "hangs":
            write_script(hook, "exec sleep 60")
            broken.setattr(gitrun, "GIT_WAIT", 1)
        elif fails == "is refused":
            write_script(hook, "echo not today >&2; exit 1")
        elif fails == "no network":
            broken.setattr(keep.gitfetch, "origin_url", lambda *_: "file:///nowhere/at/all")
        else:

            def full(*_, **__):
                raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

            broken.setattr(keep, "_taken", full)
        for turn in range(5):
            look(lab, 10 * turn)
        assert ref(lab, lane) == ""
        (text,) = said(lab)
    why = {"hangs": "no answer in 1 s", "is refused": "not today", "full disk": "No space left on device"}
    assert text.startswith("uncommitted work not saved for 30m: ") and why.get(fails, "nowhere") in text
    with contextlib.suppress(FileNotFoundError):
        hook.unlink()
    look(lab, 60)
    assert ref(lab, lane) and keep.UNSAVED == {}


def test_a_save_in_the_middle_of_a_rebase_still_holds_the_commits_it_has_not_reached(lab):
    lane, tree = author(
        lab, "for each in one two; do echo $each > work; git add work; git commit --quiet -m $each; done"
    )
    tip = git("rev-parse", "HEAD", cwd=tree)
    stopped = subprocess.run(
        ["git", "-c", "sequence.editor=sed -i.old 1s/pick/edit/", "rebase", "-i", "HEAD~2"],
        cwd=tree,
        capture_output=True,
    )
    assert stopped.returncode == 0 and git("rev-parse", "HEAD", cwd=tree) != tip
    look(lab)
    assert git("merge-base", tip, f"refs/keep/{lane}", cwd=lab.origin) == tip
