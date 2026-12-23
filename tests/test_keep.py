"""What a lane has not pushed, saved by the lane as it reports (`keep`): a row for each promise DESIGN makes.
`origin` is the lab's bare repository, and what GitHub calls it a fake `gh` says."""

import datetime
import errno
import fcntl
import os
import re
import shutil
import stat
import subprocess
import threading
from pathlib import Path
from unittest.mock import Mock

import pytest
from gitfixtures import APP
from helpers import soon, steward
from lanefixtures import git
from logfixtures import LATER, T0, logged
from systemfixtures import write_script

from steward import keep, lanerecord, lanes, lanewatch

TOKEN = "ghp_" + "a1B2" * 9
LEAK = f"echo {TOKEN} > s; git add s; git commit -qm s"
REMOVED = LEAK + "; git rm -q s; git commit -qm t; "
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
            link, below = os.path.islink(path), os.path.isdir(path)
            held = os.readlink(path) if link else None if below else Path(path).read_bytes()
            found[os.path.relpath(path, top)] = (mode, held)
    return found


def work(tree):
    """The files of `tree` as git keeps them: each one's kind, whether it is executable, and its bytes."""
    return {
        name: (stat.S_IFMT(mode), bool(mode & 0o100), held)
        for name, (mode, held) in files(tree).items()
        if name.split("/")[0] != ".git"
    }


def test_unpushed_work_is_taken_back_whole_and_the_tree_and_repository_stay_as_they_are(lab, capsys):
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
def test_nothing_is_sent_unless_the_project_asks_and_github_calls_the_repository_private(lab, capsys, says):
    lane, tree = author(lab)
    (tree / "new").write_text("x\n")
    config = lab.root / "project.toml"
    if says == "off":
        config.write_text(config.read_text().replace("save_work = true\n", ""))
    else:
        write_script(lab.bin / "gh", says)
    assert ("not saved on GitHub: " in told(lab, lane, capsys)) == (says != "off")
    assert ref(lab, lane) == ""


IGNORE = "echo '*.csv' > .git-no; git config core.excludesFile $PWD/.git-no; "
LFS = "echo 'a filter=lfs' > .gitattributes; echo 'version https://git-lfs.github.com/spec/v1' > a"
NESTED = "git init -q deps; git -C deps commit -q --allow-empty -m 1; git add deps; git commit -qm 1; "
NESTED += "for each in 'ignore all' 'path deps'; do git config -f .gitmodules submodule.deps.$each; done"


@pytest.mark.parametrize(
    ("commits", "does", "names", "lacks"),
    [
        ("true", f"echo 'KEY={TOKEN}' > .env; git add .env", ".env (it, or its name, holds", TOKEN),
        ("true", "head -c 5242881 /dev/zero > huge", "huge (over 5 MB", None),
        ("true", "git init -q nested; echo '* filter=x' > nested/.gitattributes", "nested (", None),
        ("true", "echo mine > git~1", "git~1 (`git add` does not take it", "mine"),
        ("true", LFS, "a (in Git LFS: ", None),
        ("true", f"echo x > {TOKEN}", "steward withheld what it did not write", TOKEN),
        (NESTED, "git -C deps commit -q --allow-empty -m 2", "deps (", None),
        ("true", IGNORE + "echo iban > a.csv", "", "iban"),
        ("true", "git config status.showUntrackedFiles off; echo iban > a", "", "iban"),
        ("true", "mkdir no; echo no > .gitignore; umask 777; touch no/.gitattributes", "", None),
    ],
    ids=[
        *("secret", "large", "nested", "refused-by-git", "lfs", "secret-name", "submodule-not-shown"),
        *("ignored", "untracked-not-shown", "ignored-unreadable"),
    ],
)
def test_what_may_not_leave_is_told_and_the_rest_saved(lab, capsys, commits, does, names, lacks):
    lane, tree = author(lab, commits)
    subprocess.run(["sh", "-ec", does], cwd=tree, check=True, capture_output=True)
    (tree / "README").write_text("edited\n")
    for minutes in (0, 10):
        said = told(lab, lane, capsys, minutes)
        assert f"not saved on GitHub: {names}" in said if names else said == ""
    assert git("cat-file", "blob", f"refs/keep/{lane}:README", cwd=lab.origin) == "edited"
    assert lacks is None or lacks.encode() not in everything(lab)


RULE = "echo '*.sec filter=crypt' > "


@pytest.mark.parametrize(
    "does",
    [
        RULE + ".gitattributes; git add .; git commit -qm rule; git rm -q .gitattributes",
        RULE + ".gitattributes; git add .; git commit -qm rule; git checkout -q --detach HEAD~1",
        RULE + ".gitattributes; git add .; rm .gitattributes",
        "mkdir in; echo x > in/new; " + RULE + "in/.gitattributes; echo .gitattributes > in/.gitignore",
        RULE + "$(git rev-parse --git-path info/attributes)",
        RULE + "../rules; git config core.attributesFile $PWD/../rules",
        RULE + ".gitattributes; git add .; git config attr.tree $(git write-tree); git rm -qf .gitattributes",
        "touch .gitattributes; git add .; echo '[attr]secret diff filter=lfs-crypt' > .gitattributes",
        RULE + ".gitattributes; git add .; git tag rule $(git write-tree); git rm -qf .gitattributes",
        f"mkdir a b; touch a/x b/x; {RULE} b/.gitattributes;"  # one tree to git, which names it `a` alone
        " echo .gitattributes > .gitignore; git add .; git commit -qm new",
    ],
    ids=["HEAD", "branch", "index", "tree", "info", "owner", "attr.tree", "macro", "source", "commits-alone"],
)
def test_nothing_is_saved_where_any_attributes_name_a_filter_but_lfs(lab, capsys, monkeypatch, does):
    lane, tree = author(lab)
    assert told(lab, lane, capsys, -10) == ""  # nothing to save, nothing to tell
    (tree / "new").write_text("x\n")
    subprocess.run(["sh", "-ec", does], cwd=tree, check=True, capture_output=True)
    monkeypatch.setenv("GIT_ATTR_SOURCE", git("tag", cwd=tree))
    assert "a git filter other than Git LFS is named in " in told(lab, lane, capsys) and ref(lab, lane) == ""


def test_the_lanes_config_from_its_environment_says_what_it_ignores(lab, capsys, monkeypatch):
    lane, _ = author(lab, "touch a.csv new")
    (lab.tmp / "ignored").write_text("*.csv\n")
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", f"'core.excludesfile'='{lab.tmp / 'ignored'}'")
    assert told(lab, lane, capsys) == "" and {*saved(lab, lane)} & {"a.csv", "new"} == {"new"}


def test_a_save_goes_to_the_repository_github_was_asked_about_whatever_config_says(lab, capsys, monkeypatch):
    other = lab.tmp / "other.git"
    git("clone", "--quiet", "--bare", str(lab.origin), str(other), cwd=lab.tmp)
    does = "touch new; for key in insteadOf pushInsteadOf; do git config url.%s.$key %s; done"
    lane, _ = author(lab, does % (other, APP))
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", f"'url.{other}.insteadOf'='{APP}'")
    assert told(lab, lane, capsys) == "" and "new" in saved(lab, lane)
    assert git("for-each-ref", "refs/keep", cwd=other) == ""


def test_the_commits_that_were_read_are_the_ones_that_are_sent(lab, capsys, monkeypatch):
    graft = "git config advice.graftFileDeprecated false; echo $(git rev-parse HEAD HEAD~2) > "
    lane, tree = author(lab, REMOVED + graft + "$(git rev-parse --git-path info/grafts)")
    run, amends = keep.gitrun.git, ["sh", "-ec", "echo x > s; git add s; git commit -q --amend -m x"]

    def amended(*args, **how):
        said = run(*args, **how)
        if args[-2:] == ("rev-parse", "HEAD"):
            subprocess.run(amends, cwd=tree, check=True)
        return said

    monkeypatch.setattr(keep.gitrun, "git", amended)
    assert "holds a secret-shaped string" in told(lab, lane, capsys)
    assert TOKEN.encode() not in everything(lab)


@pytest.mark.parametrize("where", ["file", "message", "another remote"])
def test_a_secret_in_an_unpushed_commit_stops_the_save_until_the_lane_amends_it(lab, capsys, where):
    message = f"git commit -q --allow-empty -m {TOKEN}"
    up = "; git init -q --bare ../o; git remote add o $PWD/../o; git push -q o HEAD:refs/heads/up"
    lane, tree = author(lab, {"file": LEAK, "message": message, "another remote": LEAK + up}[where])
    (tree / "new").write_text("x\n")
    commit = git("rev-parse", "--short=7", "HEAD", cwd=tree)
    said = told(lab, lane, capsys)
    assert f"commit {commit}" in said and TOKEN not in said
    assert said.endswith("It is in its message\n" if where == "message" else "It is in s\n")
    assert ref(lab, lane) == ""
    (tree / "s").write_text("clean\n")
    git("add", "s", cwd=tree)
    git("commit", "--quiet", "--amend", "-m", "clean", cwd=tree)
    assert told(lab, lane, capsys, 10) == "" and "new" in saved(lab, lane)
    assert TOKEN.encode() not in everything(lab)


def test_a_name_in_a_commit_or_a_secret_origin_has_stops_no_save(lab, capsys):
    name = "sk-loading-indicator-component.tsx"
    again = f"git checkout -q HEAD~1 -- s; echo x > {name}; git add .; git commit -qm again"
    lane, tree = author(lab, REMOVED + "git update-ref refs/remotes/origin/up HEAD; " + again)
    (tree / name).write_text("edited\n")
    assert told(lab, lane, capsys) == "" and saved(lab, lane)[name] == "edited"


@pytest.mark.parametrize(
    ("commits", "size", "does"),
    [("seq 1000 > big; git add big; git commit -qm big", 1, "push them"), ("true", 1001, "commit, ignore")],
    ids=["commits", "files"],
)
def test_more_than_a_save_reads_is_not_sent_but_told(lab, capsys, monkeypatch, commits, size, does):
    monkeypatch.setattr(keep, "ALL", 1000)
    lane, tree = author(lab, commits)
    (tree / "new").write_text("x" * size)
    assert does in told(lab, lane, capsys) and ref(lab, lane) == ""


FAILS = {  # and what each says
    **dict.fromkeys(("GitHub hangs", "filter hangs"), "gave no answer in "),
    **{"push refused": "not today", "full disk": "No space left", "bad config": "must be a bool"},
    "TMPDIR in the tree": "set TMPDIR to",
}


@pytest.mark.parametrize("fails", FAILS)
def test_a_save_that_fails_raises_nothing_tells_why_and_is_tried_again(lab, capsys, monkeypatch, fails):
    lane, tree = author(lab, "echo '*.r filter=lfs' > .gitattributes")
    (tree / "a.r").write_text("x\n")
    git("config", "filter.lfs.clean", "exec sleep 60" if fails == "filter hangs" else "cat -n", cwd=tree)
    hook, config = lab.origin / "hooks" / "pre-receive", lab.root / "project.toml"
    text = config.read_text()
    with monkeypatch.context() as broken:
        broken.setattr(keep, "LONGEST", 5 if "hangs" in fails else keep.LONGEST)
        if fails == "GitHub hangs":
            write_script(lab.bin / "gh", "exec sleep 60")
        elif fails == "push refused":
            write_script(hook, "echo not today >&2; exit 1")
        elif fails == "bad config":
            config.write_text(text.replace("save_work = true", "save_work = 1"))
        elif fails == "full disk":
            full = OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
            broken.setattr(keep.shutil, "copy2", Mock(side_effect=full))
        elif fails == "TMPDIR in the tree":  # where a killed save's scratch would go with the next
            broken.setattr(keep.tempfile, "tempdir", str(tree))
        assert FAILS[fails] in told(lab, lane, capsys) and ref(lab, lane) == ""
    hook.unlink(missing_ok=True)
    config.write_text(text)
    write_script(lab.bin / "gh", "echo private")
    git("config", "filter.lfs.clean", "cat -n", cwd=tree)
    assert told(lab, lane, capsys, 10) == "" and "a.r" in saved(lab, lane)


def test_a_heartbeat_killed_in_its_save_is_on_record_and_of_two_at_once_one_saves(lab):
    lane, tree = author(lab)
    (tree / "new").write_text("x\n")
    asked = lab.tmp / "asked"
    write_script(lab.bin / "gh", f"touch {asked}; exec sleep 1")
    env = lab.agent_env(lane) | at(0) | {"TMPDIR": str(lab.tmp)}  # where the killed one leaves its scratch
    with subprocess.Popen(BEAT, cwd=tree, env=env, stdout=subprocess.PIPE) as beat:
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


def test_a_save_that_does_not_get_the_lock_saves_nothing_and_a_done_waits_for_it(lab, capsys, monkeypatch):
    lane, tree = author(lab)
    (tree / "new").write_text("x\n")
    monkeypatch.setattr(keep, "WAIT", 0)
    lock = os.open(lanerecord.record(lab.root, lane)["gitdir"], os.O_RDONLY)
    fcntl.flock(lock, fcntl.LOCK_EX)
    assert "another save began" in told(lab, lane, capsys) and ref(lab, lane) == ""
    threading.Timer(1, os.close, [lock]).start()
    assert told(lab, lane, capsys, kind="lane.done") == "" and "new" in saved(lab, lane)


@pytest.mark.parametrize(
    ("ends", "goes"),
    [
        *(("pushed", True), ("unrecorded", True), ("resumed, pushed", True)),
        *(("resumed", False), ("branch left", False), ("holds work", False), ("lost", False)),
    ],
)
def test_a_retire_deletes_the_ref_once_origin_holds_every_commit(lab, capsys, ends, goes):
    write_script(lab.bin / "gh", 'case "$*" in *visibility) echo private ;; *) echo "[]" ;; esac')
    lane, tree = author(lab, "echo x > work; git add work; git commit --quiet -m work", "--pr", "7")
    if ends == "unrecorded":  # its push landed, and the answer did not
        git("push", "--quiet", f"file://{lab.origin}", f"HEAD:refs/keep/{lane}", cwd=tree)
    else:
        assert told(lab, lane, capsys) == ""
    assert ref(lab, lane)
    # Fetched into the lane's own repository, the ref is still no push of its work
    git("fetch", "--quiet", f"file://{lab.origin}", f"refs/keep/{lane}", cwd=lab.source)
    if ends in ("pushed", "unrecorded", "resumed, pushed", "lost"):
        git("push", "--quiet", f"file://{lab.origin}", "HEAD:refs/heads/up", cwd=tree)
    if "resumed" in ends:
        lab.started("--kind", "author", "--pr", "7", "--resume", lane, "--agent-stopped")
    elif ends == "branch left":
        git("checkout", "--quiet", "--detach", "HEAD~1", cwd=tree)
    elif ends == "lost":
        shutil.rmtree(tree)
    retired = steward("lane", "retire", lane, cwd=lab.root)
    kept = ends == "holds work"
    assert (retired.returncode, tree.exists()) == (int(kept), kept), retired.stderr
    assert (ref(lab, lane) == "") == goes


def test_unpushed_names_no_commit_a_save_holds_and_else_gives_the_reason(lab, capsys):
    lane, tree = author(lab, "git commit --quiet --allow-empty -m work")
    config = lab.root / "project.toml"
    text = config.read_text()
    told(lab, lane, capsys)
    lanewatch._tick_lanes(lab.root, {**os.environ, **at(0)})
    assert logged(lab.root, "lane.unpushed") == []
    config.write_text(text.replace("save_work = true\n", ""))  # given up, its refs are deleted by hand
    lanewatch._tick_lanes(lab.root, {**os.environ, **at(0)})
    config.write_text(text)
    git("commit", "--quiet", "--allow-empty", "-m", TOKEN, cwd=tree)
    told(lab, lane, capsys, 10)
    lanewatch._tick_lanes(lab.root, {**os.environ, **at(10)})
    given_up, event = (each["data"]["text"] for each in logged(lab.root, "lane.unpushed"))
    assert re.fullmatch("1 commits not pushed, the oldest for [0-9hm]+", given_up)
    assert event.startswith("1 commits not pushed, ")
    assert ". not saved on GitHub: all of it, as commit " in event


def test_a_save_in_the_middle_of_a_rebase_holds_the_commits_it_has_not_reached(lab, capsys):
    stops = "for each in 1 2; do git commit -q --allow-empty -m $each; done; git checkout -q --detach HEAD~1"
    lane, tree = author(lab, stops)
    tip = git("rev-parse", lanerecord.record(lab.root, lane)["branch"], cwd=tree)
    assert told(lab, lane, capsys) == ""
    assert git("merge-base", tip, f"refs/keep/{lane}", cwd=lab.origin) == tip


def test_a_codex_lane_pushes_by_https_as_ssh_does_not_start_in_its_sandbox(lab, capsys):
    lane, tree = author(lab, "true", "--agent", "codex")
    git("config", "remote.origin.url", "git@github.com:kulmin/app.git", cwd=lab.source)
    write_script(lab.bin / "ssh", "exit 255")
    (tree / "new").write_text("x\n")
    assert told(lab, lane, capsys) == "" and "new" in saved(lab, lane)
