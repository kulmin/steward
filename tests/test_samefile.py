import errno
import json
import os
import subprocess
import sys

import pytest
from helpers import CHECKOUT, TIMEOUT, steward
from systemfixtures import chained, needs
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


@pytest.mark.parametrize("where", ["a lane's worktree", "local", "src"])
def test_a_cwd_deeper_than_the_system_opens_is_still_below_its_directories(project, monkeypatch, where):
    # A process gets there one step at a time. Its lane was then taken for root, wrote notes as root and
    # ran its `init`, and the root's coordinator was taken for nobody (#853).
    top = project / ("src" if where == "src" else "local/worktrees/lane_01W")
    top.mkdir(parents=True, exist_ok=True)
    if where == "a lane's worktree":
        lanerecord.write_record(
            project, "lane_01W", {"backend": "plain", "kind": "author", "worktree": str(top)}
        )
    up = os.path.relpath(project, top)
    monkeypatch.chdir(top)
    while len(os.getcwd()) <= samefile.PATH_MAX:
        os.mkdir("d" * 200)
        os.chdir("d" * 200)
        up = os.path.join("..", up)
    role, actor = {
        "a lane's worktree": ("lane", "lane:lane_01W"),
        "local": ("unknown", None),
        "src": ("coordinator", "root"),
    }[where]
    for named in (str(project), up):
        doctor = steward("doctor", "--json", "--project", named)
        assert json.loads(doctor.stdout)["role"] == role, doctor.stderr
        noted = steward("note", "who wrote this", "--project", named)
        assert noted.returncode == (0 if actor else 1), noted.stderr
        assert (steward("init", named).returncode == 0) is (role != "lane")
    noters = [event["actor"] for event in log_lines(project) if event["kind"] == "note"]
    assert noters == ([actor] * 2 if actor else [])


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


# A Python that takes 400 MB and 10 s of CPU at most, with a path of `size` bytes and `shape` in `long`
LIMITED_CALL = """
import os, resource, sys
from pathlib import Path
from steward import linkcheck, move, resumecode, samefile
resource.setrlimit(resource.RLIMIT_AS, (400_000_000, 400_000_000))
resource.setrlimit(resource.RLIMIT_CPU, (10, 10))
root, part, size = Path(sys.argv[1]), sys.argv[2], int(sys.argv[3])
long, environ = "/" + part * (size // len(part)), dict(os.environ)
"""
COMPARED = """
assert samefile.same(long, long) and not samefile.same(long, root) and samefile.real(long)
assert samefile.within(long, "/") is (size < samefile.PATH_MAX)
assert not samefile.within(long, root) and not samefile.within(root, long)
assert not samefile.same(long, long + "b") and samefile.cwd_within(long, "/")
"""
FOLLOWED = """
for key in ("worktree", "resolved", "source"):
    tree = str(root / "local" / "worktrees" / "lane_01W")
    source = str(root / "src" / "app")
    launch = {"repo": "app", "worktree": tree, "resolved": tree, "source": source, key: long}
    assert " leads elsewhere than to " in linkcheck.followed(launch)[0], key
"""
MOVING = """
registry = Path(environ["XDG_CONFIG_HOME"], "steward", "projects.toml")
registry.parent.mkdir(parents=True, exist_ok=True)
registry.write_text(f'[[projects]]\\nroot = "{long}"\\n')
assert move._moving(root, environ) is None
"""
MOVED = """
(root / "local" / move.MOVED).write_text(long)
assert resumecode.stale_virtualenvs(root, root / "src") is False
"""
LEFT = """
from steward import dispatch, doctorlanes, process
top = dispatch.worktrees_dir(root)
top.mkdir(parents=True, exist_ok=True)
(top / "l").symlink_to("l/a")  # leads through itself, where a lane's deleted worktree was
gone = dict.fromkeys(range(4), f"{top}{long} (deleted)") | {4: f"{top}/l/a (deleted)"}
process.cwds = lambda: gone | dict.fromkeys(range(5, 10), long)
process.usage = lambda folders: dict.fromkeys(folders, ("01:02", 1, "node"))
assert [line[-1] for line in doctorlanes.left_processes(root, {})] == [f"{top}/a"] * 4 + [f"{top}/l"]
"""
WRITTEN = """
from steward import owngit
assert owngit.lane_written([root], Path(f"{root}/state{long}"))
assert not owngit.lane_written([root], Path(long))
"""


@pytest.mark.parametrize(
    ("call", "part", "size"),
    [
        (COMPARED, "a/", 4000),
        (COMPARED, "a/", 40_000),
        (COMPARED, "a/", 60_000_000),
        (COMPARED, "a", 60_000_000),
        (FOLLOWED, "a/", 1_000_000),
        (MOVING, "a/", 1_000_000),
        (MOVED, "a/", 10_000_000),
        (LEFT, "a/", 3600),
        (WRITTEN, "a/", 3600),
    ],
    ids=[
        "4 KB",
        "40 KB",
        "60 MB",
        "60 MB, one name",
        "in a launch record",
        "in the registry",
        "in local/moved-from",
        "of a process's deleted directory",
        "of a git config",
    ],
)
def test_a_path_of_any_length_takes_little_memory_and_names_nothing(project, call, part, size):
    # A lane, or anything else on the host, may write a path of any length where steward reads one: each walk
    # over it once took memory by the square of its length, 1.9 GB at 40 KB, and the host with it (#853). One
    # the system could open, at 4 KB, took 26 s, and doctor 12 s for each process in one, as it walked each
    # parent from the top, and the check of a git config over 50 s (#862).
    needs("a heap bound")
    child = subprocess.run(
        [sys.executable, "-c", LIMITED_CALL + call, project, part, str(size)],
        capture_output=True,
        text=True,
        cwd=CHECKOUT,
        timeout=TIMEOUT,
    )
    assert child.returncode == 0, child.stderr[-1000:]


@pytest.mark.parametrize("platform", ["this system", "darwin"])
def test_a_path_near_the_longest_the_system_opens_compares_by_its_file(tmp_path, monkeypatch, platform):
    # macOS opens a path up to 1,024 bytes, and its /tmp leads into /private, so a path it takes may have a
    # real one longer than it takes: that one still counts as below the directory its link leads to (#853).
    if platform == "darwin":
        monkeypatch.setattr(samefile, "PATH_MAX", 1024)
        for name in ("stat", "lstat"):
            look = getattr(os, name)

            def looked(path, *args, look=look, **kwargs):
                if isinstance(path, (str, bytes, os.PathLike)) and len(os.fsencode(path)) >= 1024:
                    raise OSError(errno.ENAMETOOLONG, os.strerror(errno.ENAMETOOLONG), path)
                return look(path, *args, **kwargs)

            monkeypatch.setattr(os, name, looked)
    held = tmp_path / "private" / "tmp"
    held.mkdir(parents=True)
    for link in ("tmp", "var"):
        (tmp_path / link).symlink_to(held)

    def longest(top):
        """A path below `top` of the most bytes the system opens, in names of 100 bytes and a last one."""
        left = samefile.PATH_MAX - 1 - len(os.fsencode(top))
        names = ["d" * 100] * ((left - 2) // 101)
        return top.joinpath(*names, "e" * (left - 1 - 101 * len(names)))

    made = longest(held)
    made.mkdir(parents=True)
    linked = tmp_path / "tmp" / made.relative_to(held)
    assert len(os.fsencode(made)) == samefile.PATH_MAX - 1
    assert samefile.same(linked, made) and samefile.real(linked) == str(made)
    assert samefile.within(made, tmp_path / "var") and samefile.within(linked, held)
    beyond = longest(tmp_path / "tmp")  # not made, and its real path is longer than the system opens
    other = tmp_path / "var" / beyond.relative_to(tmp_path / "tmp")
    assert len(os.path.realpath(beyond)) > samefile.PATH_MAX
    assert samefile.same(beyond, other) and not samefile.same(beyond, linked)
    assert samefile.within(beyond, held) and samefile.within(beyond, other.parent)
