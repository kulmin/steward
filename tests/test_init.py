import json
import os
import subprocess

import pytest
from helpers import ORCA_FAKES, steward, write_script

from steward import syncthing
from steward.project import registered


def snapshot(*roots):
    """Every file and directory under `roots` with its content and mtime, to prove a run changed nothing."""
    state = {}
    for root in roots:
        for path in [root, *root.rglob("*")] if root.exists() else []:
            state[path] = (path.stat().st_mtime_ns, path.read_bytes() if path.is_file() else None)
    return state


def test_init_creates_the_layout_and_a_second_run_changes_nothing(tmp_path, isolated_env):
    root = tmp_path / "project"
    root.mkdir()
    assert steward("init", str(root)).returncode == 0
    assert sorted(str(path.relative_to(root)) for path in root.rglob("*")) == [
        "project.toml",
        "rules",
        "state",
        "state/blobs",
        "state/log",
    ]
    assert registered(os.environ) == [root]

    before = snapshot(root, isolated_env / ".config")
    assert steward("init", cwd=root).returncode == 0
    assert snapshot(root, isolated_env / ".config") == before


def test_init_refuses_inside_a_git_working_tree(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path / "repo")], check=True)
    target = tmp_path / "repo" / "sub"
    result = steward("init", str(target))
    assert result.returncode == 1
    assert "git working tree" in result.stderr
    assert not target.exists()
    assert registered(os.environ) == []


def test_init_waits_for_the_first_sync_then_registers_what_arrives(tmp_path):
    (tmp_path / ".stfolder").mkdir()
    root = tmp_path / "project"
    root.mkdir()
    result = steward("init", str(root))
    assert result.returncode == 1
    assert "first sync" in result.stderr
    assert list(root.iterdir()) == []
    assert registered(os.environ) == []

    # The other machine's project.toml arrives by sync; init now only registers it.
    (root / "project.toml").write_text('[[repos]]\nname = "app"\nslug = "o/app"\n')
    assert steward("init", str(root)).returncode == 0
    assert registered(os.environ) == [root]
    assert list(root.iterdir()) == [root / "project.toml"]


def test_init_writes_a_skeleton_in_a_path_its_syncthing_folder_ignores(tmp_path):
    # This host's case: the home folder syncs but its .stignore excludes /Projects.
    (tmp_path / ".stfolder").mkdir()
    (tmp_path / ".stignore").write_text("// comment\n(?d)/.cache\n/Projects\n!/.claude/settings.json\n")
    root = tmp_path / "Projects" / "steward"
    assert steward("init", str(root)).returncode == 0
    assert (root / "project.toml").is_file()


@pytest.mark.parametrize(
    ("stignore", "synced"),
    [
        (None, True),
        ("/Projects\n", False),
        ("(?d)(?i)/projects/\n", False),
        ("Projects\n", False),
        ("/Projects/steward/state\n", True),
        ("/Proj*\n", True),
        ("/Projects\n!/Projects/steward/memory\n", True),
        ("/Projects\n!*.md\n", True),
        ("/Projects\n(?i)!/projects/steward/project.toml\n", True),
        ("/Projects\n# caf\xe9\n", True),
        ("#include more\n/Projects\n", True),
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
        "undecodable",
        "include-file-unread",
    ],
)
def test_synced_unless_the_stignore_provably_excludes_the_path(tmp_path, stignore, synced):
    (tmp_path / ".stfolder").mkdir()
    if stignore is not None:
        # Latin-1 leaves ASCII as is and makes the `undecodable` case invalid UTF-8.
        (tmp_path / ".stignore").write_text(stignore, encoding="latin-1")
    assert syncthing.synced(tmp_path / "Projects" / "steward") is synced


def test_init_registers_each_clone_orca_lacks_and_needs_no_orca(tmp_path, fake_bin, monkeypatch):
    root = tmp_path / "project"
    root.mkdir()
    repos = "".join(f'[[repos]]\nname = "{name}"\nslug = "o/{name}"\n\n' for name in ("app", "lib", "docs"))
    (root / "project.toml").write_text(repos)
    for name in ("app", "lib"):  # docs is not cloned on this machine
        subprocess.run(["git", "init", "-q", str(root / "src" / name)], check=True)
    assert steward("init", str(root)).returncode == 0  # Orca does not answer

    write_script(fake_bin / "orca-ide", ORCA_FAKES["stateful"])
    monkeypatch.setenv("FAKE_ORCA_STATE", str(tmp_path / "orca"))
    monkeypatch.setenv("FAKE_ORCA_REPOS", json.dumps({"lib": str(root / "src" / "lib")}))
    for _ in range(2):
        result = steward("init", str(root))
        assert result.returncode == 0, result.stderr
    lines = (tmp_path / "orca" / "calls.jsonl").read_text().splitlines()
    calls = [json.loads(line)["argv"] for line in lines]
    assert [argv[3] for argv in calls if argv[:2] == ["repo", "add"]] == [str(root / "src" / "app")]
