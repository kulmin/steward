"""The bit check (`bitcheck`): what git reads that a lane made unreadable, in its tree, its git directory
or the shared store, refuses a retire, resume or start with a remedy that keeps the lane, naming the
directory before what git said; a start steward refuses itself keeps its reason; and what a live git renames
or removes is gone, never unreadable."""

import os
import re
import shlex
import signal
import stat
import sys
from pathlib import Path

import plainfixtures
import pytest
from gitfixtures import HIDDEN, NOT_A_LANE_BRANCH, denied
from helpers import steward
from lanefixtures import git
from plainfixtures import AS_STEP

from steward import (
    bitcheck,
    cli,
    gitrun,
    laneaction,
    lanecmd,
    lanerecord,
    laneremove,
    lanetree,
    refusals,
    startchecks,
)

# The fixtures of the plain lane tests
lab = plainfixtures.lab


# An agent that takes the owner's bits off a path (argv 1, to the octal mode argv 2) as it is stopped: once
# its SIGTERM handler is in place (argv 3 made), the handler's chmod, then the end of the agent's group.
TAKES_BITS = """\
import os, signal, sys, time

at, mode, ready = sys.argv[1:]


def stopped(number, frame):
    os.chmod(at, int(mode, 8))
    os.killpg(0, signal.SIGKILL)


signal.signal(signal.SIGTERM, stopped)
open(ready, "w").close()
time.sleep(60)
"""


# What of a lane's tree, its git directory or the shared store loses the owner's bits, and the mode it is left
UNREADABLE = [
    *(("tree", 0o000), ("git directory", 0o300), ("refs", 0o000), ("objects", 0o600), ("refs/heads", 0o000)),
    *(("refs as it stops", 0o000), ("refs/heads as it stops", 0o000), ("refs/step", 0o000)),
]
# Once the lane is stopped, a resume makes a retire's own checks of these, so a retire alone proves them
UNREADABLE_ALIKE = [
    *(("tree", 0o600), ("git directory", 0o000), ("git directory", 0o600), ("git directory", 0o100)),
    *(("logs", 0o300), ("index", 0o000), ("git directory/step", 0o000), ("git directory/step", 0o300)),
]


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads and searches any directory")
@pytest.mark.parametrize(
    ("what", "mode", "command"),
    [
        *((what, mode, command) for what, mode in UNREADABLE for command in ("retire", "resume")),
        *((what, mode, "retire") for what, mode in UNREADABLE_ALIKE),
    ],
    ids=lambda value: f"{value:03o}" if isinstance(value, int) else value,
)
def test_what_git_reads_made_unreadable_refuses_with_a_remedy_that_keeps_the_lane(lab, command, what, mode):
    # A lane may take bits off its own tree's directory, its git directory or what that holds, which git reads
    # (#104): a retire or a resume refuses in one line naming that and a remedy short of the tree's removal,
    # which would end a lane a resume takes over; followed, it lets the retry go on. So for a directory git
    # can search but steward cannot list, which may hide a link git would follow (`linkcheck.walked`); and
    # for the shared store's refs and objects, which the lane writes too (`git_dirs`): refused before any git,
    # which would find no repository there, at the start's first on a resume (`bitcheck.unreadable_store`);
    # and so for its agent taking them off as it stops, which a walk only after the stop finds. A path a
    # lane's names chose, one that reads as a step too (`/step`), shows only after steward's step (#311).
    stops = what.endswith(" as it stops")
    what = what.removesuffix(" as it stops")
    if stops:
        # Its group ignores SIGTERM, as a background job's may, so the agent's handler alone ends it, once its
        # chmod is done: the chmod lands within the stop, which waits for the group's leader, every run.
        agent, ready = lab.tmp / "takes-bits.py", lab.tmp / "ready"
        agent.write_text(TAKES_BITS)
        args = shlex.join(
            [sys.executable, str(agent), str(lab.source / ".git" / what), f"{mode:o}", str(ready)]
        )
        lab.set_behaviour(f"exec {args}\n")
        # ignored here, so the lane's supervisor and agent inherit it
        ignored = signal.signal(signal.SIGTERM, signal.SIG_IGN)
        try:
            paused = lab.started("--kind", "author", "--pr", "7")
        finally:
            signal.signal(signal.SIGTERM, ignored)
        lab.wait(ready.exists, "the agent's SIGTERM handler", lane=paused)
    else:
        lab.set_behaviour("steward lane done --outcome succeeded --body done")
        paused = lab.started("--kind", "author", "--pr", "7")
        lab.wait_kind(paused, "lane.exited")
    launch = lanerecord.owned(lab.root, paused)
    worktree, gitdir = Path(launch["worktree"]), Path(launch["gitdir"])
    common = gitdir.parent.parent
    at = {"tree": worktree, "git directory": gitdir, "logs": gitdir / "logs", "index": gitdir / "index"}.get(
        what, common / what
    )
    if what.endswith("/step"):
        at = (gitdir if what.startswith("git directory") else common) / "refs" / AS_STEP
        at.mkdir(parents=True)  # an older git (2.43) makes no tree refs
    bits = at.stat().st_mode
    resume = ("lane", "start", "--spec", "-", "--kind", "author", "--pr", "7", "--resume", paused)
    retry = ("lane", "retire", paused) if command == "retire" else resume
    if not stops:
        at.chmod(mode)
    try:
        kept = steward(*retry, cwd=lab.root, stdin="Do the thing.")
    finally:
        at.chmod(bits | (stat.S_IRUSR | stat.S_IWUSR if what == "index" else stat.S_IRWXU))  # the remedy
    assert kept.returncode == 1 and kept.stderr.count("\n") == 1, kept.stderr
    store = what.startswith(("refs", "objects"))
    early = store and command == "resume" and not stops  # refused at the start's first git, before the stop
    then = ", then retire the lane" if command == "retire" else ", then resume it"
    if store:
        top = common / what.split("/")[0]
        cause = f"{top} or a directory in it is not readable and searchable by you"
        refused = denied(cause, top, "" if early else then, at)
        refused = f"steward lane start: {refused}" if early else f"worktree {worktree}: {refused}"
    elif mode & stat.S_IXUSR:  # a retire walks every tree's registration, its name not steward's, first
        top = gitdir.parent if command == "retire" else gitdir
        cause = f"{top} or a directory in it cannot be listed (Permission denied){HIDDEN}"
        refused = f"worktree {worktree}: " + denied(cause, top, then, at)
    elif what == "tree":
        cause = f"{worktree} or a directory in it is not readable and searchable by you"
        tree = f"git cannot read all of the worktree {worktree}, so it may hide work there: "
        refused = tree + denied(cause, worktree, ", then retire or resume the lane again", at)
    else:
        cause = f"{gitdir} or a directory in it is not readable and searchable by you"
        marker = "The directory"
        if what == "index":
            cause, marker = f"{gitdir} holds a file that is not readable by you", "The file"
        refused = f"git cannot read lane {paused}'s worktree {worktree}: "
        refused += denied(cause, gitdir, ", then retire or resume the lane again", at, marker)
    assert kept.stderr.endswith(refused), kept.stderr
    # stopped, but by a resume refused before it stops the lane: which keeps it all the same
    assert lab.kinds(paused)[-1] == ("lane.exited" if early else "lane.stopped")
    lab.set_behaviour("exec sleep 60")
    again = steward(*retry, cwd=lab.root, stdin="Do the thing.")
    assert again.returncode == 0, again.stderr
    if command == "retire":
        assert not worktree.exists() and lab.status(paused) == "retired"
    else:
        assert lanerecord.owned(lab.root, paused).get("resumed_by") == again.stdout.strip()


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode-000 directory")
@pytest.mark.parametrize(
    ("what", "mode"),
    [
        *(("logs", 0o000), ("logs/refs/heads", 0o000)),
        *(("refs", 0o000), ("objects", 0o600), ("refs/remotes", 0o000)),
    ],
    ids=["logs-000", "logs-heads-000", "refs-000", "objects-600", "remotes-000"],
)
def test_a_start_whose_git_fails_on_a_store_directory_without_bits_names_it_and_the_remedy(
    lab, monkeypatch, capsys, what, mode
):
    # A lane may take bits off what of the shared store it writes (`git_dirs`), which another lane's start
    # reads and writes: its first git finds no repository without refs or objects, the fetch cannot write the
    # base's new tip in refs/remotes, and `worktree add -b` cannot append the new branch's reflog in logs
    # (#313). The start refuses in one line naming the directory and the owner's bits back, then what git
    # said; followed, the retry starts. Only a failed start walks the store: one whose gits succeed pays
    # nothing.
    if what == "refs/remotes":  # origin's main moves, so the fetch writes there (`gitfetch.fetch`)
        moved = git("commit-tree", "main^{tree}", "-p", "main", "-m", "moved", cwd=lab.seed)
        git("push", "--quiet", "origin", f"{moved}:refs/heads/main", cwd=lab.seed)
    common = Path(os.path.realpath(lab.source / ".git"))
    at, top = common / what, common / what.split("/")[0]
    bits = at.stat().st_mode
    at.chmod(mode)
    try:
        refused = lab.start("--kind", "author")
    finally:
        at.chmod(bits | stat.S_IRWXU)  # the remedy
    cause = f"{top} or a directory in it is not readable and searchable by you"
    assert refused.returncode == 1 and refused.stderr.count("\n") == 1, refused.stderr
    named = re.escape(denied(cause, top, "", at).removesuffix("\n"))
    command = "(\\. The command: git .+)?"  # a command that names a branch, behind its marker (#318)
    assert re.search(f": git .+ failed: {named}{command}\\. Git said: .+\n\\Z", refused.stderr), (
        refused.stderr
    )
    walked, unreadable = [], bitcheck.unreadable
    monkeypatch.setattr(bitcheck, "unreadable", lambda *args: walked.append(args) or unreadable(*args))
    monkeypatch.chdir(lab.root)
    (lab.tmp / "spec.md").write_text("Do the thing.")
    capsys.readouterr()
    assert cli.main(["lane", "start", "--kind", "author", "--spec", str(lab.tmp / "spec.md")]) == 0
    lab.wait_kind(capsys.readouterr().out.strip(), "lane.exited")
    assert walked == []


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode-000 directory")
@pytest.mark.parametrize("case", ["branch", "stale-head"])
def test_a_start_steward_refuses_keeps_its_reason_though_the_store_lacks_bits_elsewhere(lab, case):
    # A store directory no git of the start's reads, without the owner's bits, is no reason for a start that
    # steward refused itself, before the lane id or at its gate's head (#313): that reason stands, no chmod.
    stale = git("rev-parse", "main", cwd=lab.seed)
    args, reason = {
        "branch": (("--kind", "author", "--branch", "steward/v1.0"), NOT_A_LANE_BRANCH),
        "stale-head": (("--kind", "gate", "--pr", "7", "--head", stale), "PR #7's head is "),
    }[case]
    unrelated = Path(os.path.realpath(lab.source / ".git"), "objects", "zz")
    unrelated.mkdir(mode=0)
    try:
        refused = lab.start(*args)
    finally:
        unrelated.rmdir()
    assert refused.returncode == 1 and reason in refused.stderr, refused.stderr
    assert "not readable" not in refused.stderr, refused.stderr


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode-000 directory")
def test_a_refused_start_that_leaves_its_tree_names_that_before_the_store_directory(lab, monkeypatch, capsys):
    # A start whose `worktree add` failed on a store directory without bits, and whose removal left
    # something, names what is left for `lane retire` among steward's steps, before the path a lane's names
    # chose, behind its marker (#311, #313).
    heads = Path(os.path.realpath(lab.source / ".git"), "logs", "refs", "heads")
    top = heads.parent.parent
    monkeypatch.setattr(laneremove, "remove", lambda *args: [("the worktree W",)])
    monkeypatch.chdir(lab.root)
    (lab.tmp / "spec.md").write_text("Do the thing.")
    bits = heads.stat().st_mode
    heads.chmod(0)
    try:
        code = cli.main(["lane", "start", "--kind", "author", "--spec", str(lab.tmp / "spec.md")])
    finally:
        heads.chmod(bits)
    err = capsys.readouterr().err
    lane = err.split(": ")[1]
    cause = f"{top} or a directory in it is not readable and searchable by you"
    left = f"; left for `steward lane retire {lane}`: the worktree W"
    assert code == 1 and f" failed: {denied(cause, top, left, heads)[:-1]}. The command: git " in err, err


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode-000 directory")
@pytest.mark.parametrize("shape", ["store", "fallback", "left"])
def test_a_refused_start_quotes_what_git_said_only_after_stewards_whole_step(monkeypatch, tmp_path, shape):
    # A start refused once one of its gits failed: steward's words of that git, the store directory a lane
    # took the owner's bits off with them back, and what the start leaves for `lane retire`, which may hold
    # git's words of its own, all come first; the git's command, which names a branch a lane or origin chose,
    # and what git said, which a lane can make say anything, only behind their markers, with no word of
    # steward's after them (#318, #320). git takes a branch with U+00A0 for its spaces, which reads as a step.
    source, worktree, branch = tmp_path / "app", tmp_path / "W", AS_STEP.replace(" ", chr(0xA0))
    git("init", "--quiet", str(source), cwd=tmp_path)
    fake = tmp_path / "fake-git"
    fake.mkdir()
    (fake / "git").write_text('#!/bin/sh\nprintf "%s\\n" "$SAID" >&2\nexit 1\n')
    (fake / "git").chmod(0o755)

    def failed(said, *command):
        """The refusal of a git of steward's that says `said` on stderr and fails, as git run on a store a
        lane wrote can say anything."""
        with monkeypatch.context() as patched:
            patched.setenv("PATH", f"{fake}{os.pathsep}{os.environ['PATH']}")
            patched.setenv("SAID", said)
            with pytest.raises(gitrun.Failed) as raised:
                gitrun.git(*command, cwd=tmp_path)
        return raised.value

    leaves, quoted = f"the worktree {worktree}", ""
    if shape == "left":  # as `orcatree.OrcaTree.remove` names a tree whose detach failed
        detach = ("git could not detach it from its branch: ", *refusals.parts(failed(AS_STEP, "status")))
        left = [lanetree.left(worktree, None, *detach)]
        leaves += ", no git directory on record: git could not detach it from its branch: git status failed"
        leaves, quoted = leaves + "; clear that, then retire the lane", f". Git said: {AS_STEP}"
    else:
        left = [(leaves,)]
    step = ("; left for `steward lane retire L`: ", *laneaction.joined(left))
    add = (
        "worktree",
        "add",
        "--quiet",
        "--no-checkout",
        "-b",
        refusals.Written(branch),
        str(worktree),
        "abc",
    )
    error = failed(f"y{AS_STEP}", *add)
    tags = Path(os.path.realpath(source / ".git"), "refs", "tags")
    tags.chmod(0 if shape == "store" else 0o755)
    try:
        refused = lanecmd.recordable(*startchecks.denied(source, error, step))
    finally:
        tags.chmod(0o755)
    then = f"; left for `steward lane retire L`: {leaves}"
    if shape == "store":
        cause = f"{tags.parent} or a directory in it is not readable and searchable by you"
        then = f": {denied(cause, tags.parent, then, tags)[:-1]}"
    command = f". The command: git {' '.join(add)}"
    assert refused == f"git worktree add failed{then}{command}. Git said: y{AS_STEP}{quoted}"


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens a mode-000 directory")
@pytest.mark.parametrize("what", ["lock", "directory"])
def test_what_a_live_git_renames_or_removes_as_a_retire_reads_the_store_is_gone_never_unreadable(
    tmp_path, monkeypatch, what
):
    # A live lane's git writes the shared store while a retire or a resume reads it (`unreadable_store`): it
    # commits a ref by writing `<ref>.lock` and renaming it into place, and removes what it is done with. What
    # it moves between the walk's listing and its check is gone, never refused as unreadable (#104): here the
    # lock renamed, or a directory the walk could not open removed, just before the check.
    heads = tmp_path / ".git" / "refs" / "heads"
    heads.mkdir(parents=True)
    at = heads / ("feature.lock" if what == "lock" else "feature")
    if what == "lock":
        at.write_text("0" * 40 + "\n")
    else:
        at.mkdir(mode=0o000)
    access = os.access

    def git(path, mode, **options):  # the concurrent writer, in step with the walk
        if path == at.name and os.path.lexists(at):
            at.rename(heads / "feature") if what == "lock" else at.rmdir()
        return access(path, mode, **options)

    monkeypatch.setattr(os, "access", git)
    assert bitcheck.unreadable_store(tmp_path) is None
    assert not os.path.lexists(at)  # the writer ran
