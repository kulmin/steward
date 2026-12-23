"""UNPUSHED of `steward watch lanes`: the commits it counts, with the owner's git in a live lane's tree."""

import contextlib
import os
import subprocess
import time
from pathlib import Path

import pytest
from helpers import steward
from lanefixtures import git
from logfixtures import LATER, T0, logged

from steward import cache, children, lanerecord, lanewatch


def test_unpushed_names_the_commits_only_a_remote_other_than_origin_holds(plain, monkeypatch):
    lab = plain
    for name in ("GIT_AUTHOR_DATE", "GIT_COMMITTER_DATE"):
        monkeypatch.setenv(name, T0)
    does = "git commit -q --allow-empty -m 1; git init -q --bare ../other; git remote add other $PWD/../other"
    lab.set_behaviour(does + "; git push -q other HEAD:refs/heads/up")
    lane = lab.started("--kind", "author", env={"STEWARD_CLOCK": T0})
    lab.wait_unlocked(lane, "lane.exited")
    lanewatch._tick_lanes(lab.root, {**os.environ, **LATER})
    (event,) = logged(lab.root, "lane.unpushed")
    assert event["data"]["text"].startswith("1 commits not pushed")


@pytest.mark.parametrize("plant", ["pointer", "worktree config"])
def test_unpushed_never_runs_what_a_live_lane_planted_in_git(plain, monkeypatch, plant):
    # A live lane may flip its worktree's .git and its git dir's commondir at any moment (here between every
    # check and the owner's git) to a git dir of its own, or write its git dir's own config when the repo
    # reads one: a config that verifies a signed commit with the lane's program, which would run as the owner.
    lab = plain
    lab.set_behaviour('git commit --quiet --allow-empty -m "not pushed"')
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.exited")
    record = lanerecord.record(lab.root, lane)
    worktree, gitdir, marker = Path(record["worktree"]), Path(record["gitdir"]), lab.tmp / "planted-ran"
    planted = worktree / "gpg.sh"
    planted.write_text(f"#!/bin/sh\ntouch {marker}\n")
    planted.chmod(0o755)
    fake = worktree / "fake.git"
    repo = fake if plant == "pointer" else worktree
    if plant == "pointer":
        git("init", "--quiet", "--bare", str(fake), cwd=lab.tmp)
    tree = git("hash-object", "-t", "tree", "-w", "/dev/null", cwd=repo)
    signed = f"tree {tree}\nauthor a <a> 1 +0000\ncommitter a <a> 1 +0000\n"
    signed += "gpgsig -----BEGIN PGP SIGNATURE-----\n x\n -----END PGP SIGNATURE-----\n\nsigned\n"
    commit = subprocess.run(
        ["git", "hash-object", "-t", "commit", "-w", "--stdin"],
        cwd=repo,
        input=signed,
        capture_output=True,
        text=True,
    ).stdout.strip()
    git("update-ref", "HEAD", commit, cwd=repo)
    git("update-ref", f"refs/heads/{record['branch']}", commit, cwd=repo)
    config = fake / "config" if plant == "pointer" else gitdir / "config.worktree"
    for key, value in (("log.showSignature", "true"), ("gpg.program", str(planted))):
        git("config", "--file", str(config), key, value, cwd=lab.tmp)
    if plant == "worktree config":
        git("config", "extensions.worktreeConfig", "true", cwd=lab.source)
    popen = children.Leader

    def flipping(argv, *args, **kwargs):
        if plant == "pointer" and "log" in argv:
            (worktree / ".git").write_text(f"gitdir: {fake}\n")
            (gitdir / "commondir").write_text(f"{fake}\n")
        return popen(argv, *args, **kwargs)

    monkeypatch.setattr(children, "Leader", flipping)
    written = []
    with contextlib.suppress(lanewatch.Refused):  # a commit only the fake repo has, which steward never reads
        lanewatch._unpushed(
            lab.root, time.time() + 3600, record, [], lambda kind, text, **data: written.append(data), set()
        )
    assert not marker.exists()


def test_unpushed_runs_no_git_through_a_link_in_a_live_lanes_git_directory(plain, monkeypatch):
    # The watcher checks no lane up front: `lane_git`'s own check is all that keeps its `git log` from
    # following a link a live lane made in its git directory (#183), so no git runs and no alert is written.
    lab = plain
    lab.set_behaviour('git commit --quiet --allow-empty -m "not pushed"')
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.exited")
    record = lanerecord.record(lab.root, lane)
    logs, other = Path(record["gitdir"]) / "logs", lab.tmp / "other"
    logs.rename(other)
    logs.symlink_to(other)
    ran, popen = [], children.Leader

    def recorded(argv, *args, **kwargs):
        ran.append(argv)
        return popen(argv, *args, **kwargs)

    monkeypatch.setattr(children, "Leader", recorded)
    written = []
    with pytest.raises(lanewatch.Refused, match="holds a link"):
        lanewatch._unpushed(
            lab.root, time.time() + 3600, record, [], lambda kind, *_, **data: written.append(kind), set()
        )
    assert ran == [] and written == []


def test_unpushed_counts_the_commits_of_a_lane_whose_tree_holds_a_file_named_head(plain):
    # A tracked top-level HEAD, or `head` where names fold (macOS), never makes the `git log` refuse its
    # revision as ambiguous (#369): the lane's commit is still flagged.
    lab = plain
    lab.set_behaviour('echo x > HEAD && git add HEAD && git commit --quiet -m "not pushed"')
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.exited")
    record, written = lanerecord.record(lab.root, lane), []
    lanewatch._unpushed(
        lab.root, time.time() + 3600, record, [], lambda kind, text, **data: written.append(text), set()
    )
    assert len(written) == 1 and written[0].startswith("1 commits not pushed")


def test_an_audit_that_committed_nothing_has_nothing_unpushed_once_its_pr_moved_on_elsewhere(
    plain, monkeypatch
):
    # The PR's head came from another clone, so no remote-tracking ref here holds it, and once the PR has
    # moved on to a commit never fetched here, nor does any tip of origin's this clone knows.
    lab, pull = plain, "refs/pull/7/head"
    old = {"STEWARD_CLOCK": T0, "GIT_COMMITTER_DATE": T0, "GIT_AUTHOR_DATE": T0}
    monkeypatch.setenv("GIT_COMMITTER_DATE", T0)
    for message in ("audited", "since"):
        commit = git("commit-tree", "-m", message, "-p", pull, f"{pull}^{{tree}}", cwd=lab.origin)
        git("update-ref", pull, commit, cwd=lab.origin)
        if message == "audited":
            lane = lab.started("--kind", "investigate", "--pr", "7", env=old)
    lab.wait_unlocked(lane, "lane.exited")
    lanewatch._tick_lanes(lab.root, {**os.environ, **LATER})
    assert logged(lab.root, "lane.unpushed") == []
    retired = steward("lane", "retire", lane, cwd=lab.root)
    assert retired.returncode == 0, retired.stderr


FRESH = "2026-10-16T11:02:00Z"  # a snapshot `watch github` took for LATER's tick, still fresh then
OLD = ["2 commits not pushed, the oldest for 1h00m"]


@pytest.mark.parametrize(
    ("mirrored", "row", "fresh", "said"),
    [
        ("HEAD", {}, False, []),
        ("HEAD~1", {}, False, ["1 commits not pushed, the oldest for 1h00m"]),
        ("HEAD", {}, True, []),
        ("HEAD", {"state": "MERGED"}, False, OLD),
        ("HEAD", {"stale_at": T0}, False, OLD),
        ("HEAD", {"repo_id": "other"}, False, OLD),
        ("HEAD", {"head": "f" * 40}, False, OLD),
    ],
    ids=["at-its-head", "past-it", "a-fresh-commit-past-it", "closed", "stale", "another-repos", "not-held"],
)
def test_a_lane_pushed_by_url_counts_only_its_commits_past_a_fresh_open_pr_head_of_its_repo(
    plain, monkeypatch, mirrored, row, fresh, said
):
    # A push by a URL other than origin's moves no remote-tracking ref, and steward changes no git config to
    # make it: the head of an open PR of the lane's repo in a fresh snapshot of `watch github`'s mirror is
    # pushed, so a lane at it is never UNPUSHED, and one past it counts and dates only the commits past it
    # (#407). A closed PR's row, a stale one, another repo's or one at a head this clone does not hold leaves
    # main's local count.
    lab = plain
    lab.set_behaviour("git commit --quiet --allow-empty -m pushed\ngit commit --quiet --allow-empty -m local")
    old = {"STEWARD_CLOCK": T0, "GIT_COMMITTER_DATE": T0, "GIT_AUTHOR_DATE": T0}
    lane = lab.started("--kind", "author", "--branch", "steward/work", env=old)
    lab.wait_unlocked(lane, "lane.exited")
    worktree = lanerecord.record(lab.root, lane)["worktree"]
    git("push", "--quiet", f"file://{lab.origin}", f"{mirrored}:refs/heads/steward/work", cwd=worktree)
    assert git("for-each-ref", "refs/remotes/origin/steward", cwd=worktree) == ""
    head = git("rev-parse", mirrored, cwd=worktree)
    columns = {"repo_id": "app", "state": "OPEN", "head": head, "stale_at": FRESH} | row
    values = (columns["repo_id"], 8, "work", columns["state"], columns["head"])
    with contextlib.closing(cache.refresh(lab.root)) as connection:
        connection.execute(
            "INSERT INTO prs VALUES (?,?,?,?,?,?,?,?,?)", (*values, "[]", None, T0, columns["stale_at"])
        )
        connection.commit()
    if fresh:  # made at the tick's own time, so 0 s old
        monkeypatch.setenv("GIT_COMMITTER_DATE", LATER["STEWARD_CLOCK"])
        git("commit", "--quiet", "--allow-empty", "-m", "fresh", cwd=worktree)
    lanewatch._tick_lanes(lab.root, {**os.environ, **LATER})
    assert [event["data"]["text"] for event in logged(lab.root, "lane.unpushed")] == said
