"""An Orca lane's worktree removed by retire (`orcatree`), through Orca's `worktree rm`: a tree Orca keeps,
has not finished removing or never answered for named until a retire removes it, against the fake
`orca-ide` (`fakeorca.py`)."""

import contextlib
import json
import os
import re
import shutil
from pathlib import Path

import orcafixtures
import pytest
from faketools import ORCA_FAKES
from gitfixtures import removed_as_told
from helpers import CHECKOUT, TIMEOUT, run, steward
from lanefixtures import git, kept
from orcafixtures import commands, fake_orca, raw, worker_running
from systemfixtures import write_script
from wording import STEP

from steward import cli, lanerecord, lanewatch, orca, orcarepos, orcatree
from steward.orcabackend import OrcaBackend

# The fixtures of the Orca lane tests
lab = orcafixtures.lab

# KiB of address space for a retire: twice what one needs, too little to read a file of LARGE bytes
MEMORY = 400_000
LARGE = 2**30


@pytest.mark.parametrize("removal", ["refused start", "retire", "retire, its `.git` lost meanwhile"])
def test_a_worktree_orca_keeps_is_named_until_lane_retire_removes_it(lab, monkeypatch, fake_bin, removal):
    # Orca refuses `worktree rm`, and the worktree stays whole. The refusal (its `worker-start` failed) or the
    # retire names it, the lane waits, stopped if its worker was, and once Orca lets go a plain `lane retire`
    # removes it, and a start on the same branch again reuses the branch it kept.
    lost = removal.endswith("lost meanwhile")
    monkeypatch.setenv("FAKE_ORCA_FAILS", f"worktree rm: {STEP}")
    lab.set_behaviour("exec sleep 60")
    if removal != "refused start":
        lane = lab.started("--kind", "author", "--branch", "steward/fix-it")
        if lost:
            took = "cd '{worktree}' && rm .git README".format(**lanerecord.owned(lab.root, lane))
            asked = f'case "$*" in *"worktree rm"*) {took};; esac'
            write_script(fake_bin / "orca-ide", f"{asked}\n{ORCA_FAKES['stateful']}")
        result = steward("lane", "retire", lane, cwd=lab.root)
        named = "could not remove the "
        assert lab.status(lane) == "stopped"  # its worker is, so it is never taken for dead
        for _ in range(2):
            lanewatch._tick_lanes(lab.root, dict(os.environ))
        assert "lane.dead" not in lab.kinds(lane)
    else:
        monkeypatch.setenv("FAKE_ORCA_START_FAILS", "dispatch_input")
        result = lab.start("--kind", "author", "--branch", "steward/fix-it")
        monkeypatch.delenv("FAKE_ORCA_START_FAILS")
        lane = lab.events()[0]["subject"].removeprefix("lane:")
        named = f"left for `steward lane retire {lane}`: the "
    worktree = Path(lanerecord.owned(lab.root, lane)["worktree"])
    # Orca's words, last, behind their marker (#322)
    state = f"its git link {'gone' if lost else 'whole'}"
    failed = f"{named}worktree {worktree}, {state}: Orca's `worktree rm` failed (worktree rm); "
    assert result.returncode == 1 and f"{failed}clear that, then retire the lane." in result.stderr
    assert result.stderr.endswith(f". Orca said: fake_failure: {STEP}\n"), result.stderr
    assert "lane.retired" not in lab.kinds(lane) and worktree.is_dir()

    monkeypatch.delenv("FAKE_ORCA_FAILS")
    # The tree Orca kept is checked, launched or not, so work the owner added since is kept (#70), its `.git`
    # and a tracked file lost too, as Orca's removal may take them (#864); what steward left there is none.
    why = "lost its git link" if lost else "holds work"
    for name in ("notes", "README") if lost else ("notes",):
        (worktree / name).write_text("the owner's\n")
        again = steward("lane", "retire", lane, cwd=lab.root)
        held = f"{kept(lab.root, lane)}: the worktree {worktree} {why}; "
        assert again.returncode == 1 and held in again.stderr and worktree.is_dir()
        assert "the work there (uncommitted changes); keep what you need; " in again.stderr
        assert (worktree / name).read_text() == "the owner's\n"
        (worktree / name).unlink()
    if lost:  # a commit too, and what the refusal says to do works
        own = ("--git-dir", lanerecord.owned(lab.root, lane)["gitdir"], "--work-tree", str(worktree))
        git(*own, "commit", "--quiet", "--allow-empty", "-m", "late", cwd=worktree)
        again = steward("lane", "retire", lane, cwd=lab.root)
        assert again.returncode == 1 and "(1 commits not pushed, at HEAD" in again.stderr, again.stderr
        assert removed_as_told(again.stderr)
    assert steward("lane", "retire", lane, cwd=lab.root).returncode == 0
    assert "lane.retired" in lab.kinds(lane) and not worktree.exists()
    assert git("branch", "--list", "steward/fix-it", cwd=lab.source) == "steward/fix-it"
    lab.started("--kind", "author", "--branch", "steward/fix-it")


def test_a_resume_that_never_launched_retires_though_its_branch_holds_commits_no_remote_has(lab, monkeypatch):
    # A resume checks out the stopped lane's tip, whose commits no remote has but its branch holds. Refused,
    # with Orca keeping its tree, it launched no agent, and those commits are no work: a retire removes it
    # (#70).
    lab.set_behaviour(
        """
        git commit --quiet --allow-empty -m "not pushed"
        steward lane done --outcome succeeded --body paused
        """
    )
    paused = lab.started("--kind", "author", "--pr", "7")
    lab.wait_kind(paused, "lane.done")
    lab.set_behaviour("exec sleep 60")  # the worker Orca starts, then stops as its start failed, adds nothing
    monkeypatch.setenv("FAKE_ORCA_START_FAILS", "dispatch_input")
    monkeypatch.setenv("FAKE_ORCA_RM_FAILS", "1")
    resumed = lab.start("--kind", "author", "--pr", "7", "--resume", paused)
    made = set(lanerecord.records(lab.root)) - {paused}
    assert resumed.returncode != 0 and len(made) == 1, resumed.stderr  # a refusal before its record says why
    (lane,) = made
    # its tree still holds the branch, so the resume runs again only once it is retired (#601)
    again = f" and lane {lane} is retired, run `steward lane start --resume {paused}` again"
    assert again in resumed.stderr
    worktree = Path(lanerecord.owned(lab.root, lane)["worktree"])
    monkeypatch.delenv("FAKE_ORCA_RM_FAILS")
    retired = steward("lane", "retire", lane, cwd=lab.root)
    assert retired.returncode == 0, retired.stderr
    assert "lane.retired" in lab.kinds(lane) and not worktree.exists()


def test_a_worktree_git_cannot_detach_keeps_its_branch_until_lane_retire_removes_it(lab):
    # A killed agent's interrupted `git add` leaves a stale index.lock, so git cannot detach the worktree from
    # its branch, which an Orca before 1.4.305 deleted in its `worktree rm`, as it is merged. The retire
    # leaves the tree and names it, as a dirty one, and once the lock is gone a `lane retire` removes it.
    lab.set_behaviour("exec sleep 60")
    lane = lab.started("--kind", "author", "--branch", "steward/fix-it")
    launch = lanerecord.owned(lab.root, lane)
    worktree, stale = Path(launch["worktree"]), Path(launch["gitdir"]) / "index.lock"
    stale.touch()
    result = steward("lane", "retire", lane, cwd=lab.root)
    whole = f"worktree {worktree}, its git link whole: git could not detach it from its branch"
    assert result.returncode == 1 and whole in result.stderr
    # git's words behind their marker, after steward's whole step (#320)
    step = r": git checkout --quiet --detach failed; clear that, then retire the lane\. Git said: .+\n\Z"
    assert re.search(re.escape(whole) + step, result.stderr), result.stderr
    assert "worktree rm" not in commands(lab) and lab.status(lane) == "stopped" and worktree.is_dir()

    stale.unlink()
    assert steward("lane", "retire", lane, cwd=lab.root).returncode == 0 and not worktree.exists()
    assert git("branch", "--list", "steward/fix-it", cwd=lab.source) == "steward/fix-it"


@pytest.mark.parametrize("gone", ["directory", "every lane's folder"])
def test_a_worktree_whose_directory_is_gone_leaves_orca_once_lane_retire_removes_it(lab, monkeypatch, gone):
    # The owner deleted the lane's directory by hand, or the folder of every lane's; git lists the tree until
    # it prunes it, and Orca keeps its record of it until its `worktree rm` (#103). The retire asks Orca all
    # the same, and while Orca refuses it says so and names the tree; once Orca lets go, a retire removes it,
    # and its branch, which an Orca before 1.4.305 deleted in its `worktree rm` as it is merged, is kept.
    lab.set_behaviour("exec sleep 60")
    lane = lab.started("--kind", "author", "--branch", "steward/fix-it")
    worktree = Path(lanerecord.owned(lab.root, lane)["worktree"])

    def orca_has():
        return str(worktree) in json.loads((lab.orca / "state.json").read_text())["worktrees"]

    assert orca_has()
    shutil.rmtree(worktree if gone == "directory" else worktree.parent)
    monkeypatch.setenv("FAKE_ORCA_RM_FAILS", "1")
    refused = steward("lane", "retire", lane, cwd=lab.root)
    named = (
        f"could not remove the worktree {worktree}, its directory gone, git still lists it: Orca's `worktree"
    )
    assert refused.returncode == 1 and named in refused.stderr and orca_has()

    monkeypatch.delenv("FAKE_ORCA_RM_FAILS")
    assert steward("lane", "retire", lane, cwd=lab.root).returncode == 0
    assert lab.status(lane) == "retired" and not orca_has()
    assert git("branch", "--list", "steward/fix-it", cwd=lab.source) == "steward/fix-it"


@pytest.mark.parametrize("unknown", ["unanswered", "removing"])
def test_a_removal_orca_has_not_finished_is_named_rather_than_raced(lab, monkeypatch, unknown):
    # Orca still removes the tree, and its `worktree rm` gave no answer in time, or, as an Orca before 1.4.269
    # answers at once, the answer that it removes the tree in the background: steward names the tree and
    # leaves it to Orca, as were it to take the tree itself, Orca's own removal would find none and prune
    # every tree whose directory is gone, here the owner's, with the commit only its HEAD holds (#118). With
    # no answer the step is to retry once Orca is done (#71); with one steward does not read, which a retry
    # gets again, it is to run the Orca steward reads.
    removed = lab.tmp / "removed"
    monkeypatch.setenv("FAKE_ORCA_RM_GATE", str(removed))
    owners = lab.tmp / "owners"
    git("worktree", "add", "--quiet", "--detach", str(owners), cwd=lab.source)
    git("commit", "--quiet", "--allow-empty", "-m", "only here", cwd=owners)
    held, commit = (
        Path(git("rev-parse", "--absolute-git-dir", cwd=owners)),
        git("rev-parse", "HEAD", cwd=owners),
    )
    shutil.rmtree(owners)
    lab.set_behaviour("exec sleep 60")
    launch = lanerecord.owned(lab.root, lane := lab.started("--kind", "author"))
    worktree, gitdir = Path(launch["worktree"]), Path(launch["gitdir"])
    state, call = lab.orca / "state.json", orca.call

    def removing(environ, *args, **kwargs):
        if args[:2] != ("worktree", "rm"):
            return call(environ, *args, **kwargs)
        with contextlib.suppress(orca.Ended):  # once Orca's removal runs, which the gate holds
            call(environ, *args, until=lambda: json.loads(state.read_text())["removing"], every=0.05)
        if unknown == "unanswered":
            raise orca.Unanswered("worktree rm did not answer within 120 s")
        return {"removed": True, "removing": True}  # as orca-ide 1.4.256 answered at once

    monkeypatch.setattr(orca, "call", removing)
    (left,) = OrcaBackend(lab.root, dict(os.environ)).remove(lane, lab.source, launch)
    why, step = {
        "unanswered": ("worktree rm did not answer within 120 s", orcatree.RETRY),
        "removing": (
            "worktree rm: Orca still removes it in the background (result.removing)",
            f"run Orca {orca.PROVEN}, whose answers steward reads, or a steward that reads this Orca's",
        ),
    }[unknown]
    assert "".join(left) == (
        f"the worktree {worktree}, its git link whole: Orca's `worktree rm` failed ({why}); {step}, then "
        "retire the lane"
    )
    removed.touch()
    lab.wait(lambda: not json.loads(state.read_text())["removing"], what="Orca's removal")
    assert not gitdir.exists() and (held / "HEAD").read_text().strip() == commit


@pytest.mark.parametrize("unconfirmed", [False, True])
def test_a_worktree_orca_kept_for_a_checkout_at_its_path_is_left_whole(lab, monkeypatch, unconfirmed):
    # orca-ide 1.4.305 keeps a tree when git lists a checkout at its path once its removal ran, or it could
    # not ask git, and answers so, ok with exit 1 (#574): steward deletes none of it, and names it.
    lab.set_behaviour("exec sleep 60")
    launch = lanerecord.owned(lab.root, lane := lab.started("--kind", "author"))
    worktree, call = Path(launch["worktree"]), orca.call
    kept = {
        "replacementCheckoutAtPath": True,
        **({"replacementCheckoutUnconfirmed": True} if unconfirmed else {}),
    }

    def keeps(environ, *args, **kwargs):
        return kept if args[:2] == ("worktree", "rm") else call(environ, *args, **kwargs)

    monkeypatch.setattr(orca, "call", keeps)
    (left,) = OrcaBackend(lab.root, dict(os.environ)).remove(lane, lab.source, launch)
    why = "it could not check with git" if unconfirmed else "git lists a checkout at its path"
    assert "".join(left) == (
        f"the worktree {worktree}, its git link whole: Orca's `worktree rm` failed (worktree rm: Orca kept "
        f"the worktree, as {why}); clear that, then retire the lane"
    )
    assert (worktree / ".git").is_file() and Path(launch["gitdir"]).is_dir()


def test_a_worktree_rm_orca_never_answered_is_retried_not_cleared(lab, monkeypatch):
    # Orca gave no answer to `worktree rm` in time: nothing needs clearing, so the step is to retry once Orca
    # answers, and the retire then removes the tree (#71, item 8).
    lab.set_behaviour("exec sleep 60")
    lane = lab.started("--kind", "author")
    worktree = Path(lanerecord.owned(lab.root, lane)["worktree"])

    def unanswered(*_):
        raise orca.Unanswered("worktree rm did not answer within 120 s")

    with monkeypatch.context() as patched:
        patched.setattr(orcarepos, "remove_worktree", unanswered)
        backend = OrcaBackend(lab.root, dict(os.environ))
        (left,) = backend.remove(lane, lab.source, lanerecord.owned(lab.root, lane))
    assert "".join(left) == (
        f"the worktree {worktree}, its git link whole: Orca's `worktree rm` failed (worktree rm did not "
        "answer within 120 s); wait until Orca answers and is done removing it, then retire the lane"
    )
    retired = steward("lane", "retire", lane, cwd=lab.root)
    assert retired.returncode == 0 and lab.status(lane) == "retired" and not worktree.exists(), retired.stderr


def test_a_removal_orca_could_not_finish_is_finished_once_orca_is_done(lab):
    # The tree's `.git` is gone, its directory there: Orca drops the tree from git and answers that it removed
    # it (`worktree-rm.json`), all in it left. Steward then removes what is left (#118).
    lab.set_behaviour("exec sleep 60")
    launch = lanerecord.owned(lab.root, lane := lab.started("--kind", "author"))
    worktree, gitdir = Path(launch["worktree"]), Path(launch["gitdir"])
    (worktree / ".git").unlink()

    assert OrcaBackend(lab.root, dict(os.environ)).remove(lane, lab.source, launch) == []
    assert not worktree.exists() and not gitdir.exists()


@pytest.mark.parametrize(
    "now", ["naming another", "a link to its own", "a very long path", "a very large file"]
)
def test_a_tree_whose_git_link_was_changed_leaves_orca_with_every_terminal_there(lab, now):
    # Orca refuses such a tree before it ends the terminals there, at every retry (`worktree-rm-refused.json`,
    # `worktree-rm-linked.json`). Steward puts the tree's own `.git` back first, so Orca removes the tree,
    # ends a terminal the owner opened there too and drops its record; what the changed `.git` led to stays
    # (#841). Whatever a lane wrote there, the retire takes no more memory than for any other (MEMORY).
    lab.set_behaviour("exec sleep 60")
    launch = lanerecord.owned(lab.root, lane := lab.started("--kind", "author"))
    worktree, gitdir = Path(launch["worktree"]), Path(launch["gitdir"])
    link = worktree / ".git"
    raw("terminal", "create", "--worktree", f"path:{worktree}", "--command", "exec sleep 60")
    other = lab.tmp / "other"
    shutil.copytree(gitdir, other)
    held = {path: path.read_bytes() for path in other.rglob("*") if path.is_file()}
    if now == "a very large file":
        os.truncate(link, LARGE)  # git's own line, then a hole
    elif now == "a link to its own":
        link.unlink()
        link.symlink_to(gitdir)
    else:
        named = {"naming another": other, "a very long path": "a/" * 50_000}
        link.write_text(f"gitdir: {named[now]}\n")

    limited = ["sh", "-c", f'ulimit -v {MEMORY}; exec "$0" "$@"', CHECKOUT / "bin" / "steward"]
    retired = run([*limited, "lane", "retire", lane], lab.root, os.environ, None, True, TIMEOUT, execed=True)
    assert retired.returncode == 0 and not worktree.exists() and not gitdir.exists(), retired.stderr
    assert not worker_running(lab) and str(worktree) not in fake_orca(lab)["worktrees"]
    assert held and {path: path.read_bytes() for path in other.rglob("*") if path.is_file()} == held


def test_a_retire_killed_as_it_puts_the_git_link_back_leaves_the_next_its_check_for_work(lab, monkeypatch):
    # Killed before the rename, it leaves the changed `.git` whole and its own file in the git directory:
    # so the next retire still finds a file added since and keeps the tree, and once that is gone removes the
    # tree, taking no file of steward's for the lane's work (#841).
    launch = lanerecord.owned(lab.root, lane := lab.worked("--kind", "author"))
    worktree, gitdir, replace = Path(launch["worktree"]), Path(launch["gitdir"]), os.replace
    (worktree / ".git").write_text("gitdir: /nowhere\n")
    held = set(gitdir.iterdir())

    class Killed(BaseException):
        """What no cleanup of steward's catches by its kind, as a kill."""

    monkeypatch.chdir(lab.root)
    with monkeypatch.context() as patched, pytest.raises(Killed):

        def killed(staging, name, **directories):
            if name != ".git":
                return replace(staging, name, **directories)
            patched.setattr(os, "unlink", lambda *_, **__: None)  # a killed steward deletes nothing after
            raise Killed

        patched.setattr(os, "replace", killed)
        cli.main(["lane", "retire", lane])
    assert (worktree / ".git").read_text() == "gitdir: /nowhere\n"
    assert len([path for path in gitdir.iterdir() if path not in held and ".git." in path.name]) == 1

    (added := worktree / "added.txt").write_text("mine\n")
    kept = steward("lane", "retire", lane, cwd=lab.root)
    assert kept.returncode == 1 and "holds work" in kept.stderr and added.exists(), kept.stderr
    added.unlink()
    retired = steward("lane", "retire", lane, cwd=lab.root)
    assert retired.returncode == 0 and not worktree.exists() and not gitdir.exists(), retired.stderr
    assert str(worktree) not in fake_orca(lab)["worktrees"]
