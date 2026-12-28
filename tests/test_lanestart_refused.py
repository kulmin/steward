"""A start refused once it began (`lanestart.start`): recorded and printed without a token its cause
holds, whole however long, leaving only its branch, no tree and no blob nothing names, and its lane retired
only once its tree is gone, even when the removal's git gives no answer."""

import json
import os
import time
from pathlib import Path

import plainfixtures
import pytest
from helpers import steward
from lanefixtures import CHOSEN, git
from plainfixtures import worktree_of
from systemfixtures import fed_after, write_script
from wording import GITHUB_TOKEN, WITHHELD

from steward import blobs, cli, dispatch, gitrun, lanerecord, log, plain, refusals
from steward.eventread import log_files

# The fixtures of the plain lane tests
lab = plainfixtures.lab


def test_a_refused_start_leaves_only_its_branch_which_the_next_start_reuses(lab, monkeypatch):
    lab.configure(backend="plain")
    tmux_gone(lab, monkeypatch)
    result = lab.start("--kind", "author", "--branch", "steward/fix-it")
    assert result.returncode == 1
    *_, refused, retired = lab.events()
    lane = refused["subject"].removeprefix("lane:")
    assert lane.startswith("lane_") and lane in result.stderr and refused["kind"] == "lane.refused"
    assert retired["kind"] == "lane.retired"  # nothing is left, so nothing waits for `lane retire`
    assert not (dispatch.worktrees_dir(lab.root) / lane).exists()
    # Steward never deletes a lane's branch: it names it, and one holding nothing the base lacks is reused.
    assert retired["data"]["branch"] == "steward/fix-it" and git(
        "branch", "--list", "steward/fix-it", cwd=lab.source
    )
    assert lab.call(1) is None
    monkeypatch.setenv("STEWARD_TMUX", "steward-test-no-tmux")
    lab.configure()
    lane = lab.started("--kind", "author", "--branch", "steward/fix-it")
    assert git("branch", "--show-current", cwd=worktree_of(lab, lane)) == "steward/fix-it"
    # Held by that lane, it is neither reused nor moved, though the base moved on.
    tip = git("rev-parse", "steward/fix-it", cwd=lab.source)
    git("push", "--quiet", "origin", "feature:main", cwd=lab.seed)
    held = lab.start("--kind", "author", "--branch", "steward/fix-it")
    assert held.returncode == 1 and worktree_of(lab, lane) in held.stderr
    assert git("rev-parse", "steward/fix-it", cwd=lab.source) == tip


@pytest.mark.parametrize(
    ("cause", "said"),
    [
        pytest.param(
            "a worktree path",
            "the lane's branch is checked out in a worktree. The branch: withheld. The worktree: withheld",
            id="path",
        ),
        # A base origin lacks, refused before any fetch, as a fetch's refspec would take another ref
        pytest.param(
            "git",
            "origin has no ref of the exact name steward fetches; push it, or name one origin has. The ref: "
            "refs/heads/withheld",
            id="git",
        ),
        # A lane's ref below the PR's branch, which git names when it refuses to make the branch.
        pytest.param(
            "a lane's ref",
            "git worktree add failed. The command: git worktree add --quiet --no-checkout -b withheld "
            "{worktree} {sha}. Git said: withheld",
            id="ref",
        ),
        pytest.param("tmux", "tmux new-session failed. Tmux said: withheld", id="tmux"),
        pytest.param(
            "tmux, not UTF-8", "tmux new-session failed. Tmux said: withheld", id="tmux-bytes"
        ),  # #169
        # The OSError of a tmux that cannot run, which names it (#273).
        pytest.param(
            "tmux cannot run", "tmux new-session could not run. The system said: withheld", id="tmux-gone"
        ),
    ],
)
def test_a_refused_start_is_recorded_and_printed_without_a_token_its_cause_holds(
    lab, monkeypatch, cause, said
):
    # A source repository's worktree path, git's stderr and tmux's, before the launch record and after it: the
    # refusal is still recorded, and neither the record nor the print holds the token (#105), only what
    # steward did not write is withheld, in place, and no other command's remedy stands in for it.
    lab.configure(backend="plain")
    args = ["--kind", "author"]
    if cause == "a worktree path":
        held = str(lab.tmp / GITHUB_TOKEN)
        git("worktree", "add", "--quiet", "-b", "steward/fix-it", held, "main", cwd=lab.source)
        args += ["--branch", "steward/fix-it"]
    elif cause == "git":
        args += ["--base", GITHUB_TOKEN]  # which origin lacks
    elif cause == "a lane's ref":
        git("branch", f"feature/{GITHUB_TOKEN}", "main", cwd=lab.source)
        args += ["--pr", "7"]
    elif cause == "tmux cannot run":
        tmux_gone(lab, monkeypatch, GITHUB_TOKEN)
    else:
        stderr = GITHUB_TOKEN + ("\\377" if cause == "tmux, not UTF-8" else "")  # printf's octal escape
        tmux = write_script(lab.bin / "tmux-says", f"printf '{stderr}\\n' >&2; exit 1")
        monkeypatch.setenv("STEWARD_TMUX", tmux.name)
    result = lab.start(*args)
    refused = next(event for event in lab.events() if event["kind"] == "lane.refused")
    lane, reason = refused["subject"].removeprefix("lane:"), refused["data"]["reason"]
    said = said.format(
        url="https://github.com/kulmin/app.git",
        worktree=dispatch.worktrees_dir(lab.root) / lane,
        sha=git("rev-parse", "feature", cwd=lab.origin),
    )
    assert result.returncode == 1 and reason == WITHHELD + said and f"{lane}: {reason}" in result.stderr
    assert GITHUB_TOKEN not in result.stderr + json.dumps(lab.events())
    assert lab.kinds(lane)[-1] == ("lane.refused" if cause in ("a worktree path", "git") else "lane.retired")


def test_a_start_refused_for_long_with_the_blob_store_planted_is_recorded_and_printed_whole(lab, monkeypatch):
    # What tmux says may run past an event line; the refusal is still recorded, cut to fit with no blob,
    # while the start prints it whole (#274).
    lab.configure(backend="plain")
    said = "no server here " * 400
    store = lab.root / "state" / "blobs"
    plant = f"[ -L {store} ] || {{ mv {store} {store}-elsewhere && ln -s {store}-elsewhere {store}; }}"
    tmux = write_script(lab.bin / "tmux-says", f"{plant}\nprintf '{said}' >&2; exit 1")
    monkeypatch.setenv("STEWARD_TMUX", tmux.name)
    result = lab.start("--kind", "author")
    assert result.returncode == 1 and store.is_symlink()
    refused = next(event for event in lab.events() if event["kind"] == "lane.refused")
    lane, reason = refused["subject"].removeprefix("lane:"), refused["data"]["reason"]
    assert f"{lane}: tmux new-session failed. Tmux said: {said.strip()}\n" in result.stderr
    assert reason == log.fitted("tmux new-session failed. Tmux said: ", refusals.Written(said.strip()))
    assert log.CUT in reason and lab.kinds(lane)[-1] == "lane.retired"


def tmux_gone(lab, monkeypatch, name="tmux-gone"):
    """tmux cannot run, so a plain start is refused after lane.started."""
    tmux = lab.bin / name
    tmux.write_text("#!/nonexistent/sh\n")
    tmux.chmod(0o755)
    monkeypatch.setenv("STEWARD_TMUX", tmux.name)


@pytest.mark.skipif(os.geteuid() == 0, reason="root deletes in a read-only directory")
@pytest.mark.parametrize("removal", ["refused start", "retire"])
def test_a_lane_whose_worktree_stays_is_retired_only_once_it_is_gone(lab, monkeypatch, removal):
    # A build left a directory nothing may delete in, as a read-only module cache, there: neither a start
    # refused after lane.started (its tmux, which made the cache, fails) nor a `lane retire` retires the lane
    # while that worktree stays, and the branch it kept serves a second lane, whatever the first one's later
    # retire does. The removal took the tree's git link, so once the owner frees the cache, a retire removes
    # the rest unchecked.
    lab.configure(backend="plain")
    lab.ignore("cache/")
    build = "mkdir -p cache && touch cache/module; chmod 555 cache"
    lab.set_behaviour(f"{build}; exec sleep 60")
    if removal == "refused start":
        tmux = write_script(
            lab.bin / "tmux-builds",
            f'while [ $# -gt 0 ]; do [ "$1" = -c ] && cd "$2"; shift; done\n{build}; exit 1',
        )
        monkeypatch.setenv("STEWARD_TMUX", tmux.name)
        result = lab.start("--kind", "investigate", "--branch", "steward/fix-it")
        lane = lab.events()[0]["subject"].removeprefix("lane:")
        expected = f"left for `steward lane retire {lane}`: the worktree"
    else:
        lane = lab.started("--kind", "investigate", "--branch", "steward/fix-it")
        made = Path(lanerecord.owned(lab.root, lane)["worktree"]) / "cache" / "module"
        lab.wait(made.exists, what="the lane's build", lane=lane)
        result = steward("lane", "retire", lane, cwd=lab.root)
        expected = "could not remove the worktree"
    worktree = Path(lanerecord.owned(lab.root, lane)["worktree"])
    expected += f" {worktree}, its git link gone: steward could not delete all of it; make what is left "
    expected += "deletable"
    assert result.returncode == 1 and expected in result.stderr
    assert lab.status(lane) == ("failed" if removal == "refused start" else "stopped")  # never taken for dead
    assert (worktree / "cache" / "module").exists()

    monkeypatch.setenv("STEWARD_TMUX", "steward-test-no-tmux")
    lab.configure(backend="plain")
    second = worktree_of(lab, lab.started("--kind", "investigate", "--branch", "steward/fix-it"))
    (worktree / "cache").chmod(0o755)
    assert steward("lane", "retire", lane, cwd=lab.root).returncode == 0
    assert lab.status(lane) == "retired" and not worktree.exists()
    assert git("branch", "--show-current", cwd=second) == "steward/fix-it"
    assert git("rev-parse", "steward/fix-it", cwd=lab.source) == git("rev-parse", "main", cwd=lab.origin)


@pytest.mark.parametrize("removal", ["refused start", "retire"])
def test_a_removal_whose_git_gives_no_answer_still_ends_its_lane(lab, monkeypatch, capsys, removal):
    # A lane made a tree's registration file a FIFO (another tree's, or its own), which every `git worktree`
    # command reads: the removal's git is cut off once its bound passes, and steward deletes the rest, never
    # reading that FIFO itself, so a refused start still records its refusal and a retire still retires.
    lab.configure(backend="plain")
    monkeypatch.setattr(gitrun, "GIT_WAIT", 1)
    monkeypatch.chdir(lab.root)
    if removal == "refused start":
        fifo = lab.source / ".git" / "worktrees" / "planted" / "gitdir"
        tmux = write_script(lab.bin / "tmux-plants", f"mkdir {fifo.parent} && mkfifo {fifo}; exit 1")
        monkeypatch.setenv("STEWARD_TMUX", tmux.name)
        (lab.tmp / "spec.md").write_text("Do the thing.")
        command = ["lane", "start", *CHOSEN, "--kind", "author", "--spec", str(lab.tmp / "spec.md")]
    else:
        lab.set_behaviour("steward lane done --outcome succeeded --body done")
        lane = lab.started("--kind", "author")
        lab.wait_kind(lane, "lane.done")
        fifo = Path(lanerecord.owned(lab.root, lane)["gitdir"]) / "gitdir"
        fifo.unlink()
        os.mkfifo(fifo)
        command = ["lane", "retire", lane]
    began = time.monotonic()
    with fed_after(fifo, 10):
        code = cli.main(command)
    assert time.monotonic() - began < 10
    if removal == "refused start":
        *_, refused, retired = lab.events()
        lane = refused["subject"].removeprefix("lane:")
        assert code == 1 and refused["kind"] == "lane.refused" and "left for" not in refused["data"]["reason"]
        assert retired["kind"] == "lane.retired"
    else:
        assert code == 0 and lab.status(lane) == "retired", capsys.readouterr().err
    launch = lanerecord.owned(lab.root, lane)
    assert not Path(launch["worktree"]).exists() and not Path(launch.get("gitdir") or "/nonexistent").exists()


def test_a_checkout_that_fails_once_git_made_the_tree_leaves_no_tree(lab, monkeypatch):
    # `git worktree add` may fail once it made part of the tree: recorded first, the tree is the refusal's
    # to remove (#47 F11, M11).
    made = plain.add_worktree

    def fails(source, path, target):
        made(source, path, target)
        raise refusals.Refused("git worktree add failed")

    monkeypatch.setattr(plain, "add_worktree", fails)
    monkeypatch.chdir(lab.root)
    (lab.tmp / "spec.md").write_text("Do the thing.")
    assert cli.main(["lane", "start", *CHOSEN, "--kind", "author", "--spec", str(lab.tmp / "spec.md")]) == 1
    lane = lab.events()[0]["subject"].removeprefix("lane:")
    assert lab.kinds(lane) == ["lane.refused", "lane.retired"]
    assert not list(dispatch.worktrees_dir(lab.root).iterdir())


def test_a_refused_lane_started_stores_no_blob_that_nothing_names(lab, monkeypatch, capsys):
    # A lane.started too long even with its fields in blobs stores none of the spec, argv and rules blobs it
    # names (#379); the brief stays, as the lane's record names it.
    lab.configure(backend="plain")
    monkeypatch.setattr("steward.events.MAX_LINE", 800)
    monkeypatch.chdir(lab.root)
    (lab.tmp / "spec.md").write_text("Do the thing.")
    assert cli.main(["lane", "start", *CHOSEN, "--kind", "author", "--spec", str(lab.tmp / "spec.md")]) == 1
    assert "lane.started event is" in capsys.readouterr().err
    named = "".join(path.read_text() for path in log_files(lab.root)) + json.dumps(
        lanerecord.records(lab.root)
    )
    stored = {path.name for path in (lab.root / "state" / "blobs").rglob("*") if path.is_file()}
    assert stored and {sha for sha in stored if blobs.PREFIX + sha not in named} == set()
