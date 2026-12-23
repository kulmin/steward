"""What a lane has not pushed, saved to `refs/keep/<lane>` (`keep`): what is saved and taken back, what never
leaves the machine, when the ref comes and goes, and that the lane notices nothing. `origin` is the lab's bare
repository, and GitHub's word on it a fake `gh`'s."""

import contextlib
import datetime
import errno
import os
import re
import stat
import subprocess
import threading
from pathlib import Path

import pytest
from helpers import steward
from lanefixtures import git
from logfixtures import LATER, T0, logged
from systemfixtures import write_script

from steward import gitrun, keep, lanerecord, lanewatch

TOKEN = "ghp_" + "a1B2" * 9


@pytest.fixture
def lab(plain, monkeypatch):
    """A lab whose repository GitHub calls private, with no look made before."""
    monkeypatch.setattr(keep, "UNSAVED", {})
    monkeypatch.setattr(keep, "_LOOKED", {})
    for name in ("STEWARD_CLOCK", "GIT_AUTHOR_DATE", "GIT_COMMITTER_DATE"):
        monkeypatch.setenv(name, T0)  # an hour before the first look
    called(plain, "echo private")
    return plain


def called(lab, does):
    write_script(lab.bin / "gh", f'[ "$*" = "api repos/kulmin/app --jq .visibility" ] || exit 9\n{does}')


def author(lab, did="true"):
    lane = lab.worked("--kind", "author", did=did)
    return lane, Path(lanerecord.record(lab.root, lane)["worktree"])


def look(lab, minutes=0):
    """What a tick of `watch lanes` does `minutes` on."""
    now = datetime.datetime.fromisoformat(LATER["STEWARD_CLOCK"]) + datetime.timedelta(minutes=minutes)
    lanewatch._tick_lanes(lab.root, {**os.environ, "STEWARD_CLOCK": now.isoformat()})


def ref(lab, lane):
    return git("for-each-ref", "--format=%(objectname)", f"refs/keep/{lane}", cwd=lab.origin)


def said(lab):
    return [event["data"]["text"] for event in logged(lab.root, "lane.unpushed")]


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
    """The tree a new clone has after the two commands `keep` documents."""
    back = lab.tmp / name
    git("clone", "--quiet", f"file://{lab.origin}", str(back), cwd=lab.tmp)
    one, two = re.findall(r"(?m)^    (git .+)$", keep.__doc__)
    script = f"{one}\n{two}".replace("<lane>", lane).replace("<branch>", "taken/back")
    subprocess.run(["sh", "-ec", script], cwd=back, check=True, capture_output=True)
    return back


def test_what_a_lane_has_not_pushed_is_taken_back_whole_and_the_lane_sees_nothing_change(lab):
    lane, tree = author(
        lab,
        "printf 'one\\r\\n' > crlf; echo x > gone; echo x > swapped; printf '*.txt text eol=crlf\\n"
        "*.big filter=lfs\\n' > .gitattributes; git add . && git commit --quiet -m local",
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
    (tree / "dir with space" / "new\nline.big").write_bytes(b"\0\xff no pointer\r\n")
    (tree / "run").write_text("#!/bin/sh\n")
    (tree / "run").chmod(0o755)
    (tree / "link").symlink_to("nowhere/at all")
    # A filter of the owner's, which no save runs: it would save something else than the file
    git("config", "--global", "filter.lfs.clean", "echo pointer", cwd=tree)

    before = files(tree), files(lab.source)
    look(lab)
    assert (files(tree), files(lab.source)) == before
    assert said(lab) == [] and keep.UNSAVED == {}

    back = taken_back(lab, lane)
    assert work(back) == work(tree)
    assert git("rev-parse", "HEAD", cwd=back) == git("rev-parse", "HEAD", cwd=tree)
    status = git("status", "--porcelain", "--untracked-files=all", cwd=back).splitlines()
    assert {line[-6:] for line in status} >= {"README", "D gone", "staged"[-6:]}

    first = ref(lab, lane)
    look(lab, 10)
    assert ref(lab, lane) == first  # the same work is the same commit, so nothing is pushed again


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


def test_no_secret_large_or_ignored_file_leaves_the_machine_and_each_but_the_ignored_is_named_once(lab):
    lane, tree = author(lab, "echo '*.log' > .gitignore; git add .gitignore; git commit --quiet -m ignore")
    (tree / ".env").write_text(f"KEY={TOKEN}\n")
    (tree / "README").write_text(f"app\n{TOKEN}\n")
    git("add", "README", cwd=tree)  # staged too, so the lane's index holds it
    (tree / "huge").write_bytes(b"\0" * (keep.MOST + 1))
    (tree / "debug.log").write_text(TOKEN)
    os.mkfifo(tree / "fifo")
    git("init", "--quiet", "nested", cwd=tree)
    (tree / "nested" / "file").write_text("x")
    (tree / "fine").write_text("fine\n")
    for turn in range(3):
        look(lab, 10 * turn)
        (tree / "fine").write_text(f"fine {turn}\n")

    (text,) = said(lab)
    assert text.startswith("not saved with the rest: ")
    for each in ("huge (over 5 MB)", ".env (with a secret-shaped string, GitHub token)", "nested/ (a git "):
        assert each in text
    assert "README (with a secret" in text and "debug.log" not in text and TOKEN not in text
    held = git("ls-tree", "-r", "--name-only", f"refs/keep/{lane}", cwd=lab.origin).splitlines()
    assert "fine" in held and not {".env", "huge", "debug.log", "nested/file"} & set(held)
    everything = ["git", "cat-file", "--batch-all-objects", "--batch"]
    assert TOKEN.encode() not in subprocess.check_output(everything, cwd=lab.origin)


@pytest.mark.parametrize("where", ["file", "message", "name"])
def test_a_secret_in_a_commit_between_keeps_all_of_the_lanes_work_here_and_unpushed_says_why(lab, where):
    does = {
        "file": f"echo {TOKEN} > s; git add s; git commit --quiet -m s; git rm --quiet s; git commit -qm t",
        "message": f"git commit --quiet --allow-empty -m {TOKEN}; git commit --quiet --allow-empty -m t",
        "name": f"touch {TOKEN}; git add .; git commit -qm s; git rm --quiet {TOKEN}; git commit -qm t",
    }[where]
    lane, tree = author(lab, does)
    (tree / "new").write_text("x\n")
    for turn in range(5):
        look(lab, 10 * turn)
    assert ref(lab, lane) == ""
    (text,) = said(lab)
    assert text.startswith("2 commits not pushed, the oldest for ") or text.startswith("uncommitted work")
    assert "secret-shaped string, GitHub token, so none of it can be" in text and TOKEN not in text


@pytest.mark.parametrize("says", ["echo public", "echo internal", "exit 1", "switched off"])
def test_a_repository_not_private_or_switched_off_is_never_pushed_to_and_loses_what_was_saved(lab, says):
    lane, tree = author(lab)
    (tree / "new").write_text("x\n")
    look(lab)
    assert ref(lab, lane)
    if says == "switched off":
        lab.configure(extra="")
        config = lab.root / "project.toml"
        config.write_text(config.read_text().replace("[lanes]\n", "[lanes]\nsave_work = false\n"))
    else:
        called(lab, says)
    (tree / "new").write_text("y\n")
    look(lab, 10)
    gone = ref(lab, lane)
    # Only what GitHub said ends a save: while it does not answer, what it holds stays, and nothing is pushed
    assert (gone != "") == (says == "exit 1")
    look(lab, 20)
    assert ref(lab, lane) == gone
    assert "private" in keep.UNSAVED[lane][0] or says in ("exit 1", "switched off")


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


@pytest.mark.parametrize("ends", ["pushed", "retired", "stopped"])
def test_the_ref_goes_once_github_holds_the_work_or_the_lane_is_retired_and_a_stopped_lane_keeps_it(
    lab, ends
):
    lane, tree = author(lab, "echo x > work; git add work; git commit --quiet -m work")
    (tree / "work").write_text("more\n")
    look(lab)
    kept = ref(lab, lane)
    assert kept
    if ends == "stopped":  # a retire keeps the tree, as it holds work
        refused = steward("lane", "retire", lane, cwd=lab.root)
        assert refused.returncode == 1 and lab.status(lane) == "stopped"
    else:
        git("commit", "--quiet", "-am", "more", cwd=tree)
        branch = lanerecord.record(lab.root, lane)["branch"]
        git("push", "--quiet", f"file://{lab.origin}", f"HEAD:refs/heads/{branch}", cwd=tree)
        if ends == "retired":
            assert steward("lane", "retire", lane, cwd=lab.root).returncode == 0
    look(lab, 10)
    assert ref(lab, lane) == (kept if ends == "stopped" else "")
    look(lab, 20)
    assert ref(lab, lane) == (kept if ends == "stopped" else "")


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


def test_work_inside_a_submodule_is_named(lab):
    sub = lab.tmp / "sub.git"
    git("clone", "--quiet", "--bare", str(lab.seed), str(sub), cwd=lab.tmp)
    _, tree = author(
        lab, f"git -c protocol.file.allow=always submodule --quiet add file://{sub} deps && git commit -qm s"
    )
    look(lab)
    assert said(lab) == []
    (tree / "deps" / "README").write_text("changed\n")
    look(lab, 10)
    look(lab, 20)
    assert said(lab) == ["not saved with the rest: deps (work inside a submodule)"]
