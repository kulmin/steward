"""`steward watch sync` (#669): the block alone, kept up to date while a root coordinates here, each cause it
cannot write past told once until it clears, and nothing started where steward's markers are not."""

import contextlib
import os

import pytest
from helpers import soon
from initfixtures import QUOTED, block_of, ours, put, synced_in, unattended
from rootfixtures import initialised

from steward import cache, syncblock, syncplan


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
