import errno
import json
import os

import pytest
from helpers import steward
from systemfixtures import chained
from test_events import log_lines

from steward import environment, lanerecord, orcacoordinator, samefile
from steward.project import ProjectError, Resolution, resolve


@pytest.mark.parametrize("linked", [False, True], ids=["local", "symlinked local"])
@pytest.mark.parametrize(
    ("where", "actor"),
    [
        ("root", "root"),
        ("src", "root"),
        ("worktree", "lane:lane_01W"),
        ("local", None),
        ("root, from an Orca lane", "lane:lane_01W"),
    ],
)
def test_a_note_credits_who_runs_it_by_real_path(project, tmp_path, linked, where, actor):
    # Only a lane is under local/, so a note there in no live lane's worktree is refused, never root's; the
    # lookup compares real paths, so a symlinked local/ does not lose the lane, nor an Orca lane that cds to
    # the root, whose ORCA_WORKTREE_ID names its worktree by the real path git records.
    if linked:  # the owner moved it elsewhere
        (project / "local").rename(tmp_path / "elsewhere")
        (project / "local").symlink_to(tmp_path / "elsewhere")
    worktree = project / "local" / "worktrees" / "lane_01W"  # as `lane start` records it, through local/
    (worktree / "src").mkdir(parents=True)
    (project / "src").mkdir(exist_ok=True)
    lanerecord.write_record(
        project, "lane_01W", {"backend": "plain", "kind": "author", "worktree": str(worktree)}
    )
    cwd = {
        "root": project,
        "src": project / "src",
        "worktree": worktree / "src",
        "local": worktree.parent,
        "root, from an Orca lane": project,
    }[where]
    env = {"ORCA_WORKTREE_ID": f"repo::{os.path.realpath(worktree)}"} if "Orca" in where else {}
    noted = steward("note", "who wrote this", "--project", str(project), cwd=cwd, env=env)
    assert noted.returncode == (0 if actor else 1), noted.stderr
    noters = [event["actor"] for event in log_lines(project) if event["kind"] == "note"]
    assert noters == ([actor] if actor else []), noted.stderr


@pytest.mark.parametrize("looping", ["local", "worktree", "local chain", "worktree chain"])
def test_a_symlink_loop_or_chain_leaves_the_coordinator_its_role(project, tmp_path, looping):
    # Python 3.11's Path.resolve() raises on a loop, and its `realpath` on a chain of links past the recursion
    # limit (#222), which killed doctor and refused every coordinator write. A write past a local/ no path
    # reaches refuses in one line, as the host id is there.
    if looping.startswith("local"):  # the owner's local/ moved elsewhere
        (project / "local").rename(tmp_path / "elsewhere")
    else:
        (tmp_path / "elsewhere").mkdir()
    if looping == "local":
        (project / "local").symlink_to("local")
    elif looping == "local chain":
        (project / "local").symlink_to(chained(tmp_path, tmp_path / "elsewhere"))
    else:
        worktree = project / "local" / "worktrees" / "lane_01W"
        worktree.parent.mkdir(parents=True)
        worktree.symlink_to(chained(tmp_path, tmp_path / "elsewhere") if "chain" in looping else worktree)
        lanerecord.write_record(
            project, "lane_01W", {"backend": "plain", "kind": "author", "worktree": str(worktree)}
        )
    doctor = steward("doctor", "--json", cwd=project)
    assert json.loads(doctor.stdout)["role"] == "coordinator", doctor.stderr
    pinned = steward("pin", "x", cwd=project)
    if looping.startswith("local"):  # which holds the host id (#392): no event is written without it
        loop = f"[Errno {errno.ELOOP}] {os.strerror(errno.ELOOP)}: '{project / 'local'}'"
        assert (pinned.returncode, pinned.stderr) == (1, f"steward pin: {loop}\n")
    else:
        assert pinned.returncode == 0, pinned.stderr


@pytest.mark.parametrize(
    "reader", ["role", "in_terminal", "coordinator", "STEWARD_PROJECT", ".. past a chain", "registry"]
)
def test_a_path_through_a_chain_of_links_names_nothing_and_never_raises(project, tmp_path, reader):
    # Each path the environment or the registry names resolves past a chain of links that Python 3.11's
    # `realpath` recurses through and raises on (#222): such a chain names no lane, terminal, coordinator or
    # project, and every command goes on, or refuses in one line.
    (tmp_path / "elsewhere").mkdir()
    chain = chained(tmp_path, tmp_path / "elsewhere")
    named = {"ORCA_TERMINAL_HANDLE": "term", "ORCA_PANE_KEY": "pane", "ORCA_WORKTREE_ID": f"repo::{chain}"}
    if reader == "role":
        lane = {"ORCA_WORKTREE_ID": f"repo::{chain / 'lane_01W'}"}
        assert environment.role(lane, project, project, {})[0] == "coordinator"
    elif reader == "in_terminal":
        terminal, why = orcacoordinator.in_terminal(named, project)
        assert not terminal and why[0] == f"ORCA_* are not for {project}; they name ", why
    elif reader == "coordinator":
        root, why = orcacoordinator.coordinator(named)
        assert root is None and why[-1] == ", which is no project root", why
    elif reader == "STEWARD_PROJECT":
        with pytest.raises(ProjectError, match=r"which has no project\.toml"):
            resolve(None, {"STEWARD_PROJECT": str(chain)}, project)
    elif reader == ".. past a chain":  # names nothing either, never the root its `..` spells as text
        beside = tmp_path / "beside"
        (beside / ".git").mkdir(parents=True)
        (beside / "project.toml").touch()
        (tmp_path / "file").touch()  # where Python 3.14's `realpath`, which follows the chain, ends: no root
        past = chained(beside, tmp_path / "file" / "end") / ".."
        initialised = steward("init", str(past.relative_to(tmp_path)), cwd=tmp_path)
        assert initialised.returncode == 1, initialised.stderr
        assert initialised.stderr.startswith("steward init: ") and initialised.stderr.count("\n") == 1
        root, why = orcacoordinator.coordinator({**named, "ORCA_WORKTREE_ID": f"repo::{past}"})
        assert root is None and why[-1] == ", which is no project root", why
    else:
        assert Resolution(chain, "git remote").root == chain


@pytest.mark.parametrize("path", ["/abs/path", "rel/path"])
def test_a_path_past_a_chain_from_a_removed_cwd_names_nothing_and_never_raises(tmp_path, monkeypatch, path):
    # Python 3.11's `realpath` past a chain of links (#222), from a cwd that was removed (#247): an absolute
    # path comes back as it is, as `realpath`, which reads no cwd for it, gives it; a relative one names
    # nothing. On `orcacoordinator.coordinator`'s and `in_terminal`'s every call, so none dies in a traceback.
    def recursing(_):
        raise RecursionError

    monkeypatch.setattr(os.path, "realpath", recursing)
    (tmp_path / "gone").mkdir()
    monkeypatch.chdir(tmp_path / "gone")
    (tmp_path / "gone").rmdir()
    real = samefile.real(path)
    assert real == path and not os.path.lexists(real)


def test_a_paths_identity_follows_a_link_swapped_on_its_way_since_the_last_look(tmp_path):
    """`same` and `within` judge a path by the file its links lead to at each call, never by what they led to
    before: a lane swaps the link it planted on the way between two of steward's checks (#416)."""
    for name in ("a", "b"):
        (tmp_path / name / "x").mkdir(parents=True)
    via = tmp_path / "via"
    via.symlink_to(tmp_path / "a")
    assert samefile.same(via / "x", tmp_path / "a" / "x") and samefile.within(via / "x", tmp_path / "a")
    swapped = tmp_path / "swapped"
    swapped.symlink_to(tmp_path / "b")
    swapped.replace(via)
    assert samefile.same(via, tmp_path / "b") and samefile.same(via / "x", tmp_path / "b" / "x")
    assert not samefile.same(via / "x", tmp_path / "a" / "x") and not samefile.within(
        via / "x", tmp_path / "a"
    )
    # a name not made yet, below the file it leads to
    assert samefile.same(via / "new", tmp_path / "b" / "new")
    assert not samefile.same(via / "new", tmp_path / "a" / "new")
