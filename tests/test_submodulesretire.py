"""A worktree with submodules (`submodules.checked_out`): a retire or resume refuses it until the
owner removes it, its refusal saying what no step clears, and touches nothing outside the tree."""

import json
import os
import subprocess
from pathlib import Path

import plainfixtures
import pytest
from gitfixtures import FOUND, TOKEN, removed_as_told
from helpers import steward
from lanefixtures import git
from plainfixtures import AWS, GOOGLE, worktree_of
from systemfixtures import needs

from steward import lanerecord, log, scrub

# The fixtures of the plain lane tests
lab = plainfixtures.lab


MODULES = '"$(git rev-parse --git-dir)/modules"'


# A hand-written index, its gitlink xy/lib in place of the gitlinks it names, as git never writes them
FORGED = """python3 -c 'import hashlib, sys
index, names = open(sys.argv[1], "rb").read()[:-20], [name.encode() for name in sys.argv[2:]]
at = index.index(b"xy/lib\\0")  # its entry: 62 bytes, the name (its length in the flags), 1 to 8 NULs
flags = int.from_bytes(index[at - 2 : at]) & 0xF000
entries = b"".join(
    index[at - 62 : at - 2] + (flags | len(name)).to_bytes(2) + name + bytes(8 - (62 + len(name)) % 8)
    for name in names
)
count = int.from_bytes(index[8:12]) + len(names) - 1
index = index[:8] + count.to_bytes(4) + index[12 : at - 62] + entries + index[at + 10 :]
open(sys.argv[1], "wb").write(index + hashlib.sha1(index).digest())' "$(git rev-parse --git-path index)" """
# An index extension git does not know, as a lane may write one, its name with Latin-1's é
UNKNOWN = """python3 -c 'import hashlib, sys
index = open(sys.argv[1], "rb").read()[:-20] + b"\\xe9abc" + bytes(4)
open(sys.argv[1], "wb").write(index + hashlib.sha1(index).digest())' "$(git rev-parse --git-path index)" """
DETACHED = "git checkout --quiet --detach; git commit --quiet --allow-empty -m mine; echo mine > notes"


@pytest.mark.parametrize("project", ["my pro'j $x"], indirect=True)  # a root a pasted command must quote
@pytest.mark.parametrize(
    ("stop", "path", "checkout", "work", "named"),
    [
        # checked, but its commits cannot be: its URL names no GitHub repo
        (
            "retire",
            "lib",
            True,
            "echo edit > lib/lib.txt",
            "work in a submodule (uncommitted changes; commits steward could not check",
        ),
        # what the step deletes besides, named first: a commit only its HEAD holds, and a new file
        (
            "retire",
            "lib",
            True,
            DETACHED,
            "the work there (uncommitted changes, work in a submodule (commits steward could not check, as "
            "its URL in HEAD's .gitmodules names no GitHub repo), 1 commits not pushed, at HEAD ",
        ),
        (
            "retire",
            "lib",
            True,
            "echo edit > lib/lib.txt; git -C lib stash -q; git submodule --quiet deinit --force lib",
            "/modules (lib)",
        ),
        ("retire", "lib", False, "echo edit > lib/notes.txt", "empty directories (lib)"),
        (
            "retire",
            "lib",
            True,
            # a link where git keeps them, out of the tree: no git runs while there (#183), deleted alone
            f'git submodule --quiet deinit --force lib; rm -rf {MODULES}; ln -s "$OUT" {MODULES}',
            f"/worktrees holds a link{FOUND}; clear that, then retire the lane. The link: ",
        ),
        (
            "retire",
            "lib",
            True,
            # what `rm -rf` alone cannot remove; as root, read and named as it is
            f"git -C lib stash -q; git submodule --quiet deinit --force lib; chmod 000 {MODULES}",
            "/modules",
        ),
        # unreadable, never counted as absent; as root, read as holding files
        ("retire", "a/lib", False, "echo edit > a/lib/notes.txt; chmod 000 a", "(a/lib)"),
        ("retire", "lib", False, f"for i in $(seq 12); do mkdir -p {MODULES}/m$i; done", "m7 and 2 more)"),
        ("retire", "lib", False, "rmdir lib; mkfifo lib", "empty directories (lib)"),
        ("retire", "lib", False, "rmdir lib", "empty directories (lib)"),
        # each out of the tree to an empty directory, which never clears it, nor does the one in the tree that
        # dropping the `//` or `..` would reach
        ("retire", "lib", False, 'rm -r lib; mkdir "$OUT/e"; ln -s "$OUT/e" lib', "empty directories (lib)"),
        ("retire", "a/lib", False, 'rm -r a; mkdir -p "$OUT/e/lib"; ln -s "$OUT/e" a', "directories (a/lib)"),
        (
            "retire",
            "xy/lib",
            False,
            FORGED + '"/$OUT/e"; mkdir -p "$OUT/e" "./$OUT/e"',
            "empty directories (//",
        ),
        ("retire", "xy/lib", False, FORGED + "../e; mkdir ../e e", "empty directories (../e)"),
        # Latin-1's é, not valid UTF-8: named readably, never lost to a decoding or crashing the event log
        ("retire", "l\udce9b", True, "true", "lane. The submodule: l\\xe9b"),
        ("retire", "l\udce9b", False, 'echo edit > "$SUB/notes.txt"', "empty directories (l\\xe9b)"),
        ("retire", TOKEN, True, "true", "withheld"),
        # withheld, its git directory still named, with the step that keeps what it holds
        ("retire", TOKEN, True, 'git submodule --quiet deinit --force "$SUB"', "/modules (withheld)"),
        ("retire", "\udce9" + TOKEN, True, "true", "withheld"),  # its escape's last digit right before them
        # nothing in modules: only the held name carries them
        ("retire", "\udce9" + TOKEN, False, 'echo edit > "$SUB/notes.txt"', "withheld"),
        # a key header once a terminal joins its lines
        (
            "retire",
            "xy/lib",
            False,
            FORGED + "\"$(printf '%s\\n%s' -----BEGIN 'PRIVATE KEY-----')\"",
            "withheld",
        ),
        (
            "retire",
            "lib",
            True,
            UNKNOWN,
            "index uses �abc extension",
        ),
        # what git can still read, named, and what it cannot, said so
        ("retire", "lib", True, f"{DETACHED}; {UNKNOWN}", ", 1 commits not pushed, at HEAD "),
        (
            "resume",
            "lib",
            True,
            "echo edit > lib/lib.txt; git -C lib stash -q; git submodule --quiet deinit --force lib",
            "/modules (lib)",
        ),
        ("resume", TOKEN, True, "true", "withheld"),
        (
            "resume",
            "lib",
            True,
            DETACHED,
            "worktree has uncommitted changes, work in a submodule (commits steward could not check",
        ),
    ],
    ids=[
        "checked out",
        "checked out, a commit only its HEAD holds and a new file",
        "deinit'd with a stash",
        "files but never checked out",
        "git directories a link out of the tree",
        "unreadable git directories",
        "under an unreadable directory",
        "more than ten",
        "a pipe for a gitlink",
        "nothing at a gitlink path",
        "a gitlink through a symlink out of the tree",
        "a gitlink under a symlink out of the tree",
        "a gitlink absolute, under //, in a hand-written index",
        "a gitlink through .. in a hand-written index",
        "checked out, its path not UTF-8",
        "files but never checked out, its path not UTF-8",
        "checked out, its path shaped like keys",
        "deinit'd, its name shaped like keys",
        "checked out, its path not UTF-8 and shaped like keys",
        "files but never checked out, its path not UTF-8 and shaped like keys",
        "a gitlink a key header across lines in a hand-written index",
        "unreadable index, its error not UTF-8",
        "unreadable index, a commit only its HEAD holds",
        "resume, deinit'd with a stash",
        "resume, its path shaped like keys",
        "resume, a commit only its HEAD holds and a new file",
    ],
)
def test_retire_and_resume_refuse_a_worktree_with_submodules_until_the_owner_removes_it(
    lab, stop, path, checkout, work, named
):
    # Steward never checks inside a submodule, whose git would read what a lane wrote in its git directory,
    # and retire would delete what it holds with the tree; so the owner inspects the submodules and takes the
    # refusal's steps, and the lane's own retire or resume then removes the tree, through its backend. What
    # no step clears, the refusal says so. Nothing outside the tree is touched.
    if "\udce9" in path:
        needs("names of any bytes", lab.tmp)
    lib, outside = lab.tmp / "lib", lab.tmp / "outside"
    git("init", "--quiet", str(lib), cwd=lab.tmp)
    (lib / "lib.txt").write_text("lib\n")
    git("add", ".", cwd=lib)
    git("commit", "--quiet", "-m", "lib", cwd=lib)
    git("-c", "protocol.file.allow=always", "submodule", "add", "--quiet", str(lib), path, cwd=lab.seed)
    git("commit", "--quiet", "-m", "lib", cwd=lab.seed)
    git("push", "--quiet", "origin", "feature", "feature:refs/pull/7/head", cwd=lab.seed)  # a resume's PR
    if checkout:
        lab.set_behaviour("git -c protocol.file.allow=always submodule update --quiet --init")
    lane = lab.started("--kind", "author", "--pr", "7")
    lab.wait_kind(lane, "lane.exited")
    worktree = worktree_of(lab, lane)
    (outside / "lib").mkdir(parents=True)
    (outside / "lib" / "f").write_text("not the lane's\n")
    env = {**os.environ, "SUB": path, "OUT": str(outside)}
    try:
        subprocess.run(["sh", "-ec", work], cwd=worktree, check=True, env=env)
        resume = ("--kind", "author", "--pr", "7", "--resume", lane)
        kept = lab.start(*resume) if stop == "resume" else steward("lane", "retire", lane, cwd=lab.root)
        if work.endswith("chmod 000 a") and os.geteuid() != 0:  # its step first (#310), then the rest
            assert kept.stderr.endswith(f"lane again. The directory: {worktree}/a\n"), kept.stderr
            subprocess.run(["chmod", "u+rwx", "a"], cwd=worktree, check=True)
            kept = steward("lane", "retire", lane, cwd=lab.root)
        assert kept.returncode == 1 and named in kept.stderr, kept.stderr
        assert "lane.stopped" in lab.kinds(lane) and os.path.isdir(worktree)
        shown = kept.stderr + json.dumps(lab.events(lane))
        assert GOOGLE not in shown and AWS not in shown, shown
        stopped = [event["data"]["reason"] for event in lab.events(lane) if event["kind"] == "lane.stopped"]
        assert not any(scrub.found(log.shown(text)) for text in [kept.stderr, *stopped]), kept.stderr
        # what the retire would remove with the git directory, the refusal names, or the work a submodule
        # steward checks holds there
        modules = Path(lanerecord.record(lab.root, lane)["gitdir"]) / "modules"
        named_all = all(str(modules) in text for text in [kept.stderr, *stopped])
        assert not os.path.lexists(modules) or named_all or "work in a submodule (" in kept.stderr
        if "which a resume would not carry" in kept.stderr:  # the owner retires the lane instead
            kept = steward("lane", "retire", lane, cwd=lab.root)
            assert kept.returncode == 1 and "work in a submodule (" in kept.stderr, kept.stderr
        # The owner kept what they need, then takes the step, and only that, as its words say
        if kept.stderr.endswith(
            f". The link: {modules}\n"
        ):  # no git runs while it is there (#183): deleted alone
            modules.unlink()
        else:
            assert removed_as_told(kept.stderr)
        if "retire or resume" in kept.stderr and stop == "resume":
            lab.set_behaviour("exec sleep 60")
            lab.started(*resume)
        retired = steward("lane", "retire", lane, cwd=lab.root)
        assert retired.returncode == 0 and (outside / "lib" / "f").exists(), retired.stderr
    finally:  # a mode-000 directory left behind fails every later run's cleanup of the same basetemp
        subprocess.run(["chmod", "-R", "u+rwx", lab.tmp])
