"""What of a lane's work `keep` saves, and what it leaves out and names, as it may not leave the machine or is
not what git itself would store."""

import contextlib
import os
import subprocess
from pathlib import Path

import keepfixtures
import pytest
from keepfixtures import TOKEN, author, everything, look, ref, said, saved
from lanefixtures import git

from steward import keep, lanerecord

NAME = "sk-loading-indicator-component.tsx"  # which reads as an OpenAI key
lab = keepfixtures.lab


def test_no_secret_large_or_ignored_file_leaves_the_machine_and_each_but_the_ignored_is_named_once(lab):
    lane, tree = author(lab, "echo '*.log' > .gitignore; git add .gitignore; git commit --quiet -m ignore")
    (tree / ".env").write_text(f"KEY={TOKEN}\n")
    (tree / "README").write_text(f"app\n{TOKEN}\n")
    git("add", "README", cwd=tree)  # staged too, so the lane's index holds it
    (tree / "huge").write_bytes(b"\0" * (keep.MOST + 1))
    (tree / "debug.log").write_text(TOKEN)
    os.mkfifo(tree / "fifo")
    git("init", "--quiet", "nested", cwd=tree)
    (tree / "nested" / "file").write_text("x")
    (tree / "fine").write_text("fine\n")
    for turn in range(3):
        look(lab, 10 * turn)
        (tree / "fine").write_text(f"fine {turn}\n")

    (text,) = said(lab)
    assert text.startswith("not saved with the rest: ")
    for each in ("huge (over 5 MB)", ".env (with a secret-shaped string, GitHub token)", "nested/ (a git "):
        assert each in text
    assert "README (with a secret" in text and "debug.log" not in text and TOKEN not in text
    held = saved(lab, lane)
    assert "fine" in held and not {".env", "huge", "debug.log", "nested/file"} & set(held)
    assert TOKEN.encode() not in everything(lab)


LFS = "git config filter.lfs.clean 'sed s/.*/pointer/'; echo '*.big filter=lfs' > .gitattributes; "
SPEC = "version https://git-lfs.github.com/spec/v1"
CONFLICT = (
    "git switch -qc o; {}; git add -A; git commit -qm o; git switch -q -; {}; git add -A; git commit -qm m"
)


@pytest.mark.parametrize(
    ("commits", "does", "named", "has", "lacks"),
    [
        # The filter and its key are the owner's: what it encrypts never leaves as plain text
        (
            "git config filter.crypt.clean 'tr a-z n-za-m'; echo '*.sec filter=crypt' > .gitattributes; "
            "echo old > db.sec; git add .; git commit -qm c",
            "echo plaintext > db.sec; echo plaintext > new.sec",
            ["db.sec (stored through a git filter)", "new.sec (stored"],
            ["db.sec"],
            "plaintext",
        ),
        (
            LFS + "git add .; git commit -qm c",
            "echo content > a.big; git add .",
            ["a.big (stored"],
            [],
            "pointer",
        ),
        (
            f"echo '{SPEC}' > a.big; git add .; git commit -qm c",
            "true",
            ["a.big (its content, "],
            ["a.big"],
            "-",
        ),
        ("true", "echo '*.csv' > ../x; git config core.excludesFile ../x; echo iban > a.csv", [], [], "iban"),
        ("true", "git config status.showUntrackedFiles no; echo a >> README; echo iban > a", [], [], "iban"),
        (
            "echo a > s; echo a > u; git add .; git commit -qm c",
            "git update-index --skip-worktree s; git update-index --assume-unchanged u; echo hidden>s;cp s u",
            ["s (marked assume-unchanged or skip-worktree)", "u (marked"],
            ["s", "u"],
            "hidden",
        ),
        (
            "mkdir d; echo x > d/a; git add .; git commit -qm c",
            "chmod 0 d",
            ["d/a (steward cannot"],
            ["d/a"],
            "-",
        ),
        (
            CONFLICT.format("echo f > x", "mkdir x; echo d > x/a"),
            "git merge -q o || true",
            [],
            ["x/a", "x~o"],
            "-",
        ),
        (
            f"seq 50 > a; git add .; git commit -qm a; {CONFLICT.format('git mv a b', 'git mv a c')}",
            "git rebase -q o || true",
            [],
            ["b", "c"],
            "-",
        ),
        ("true", f"echo x > {NAME}", ["withheld (with a secret-shaped string, OpenAI API key)"], [], NAME),
        (
            f"mkdir ui; echo x > ui/{NAME}; git add .; git commit -qm c; git push -q origin HEAD",
            "echo new > ui/b",
            [],
            [f"ui/{NAME}", "ui/b"],
            "-",
        ),
    ],
    ids=[
        *("encrypted", "lfs-staged", "lfs-committed", "excludes-file", "untracked-not-shown", "marked"),
        *("unreadable", "file-directory-conflict", "rename-conflict", "secret-name", "secret-name-on-github"),
    ],
)
def test_what_git_would_store_otherwise_is_left_out_and_named_and_never_stops_the_rest(
    lab, commits, does, named, has, lacks
):
    lane, tree = author(lab, commits)
    subprocess.run(["sh", "-ec", does], cwd=tree, check=True, capture_output=True)
    (tree / "README").write_text("edited\n")
    for turn in range(2):
        look(lab, 10 * turn)
    with contextlib.suppress(FileNotFoundError):
        (tree / "d").chmod(0o755)
    assert len(said(lab)) == bool(named) and all(each in said(lab)[0] for each in named)
    held = saved(lab, lane)
    assert set(has) <= set(held) and keep.UNSAVED == {}
    assert git("cat-file", "blob", f"refs/keep/{lane}:README", cwd=lab.origin) == "edited"
    assert lacks == "-" or lacks.encode() not in everything(lab)


def test_one_look_saves_no_more_than_its_bound_and_names_the_rest(lab, monkeypatch):
    monkeypatch.setattr(keep, "LOOK", 3500)
    lane, tree = author(lab)
    (tree / "README").write_text("tracked\n" * 200)
    for name in ("one", "two"):
        (tree / name).write_text(name * 500)
    look(lab)
    (text,) = said(lab)
    assert text == "not saved with the rest: one (past the 20 MB steward reads at one look)"
    held = git("diff-tree", "--name-only", f"refs/keep/{lane}^", f"refs/keep/{lane}", cwd=lab.origin)
    assert held.splitlines() == ["README", "two"]


def test_a_base_that_moved_on_github_never_counts_as_the_lanes_own_work(lab):
    def develops(name, size):
        (lab.seed / name).write_bytes(b"\0" * size)
        git("add", ".", cwd=lab.seed)
        git("commit", "--quiet", "-m", name, cwd=lab.seed)
        git("push", "--quiet", "origin", "HEAD:refs/heads/develop", cwd=lab.seed)

    develops("huge", keep.MOST + 1)
    lane = lab.worked("--kind", "author", "--base", "develop", did="true")
    develops("later", 1)  # a tip the lane's clone has not fetched
    (Path(lanerecord.record(lab.root, lane)["worktree"]) / "new").write_text("x\n")
    look(lab)
    assert ref(lab, lane) and keep.UNSAVED == {}


@pytest.mark.parametrize("where", ["file", "message", "name", "large"])
def test_a_secret_or_large_file_in_a_commit_keeps_all_of_the_lanes_work_here_and_unpushed_says_why(
    lab, where
):
    does = {
        "file": f"echo {TOKEN} > s; git add s; git commit --quiet -m s; git rm --quiet s; git commit -qm t",
        "message": f"git commit --quiet --allow-empty -m {TOKEN}; git commit --quiet --allow-empty -m t",
        "name": f"touch {TOKEN}; git add .; git commit -qm s; git rm --quiet {TOKEN}; git commit -qm t",
        "large": f"head -c {keep.MOST + 1} /dev/zero > s; git add s; git commit -qm s; git rm -q s;"
        " git commit -qm t",
    }[where]
    lane, tree = author(lab, does)
    (tree / "new").write_text("x\n")
    for turn in range(5):
        look(lab, 10 * turn)
    assert ref(lab, lane) == ""
    (text,) = said(lab)
    assert text.startswith("2 commits not pushed, the oldest for ") or text.startswith("uncommitted work")
    why = "over 5 MB" if where == "large" else "secret-shaped string, GitHub token"
    assert f"{why}, so none of it can be" in text and TOKEN not in text


def test_a_submodule_that_moved_or_holds_work_is_named(lab):
    sub = lab.tmp / "sub.git"
    git("clone", "--quiet", "--bare", str(lab.seed), str(sub), cwd=lab.tmp)
    _, tree = author(
        lab, f"git -c protocol.file.allow=always submodule --quiet add file://{sub} deps && git commit -qm s"
    )
    look(lab)
    assert said(lab) == []
    (tree / "deps" / "README").write_text("changed\n")
    look(lab, 10)
    look(lab, 20)
    git("checkout", "--quiet", "--force", "--detach", "origin/main", cwd=tree / "deps")
    look(lab, 30)
    named = ("deps (work inside a submodule)", "deps (a git repository of its own)")
    assert said(lab) == [f"not saved with the rest: {each}" for each in named]
