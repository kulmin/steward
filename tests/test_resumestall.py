"""How long `steward resume` lets a git that moves a whole repository run: as long as it progresses on disk,
whatever its whole time or what it prints (`gitrun.GIT_STALL`)."""

import os
import shutil
import subprocess
import sys
import time

import pytest
import resumefixtures
from lanefixtures import git
from resumefixtures import AGAIN, HELD, moved, pushed, resume, submodule
from systemfixtures import write_script

from steward import children, gitrun

# The fixtures of resume's tests
lab = resumefixtures.lab
syncthing = resumefixtures.syncthing
taker = resumefixtures.taker

# How a fake git starts each step (`bounds`), 20 ms after the last one at least: a later mtime on any clock
STEP = 'step() { while sleep 0.02; [ ! -e "$waiting" ]; do :; done; }; '


@pytest.fixture
def bounds(lab, monkeypatch):
    """The time bound of steward's waits on a git, passed by what the git did, never by the clock, so no pause
    of the host fails a row: `lab.waiting` is there from when steward, which has looked at the git directory,
    waits, and the git's side of the row, which waits for that before each step, deletes it once the step is
    on disk, which ends the bound. The clock steward reads moves on by each. Returns each bound that passed
    so. A step that never comes fails the row."""
    waiting = lab.waiting = lab.tmp / "waiting"
    passed, communicate, clock = [], children.Leader.communicate, time.monotonic

    def wait(child, input=None, timeout=None):
        waiting.touch()
        try:
            for _ in range(3000):  # 60 s, counted in looks, which a pause of the whole host does not use up
                try:
                    return communicate(child, input, 0.02)
                except subprocess.TimeoutExpired:
                    if not waiting.exists():
                        passed.append(timeout)
                        raise
            pytest.fail("the git steward waits on made no step in 60 s")
        finally:
            waiting.unlink(missing_ok=True)

    monkeypatch.setattr(children.Leader, "communicate", wait)
    monkeypatch.setattr(time, "monotonic", lambda: clock() + len(passed) * gitrun.GIT_STALL)
    return passed


@pytest.mark.parametrize("limit", [None, "1000"])
def test_a_resume_runs_each_git_that_progresses_to_its_end_however_little_git_says(
    lab, taker, capsys, bounds, limit
):
    # Origin sends each pack in parts (`uploadpack.packObjectsHook`), one a bound, the next once steward waits
    # again after this one reached the pack in progress, so each transfer below takes three bounds or more,
    # with git silent through the fetches but for the remote's first lines; and with the owner's
    # `fetch.unpackLimit` past each pack's count, which would send it to unpack-objects
    submodule(lab)
    if limit:
        git("config", "--global", "fetch.unpackLimit", limit, cwd=lab.tmp)
    transport = f"url.file://{lab.origin}.insteadOf"  # a clone by a path alone links the objects, no pack
    git("config", "--global", transport, "https://github.com/kulmin/app.git", cwd=lab.tmp)
    big = [(f"big{n}", os.urandom(3_600_000)) for n in range(2)]
    (lab.seed / "big").write_bytes(big[0][1])
    git("add", "big", cwd=lab.seed)
    git("commit", "--quiet", "-m", "big", cwd=lab.seed)
    git("push", "--quiet", "origin", "HEAD:main", cwd=lab.seed)
    throttle = lab.tmp / "throttle.py"
    throttle.write_text(f"""import glob, os, sys, time
def received():
    packs = glob.glob({str(taker / "src/**/tmp_pack_*")!r}, recursive=True, include_hidden=True)
    return sum(map(os.path.getsize, packs))
while len(part := sys.stdin.buffer.read(900_000)) == 900_000:
    while not os.path.exists({str(lab.waiting)!r}):
        time.sleep(0.02)
    before = received()
    sys.stdout.buffer.write(part)
    sys.stdout.buffer.flush()
    while received() <= before:
        time.sleep(0.02)
    os.unlink({str(lab.waiting)!r})
sys.stdout.buffer.write(part)
""")
    hook = write_script(lab.tmp / "throttled", f'"$@" | {sys.executable} {throttle}')

    def throttled():
        """A resume, and no git of the test's own, with each pack in parts."""
        bounds.clear()
        git("config", "--global", "uploadpack.packObjectsHook", str(hook), cwd=lab.tmp)
        resume(capsys)
        git("config", "--global", "--unset", "uploadpack.packObjectsHook", cwd=lab.tmp)
        assert len(bounds) >= 3 and set(bounds) == {gitrun.GIT_STALL}, bounds

    app = taker / "src" / "app"
    throttled()  # the app's clone
    (lab.seed / "big").write_bytes(big[1][1])
    git("commit", "--quiet", "-am", "bigger", cwd=lab.seed)
    git("push", "--quiet", "origin", "HEAD:main", cwd=lab.seed)
    moved(lab, big[0])
    throttled()  # the app's fetch
    git("merge", "--quiet", "--ff-only", "origin/main", cwd=app)
    throttled()  # the submodule's
    assert (app / "big").read_bytes() == big[1][1]
    assert git("rev-parse", "HEAD", cwd=app / "sub") == git("rev-parse", "main", cwd=lab.tmp / "sub.git")


@pytest.mark.parametrize("state", ["clone", "fetch", "tool", "submodule"])
def test_a_resume_bounds_each_git_that_moves_a_whole_repository_by_its_progress(
    lab, taker, capsys, bounds, fake_bin, state
):
    # A git whose git directory does not grow for a bound stalls, after it grew once in the first too: its
    # fake would outlive the second
    if state == "submodule":  # one to update, as resume updates none where there is none
        submodule(lab)
    if state == "tool":  # a commit to fetch, as resume fetches none while the tool is at origin's
        pushed(lab, {"more": "theirs\n"})
    on = {
        "clone": '*" clone "*kulmin/app*',
        "fetch": '*" fetch "*kulmin/app*',
        "tool": '*" fetch "*kulmin/steward*',
        "submodule": '*" submodule update "*',
    }[state]
    grown = (
        f'waiting="{lab.waiting}"; {STEP}for at; do :; done; [ "$at" = "${{at%.clone}}" ] && at=$PWD; step; '
        'mkdir -p "$at/.git/objects"; head -c 4096 /dev/zero > "$at/.git/objects/once"; rm "$waiting"; '
        'step; rm "$waiting"; step; exit'
    )
    write_script(fake_bin / "git", f'case " $* " in {on}) {grown} ;; esac\nexec {shutil.which("git")} "$@"')
    said = resume(capsys, code=1).err
    cwd = {"clone": taker / "src", "tool": lab.tool}.get(state, taker / "src" / "app")
    grows = {"clone": taker / "src" / ".app.clone", "tool": lab.tool / ".git"}.get(state, cwd / ".git")
    held = HELD if state in ("fetch", "submodule") else ""
    assert f" in {cwd} made no progress in {gitrun.GIT_STALL} s: {grows} did not change{held}{AGAIN}" in said
    assert bounds == [gitrun.GIT_STALL] * 2
    assert {"tool": "kulmin/steward", "submodule": "git submodule update"}.get(state, "kulmin/app") in said


def test_a_resume_counts_any_change_of_a_git_directory_as_progress(lab, taker, capsys, bounds, fake_bin):
    # Before git's own fetch, one change a bound: 2 MB come; a file of a size that stays is written anew; the
    # owner's gc deletes the 2 MB, so the directory shrinks; then only a rename moves a directory's mtime, as
    # git's rename of a whole pack does: in the git directory itself, then in one in it
    changes = [
        'head -c 2000000 /dev/zero > "$o/old"; echo same > "$o/same"',
        'echo same > "$o/same"',
        'rm "$o/old"',
        'mv "$o/same" "$g/same"',
        'mv "$g/same" "$g/moved"; mv "$g/moved" "$g/same"',
        'mv "$g/same" "$o/same"',
        'mv "$o/same" "$o/moved"; mv "$o/moved" "$o/same"',
    ]
    steps = "".join(f'step; {change}; rm "$waiting"; ' for change in changes)
    fake = f'waiting="{lab.waiting}"; {STEP}g="$PWD/.git"; o="$g/objects"; {steps}step'
    on = '*" fetch "*kulmin/app*'
    write_script(fake_bin / "git", f'case " $* " in {on}) {fake} ;; esac\nexec {shutil.which("git")} "$@"')
    resume(capsys)
    assert bounds == [gitrun.GIT_STALL] * len(changes)
    main = git("rev-parse", "main", cwd=lab.origin)
    assert git("rev-parse", "refs/remotes/origin/main", cwd=taker / "src" / "app") == main
