"""What a lane's git directory holds beyond a clean tree's (`gitdirs.unclean`): counted as work by a
retire, at any depth, and nothing a clean tree's git leaves there; and its reftable, read as git reads each
ref, a table or list git reads otherwise or refuses counting as work."""

import os
import re
import stat
import subprocess
import zlib
from pathlib import Path

import plainfixtures
import pytest
from gitfixtures import ref_format
from helpers import steward
from lanefixtures import GIT_ENV, git
from plainfixtures import worktree_of

from steward import gitdirs, lanerecord, refusals

# The fixtures of the plain lane tests
lab = plainfixtures.lab


# Two pushed commits that conflict on README, HEAD at the second, the first's at $a, and a staged new file.
DIVERGED = (
    "git checkout --quiet --detach && echo a > README && git commit --quiet -am a && "
    "git push --quiet origin HEAD:refs/heads/a && a=$(git rev-parse HEAD) && git checkout --quiet HEAD~1 && "
    "echo b > README && git commit --quiet -am b && git push --quiet origin HEAD:refs/heads/b && "
    "echo mine > mine && git add mine"
)
# A staged new file put aside in a stash only a per-worktree ref names, which no git command lists in a
# reftable.
STASHED = (
    "echo mine > mine && git add mine && c=$(git stash create) && git reset --quiet --hard && "
    'git update-ref WIP_STASH "$c"'
)
# A file below refs, logs and reftable in the tree's git directory, where git reads no such name.
PLANTED = (
    'd="$(git rev-parse --git-dir)" && mkdir -p "$d/logs" "$d/refs" "$d/reftable" && '
    'for each in logs refs reftable; do echo mine > "$d/$each/WIP"; done'
)
# A draft below refs and logs by names git's walks of loose refs and reflogs skip, each by a rule of its own.
SKIPPED_NAMES = [
    "refs/worktree/notes.lock",
    "refs/worktree/.notes",
    "logs/refs/bisect/.notes",
    "logs/refs/worktree/a..b",
    "logs/refs/worktree/a@{b",
    "logs/refs/worktree/a:b",
    "logs/refs/worktree/end.",
]
SKIPPED = (
    'd="$(git rev-parse --git-dir)" && mkdir -p "$d/refs/worktree" "$d/logs/refs/bisect" '
    '"$d/logs/refs/worktree" && for each in '
    + " ".join(f"'{name}'" for name in SKIPPED_NAMES)
    + """; do echo 'my draft' > "$d/$each"; done"""
)
# A staged new file, and a merge that stopped before its commit, which put it aside in its autostash.
MERGED = (
    "echo mine > mine && git add mine && git merge --quiet --autostash --no-ff --no-commit "
    '"$(git commit-tree -m other -p HEAD HEAD^{tree})"'
)


@pytest.mark.parametrize(
    ("work", "fmt", "held"),
    [
        (
            f'{DIVERGED} && git rebase --quiet --merge --autostash "$a"; git reset --quiet --hard',
            "files",
            ["rebase-merge/autostash"],
        ),
        (
            f'{DIVERGED} && git rebase --quiet --apply --autostash "$a"; git reset --quiet --hard',
            "files",
            ["rebase-apply/autostash"],
        ),
        (MERGED, "files", ["MERGE_AUTOSTASH"]),
        (MERGED, "reftable", ["MERGE_AUTOSTASH"]),
        (STASHED, "reftable", ["WIP_STASH"]),
        (
            r"printf 'From: t <t@e>\nSubject: mine\n\n---\ndiff --git a/mine b/mine\n--- a/mine\n+++ b/mine\n"
            r"@@ -1 +1 @@\n-a\n+b\n' | git am --quiet",
            "files",
            ["rebase-apply/0001"],
        ),
        (
            "git notes add -m ours HEAD && git notes --ref other add -m theirs HEAD && "
            "{ git notes merge other; "
            'echo mine > "$(git rev-parse --git-path NOTES_MERGE_WORKTREE)/$(git rev-parse HEAD)"; }',
            "files",
            ["NOTES_MERGE_WORKTREE/"],
        ),
        ('echo mine > "$(git rev-parse --git-dir)/WIP"', "files", ["WIP"]),
        (PLANTED, "files", ["logs/WIP", "refs/WIP", "reftable/WIP"]),
        (PLANTED, "reftable", ["logs/WIP", "refs/WIP", "reftable/WIP"]),
        (SKIPPED, "files", SKIPPED_NAMES),
    ],
    ids=[
        "a rebase's autostash",
        "an apply-backend rebase's autostash",
        "a merge's autostash",
        "a merge's autostash in a reftable",
        "a ref in a reftable no git command lists",
        "the patch of an am that stopped",
        "the resolution of a notes merge that stopped",
        "an entry no git names",
        "what lies below refs, logs and reftable, which files reads none of",
        "what lies below refs, logs and reftable, which reftable reads none of",
        "a draft by a name below refs and logs git's walks skip",
    ],
)
def test_retire_counts_what_the_git_directory_holds_beyond_a_clean_trees(lab, work, fmt, held):
    # A rebase or merge with --autostash puts the uncommitted changes aside in a stash only its state in the
    # tree's git directory names, a file or, in a reftable, a root ref there; an am that stops keeps its
    # patches there, and a notes merge that stops its resolution: once the rebase stopped and its conflict
    # was reset away, or the merge stopped before its commit, `git status` shows nothing. Whatever the git
    # directory holds beyond a clean tree's counts as work, at any depth, an entry no git names too, one
    # below a directory git reads only in part, or one by a name git's walks of refs skip, as is a ref a
    # reftable holds that no git command lists, and the retire keeps the tree (#334).
    ref_format(lab, fmt)
    lab.set_behaviour(f"{work}\nsteward lane done --outcome succeeded --body done")
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.done")
    gitdir = Path(lanerecord.owned(lab.root, lane)["gitdir"])
    assert git("status", "--porcelain", cwd=worktree_of(lab, lane)) == ""
    kept = steward("lane", "retire", lane, cwd=lab.root)
    # The first reason, whatever follows it: an older git also warns of a reflog's bad name (git 2.43).
    counted = f"there (what its git directory {gitdir} holds beyond a clean tree's"
    names = re.split(r", |\n", kept.stderr.partition("Beyond a clean tree's, its git directory holds: ")[2])
    assert kept.returncode == 1 and counted in kept.stderr, kept.stderr
    assert all(any(name.startswith(each) for name in names) for each in held), kept.stderr
    assert lab.status(lane) == "stopped" and gitdir.is_dir()


def reftable_repo(path, monkeypatch, *options):
    """A reftable repository at `path` holding one commit, made with git's `options`, or the row skipped
    where git cannot make one."""
    for name, value in GIT_ENV.items():
        monkeypatch.setenv(name, value)
    if subprocess.run(["git", "init", "--quiet", "--ref-format=reftable", *options, str(path)]).returncode:
        pytest.skip("this git cannot make such a reftable repository")
    git("commit", "--quiet", "--allow-empty", "-m", "base", cwd=path)
    return path


def reftable_tree(tmp_path, monkeypatch):
    """A reftable repository's linked tree, as a launch record names it, the repository and its table list."""
    repo, tree = reftable_repo(tmp_path / "src" / "repo", monkeypatch), tmp_path / "tree"
    git("worktree", "add", "--quiet", "--detach", str(tree), cwd=repo)
    gitdir = Path(git("rev-parse", "--absolute-git-dir", cwd=tree))
    return repo, {"gitdir": str(gitdir), "worktree": str(tree)}, gitdir / "reftable" / "tables.list"


@pytest.mark.parametrize("fifo", ["list", "table"], ids=["its table list", "a table it lists"])
def test_a_fifo_in_place_of_a_reftable_file_counts_as_work_and_blocks_no_read(tmp_path, monkeypatch, fifo):
    # A lane may put a FIFO in place of its reftable's table list or a table it lists. steward reads neither
    # by blocking on it, which would stop the retire for good, and counts what it cannot read as work (#334).
    repo, launch, listed = reftable_tree(tmp_path, monkeypatch)
    path = listed if fifo == "list" else listed.parent / listed.read_text().split()[0]
    path.unlink()
    os.mkfifo(path)
    with pytest.raises(
        refusals.Refusal, match="a file in its git directory that is no file steward can read"
    ):
        gitdirs.unclean(repo, launch)


@pytest.mark.parametrize(
    "listing",
    [
        lambda names: names + "a\0b\n",
        lambda names: names.replace("\n", "\r\n"),
        lambda names: names.rstrip("\n"),
    ],
    ids=["a NUL", "a carriage return", "no line break at its end"],
)
def test_a_reftable_list_git_reads_otherwise_or_refuses_counts_as_work(tmp_path, monkeypatch, listing):
    # git reads a table list by line breaks alone, takes a name to its first NUL and refuses a list whose last
    # line has no line break; steward reads only the names git writes, a line each, and counts any other list
    # as work, never a crash nor a list read otherwise (#334).
    repo, launch, listed = reftable_tree(tmp_path, monkeypatch)
    listed.write_text(listing(listed.read_text()))
    with pytest.raises(refusals.Refusal, match="a reftable table list steward cannot read"):
        gitdirs.unclean(repo, launch)


def footed(data: bytes) -> bytes:
    """A version 1 table `data` with its footer repeating its header again and its CRC made anew."""
    footer = data[:24] + data[-44:-4]
    return data[:-68] + footer + zlib.crc32(footer).to_bytes(4, "big")


def ref_index(data: bytes) -> int:
    """Where the table `data`'s ref index starts, as its footer names it: 0 when it has none."""
    at = len(data) - 44  # the footer's fields after its copy of the header, either version's
    return int.from_bytes(data[at : at + 8], "big")


def misled(data: bytes) -> bytes:
    """A version 1 table `data` whose ref index's first entry points one byte past the block it names."""
    at = ref_index(data) + 4  # its first record: prefix 0, then the suffix's length, the suffix, the offset
    assert data[at] == 0 and data[at + 1] < 0x80 and data[at + 2 + (data[at + 1] >> 3)] < 0x7F
    at += 2 + (data[at + 1] >> 3)
    return data[:at] + bytes([data[at] + 1]) + data[at + 1 :]


def moved(data: bytes) -> bytes:
    """A version 1 table `data` whose footer names its second ref block, at 256, not its index, as the ref
    index: the first, at 0, no footer can name, as 0 there means no index."""
    footer = data[:24] + (256).to_bytes(8, "big") + data[-36:-4]
    return data[:-68] + footer + zlib.crc32(footer).to_bytes(4, "big")


def restarted(data: bytes) -> bytes:
    """A version 1 table `data` whose first block's last restart points one byte past the record it names."""
    at = int.from_bytes(data[25:28], "big") - 5  # the last restart, before their count
    return data[:at] + (int.from_bytes(data[at : at + 3], "big") + 1).to_bytes(3, "big") + data[at + 3 :]


@pytest.mark.parametrize(
    "shape",
    [
        lambda data: footed(
            data[:5] + (int.from_bytes(data[25:28], "big") - 1).to_bytes(3, "big") + data[8:]
        ),
        lambda data: data[:5] + b"\x00\x20\x00" + data[8:],  # 8192 in its header alone
        restarted,
        lambda data: data.replace(b"\x0b\x09b", b"\x0d\x09b"),
        lambda data: data.replace(b"\x61refs/heads/a", b"\x61refs/heads/\x00"),
        lambda data: data.replace(b"\x0b\x09b", b"\x0b\x09a"),
        lambda data: data[:-1] + bytes([data[-1] ^ 1]),
        lambda data: data.replace(b"\x0b\x09z", b"\x0b\x0az"),  # a peeled tag's two ids: past the block
        lambda data: data[:24],
        lambda data: data[-68:],
        misled,
        moved,
    ],
    ids=[
        "a block longer than the block size",
        "a footer not repeating its header",
        "a restart at no record",
        "a prefix longer than the last name",
        "a NUL in a name",
        "a name twice",
        "a footer failing its CRC",
        "a record past its block",
        "a header alone",
        "a footer alone",
        "a ref index entry at no block the walk read",
        "a ref index at a ref block",
    ],
)
def test_a_reftable_table_git_reads_otherwise_or_refuses_counts_as_work(tmp_path, monkeypatch, shape):
    # steward reads a tree's tables as git's walk does (`_table`), and only the shape a lookup by name
    # reads alike: a table git refuses, or could read otherwise than the walk, counts as work, so no ref git
    # reads in it is missed (#334). Each is a table git wrote, of HEAD, refs/heads/a, b and z, made into one
    # such shape; a ref index, which a lookup follows and a walk does not, is git's own, at a small block
    # size, and read only where it leads a lookup to the blocks the walk read.
    repo = reftable_repo(tmp_path / "repo", monkeypatch)
    indexed = shape in (misled, moved)
    if indexed:
        git("config", "reftable.blockSize", "256", cwd=repo)
    head = git("rev-parse", "HEAD", cwd=repo)
    made = "".join(
        f"create refs/heads/{name} {head}\n" for name in ("a", "b", "z", *(range(60) if indexed else ()))
    )
    subprocess.run(["git", "update-ref", "--stdin"], input=made, text=True, cwd=repo, check=True)
    git("pack-refs", cwd=repo)
    table = repo / ".git" / "reftable" / (repo / ".git" / "reftable" / "tables.list").read_text().split()[0]
    assert bool(ref_index(table.read_bytes())) == indexed
    assert gitdirs._table(table)[0]["refs/heads/b"] == head  # as git wrote it
    forged = shape(table.read_bytes())
    assert forged != table.read_bytes()
    table.write_bytes(forged)
    with pytest.raises(refusals.Refusal, match="a reftable table steward cannot read"):
        gitdirs._table(table)


@pytest.mark.parametrize("hashing", ["sha1", "sha256"])
def test_the_reftable_reader_reads_each_ref_as_git_does(tmp_path, monkeypatch, hashing):
    # steward reads a tree's reftable itself, as no git command lists every ref one holds (#334). Of tables
    # git wrote, blocks padded to a small block size, a ref index of two levels, which git writes past 3 ref
    # blocks and again past 3 index blocks, a symref, a peeled tag and deletions a later table holds, it reads
    # what git reads, each ref by its name and object id, and each reflog by its name and the object ids its
    # records hold, an old one too, a table of logs alone's too.
    repo = reftable_repo(tmp_path / "repo", monkeypatch, f"--object-format={hashing}")
    git("config", "reftable.blockSize", "256", cwd=repo)
    git("config", "reftable.autoCompact", "false", cwd=repo)
    git("tag", "--annotate", "-m", "tag", "annotated", cwd=repo)
    git("symbolic-ref", "refs/heads/link", git("symbolic-ref", "HEAD", cwd=repo), cwd=repo)
    head = git("rev-parse", "HEAD", cwd=repo)
    for made in (
        "".join(f"create refs/heads/branch-{n:04} {head}\n" for n in range(1000)),
        "".join(f"delete refs/heads/branch-{n:04}\n" for n in range(0, 1000, 3))
        + f"create refs/tags/z {head}\n",
    ):
        subprocess.run(["git", "update-ref", "--stdin"], input=made, text=True, cwd=repo, check=True)
    old = git("commit-tree", "-m", "old", "HEAD^{tree}", cwd=repo)
    git("reflog", "write", "refs/heads/gone", old, head, "logged", cwd=repo)
    tables = repo / ".git" / "reftable"
    *indexed, logged = (tables / "tables.list").read_text().split()
    read: dict[str, str | None] = {}
    logs: dict[tuple[str, bytes], tuple[str, str] | None] = {}
    for table in [*indexed, logged]:
        assert table == logged or ref_index((tables / table).read_bytes())
        table_refs, table_logs = gitdirs._table(tables / table)
        read.update(table_refs)
        logs.update(table_logs)
    assert {name for (name, _), ids in logs.items() if ids} == set(git("reflog", "list", cwd=repo).split())
    logged_ids = {oid for ids in logs.values() if ids for oid in ids} - {"0" * len(head)}
    assert logged_ids == set(git("rev-list", "--no-walk", "--reflog", cwd=repo).split())
    listed = git(
        "for-each-ref", "--include-root-refs", "--format=%(refname) %(symref) %(objectname)", cwd=repo
    )
    rows = [line.split(" ") for line in listed.splitlines()]
    assert {name: oid for name, oid in read.items() if oid is not None} == {
        name: "" if symref else oid for name, symref, oid in rows
    }


@pytest.mark.parametrize("fmt", ["files", "reftable"])
def test_retire_removes_a_clean_tree_whatever_git_left_in_its_git_directory(lab, fmt):
    # A commit, a fetch, a rebase onto a moved base, a push and a stash applied leave COMMIT_EDITMSG,
    # FETCH_HEAD, ORIG_HEAD and AUTO_MERGE in the tree's git directory, files or refs in its reftable, a
    # worktree's own config its config.worktree, a rebase that stopped on a conflict and was continued
    # REBASE_HEAD, a cherry-pick resolved, in a reftable, CHERRY_PICK_HEAD's deletion, a merge resolved with
    # rerere MERGE_RR, sparse-checkout, once disabled too, info/sparse-checkout, a split index
    # (core.splitIndex) its shared part, a branch's description edited EDIT_DESCRIPTION, `replace --edit`
    # REPLACE_EDITOBJ, a detached gc --auto that warns gc.log, and one still running its stderr in
    # gc.log.lock (#343; written here, as git holds it only while that gc runs), the core.fsmonitor daemon,
    # which outlives the lane's agent, its socket, and, in a reftable, 600 own refs made and deleted a table
    # with a ref index: none holds work, so the retire removes the clean tree, every commit pushed (#334).
    ref_format(lab, fmt)
    lab.set_behaviour(
        "GIT_EDITOR=true git branch --edit-description && echo x > x && git add x && "
        "git -c core.splitIndex=true commit --quiet -m x && git fetch --quiet origin && "
        "git rebase --quiet origin/feature && git push --quiet origin HEAD:refs/heads/clean && "
        "git config extensions.worktreeConfig true && git config --worktree user.name lane && "
        "b=$(git rev-parse HEAD) && echo one > README && git commit --quiet -am one && "
        "one=$(git rev-parse HEAD) && git push --quiet origin HEAD:refs/heads/one && "
        'git reset --quiet --hard "$b" && echo two > README && git commit --quiet -am two && '
        '{ git rebase --quiet "$one" >/dev/null 2>&1; echo both > README && git add README && '
        "GIT_EDITOR=true git rebase --continue >/dev/null; } && "
        "git push --quiet origin HEAD:refs/heads/two && "
        'git reset --quiet --hard "$b" && echo three > README && git commit --quiet -am three && '
        '{ git -c rerere.enabled=true merge --quiet --no-edit "$one" >/dev/null 2>&1; echo all > README && '
        "git add README && git -c rerere.enabled=true commit --quiet --no-edit; } && "
        "git push --quiet origin HEAD:refs/heads/three && "
        '{ git cherry-pick "$one" >/dev/null 2>&1; echo picked > README && git add README && '
        "GIT_EDITOR=true git cherry-pick --continue >/dev/null; } && "
        "git push --quiet origin HEAD:refs/heads/four && "
        "git sparse-checkout set --no-cone /README && git sparse-checkout disable && "
        'echo y > x && c=$(git stash create) && git checkout --quiet -- x && git stash apply --quiet "$c" && '
        'git checkout --quiet -- x && GIT_EDITOR="echo edited >>" git replace --edit HEAD && '
        'git replace -d "$(git replace -l)" >/dev/null && '
        # Three unreachable loose objects in objects/17, which a detached gc --auto keeps and warns of.
        "for n in 263 410 523; do echo $n | git hash-object -w --stdin >/dev/null; done && "
        'git -c gc.auto=10 gc --auto --quiet && log="$(git rev-parse --git-path gc.log)" && '
        'pid="$(git rev-parse --git-common-dir)/gc.pid" && for n in $(seq 100); do '
        '[ -f "$log" ] && ! [ -e "$pid" ] && break; sleep 0.1; done && echo warning: > "$log.lock" && '
        "seq 600 | sed 's|.*|create refs/worktree/scratch-& HEAD|' | git update-ref --stdin && "
        "seq 600 | sed 's|.*|delete refs/worktree/scratch-&|' | git update-ref --stdin && "
        '(cd "$(git rev-parse --git-dir)" && '
        "python3 -c 'import socket; socket.socket(socket.AF_UNIX).bind(\"fsmonitor--daemon.ipc\")')\n"
        "steward lane done --outcome succeeded --body done"
    )
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.done")
    tree = worktree_of(lab, lane)
    assert git("status", "--porcelain", cwd=tree) == ""
    assert git("rev-parse", "--verify", "AUTO_MERGE", cwd=tree)
    assert git("rev-parse", "--verify", "REBASE_HEAD", cwd=tree)
    gitdir = Path(lanerecord.owned(lab.root, lane)["gitdir"])
    assert (gitdir / "MERGE_RR").is_file() and (gitdir / "info" / "sparse-checkout").is_file()
    assert any(gitdir.glob("sharedindex.*")) and (gitdir / "EDIT_DESCRIPTION").is_file()
    assert (gitdir / "REPLACE_EDITOBJ").is_file() and "git prune" in (gitdir / "gc.log").read_text()
    assert (gitdir / "gc.log.lock").is_file()
    assert stat.S_ISSOCK((gitdir / "fsmonitor--daemon.ipc").stat().st_mode)
    if fmt == "reftable":  # 600 own refs made and deleted leave a table with a ref index
        tables = gitdir / "reftable"
        assert any(
            ref_index((tables / name).read_bytes()) for name in (tables / "tables.list").read_text().split()
        )
    retired = steward("lane", "retire", lane, cwd=lab.root)
    assert retired.returncode == 0 and lab.status(lane) == "retired", retired.stderr
