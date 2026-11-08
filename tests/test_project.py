import contextlib
import os
import resource
import subprocess
import threading
import time

import pytest
from helpers import bounded_call, fed_after, steward

from steward import dispatch
from steward.project import ProjectError, register, registered, registry_path, resolve, stored

SOURCES = ["--project", "STEWARD_PROJECT", "cwd", "git remote"]


def make_project(path, slug=None):
    """A registered project whose repo, if any, is listed after `steward init`, as a coordinator adds it."""
    path.mkdir(parents=True)
    assert steward("init", str(path)).returncode == 0
    (path / "project.toml").write_text(f'[[repos]]\nname = "app"\nslug = "{slug}"\n' if slug else "")
    return path


def clone(path, url):
    """A lane worktree far from any project root, recognisable only by its origin remote."""
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(["git", "-C", str(path), "remote", "add", "origin", url], check=True)
    return path


@pytest.mark.parametrize("winner", SOURCES)
def test_the_first_present_source_wins(tmp_path, winner):
    """`winner` and every source below it point at different projects; `winner` decides."""
    present = SOURCES[SOURCES.index(winner) :]
    roots = {source: tmp_path / f"by-{source.strip('-').replace(' ', '-')}" for source in SOURCES}
    make_project(roots["git remote"], slug="o/app")
    cwd = clone(tmp_path / "worktree", "git@github.com:o/app.git")
    if "cwd" in present:
        make_project(roots["cwd"])
        cwd = clone(roots["cwd"] / "src" / "app", "git@github.com:o/app.git")
    flag = str(make_project(roots["--project"])) if "--project" in present else None
    environ = dict(os.environ)
    if "STEWARD_PROJECT" in present:
        environ["STEWARD_PROJECT"] = str(make_project(roots["STEWARD_PROJECT"]))

    resolution = resolve(flag, environ, cwd)
    assert (resolution.root, resolution.source) == (roots[winner], winner)


@pytest.mark.parametrize(
    "url", ["git@github.com:O/App.git", "https://github.com/o/app", "ssh://git@github.com/o/app.git"]
)
def test_a_lane_worktree_resolves_by_its_github_remote(tmp_path, url):
    root = make_project(tmp_path / "project", slug="o/app")
    assert resolve(None, os.environ, clone(tmp_path / "worktree", url)).root == root


def test_a_lane_worktree_resolves_by_its_first_github_remote_as_configured(tmp_path):
    # The owner's `insteadOf` may send GitHub's URL elsewhere (ssh.github.com:443), and a push mirror may
    # follow it: the slug is the first URL's, as configured
    root = make_project(tmp_path / "project", slug="o/app")
    worktree = clone(tmp_path / "worktree", "git@github.com:o/app.git")
    for setting in (
        ["remote", "set-url", "--add", "origin", "git@github.com:o/mirror"],
        ["config", "url.ssh://git@ssh.github.com:443/.insteadOf", "git@github.com:"],
    ):
        subprocess.run(["git", "-C", str(worktree), *setting], check=True)
    assert resolve(None, os.environ, worktree).root == root


def test_a_moved_project_resolves_at_its_new_root(tmp_path):
    old = make_project(tmp_path / "old", slug="o/app")
    new = old.rename(tmp_path / "new")
    assert steward("init", str(new)).returncode == 0
    assert resolve(None, os.environ, clone(tmp_path / "worktree", "git@github.com:o/app.git")).root == new


@pytest.mark.parametrize("source", SOURCES)
def test_a_root_that_is_not_utf8_is_refused_from_every_source(tmp_path, source):
    """A registered project moved under such a path, its registered root left as a link to it, as only a link
    brings one into projects.toml. Each source refuses it in one inert line."""
    registered = make_project(tmp_path / "project", slug="o/app")
    moved = registered.rename(tmp_path / "project\n\x1b[31m\u202e\udcff")
    registered.symlink_to(moved)
    environ = (
        {**os.environ, "STEWARD_PROJECT": str(registered)} if source == "STEWARD_PROJECT" else os.environ
    )
    cwd = moved if source == "cwd" else clone(tmp_path / "worktree", "git@github.com:o/app.git")
    with pytest.raises(ProjectError) as refused:
        resolve(str(registered) if source == "--project" else None, environ, cwd)
    assert (
        str(refused.value)
        == f"{tmp_path}/project\\n\\x1b[31m\\u202e\\xff is not UTF-8, as a project root must be"
    )


def test_a_registered_utf8_root_is_found_under_an_ascii_locale(tmp_path):
    """A root projects.toml holds as UTF-8 text, found by a clone's remote in the C locale with UTF-8 mode
    off, which reads a path as ASCII: the command runs on that root, as under a UTF-8 locale."""
    make_project(tmp_path / "café", slug="o/app")
    worktree = clone(tmp_path / "worktree", "git@github.com:o/app.git")
    result = steward("log", "--json", cwd=worktree, env={"LC_ALL": "C", "PYTHONUTF8": "0"})
    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
    assert (tmp_path / "café" / "local" / "cache").exists()


def test_a_source_that_names_no_project_fails_instead_of_falling_through(tmp_path):
    root = make_project(tmp_path / "project")
    with pytest.raises(ProjectError, match="STEWARD_PROJECT names"):
        resolve(None, {**os.environ, "STEWARD_PROJECT": str(tmp_path / "typo")}, root)


def test_a_remote_registered_by_two_projects_resolves_only_by_its_clone_even_with_an_invalid_config(tmp_path):
    make_project(tmp_path / "one", slug="o/app")
    two = make_project(tmp_path / "two", slug="o/app")
    (two / "project.toml").write_text('timezone = "Mars/Base"\n' + (two / "project.toml").read_text())
    with pytest.raises(ProjectError, match="pass --project"):
        resolve(None, os.environ, clone(tmp_path / "worktree", "git@github.com:o/app.git"))

    # An Orca worker's worktree, made from one project's clone, carries no STEWARD_PROJECT.
    source = clone(two / "src" / "app", "git@github.com:o/app.git")
    subprocess.run(
        [
            "git",
            "-C",
            str(source),
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@t",
            "commit",
            "-qm",
            "base",
            "--allow-empty",
        ],
        check=True,
    )
    worktree = tmp_path / "lane"
    subprocess.run(["git", "-C", str(source), "worktree", "add", "-q", str(worktree)], check=True)
    resolved = resolve(None, os.environ, worktree)
    assert (resolved.root, resolved.source) == (two, "git remote")
    result = steward("now", cwd=worktree)  # the project's own command names its config error
    assert result.returncode == 1
    assert "timezone is not a known time zone" in result.stderr


@pytest.mark.folding
def test_a_root_an_earlier_steward_registered_in_another_case_stays_one_root(tmp_path, folding):
    # An earlier steward registered each root in the case it was given, so one root twice when given in two.
    # An init in the disk's case registers it no third time, and a clone outside the root resolves by its
    # remote to that one root, named as the disk's listings hold it, as git and Orca are handed it (#228).
    root = make_project(tmp_path / "project", slug="o/app")
    legacy = [tmp_path / "PROJECT", tmp_path / "Project"]
    registry_path(os.environ).write_text("".join(f'[[projects]]\nroot = "{path}"\n' for path in legacy))
    again = steward("init", str(root))
    assert again.returncode == 0 and again.stdout.startswith(f"ok: {root} is registered\n"), again.stdout
    assert registered(os.environ) == legacy
    assert resolve(None, os.environ, clone(tmp_path / "worktree", "git@github.com:o/app.git")).root == root


@pytest.mark.skipif(os.geteuid() == 0, reason="root stats past every mode")
def test_a_registered_root_steward_cannot_stat_is_not_the_root_an_init_registers(tmp_path):
    # The registry holds other projects' roots: one below a directory at mode 000, or on a dead mount, is not
    # this root (`events.names`), so it never stops this project's init, where `events.same` raised (#421).
    other, root = tmp_path / "hidden" / "other", tmp_path / "project"
    other.mkdir(parents=True)
    root.mkdir()
    registry_path(os.environ).parent.mkdir(parents=True, exist_ok=True)
    registry_path(os.environ).write_text(f'[[projects]]\nroot = "{other}"\n')
    other.parent.chmod(0)
    try:
        assert register(root, os.environ)
    finally:
        other.parent.chmod(0o755)
    assert registered(os.environ) == [other, root]


@pytest.mark.folding
def test_a_root_given_in_any_case_is_handed_on_in_the_names_its_directories_hold(tmp_path, folding):
    # Git, Orca and tmux are handed the root as text, so one root gives one text whatever case it was looked
    # up in, run after run: the names the listings hold, never the lookup's, which a casefold ext4's getcwd
    # follows (#228). A name below the deepest directory that exists stays as given.
    (tmp_path / "Parent" / "Project").mkdir(parents=True)
    for given in ("parent/project", "PARENT/PROJECT", "Parent/Project"):
        assert stored(tmp_path / given) == tmp_path / "Parent" / "Project"
    assert stored(tmp_path / "PARENT" / "New") == tmp_path / "Parent" / "New"


def test_a_fifo_a_lane_names_in_a_clones_config_never_blocks_resolution(tmp_path, monkeypatch):
    # A lane may write its repository's config, and include a FIFO it made there: resolving a project from a
    # checkout of that repository refuses in one line once its bound passes, never blocked reading it (#141).
    make_project(tmp_path / "one", slug="o/app")
    worktree = clone(tmp_path / "worktree", "git@github.com:o/app.git")
    fifo = tmp_path / "fifo"
    subprocess.run(["git", "-C", str(worktree), "config", "include.path", str(fifo)], check=True)
    os.mkfifo(fifo)
    monkeypatch.setattr(dispatch, "GIT_WAIT", 1)
    began = time.monotonic()
    with fed_after(fifo, 10), pytest.raises(ProjectError, match="gave no answer in 1 s"):
        resolve(None, os.environ, worktree)
    assert time.monotonic() - began < 10


def test_a_value_a_lane_feeds_a_clones_config_is_read_within_the_heap_bound(tmp_path):
    # A lane-written `include.path` may name a FIFO that feeds one value without end: the git that reads the
    # origin remote takes at most the heap bound of every git of steward's, past which it fails (#216), so the
    # project resolves by no remote, in one line, rather than that git taking the host's memory.
    make_project(tmp_path / "one", slug="o/app")
    worktree = clone(tmp_path / "worktree", "git@github.com:o/app.git")
    fifo = tmp_path / "fifo"
    subprocess.run(["git", "-C", str(worktree), "config", "include.path", str(fifo)], check=True)
    os.mkfifo(fifo)

    def feed():  # twice the bound, yet an end, so a git without the bound reads it whole and resolves
        with contextlib.suppress(BrokenPipeError), open(fifo, "wb", buffering=0) as file:
            file.write(b"[a]\n\tb = ")
            for _ in range(128):
                file.write(b"x" * (1 << 20))
            file.write(b"\n")

    feeder = threading.Thread(target=feed, daemon=True)
    feeder.start()
    refused = bounded_call("project.resolve(None, os.environ, Path(sys.argv[1]))", worktree)
    assert refused.startswith("ProjectError: ") and "no GitHub origin remote here" in refused, refused
    assert "\n" not in refused
    feeder.join(10)
    if hung := feeder.is_alive():  # still in its open, as git never read the config: a reader frees it
        os.close(os.open(fifo, os.O_RDONLY | os.O_NONBLOCK))
        feeder.join(10)
    assert not hung, "git never opened the config's FIFO: the feeder still waited after 10 s"


def test_a_git_resolution_cannot_set_up_refuses_in_one_line(tmp_path, monkeypatch):
    # Steward sets each git's heap bound on itself just before the git starts (`dispatch.bounded`): a failure
    # there other than a host's refusal, as a MemoryError, refuses the resolution's git in one line, never a
    # traceback, and the git never starts (#216).
    def failing(which, limits):
        raise MemoryError

    worktree = clone(tmp_path / "worktree", "git@github.com:o/app.git")
    monkeypatch.setattr(resource, "setrlimit", failing)
    with pytest.raises(ProjectError) as refused:
        resolve(None, os.environ, worktree)
    assert str(refused.value) == (
        f"git config -z --get-all remote.origin.url could not be set up in {worktree}: "
        "its heap bound could not be set (MemoryError)"
    )


@pytest.mark.parametrize(
    "text",
    [b"\xff\xfe", b"repos = [", b"repos = 3", b"repos = [3]", b"[[repos]]\nslug = 3\n"],
    ids=["not-utf-8", "not-toml", "repos-not-a-list", "repo-not-a-table", "slug-not-a-string"],
)
def test_a_registered_project_whose_config_names_no_slug_never_breaks_another_projects_resolution(
    tmp_path, text
):
    root = make_project(tmp_path / "project", slug="o/app")
    (make_project(tmp_path / "other") / "project.toml").write_bytes(text)
    assert resolve(None, os.environ, clone(tmp_path / "worktree", "git@github.com:o/app.git")).root == root


def test_an_undecodable_registry_is_reported_not_a_traceback(tmp_path):
    registry_path(os.environ).parent.mkdir(parents=True)
    registry_path(os.environ).write_bytes(b"\xff\xfe")
    with pytest.raises(ProjectError, match=r"projects\.toml: "):
        resolve(None, os.environ, clone(tmp_path / "worktree", "git@github.com:o/app.git"))


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads past every mode")
@pytest.mark.parametrize("cause", ["its shape", "a mode"])
def test_a_registry_steward_cannot_use_gives_the_step_that_lists_every_root_where_a_rewrite_clears_it(cause):
    # The registry's own remedy, which every reader gives (#421): a shape steward never writes is corrected to
    # list every root; a mode keeps the system's words, as the owner's bits back clear it and no rewrite does.
    path = registry_path(os.environ)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("[[projects]]\npath = '/x'\n" if cause == "its shape" else "")
    path.chmod(0o644 if cause == "its shape" else 0)
    try:
        with pytest.raises(ProjectError) as refused:
            registered(os.environ)
    finally:
        path.chmod(0o644)
    assert str(refused.value) == (
        f"{path}: not a list of [[projects]] tables, each with a root path; correct it, so it lists each "
        "project's root as `steward init` writes it"
        if cause == "its shape"
        else f"{path}: [Errno 13] Permission denied: '{path}'"
    )
