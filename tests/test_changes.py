"""A lane tree's uncommitted changes as a retire counts them (`changes.changed`): what a lane hides from
`git status` counts as work, what a tracked .gitignore or the owner's excludes file ignores does not, nor
Claude's lock for its scheduled tasks, while the lane's own files beside it do."""

import os
from pathlib import Path

import plainfixtures
import pytest
from helpers import steward
from plainfixtures import worktree_of
from systemfixtures import needs

# The fixtures of the plain lane tests
lab = plainfixtures.lab


# A .gitignore the lane wrote, committed and pushed, so it is the repository's own.
PUSHED = "git add -f .gitignore && git commit -qm x && git push -q"
# A .gitignore the lane pushes, then widens to ignore everything.
WIDENED = f"echo x > .gitignore && {PUSHED} && echo '*' >> .gitignore"
# An edit its index's stat data hides: the index records the edited file, as `git add` does, then names
# HEAD's blob for it, so git trusts the stat data and reads the file as unchanged.
STAT = """python3 -c 'import hashlib, os, subprocess, time
run = lambda *args: subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout.strip()
head = bytes.fromhex(run("rev-parse", "HEAD:README"))
open("README", "a").write("draft\\n")
os.utime("README", (time.time() - 5,) * 2)
run("add", "README")
edited, index = bytes.fromhex(run("hash-object", "README")), run("rev-parse", "--git-path", "index")
data = open(index, "rb").read()[:-20].replace(edited, head)
open(index, "wb").write(data + hashlib.sha1(data).digest())'"""
# A change only its index stages, below the top, behind a cache-tree that names HEAD's directory, by which
# git takes the directory's entries as HEAD's: the index is HEAD's, but for the entry's blob, the staged one.
TREE = """mkdir d && echo x > d/f && git add d && git commit -qm x && git push -q && echo draft >> d/f && \\
git add d/f && git show HEAD:d/f > d/f && python3 -c 'import hashlib, subprocess
run = lambda *args: subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout.strip()
staged = bytes.fromhex(run("rev-parse", ":d/f"))
run("read-tree", "HEAD")
head, index = bytes.fromhex(run("rev-parse", "HEAD:d/f")), run("rev-parse", "--git-path", "index")
data = open(index, "rb").read()[:-20].replace(head, staged)
open(index, "wb").write(data + hashlib.sha1(data).digest())'"""
# The owner's global config names an excludes file a lane writes (the test's lane shares its HOME).
EXCLUDES = "git config --global core.excludesFile"
IGNORED = "ignored files that no tracked .gitignore nor the owner's excludes file ignores"
# What a lane writes that `git status` never shows as a change, and how a retire names it (#121).
UNSHOWN = {
    "a file marked skip-worktree": (
        "git update-index --skip-worktree README && echo draft >> README",
        "uncommitted changes",
    ),
    "a file marked assume-unchanged": (
        "git update-index --assume-unchanged README && echo draft >> README",
        "uncommitted changes",
    ),
    "an edit its index's stat data hides": (STAT, "uncommitted changes"),
    "a change only its index stages": (
        "echo draft >> README && git add README && git show HEAD:README > README",
        "uncommitted changes",
    ),
    "a change its index's cache-tree hides": (TREE, "uncommitted changes"),
    "a .gitignore of its own": (
        "mkdir d && printf '*\\n' > d/.gitignore && echo draft > d/notes",
        f"2 {IGNORED}",
    ),
    "a line in info/exclude": (
        'echo notes >> "$(git rev-parse --git-common-dir)/info/exclude" && echo draft > notes',
        f"1 {IGNORED}",
    ),
    # A name that starts with `:`, which check-ignore would read as pathspec magic, and so as `x`.
    "a name check-ignore reads as magic": (
        f"echo x > .gitignore && {PUSHED} && echo ':x' >> \"$(git rev-parse --git-common-dir)/info/exclude\" "
        "&& echo draft > ':x'",
        f"1 {IGNORED}",
    ),
    "a .git directory at the top": (
        "rm .git && git init --quiet . && git commit --quiet --allow-empty -m draft",
        "a .git directory in place of the tree's git link",
    ),
    "a .git directory below": (
        "mkdir d d/.git && echo draft > d/.git/notes",
        "1 entries named .git below the tree's top",
    ),
    "a file named .git below": (
        "mkdir d && echo draft > d/.git",
        "1 entries named .git below the tree's top",
    ),
    # A pushed .gitignore whose last rule takes every directory back in, which ignores nothing.
    "a .git a negated rule takes back in": (
        f"printf '*\\n!*/\\n' > .gitignore && {PUSHED} && mkdir d d/.git && echo draft > d/.git/notes",
        "1 entries named .git below the tree's top",
    ),
    # A tracked .gitignore the lane widened: a change, whose rules then keep nothing out (staged too).
    "a tracked .gitignore it widened": (
        f"{WIDENED} && echo draft > notes",
        f"uncommitted changes, 1 {IGNORED}",
    ),
    "a tracked .gitignore it widened and staged": (
        f"{WIDENED} && git add .gitignore && echo draft > notes",
        f"uncommitted changes, 1 {IGNORED}",
    ),
    # Pushed attributes by which git takes a file's other text for HEAD's: `ident`, which reads `$Id: … $` as
    # `$Id$`, and an encoding by which a .gitignore's bytes, the rules git reads, are not HEAD's blob.
    "an edit an ident attribute hides": (
        "printf 'README ident\\n' > .gitattributes && printf '$Id$\\n' > README && git add .gitattributes "
        "README && git commit -qm x && git push -q && printf '$Id: draft $\\n' > README",
        "uncommitted changes",
    ),
    "a rule an encoding hides": (
        "printf '.gitignore working-tree-encoding=UTF-16LE\\n' > .gitattributes && "
        "printf 'notes\\n' > .gitignore && git add .gitattributes .gitignore && git commit -qm x && "
        "git push -q && echo draft > notes",
        f"1 {IGNORED}",
    ),
    # Which git reads from the tree's top.
    "an owner's excludes file named relative to the tree": (
        f"{EXCLUDES} .mine && echo '*' > .mine && echo draft > notes",
        f"2 {IGNORED}",
    ),
    "an owner's excludes file in the tree": (
        f'{EXCLUDES} "$PWD/.mine" && echo "*" > .mine && echo draft > notes',
        f"2 {IGNORED}",
    ),
    "an owner's excludes file in the shared git directory": (
        'mine="$(git rev-parse --path-format=absolute --git-common-dir)/info/mine" && '
        f'{EXCLUDES} "$mine" && echo notes > "$mine" && echo draft > notes',
        f"1 {IGNORED}",
    ),
    # Settings in the shared config steward's git never reads (`owngit.own_common`).
    "a mode core.fileMode hides": (
        "git config core.fileMode false && chmod +x README",
        "uncommitted changes",
    ),
    "a file core.excludesFile hides": (
        'mine="$(git rev-parse --path-format=absolute --git-common-dir)/ignore" && echo notes > "$mine" && '
        'git config core.excludesFile "$mine" && echo draft > notes',
        "uncommitted changes",
    ),
}


@pytest.mark.parametrize(
    "hidden, command", [*((each, "retire") for each in UNSHOWN), ("a file marked skip-worktree", "resume")]
)
def test_what_a_lane_hides_from_git_status_counts_as_work(lab, hidden, command):
    # A lane can keep a change out of `git status` with what it writes: flags in its index, an ignore file
    # of its own or in the shared repository, a .git that git never looks into, a setting in the shared
    # config. A retire counts each as work its removal deletes, and a resume as what it would not carry, so
    # neither deletes nor drops it unnamed (#121).
    plant, named = UNSHOWN[hidden]
    lab.set_behaviour(f"{plant}\nsteward lane done --outcome succeeded --body done")
    lane = lab.started("--kind", "author", "--pr", "7")
    lab.wait_kind(lane, "lane.exited")
    worktree = Path(worktree_of(lab, lane))
    if command == "retire":
        kept = steward("lane", "retire", lane, cwd=lab.root)
        said = f"; otherwise, its removal deletes the work there ({named}); "
    else:
        kept = lab.start("--kind", "author", "--pr", "7", "--resume", lane)
        said = f"lane {lane}'s worktree has {named}, which a resume would not carry"
    assert kept.returncode == 1 and said in kept.stderr and worktree.is_dir(), kept.stderr


@pytest.mark.parametrize("named", ["by default, XDG_CONFIG_HOME ending in /", "by core.excludesFile"])
def test_a_retire_counts_no_file_a_tracked_gitignore_or_the_owners_excludes_file_ignores(lab, named):
    # What the repository's .gitignore files ignore, as pushed, the top one's and one below, and what the
    # owner's own excludes file does, where git finds it (named with a doubled slash, as git builds it), a
    # .git in either too (an editable install's clone in a venv) and a name that is not UTF-8, is no work: the
    # retire removes the tree, a tracked top-level file named HEAD too, which no revision git names may take
    # for a path (#144).
    needs("names of any bytes", lab.tmp)
    home, xdg = os.environ["HOME"], os.environ["XDG_CONFIG_HOME"]
    if named == "by core.excludesFile":
        with open(f"{home}/.gitconfig", "a") as config:
            config.write("[core]\n\texcludesFile = ~/owned\n")
        owned, env = Path(home, "owned"), {"HOME": f"{home}/"}
    else:
        owned, env = Path(xdg, "git", "ignore"), {"XDG_CONFIG_HOME": f"{xdg}/"}
        owned.parent.mkdir(parents=True)
    owned.write_text("*.swp\n.venv/\n")
    lab.set_behaviour(
        "printf '/build/\\n*.log\\n' > .gitignore && mkdir sub && printf 'out/\\n' > sub/.gitignore\n"
        "echo x > i.log && echo x > HEAD && git add .gitignore sub HEAD && git add -f i.log && "
        "git commit --quiet -m ignore\n"
        "git push --quiet\n"
        "mkdir -p build sub/out .venv/src/x && echo out > build/out && echo out > sub/out/x\n"
        "echo x > notes.swp && echo x > '[id].log'\n"
        "echo gitdir: x > build/.git && echo gitdir: x > .venv/src/x/.git\n"
        "printf '*\\n' > .venv/.gitignore && echo x > \"$(printf '\\377').swp\"\n"
        "steward lane done --outcome succeeded --body done"
    )
    lane = lab.started("--kind", "author", "--pr", "7")
    lab.wait_kind(lane, "lane.exited")
    worktree = Path(worktree_of(lab, lane))
    assert (worktree / "build" / ".git").is_file() and os.path.isfile(os.fsencode(worktree) + b"/\xff.swp")
    retired = steward("lane", "retire", lane, cwd=lab.root, env=env)
    assert retired.returncode == 0 and not worktree.exists(), retired.stderr


# Claude's lock for its scheduled tasks as Claude Code writes it into its session's tree, and the rules it
# adds to the repository's `info/exclude` when it can (#508)
LOCK = (
    """mkdir -p .claude && echo '{"sessionId":"s","pid":1,"procStart":"1","acquiredAt":1}' """
    "> .claude/scheduled_tasks.lock"
)
# 2.1.346's adds the hash of the machine it runs on (#570)
HASHED = LOCK.replace('"acquiredAt"', f'"machineHash":"{"0" * 64}","acquiredAt"')
RUNTIME = (
    'printf "# claude-code-runtime\\n**/.claude/scheduled_tasks.lock\\n" >> '
    '"$(git rev-parse --git-common-dir)/info/exclude"'
)


@pytest.mark.parametrize(
    "plant, refusal",
    [
        (f"{RUNTIME} && {LOCK}", None),
        (LOCK, None),
        (f"{RUNTIME} && {LOCK} && echo draft > .claude/notes", "uncommitted changes"),
        (
            f"{RUNTIME} && mkdir -p .claude && echo draft > .claude/scheduled_tasks.lock",
            "uncommitted changes",
        ),
        (f"{RUNTIME} && {HASHED}", None),
        (f"{RUNTIME} && " + LOCK.replace("}", ',"notes":"draft"}'), "uncommitted changes"),
        (f"{RUNTIME} && " + HASHED.replace(f'"{"0" * 64}"', '{"notes":"draft"}'), "uncommitted changes"),
        (f"{RUNTIME} && " + LOCK.replace('"s"', f'"{"draft " * 100}"'), "uncommitted changes"),
        (f"{RUNTIME} && mkdir -p .claude && ln -s draft .claude/scheduled_tasks.lock", "uncommitted changes"),
        (
            "mkdir -p .claude/scheduled_tasks.lock && echo draft > .claude/scheduled_tasks.lock/notes",
            "uncommitted changes",
        ),
        (
            f"{LOCK} && git add -f .claude && git commit -qm x && git push -q && echo draft >> "
            ".claude/scheduled_tasks.lock",
            "uncommitted changes",
        ),
    ],
    ids=[
        "ignored",
        "untracked",
        "beside it",
        "lane text",
        "2.1.346",
        "more than the record",
        "nested",
        "over 512 bytes",
        "a link",
        "a directory in its place",
        "tracked",
    ],
)
def test_a_retire_counts_claudes_lock_as_no_work_and_the_lanes_own_files_as_work(lab, plant, refusal):
    # Claude Code writes the lock into a lane's tree while it runs scheduled tasks, ignored by its own rules
    # or not: none of the lane's work, so the retire removes the tree. A file of the lane's own beside it,
    # anything but Claude's record alone at its path, as 2.1.322 or 2.1.346 writes it (the lane's text, a
    # record with more keys, an object nested in it or over 512 bytes, a dangling link, a directory, which
    # may hold the lane's files) and the lock HEAD tracks, the repo's, count.
    lab.set_behaviour(f"{plant}\nsteward lane done --outcome succeeded --body done")
    lane = lab.started("--kind", "author", "--pr", "7")
    lab.wait_kind(lane, "lane.exited")
    worktree = Path(worktree_of(lab, lane))
    assert os.path.lexists(worktree / ".claude" / "scheduled_tasks.lock")
    retired = steward("lane", "retire", lane, cwd=lab.root)
    if refusal is None:
        assert retired.returncode == 0 and not worktree.exists(), retired.stderr
    else:
        said = f"; otherwise, its removal deletes the work there ({refusal}); "
        assert retired.returncode == 1 and said in retired.stderr and worktree.is_dir(), retired.stderr
