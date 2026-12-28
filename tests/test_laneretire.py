"""`steward lane retire` (`laneretire.retire`): its receipt written once, under the lane's own id, its
agent stopped first, a tree with work or unpushed commits kept, a lane whose directory or git link is gone
refused as with it there, the repo it started on asked, and each refusal in one line."""

import os
import shutil
import signal
import subprocess
from pathlib import Path

import plainfixtures
import pytest
from gitfixtures import removed_as_told
from helpers import steward
from lanefixtures import git, kept
from plainfixtures import AS_STEP, worktree_of
from startfixtures import assert_retired_again_closes
from systemfixtures import Cut, cut, needs

from steward import agenttmp, cli, doctorlanes, filesystem, lanelock, lanerecord, lanerun, lanes, process

# The fixtures of the plain lane tests
lab = plainfixtures.lab


def test_a_retire_whose_event_failed_leaves_it_to_the_next_retire(lab, monkeypatch, capsys):
    # Neither a lane.retired the lane wrote, though it says the same, nor a record a hand edit took the
    # branch off keeps the next retire from writing the receipt (#47 F8).
    lane = lab.worked("--kind", "author")
    record = lanerecord.owned(lab.root, lane)
    head = record["checked_out"]
    lab.write_record(lane, without=("branch",))
    append = lanes.append

    def fails(root, lane, kind, *args, **kwargs):
        if kind == "lane.retired":
            raise PermissionError(13, "Permission denied")  # a log the owner cannot write to just then
        return append(root, lane, kind, *args, **kwargs)

    monkeypatch.setattr(lanes, "append", fails)
    monkeypatch.chdir(lab.root)
    assert cli.main(["lane", "retire", lane]) == 1 and lanerecord.owned(lab.root, lane)["retired"]
    monkeypatch.setattr(lanes, "append", append)
    receipt = {"worktree": record["worktree"], "head": head, "branch": None}
    lanes.append(lab.root, lane, "lane.retired", receipt, os.environ, by=f"lane:{lane}")
    capsys.readouterr()
    assert cli.main(["lane", "retire", lane]) == 0 and cli.main(["lane", "retire", lane]) == 0
    assert capsys.readouterr().out == f"retired {lane}\n{lane} is already retired\n"
    receipts = [event["data"] for event in lab.events(lane) if event["kind"] == "lane.retired"]
    assert receipts == [receipt, receipt] and lab.status(lane) == "retired"


def left_named(root):
    """What doctor says of what the retires left."""
    left = doctorlanes.agent_leftovers(root, lanerecord.records(root), dict(os.environ))
    return ["".join(line) for line in left]


def test_a_lanes_scratch_folder_is_deleted_with_a_word_or_kept_on_demand_until_it_is_retired_again(
    lab, monkeypatch, capsys
):
    # A coordinator lost what a fresh lane was to go on with, as no retire said it deletes the folder (#892).
    # One told to keep it, but refused for work in the tree, has the ack that ends it keep it too. What was
    # kept goes with a word however small, and with nothing left to keep, the option says so.
    monkeypatch.chdir(lab.root)
    deleted, handed = lab.worked("--kind", "author"), lab.worked("--kind", "author")
    gone, own = (agenttmp.own_tmp(lab.root, lane) for lane in (deleted, handed))
    # Beside a chain of directories, below which the count comes back up to it
    (gone / "a" / "b" / "c" / "d" / "e").mkdir(parents=True)
    (gone / "a" / "results").write_bytes(os.urandom(3 << 20))
    (own / "results").write_text("a few\n")
    weight, size = "3.0 MiB", filesystem.disk_use(own)
    draft = Path(worktree_of(lab, handed), "notes.txt")
    draft.write_text("draft")
    assert cli.main(["lane", "retire", handed, "--keep-scratch"]) == 1
    draft.unlink()
    capsys.readouterr()
    assert cli.main(["lane", "retire", deleted]) == cli.main(["lane", "retire", handed]) == 0
    said = (
        f"retired {deleted}, its folder {gone} deleted ({weight})\nretired {handed}, its folder {own} kept "
    )
    assert capsys.readouterr().out == f"{said}({size})\n"
    assert not gone.exists() and (own / "results").is_file()
    (line,) = left_named(lab.root)
    assert f"its folder {own} kept as asked ({size})" in line
    assert f"`steward lane retire {handed}` deletes it" in line
    assert cli.main(["lane", "retire", handed]) == 0 and not own.exists() and left_named(lab.root) == []
    assert capsys.readouterr().out == f"{handed} is already retired, its folder {own} deleted ({size})\n"
    assert cli.main(["lane", "retire", handed, "--keep-scratch"]) == 1
    assert "no scratch folder here to keep" in capsys.readouterr().err


def test_a_folder_a_retire_was_told_to_keep_is_deleted_by_no_retire_that_ends_or_overlaps_that_one(
    lab, monkeypatch
):
    # A park run again deleted one, and so did an ack beside the retire told to keep it (#892). Doctor says
    # of each state what the retire it names does there.
    monkeypatch.chdir(lab.root)
    lane, raced = lab.worked("--kind", "author"), lab.worked("--kind", "author")
    own = agenttmp.own_tmp(lab.root, lane)
    with monkeypatch.context() as patched:
        cut(patched, lanes, "append", lambda root, lane, kind, *args, **kwargs: kind == "lane.retired")
        with pytest.raises(Cut):
            cli.main(["lane", "retire", lane, "--keep-scratch"])
    for ends in ({}, {"parked": "ab" * 20}):  # that one cut off, then a park before its `lane.parked`
        lanerecord.update_record(lab.root, lane, **ends)
        (line,) = left_named(lab.root)
        assert line.endswith("goes on with its retire, which has not ended, and leaves the folder")
        assert cli.main(["lane", "retire", lane]) == 0 and own.is_dir()
    assert lab.status(lane) == "parked"
    assert lanerun.retire(lab.root, lane, dict(os.environ)) == 0 and own.is_dir()  # as an ack calls it
    assert cli.main(["lane", "retire", lane, "--keep-scratch"]) == 0 and own.is_dir()
    locked = lanelock.locked

    def beside(root, lane):  # one told to keep the folder takes the lane's lock first
        monkeypatch.setattr(lanelock, "locked", locked)
        assert cli.main(["lane", "retire", lane, "--keep-scratch"]) == 0
        return locked(root, lane)

    monkeypatch.setattr(lanelock, "locked", beside)
    assert cli.main(["lane", "retire", raced]) == 0 and agenttmp.own_tmp(lab.root, raced).is_dir()


def test_a_retire_of_a_lane_receipted_in_another_form_writes_no_second_receipt(lab, monkeypatch):
    # A receipt an older steward wrote (pre-#97: no `removing` on the record) still counts (#47 F8).
    lane = lab.worked("--kind", "author")
    monkeypatch.chdir(lab.root)
    assert cli.main(["lane", "retire", lane]) == 0
    lanerecord.update_record(lab.root, lane, removing=None)
    assert cli.main(["lane", "retire", lane]) == 0
    assert [event["kind"] for event in lab.events(lane)].count("lane.retired") == 1


# Parked on another machine, whose park logged a `lane.retired` too; or sent to one by a home that is gone
@pytest.mark.parametrize("logged", [("lane.started", "lane.retired", "lane.parked"), ("lane.sent",)])
def test_a_lane_with_no_record_on_this_machine_leaves_now_and_handoff_once_retired_by_hand(lab, logged):
    lane = "lane_01ELSEWHERE"
    assert f"no lane {lane}" in steward("lane", "retire", lane, "--by-hand", cwd=lab.root).stderr
    for kind in logged:
        lanes.append(lab.root, lane, kind, {}, os.environ, by="root")
    refused = steward("lane", "retire", lane, cwd=lab.root)
    assert refused.returncode == 1 and f"`steward lane retire {lane} --by-hand`" in refused.stderr
    assert lane in steward("now", cwd=lab.root).stdout
    assert (lane in steward("handoff", cwd=lab.root).stderr) == (logged == ("lane.sent",))
    retired = steward("lane", "retire", lane, "--by-hand", cwd=lab.root)
    assert retired.stdout == f"retired {lane} (by hand: nothing stopped or removed)\n"
    assert lane not in steward("now", cwd=lab.root).stdout
    assert lane not in steward("handoff", cwd=lab.root).stderr


@pytest.mark.folding  # no `folding` fixture: it holds on any filesystem, and CI's casefold step runs it too
def test_a_lane_id_in_another_case_retires_the_lane_under_its_own_id(lab):
    # Copied from the lane's branch name, the id is in lower case. A case-folding filesystem (macOS's APFS)
    # opened its record all the same, and the retire logged under that phantom id: the lane stayed exited and
    # its expectation open, later OVERDUE (#482). On any filesystem the id is the lane's own.
    lane = lab.started("--kind", "author")
    lab.wait_unlocked(lane, "lane.exited")
    retired = steward("lane", "retire", lane.lower(), cwd=lab.root)
    assert retired.returncode == 0 and lab.status(lane) == "retired", retired.stderr
    assert steward("expect", "list", cwd=lab.root).stdout == ""


def test_retire_stops_the_agent_first_then_keeps_a_dirty_worktree(lab):
    lab.set_behaviour("echo draft > notes.txt; exec sleep 60")
    lane = lab.started("--kind", "author")
    lab.wait(lambda: lab.call(1), what="the agent", lane=lane)
    (supervisor,) = [event["data"] for event in lab.events(lane) if event["kind"] == "lane.supervisor"]
    assert os.getpgid(supervisor["pid"]) != os.getpgrp()  # its own group: stopping it never hits ours
    worktree = worktree_of(lab, lane)
    lab.wait(lambda: os.path.exists(f"{worktree}/notes.txt"), what="the draft", lane=lane)

    assert lane in steward("expect", "list", cwd=lab.root).stdout  # it never reported done
    git(
        "config", "--global", "status.showUntrackedFiles", "no", cwd=lab.tmp
    )  # a new file counts all the same
    kept = steward("lane", "retire", lane, cwd=lab.root)
    assert kept.returncode == 1 and "uncommitted" in kept.stderr
    assert steward("expect", "list", cwd=lab.root).stdout == ""  # so `watch expectations` never says OVERDUE
    assert not process.alive(supervisor["pid"], supervisor["pid_start"])
    assert lab.status(lane) == "stopped" and os.path.isdir(worktree)

    os.remove(f"{worktree}/notes.txt")
    assert steward("lane", "retire", lane, cwd=lab.root).returncode == 0
    assert lab.status(lane) == "retired" and not os.path.exists(worktree)


def test_retire_refuses_in_one_line_a_launched_lane_with_no_git_directory_on_record(lab):
    # An older steward's launch record names no git directory and counts as launched. A retire never trusts
    # the tree's own `.git`, which the lane may redirect, so it refuses, in one line (#79). Its agent runs on:
    # one that exited has its supervisor take the lane lock for `lane.exited` just as the retire takes it.
    lab.set_behaviour("exec sleep 60")
    lane = lab.started("--kind", "author")
    lanerecord.update_record(lab.root, lane, gitdir=None)
    worktree = worktree_of(lab, lane)
    refusal = steward("lane", "retire", lane, cwd=lab.root)
    held = f"not retired, {kept(lab.root, lane)}"
    refused = f"steward lane retire: stopped {lane}, {held}: the worktree {worktree} "
    assert refusal.returncode == 1 and refusal.stderr.startswith(refused) and refusal.stderr.count("\n") == 1
    assert "lane.stopped" in lab.kinds(lane) and os.path.isdir(worktree)


def test_retire_keeps_a_worktree_with_unpushed_commits_and_the_branch_once_they_are_pushed(lab):
    # Kept, the retire says what the tree and the lane's own folder take on disk; once pushed, it removes
    # the tree (#687).
    unpushed = 'git commit --quiet --allow-empty -m "not pushed"'
    lane = lab.worked("--kind", "author", "--branch", "steward/fix-it", did=unpushed)
    refusal = steward("lane", "retire", lane, cwd=lab.root)
    worktree = worktree_of(lab, lane)
    held = f"not retired, {kept(lab.root, lane)}: "
    assert refusal.returncode == 1 and refusal.stderr.startswith(
        f"steward lane retire: stopped {lane}, {held}"
    )
    assert "(1 commits not pushed, at HEAD " in refusal.stderr
    assert os.path.isdir(worktree)
    git("push", "--quiet", "origin", "HEAD", cwd=worktree)
    # Pushed is what origin holds, asked of it (#122): a branch there never fetched here refuses nothing.
    elsewhere = git("commit-tree", "-m", "elsewhere", "HEAD^{tree}", cwd=lab.origin)
    git("update-ref", "refs/heads/elsewhere", elsewhere, cwd=lab.origin)
    assert steward("lane", "retire", lane, cwd=lab.root).returncode == 0
    assert not os.path.exists(worktree)
    assert git("rev-parse", "steward/fix-it", cwd=lab.source) == git(
        "rev-parse", "steward/fix-it", cwd=lab.origin
    )


# What the git directory of a lane whose directory is gone holds, and what a retire's refusal names
GONE = {
    "commits only its detached HEAD holds": (
        "git checkout --quiet --detach && git commit --quiet --allow-empty -m mine",
        "(1 commits not pushed, at HEAD ",
    ),
    "staged changes": ("echo staged > staged && git add staged", "(uncommitted changes)"),
    "a submodule's git directory": ('mkdir -p "$(git rev-parse --git-dir)/modules/lib"', "/modules (lib)"),
    "nothing to lose": ("true", None),
    "a pushed gitlink never checked out": (
        "mkdir lib && git update-index --add --cacheinfo 160000,$(git rev-parse HEAD),lib && "
        "git commit --quiet -m lib && git push --quiet origin HEAD:refs/heads/lib",
        None,
    ),
    "a staged gitlink its pushed .gitmodules ignores": (
        "mkdir lib && git update-index --add --cacheinfo 160000,$(git rev-parse HEAD),lib && "
        "git config -f .gitmodules submodule.lib.path lib && "
        "git config -f .gitmodules submodule.lib.ignore all && git add .gitmodules && "
        "git commit --quiet -m lib && git push --quiet origin HEAD:refs/heads/lib && "
        "git update-index --cacheinfo 160000,$(git rev-parse HEAD),lib",
        "(uncommitted changes)",
    ),
}


# Orca's own steps follow the check, so there one row that it refuses and one that it does not
@pytest.mark.parametrize(
    ("either_lab", "held"),
    [
        *(("plain", held) for held in GONE),
        *(("orca", held) for held in ("commits only its detached HEAD holds", "nothing to lose")),
    ],
    indirect=["either_lab"],
)
def test_retire_refuses_a_lane_whose_directory_is_gone_as_it_would_with_the_directory_there(either_lab, held):
    # The owner deleted the lane's directory by hand; git lists the tree until it prunes it, and its git
    # directory holds the tree's HEAD and its submodules' git directories, which the removal would delete
    # (#112). The retire checks them through the launch record's git directory and refuses as it would with
    # the directory there; once the owner took the refusal's step, and only that, it retires the lane.
    lab, (work, refused) = either_lab, GONE[held]
    lane = lab.worked("--kind", "author", did=work)
    launch = lanerecord.owned(lab.root, lane)
    worktree, gitdir = Path(launch["worktree"]), Path(launch["gitdir"])
    head = git("rev-parse", "HEAD", cwd=worktree)
    shutil.rmtree(worktree)
    if refused:
        kept = steward("lane", "retire", lane, cwd=lab.root)
        assert kept.returncode == 1 and refused in kept.stderr, kept.stderr
        assert lab.status(lane) == "stopped" and gitdir.is_dir()
        if "commits" in refused:
            gone = (
                f"the worktree {worktree}, its directory gone, holds work; its removal deletes the work "
                f"there (1 commits not pushed, at HEAD {head})"
            )
            assert gone in kept.stderr, kept.stderr
        assert removed_as_told(kept.stderr)
    retired = steward("lane", "retire", lane, cwd=lab.root)
    assert retired.returncode == 0 and lab.status(lane) == "retired" and not gitdir.exists(), retired.stderr


@pytest.mark.parametrize("name", ["HEAD", "gitdir"])
def test_retire_refuses_a_lane_that_took_its_own_trees_git_link_where_it_may_hold_work(either_lab, name):
    # A lane that deleted its tree's directory and its git directory's HEAD or `gitdir`, before any removal of
    # steward's took that link, leaves no receipt of one (`removing`): the rest of its git directory may hold
    # work, its index's staged changes, so the retire refuses rather than delete it unchecked (#275).
    lab = either_lab
    lane = lab.worked("--kind", "author", did="echo new > new && git add new")
    launch = lanerecord.owned(lab.root, lane)
    worktree, gitdir = Path(launch["worktree"]), Path(launch["gitdir"])
    shutil.rmtree(worktree)
    (gitdir / name).unlink()
    kept = steward("lane", "retire", lane, cwd=lab.root)
    assert kept.returncode == 1 and (gitdir / "index").is_file(), kept.stderr


def test_retire_checks_a_lane_against_the_repo_it_started_on_whatever_project_toml_says_now(lab):
    # The owner may drop or rename a repo in project.toml while a lane of it runs; its retire still asks the
    # repo the lane started on what it holds, and removes a tree with nothing to lose.
    lane = lab.worked("--kind", "author")
    (lab.root / "project.toml").write_text(lab.skeleton)
    retired = steward("lane", "retire", lane, cwd=lab.root)
    assert retired.returncode == 0 and lab.status(lane) == "retired", retired.stderr


@pytest.mark.parametrize("toml", ["skeleton", "[unclosed\n"], ids=["without the repo", "that does not parse"])
def test_retire_refuses_in_one_line_an_older_record_that_project_toml_gives_no_repo(lab, toml):
    # An older steward's record names no slug, so its retire asks project.toml for the lane's repo. With no
    # answer there, it refuses in one line, and stops the lane, as every refusal after its agent's stop does.
    lab.set_behaviour("steward lane done --outcome succeeded --body done")
    lane = lab.started("--kind", "author")
    lab.wait_unlocked(lane, "lane.exited")  # past its supervisor's last write of the record
    lab.write_record(lane, without=("slug",))
    (lab.root / "project.toml").write_text(lab.skeleton if toml == "skeleton" else toml)
    kept = steward("lane", "retire", lane, cwd=lab.root)
    assert kept.returncode == 1 and "'s record names no GitHub repo" in kept.stderr, kept.stderr
    assert kept.stderr.count("\n") == 1, kept.stderr
    assert lab.status(lane) == "stopped" and os.path.isdir(worktree_of(lab, lane))


@pytest.mark.parametrize("broken", ["origin", "shallow"])
def test_retire_refuses_in_one_line_quoting_git_after_its_step_while_it_cannot_check_work(lab, broken):
    # Origin gone, or a line the lane wrote in the shared repository's `shallow`, which steward's git reads
    # too, so `git status` and `git rev-list` fail quoting it: the refusal names the work in steward's words,
    # and what git said only after steward's whole step, behind a fixed marker, however it reads (#314).
    shallow = f"printf '%s\\n' '{AS_STEP}' >> \"$(git rev-parse --git-common-dir)/shallow\"\n"
    lane = lab.worked("--kind", "author", did=shallow if broken == "shallow" else "")
    if broken == "origin":
        lab.origin.rename(lab.origin.with_name("gone.git"))
    kept = steward("lane", "retire", lane, cwd=lab.root)
    assert kept.returncode == 1 and kept.stderr.count("\n") == 1, kept.stderr
    failed, said = {
        "origin": ("ls-remote https://github.com/kulmin/app.git", "does not appear to be a git repository"),
        "shallow": ("rev-list --count --ignore-missing --stdin", f"bad shallow line: {AS_STEP}"),
    }[broken]
    step, marker, told = kept.stderr.partition("; then retire the lane. Git said: ")
    assert f"commits steward could not check (git {failed} failed)); keep what you need" in step, kept.stderr
    assert marker and AS_STEP not in step and said in told, kept.stderr
    assert lab.status(lane) == "stopped" and os.path.isdir(worktree_of(lab, lane))


def test_retire_refuses_in_one_line_a_file_at_the_worktree_path_once_its_git_directory_is_gone(lab):
    # Where the tree was, a file; its git directory gone too. Git cannot run there, and the retire says so in
    # one line, never a traceback (#122); the refusal's step clears it.
    lane = lab.worked("--kind", "author")
    launch = lanerecord.owned(lab.root, lane)
    worktree, gitdir = Path(launch["worktree"]), Path(launch["gitdir"])
    shutil.rmtree(worktree)
    shutil.rmtree(gitdir)
    worktree.write_text("a file\n")
    refusal = steward("lane", "retire", lane, cwd=lab.root)
    refused = f"steward lane retire: stopped {lane}, not retired, {kept(lab.root, lane, tree=False)}: "
    assert refusal.returncode == 1 and refusal.stderr.startswith(refused), refusal.stderr
    assert refusal.stderr.count("\n") == 1 and worktree.is_file()
    assert removed_as_told(refusal.stderr)
    retired = steward("lane", "retire", lane, cwd=lab.root)
    assert retired.returncode == 0 and lab.status(lane) == "retired", retired.stderr


def test_retire_stops_an_agent_whose_supervisor_was_killed(lab):
    needs("/proc")
    lab.set_behaviour("exec sleep 60")
    lane = lab.started("--kind", "author")
    lab.wait(lambda: lab.call(1), what="the agent", lane=lane)
    (supervisor,) = [event["data"] for event in lab.events(lane) if event["kind"] == "lane.supervisor"]
    os.kill(supervisor["pid"], signal.SIGKILL)  # the agent lives on, orphaned, in the supervisor's group
    lab.wait(lambda: not process.alive(supervisor["pid"], supervisor["pid_start"]), what="the supervisor")
    assert subprocess.run(["pgrep", "-g", str(supervisor["pid"])], capture_output=True).returncode == 0
    assert steward("lane", "retire", lane, cwd=lab.root).returncode == 0
    assert subprocess.run(["pgrep", "-g", str(supervisor["pid"])], capture_output=True).returncode == 1
    assert steward("expect", "list", cwd=lab.root).stdout == ""
    assert_retired_again_closes(lab, lane)
