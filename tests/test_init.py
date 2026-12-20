"""`steward init` as a whole: the layout it makes and a second run that changes nothing, a run killed part
way, a root inside a git working tree, a link at a name of its layout, a locale that reads paths as ASCII, a
root named in another case, and two inits at once."""

import concurrent.futures
import contextlib
import os
import shutil
import threading

import pytest
from helpers import steward
from initfixtures import snapshot
from lanefixtures import GIT_ENV, git
from systemfixtures import write_script

from steward import init, project
from steward.project import registered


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


def test_init_makes_its_directories_through_no_link_and_leaves_a_link_at_their_names(tmp_path):
    # Init makes the layout on every run, so a root that synced in gets it: a `rules` link to shared rules
    # not cloned here yet is left as it is, where the head failed init on it with a bare EEXIST, and a
    # `state` link a lane planted refuses, where the head made log/ and blobs/ in its target (#208, #227).
    root, outside = tmp_path / "project", tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    (root / "project.toml").write_text(init.skeleton())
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
