"""A `.stignore` as steward reads it (`ignorefile`): a path synced unless the file provably excludes it, and
a line with a slash at its end, which keeps out all below its path (#674)."""

import pytest

from steward import ignorefile, syncblock, syncplan, syncshare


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
