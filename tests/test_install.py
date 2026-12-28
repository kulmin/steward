import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from helpers import TIMEOUT
from systemfixtures import write_script

from steward import __version__, dispatch, init, syncblock, syncplan

CHECKOUT = Path(__file__).resolve().parent.parent
LAUNCHER = CHECKOUT / "bin" / "steward"
SKILLS = sorted(os.listdir(CHECKOUT / "skills"))


def checkout(at):
    """Steward's checkout at `at`, as the owner clones it: a copy of this checkout's `install` and code, which
    runs from there, and its skills. Each test installs from one of its own, never from the checkout the suite
    runs in, whose project root may be the owner's (#646)."""
    at.mkdir(parents=True)
    shutil.copy2(CHECKOUT / "install", at / "install")
    for name in ("bin", "steward"):
        shutil.copytree(CHECKOUT / name, at / name, ignore=shutil.ignore_patterns("__pycache__"))
    (at / "skills").symlink_to(CHECKOUT / "skills")
    return at


@pytest.fixture
def cloned(isolated_env, request):
    """The tool's checkout in steward's own project, `~/Projects/kulmin/steward/src/steward` (or the root a
    test names), as on a second machine before the first sync brings the root's project.toml."""
    root = getattr(request, "param", "kulmin/steward")
    return checkout(isolated_env / "Projects" / root / "src" / "steward")


@pytest.fixture
def unrooted(tmp_path):
    """A checkout in no project root, whose install runs no init or doctor."""
    return checkout(tmp_path / "steward")


def install(at):
    return subprocess.run([at / "install"], capture_output=True, text=True, timeout=TIMEOUT)


def anchored(block):
    """The anchored paths of a `.stignore` block: its lines that start with `/` and are no `//` comment."""
    return {line for line in block.splitlines() if line[:1] == "/" and line[:2] != "//"}


@pytest.mark.parametrize(
    ("existing", "cloned"),
    [(None, "kulmin/steward"), ("/stale/checkout/bin/steward", "steward")],
    ids=["fresh", "stale-link-at-the-old-root"],
    indirect=["cloned"],
)
def test_install_twice_leaves_one_working_link(isolated_env, tmp_path, shared, existing, cloned):
    bin_dir = isolated_env / ".local" / "bin"
    if existing:
        bin_dir.mkdir(parents=True)
        (bin_dir / "steward").symlink_to(existing)
    # The owner's Codex home, which install leaves as it finds it (decision 24)
    codex_home = isolated_env / ".codex"
    (codex_home / "config.toml").write_text('model = "the owner\'s"\n[plugins."theirs"]\nenabled = true\n')
    (codex_home / "skills" / "theirs").mkdir(parents=True)
    (codex_home / "skills" / "theirs" / "SKILL.md").write_text("the owner's skill\n")

    def codex_files():
        return {path: path.is_file() and path.read_bytes() for path in codex_home.rglob("*")}

    before = codex_files()
    for _ in range(2):
        result = install(cloned)
        assert result.returncode == 0
        # Said once, in place of a skipped Codex step
        assert result.stdout.count("codex: ") == 1
        assert (
            f"codex: reads steward's skills from the links in {isolated_env}/.agents/skills\n"
            in result.stdout
        )
        assert codex_files() == before
        assert os.listdir(bin_dir) == ["steward"]
        assert os.readlink(bin_dir / "steward") == str(cloned / "bin" / "steward")
        # Codex reads ~/.agents/skills; Claude's links point into it, so both read the checkout's files.
        for name in SKILLS:
            shared = isolated_env / ".agents" / "skills" / name
            assert os.readlink(shared) == str(cloned / "skills" / name)
            assert os.readlink(isolated_env / ".claude" / "skills" / name) == str(shared)
        assert sorted(os.listdir(isolated_env / ".claude" / "skills")) == SKILLS
        # Its init writes steward's block of ~/Projects/.stignore, which the shared folder reads, before the
        # share: it excludes the tool's clone, wherever its root is, and names no other root (#471, #646)
        ignores = (isolated_env / "Projects" / ".stignore").read_bytes()
        assert ignores.startswith(syncblock.BEGIN)
        root = f"/{cloned.parent.parent.relative_to(isolated_env / 'Projects')}"
        paths = anchored(ignores.decode())
        assert {f"{root}/src/steward", f"{root}/local"} <= paths
        assert all(line.startswith(f"{root}/") for line in paths)
    # The link runs the checkout from anywhere, which needs the launcher to resolve its own symlink.
    result = subprocess.run(
        [bin_dir / "steward", "--version"], capture_output=True, text=True, cwd=tmp_path, timeout=TIMEOUT
    )
    assert result.stdout == f"steward {__version__}\n"


def test_install_takes_no_line_from_steward_s_block_and_a_person_s_init_does(isolated_env, cloned):
    # `steward watch tool` and resume run install, with nobody there, while a clone may be moved aside (#669)
    path = isolated_env / "Projects" / ".stignore"
    install(cloned)
    gone, heading = b"/app/src/web\n", syncblock.OTHERS.encode() + b"\n"
    path.write_bytes(path.read_bytes().replace(heading, gone + heading))
    held = path.read_bytes()
    assert gone in held
    install(cloned)
    assert path.read_bytes() == held
    run = [cloned / "bin" / "steward", "init", cloned.parent.parent]
    result = subprocess.run(run, capture_output=True, text=True, timeout=TIMEOUT)
    assert "dropped from steward's block: /app/src/web\n" in result.stdout
    assert path.read_bytes() == held.replace(gone, b"")


@pytest.mark.parametrize("whose", ["steward's", "the owner's"])
def test_install_removes_only_steward_s_links_to_a_renamed_skill(isolated_env, whose, unrooted):
    # A host installed before `steward` became `steward-entry` (#643); every update runs install again
    shared, claude = (isolated_env / d / "skills" for d in (".agents", ".claude"))
    old = unrooted / "skills" / "steward" if whose == "steward's" else isolated_env / "their" / "steward"
    for skills_dir, source in ((shared, old), (claude, shared / "steward")):
        skills_dir.mkdir(parents=True)
        (skills_dir / "steward").symlink_to(source)
    assert install(unrooted).returncode == 0
    kept = [] if whose == "steward's" else ["steward"]
    for skills_dir in (shared, claude):
        assert sorted(os.listdir(skills_dir)) == sorted(SKILLS + kept)
    if kept:
        assert [os.readlink(d / "steward") for d in (shared, claude)] == [str(old), str(shared / "steward")]


def test_install_places_the_update_s_timer_and_leaves_a_placed_alarm_s(isolated_env, fake_bin, cloned):
    # `steward resume` and every update run it plain; `steward alarm` alone sets up the alarm's (#594, #902)
    calls, units = isolated_env / "calls", isolated_env / ".config" / "systemd" / "user"
    cases = f'*UnitPath*) echo "{units}.control";; *enable*|*disable*|*stop*) echo "$*" >> "{calls}";;'
    write_script(fake_bin / "systemctl", f'case "$*" in {cases} esac')
    units.mkdir(parents=True)
    for suffix in ("service", "timer"):
        (units / f"steward-alarm.{suffix}").write_text("placed")
    assert install(cloned).returncode == 0
    assert {path.read_text() for path in units.glob("steward-alarm.*")} == {"placed"}
    assert calls.read_text() == "--user enable --now steward-update.timer\n"
    assert f'"{cloned}/bin/steward" "update"\n' in (units / "steward-update.service").read_text()


def test_install_keeps_skills_readable_when_claude_skills_links_to_the_shared_dir(isolated_env, unrooted):
    # A common setup that shares one skills folder between Codex and Claude.
    (isolated_env / ".agents" / "skills").mkdir(parents=True)
    (isolated_env / ".claude").mkdir()
    (isolated_env / ".claude" / "skills").symlink_to(isolated_env / ".agents" / "skills")
    for _ in range(2):
        install(unrooted)
        for name in SKILLS:
            assert (isolated_env / ".claude" / "skills" / name / "SKILL.md").read_text()


def test_install_refuses_a_target_that_is_not_a_symlink(isolated_env, unrooted):
    target = isolated_env / ".local" / "bin" / "steward"
    target.parent.mkdir(parents=True)
    target.write_text("mine")
    assert install(unrooted).returncode == 1
    assert os.listdir(target.parent) == ["steward"]
    assert not target.is_symlink()
    assert target.read_text() == "mine"


def test_install_reports_a_refused_init_and_doctor_s_fail_and_exits_0_once_linked(isolated_env, cloned):
    subprocess.run(["git", "init", "-q", str(isolated_env / "Projects")], check=True)
    result = install(cloned)
    assert result.returncode == 0
    assert "git working tree" in result.stderr
    assert "FAIL  project" in result.stdout
    assert os.readlink(isolated_env / ".local" / "bin" / "steward") == str(cloned / "bin" / "steward")


@pytest.mark.parametrize(
    "place", ["Projects/kulmin/steward", "work/acme"], ids=["under-projects", "elsewhere"]
)
def test_install_runs_init_and_doctor_on_the_project_root_its_checkout_is_in(isolated_env, place):
    # Steward's own project left ~/Projects/steward (#646); any owner's may be anywhere under any home
    root = isolated_env / place
    at = checkout(root / "src" / "steward")
    (root / "project.toml").write_text(init.skeleton())
    result = install(at)
    assert result.returncode == 0
    assert f"registered: {root}\n" in result.stdout
    assert "\nOK    project " in result.stdout
    # Nothing at the path install once fixed, read or written
    assert "Projects/steward" not in result.stdout + result.stderr
    assert not (isolated_env / "Projects" / "steward").exists()


def test_a_tool_root_elsewhere_adds_no_line_to_a_project_s_block(tmp_path, monkeypatch):
    # Steward runs from ~/work/acme's src/ (`[elsewhere]`) as init, doctor or resume acts on ~/Projects/foo
    tool_root, foo = tmp_path / "work" / "acme", tmp_path / "Projects" / "foo"
    for root in (tool_root, foo):
        root.mkdir(parents=True)
        (root / "project.toml").write_text(init.skeleton())
    monkeypatch.setattr(dispatch, "CHECKOUT", tool_root / "src" / "steward")
    paths = anchored(syncplan.planned(foo.parent, foo)[2].decode())
    assert paths and all(line.startswith("/foo/") for line in paths)


@pytest.mark.parametrize(
    "where",
    ["Projects/kulmin/tools/steward", "code/src/steward", "Projects/src/steward"],
    ids=["no-src", "src-of-no-root", "src-of-projects"],
)
def test_install_outside_any_project_root_links_and_says_so_in_one_line(isolated_env, where):
    at = checkout(isolated_env / where)
    result = install(at)
    assert result.returncode == 0
    assert os.readlink(isolated_env / ".local" / "bin" / "steward") == str(at / "bin" / "steward")
    assert result.stdout.endswith(
        f"note: {at} is in no project root's src/, so install runs no init or doctor\n"
    )
    assert result.stderr == ""
    # No init wrote a project.toml or steward's block at a guessed root
    assert (
        not list(isolated_env.rglob("project.toml"))
        and not (isolated_env / "Projects" / ".stignore").exists()
    )


@pytest.mark.parametrize("script", [CHECKOUT / "install", LAUNCHER], ids=["install", "launcher"])
def test_a_python_older_than_3_11_5_is_refused_by_name(isolated_env, script):
    # 3.11.0 to 3.11.4 misread the scrub's possessive repeats, so a token went unseen (DESIGN §2)
    older = "import runpy, sys; sys.version_info = (3, 11, 4, 'final', 0); "
    older += "runpy.run_path(sys.argv[1], run_name='__main__')"
    result = subprocess.run(
        [sys.executable, "-c", older, script, "--version"], capture_output=True, text=True, timeout=TIMEOUT
    )
    assert (result.returncode, result.stderr) == (
        1,
        "steward needs Python 3.11.5 or later; python3 is 3.11.4\n",
    )
