"""The git repositories init makes (`repositories`): the root's own, which tracks only its config, made
through nothing a lane planted and whatever the machine's git config says, with no detached maintenance in it
or in a lane's git; and each `[[repos]]` clone under `src/`, cloned from origin once and never through a
link."""

import os
import subprocess
import time

import pytest
from helpers import steward
from initfixtures import origin, snapshot
from lanefixtures import git
from systemfixtures import fed_after, write_script

from steward import config, doctor, doctorcoordinator, gitrun, lease, plainspawn, repositories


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
