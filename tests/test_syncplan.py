"""Steward's block of `~/Projects/.stignore` as a person's init plans it and as a write no person ran adds to
it (`syncplan`): each project's own lines kept while its path is on this disk, what a write leaves out told,
and a save of the owner's or another coordinator's write never undone."""

import os
import re
import shutil
import threading
from pathlib import PurePosixPath

import pytest
from initfixtures import QUOTED, block_of, ours, put, synced_in, unattended
from rootfixtures import initialised
from systemfixtures import folds

from steward import config, doctorsetup, init, refusals, safefiles, syncblock, syncplan


def recased(at, name):
    """Rename `at` to `name`, its own in another case, by a step between, as Linux renames nothing between two
    names of one directory."""
    at.rename(at.with_name("step")).rename(at.with_name(name))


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


@pytest.mark.folding
def test_a_project_renamed_in_case_only_has_its_lines_in_the_new_spelling_alone(
    isolated_env, made, shared, capsys, folding
):
    # A disk that folds case, as a Mac's, still opens the old name, so each old line stayed beside its new one
    # (#894). A delisted repo's clone, which no new line names, stays out of the sync by its new path, and so
    # does the `local` of a project that is gone, itself renamed, at each later init too.
    projects = isolated_env / "Projects"
    root, other = initialised(projects / "app", made), projects / "other"
    put(other / "src" / "old")
    put(other / "local")
    synced_in(other, "old")
    put(projects / "gone" / "local")
    synced_in(projects / "gone")
    assert init.init(root, dict(os.environ)) == 0
    synced_in(other)
    recased(other, "Other")
    (projects / "gone" / "project.toml").unlink()
    recased(projects / "gone" / "local", "Local")
    capsys.readouterr()
    kept = ["/Other/src/old", "/gone/Local"]
    for _ in range(2):
        assert init.init(root, dict(os.environ)) == 0
        assert sorted(ours(projects)) == sorted([*block_of("app"), *block_of("Other"), *kept])
    assert "still on this disk" not in capsys.readouterr().out


@pytest.mark.folding
def test_a_live_project_s_folder_in_another_case_has_one_line_that_every_later_look_agrees_with(
    isolated_env, made, shared, folding
):
    # Its lines were made in project.toml's spelling, those the block had in the disk's: two for one clone
    projects = isolated_env / "Projects"
    root, other = initialised(projects / "app", made), projects / "other"
    put(other / "Src" / "Web")
    put(other / "Local")
    synced_in(other, "web")
    lines = ["/.git", "/.git.partial", "/Src/Web", "/Src/.web.clone", "/Local"]
    for _ in range(2):
        assert init.init(root, dict(os.environ)) == 0
        syncplan.keep_out(other, config.load(other), os.environ)  # as `lane start` there does
        assert ours(projects) == [*block_of("app"), *(f"/other{line}" for line in lines)]
        assert doctorsetup.sync(root, dict(os.environ)) == []
    # A handoff asks nothing of the clone, which does not sync
    assert PurePosixPath("Src", "Web") in syncblock.unlisted(other, os.environ)


@pytest.mark.folding
def test_doctor_fails_on_a_line_in_an_old_spelling_only_where_it_keeps_out_what_is_to_sync(
    isolated_env, made, shared, capsys, folding
):
    projects = isolated_env / "Projects"
    root, team = initialised(projects / "app", made), projects / "acme" / "team"
    for project in (projects / "other", team):
        put(project / "local")
        synced_in(project)
    assert init.init(root, dict(os.environ)) == 0
    # The write no person ran adds the lines in the new spelling and leaves the old ones, which hide no more
    recased(projects / "other", "Other")
    unattended(root)
    assert {"/other/local", "/Other/local"} <= set(ours(projects))
    assert doctorsetup.sync(root, dict(os.environ)) == []
    # What was a project is reference code of the one around it now, which a Mac's old line still keeps here
    (team / "project.toml").unlink()
    recased(team, "Team")
    synced_in(team.parent)
    unattended(root)
    [(said,)] = doctorsetup.sync(root, dict(os.environ))
    assert "lacks steward's block as steward writes it now" in said
    capsys.readouterr()
    assert init.init(root, dict(os.environ)) == 0
    assert "/acme/team/local, which is still on this disk and syncs from now on" in capsys.readouterr().out
    assert doctorsetup.sync(root, dict(os.environ)) == []


@pytest.mark.folding  # no `folding` fixture: it holds on any disk, and CI's casefold step runs it too
def test_a_folder_that_differs_in_case_from_a_project_s_src_is_that_one_only_where_the_disk_folds_case(
    isolated_env, made, shared, capsys, tmp_path
):
    projects = isolated_env / "Projects"
    root, inner = initialised(projects / "app", made), projects / "foo" / "Src"
    put(inner / "local")
    synced_in(inner)
    assert init.init(root, dict(os.environ)) == 0
    (inner / "project.toml").unlink()
    synced_in(projects / "foo")
    capsys.readouterr()
    assert init.init(root, dict(os.environ)) == 0
    one = folds(tmp_path)  # so `foo/Src/local` is a clone of foo's own, no longer listed
    syncs = "/foo/Src/local, which is still on this disk and syncs from now on" in capsys.readouterr().out
    assert ("/foo/Src/local" in ours(projects), syncs) == (one, not one)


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
