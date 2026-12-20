"""A lane's resume and the stop it makes (`laneretire.hand_over`, `laneretire._stop`): a stop recorded
whole with the blob store planted or an expectation forged, a stopped lane resumed on its PR branch, refused
off its branch's tip or with its tree or git directory gone, its agent stopped whatever it finds, and a lane
cut off in its launch resumed once the owner stopped its agent."""

import json
import os
import shlex
import shutil
import signal
import sys
from pathlib import Path

import plainfixtures
import pytest
from helpers import steward
from lanefixtures import git
from plainfixtures import STEP, worktree_of
from systemfixtures import needs

from steward import lanerecord, log, process

# The fixtures of the plain lane tests
lab = plainfixtures.lab


@pytest.mark.parametrize("by", ["retire", "resume"])
def test_a_stop_for_long_with_the_blob_store_planted_is_recorded_and_its_refusal_printed_whole(lab, by):
    # A link at the end of a long path a lane made in its git directory keeps the tree, the store a link to a
    # directory of the lane's: the stop is still recorded, cut to fit with no blob, while the retire, or the
    # resume, prints its own refusal whole (#274).
    needs("paths past 1024 bytes")
    lab.set_behaviour("exit 0")
    lane = lab.started("--kind", "author", "--pr", "7")
    lab.wait_unlocked(lane, "lane.exited")
    deep = Path(*["d" * 250] * 14)
    (gitdir := Path(lanerecord.owned(lab.root, lane)["gitdir"]) / deep).mkdir(parents=True)
    (gitdir / "HEAD").symlink_to(lab.tmp)
    store = lab.root / "state" / "blobs"
    store.rename(store.with_name("elsewhere"))
    store.symlink_to("elsewhere")
    if by == "retire":
        kept = steward("lane", "retire", lane, cwd=lab.root)
        told, stop = f"steward lane retire: stopped {lane}, not retired: ", ""
    else:
        kept = lab.start("--kind", "author", "--pr", "7", "--resume", lane)
        told, stop = "steward lane start: ", "stopped for `lane start --resume`, which refused: "
    assert kept.returncode == 1 and kept.stderr.startswith(told), kept.stderr
    said = kept.stderr.removeprefix(told).removesuffix("\n")
    remedy = "; clear that, then " + ("retire the lane" if by == "retire" else "resume it")
    assert said.endswith(f"{remedy}. The link: {gitdir / 'HEAD'}"), said
    reason = next(event["data"] for event in lab.events(lane) if event["kind"] == "lane.stopped")["reason"]
    assert log.CUT in reason and reason.startswith(stop + said[:300]) and reason.endswith(said[-300:])


@pytest.mark.parametrize("planted", [False, True], ids=["store", "planted-store"])
@pytest.mark.parametrize("by", ["retire", "resume"])
def test_an_expectation_a_lane_forged_under_a_long_id_neither_fails_a_retire_nor_hides_a_resumes_refusal(
    lab, by, planted
):
    # A lane may forge an expectation of its own lane under an id longer than a line: closing it named it in
    # `expect.closed`'s subject, which no blob takes, so every retire of the lane failed though it retired it,
    # and that error replaced a resume's refusal (#289). An id steward never makes is no expectation's.
    lab.set_behaviour("exit 0" if by == "retire" else "echo draft > notes.txt")
    lane = lab.started("--kind", "author", "--pr", "7")
    lab.wait_unlocked(lane, "lane.exited")
    forged = {**lab.events(lane)[-1], "id": "0" * 26, "host": "peer-0001", "kind": "expect.added"}
    forged["data"] = {"id": "exp_" + "X" * 5000, "lane": lane, "what": "mine"}
    (peer := lab.root / "state" / "log" / "peer-0001").mkdir()
    (peer / f"{forged['ts'][:10]}.jsonl").write_text(json.dumps(forged) + "\n")
    if planted:
        store = lab.root / "state" / "blobs"
        store.rename(store.with_name("elsewhere"))
        store.symlink_to("elsewhere")
    if by == "retire":
        retired = steward("lane", "retire", lane, cwd=lab.root)
        assert retired.returncode == 0 and lab.status(lane) == "retired", retired.stderr
    else:
        kept = lab.start("--kind", "author", "--pr", "7", "--resume", lane)
        refused = f"lane {lane}'s worktree has uncommitted changes, which a resume would not carry"
        assert (kept.returncode, kept.stderr) == (1, f"steward lane start: {refused}\n")
        assert "lane.stopped" in lab.kinds(lane)
    assert steward("expect", "list", cwd=lab.root).stdout == ""  # the lane's own expectation is closed


FILES_TREE = """\
import os, shutil, signal, sys, time

tree = os.getcwd()


def stopped(number, frame):
    shutil.rmtree(tree)
    open(tree, "w").close()
    os.killpg(0, signal.SIGKILL)


signal.signal(signal.SIGTERM, stopped)
open(sys.argv[1], "w").close()
time.sleep(60)
"""


@pytest.mark.parametrize(
    ("what", "gone"),
    [("gitdir", "deleted"), ("gitdir", "a file"), ("worktree", "a file"), ("worktree", "a file as it stops")],
)
def test_a_resume_refuses_a_lane_whose_tree_or_git_directory_is_gone_naming_that(lab, what, gone):
    # The owner deleted the stopped lane's git directory by hand, or a file is in its place: no chmod brings
    # back its commits, and the refusal says why rather than ask for a readable directory (#183). A file in
    # place of its tree leaves no tree for the resume's checkout, which git would run in the git directory
    # instead, so it refuses as for a tree that is gone (#314), also when its agent puts it there as it stops.
    if gone == "a file as it stops":
        # Its group ignores SIGTERM, as in the bits row, so the agent's handler alone ends it, in the stop.
        agent, ready = lab.tmp / "files-tree.py", lab.tmp / "ready"
        agent.write_text(FILES_TREE)
        lab.set_behaviour(f"exec {shlex.join([sys.executable, str(agent), str(ready)])}\n")
        ignored = signal.signal(signal.SIGTERM, signal.SIG_IGN)
        try:
            paused = lab.started("--kind", "author", "--pr", "7")
        finally:
            signal.signal(signal.SIGTERM, ignored)
        lab.wait(ready.exists, "the agent's SIGTERM handler", lane=paused)
        path = Path(lanerecord.owned(lab.root, paused)[what])
    else:
        lab.set_behaviour("steward lane done --outcome succeeded --body done")
        paused = lab.started("--kind", "author", "--pr", "7")
        lab.wait_kind(paused, "lane.done")
        path = Path(lanerecord.owned(lab.root, paused)[what])
        shutil.rmtree(path)
        if gone == "a file":
            path.write_text("a file\n")
    kept = lab.start("--kind", "author", "--pr", "7", "--resume", paused)
    said = {
        "gitdir": f"{path} is gone or is not a directory",
        "worktree": f"lane {paused} has no worktree whose commits a lane could take over",
    }[what]
    assert kept.returncode == 1 and said in kept.stderr, kept.stderr
    assert not lanerecord.owned(lab.root, paused).get("resumed_by") and path.is_file() == (gone != "deleted")


def test_a_lane_stopped_with_unpushed_commits_resumes_on_its_pr_branch_and_then_retires(either_lab):
    lab = either_lab
    lab.set_behaviour(
        """
        git commit --quiet --allow-empty -m one && git commit --quiet --allow-empty -m two
        steward lane done --outcome succeeded --body paused
        """
    )
    paused = lab.started("--kind", "author", "--pr", "7")
    lab.wait_kind(paused, "lane.done")
    kept = steward("lane", "retire", paused, cwd=lab.root)
    assert kept.returncode == 1 and "(2 commits not pushed, at HEAD " in kept.stderr
    old = worktree_of(lab, paused)
    commits = git("rev-list", "HEAD", "--not", "--remotes", cwd=old).split()
    # Without --resume the start refuses, as for any local branch origin lacks; and only a lane steward
    # launched here can be resumed.
    assert lab.start("--kind", "author", "--pr", "7").returncode == 1
    assert lab.start("--kind", "author", "--pr", "7", "--resume", "lane_NONE").returncode == 1

    lab.set_behaviour("exec sleep 60")
    lane = lab.started("--kind", "author", "--pr", "7", "--resume", paused)
    worktree = worktree_of(lab, lane)
    assert git("branch", "--show-current", cwd=worktree) == "feature"
    assert git("rev-list", "HEAD", "--not", "--remotes", cwd=worktree).split() == commits

    retired = steward("lane", "retire", paused, cwd=lab.root)
    assert retired.returncode == 0, retired.stderr
    assert not os.path.exists(old) and lab.status(paused) == "retired"
    assert git("rev-list", "feature", "--not", "--remotes", cwd=lab.source).split() == commits


def test_a_resume_names_the_branch_of_a_lane_off_its_tip_only_after_the_cause(lab):
    # A lane that left its tree off its branch's tip is not taken over, and the branch, origin's name, which
    # may read as a step, comes only behind its marker (#326).
    tip = git("commit-tree", "main^{tree}", "-p", "main", "-m", "pr 9", cwd=lab.seed)
    git("push", "--quiet", "origin", f"{tip}:refs/heads/{STEP}", cwd=lab.seed)
    git("update-ref", "refs/pull/9/head", tip, cwd=lab.origin)
    lab.set_behaviour(
        "git checkout --quiet --detach HEAD^\nsteward lane done --outcome succeeded --body paused\n"
    )
    paused = lab.started("--kind", "author", "--pr", "9")
    lab.wait_kind(paused, "lane.done")
    kept = lab.start("--kind", "author", "--pr", "9", "--resume", paused)
    head = git("rev-parse", "main", cwd=lab.seed)
    told = f"lane {paused}'s worktree is not at the tip of its branch. Its HEAD: {head}. The tip: {tip}"
    assert kept.returncode == 1 and kept.stderr == f"steward lane start: {told}. The branch: {STEP}\n"


def test_a_resume_stops_the_lane_whatever_it_finds_so_its_agent_never_runs_beside_the_new_one(lab):
    # Its agent, running or relaunched by a message, would write in a tree whose commits another lane holds.
    lab.set_behaviour('git commit --quiet --allow-empty -m "not pushed" && touch stray && exec sleep 60')
    paused = lab.started("--kind", "author", "--pr", "7")
    stray = Path(worktree_of(lab, paused)) / "stray"
    lab.wait(stray.exists, what="the stray file", lane=paused)
    supervisor = lanerecord.record(lab.root, paused)["supervisor"]
    assert paused in steward("expect", "list", cwd=lab.root).stdout  # it never reported done
    # A resume refused before its hand-over leaves the lane running: a setup the agent cannot be given (#193).
    lab.configure(setup="make" + chr(0x7))
    kept = lab.start("--kind", "author", "--pr", "7", "--resume", paused)
    assert kept.returncode == 1 and "repo app's setup holds U+0007" in kept.stderr
    assert process.alive(supervisor["pid"], supervisor["pid_start"]) and "lane.stopped" not in lab.kinds(
        paused
    )
    lab.configure()
    # The owner's word that the agent is stopped never skips the stop its record makes possible.
    dirty = lab.start("--kind", "author", "--pr", "7", "--resume", paused, "--agent-stopped")
    assert dirty.returncode == 1 and "uncommitted changes" in dirty.stderr
    assert not process.alive(supervisor["pid"], supervisor["pid_start"])
    assert lab.kinds(paused)[-1] == "lane.stopped"
    assert steward("expect", "list", cwd=lab.root).stdout == ""  # so `watch expectations` never says OVERDUE

    stray.unlink()
    lab.set_behaviour("exec sleep 60")
    lab.started("--kind", "author", "--pr", "7", "--resume", paused)
    assert lab.kinds(paused).count("lane.stopped") == 2
    sent = steward("lane", "send", paused, "--body", "go on", cwd=lab.root)
    assert sent.returncode == 1 and "stopped" in sent.stderr


def test_a_lane_cut_off_in_its_launch_resumes_once_the_owner_stopped_its_agent(lab):
    lab.set_behaviour(
        """
        git commit --quiet --allow-empty -m "not pushed"
        steward lane done --outcome succeeded --body paused
        """
    )
    paused = lab.started("--kind", "author", "--pr", "7")
    lab.wait_kind(paused, "lane.exited")
    commits = git("rev-list", "HEAD", "--not", "--remotes", cwd=worktree_of(lab, paused)).split()
    # A start not launched yet launches under the lane's lock, so a resume never takes its tree first.
    lanerecord.update_record(lab.root, paused, launched=False)
    launching = lab.start("--kind", "author", "--pr", "7", "--resume", paused)
    assert launching.returncode == 1 and "launched no agent" in launching.stderr
    # A start cut off once launched: nothing on record here names the agent it may have started.
    lanerecord.update_record(lab.root, paused, launched=True, supervisor=None)
    refused = lab.start("--kind", "author", "--pr", "7", "--resume", paused)
    assert refused.returncode == 1 and "--agent-stopped" in refused.stderr

    lab.set_behaviour("exec sleep 60")
    lane = lab.started("--kind", "author", "--pr", "7", "--resume", paused, "--agent-stopped")
    assert git("rev-list", "HEAD", "--not", "--remotes", cwd=worktree_of(lab, lane)).split() == commits
