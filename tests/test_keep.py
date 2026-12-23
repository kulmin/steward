"""What a lane has not pushed, saved by the lane as it reports (`keep`): a row for each promise DESIGN makes.
`origin` is the lab's bare repository, and what GitHub calls it a fake `gh` says."""

import datetime
import errno
import os
import re
import shutil
import stat
import subprocess
import threading
from pathlib import Path

import pytest
from helpers import soon, steward
from lanefixtures import git
from logfixtures import LATER, T0, logged
from systemfixtures import write_script

from steward import keep, lanerecord, lanes, lanewatch

TOKEN = "ghp_" + "a1B2" * 9
DESIGN = Path(__file__).parents[1] / "docs" / "design" / "DESIGN.md"
BEAT = ("steward", "lane", "heartbeat", "--phase", "testing")


@pytest.fixture
def lab(plain, monkeypatch):
    """A project that saves work, in a repository GitHub calls private, its lanes' commits an hour old."""
    for name in ("STEWARD_CLOCK", "GIT_AUTHOR_DATE", "GIT_COMMITTER_DATE"):
        monkeypatch.setenv(name, T0)
    write_script(plain.bin / "gh", "echo private")
    config = plain.root / "project.toml"
    config.write_text(config.read_text().replace("[lanes]\n", "[lanes]\nsave_work = true\n"))
    return plain


def author(lab, did="true", *args):
    """A lane that did `did` and still runs, and its tree."""
    append = lanes.append
    with pytest.MonkeyPatch.context() as patch:
        ended = ("lane.done", "lane.exited")
        patch.setattr(lanes, "append", lambda *a, **how: a[2] in ended or append(*a, **how))
        lane = lab.worked("--kind", "author", *args, did=did)
    return lane, Path(lanerecord.record(lab.root, lane)["worktree"])


def at(minutes):
    """The clock `minutes` after an hour from the lane's start."""
    now = datetime.datetime.fromisoformat(LATER["STEWARD_CLOCK"]) + datetime.timedelta(minutes=minutes)
    return {"STEWARD_CLOCK": now.isoformat()}


def told(lab, lane, capsys, minutes=0, kind="lane.heartbeat"):
    """What the lane is told by the save of a report at that clock."""
    keep.save(lab.root, {**os.environ, **at(minutes)}, lane, kind)
    return capsys.readouterr().err


def ref(lab, lane):
    return git("for-each-ref", "--format=%(objectname)", f"refs/keep/{lane}", cwd=lab.origin)


def saved(lab, lane):
    """The files the lane's ref holds, each with its text."""
    names = git("ls-tree", "-r", "-z", "--name-only", f"refs/keep/{lane}", cwd=lab.origin).split("\0")[:-1]
    return {name: git("cat-file", "blob", f"refs/keep/{lane}:{name}", cwd=lab.origin) for name in names}


def everything(lab):
    """What each object `origin` has holds."""
    return subprocess.check_output(["git", "cat-file", "--batch-all-objects", "--batch"], cwd=lab.origin)


def files(top):
    """Every file, link and directory below `top`: its mode and its bytes."""
    found = {}
    for where, names, entries in os.walk(top):
        for name in [*names, *entries]:
            path = os.path.join(where, name)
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


def test_what_a_lane_has_not_pushed_is_taken_back_whole_and_its_tree_and_repository_stay_as_they_are(
    lab, capsys
):
    lane, tree = author(
        lab,
        "printf 'one\\r\\n' > crlf; echo x > gone; echo x > swapped; echo '*.txt text eol=crlf' >"
        " .gitattributes; git add . && git commit --quiet -m local",
    )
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
    (tree / "run").write_text("#!/bin/sh\n")
    (tree / "run").chmod(0o755)
    (tree / "link").symlink_to("nowhere/at all")

    before = files(tree), files(lab.source)
    assert told(lab, lane, capsys) == ""
    assert (files(tree), files(lab.source)) == before

    back = lab.tmp / "back"
    git("clone", "--quiet", f"file://{lab.origin}", str(back), cwd=lab.tmp)
    commands = re.search(r"(?m)^ +git fetch origin refs/keep/.+\n +git .+$", DESIGN.read_text())
    script = commands[0].replace("<lane>", lane).replace("<branch>", "taken/back")
    subprocess.run(["sh", "-ec", script], cwd=back, check=True, capture_output=True)
    assert work(back) == work(tree)
    assert git("rev-parse", "HEAD", cwd=back) == git("rev-parse", "HEAD", cwd=tree)


def test_a_lane_that_commits_and_stages_during_its_saves_notices_nothing(lab, capsys):
    lane, tree = author(lab)
    failed, stop = [], threading.Event()

    def works():
        number = 0
        while not stop.is_set():
            number += 1
            (tree / "work").write_text(f"{number}\n" * 2000)
            for command in (("add", "-A"), ("commit", "--quiet", "-m", f"work {number}")):
                done = subprocess.run(["git", *command], cwd=tree, capture_output=True, text=True)
                failed.extend([done.stderr] if done.returncode else [])

    worker = threading.Thread(target=works)
    worker.start()
    try:
        for turn in range(6):
            told(lab, lane, capsys, 10 * turn)
    finally:
        stop.set()
        worker.join()
    assert failed == []
    assert told(lab, lane, capsys, 60) == ""
    assert saved(lab, lane)["work"] == (tree / "work").read_text().strip()


def test_a_lane_saves_every_10_minutes_and_when_it_is_done(lab, capsys):
    lane, tree = author(lab)
    held = []
    for minutes, kind in ((0, "heartbeat"), (9, "heartbeat"), (10, "escalation"), (11, "done")):
        (tree / "new").write_text(f"at {minutes}")
        told(lab, lane, capsys, minutes, f"lane.{kind}")
        held.append(saved(lab, lane)["new"])
    assert held == ["at 0", "at 0", "at 10", "at 11"]


@pytest.mark.parametrize("says", ["echo public", "echo internal", "exit 1", "off"])
def test_nothing_is_sent_unless_the_project_asks_for_it_and_github_calls_the_repository_private(
    lab, capsys, says
):
    lane, tree = author(lab)
    (tree / "new").write_text("x\n")
    config = lab.root / "project.toml"
    if says == "off":
        config.write_text(config.read_text().replace("save_work = true\n", ""))
    else:
        write_script(lab.bin / "gh", says)
    assert ("not saved on GitHub: " in told(lab, lane, capsys)) == (says != "off")
    assert ref(lab, lane) == ""


CRYPT = "git config filter.crypt.clean 'tr a-z n-za-m'; "
FAILS = "git config filter.crypt.clean false; "
RULE = "echo old > db.sec; git add .; git commit -qm a; echo '*.sec filter=crypt' > .gitattributes; "
RULE += "git add .; git commit -qm c; "
EDIT = "echo plaintext > db.sec"
PLAIN = "db.sec (a git filter is named for it and did not change it"
IGNORE = "echo '*.csv' > .git-no; git config core.excludesFile $PWD/.git-no; "


@pytest.mark.parametrize(
    ("commits", "does", "names", "lacks"),
    [
        ("true", f"echo 'KEY={TOKEN}' > .env; git add .env", ".env (it, or its name, holds", TOKEN),
        ("true", "head -c 5242881 /dev/zero > huge", "huge (over 5 MB", None),
        ("true", "git init -q nested; touch nested/file", "nested (", None),
        ("true", "echo mine > git~1", "git~1 (`git add` does not take it", "mine"),
        ("true", "echo 'version https://git-lfs.github.com/spec/v1' > a", "a (in Git LFS: ", None),
        ("true", IGNORE + "echo iban > a.csv", "", "iban"),
        ("true", "git config status.showUntrackedFiles off; echo iban > a", "", "iban"),
        # What an encrypting filter encrypts is sent encrypted; what it did not is not sent at all
        (CRYPT + RULE, EDIT, "", "plaintext"),
        (RULE, EDIT, PLAIN, "plaintext"),
        (CRYPT + RULE, "rm .gitattributes; " + EDIT, PLAIN, "plaintext"),
        (CRYPT + RULE, "git config attr.tree HEAD~1; " + EDIT, PLAIN, "plaintext"),
        (FAILS + RULE, EDIT, PLAIN, "plaintext"),
    ],
    ids=[
        *("secret", "large", "nested", "refused-by-git", "lfs", "ignored", "untracked-not-shown"),
        *("encrypted", "filter-not-set-up", "rule-deleted", "rule-past-attr-tree", "filter-fails"),
    ],
)
def test_what_may_not_leave_is_left_out_and_told_at_each_save_and_the_rest_is_saved(
    lab, capsys, commits, does, names, lacks
):
    lane, tree = author(lab, commits)
    subprocess.run(["sh", "-ec", does], cwd=tree, check=True, capture_output=True)
    (tree / "README").write_text("edited\n")
    for minutes in (0, 10):
        said = told(lab, lane, capsys, minutes)
        assert f"not saved on GitHub: {names}" in said if names else said == ""
    assert saved(lab, lane)["README"] == "edited"
    assert lacks is None or lacks.encode() not in everything(lab)


@pytest.mark.parametrize("where", ["file", "message"])
def test_a_secret_in_an_unpushed_commit_stops_the_save_until_the_lane_amends_it(lab, capsys, where):
    does = {
        "file": f"echo {TOKEN} > s; git add s; git commit -qm s",
        "message": f"git commit -q --allow-empty -m {TOKEN}",
    }
    lane, tree = author(lab, does[where])
    (tree / "new").write_text("x\n")
    commit = git("rev-parse", "--short=7", "HEAD", cwd=tree)
    said = told(lab, lane, capsys)
    assert f"commit {commit}" in said and TOKEN not in said
    assert said.endswith({"file": "It is in s\n", "message": "It is in its message\n"}[where])
    assert ref(lab, lane) == ""
    (tree / "s").write_text("clean\n")
    git("add", "s", cwd=tree)
    git("commit", "--quiet", "--amend", "-m", "clean", cwd=tree)
    assert told(lab, lane, capsys, 10) == "" and "new" in saved(lab, lane)
    assert TOKEN.encode() not in everything(lab)


def test_a_committed_name_that_reads_as_a_secret_or_a_secret_a_remote_tracking_ref_holds_stops_no_save(
    lab, capsys
):
    name = "sk-loading-indicator-component.tsx"
    lane, tree = author(
        lab,
        f"echo {TOKEN} > s; git add s; git commit -qm s; git rm -q s; git commit -qm t;"
        " git update-ref refs/remotes/origin/up HEAD;"
        f" git checkout -q HEAD~1 -- s; echo x > {name}; git add .; git commit -qm again",
    )
    (tree / name).write_text("edited\n")
    assert told(lab, lane, capsys) == "" and saved(lab, lane)[name] == "edited"


@pytest.mark.parametrize(
    ("commits", "size", "does"),
    [("seq 1000 > big; git add big; git commit -qm big", 1, "push them"), ("true", 1001, "commit, ignore")],
    ids=["commits", "files"],
)
def test_more_than_a_save_reads_is_not_sent_and_the_lane_is_told_what_to_do(
    lab, capsys, monkeypatch, commits, size, does
):
    monkeypatch.setattr(keep, "ALL", 1000)
    lane, tree = author(lab, commits)
    (tree / "new").write_text("x" * size)
    assert does in told(lab, lane, capsys) and ref(lab, lane) == ""


@pytest.mark.parametrize("fails", ["GitHub hangs", "push refused", "filter hangs", "full disk", "bad config"])
def test_a_save_that_fails_raises_nothing_tells_why_and_is_tried_again_10_minutes_on(
    lab, capsys, monkeypatch, fails
):
    lane, tree = author(lab, "echo '*.r filter=slow' > .gitattributes")
    (tree / "a.r").write_text("x\n")
    git("config", "filter.slow.clean", "exec sleep 60" if fails == "filter hangs" else "cat -n", cwd=tree)
    hook, config = lab.origin / "hooks" / "pre-receive", lab.root / "project.toml"
    text = config.read_text()
    with monkeypatch.context() as broken:
        broken.setattr(keep, "WAIT", 1)
        broken.setattr(keep.github, "GH_WAIT", 1)
        if fails == "GitHub hangs":
            write_script(lab.bin / "gh", "exec sleep 60")
        elif fails == "push refused":
            write_script(hook, "echo not today >&2; exit 1")
        elif fails == "bad config":
            config.write_text(text.replace("save_work = true", "save_work = 1"))
        elif fails == "full disk":

            def full(*_):
                raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

            broken.setattr(keep.shutil, "copy2", full)
        said = {"push refused": "not today", "full disk": "No space left", "bad config": "must be a bool"}
        assert said.get(fails, "gave no answer in 1 s") in told(lab, lane, capsys)
    hook.unlink(missing_ok=True)
    config.write_text(text)
    write_script(lab.bin / "gh", "echo private")
    git("config", "filter.slow.clean", "cat -n", cwd=tree)
    assert told(lab, lane, capsys, 10) == "" and "a.r" in saved(lab, lane)


def test_a_heartbeat_killed_in_its_save_is_on_record_and_of_two_at_once_one_saves(lab):
    lane, tree = author(lab)
    (tree / "new").write_text("x\n")
    asked = lab.tmp / "asked"
    write_script(lab.bin / "gh", f"touch {asked}; exec sleep 1")
    with subprocess.Popen(BEAT, cwd=tree, env=lab.agent_env(lane) | at(0), stdout=subprocess.PIPE) as beat:
        soon(asked.exists, "the save to ask GitHub")
        beat.kill()
        assert beat.stdout.read()  # its id
    assert lab.kinds(lane)[-1] == "lane.heartbeat"
    write_script(lab.bin / "gh", "echo private")
    how = {"cwd": tree, "env": lab.agent_env(lane) | at(1), "stderr": subprocess.PIPE}
    beats = [subprocess.Popen(BEAT, **how) for _ in range(2)]
    assert [(beat.communicate()[1], beat.returncode) for beat in beats] == [(b"", 0)] * 2
    kinds = lab.kinds(lane)
    assert (kinds.count("lane.heartbeat"), kinds.count("lane.saved")) == (3, 1) and "new" in saved(lab, lane)


@pytest.mark.parametrize("ends", ["pushed", "holds work", "lost"])
def test_only_a_retire_that_removed_the_tree_deletes_the_ref(lab, capsys, ends):
    lane, tree = author(lab, "echo x > work; git add work; git commit --quiet -m work")
    assert told(lab, lane, capsys) == "" and ref(lab, lane)
    # Fetched into the lane's own repository, the ref is still no push of its work
    git("fetch", "--quiet", f"file://{lab.origin}", f"refs/keep/{lane}", cwd=lab.source)
    if ends != "holds work":
        git("push", "--quiet", f"file://{lab.origin}", "HEAD:refs/heads/up", cwd=tree)
    if ends == "lost":
        shutil.rmtree(tree)
    retired = steward("lane", "retire", lane, cwd=lab.root)
    kept = ends == "holds work"
    assert (retired.returncode, tree.exists()) == (int(kept), kept)
    assert (ref(lab, lane) == "") == (ends == "pushed")


def test_unpushed_names_no_commit_a_save_holds_and_else_gives_the_reason(lab, capsys):
    lane, tree = author(lab, "git commit --quiet --allow-empty -m work")
    told(lab, lane, capsys)
    lanewatch._tick_lanes(lab.root, {**os.environ, **at(0)})
    assert logged(lab.root, "lane.unpushed") == []
    git("commit", "--quiet", "--allow-empty", "-m", TOKEN, cwd=tree)
    told(lab, lane, capsys, 10)
    lanewatch._tick_lanes(lab.root, {**os.environ, **at(10)})
    (event,) = logged(lab.root, "lane.unpushed")
    text = event["data"]["text"]
    assert (
        text.startswith("1 commits not pushed, ") and ". not saved on GitHub: all of it, as commit " in text
    )


def test_a_save_in_the_middle_of_a_rebase_holds_the_commits_it_has_not_reached(lab, capsys):
    lane, tree = author(
        lab,
        "for each in 1 2; do git commit -q --allow-empty -m $each; done; git checkout -q --detach HEAD~1",
    )
    tip = git("rev-parse", lanerecord.record(lab.root, lane)["branch"], cwd=tree)
    assert told(lab, lane, capsys) == ""
    assert git("merge-base", tip, f"refs/keep/{lane}", cwd=lab.origin) == tip


def test_a_codex_lane_pushes_by_https_as_ssh_does_not_start_in_its_sandbox(lab, capsys):
    lane, tree = author(lab, "true", "--agent", "codex")
    git("config", "remote.origin.url", "git@github.com:kulmin/app.git", cwd=lab.source)
    write_script(lab.bin / "ssh", "exit 255")
    (tree / "new").write_text("x\n")
    assert told(lab, lane, capsys) == "" and "new" in saved(lab, lane)
