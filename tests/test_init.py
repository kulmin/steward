import concurrent.futures
import contextlib
import errno
import functools
import json
import os
import random
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import tomllib
from pathlib import Path

import pytest
from helpers import (
    CHECKOUT,
    ME,
    NO_ORCA,
    ORCA_FAKES,
    fed_after,
    folds,
    initialised,
    soon,
    steward,
    write_script,
)
from lanefixtures import DEEP, GIT_ENV, git

from steward import (
    cache,
    config,
    doctor,
    doctorcoordinator,
    doctorsetup,
    events,
    gitrun,
    ignorefile,
    init,
    lease,
    log,
    move,
    plainspawn,
    process,
    project,
    refusals,
    repositories,
    safefiles,
    samefile,
    syncblock,
    syncplan,
    syncshare,
)
from steward.memory import claude_memory, link_memory
from steward.project import registered


def snapshot(*roots):
    """Every file and directory under `roots` with its content and mtime, to prove a run changed nothing."""
    state = {}
    for root in roots:
        for path in [root, *root.rglob("*")] if root.exists() else []:
            state[path] = (path.stat().st_mtime_ns, path.read_bytes() if path.is_file() else None)
    return state


def origin(tmp_path, monkeypatch, name):
    """GitHub's `o/<name>`, which the test HOME's git config sends to a local bare repo here, never GitHub,
    with one commit on main, by the test identity: that commit's SHA."""
    for key, value in GIT_ENV.items():
        monkeypatch.setenv(key, value)
    bare, seed = tmp_path / f"{name}.git", tmp_path / f"{name}-seed"
    git("init", "--quiet", "--bare", "--initial-branch=main", str(bare), cwd=tmp_path)
    git("config", "--global", f"url.{bare}.insteadOf", f"https://github.com/o/{name}.git", cwd=tmp_path)
    git("init", "--quiet", "--initial-branch=main", str(seed), cwd=tmp_path)
    git("commit", "--quiet", "--allow-empty", "-m", name, cwd=seed)
    git("push", "--quiet", str(bare), "HEAD:main", cwd=seed)
    return git("rev-parse", "HEAD", cwd=seed)


def test_init_creates_the_layout_and_a_second_run_changes_nothing(tmp_path, isolated_env):
    root = tmp_path / "project"
    root.mkdir()
    assert steward("init", str(root)).returncode == 0
    assert sorted(str(path.relative_to(root)) for path in root.rglob("*") if ".git" not in path.parts) == [
        ".claude",
        ".claude/settings.local.json",
        ".codex",
        ".codex/config.toml",
        ".gitignore",
        "drop",
        "local",
        "local/host-id",
        "memory",
        "project.toml",
        "rules",
        "state",
        "state/blobs",
        "state/log",
    ]
    assert (root / "drop").stat().st_mode & 0o777 == 0o700  # for the owner alone
    # Claude's memory path for the root, and only the root's, leads to its synced memory/.
    projects = isolated_env / ".claude" / "projects"
    (slug,) = os.listdir(projects)
    (projects / slug / "memory" / "note.md").write_text("written through Claude's path")
    assert (root / "memory" / "note.md").read_text() == "written through Claude's path"
    assert registered(os.environ) == [root]
    # The local repository Orca hosts the coordinator in: one commit, no remote, only the config tracked.
    assert git("rev-list", "--count", "HEAD", cwd=root) == "1"
    assert git("remote", cwd=root) == ""
    assert git("ls-files", cwd=root).split() == [".gitignore", "project.toml"]
    rest = ["src/app", "state/log", "memory/MEMORY.md", "local/dumps/prod.sql", "archive/x.md"]
    assert git("check-ignore", *rest, cwd=root).split() == rest  # an allow-list: all but the config

    (root / "drop" / "notes.txt").write_text("from the laptop")  # kept as it is by the second init
    before = snapshot(root, isolated_env / ".config", projects)
    assert steward("init", cwd=root).returncode == 0
    assert snapshot(root, isolated_env / ".config", projects) == before
    moved = root.rename(tmp_path / "moved")  # the repository moves with its root
    assert git("rev-parse", "--show-toplevel", cwd=moved) == str(moved)


@pytest.mark.parametrize(
    ("root", "environ", "memory"),
    [
        ("/no-where/a_b.c/Steward", {"HOME": "/h"}, "/h/.claude/projects/-no-where-a-b-c-Steward/memory"),
        ("/no-where/x", {"HOME": "/h", "CLAUDE_CONFIG_DIR": "/c"}, "/c/projects/-no-where-x/memory"),
        # In the NFC form of the config directory, where Claude 2.1.346 keeps it (#572)
        (
            "/no-where/x",
            {"HOME": "/h", "CLAUDE_CONFIG_DIR": "/c-e\u0301"},
            "/c-\xe9/projects/-no-where-x/memory",
        ),
        # Past 200 units: cut, and Claude's own hash of the path appended, as its JS gave them under node.
        (
            "/no-where/" + "a_b/" * 59 + "a_b",
            {"HOME": "/h"},
            "/h/.claude/projects/-no-where" + "-a-b" * 47 + "-a--86aowa/memory",
        ),
        (
            "/no-where/\U0001f600/" + "\xfc" * 210,
            {"HOME": "/h"},
            "/h/.claude/projects/-no-where" + "-" * 191 + "-e2tbon/memory",  # one - per UTF-16 unit
        ),
    ],
    ids=["home", "config-dir", "config-dir-nfc", "long", "long-astral"],
)
def test_claudes_memory_path_for_a_root_is_where_claude_code_keeps_it(root, environ, memory):
    # The rule is Claude Code 2.1.316's own (its `b0` slug); a lane's session is keyed by its clone instead.
    assert claude_memory(Path(root), environ) == Path(memory)


@pytest.mark.parametrize("again", [False, True], ids=["once", "made again before the link"])
def test_init_moves_claudes_own_memory_directory_whole_into_an_empty_memory_and_links_it(
    tmp_path, monkeypatch, again
):
    # One rename, which sync cannot interleave with; the empty one a running Claude makes again is removed.
    root = tmp_path / "project"
    shared, link = root / "memory", claude_memory(root, os.environ)
    (link / "topic").mkdir(parents=True)
    notes = {"MEMORY.md": "- [Fact](fact.md)\n", "fact.md": "a fact", "topic/note.md": "a note"}
    for name, text in notes.items():
        (link / name).write_text(text)
    moved, rename = link.stat().st_ino, os.rename
    if again:
        monkeypatch.setattr(init.os, "rename", lambda *paths: (rename(*paths), link.mkdir()))
    root.mkdir()
    link_memory(root, os.environ)
    assert link.is_symlink() and samefile.same(link, shared)
    found = {
        path.relative_to(shared).as_posix(): path.is_dir() or path.read_text() for path in shared.rglob("*")
    }
    assert found == {**notes, "topic": True} and shared.stat().st_ino == moved


def test_init_moves_claudes_own_memory_directory_aside_intact_when_memory_holds_notes_and_links_it(tmp_path):
    # Nothing merges into a memory/ that sync writes: this machine's notes wait there, to be merged by hand.
    root = tmp_path / "project"
    shared, link = root / "memory", claude_memory(root, os.environ)
    shared.mkdir(parents=True)
    link.mkdir(parents=True)
    synced = {"MEMORY.md": "- [Fact](fact.md)\n", "fact.md": "the laptop's fact"}
    mine = {"MEMORY.md": "- [Fact](fact.md)\n- [Mine](mine.md)\n", "fact.md": "this fact", "mine.md": "mine"}
    for folder, notes in [(shared, synced), (link, mine)]:
        for name, text in notes.items():
            (folder / name).write_text(text)
    days = {time.strftime("%Y-%m-%d", time.gmtime())}
    done = steward("init", str(root))
    days.add(time.strftime("%Y-%m-%d", time.gmtime()))
    assert done.returncode == 0, done.stderr
    (aside,) = shared.glob("unmerged-*")
    assert aside.name in {f"unmerged-{events.host_id(root, os.environ, create=False)}-{day}" for day in days}
    assert {
        path.relative_to(shared).as_posix(): path.read_text() for path in shared.rglob("*.md")
    } == synced | {f"{aside.name}/{name}": text for name, text in mine.items()}
    assert link.is_symlink() and samefile.same(link, shared)
    assert (
        f"WARN: {shared} holds notes, so {link} moved to {aside}: merge its notes, then delete it"
    ) in done.stdout.splitlines()


def test_a_second_machine_only_links_the_notes_that_arrived_by_sync(tmp_path):
    # Its Claude made an empty memory directory at its first session start, which holds no notes to move.
    root = tmp_path / "project"
    claude_memory(root, os.environ).mkdir(parents=True)
    (root / "memory").mkdir(parents=True)
    (root / "memory" / "MEMORY.md").write_text("- [Synced](synced.md)\n")
    (root / "memory" / "synced.md").write_text("from the laptop")
    before = snapshot(root / "memory")
    assert steward("init", str(root)).returncode == 0
    assert snapshot(root / "memory") == before
    assert (claude_memory(root, os.environ) / "synced.md").read_text() == "from the laptop"


@pytest.mark.parametrize("refusal", ["there", "working"])
def test_init_at_a_moved_roots_path_moves_claudes_directory_whole_never_into_one_there_or_under_a_process(
    tmp_path, refusal
):
    # Claude's project directory of the path the root moved from, its sessions and its link to the old
    # memory/, moves by one rename or not at all: never into one at the new path, which would merge them, nor
    # while another process works in the root, as a Claude session started at the old path writes there still
    root, old = tmp_path / "project", tmp_path / "was"  # two names on a disk that folds case too
    assert steward("init", str(root)).returncode == 0
    (root / "local" / move.MOVED).write_text(str(old))
    gone, new = (claude_memory(at, os.environ).parent for at in (old, root))
    gone.mkdir(parents=True)
    (gone / "memory").symlink_to(old / "memory")
    (gone / "session.jsonl").write_text("a session\n")
    blocker = None
    if refusal == "there":  # as init left it at the new path
        said = f"Claude's project directory {new} is there already"
    else:
        shutil.rmtree(new)
        blocker = subprocess.Popen(["sleep", "60"], cwd=root / "drop")
        said = f"process {blocker.pid} (sleep 60) works in {root}"
    try:
        refused = steward("init", str(root))
        assert refused.returncode == 1 and said in refused.stderr
        assert (gone / "session.jsonl").is_file()
    finally:
        if blocker:
            blocker.terminate()
            blocker.wait()
    if refusal == "there":
        shutil.rmtree(new)
    moved = steward("init", str(root))
    assert moved.returncode == 0, moved.stderr
    assert f"moved: {gone} to {new}\n" in moved.stdout
    assert not os.path.lexists(gone) and (new / "session.jsonl").is_file()
    assert samefile.same(new / "memory", root / "memory")


def moved_root(tmp_path, old="was", new="project"):
    """A root at `new`, as init left it, whose `moved-from` names `old`, and Claude's directory of `old`, with
    a session and a dangling link to the old memory/, where the keys differ (returned with that of `new`)."""
    root, previous = tmp_path / new, tmp_path / old
    assert steward("init", str(root)).returncode == 0
    (root / "local" / move.MOVED).write_text(str(previous))
    gone, key = (claude_memory(at, os.environ).parent for at in (previous, root))
    if gone != key:
        shutil.rmtree(key)
    gone.mkdir(parents=True, exist_ok=True)
    (gone / "memory").unlink(missing_ok=True)
    (gone / "memory").symlink_to(previous / "memory")
    (gone / "session.jsonl").write_text("a session\n")
    return root, previous, gone, key


@pytest.mark.parametrize("launcher", ["session", "shell"])
def test_init_at_a_moved_root_refuses_a_session_that_runs_it_but_never_the_shell_that_ran_it(
    tmp_path, launcher
):
    # A Claude session keeps its cwd through the `mv` and runs init through its Bash tool: it is the process
    # the check exists for. The shell init runs in is no session, so it alone is exempt.
    root, _, gone, key = moved_root(tmp_path)
    tool = CHECKOUT / "bin" / "steward"
    if launcher == "session":
        wrapper = "import subprocess, sys; sys.exit(subprocess.run(sys.argv[1:]).returncode)"
        argv = [sys.executable, "-c", wrapper, tool, "init"]
    else:
        argv = ["sh", "-c", f"'{tool}' init; exit $?"]  # no exec of the last command
    done = subprocess.run(argv, cwd=root, capture_output=True, text=True)
    if launcher == "session":
        # named by what it runs: a framework Python on macOS runs on as another binary than `sys.executable`
        assert done.returncode == 1 and f" -c {wrapper}" in done.stderr
        assert (gone / "session.jsonl").is_file() and not key.exists()
    else:
        assert done.returncode == 0, done.stderr
        assert (key / "session.jsonl").is_file() and not gone.exists()


def test_init_off_linux_names_each_process_in_a_moved_root_but_its_own_and_what_ran_it(
    tmp_path, monkeypatch, fake_bin
):
    # #627: on a Mac, a Claude session's Bash tool runs init through a shell, all three in the root, beside a
    # process of another's there. lsof and ps tell it all, faked here, on no real Mac: init names the session
    # and the other, never itself or the shell, and says what it looked at above itself.
    root, _, gone, _ = moved_root(tmp_path)
    shell, session, other = 99991, 99992, 99993
    at = samefile.real(root)
    rows = "".join(f"p{pid}\nfcwd\nn{at}\n" for pid in (os.getpid(), shell, session, other))
    write_script(fake_bin / "lsof", f"cat <<'ROWS'\n{rows}ROWS")
    table = {
        f"-o ppid= -p {shell}": session,
        f"-ww -o command= -p {shell}": "-zsh",
        f"-ww -o command= -p {session}": "claude --resume",
        f"-ww -o command= -p {other}": "sleep 60",
    }
    cases = "".join(f'"{args}") echo "{said}" ;;\n' for args, said in table.items())
    write_script(fake_bin / "ps", f'case "$*" in\n{cases}*) exec {shutil.which("ps")} "$@" ;;\nesac')
    monkeypatch.setattr(os, "getppid", lambda: shell)
    monkeypatch.setattr(sys, "platform", "darwin")
    with pytest.raises(project.ProjectError) as refused:
        init.init(root, dict(os.environ))
    said = str(refused.value)
    named = f"process {session} (claude --resume) and process {other} (sleep 60) work in "
    assert said.startswith(named), said
    assert f"its parent first: {shell} (-zsh), {session} (claude --resume))" in said, said
    assert (gone / "session.jsonl").is_file()


def test_init_refuses_with_a_step_when_it_cannot_list_the_processes_in_a_moved_root(tmp_path, monkeypatch):
    root, _, gone, _ = moved_root(tmp_path)

    def unlisted(top):
        raise process.Unlisted("lsof cannot run")

    monkeypatch.setattr(process, "inside", unlisted)
    with pytest.raises(project.ProjectError, match="make that list work"):
        init.init(root, dict(os.environ))
    assert (gone / "session.jsonl").is_file()


@pytest.mark.parametrize("lsof", ["lists", "exits non-zero", "empty", "absent"])
def test_the_process_check_reads_lsof_off_linux_and_never_takes_a_failed_list_for_none(
    tmp_path, monkeypatch, fake_bin, lsof
):
    # macOS has no /proc. A check that cannot run must not pass as "nothing runs there".
    root = tmp_path / "root"
    (root / "drop").mkdir(parents=True)
    other = subprocess.Popen(["sleep", "60"], cwd=root / "drop")
    rows = f"p{os.getpid()}\nfcwd\nn/\np{other.pid}\nfcwd\nn{root / 'drop'}\n"
    if lsof == "lists":  # lsof lists itself too, as run from the root as init's caller is
        monkeypatch.chdir(root)
        itself = "printf 'p%s\\nfcwd\\nn%s\\n' $$ \"$PWD\""
        write_script(fake_bin / "lsof", f"printf '{rows}'\n{itself}")
    elif lsof == "exits non-zero":  # its rows say this process is listed, so only the status tells
        write_script(fake_bin / "lsof", f"printf '{rows}'\necho no such thing >&2\nexit 1")
    elif lsof == "empty":
        write_script(fake_bin / "lsof", "exit 0")
    else:
        monkeypatch.setenv("PATH", str(fake_bin))
    monkeypatch.setattr(process.sys, "platform", "darwin")
    try:
        if lsof == "lists":
            assert process.inside(str(root))[0] == [(other.pid, "sleep 60")]
        else:
            with pytest.raises(process.Unlisted):
                process.inside(str(root))
    finally:
        other.terminate()
        other.wait()


def test_init_where_the_old_and_new_paths_share_claudes_key_renames_nothing_and_links_the_memory(tmp_path):
    # `my_project` and `my-project` have one slug: there is nothing to rename, nothing to refuse and no
    # leftover, and the link init made at the old path still has to lead to the root's memory/.
    root, _, gone, key = moved_root(tmp_path, "my_project", "my-project")
    assert gone == key
    done = steward("init", str(root))
    assert done.returncode == 0, done.stderr
    assert "moved:" not in done.stdout and (key / "session.jsonl").is_file()
    assert samefile.same(key / "memory", root / "memory")
    assert doctorsetup.moved(config.load(root), {**os.environ, **NO_ORCA}, False)[0][0] == "OK"


def test_a_move_that_never_came_is_none_and_init_there_only_resumes_syncthing(tmp_path, shared):
    # `handoff --here`, then no `mv`: the record names the root itself, so nothing moved; init resumes what
    # the handoff paused, and leaves the root's registration and its own git directories alone.
    root = tmp_path / "project"
    assert steward("init", str(root)).returncode == 0
    (root / "local" / move.MOVED).write_text(str(root))
    (root / "local" / move.PAUSED).write_text("projects")
    shared.folders[0]["paused"] = True
    done = steward("init", str(root))
    assert done.returncode == 0, done.stderr
    assert "unregistered" not in done.stdout and registered(os.environ) == [root]
    assert "resumed: Syncthing folders projects" in done.stdout
    assert shared.folders[0]["paused"] is False and not (root / "local" / move.PAUSED).exists()


def test_init_keeps_a_folder_paused_that_would_send_what_the_block_excludes(isolated_env, shared):
    # Moved into a folder inside ~/Projects, which never reads ~/Projects/.stignore: resuming it would send
    # the root's local/ and its clones to that folder's peers, whatever `_synced` wrote.
    other = isolated_env / "Projects" / "Other"
    root = other / "Moved"
    assert steward("init", "--new", str(root)).returncode == 0
    (root / "local" / move.PAUSED).write_text("projects\nother")
    shared.folders[0]["paused"] = True
    inner = {"id": "other", "path": str(other), "type": "sendreceive", "paused": True}
    shared.folders.append(inner)
    done = steward("init", str(root))
    assert done.returncode == 0, done.stderr
    assert "resumed: Syncthing folders projects" in done.stdout
    assert f"todo: Syncthing folder other stays paused: it holds {root}" in done.stdout
    assert shared.folders[0]["paused"] is False and inner["paused"] is True
    assert (root / "local" / move.PAUSED).read_text() == "other"
    # The step init printed: a line in that folder's own .stignore excluding the root
    (other / ".stignore").write_text("/Moved/\n")  # with a slash at its end, all below it
    done = steward("init", str(root))
    assert done.returncode == 0 and "resumed: Syncthing folders other" in done.stdout
    assert inner["paused"] is False and not (root / "local" / move.PAUSED).exists()


def test_init_with_syncthing_down_keeps_the_pause_and_says_so(isolated_env, shared):
    root = isolated_env / "Projects" / "project"
    assert steward("init", "--new", str(root)).returncode == 0
    (root / "local" / move.PAUSED).write_text("projects")
    shared.folders[0]["paused"] = True
    shared.configure(isolated_env, "127.0.0.1:1")  # no Syncthing answers there
    done = steward("init", str(root))
    assert done.returncode == 0, done.stderr
    assert "todo: Syncthing folders stay paused for the move; start Syncthing" in done.stdout
    assert (root / "local" / move.PAUSED).read_text() == "projects"


def test_init_names_the_step_when_a_folder_it_resumed_does_not_finish_its_scan(isolated_env, shared):
    root = isolated_env / "Projects" / "project"
    assert steward("init", "--new", str(root)).returncode == 0
    (root / "local" / move.PAUSED).write_text("projects")
    shared.folders[0]["paused"] = True
    shared.scan_fails = True
    done = steward("init", str(root))
    assert done.returncode == 0, done.stderr
    assert "todo: Syncthing did not finish scanning folder projects" in done.stdout
    assert "run `steward resume`" in done.stdout
    assert shared.folders[0]["paused"] is False and not (root / "local" / move.PAUSED).exists()


@pytest.mark.parametrize(
    "was, new, said",
    [
        ("Projects/foo", "Elsewhere/Foo", "is not under"),  # out of ~/Projects
        (
            "Projects/foo",
            "Projects/held/Foo",
            "does not reach",
        ),  # inside another project, where the scan stops
        ("Elsewhere/foo", "Projects/held/Foo", "does not reach"),  # and into one from outside
    ],
)
def test_init_refuses_a_move_that_cannot_finish_before_it_changes_anything(isolated_env, was, new, said):
    # Refused once the Claude directories moved, the old path would be left in the block, with no step
    (isolated_env / "Projects" / "held").mkdir(parents=True)
    (isolated_env / "Projects" / "held" / "project.toml").touch()
    old, root = isolated_env / was, isolated_env / new
    assert steward("init", "--new", str(old)).returncode == 0
    (old / "local" / move.MOVED).write_text(str(old))
    root.parent.mkdir(parents=True, exist_ok=True)
    gone = claude_memory(old, os.environ).parent
    os.rename(old, root)
    done = steward("init", str(root))
    assert done.returncode == 1 and said in done.stderr
    assert gone.is_dir() and old in registered(os.environ) and root not in registered(os.environ)


def test_a_root_whose_old_name_still_opens_it_moved(tmp_path):
    # As a filesystem that folds case opens a root by its old name: a link does the same on any other.
    root, old = tmp_path / "Project", tmp_path / "project"
    assert steward("init", str(root)).returncode == 0
    (root / "local" / move.MOVED).write_text(str(old))
    if not folds(tmp_path):
        old.symlink_to(root)
    assert move.moved_from(root) == old


@pytest.mark.folding
def test_a_case_only_rename_on_a_filesystem_that_folds_case_is_a_move(tmp_path, folding):
    # Linux's rename between two names of one directory there is a no-op, so the record names the other case
    # (APFS's does rename): the directory answers to both names, and one directory holds both Claude keys.
    root, old = tmp_path / "project", tmp_path / "Project"
    assert steward("init", str(root)).returncode == 0
    (root / "local" / move.MOVED).write_text(str(old))
    (claude_memory(old, os.environ).parent / "session.jsonl").write_text("a session\n")
    done = steward("init", str(root))
    assert done.returncode == 0, done.stderr
    assert "moved:" not in done.stdout and registered(os.environ) == [root]
    assert (claude_memory(root, os.environ).parent / "session.jsonl").is_file()
    assert doctorsetup.moved(config.load(root), {**os.environ, **NO_ORCA}, False) == [
        ("OK", f"{root} moved from {old}; nothing here leads there")
    ]


def test_init_warns_that_an_override_of_claudes_memory_directory_leaves_it_unshared(tmp_path, isolated_env):
    root, settings = tmp_path / "project", isolated_env / ".claude" / "settings.json"
    settings.parent.mkdir()
    settings.write_text(json.dumps({"autoMemoryDirectory": "~/elsewhere"}))
    done = steward("init", str(root))
    assert done.returncode == 0
    link = claude_memory(root, os.environ)
    assert (
        f"WARN: autoMemoryDirectory in {settings} moves Claude's memory away from {link}, so it is not shared"
        f" through {root / 'memory'}; unset it to share it"
    ) in done.stdout.splitlines()


@pytest.mark.parametrize("held", ["a link elsewhere", "notes on another filesystem"])
def test_init_refuses_a_link_elsewhere_or_another_filesystem_moves_nothing_and_names_both_paths(
    tmp_path, monkeypatch, held
):
    # Across filesystems a copy would lose a note Claude writes during it, so the owner moves the notes.
    root, elsewhere = tmp_path / "project", tmp_path / "elsewhere"
    shared, link = root / "memory", claude_memory(root, os.environ)
    shared.mkdir(parents=True)
    (shared / "fact.md").write_text("the root's fact")
    elsewhere.mkdir()
    (elsewhere / "other.md").write_text("not moved")
    link.parent.mkdir(parents=True)
    if held == "a link elsewhere":
        link.symlink_to(elsewhere)
    else:
        shutil.copytree(elsewhere, link)

        def cross_device(source, target):
            raise OSError(errno.EXDEV, os.strerror(errno.EXDEV), source, None, target)

        monkeypatch.setattr(init.os, "rename", cross_device)
    before = snapshot(shared, elsewhere, link.parent)
    with pytest.raises(project.ProjectError) as refused:
        link_memory(root, os.environ)
    assert str(link) in str(refused.value) and str(shared) in str(refused.value)
    assert snapshot(shared, elsewhere, link.parent) == before


def test_an_init_killed_part_way_leaves_a_root_a_rerun_completes(tmp_path, fake_bin):
    # A git that kills steward as soon as the root's first commit is made, as an interrupt would.
    real = shutil.which("git")
    write_script(
        fake_bin / "git",
        f'"{real}" "$@"\nstatus=$?\ncase " $* " in *" commit "*) kill -9 $PPID;; esac\nexit $status',
    )
    root = tmp_path / "project"
    assert steward("init", str(root)).returncode == -9
    assert not (root / ".git").exists()
    (fake_bin / "git").unlink()
    assert steward("init", str(root)).returncode == 0
    assert git("log", "--format=%s", cwd=root) == "steward init"
    assert sorted(path.name for path in root.iterdir()) == [
        ".claude",
        ".codex",
        ".git",
        ".gitignore",
        "drop",
        "local",
        "memory",
        "project.toml",
        "rules",
        "state",
    ]


def test_a_link_a_lane_planted_at_inits_staging_name_refuses_the_init_in_one_line(tmp_path):
    # Through a link to no file there, main's git made the root's repository at the link's target and
    # renamed the link to .git (#208).
    root, outside = tmp_path / "project", tmp_path / "outside"
    root.mkdir()
    (root / ".git.partial").symlink_to(outside)
    result = steward("init", str(root), timeout=30)
    assert result.returncode == 1 and len(result.stderr.splitlines()) == 1, result.stderr
    assert "remove it, then init again" in result.stderr
    assert not os.path.lexists(root / ".git") and not outside.exists()


@pytest.mark.parametrize(
    "planted", [".gitignore", ".gitattributes", "rules/.gitignore", "rules/shared/.git/HEAD"]
)
def test_a_fifo_a_lane_planted_where_inits_git_add_reads_refuses_the_init_in_one_line(tmp_path, planted):
    # git add reads the ignore and attributes files of each directory it adds, and a repository's inside one:
    # on main it waited on a FIFO there until its bound passed (#208).
    root = tmp_path / "project"
    (root / planted).parent.mkdir(parents=True)
    os.mkfifo(root / planted)
    began = time.monotonic()
    with fed_after(root / planted, 10):
        result = steward("init", str(root), timeout=120)
    assert time.monotonic() - began < 10
    assert result.returncode == 1 and len(result.stderr.splitlines()) == 1, result.stderr
    assert "then init again" in result.stderr  # after the remedy it names
    assert not os.path.lexists(root / ".git")


def test_a_clone_of_shared_rules_in_rules_refuses_the_init_with_a_remedy_that_inits_it(tmp_path):
    # git add reads a repository under rules/, so a FIFO a lane planted in one hung it (#208): init refuses
    # one, where main added it, and the remedy it names, the clone moved out and linked to, inits.
    root, moved = tmp_path / "project", tmp_path / "shared"
    shared = root / "rules" / "shared"
    shared.mkdir(parents=True)
    (shared / "review.md").write_text("Review it.\n")
    git("init", "--quiet", cwd=shared)
    git("add", "review.md", cwd=shared)
    git("-c", "user.name=t", "-c", "user.email=t@localhost", "commit", "--quiet", "-m", "rules", cwd=shared)
    refused = steward("init", str(root), timeout=30)
    assert refused.returncode == 1 and len(refused.stderr.splitlines()) == 1, refused.stderr
    assert f"move it out of the root and make {shared} a link to it" in refused.stderr
    shared.rename(moved)
    shared.symlink_to(moved)
    assert steward("init", str(root), timeout=30).returncode == 0
    assert git("ls-files", "--stage", "rules", cwd=root).startswith("120000 ")  # the link, as a link


def test_the_machines_git_config_changes_nothing_init_and_doctor_do_at_the_root(
    tmp_path, isolated_env, monkeypatch
):
    # The machine's git files at their default paths, each with a setting that would change the outcome: hooks
    # that refuse every commit (a message linter), an output encoding, a remote, an attribute that fails the
    # add of project.toml and an ignore pattern that drops the rules. And a `GIT_*` variable, as git sets one
    # in a hook: a GIT_DIR naming another repository.
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    for hook in ("pre-commit", "commit-msg"):
        write_script(hooks / hook, "exit 1")
    machine = isolated_env / ".config" / "git"
    machine.mkdir(parents=True)
    (machine / "config").write_text(
        f"[core]\n\thooksPath = {hooks}\n[i18n]\n\tlogOutputEncoding = UTF-16\n"
        '[remote "machine"]\n\turl = git@github.com:o/r\n[init]\n\tdefaultBranch = trunk\n'
    )
    (machine / "attributes").write_text("project.toml working-tree-encoding=UTF-16\n")
    (machine / "ignore").write_text("*.md\n")
    git("init", "--quiet", str(tmp_path / "code"), cwd=tmp_path)
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "code" / ".git"))
    root = tmp_path / "project"
    (root / "rules").mkdir(parents=True)
    (root / "rules" / "review.md").write_text("x\n")
    assert steward("init", str(root)).returncode == 0
    report = doctor.diagnose(str(root), dict(os.environ), root)
    (check,) = [check for check in report["checks"] if check["name"] == "root.repo"]
    assert check["status"] == "OK"
    assert steward("init", str(root)).returncode == 0
    assert "rules/review.md" in git("--git-dir", str(root / ".git"), "ls-files", cwd=root).split()
    # A new root starts on main; one an older init made on git's default master stays there, and is steward's
    head = ("--git-dir", str(root / ".git"), "symbolic-ref", "HEAD")
    assert git(*head, cwd=root) == "refs/heads/main"
    git("--git-dir", str(root / ".git"), "branch", "-m", "master", cwd=root)
    assert steward("init", str(root)).returncode == 0
    assert git(*head, cwd=root) == "refs/heads/master"
    report = doctor.diagnose(str(root), dict(os.environ), root)
    assert [check["status"] for check in report["checks"] if check["name"] == "root.repo"] == ["OK"]


def test_no_config_turns_on_detached_maintenance_in_stewards_git_or_a_lanes(tmp_path, monkeypatch):
    # git's detached `maintenance run --auto` after a commit or fetch may still be writing into a .git that
    # steward renames (init) or removes (lane retire, a refused start), whatever the repository or the
    # environment ask for: in steward's own git, and in the git a lane's agent runs.
    repo = tmp_path / "repo"
    git("init", "--quiet", str(repo), cwd=tmp_path)
    git("config", "maintenance.auto", "true", cwd=repo)
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", "'maintenance.auto'='true'")
    for name, value in {"COUNT": "1", "KEY_0": "maintenance.auto", "VALUE_0": "true"}.items():
        monkeypatch.setenv(f"GIT_CONFIG_{name}", value)  # as Orca's terminals export GIT_CONFIG_COUNT
    assert gitrun.git("config", "maintenance.auto", cwd=repo) == "false"
    assert repositories.root_git(repo, "config", "maintenance.auto") == "false"
    agent = plainspawn.agent_env(tmp_path, "lane_1", os.environ)
    assert subprocess.check_output(["git", "config", "maintenance.auto"], cwd=repo, env=agent) == b"false\n"


@pytest.mark.parametrize("where", ["below a checkout", "a clone", "a new repository"])
def test_init_refuses_inside_a_git_working_tree(tmp_path, monkeypatch, where):
    repo = tmp_path / "repo"
    git("init", "--quiet", str(repo), cwd=tmp_path)
    if where == "a clone":
        for name, value in GIT_ENV.items():
            monkeypatch.setenv(name, value)
        git("commit", "--quiet", "--allow-empty", "-m", "code", cwd=repo)
        git("remote", "add", "origin", "git@github.com:o/app", cwd=repo)
    target = repo / "sub" if where == "below a checkout" else repo
    result = steward("init", str(target))
    assert result.returncode == 1
    assert "git working tree" in result.stderr
    assert sorted(path.name for path in repo.iterdir()) == [".git"]
    assert registered(os.environ) == []


def test_init_guards_a_coordinator_at_the_root_from_asking_the_owner_and_keeps_the_owners_settings(tmp_path):
    # A coordinator session at the root reads its agent's settings there: Claude's deny of AskUserQuestion,
    # taken beside the rules Claude Code wrote, and Codex's question tools off, beside the owner's own Codex
    # settings. A root made before the guard (#448) has none: doctor says so, naming init, which adds it.
    root = tmp_path / "project"
    (root / ".claude").mkdir(parents=True)
    (root / ".claude" / "settings.local.json").write_text('{"permissions": {"allow": ["Bash(ls:*)"]}}')
    first = steward("init", str(root))
    assert first.returncode == 0, first.stderr
    settings = json.loads((root / ".claude" / "settings.local.json").read_text())
    assert settings == {"permissions": {"allow": ["Bash(ls:*)"], "deny": ["AskUserQuestion"]}}
    codex = tomllib.loads((root / ".codex" / "config.toml").read_text())
    assert codex == {
        "tools": {"experimental_request_user_input": {"enabled": False}},
        "approval_policy": "never",
        "sandbox_mode": "danger-full-access",
        "features": {"daemon_auto_start": False},
    }
    assert "has full access to this machine, with no sandbox" in first.stdout  # in plain words, once (#593)
    assert guard(root) == ("OK", "no coordinator session at the root can ask the owner interactively")

    (root / ".codex" / "config.toml").write_text('model = "o3"\n')
    (root / ".claude" / "settings.local.json").write_text(
        json.dumps({"permissions": {"allow": ["Bash(ls:*)"]}})
    )
    status, detail = guard(root)
    assert "config.toml does not set tools." in detail and "sandbox_mode" in detail, detail
    assert status == "WARN" and f"run `steward init {root}` from a normal shell" in detail
    again = steward("init", str(root))
    assert again.returncode == 0, again.stderr
    assert "full access" not in steward("init", str(root)).stdout
    assert json.loads((root / ".claude" / "settings.local.json").read_text()) == settings
    assert tomllib.loads((root / ".codex" / "config.toml").read_text()) == {"model": "o3", **codex}
    assert guard(root)[0] == "OK"


ASKS = "[tools]\nexperimental_request_user_input = { enabled = false }\n"
OWNERS = "what the owner set in FILE stays, and only the owner changes it, if a Codex is to coordinate here"


@pytest.mark.parametrize(
    ("held", "kept", "by_hand"),
    [
        (ASKS.rstrip("\n"), {}, ""),
        (
            f"# mine\n{ASKS}[features] # mine\nhooks = true\n[features.deep]\nx = 1\n",
            {"hooks": True, "deep": {"x": 1}},
            "",
        ),
        (
            'sandbox_mode = "read-only"\n[features]\ndaemon_auto_start = true\n',
            {"sandbox_mode": "read-only", "daemon_auto_start": True},
            f'{OWNERS}: sandbox_mode = "danger-full-access" in place of its sandbox_mode, '
            "features.daemon_auto_start = false in place of its features.daemon_auto_start",
        ),
        (
            'default_permissions = ":workspace"\n',
            {"sandbox_mode": None},
            f'{OWNERS}: sandbox_mode = "danger-full-access" in place of its default_permissions',
        ),
        (
            f'approval_policy = "on-request"\nfeatures = {{ hooks = true }}\n{ASKS}',
            None,
            f'{OWNERS}: approval_policy = "never" in place of its approval_policy; set by hand in FILE: '
            'sandbox_mode = "danger-full-access", features.daemon_auto_start = false',
        ),
        (
            'sandbox_mode = "read-only"\nmodel =\n',
            None,
            "FILE cannot be read as codex's settings (Invalid value (at line 2, column 8)): mend it, then "
            "run `steward init ROOT` from a normal shell",
        ),
    ],
    ids=[
        "the guard alone",
        "a features table",
        "the owner's values",
        "the owner's permission profile",
        "features inline",
        "no TOML",
    ],
)
def test_the_settings_a_codex_coordinator_needs_join_what_its_file_holds(tmp_path, held, kept, by_hand):
    # #593: a bare key after the guard's `[tools]` would be one of that table, with no error, and a second
    # `[features]` is none of TOML's. What the owner set stays, a permission profile as the sandbox it sets
    # too, and so does a file that cannot take them; each key left to set is named with its value, but none of
    # a file steward cannot read, where the owner may have set it.
    file = tmp_path / ".codex" / "config.toml"
    file.parent.mkdir()
    file.write_text(held)
    guarded, said = init.guard_root(tmp_path)["codex"]
    assert guarded is not bool(by_hand), said
    left = (by_hand or "ok: FILE holds what a codex coordinator needs").replace("FILE", str(file))
    left = left.replace("ROOT", str(tmp_path))
    assert init.guard_root(tmp_path, write=False)["codex"] == (guarded, left)
    if kept is None:
        assert said == left and file.read_text() == held
        return
    found = tomllib.loads(file.read_text())
    assert found["tools"] == {"experimental_request_user_input": {"enabled": False}}, said
    settings = {"approval_policy": "never", "sandbox_mode": "danger-full-access", "daemon_auto_start": False}
    top = {key: found.get(key) for key in ("approval_policy", "sandbox_mode")}
    assert {**top, **found["features"]} == {**settings, **kept}
    assert ("has full access to this machine" in said) is ("sandbox_mode" not in kept)


@pytest.mark.parametrize(
    ("held", "read"),
    [
        (b'{"x": 1e999}', {"x": None}),
        (b'{"x": ' + b"1" * 5000 + b"}", {"x": None}),
        (b'\xef\xbb\xbf{"x": 1}', {"x": 1}),
        (b'{"x": "caf\xe9"}', {"x": "caf\ufffd"}),
        (b"  \xc2\xa0\n", {}),
        (b"\xff\xfe" + '{"x": 1}'.encode("utf-16-le"), {"x": 1}),
    ],
    ids=["1e999", "an integer of 5000 digits", "a UTF-8 BOM", "an invalid byte", "blank", "UTF-16LE"],
)
def test_init_adds_the_guard_to_claude_s_settings_as_claude_reads_them(tmp_path, held, read):
    # Steward reads the file as Claude does, so whatever Claude read there it reads after, the deny added
    # (#578): `1e999`, as an integer of over 4300 digits, as the null Claude's own save writes for the
    # Infinity it read, never as `Infinity`, which is no JSON, so Claude would skip the file and the deny with
    # it; a BOM dropped, an invalid byte replaced, a blank file as {} and UTF-16LE decoded, none refused as a
    # file steward cannot read.
    settings = tmp_path / ".claude" / "settings.local.json"
    settings.parent.mkdir()
    settings.write_bytes(held)
    said = init.guard_root(tmp_path)
    assert said["claude"][0], said
    written = json.loads(
        settings.read_bytes().decode(), parse_constant=lambda constant: pytest.fail(f"{constant} kept")
    )
    assert written == {**read, "permissions": {"deny": ["AskUserQuestion"]}}


def test_init_leaves_claude_s_settings_nested_too_deep_for_python_as_they_are_and_says_so(tmp_path):
    # A value nested past what Python's json reads, which Claude reads: init, resume and doctor say the file
    # cannot be read and to mend it, then run init, never a traceback, and the file stays as it was.
    settings = tmp_path / ".claude" / "settings.local.json"
    settings.parent.mkdir()
    held = f'{{"x": {DEEP}}}'
    settings.write_text(held)
    guarded, said = init.guard_root(tmp_path)["claude"]
    assert not guarded and said.startswith(f"{settings} cannot be read as claude's settings ("), said
    assert said.endswith(f"): mend it, then run `steward init {tmp_path}` from a normal shell"), said
    assert settings.read_text() == held


def guard(root):
    """Doctor's `root.guard` line, from the root's coordinator."""
    report = json.loads(steward("doctor", "--json", cwd=root).stdout)
    (line,) = (
        (check["status"], check["detail"]) for check in report["checks"] if check["name"] == "root.guard"
    )
    return line


def test_init_under_an_ascii_locale_makes_and_registers_a_utf8_root_as_its_own_text(tmp_path):
    # The C locale with UTF-8 mode off, where Python reads a path and writes text as ASCII, as a Latin-1
    # locale reads them as Latin-1: project.toml (which holds a §) and the registry are UTF-8, and the root
    # printed and registered is naïve, beside a root already registered as UTF-8 text (#180).
    project.register(tmp_path / "café", os.environ)
    root = tmp_path / "naïve"
    result = steward("init", str(root), env={"LC_ALL": "C", "PYTHONUTF8": "0"})
    assert result.returncode == 0, result.stderr
    assert f"registered: {root}\n" in result.stdout, result.stdout
    assert registered(os.environ) == [tmp_path / "café", root]


@pytest.mark.folding
def test_init_registers_a_root_given_in_another_case_once(tmp_path, folding):
    # A root named in another case, existing or under a parent that does, is registered as the disk's
    # listings name it, whatever case a lookup used. So a second init in yet another case registers no second
    # root (#228).
    (tmp_path / "Parent").mkdir()
    assert steward("init", str(tmp_path / "parent" / "project")).returncode == 0
    (root,) = registered(os.environ)
    again = steward("init", str(tmp_path / "PARENT" / "PROJECT"))
    assert again.returncode == 0 and again.stdout.startswith(f"ok: {root} is registered\n"), again.stdout
    assert registered(os.environ) == [root]


@pytest.mark.parametrize(
    "stignore",
    [
        None,
        "!/project\n*\n",  # the folder syncs the project alone, on purpose: still a sync to wait for
    ],
)
def test_init_waits_for_the_first_sync_then_registers_what_arrives(tmp_path, monkeypatch, stignore):
    (tmp_path / ".stfolder").mkdir()
    if stignore:
        (tmp_path / ".stignore").write_text(stignore)
    root = tmp_path / "project"
    root.mkdir()
    result = steward("init", str(root))
    assert result.returncode == 1
    assert (
        f"{root} has no project.toml yet; wait for the first sync instead of writing a second one, or, for a "
        f"project on no other machine yet, run `steward init --new {root}`" in result.stderr
    )
    assert list(root.iterdir()) == []
    assert registered(os.environ) == []

    # The other machine's project.toml arrives by sync; init registers it and adds only the local repository,
    # drop/, local/ with this host's id, memory/, which the notes that sync later fill, the directories
    # steward writes to, whichever of them the other machine had yet to fill, and the clone of its repo,
    # which never syncs, from origin (#573).
    (root / "project.toml").write_text('[[repos]]\nname = "app"\nslug = "o/app"\n')
    head = origin(tmp_path, monkeypatch, "app")
    assert steward("init", str(root)).returncode == 0
    assert registered(os.environ) == [root]
    assert sorted(path.name for path in root.iterdir()) == [
        ".claude",
        ".codex",
        ".git",
        ".gitignore",
        "drop",
        "local",
        "memory",
        "project.toml",
        "rules",
        "src",
        "state",
    ]
    assert all((root / path).is_dir() for path in init.LAYOUT)
    assert git("rev-parse", "HEAD", cwd=root / "src" / "app") == head


def test_init_clones_a_new_projects_repo_so_its_first_lease_needs_no_hand_made_clone(tmp_path, monkeypatch):
    # A project on no machine yet: `init --new`, then its repo listed, the lease's arbiter. Until a clone is
    # there, doctor's lease line names the command that makes it; init then clones it from origin, by its
    # GitHub URL, into src/ whole, and the lease is taken with no clone made by hand (#573).
    root, head = tmp_path / "acme", origin(tmp_path, monkeypatch, "app")
    assert steward("init", "--new", str(root)).returncode == 0
    with (root / "project.toml").open("a") as file:
        file.write('\n[[repos]]\nname = "app"\nslug = "o/app"\nrole = "primary"\n')
    checkout = root / "src" / "app"
    status, *detail = doctorcoordinator.lease_held(config.load(root), dict(os.environ))
    assert (status, "".join(detail)) == (
        "WARN",
        f"steward cannot read the lease: {checkout} is not cloned here; run `steward init` at the project"
        " root, which clones it",
    )
    result = steward("init", str(root))
    assert result.returncode == 0, result.stderr
    assert f"cloned: {checkout}\n" in result.stdout
    assert os.listdir(root / "src") == ["app"]  # the name it was cloned in is gone
    assert git("rev-parse", "HEAD", cwd=checkout) == head
    assert git("config", "remote.origin.url", cwd=checkout) == "https://github.com/o/app.git"
    taken = steward("lease", "take", cwd=root)
    assert taken.returncode == 0, taken.stderr
    assert git("rev-parse", "--verify", "--quiet", lease.REF, cwd=tmp_path / "app.git")


def test_init_leaves_a_clone_already_there_as_it_is(tmp_path, monkeypatch):
    # The owner's clone, with work of theirs origin lacks: init neither clones again nor touches it (#573).
    root = tmp_path / "acme"
    root.mkdir()
    (root / "project.toml").write_text('[[repos]]\nname = "app"\nslug = "o/app"\n')
    origin(tmp_path, monkeypatch, "app")
    checkout = root / "src" / "app"
    git("clone", "--quiet", "https://github.com/o/app.git", str(checkout), cwd=tmp_path)
    git("commit", "--quiet", "--allow-empty", "-m", "the owner's", cwd=checkout)
    (checkout / "work.txt").write_text("the owner's\n")
    before = snapshot(root / "src")
    result = steward("init", str(root))
    assert result.returncode == 0, result.stderr
    assert "cloned:" not in result.stdout
    assert snapshot(root / "src") == before


def test_init_clones_nothing_through_a_link_at_src(isolated_env, tmp_path, monkeypatch):
    # Under ~/Projects, `src` a link, which would sync what it leads to by that path: the sync's refusal comes
    # before the clone, so nothing lands where the link leads (#573).
    root, outside = isolated_env / "Projects" / "acme", tmp_path / "outside"
    root.mkdir(parents=True)
    outside.mkdir()
    (root / "project.toml").write_text('[[repos]]\nname = "app"\nslug = "o/app"\n')
    (root / "src").symlink_to(outside)
    origin(tmp_path, monkeypatch, "app")
    result = steward("init", str(root))
    assert result.returncode == 1
    assert f"{root / 'src'} is a link" in result.stderr
    assert list(outside.iterdir()) == []


def test_init_on_a_second_machine_writes_the_stignore_block_before_the_share_then_waits(isolated_env):
    # The Mac before it accepts the share: Syncthing never syncs .stignore, so `install`'s init writes
    # steward's block first, excluding each checkout of the owner's whole (the tool's clone too, which
    # test_install shows, as steward runs from it there), and writes no project.toml of its own, which would
    # compete with the one the share brings (#471)
    projects = isolated_env / "Projects"
    root = projects / "steward"
    (root / "src").mkdir(parents=True)
    (projects / "reference" / "src" / "legacy" / ".git").mkdir(parents=True)  # a registered project's own
    (projects / "reference" / "project.toml").write_text(config.skeleton())
    held = (projects / "FreightCheck", projects / "TheBannonReport" / "src" / "app")
    for checkout in held:
        (checkout / ".git").mkdir(parents=True)
    result = steward("init", str(root))
    assert result.returncode == 1
    assert result.stdout == f"written: steward's block of {projects / '.stignore'}\n"
    assert (
        f"{root} has no project.toml yet; wait for the first sync instead of writing a second one, or, for a "
        f"project on no other machine yet, run `steward init --new {root}`" in result.stderr
    )
    lines = (projects / ".stignore").read_text().splitlines()
    assert {"/steward/local", "/FreightCheck", "/TheBannonReport/src/app"} <= set(lines)
    assert "/reference/src/legacy" not in lines  # reference code, which syncs without its .git (DESIGN §6.3)
    assert sorted(path.name for path in root.iterdir()) == ["src"] and registered(os.environ) == []
    # With `--new` forgotten in a folder that holds its checkouts, it drops no line of theirs
    plain = steward("init", str(projects / "TheBannonReport"))
    assert plain.returncode == 1 and f"holds the git checkout {held[1]}" in plain.stderr
    assert plain.stdout == "" and (projects / ".stignore").read_text().splitlines() == lines


def test_init_new_starts_a_project_in_the_synced_projects_folder_and_only_once(shared, isolated_env):
    # ~/Projects is the Syncthing folder steward makes it, where plain init waits for a project.toml to sync
    # in: `--new` is the one step that starts a project there, all of it in one run (#465).
    projects = isolated_env / "Projects"
    (projects / ".stfolder").mkdir()
    (projects / "clients").mkdir()
    root = projects / "clients" / "claims"
    made = steward("init", "--new", str(root))
    assert made.returncode == 0, made.stderr
    assert (root / "project.toml").read_text() == config.skeleton()
    assert all((root / path).is_dir() for path in init.LAYOUT)
    assert git("symbolic-ref", "HEAD", cwd=root) == "refs/heads/main"
    assert git("ls-files", cwd=root).split() == [".gitignore", "project.toml"]
    assert registered(os.environ) == [root]
    assert b"\n/clients/claims/local\n" in (projects / ".stignore").read_bytes()
    assert f"ok: {projects} is Syncthing folder projects" in made.stdout.splitlines()
    nested = projects / "clients" / "src" / "acme"  # the scan finds a root under a src/ of no project
    assert steward("init", "--new", str(nested)).returncode == 0
    assert b"\n/clients/src/acme/local\n" in (projects / ".stignore").read_bytes()
    # Around checkouts in its src/, as in DESIGN §5's migration, `--new` refuses, and by the step it names
    # each listed one stays excluded
    moved = projects / "migrated"
    (moved / "src" / "app" / ".git").mkdir(parents=True)
    assert steward("init", str(root)).returncode == 0
    around = steward("init", "--new", str(moved))
    step = f"write {moved / 'project.toml'} with a `[[repos]]` entry for each, then run `steward init` there"
    assert around.returncode == 1 and step in around.stderr
    assert "/migrated/src/app" in ours(projects) and not (moved / "project.toml").exists()
    synced_in(moved, "app")
    assert "dropped" not in steward("init", str(moved)).stdout
    assert set(block_of("migrated", "app")) <= set(ours(projects))
    # Once it has a project.toml, it is no new project: `--new` refuses, naming plain init, which finishes it
    again = steward("init", "--new", str(root))
    assert again.returncode == 1
    assert (
        f"{root} has a project.toml already, so it is no new project; run `steward init {root}`"
        in again.stderr
    )
    assert steward("init", str(root)).returncode == 0


@pytest.mark.parametrize(
    ("under", "refusal", "held"),
    [
        ("clients/node_modules/acme", "steward's scan of {projects} does not reach {root}", ""),
        ("acme/sub", "steward's scan of {projects} does not reach {root}", ""),
        ("", "{root} is the Syncthing folder that holds every project, so it is none itself", ""),
        ("claims", "{projects}/acme/src is a link", ""),
        ("clients", "{root} holds the project {root}/acme", "acme/project.toml"),
        ("clients", "{root} holds the project {root}/src/acme", "src/acme/project.toml"),
        ("clients", "{root} holds the git checkout {root}/deep/app", "deep/app/.git/HEAD"),
    ],
)
def test_init_new_writes_nothing_in_the_synced_folder_for_a_root_its_sync_refuses(
    shared, isolated_env, tmp_path, under, refusal, held
):
    # The head wrote the skeleton, the layout and drop/ there first, which synced to every peer, and only
    # then did the sync refuse: a root under node_modules/ or inside another project, where the scan
    # never looks, and any root while another project there has a link the sync refuses. ~/Projects itself
    # it made a project, inside whose working tree no other project could init. A root around a project or
    # a checkout (`held`) it made too, and the scan, which stops at a root, dropped their lines (#465).
    projects = isolated_env / "Projects"
    (projects / ".stfolder").mkdir()
    (projects / "acme").mkdir()
    (projects / "acme" / "project.toml").write_text(config.skeleton())
    if held:  # with no link the sync refuses, so the head made the root and exited 0
        (projects / under / held).parent.mkdir(parents=True)
        (projects / under / held).write_text(config.skeleton())
    else:
        (projects / "acme" / "src").symlink_to(tmp_path / "acme-src")
    root = projects / under if under else projects
    before = sorted(projects.rglob("*"))
    result = steward("init", "--new", str(root))
    assert result.returncode == 1 and len(result.stderr.splitlines()) == 1, result.stderr
    assert refusal.format(projects=projects, root=root) in result.stderr
    assert sorted(projects.rglob("*")) == before
    assert registered(os.environ) == []


def test_init_makes_its_directories_through_no_link_and_leaves_a_link_at_their_names(tmp_path):
    # Init makes the layout on every run, so a root that synced in gets it: a `rules` link to shared rules
    # not cloned here yet is left as it is, where the head failed init on it with a bare EEXIST, and a
    # `state` link a lane planted refuses, where the head made log/ and blobs/ in its target (#208, #227).
    root, outside = tmp_path / "project", tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    (root / "project.toml").write_text(config.skeleton())
    (root / "rules").symlink_to(root / "src" / "rules")
    made = steward("init", str(root))
    assert made.returncode == 0, made.stderr
    assert os.readlink(root / "rules") == str(root / "src" / "rules")
    shutil.rmtree(root / "state")
    (root / "state").symlink_to(outside)
    refused = steward("init", str(root))
    assert refused.returncode == 1 and len(refused.stderr.splitlines()) == 1, refused.stderr
    assert str(root / "state") in refused.stderr
    assert list(outside.iterdir()) == []


def test_two_inits_at_once_register_both_roots(tmp_path, monkeypatch):
    # Each init reads the registry before it writes it back with its own root: were the two not one after
    # the other, both would read it empty, and the later write would drop the other's root.
    read, overlap = project.registered, threading.Barrier(2)

    def overlapping(environ):
        roots = read(environ)
        with contextlib.suppress(threading.BrokenBarrierError):
            overlap.wait(timeout=0.5)
        return roots

    monkeypatch.setattr(project, "registered", overlapping)
    roots = [tmp_path / "one", tmp_path / "two"]
    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        assert list(pool.map(lambda root: init.init(root, dict(os.environ)), roots)) == [0, 0]
    assert sorted(read(os.environ)) == roots


def test_init_gives_an_existing_root_a_repository_that_tracks_only_its_config(tmp_path):
    # A second machine's root: the synced files have arrived, the other machine's .gitignore among them.
    root = tmp_path / "project"
    for path in ("rules/review.md", "rules/drafts/new.md", "state/log/host/1.jsonl", "src/app/main.py"):
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text("x\n")
    (root / "project.toml").write_text('[[repos]]\nname = "app"\nslug = "o/app"\n')
    (root / ".gitignore").write_text("/*\n!/.gitignore\n!/project.toml\n!/rules/\n/rules/drafts/\n")
    assert steward("init", str(root)).returncode == 0
    assert git("ls-files", cwd=root).split() == [".gitignore", "project.toml", "rules/review.md"]
    assert git("status", "--porcelain", cwd=root) == ""  # src/ and state/ are ignored, not merely untracked


@pytest.mark.parametrize("line", ["/Projects", "/Projects/steward/"])
def test_init_writes_a_skeleton_in_a_path_its_syncthing_folder_ignores(tmp_path, line):
    # This host's case: the home folder syncs but its .stignore excludes /Projects.
    (tmp_path / ".stfolder").mkdir()
    (tmp_path / ".stignore").write_text(f"// comment\n(?d)/.cache\n{line}\n!/.claude/settings.json\n")
    root = tmp_path / "Projects" / "steward"
    assert steward("init", str(root)).returncode == 0
    assert (root / "project.toml").is_file()


@pytest.mark.parametrize(
    "case",
    [
        "none there",
        "one there",
        "one there, its index no JSON",
        "one there, its index in another shape",
        "the home folder may sync it",
        "the home folder may sync it beside one there",
        "one inside",
        "one inside beside one there",
        "its ID taken",
        "not answering",
        "a name in another case",
    ],
)
def test_init_writes_stewards_stignore_block_then_makes_projects_a_syncthing_folder_of_its_own(
    shared, isolated_env, capsys, case
):
    # DESIGN §6.3: the block first, so nothing it excludes is ever shared; then ~/Projects as its own folder,
    # made through the REST API, or the owner's steps where steward cannot; never a change to another folder
    projects, home = isolated_env / "Projects", {**shared.folders[0], "id": "home", "path": str(isolated_env)}
    (isolated_env / ".stignore").write_text("/Projects\n")  # the home folder's, as on the owner's host
    steps = (
        f"in Syncthing's GUI, add the folder {projects}, labelled Projects, of type Send & Receive (its "
        "Advanced tab), and share it with the other machine once the two are paired"
    )
    said = {
        "none there": f"created: Syncthing folder steward-projects at {projects}, with this device alone; "
        "share it with the other machine once the two are paired",
        "one there": f"ok: {projects} is Syncthing folder projects",
        "the home folder may sync it": f"todo: Syncthing folder home at {isolated_env} may sync {projects}, "
        f"and reads no {projects / '.stignore'}, so it would send what steward's block excludes; add the "
        f"line /Projects to {isolated_env / '.stignore'} (steward changes no folder of yours), then run "
        f"`steward init {projects / 'app'}`, which makes {projects} a folder of its own",
        "one inside": f"todo: Syncthing folder inside at {projects / 'synced'} lies inside {projects}, so it "
        f"never reads {projects / '.stignore'}; remove it in Syncthing's GUI (steward changes no folder of "
        f"yours, and its files stay on disk), then run `steward init {projects / 'app'}`, which makes "
        f"{projects} a folder of its own",
        "its ID taken": f"todo: Syncthing folder steward-projects is at {isolated_env}, and Syncthing would "
        f"replace it by a folder of that ID, so steward makes none; {steps}",
        "not answering": f"todo: {steps}; steward made none: Syncthing's config.xml is not found, so steward "
        "cannot ask Syncthing",
        "a name in another case": f"todo: {projects / 'App'}, which another device has in the folder, "
        f"differs from {projects / 'app'} only by case, and a case-insensitive disk, as a Mac's, holds the "
        "two as one entry, where Syncthing brings neither beside the other and reports a case "
        "conflict; on the device that has it, rename or move it out of the folder",
    }[case.replace(" beside one there", "").partition(",")[0]]
    beside = case.endswith(" beside one there")
    if not case.startswith(("one there", "a name in another case")) and not beside:
        shared.folders[:] = [home]
    if case.startswith("one inside"):  # an owner's folder of one project, which ~/Projects holds too
        shared.folders.append({**home, "id": "inside", "path": str(projects / "synced")})
    if case.startswith("the home folder may sync it"):
        (isolated_env / ".stignore").write_text("/.cache\n")
        if beside:  # both sync ~/Projects' files, the home folder past steward's block (#454)
            shared.folders.append(home)
    elif case == "its ID taken":
        shared.folders[:] = [{**home, "id": "steward-projects"}]
    elif case == "not answering":
        shared.config.unlink()
    elif case == "a name in another case":  # the folder's index holds another device's names too (#471)
        shared.browsed = json.dumps([{"name": "App"}, {"name": "synced"}]).encode()
    elif case.startswith("one there, "):  # the folder is there, so a browse that fails asks for no new one
        shared.browsed = b"no JSON" if case.endswith("no JSON") else b'[{"nameless": 1}]'
    others = [dict(folder) for folder in shared.folders]
    (projects / "synced").mkdir()  # a project another machine's init made, which arrived by sync
    (projects / "synced" / "project.toml").write_text("")
    root = projects / "app"
    assert init.init(root, dict(os.environ), new=True) == 0
    out = capsys.readouterr().out.splitlines()
    assert said in out and f"registered: {projects / 'synced'}" in out
    assert {projects / "synced", root} <= set(registered(os.environ))
    written = (projects / ".stignore").read_bytes()
    assert (
        written.startswith(syncblock.BEGIN)
        and b"\n/app/local\n" in written
        and b"\n/synced/local\n" in written
    )
    changes = [(method, path) for method, path, _ in shared.requests if method != "GET"]
    if case == "none there":
        # Made once its .stignore holds steward's block, with this device alone; no other folder changed
        assert changes == [("POST", "/rest/config/folders")]
        folder = {"id": "steward-projects", "label": "Projects", "path": str(projects), "type": "sendreceive"}
        assert shared.posted == [(folder | {"devices": [{"deviceID": ME}]}, written)]
        assert shared.folders[:-1] == others
    else:
        assert changes == [] and shared.folders == others
    # A second init changes nothing: the block is as steward writes it, and no folder is made or changed
    assert init.init(root, dict(os.environ)) == 0
    out = capsys.readouterr().out.splitlines()
    assert f"ok: steward's block of {projects / '.stignore'} is as steward writes it" in out
    assert (projects / ".stignore").read_bytes() == written
    assert [(method, path) for method, path, _ in shared.requests if method != "GET"] == changes


def test_init_refuses_a_root_its_own_stignore_block_excludes_naming_the_move(isolated_env):
    # A client's folder named Target, which a whole-tree line excludes at any depth, on a macOS peer whatever
    # the case: steward never writes a block that keeps a project it registers on this machine, so doctor
    # never names one of its lines (#454)
    projects = isolated_env / "Projects"
    root, out = projects / "work" / "Target" / "proj", projects / "work" / "Target"
    with pytest.raises(refusals.Refusal) as refused:
        init.init(root, dict(os.environ))
    assert log.recordable(*refused.value.args) == (
        f"steward's block of {projects / '.stignore'} excludes {out}, so the project {root} there would sync "
        f"to no other machine; move the project out of {out}. The line: (?d)**/target"
    )
    assert not (projects / ".stignore").exists()


@pytest.mark.parametrize(
    ("stignore", "synced"),
    [
        (None, True),
        ("/Projects\n", False),
        ("(?d)(?i)/projects/\n", False),
        ("Projects\n", False),
        ("/Projects/steward/state\n", True),
        ("/Proj*\n", True),
        ("!/Projects/steward/memory\n/Projects\n", True),
        ("!*.md\n/Projects\n", True),
        ("(?i)!/projects/steward/project.toml\n/Projects\n", True),
        ("// caf\xe9\n/Projects\n", False),
        ("#include more\n/Projects\n", True),
        ("#escape=|\n/Projects\n", True),
        ("/Projects\n#escape=|\n", True),
        ("!/Projects/steward//\n/Projects\n", False),
        ("!/Projects/{x//,steward}\n/Projects\n", True),
        ("/Projects\n#include more\n", False),
        ("/Projects/steward/\n", True),
        ("/Projects//\n", True),
        ("(?d)//Projects\n", True),
        ("/Projects/steward\x1f\n", True),
    ],
    ids=[
        "no-stignore",
        "anchored-ancestor",
        "prefixes-and-case",
        "unanchored-name",
        "only-a-descendant",
        "wildcard-unproven",
        "include-reaches-back",
        "unanchored-include",
        "include-after-a-prefix",
        "undecodable-comment",
        "include-file-unread",
        "escape-character-unread",
        "escape-character-below-refuses-the-file",
        "include-with-two-slashes-at-the-end-reaches-nothing",
        "include-with-two-slashes-in-a-wildcard-reaches-back",
        "include-file-below",
        "only-what-is-below",
        "two-slashes-at-the-end",
        "two-slashes-at-the-start",
        "a-control-character-syncthing-keeps",
    ],
)
def test_synced_unless_the_stignore_provably_excludes_the_path(tmp_path, stignore, synced):
    (tmp_path / ".stfolder").mkdir()
    if stignore is not None:
        # Latin-1 leaves ASCII as is and makes the `undecodable-comment` case invalid UTF-8.
        (tmp_path / ".stignore").write_text(stignore, encoding="latin-1")
    assert bool(ignorefile.synced(tmp_path / "Projects" / "steward")) is synced


def test_a_dropped_line_of_a_checkout_the_owners_line_keeps_out_all_below_is_not_said_to_sync(tmp_path):
    # Syncthing then syncs only the empty directory, so init must not say its files sync from now on (#674)
    (tmp_path / "app" / "src" / "old" / ".git").mkdir(parents=True)
    kept = b"\n".join((b"/app/src/old/", syncblock.BEGIN, b"/app/src/old", syncblock.END))
    text = b"\n".join((b"/app/src/old/", syncblock.BEGIN, syncblock.END))
    assert [*syncblock.dropped(tmp_path / ".stignore", kept, text)] == [("/app/src/old", False)]


@pytest.mark.parametrize("line", ["!/", "!/app/local", "!local", "!/app"])
def test_an_owners_line_lets_local_files_sync_above_stewards_block_and_not_below_it(isolated_env, line):
    # Steward tells the owner to move such a line below the block, so there it draws no warning (#674)
    projects = isolated_env / "Projects"
    root = projects / "app"
    root.mkdir(parents=True)
    (root / "project.toml").write_text("")
    (projects / ".stfolder").mkdir()
    block = syncplan.planned(projects, root)[2].decode()
    for stignore, local, git_directory in (
        (f"{line}\n{block}", True, line != "!/app/local"),
        (f"{block}\n{line}\n", False, False),
    ):
        (projects / ".stignore").write_text(stignore)
        assert bool(ignorefile.synced(root / "local")) is local, stignore
        assert bool(ignorefile.synced(root / ".git")) is git_directory, stignore


@pytest.mark.parametrize(
    ("around", "own", "reason"),
    [
        ("/Projects/", "", ""),  # it keeps out every file of ~/Projects, so its owner sees no warning
        ("/Projects//", "", "may sync"),
        ("/Projects/", "/app/memory/", "line 3 excludes"),
        ("/Projects/", "/app/project.toml/", ""),  # a file, with nothing below it
    ],
)
def test_a_line_with_a_slash_at_its_end_keeps_out_all_below_its_path(isolated_env, around, own, reason):
    projects = isolated_env / "Projects"
    (projects / "app").mkdir(parents=True)
    (isolated_env / ".stignore").write_text(f"{around}\n")
    folders = [{"id": at.name, "path": str(at)} for at in (isolated_env, projects)]
    text = b"\n".join((syncblock.BEGIN, syncblock.END, own.encode()))
    found = syncshare.unsynced(projects, projects / "app", ([projects / "app"], text, text), folders, [], "")
    assert len(found) == bool(reason) and reason in str(found)


def test_init_registers_the_root_and_each_clone_orca_lacks_and_needs_no_orca(tmp_path, fake_bin, monkeypatch):
    root = tmp_path / "project"
    root.mkdir()
    repos = "".join(f'[[repos]]\nname = "{name}"\nslug = "o/{name}"\n\n' for name in ("app", "lib", "docs"))
    (root / "project.toml").write_text(repos)
    for name in ("app", "lib"):  # docs is not cloned on this machine yet: init clones it, then registers it
        git("init", "--quiet", str(root / "src" / name), cwd=root)
    origin(tmp_path, monkeypatch, "docs")
    terminal = {
        "ORCA_TERMINAL_HANDLE": "term_1",
        "ORCA_PANE_KEY": "pane_1",
        "ORCA_WORKTREE_ID": f"repo::{root}",
    }
    for name, value in terminal.items():  # the coordinator's Orca terminal
        monkeypatch.setenv(name, value)
    assert steward("init", str(root), cwd=root).returncode == 0  # Orca does not answer

    write_script(fake_bin / "orca-ide", ORCA_FAKES["stateful"])
    monkeypatch.setenv("FAKE_ORCA_STATE", str(tmp_path / "orca"))
    # Orca holds lib by another name of it, a link's, and is asked about it by that name.
    (tmp_path / "linked").symlink_to(root)
    monkeypatch.setenv("FAKE_ORCA_REPOS", json.dumps([str(tmp_path / "linked" / "src" / "lib")]))
    first, again = steward("init", str(root), cwd=root), steward("init", str(root), cwd=root)
    assert first.returncode == again.returncode == 0, first.stderr + again.stderr
    # Init, the owner's setup step, is the one command that sets a clone Orca had, and says so.
    assert f"set to show its lane worktrees in Orca: {root / 'src' / 'lib'}" in first.stdout
    lines = (tmp_path / "orca" / "calls.jsonl").read_text().splitlines()
    calls = [json.loads(line)["argv"] for line in lines]
    assert [argv[3] for argv in calls if argv[:2] == ["repo", "add"]] == [
        str(root),
        str(root / "src" / "app"),
        str(root / "src" / "docs"),
    ]
    # Each clone, also the one Orca had, shows the lane worktrees steward makes under the root; the root not.
    assert [argv[3] for argv in calls if argv[:2] == ["repo", "set"]] == [
        f"path:{root / 'src' / 'app'}",
        f"path:{tmp_path / 'linked' / 'src' / 'lib'}",
        f"path:{root / 'src' / 'docs'}",
    ]


def coordinators_icon(label):
    return {"repoIcon": {"type": "image", "source": "github", "label": label}}


@pytest.mark.parametrize(
    ("given", "named"),
    [
        ({}, "o/app coordinator"),
        ({"root": coordinators_icon("o/old coordinator")}, "o/app coordinator"),
        ({"slug": f"o/{'a' * 98}"}, f"o/{'a' * 66} coordinator"),  # Orca keeps 80 characters
        ({"root": {"repoIcon": {"type": "emoji", "emoji": "x"}}}, None),
        ({"root": {"repoIcon": None}}, None),
        ({"root": {"upstream": {"owner": "o", "repo": "own"}}}, None),
        ({"other": coordinators_icon("o/app coordinator")}, None),
        ({"other": coordinators_icon("O/App coordinator")}, None),
        ({"mode": 0o777}, None),
        ({"transports": [{"kind": "unix", "endpoint": "/x\0/y"}]}, None),
    ],
    ids=[
        "none-yet",
        "its-primary-repo-changed",
        "a-slug-too-long-for-orca",
        "the-owners",
        "the-owner-reset-it",
        "the-owners-identity",
        "another-root-has-it",
        "another-root-has-it-in-another-case",
        "others-may-write-beside-the-socket",
        "an-endpoint-that-is-no-path",
    ],
)
def test_init_names_the_root_in_orca_by_its_primary_repo_unless_the_owner_or_another_root_did(
    tmp_path, fake_bin, monkeypatch, given, named
):
    # Orca groups repos by that name, so a project's coordinators on two machines share one heading (#592)
    root, other = tmp_path / "project", tmp_path / "other"
    git("init", "--quiet", str(other), cwd=tmp_path)
    root.mkdir()
    slugs = {"ops": "o/ops", "app": given.get("slug", "o/app")}
    repos = [f'[[repos]]\nname = "{name}"\nslug = "{slug}"\n' for name, slug in slugs.items()]
    (root / "project.toml").write_text(f'{repos[0]}role = "ops"\n\n{repos[1]}')
    for name in ("ops", "app"):
        git("init", "--quiet", str(root / "src" / name), cwd=root)
    runtime = Path(os.environ["TMUX_TMPDIR"])  # a short path, as a socket's is bounded
    runtime.chmod(given.get("mode", 0o700))
    for name, value in {
        "ORCA_TERMINAL_HANDLE": "term_1",
        "ORCA_PANE_KEY": "pane_1",
        "ORCA_WORKTREE_ID": f"repo::{root}",
        "ORCA_USER_DATA_PATH": runtime,
        "FAKE_ORCA_STATE": tmp_path / "orca",
        "FAKE_ORCA_REPOS": json.dumps([str(root), str(other)]),
    }.items():
        monkeypatch.setenv(name, str(value))
    write_script(fake_bin / "orca-ide", ORCA_FAKES["stateful"])
    ids = {"root": str(root).encode().hex(), "other": str(other).encode().hex()}
    (tmp_path / "orca").mkdir()
    state = {"fields": {ident: given.get(which, {}) for which, ident in ids.items()}}
    (tmp_path / "orca" / "state.json").write_text(json.dumps(state))
    transport = {"kind": "unix", "endpoint": str(runtime / "orca.sock")}
    written = {"authToken": "t", "transports": [transport, *given.get("transports", [])]}
    (runtime / "orca-runtime.json").write_text(json.dumps(written))
    asked = []
    with (
        socket.socket(socket.AF_UNIX) as server,
        concurrent.futures.ThreadPoolExecutor() as pool,
    ):
        server.bind(transport["endpoint"])
        server.listen()
        server.settimeout(0.1)
        running = pool.submit(steward, "init", str(root), cwd=root)
        while not running.done():
            with contextlib.suppress(TimeoutError):
                connection, _ = server.accept()
                with connection, connection.makefile() as lines:
                    asked.append(json.loads(lines.readline()))
                    connection.sendall(b"{}\n")
    assert running.result().returncode == 0, running.result().stderr
    icon = {"type": "image", "source": "github", "src": "https://github.com/o.png?size=64", "label": named}
    params = {"repo": f"id:{ids['root']}", "updates": {"repoIcon": icon}}
    request = {"id": "steward", "authToken": "t", "method": "repo.update", "params": params}
    assert asked == ([request] if named else [])


def test_init_prints_a_refusal_of_orcas_withheld_with_its_own_words(tmp_path, fake_bin, monkeypatch):
    # What Orca said is its text, so a key in it is withheld and steward's words stay (#186).
    root = tmp_path / "project"
    for name, value in {"ORCA_TERMINAL_HANDLE": "term_1", "ORCA_PANE_KEY": "pane_1"}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("ORCA_WORKTREE_ID", f"repo::{root}")
    key = "AIza" + "b" * 35
    refused = json.dumps(
        {"id": "x", "ok": False, "error": {"code": "internal_error", "message": f"no {key}"}}
    )
    fake = f"case \"$1 $2\" in 'repo add') echo '{refused}'; exit 1;; esac\n{ORCA_FAKES['stateful']}"
    write_script(fake_bin / "orca-ide", fake)
    monkeypatch.setenv("FAKE_ORCA_STATE", str(tmp_path / "orca"))
    root.mkdir()
    result = steward("init", str(root), cwd=root)
    withheld = "steward withheld what it did not write, which holds a secret-shaped string (Google API key)"
    assert result.returncode == 1 and key not in result.stdout + result.stderr
    assert result.stderr.startswith(f"steward init: {withheld}: repo add"), result.stderr


# `steward watch sync` (#669): the block alone, kept up to date while a root coordinates here.


def synced_in(root, *repos):
    """A project.toml listing `repos` at `root`, as Syncthing brings one another machine wrote."""
    root.mkdir(parents=True, exist_ok=True)
    tables = [f'[[repos]]\nname = "{name}"\nslug = "o/{name}"\n' for name in repos]
    (root / "project.toml").write_text("\n".join(tables))


def ours(projects):
    """The lines of each project's and checkout's own in `.stignore`, the owner's `/mine` aside."""
    lines = (projects / ".stignore").read_text(errors="replace").split("\n")
    return [line for line in lines if line.startswith("/") and not line.startswith(("//", "/mine"))]


def block_of(name, *repos):
    """The lines steward's block holds for the project `name` that lists `repos`."""
    clones = [f"/{name}/src/{each}" for repo in repos for each in (repo, f".{repo}.clone")]
    return [f"/{name}/.git", f"/{name}/.git.partial", *clones, f"/{name}/local"]


def unattended(root, projects=None):
    """What the watcher of `root` writes in ~/Projects/.stignore (its parent, unless `projects` says), as
    resume and install's init do."""
    projects = projects or root.parent
    return syncplan.write(projects, os.environ, functools.partial(syncplan.added, projects, root))


def put(at, *, link=None, shut=False):
    """`at` a link to `link`, else a directory, one steward cannot list where `shut`."""
    if at.is_symlink():
        at.unlink()
    elif link and at.exists():
        shutil.rmtree(at)
    if link:
        at.parent.mkdir(parents=True, exist_ok=True)
        at.symlink_to(link)
    else:
        at.mkdir(parents=True, exist_ok=True)
        at.chmod(0 if shut else 0o755)


# A comment of the owner's that quotes both marker lines, which are steward's only as whole lines
QUOTED = b"// mine, above `" + syncblock.BEGIN + b"` and `" + syncblock.END + b"`\n/mine/above\n"


def sync_events(root):
    """The kind of each event `watch sync` logged of the block."""
    with contextlib.closing(cache.refresh(root)) as connection:
        return [row["kind"] for row in cache.query(connection, kind="sync")]


def test_the_sync_watcher_adds_the_lines_of_each_project_that_appears_or_lists_a_repo(
    isolated_env, made, watching
):
    projects = isolated_env / "Projects"
    root, other, path = initialised(projects / "app", made), projects / "other", projects / ".stignore"
    path.write_bytes(b"/mine/above\n")
    watcher = watching("sync", root)
    assert watcher.line() == "START sync -"
    soon(lambda: ours(projects) == block_of("app"), "the first block, as init writes it")
    with path.open("ab") as file:
        file.write(b"/mine/\xff below")  # no line break at its end
    synced_in(other, "web")
    soon(lambda: ours(projects) == block_of("app") + block_of("other", "web"), "the new project's lines")
    synced_in(other, "api", "web")
    added = ["/other/src/api", "/other/src/.api.clone"]
    soon(lambda: ours(projects)[-2:] == added, "the new repo's lines")
    # Nothing to add since: the file is not written again, and nobody is told of what steward did itself
    soon(lambda: sync_events(root).count("sync.written") == 3, "the last write's event")
    before = path.stat()
    watcher.quiet()
    assert (path.stat().st_ino, path.stat().st_mtime_ns) == (before.st_ino, before.st_mtime_ns)
    assert path.read_bytes().endswith(syncblock.END + b"\n/mine/above\n/mine/\xff below")
    assert sync_events(root) == ["sync.written"] * 3


@pytest.mark.skipif(os.geteuid() == 0, reason="root lists every directory")
@pytest.mark.parametrize("seed", range(12))
def test_no_sequence_of_changes_under_projects_makes_an_unattended_write_lose_a_byte_or_leave_a_project_in(
    isolated_env, made, seed
):
    # Whatever a project.toml or a .git says for now, what is on this disk may be more (#669). `was` is a
    # checkout init excluded whole, `acme` the folder a .git or a project appears in around others, for some
    # seeds around the root that writes, `data` one steward cannot list at times. A person's init runs in
    # between, once what it refuses is cleared. Some seeds start with no block, and any may lose it. The owner
    # writes lines above the block at times that may let something back in.
    pick, projects = random.Random(seed), isolated_env / "Projects"
    acme, path = projects / "acme", projects / ".stignore"
    root = initialised((acme if seed % 2 else projects) / "app", made)
    places = [projects / name for name in ("acme/shop", "acme/local", "ot\u2028her", "odd[1]", "was")]
    data, elsewhere = acme / "data", isolated_env / "elsewhere"
    (projects / "was" / ".git").mkdir(parents=True)
    path.write_bytes(QUOTED)
    if seed % 4 < 2:
        syncplan.write(projects, os.environ, lambda: syncplan.planned(projects, root))
        assert "/was" in ours(projects)
    put(data)
    put(elsewhere)
    healthy = isolated_env / "healthy"  # another ~/Projects, with one project at no fault
    synced_in(healthy / "app")
    listed = set()  # the lines of each clone a project has listed, while its path has been on this disk

    def lines():
        return path.read_bytes().decode().replace("\\", "").split("\n")

    def names(at):  # the block, or a folder it is in
        has = lines()
        named = has[has.index(syncblock.BEGIN.decode()) : has.index(syncblock.END.decode())]
        return any(f"/{at.relative_to(projects)}/".startswith(f"{each}/") for each in named if each)

    def repos(at):  # those its project.toml lists, None where it has none that loads
        with contextlib.suppress(FileNotFoundError, NotADirectoryError, tomllib.TOMLDecodeError):
            return [
                repo["name"] for repo in tomllib.loads((at / "project.toml").read_text()).get("repos", ())
            ]

    def links(at):
        return [at / name for name in ("src", "local") if (at / name).is_symlink()]

    def gone(at):
        if at.is_dir():
            shutil.rmtree(at)

    def lists(at):
        synced_in(at, *pick.sample(["api", "web", "ops"], pick.randrange(4)))

    def says(at, text):
        at.mkdir(parents=True, exist_ok=True)
        (at / "project.toml").write_text(text)

    def swap(at, aside):  # away, or back where it is away
        there, back = (at, aside) if at.exists() else (aside, at)
        if there.exists():
            gone(back)
            back.parent.mkdir(parents=True, exist_ok=True)
            there.rename(back)

    def toggle(at):
        gone(at) if at.exists() else at.mkdir(parents=True)

    def holds_a_project(at):  # in its reference code, with what is made in one
        synced_in(at / "src" / "ref" / "example", "lib")
        for name in ("local", "src/lib"):
            put(at / "src" / "ref" / "example" / name)

    def let_in(_):  # by a line for what the block names by its path, or for a place it does not
        own = [f"!{line}" for line in ours(projects)]
        line = pick.choice([*own, "!/acme/docs", "!local", "(?i)!/ODD*", "#include x"])
        path.write_bytes(f"{line}\n".encode() + path.read_bytes())

    def refused_for():  # each line a person's init refuses for, moved below the block once it does
        file, found = healthy / ".stignore", []
        file.write_bytes(path.read_bytes())
        while True:
            try:
                syncplan.planned(healthy, healthy / "app")
                return found
            except refusals.Refusal as error:
                found.append(str(error.args[-1]))
                file.write_text(file.read_text().replace(f"{found[-1]}\n", "", 1) + f"\n{found[-1]}\n")

    def person_s_init(_):
        path.write_bytes(re.sub(rb"(?m)^(!|#|\(\?i\)!).*\n", b"", path.read_bytes()))
        put(data)
        (acme / "project.toml").unlink(missing_ok=True)
        if root.is_relative_to(acme):
            gone(acme / ".git")
        for at in places:
            for link in links(at):
                link.unlink()
            if repos(at) is None:
                (at / "project.toml").unlink(missing_ok=True)
        had, end = lines(), syncblock.END.decode()
        syncplan.write(projects, os.environ, lambda: syncplan.planned(projects, root))
        has = lines()
        assert has[has.index(end) + 1 :] == had[had.index(end) + 1 if end in had else 0 :], said
        listed.intersection_update([each for each in listed if os.path.lexists(f"{projects}{each}")])
        assert listed <= set(has), (listed - set(has), said)
        for at in places:
            name = f"/{at.relative_to(projects)}/"
            own = re.compile(re.escape(name) + r"(\.git|\.git\.partial|local|src/[^/]+)")
            # a checkout excluded whole may be code of one now
            theirs = had[: had.index(syncblock.OTHERS)] if syncblock.OTHERS in had else []
            here = {each for each in theirs if own.fullmatch(each) and os.path.lexists(f"{projects}{each}")}
            assert here <= set(has), said  # what is on this disk stays out of the sync
            if repos(at) is not None:  # and a project's other code stays in it
                assert all(own.fullmatch(each) for each in has if each.startswith(name)), said

    def clone_before_it(at):  # a checkout a person's init names, whose project syncs in after it
        gone(at / ".git")
        (at / "project.toml").unlink(missing_ok=True)
        for link in links(at):
            link.unlink()
        put(at / "src" / "web" / ".git")
        person_s_init(at)
        synced_in(at, "web")

    steps = {
        "a checkout before its project was": clone_before_it,
        "appears, is made anew, or lists other repos": lists,
        "cut": lambda at: says(at, '[[repos]]\nname = "api"\nslu'),
        "emptied": lambda at: says(at, ""),
        "its project.toml away or back": lambda at: swap(at / "project.toml", at / "aside.toml"),
        "moved away or back": lambda at: swap(at, isolated_env / "aside" / at.name),
        "deleted": gone,
        "deleted elsewhere, its ignored files left": lambda at: (at / "project.toml").unlink(missing_ok=True),
        "a lane's worktree in its local": lambda at: synced_in(at / "local" / "worktrees" / "lane", "web"),
        "a .git above it": lambda at: toggle(acme / ".git"),
        "a project around it, or none": lambda at: (
            (acme / "project.toml").unlink() if (acme / "project.toml").exists() else synced_in(acme)
        ),
        "the .stignore lost": lambda at: (path.write_bytes(QUOTED), listed.clear()),
        "a .git in it": lambda at: toggle(at / ".git"),
        "a .git below it": lambda at: toggle(at / "src" / pick.choice(["ref", "web"]) / ".git"),
        "a project in its reference code": holds_a_project,
        "a link in it": lambda at: put(at / pick.choice(["src", "local"]), link=elsewhere),
        "its links gone": lambda at: [link.unlink() for link in links(at)],
        "a folder steward cannot list": lambda at: put(data, shut=os.access(data, os.R_OK)),
        "an owner's line above the block that lets in": let_in,
        "a save of the owner's": lambda at: path.write_bytes(path.read_bytes() + b"/mine/below\n"),
        "a person's init": person_s_init,
    }
    said = []
    for _ in range(60):
        step, at = pick.choice(list(steps)), pick.choice(places)
        said.append(f"{at.relative_to(projects)}: {step}")
        steps[step](at)
        before, first = lines(), syncblock.BEGIN.decode() not in lines()
        # A project ends the scan, and for a first block a .git does, but none does once a line excludes it
        around = (acme / "project.toml").exists()
        ends = around or (first and (acme / ".git").exists())
        unseen = {at for at in (*places, root) if ends and at.is_relative_to(acme)}
        shut = not ends and not os.access(data, os.R_OK)
        try:
            faults, *_ = unattended(root, projects)
        except refusals.Refused as error:  # a first block, which waits for all it must hold
            assert first and (shut or root in unseen) and lines() == before, (error, said)
            continue
        assert not (first and (shut or root in unseen)), said
        after, new, left = lines(), [], iter(before)
        line = next(left)
        for each in after:
            if each == line:
                line = next(left, None)
            else:
                new.append(each)
        assert line is None and next(left, None) is None, said  # each line that was there, in its order

        # The owner's lines told are those a person's init refuses for, whatever else is at fault
        lines_told = {line for line in faults if isinstance(line, str)}
        assert lines_told == set(refused_for()), said

        # Each place at fault is left out and told, unless the block excludes it whole, and no other is
        looked = {*places, root} - unseen
        fault = {at for at in looked if (at / "project.toml").exists() and (repos(at) is None or links(at))}
        fault |= ({data} if shut else set()) | ({root} & unseen)
        assert set(faults) - lines_told == {at for at in fault if not names(at)}, (faults, said)
        needs = {}  # the lines of each other project whose project.toml loads
        for at in {toml.parent for toml in projects.rglob("project.toml")} - fault - unseen:
            if (listing := repos(at)) is not None:
                needs[at] = block_of(at.relative_to(projects), *listing)
        if first:  # whole, so it names each checkout too, none of them around the root
            assert not names(root), said
        else:
            assert set(new) <= {each for found in needs.values() for each in found}, said  # no other kind
            assert len(new) == len(set(new)), said
        for at in looked & set(needs):
            assert all(names(Path(f"{projects}{each}")) for each in needs[at]), (at, said)
            if not names(at):  # else a line of the whole keeps its clones here
                listed.update(each for each in needs[at] if "/src/" in each)


def test_a_person_s_init_keeps_each_line_of_a_project_s_own_whose_path_is_on_this_disk(
    isolated_env, made, shared, capsys
):
    projects = isolated_env / "Projects"
    root, path, other = initialised(projects / "app", made), projects / ".stignore", projects / "other"
    checkout = projects / "acme" / "local"
    for at in (checkout, projects / "gone", other / "src" / "web", other / "src" / "api"):
        (at / ".git").mkdir(parents=True)
    synced_in(other, "api", "web")
    path.write_bytes(QUOTED)
    assert init.init(root, dict(os.environ)) == 0
    assert ours(projects) == [*block_of("app"), *block_of("other", "api", "web"), "/acme/local", "/gone"]
    # A repo is delisted while its clone is here, another's clone is gone with it; a checkout is gone, one
    # became a project, which a write no person ran leaves excluded whole, and around one a project synced in
    # that does not list it, and around one a checkout was made, which excludes it whole; a new one is
    # excluded by init alone
    for at in (projects / "late" / "src" / "old", projects / "beside" / "in"):
        (at / ".git").mkdir(parents=True)
    assert init.init(root, dict(os.environ)) == 0
    synced_in(projects / "late")
    synced_in(other)
    for at in (other / "src" / "api", projects / "gone", checkout / ".git"):
        shutil.rmtree(at)
    synced_in(checkout)
    for at in (projects / "new", projects / "beside"):
        (at / ".git").mkdir(parents=True)
    unattended(root)
    assert "/acme/local" in ours(projects) and "/new" not in ours(projects)
    capsys.readouterr()
    # An unattended one finds nothing to add, and says that it looked for no new checkout
    assert init.init(root, dict(os.environ), unattended=True) == 0
    assert "is as steward writes it" not in (said := capsys.readouterr().out)
    assert f"run `steward init {root}`, which adds each other checkout" in said
    assert "/new" not in ours(projects)
    assert init.init(root, dict(os.environ)) == 0
    kept, late = ["/other/src/web"], block_of("late")
    planned = [*block_of("acme/local"), *block_of("app"), *late, *block_of("other"), *kept, "/beside", "/new"]
    assert ours(projects) == planned
    clones = ["/other/src/api", "/other/src/.api.clone", "/other/src/.web.clone"]
    dropped = [*clones, "/acme/local", "/beside/in", "/gone"]
    said = [line for line in capsys.readouterr().out.splitlines() if line.startswith("dropped ")]
    syncs = said.pop()  # the one whose files are still here and no project: it syncs, as reference code
    assert said == [f"dropped from steward's block: {line}" for line in dropped]
    assert syncs.startswith("dropped from steward's block: /late/src/old, which is still on this disk and ")
    assert f"to keep it here, move it out of {projects}, or" in syncs
    # A project that is gone leaves its local/, with a lane's worktree that is no project, and an ordinary
    # checkout in its place is excluded whole, as any
    synced_in(other / "local" / "worktrees" / "lane", "web")
    (other / "project.toml").unlink()
    assert init.init(root, dict(os.environ)) == 0
    left = ["/other/local", "/other/src/web"]
    assert ours(projects) == [*block_of("acme/local"), *block_of("app"), *late, *left, "/beside", "/new"]
    (other / ".git").mkdir()
    assert init.init(root, dict(os.environ)) == 0
    others = ["/beside", "/new", "/other"]
    assert ours(projects) == [*block_of("acme/local"), *block_of("app"), *late, *left, *others]
    assert path.read_bytes().endswith(syncblock.END + b"\n" + QUOTED)


@pytest.mark.parametrize("at", ["gone/src/x", "gone/src/x/proj"])
def test_a_person_s_init_keeps_no_line_that_hides_its_root_or_code_a_project_syncs(
    isolated_env, made, shared, at
):
    projects = isolated_env / "Projects"
    app, gone, acme = initialised(projects / "app", made), projects / "gone", projects / "acme"
    (projects / ".stignore").unlink(missing_ok=True)
    put(gone / "src" / "x")
    synced_in(gone, "x")
    # Reference code of acme's holds a project, which a write adds while acme's own project.toml is away
    example = acme / "src" / "ref" / "example"
    synced_in(example, "lib")
    for made_there in (example / "local", example / "src" / "lib", acme / "src" / "web"):
        put(made_there)
    unattended(app)
    assert ours(projects) == [
        *block_of("acme/src/ref/example", "lib"),
        *block_of("app"),
        *block_of("gone", "x"),
    ]
    synced_in(acme, "web")
    unattended(app)
    synced_in(acme)  # its clone's line stays, as the project's own
    (gone / "project.toml").unlink()
    synced_in(projects / at)
    assert init.init(projects / at, dict(os.environ)) == 0
    assert ours(projects) == [*block_of("acme"), *block_of("app"), *block_of(at), "/acme/src/web"]


@pytest.mark.skipif(os.geteuid() == 0, reason="root lists every directory")
def test_an_unattended_init_adds_every_other_project_s_lines_and_says_what_it_left_out(
    isolated_env, made, shared, capsys
):
    # A database's folder in a checkout made since the block was written, which a person's scan never enters
    projects = isolated_env / "Projects"
    root = initialised(projects / "app", made)
    unattended(root)
    put(projects / "new" / ".git")
    put(projects / "new" / "data", shut=True)
    synced_in(projects / "other", "web")
    assert init.init(root, dict(os.environ), unattended=True) == 0
    assert ours(projects) == block_of("app") + block_of("other", "web")
    warned = [line for line in capsys.readouterr().out.splitlines() if line.startswith("WARN")]
    assert len(warned) == 1 and f"steward cannot look at {projects / 'new' / 'data'} (" in warned[0]


@pytest.mark.skipif(os.geteuid() == 0, reason="root lists every directory")
@pytest.mark.parametrize("first", [False, True])
@pytest.mark.parametrize("case", ["line break", ".git above", "project above", "shut above", "toml away"])
def test_an_unattended_write_tells_why_its_own_root_gets_no_lines_and_hides_it_by_none(
    isolated_env, made, case, first
):
    projects = isolated_env / "Projects"
    acme, path = projects / "acme", projects / ".stignore"
    root = initialised(acme / "app", made)
    path.unlink(missing_ok=True)
    if not first:
        path.write_bytes(syncblock.BEGIN + b"\n" + syncblock.END + b"\n")
    synced_in(projects / "third")
    others, at = block_of("third"), root
    why = f"steward's scan of {projects} does not reach {root}, as it enters no project, "
    if case == "line break":
        at = root = root.rename(root.with_name("a\nb"))
        why = f"{root} holds a line break in its name, which no .stignore line can hold"
    elif case == ".git above":  # which ends a first block's scan alone
        put(acme / ".git")
    elif case == "project above":
        synced_in(acme)
        others = block_of("acme") + others
    elif case == "shut above":  # its one cause: that the scan does not reach the root follows from it
        at, why = acme, f"steward cannot look at {acme} (Permission denied)"
        acme.chmod(0o311)
    else:  # so its own .git makes it a checkout to a first block's scan
        (root / "project.toml").unlink()
    try:
        if first:  # it waits, as it alone would name each checkout, the one around the root too
            with pytest.raises(refusals.Refused, match=re.escape(why)):
                unattended(root, projects)
            assert not path.exists()
            return
        faults, *_ = unattended(root, projects)
    finally:
        acme.chmod(0o755)
    if case in (".git above", "toml away"):
        assert (
            not faults and ours(projects) == (block_of("acme/app") if case == ".git above" else []) + others
        )
    else:
        assert list(faults) == [at] and str(faults[at]).startswith(why)
        assert ours(projects) == others


def test_an_unattended_write_says_nothing_of_its_own_root_where_a_line_excludes_it_whole(isolated_env, made):
    # It leaks nothing, and its resume and doctor's `sync` line name the person's init that takes the line
    projects = isolated_env / "Projects"
    root, path = initialised(projects / "acme" / "app", made), projects / ".stignore"
    lines = [syncblock.BEGIN.decode(), syncblock.OTHERS, "/acme", syncblock.END.decode()]
    path.write_text("\n".join(lines))
    faults, kept, text = unattended(root, projects)
    assert not faults and kept == text
    # A line of the owner's that lets it back in is what is told
    path.write_text("\n".join(["!/acme", *lines]))
    faults, kept, text = unattended(root, projects)
    assert list(faults) == ["!/acme"] and kept == text


@pytest.mark.parametrize("cause", ["a folder steward cannot list", "a name no line can hold"])
def test_a_first_block_waits_for_every_checkout_and_the_cause_is_told_once(isolated_env, made, cause):
    # No later write that no person ran names a checkout the first block missed
    if cause == "a folder steward cannot list" and os.geteuid() == 0:
        pytest.skip("root lists every directory")
    projects = isolated_env / "Projects"
    root, path = initialised(projects / "app", made), projects / ".stignore"
    data, other = projects / "data", projects / "other"
    path.unlink(missing_ok=True)

    def fault(folder, there):
        if cause == "a folder steward cannot list":
            put(folder, shut=there)
        else:
            names = ("repo", "repo ") if there else ("repo ", "repo")
            (folder / names[0]).rename(folder / names[1])

    put(data / "repo" / ".git")
    put(other / "repo" / ".git")
    fault(data, True)
    said = ["sync.stuck"]
    for _ in range(2):
        syncplan._tick(root, dict(os.environ))
        assert not path.exists() and sync_events(root) == said
    # One that went away as another came is told again when it comes back
    for gone, come in ((data, other), (other, data)):
        fault(gone, False)
        fault(come, True)
        said += ["sync.cleared", "sync.stuck"]
        for _ in range(2):
            syncplan._tick(root, dict(os.environ))
            assert not path.exists() and sync_events(root) == said
    fault(data, False)
    syncplan._tick(root, dict(os.environ))
    assert ours(projects) == [*block_of("app"), "/data/repo", "/other/repo"]
    assert sync_events(root) == [*said, "sync.cleared", "sync.written"]


def test_a_save_of_the_stignore_while_steward_plans_its_block_is_kept(isolated_env, made, monkeypatch):
    projects = isolated_env / "Projects"
    root, path, plan = initialised(projects / "app", made), projects / ".stignore", syncplan.added
    path.unlink(missing_ok=True)  # the block of the `init` that made the root, where this test is its first
    saves = [b"/mine/second\n", b"/mine/first\n"]

    def saved_after(*args, **kwargs):
        found = plan(*args, **kwargs)
        if saves:
            path.write_bytes(saves.pop())
        return found

    monkeypatch.setattr(syncplan, "added", saved_after)
    unattended(root)
    assert ours(projects) == block_of("app") and path.read_bytes().endswith(b"\n/mine/second\n")


def test_the_sync_watcher_says_once_that_it_cannot_write_in_the_folder(isolated_env, made):
    # The system names the staging file, by another name each time
    projects = isolated_env / "Projects"
    root = initialised(projects / "app", made)
    (projects / ".stignore").unlink(missing_ok=True)
    projects.chmod(0o555)
    try:
        for _ in range(2):
            syncplan._tick(root, dict(os.environ))
    finally:
        projects.chmod(0o755)
    assert sync_events(root) == ["sync.stuck"]


@pytest.mark.parametrize("cause", ["project.toml", "link", "folder", "line", "markers"])
def test_the_sync_watcher_says_once_why_it_cannot_write_a_project_s_lines_until_it_can_and_adds_the_others(
    isolated_env, made, watching, cause
):
    if cause == "folder" and os.geteuid() == 0:
        pytest.skip("root lists every directory")
    projects = isolated_env / "Projects"
    root, other, path = initialised(projects / "app", made), projects / "other", projects / ".stignore"
    synced_in(other, "web")
    unattended(root)
    whole = block_of("app") + block_of("other", "web")

    def fault(there):
        if cause == "project.toml":
            synced_in(other, "web")
            if there:
                (other / "project.toml").write_text("[[repos]\n")
        elif cause == "link":
            put(other / "local", link=isolated_env if there else None)
        elif cause == "folder":
            put(projects / "data", shut=there)
        else:
            line = b"!/other/local\n" if cause == "line" else syncblock.END + b"\n"
            if there == (cause == "line"):
                path.write_bytes(line + path.read_bytes() if there else path.read_bytes() + line)
            else:
                path.write_bytes(path.read_bytes().replace(line, b""))

    said = {
        "project.toml": f"steward cannot read the repos of {other / 'project.toml'}: ",
        "link": f"{other / 'local'} is a link, and steward's block of .stignore excludes it by that path "
        "alone, so what it leads to would sync by its own; replace the link with a directory",
        "folder": f"steward cannot look at {projects / 'data'} (Permission denied), so it cannot tell what ",
        "line": f"{path} line 1, above steward's block, may let {other / 'local'} back into the sync, as ",
        "markers": f"{path} holds 1 begin and 0 end lines of steward's block, where it keeps one of each, in "
        "that order; repair those lines alone and keep every other: remove a stray one, or put back a ",
    }[cause]
    fault(True)
    put(projects / "second" / "src", link=isolated_env)  # at fault beside it, which is told too
    synced_in(projects / "second")
    synced_in(projects / "third")  # no fault of its own, so only the marker lines keep its lines out
    added = [] if cause == "markers" else block_of("third")
    for start in ("the first", "one armed again"):
        watcher = watching("sync", root)
        assert watcher.line().startswith("START sync ")
        if start == "the first":  # nothing but the marker lines' own fault is looked for past it
            lines = [watcher.line() for _ in range(1 if cause == "markers" else 2)]
            start_of = (
                f"SYNC .stignore steward cannot keep all out of the sync that its block of {path} should"
            )
            assert all(line.startswith(start_of) for line in lines)
            causes = [said] if cause == "markers" else [said, f"{projects / 'second' / 'src'} is a link, "]
            assert all(sum(f"clear the cause: {each}" in line for line in lines) == 1 for each in causes), (
                lines
            )
        watcher.quiet()
        assert ours(projects) == whole + added
        if start == "the first":
            watcher.stop()
    put(projects / "second" / "src")
    fault(False)
    soon(lambda: sync_events(root).count("sync.cleared") == len(lines), "each told cause gone")
    assert sync_events(root).count("sync.stuck") == len(lines)
    assert sorted(ours(projects)) == sorted(whole + block_of("second") + block_of("third"))
    fault(True)  # another time, so said again
    assert said in watcher.line()
    if cause == "line":  # one more above it is said alone, though it moves that one
        path.write_bytes(b"!/app/notes\n" + path.read_bytes())
        assert watcher.line().endswith("The line: !/app/notes")
        # A fault that goes and comes back beside those lines is told again, they are not, by a watcher
        # armed again in between neither
        for armed_again in (False, False, True):
            if armed_again:
                watcher.stop()
                watcher = watching("sync", root)
                assert watcher.line().startswith("START sync ")
            told = sync_events(root).count("sync.stuck") + 1
            put(projects / "second" / "src", link=isolated_env)
            assert f"clear the cause: {projects / 'second' / 'src'} is a link, " in watcher.line()
            put(projects / "second" / "src")
            # Only the two lines still stand
            soon(lambda n=told - 2: sync_events(root).count("sync.cleared") == n, "the link's cause gone")
        watcher.quiet()


def test_the_sync_watcher_of_a_root_elsewhere_acts_only_where_steward_s_markers_are(
    tmp_path, made, isolated_env
):
    root, projects = initialised(tmp_path / "project", made), isolated_env / "Projects"
    path = projects / ".stignore"
    synced_in(projects / "other", "web")
    syncplan._tick(root, dict(os.environ))
    assert not path.exists()
    path.symlink_to(tmp_path / "the owner's")  # told of it, it still starts no block in the file put there
    syncplan._tick(root, dict(os.environ))
    path.unlink()
    path.write_bytes(QUOTED)
    syncplan._tick(root, dict(os.environ))
    assert path.read_bytes() == QUOTED
    path.write_bytes(syncblock.BEGIN + b"\n" + syncblock.END + b"\n/mine\n")
    syncplan._tick(root, dict(os.environ))
    assert ours(projects) == block_of("other", "web") and path.read_bytes().endswith(b"\n/mine\n")
    assert sync_events(root) == ["sync.stuck", "sync.cleared", "sync.written"]


def test_a_write_of_the_block_never_puts_back_one_another_coordinator_brought_up_to_date(
    isolated_env, made, monkeypatch
):
    # The first is at its write, past its last look at the file, when a project appears, which the second, of
    # another root, adds
    projects = isolated_env / "Projects"
    root, other = initialised(projects / "app", made), projects / "other"
    synced_in(other)
    writes, go, replace = threading.Event(), threading.Event(), safefiles.replace

    def slow(*args, **kwargs):
        if threading.current_thread() is first:
            writes.set()
            assert go.wait(20)
        return replace(*args, **kwargs)

    monkeypatch.setattr(safefiles, "replace", slow)
    first, second = (threading.Thread(target=unattended, args=(each,)) for each in (root, other))
    first.start()
    assert writes.wait(20)
    synced_in(projects / "third", "web")
    second.start()
    second.join(0.5)  # where nothing holds it, its write is done by now, and the first's would undo it
    go.set()
    for thread in (first, second):
        thread.join(20)
    assert ours(projects) == block_of("app") + block_of("other") + block_of("third", "web")
