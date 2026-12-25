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
from helpers import steward
from lanefixtures import git
from orcafixtures import commands, fake_orca, raw, worker_running
from wording import STEP

from steward import cli, filesystem, lanerecord, lanewatch, orca, orcarepos, orcaterminals, orcatree
from steward.orcabackend import OrcaBackend
from steward.refusals import Written

# The fixtures of the Orca lane tests
lab = orcafixtures.lab


@pytest.mark.parametrize("removal", ["refused start", "retire"])
def test_a_worktree_orca_keeps_is_named_until_lane_retire_removes_it(lab, monkeypatch, removal):
    # Orca refuses `worktree rm`, and the worktree stays whole. The refusal (its `worker-start` failed) or the
    # retire names it, the lane waits, stopped if its worker was, and once Orca lets go a plain `lane retire`
    # removes it, and a start on the same branch again reuses the branch it kept.
    monkeypatch.setenv("FAKE_ORCA_FAILS", f"worktree rm: {STEP}")
    lab.set_behaviour("exec sleep 60")
    if removal == "retire":
        lane = lab.started("--kind", "author", "--branch", "steward/fix-it")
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
    whole = f"{named}worktree {worktree}, its git link whole: Orca's `worktree rm` failed (worktree rm); "
    assert result.returncode == 1 and f"{whole}clear that, then retire the lane." in result.stderr
    assert result.stderr.endswith(f". Orca said: fake_failure: {STEP}\n"), result.stderr
    assert "lane.retired" not in lab.kinds(lane) and worktree.is_dir()

    monkeypatch.delenv("FAKE_ORCA_FAILS")
    # The tree Orca kept whole is checked, launched or not, so work the owner added since is kept (#70);
    # what steward left there is none.
    (worktree / "notes").write_text("the owner's\n")
    again = steward("lane", "retire", lane, cwd=lab.root)
    held = f"its worktree kept ({filesystem.disk_use(worktree)}): the worktree {worktree} holds work; "
    assert again.returncode == 1 and held in again.stderr and worktree.is_dir()
    assert "the work there (uncommitted changes); " in again.stderr
    (worktree / "notes").unlink()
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


@pytest.mark.parametrize("now", ["naming another", "a link to its own"])
def test_a_tree_whose_git_link_was_changed_leaves_orca_with_every_terminal_there(lab, now):
    # Orca refuses such a tree before it ends the terminals there, at every retry (`worktree-rm-refused.json`,
    # `worktree-rm-linked.json`). Steward puts the tree's own `.git` back first, so Orca removes the tree,
    # ends a terminal the owner opened there too and drops its record; what the changed `.git` led to stays
    # (#841).
    lab.set_behaviour("exec sleep 60")
    launch = lanerecord.owned(lab.root, lane := lab.started("--kind", "author"))
    worktree, gitdir = Path(launch["worktree"]), Path(launch["gitdir"])
    link = worktree / ".git"
    raw("terminal", "create", "--worktree", f"path:{worktree}", "--command", "exec sleep 60")
    other = lab.tmp / "other"
    shutil.copytree(gitdir, other)
    held = {path: path.read_bytes() for path in other.rglob("*") if path.is_file()}
    link.unlink()
    if now == "naming another":
        link.write_text(f"gitdir: {other}\n")
    else:
        link.symlink_to(gitdir)

    retired = steward("lane", "retire", lane, cwd=lab.root)
    assert retired.returncode == 0 and not worktree.exists() and not gitdir.exists(), retired.stderr
    assert not worker_running(lab) and str(worktree) not in fake_orca(lab)["worktrees"]
    assert held and {path: path.read_bytes() for path in other.rglob("*") if path.is_file()} == held


@pytest.mark.parametrize(
    "said",
    [
        "Orca cannot confirm the checkout at {}, so it left the folder in place. Inspect the folder before "
        "removing it.",
        "Failed to force delete worktree at {}. Worktree is locked by Git.",
    ],
)
def test_a_refusal_of_orcas_that_may_pass_keeps_the_tree_until_a_later_retire(lab, monkeypatch, said):
    # Orca could not read git's list of trees for the moment, or git locked the tree meanwhile: the words are
    # those of a refusal that stays, but nothing was removed, so neither does steward (#841).
    lab.set_behaviour("exec sleep 60")
    launch = lanerecord.owned(lab.root, lane := lab.started("--kind", "author"))
    worktree, gitdir = Path(launch["worktree"]), Path(launch["gitdir"])
    monkeypatch.setenv("FAKE_ORCA_FAILS", f"worktree rm: {said.format(worktree)}")
    monkeypatch.setenv("FAKE_ORCA_FAILS_CODE", "runtime_error")
    kept = steward("lane", "retire", lane, cwd=lab.root)
    named = f"worktree {worktree}, its git link whole: Orca's `worktree rm` failed (worktree rm); clear that"
    assert kept.returncode == 1 and named in kept.stderr, kept.stderr
    assert (worktree / ".git").is_file() and (gitdir / "HEAD").is_file() and lab.status(lane) == "stopped"

    monkeypatch.delenv("FAKE_ORCA_FAILS")
    retired = steward("lane", "retire", lane, cwd=lab.root)
    assert retired.returncode == 0 and not worktree.exists(), retired.stderr
    assert str(worktree) not in fake_orca(lab)["worktrees"]


def test_a_removal_that_stopped_before_it_took_the_git_link_is_finished(lab, monkeypatch):
    # Git deletes in the order its filesystem lists and stops at the first it cannot delete, so a read-only
    # build may stop it with a tracked file gone and the git link whole. That tree would hold a change for
    # every later retire, so steward, which sees that the removal had begun, deletes what is left (#841).
    launch = lanerecord.owned(lab.root, lane := lab.worked("--kind", "author"))
    worktree, terminal = Path(launch["worktree"]), launch["terminal"]
    said = Written(f"{orca.REFUSED}{worktree}. error: failed to delete '{worktree}': Permission denied")

    def stopped(environ, _):
        orcaterminals.close_terminal(environ, terminal)
        (worktree / ".steward" / "mcp.json").unlink()
        raise orca.OrcaError("worktree rm: ", said=said, code="runtime_error")

    monkeypatch.setattr(orcarepos, "remove_worktree", stopped)
    assert OrcaBackend(lab.root, dict(os.environ)).remove(lane, lab.source, launch) == []
    assert not worktree.exists() and not Path(launch["gitdir"]).exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="root deletes in a read-only directory")
@pytest.mark.parametrize("kept", ["a terminal", "a silent Orca", "a removal Orca never answered"])
def test_a_tree_kept_once_its_removal_had_begun_retires_later(lab, monkeypatch, capsys, kept):
    # As above, but what is left is kept, with its git link whole and its top read-only: the tracked file the
    # removal took is no change of the lane's, so the next retire finishes it, through Orca (#841).
    launch = lanerecord.owned(lab.root, lane := lab.worked("--kind", "author"))
    worktree, terminal = Path(launch["worktree"]), launch["terminal"]
    said = Written(f"{orca.REFUSED}{worktree}. error: failed to delete '{worktree}': Permission denied")

    def stopped(environ, _):
        orcaterminals.close_terminal(environ, terminal)
        (worktree / ".steward" / "mcp.json").unlink()
        worktree.chmod(0o555)
        if kept == "a terminal":
            raw("terminal", "create", "--worktree", f"path:{worktree}", "--command", "exec sleep 60")
        if kept == "a removal Orca never answered":
            raise orca.Unanswered("worktree rm did not answer within 120 s")
        raise orca.OrcaError("worktree rm: ", said=said, code="runtime_error")

    monkeypatch.chdir(lab.root)
    with monkeypatch.context() as patched:
        if kept == "a silent Orca":
            patched.setenv("FAKE_ORCA_FAILS", "terminal list: busy")
        patched.setattr(orcarepos, "remove_worktree", stopped)
        assert cli.main(["lane", "retire", lane]) == 1
    why = {
        "a terminal": "a terminal still runs there",
        "a silent Orca": "cannot tell whether a terminal runs there",
        "a removal Orca never answered": "worktree rm did not answer within 120 s",
    }[kept]
    refused = capsys.readouterr().err
    assert "its git link whole: " in refused and why in refused and (worktree / ".git").is_file(), refused

    worktree.chmod(0o755)
    retired = steward("lane", "retire", lane, cwd=lab.root)
    assert retired.returncode == 0 and not worktree.exists(), retired.stderr
    assert str(worktree) not in fake_orca(lab)["worktrees"] and not worker_running(lab)


@pytest.mark.parametrize("steps", [1, 2])
def test_a_retire_killed_as_it_puts_the_git_link_back_is_finished_by_the_next(lab, monkeypatch, steps):
    # Killed after each step that makes or deletes a file at the tree's top, it leaves nothing there that a
    # later retire takes for the lane's work, and tells its owner to push (#841).
    launch = lanerecord.owned(lab.root, lane := lab.worked("--kind", "author"))
    link, done = Path(launch["worktree"]) / ".git", []
    link.write_text("gitdir: /nowhere\n")

    class Killed(BaseException):
        """What no cleanup of steward's catches by its kind, as a kill."""

    def killing(call):
        def called(path, *args, **kwargs):
            result = call(path, *args, **kwargs)
            changes = not args or args[0] & os.O_CREAT  # an unlink, or an open that makes a file
            if changes and kwargs.get("dir_fd") is not None and ".git" in os.fspath(path):
                done.append(path)
                if len(done) == steps:
                    raise Killed
            return result

        return called

    monkeypatch.chdir(lab.root)
    with monkeypatch.context() as patched:
        for name in ("open", "unlink"):
            patched.setattr(os, name, killing(getattr(os, name)))
        with pytest.raises(Killed):
            cli.main(["lane", "retire", lane])
    assert len(done) == steps

    retired = steward("lane", "retire", lane, cwd=lab.root)
    assert retired.returncode == 0 and not link.parent.exists(), retired.stderr
    assert str(link.parent) not in fake_orca(lab)["worktrees"]


@pytest.mark.skipif(os.geteuid() == 0, reason="root deletes in a read-only directory")
def test_a_terminal_opened_in_what_a_removal_left_is_named_before_steward_deletes_there(lab, monkeypatch):
    # A read-only build stopped the removal, which took the tree's git link, so the next retire asks Orca for
    # no removal, which ended the terminals there before. One opened since keeps the lane, by its name, and so
    # does an Orca that cannot say; once it is closed the retire deletes what is left (#841).
    lab.ignore("ro/")
    lab.set_behaviour("mkdir -p ro/d && touch ro/d/f && chmod 555 ro/d; exec sleep 60")
    lane = lab.started("--kind", "author")
    worktree = Path(lanerecord.owned(lab.root, lane)["worktree"])
    build = worktree / "ro" / "d"
    lab.wait(lambda: build.exists() and not os.access(build, os.W_OK), what="the lane's build", lane=lane)
    assert "make what is left deletable" in steward("lane", "retire", lane, cwd=lab.root).stderr
    build.chmod(0o755)
    create = ("terminal", "create", "--worktree", f"path:{worktree}", "--command", "exec sleep 60")
    terminal = raw(*create)["terminal"]["handle"]

    kept = steward("lane", "retire", lane, cwd=lab.root)
    assert kept.returncode == 1 and (build / "f").exists() and worker_running(lab)
    named = "its git link gone: a terminal still runs there; close it, then retire the lane. The terminal: "
    assert kept.stderr.endswith(f"{named}{terminal}\n"), kept.stderr
    raw("terminal", "close", "--terminal", terminal)
    monkeypatch.setenv("FAKE_ORCA_FAILS", "terminal list: busy")
    unsaid = steward("lane", "retire", lane, cwd=lab.root)
    assert unsaid.returncode == 1 and "cannot tell whether a terminal runs there" in unsaid.stderr
    monkeypatch.delenv("FAKE_ORCA_FAILS")
    assert steward("lane", "retire", lane, cwd=lab.root).returncode == 0 and not worktree.exists()
