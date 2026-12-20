"""The project's notes where Claude loads them (`memory`): Claude's memory path for a root, and init's link of
it to the root's `memory/`, moving what Claude kept there before whole or aside, never across a filesystem or
through a link elsewhere, and its export of the notes to the Codex root's home (`export`)."""

import errno
import json
import os
import shutil
import time
from pathlib import Path

import pytest
from helpers import steward
from initfixtures import snapshot

from steward import codexhome, events, init, project, samefile
from steward.memory import claude_memory, link_memory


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


def test_the_memory_export_holds_the_index_and_every_note_whole_and_nothing_else(project):
    # C7 (#524): a Codex root knows the project's facts as a Claude root does, from the notes in memory/: the
    # index first, then each note, whole and as its bytes. What is no note is left out: a folder init moved a
    # machine's notes aside into, a Syncthing conflict copy (doctor names both), a link, which could lead to
    # any file, and a file not named *.md.
    memory = project / "memory"
    notes = {
        "MEMORY.md": b"- [Early](1-early.md) \xe2\x80\x94 hook\n- [Fact](fact.md)\n",
        "1-early.md": b"---\nname: early\n---\n\nsorts before the index, \xff kept\n",
        "fact.md": b"---\nname: fact\n---\n\nno newline at its end",
    }
    for name, body in notes.items():
        (memory / name).write_bytes(body)
    (memory / "unmerged-host-2026-11-15").mkdir()
    (memory / "unmerged-host-2026-11-15" / "aside.md").write_text("ASIDE")
    (memory / "fact.sync-conflict-20261115-120000-ABCDEFG.md").write_text("CONFLICT")
    (project / "outside.md").write_text("OUTSIDE")
    (memory / "linked.md").symlink_to(project / "outside.md")
    (memory / "draft.txt").write_text("DRAFT")
    exported = steward("memory", "export", cwd=project)
    assert exported.returncode == 0, exported.stderr
    path = codexhome.codex_home(project, "root") / "AGENTS.md"
    assert exported.stdout == f"exported: 3 notes from {memory} to {path}\n"
    _, *sections = path.read_bytes().split(b"\n## ")
    ended = {name: body if body.endswith(b"\n") else body + b"\n" for name, body in notes.items()}
    assert sections == [name.encode() + b"\n\n" + body for name, body in ended.items()]


def test_the_memory_export_writes_the_root_s_codex_home_alone_never_the_owner_s_or_through_a_link(
    project, isolated_env
):
    # It writes only the home steward made in the root, whatever CODEX_HOME says, and replaces a link planted
    # in its file's place rather than writing through it to the owner's Codex home, which stays as it was.
    owner = isolated_env / ".codex"
    (owner / "AGENTS.md").write_text("the owner's own")
    home = codexhome.codex_home(project, "root")
    home.mkdir(parents=True)
    (home / "AGENTS.md").symlink_to(owner / "AGENTS.md")
    (project / "memory" / "fact.md").write_text("a fact")
    before = {path: path.read_bytes() for path in owner.iterdir()}
    exported = steward("memory", "export", cwd=project, env={"CODEX_HOME": str(owner)})
    assert exported.returncode == 0, exported.stderr
    assert {path: path.read_bytes() for path in owner.iterdir()} == before
    assert not (home / "AGENTS.md").is_symlink() and b"a fact" in (home / "AGENTS.md").read_bytes()
