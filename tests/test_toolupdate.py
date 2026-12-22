"""Step 1 of `steward resume` (`toolupdate`): the tool's checkout pulled, and installed again only when it
changed, one project at a time, a merge whose write fails undone, and its files changed only while no
steward loads them."""

import errno
import fcntl
import os
import shutil
import signal
import subprocess
import sys
from pathlib import Path

import pytest
import resumefixtures
from helpers import CHECKOUT, soon
from lanefixtures import WAIT, git
from leasefixtures import commit
from resumefixtures import (
    TAKER,
    Execed,
    installs,
    logged,
    pushed,
    renewing,
    resume,
    sync,
    tool_kinds,
    untaken,
)
from systemfixtures import signal_self, write_script

from steward import cli, owngit, toolupdate, toolwatch
from steward import renewal as renewal_module

# The fixtures of resume's tests
lab = resumefixtures.lab
syncthing = resumefixtures.syncthing
taker = resumefixtures.taker
launcher = resumefixtures.launcher


def test_a_resume_on_a_fresh_machine_runs_the_tools_own_install_past_its_doctor_s_fail_to_the_end(
    lab, launcher, taker, capfd
):
    # The tool's real `install` (#454): a fresh machine has never installed it for the project, so step 1 runs
    # it, and the doctor it ends with, on the project root of the tool's checkout (#646), FAILs here until
    # step 3 takes the lease. Its exit is install's own, so resume goes on to the end
    pushed(lab, {"install": (CHECKOUT / "install").read_text()}, "the real install")
    git("pull", "--quiet", "--ff-only", cwd=lab.tool)  # the tool as the owner cloned it, so no run again
    said = resume(capfd)
    assert "\nFAIL  lease " in said.out  # the doctor `install` ran, before step 3
    head = git("rev-parse", "HEAD", cwd=lab.tool)
    assert (taker / "local" / "installed").read_text() == f"{head}\n"
    assert said.out.endswith("resumed: this machine coordinates the project now\n")
    assert commit(lab.origin)[1][2:4] == [f"host: {TAKER}", "epoch: 2"]


@pytest.mark.parametrize("state", ["detached", "unknown", "diverged", "install", "pulled", "tagged", "tail"])
def test_a_resume_pulls_the_tool_and_installs_it_again_only_when_it_changed(
    lab, taker, capsys, monkeypatch, state
):
    def pushed(script):
        write_script(lab.tool_seed / "install", script)
        git("commit", "--quiet", "-am", "tool", cwd=lab.tool_seed)
        git("push", "--quiet", "origin", "HEAD:main", cwd=lab.tool_seed)
        return git("rev-parse", "HEAD", cwd=lab.tool_seed)

    broken = lab.tmp / "broken"
    if state == "detached":
        git("checkout", "--quiet", "--detach", cwd=lab.tool)
    elif state == "unknown":
        git("checkout", "--quiet", "-b", "mine", cwd=lab.tool)
    elif state == "diverged":
        pushed("exit 0")
        git("commit", "--quiet", "--allow-empty", "-m", "mine", cwd=lab.tool)
    elif state == "install":  # it fails until the cause outside the tool is gone, at the same commit
        broken.touch()
        pushed(f'[ -e "{broken}" ] && exit 3\ngit rev-parse HEAD >> "{lab.installs}"')
    elif state == "tagged":  # a tag of its branch's name: the branch is still `main`, never `heads/main`
        git("tag", "main", cwd=lab.tool)
        resume(capsys)
        assert installs(lab) == [git("rev-parse", "HEAD", cwd=lab.tool)]
        return
    elif state == "tail":  # a branch whose name ends in its branch's, ahead of it: never pulled, never run
        head = git("rev-parse", "HEAD", cwd=lab.tool)
        write_script(lab.tool_seed / "install", "exit 5")
        git("commit", "--quiet", "-am", "a lane's", cwd=lab.tool_seed)
        git("push", "--quiet", "origin", "HEAD:refs/heads/a/refs/heads/main", cwd=lab.tool_seed)
        monkeypatch.setattr(os, "execv", lambda *args: pytest.fail(f"ran again: {args}"))
        resume(capsys)
        assert git("rev-parse", "HEAD", cwd=lab.tool) == head and installs(lab) == [head]
        return
    if state == "pulled":
        resume(capsys)

        def execv(path, argv):
            raise Execed(path, argv)

        # Changed: installed, then run again from the start on the new code, before any other step, with the
        # same arguments, the owner's `--steal` and words too
        monkeypatch.setattr(os, "execv", execv)
        launcher = [sys.executable, str(lab.tool / "bin" / "steward"), "resume", "--project", str(taker)]
        for given in ([], ["--steal", "--reason", "the owner: it died"]):
            head = pushed(f'# a change {len(given)}\ngit rev-parse HEAD >> "{lab.installs}"')
            with pytest.raises(Execed) as execed:
                cli.main(["resume", *given])
            assert execed.value.args == (sys.executable, [*launcher, *given])
            assert git("rev-parse", "HEAD", cwd=lab.tool) == head and installs(lab)[-1] == head
            assert capsys.readouterr().out.endswith("tool: changed, so resume runs again on the new code\n")
        resume(capsys)  # the run on the new code: unchanged, no install and no run again
        assert len(installs(lab)) == 3
        monkeypatch.setattr(
            renewal_module, "_LOADED", []
        )  # another's merge came between this run's load and its look
        with pytest.raises(Execed):
            cli.main(["resume"])
        return
    said = resume(capsys, code=1).err
    tool = f"steward resume: {lab.tool}, the tool's own checkout,"
    again = "; `steward resume` again is safe"
    assert said == {
        "detached": f"{tool} is on no branch, so steward cannot tell what to pull; finish or abort a "
        "rebase or a bisect there, if one is under way; else keep its commits on a branch (`git branch "
        "<name>`), then switch back to the branch it followed (`git switch <branch>`)"
        f"{again}\n",
        "unknown": f"steward resume: origin has no branch of the name {lab.tool}'s is, so steward cannot "
        "tell what to pull; switch back to the branch it followed (`git switch <branch>`)"
        f"{again}. Its branch: mine\n",
        "install": f"steward resume: the tool's `install` exited 3; run {lab.tool / 'install'} and correct "
        f"what it says{again}\n",
    }.get(state, said)
    assert untaken(lab) and not installs(lab)
    if state == "diverged":
        assert said.startswith(f"{tool} cannot fast-forward to its branch on origin, for the cause git names")
        assert "then rebase onto origin's (`git pull --rebase`)" in said and ". Git said: " in said
    if state == "install":
        broken.unlink()
        resume(capsys)
        assert installs(lab) == [git("rev-parse", "HEAD", cwd=lab.tool)]


def test_a_merge_whose_write_fails_leaves_each_file_as_it_was_and_arrives_once_writes_work(lab, monkeypatch):
    def tick():
        toolwatch._tick(lab.root, dict(os.environ))
        return [event["data"]["text"] for event in logged(lab.root, "tool.stuck")]

    def held():
        files = [path for path in lab.tool.rglob("*") if ".git" not in path.parts and path.is_file()]
        return {path: path.read_text() for path in files}, git("status", "--porcelain", cwd=lab.tool)

    for name in ("gone", "real", "shut"):
        (lab.tool_seed / name).mkdir()
    links = [lab.tool_seed / name for name in ("link", "shut/link")]  # the merge makes each a directory
    for link in links:
        link.symlink_to(lab.tool / "real")
    ready = f"print({renewal_module.HOLDS!r})"
    olds = {name: "old\n" for name in ("gone/a", "more", "real/a", "shut/a", "thing")}
    old = pushed(lab, {"bin/steward": ready, **olds})
    assert tick() == [] and git("rev-parse", "HEAD", cwd=lab.tool) == old
    (lab.tool / "mine").write_text("a hand's\n")
    left = lab.tool / ".git" / "steward-old"  # by an update that was killed
    left.mkdir()
    (left / "0").write_text("older\n")
    before = held()
    shutil.rmtree(lab.tool_seed / "gone")
    (lab.tool_seed / "fresh").mkdir()
    (lab.tool_seed / "thing").unlink()
    (lab.tool_seed / "thing" / "in").mkdir(parents=True)
    for link in links:
        link.unlink()
        link.mkdir()
    news = ("fresh/a", "link/a", "more", "shut/a", "shut/link/a", "thing/in/a")
    head = pushed(lab, {name: "new\n" for name in news})
    (lab.tool / "shut").chmod(0o555)  # git deletes, adds and replaces the others, then fails here
    replace = os.replace

    # macOS refuses a rename in a directory it may not write, where Linux takes one between two links of one
    # file as done (#614)
    def macos(source, target, **at):
        if not at and not os.access(Path(target).parent, os.W_OK):
            raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), source, None, target)
        replace(source, target, **at)

    monkeypatch.setattr(os, "replace", macos)
    try:
        (text,) = tick()
        assert ". A write that failed: clear what" in text and "shut/a" in text.partition("Git said")[2]
        assert "Not put back" not in text
        assert held() == before and git("rev-parse", "HEAD", cwd=lab.tool) == old
        assert not (lab.tool / "fresh").exists() and not left.exists()
        run = owngit.source_git

        def narrow(*args, **kwargs):  # git makes `thing`, then can make nothing in it
            mask = os.umask(0o222 if "merge" in args else 0o022)
            try:
                return run(*args, **kwargs)
            finally:
                os.umask(mask)

        with monkeypatch.context() as masked:
            masked.setattr(owngit, "source_git", narrow)
            assert len(tick()) == 1
        assert held() == before and not (lab.tool / "fresh").exists()

        def full(source, target, **at):
            if Path(target) == lab.tool / "gone" / "a":
                raise OSError(errno.ENOSPC, "no space")
            macos(source, target, **at)

        with monkeypatch.context() as disk:  # not even for a directory's entry: what is left is said
            disk.setattr(os, "replace", full)
            assert f"Not put back: {lab.tool / 'gone' / 'a'}. Git said: " in tick()[-1]
        git("restore", "gone/a", cwd=lab.tool)  # by the step it names
        assert held() == before
    finally:
        (lab.tool / "shut").chmod(0o755)
    tick()
    assert tool_kinds(lab)[-1] == "tool.updated" and git("rev-parse", "HEAD", cwd=lab.tool) == head
    assert (lab.tool / "more").read_text() == "new\n" and held()[1] == before[1]


def test_two_projects_never_update_the_tool_at_once(lab, launcher, watching):
    sync(lab)
    busy, overlapped = lab.tmp / "busy", lab.tmp / "overlapped"
    script = f'mkdir "{busy}" || touch "{overlapped}"\nsleep 1\nrmdir "{busy}"\n'
    write_script(lab.tool_seed / "install", f'{script}git rev-parse HEAD >> "{lab.installs}"')
    head = pushed(lab, {})
    records = [root / "local" / "installed" for root in (lab.root, lab.taker)]
    _ = [watching("tool", root, launcher=(launcher,)) for root in (lab.root, lab.taker)]
    soon(lambda: all(each.exists() and each.read_text() == f"{head}\n" for each in records), "both installs")
    assert installs(lab) == [head, head] and not overlapped.exists()


def updating(action):
    """The Python that runs the launcher its arguments name, and `action` once that has loaded steward and its
    command starts (`cli.main`), with `code` the directory of the checkout's modules."""
    return f"""
import pathlib, runpy, sys

def update(frame, event, arg):
    if event == "call" and frame.f_code.co_name == "main" and frame.f_globals["__name__"] == "steward.cli":
        sys.setprofile(None)
        code = pathlib.Path(sys.argv[0]).parent.parent / "steward"
        {action}

del sys.argv[0]
sys.setprofile(update)
runpy.run_path(sys.argv[0], run_name="__main__")
"""


REPLACE = "for each in code.glob('*.py'): each.write_text('raise SystemExit(\\'the new code\\')')"


def test_a_traceback_names_the_file_and_line_that_ran_though_the_tool_changed_since(lab, launcher):
    code = lab.tool / "steward" / "now.py"  # which `now` imports after the change
    broken = code.read_text() + "\n\ndef run(args):\n    raise LookupError\n"
    code.write_text(broken)
    argv = [sys.executable, "-c", updating(REPLACE), launcher, "now"]
    done = subprocess.run(argv, cwd=lab.root, capture_output=True, text=True, timeout=WAIT)
    assert f'File "{code}", line {broken.count(chr(10))}, in run\n' in done.stderr


def test_a_steward_that_runs_as_the_tool_changes_goes_on_with_the_code_it_started_with(lab, launcher):
    argv = [sys.executable, "-c", updating(REPLACE), launcher, "now"]
    done = subprocess.run(argv, cwd=lab.root, capture_output=True, text=True, timeout=WAIT)
    assert (done.returncode, done.stderr) == (0, "") and "Live lanes" in done.stdout
    assert "new code" in (lab.tool / "steward" / "now.py").read_text()


def test_a_watcher_that_loaded_the_old_code_just_before_an_update_goes_on_with_the_new(
    lab, launcher, watching
):
    # The update is whole before the watcher's first look
    (lab.tmp / "new.py").write_text(renewing(lab))
    new = f"pathlib.Path({str(lab.tmp / 'new.py')!r})"
    update = f"{new}.exists() and {new}.replace(code / 'renewal.py')"  # once: it runs again as it was started
    watcher = watching("lanes", lab.root, launcher=(sys.executable, "-c", updating(update), launcher))
    assert watcher.line().startswith("START lanes ") and watcher.line() == "NEW"
    watcher.quiet()


def test_the_tool_s_files_change_only_while_no_steward_loads_them_and_no_stop_cuts_it_short(
    lab, launcher, monkeypatch
):
    descriptor = os.open(lab.tool, os.O_RDONLY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_SH)  # as a steward that loads its code
        head = git("rev-parse", "HEAD", cwd=lab.tool)
        pushed(lab, {"more": "theirs\n"})
        monkeypatch.setattr(toolupdate, "LOADING", 0.2)
        with pytest.raises(renewal_module.Later):
            toolupdate.update(lab.root)
        assert git("rev-parse", "HEAD", cwd=lab.tool) == head and not (lab.tool / "more").exists()
        fcntl.flock(descriptor, fcntl.LOCK_EX)  # as the merge
        loading = subprocess.Popen([launcher, "--version"], stdout=subprocess.DEVNULL)
        with pytest.raises(subprocess.TimeoutExpired):
            loading.wait(timeout=2)
    finally:
        os.close(descriptor)
    assert loading.wait(timeout=WAIT) == 0
    stops = []
    signal.signal(signal.SIGTERM, lambda *_: stops.append(None))
    with toolupdate._swapping(lab.tool):
        signal_self(signal.SIGTERM)  # `steward watch tool` and `steward resume` have one thread alone
        assert not stops
    assert stops
