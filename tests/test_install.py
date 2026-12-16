import os
import subprocess
import sys
from pathlib import Path

import pytest
from helpers import TIMEOUT, write_script

from steward import __version__, syncthing

CHECKOUT = Path(__file__).resolve().parent.parent
LAUNCHER = CHECKOUT / "bin" / "steward"
SKILLS = sorted(os.listdir(CHECKOUT / "skills"))


def install():
    return subprocess.run([CHECKOUT / "install"], capture_output=True, text=True, timeout=TIMEOUT)


@pytest.mark.parametrize("existing", [None, "/stale/checkout/bin/steward"], ids=["fresh", "stale-link"])
def test_install_twice_leaves_one_working_link(isolated_env, tmp_path, shared, existing):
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
        result = install()
        assert result.returncode == 0
        # Said once, in place of a skipped Codex step
        assert result.stdout.count("codex: ") == 1
        assert (
            f"codex: reads steward's skills from the links in {isolated_env}/.agents/skills\n"
            in result.stdout
        )
        assert codex_files() == before
        assert os.listdir(bin_dir) == ["steward"]
        assert os.readlink(bin_dir / "steward") == str(LAUNCHER)
        # Codex reads ~/.agents/skills; Claude's links point into it, so both read the checkout's files.
        for name in SKILLS:
            shared = isolated_env / ".agents" / "skills" / name
            assert os.readlink(shared) == str(CHECKOUT / "skills" / name)
            assert os.readlink(isolated_env / ".claude" / "skills" / name) == str(shared)
        assert sorted(os.listdir(isolated_env / ".claude" / "skills")) == SKILLS
        # Its init writes steward's block of ~/Projects/.stignore, which the shared folder reads
        assert (isolated_env / "Projects" / ".stignore").read_bytes().startswith(syncthing.BEGIN)
    # The link runs the checkout from anywhere, which needs the launcher to resolve its own symlink.
    result = subprocess.run(
        [bin_dir / "steward", "--version"], capture_output=True, text=True, cwd=tmp_path, timeout=TIMEOUT
    )
    assert result.stdout == f"steward {__version__}\n"


@pytest.mark.parametrize("whose", ["steward's", "the owner's"])
def test_install_removes_only_steward_s_links_to_a_renamed_skill(isolated_env, whose):
    # A host installed before `steward` became `steward-entry` (#643); every update runs install again
    shared, claude = (isolated_env / d / "skills" for d in (".agents", ".claude"))
    old = CHECKOUT / "skills" / "steward" if whose == "steward's" else isolated_env / "their" / "steward"
    for skills_dir, source in ((shared, old), (claude, shared / "steward")):
        skills_dir.mkdir(parents=True)
        (skills_dir / "steward").symlink_to(source)
    assert install().returncode == 0
    kept = [] if whose == "steward's" else ["steward"]
    for skills_dir in (shared, claude):
        assert sorted(os.listdir(skills_dir)) == sorted(SKILLS + kept)
    if kept:
        assert [os.readlink(d / "steward") for d in (shared, claude)] == [str(old), str(shared / "steward")]


def test_install_leaves_a_placed_alarm_timer(isolated_env, fake_bin):
    # `steward resume` and every update run it plain; `steward alarm` alone sets up the timer (#594)
    calls, units = isolated_env / "calls", isolated_env / ".config" / "systemd" / "user"
    changes = "*enable*|*disable*|*daemon-reload*"
    write_script(fake_bin / "systemctl", f'case "$*" in {changes}) echo "$*" >> "{calls}";; esac')
    units.mkdir(parents=True)
    for suffix in ("service", "timer"):
        (units / f"steward-alarm.{suffix}").write_text("placed")
    assert install().returncode == 0
    assert {path.read_text() for path in units.iterdir()} == {"placed"} and not calls.exists()


def test_install_keeps_skills_readable_when_claude_skills_links_to_the_shared_dir(isolated_env):
    # A common setup that shares one skills folder between Codex and Claude.
    (isolated_env / ".agents" / "skills").mkdir(parents=True)
    (isolated_env / ".claude").mkdir()
    (isolated_env / ".claude" / "skills").symlink_to(isolated_env / ".agents" / "skills")
    for _ in range(2):
        install()
        for name in SKILLS:
            assert (isolated_env / ".claude" / "skills" / name / "SKILL.md").read_text()


def test_install_refuses_a_target_that_is_not_a_symlink(isolated_env):
    target = isolated_env / ".local" / "bin" / "steward"
    target.parent.mkdir(parents=True)
    target.write_text("mine")
    assert install().returncode == 1
    assert os.listdir(target.parent) == ["steward"]
    assert not target.is_symlink()
    assert target.read_text() == "mine"


def test_install_reports_a_refused_init_and_doctor_s_fail_and_exits_0_once_linked(isolated_env):
    subprocess.run(["git", "init", "-q", str(isolated_env / "Projects")], check=True)
    result = install()
    assert result.returncode == 0
    assert "git working tree" in result.stderr
    assert "FAIL  project" in result.stdout
    assert os.readlink(isolated_env / ".local" / "bin" / "steward") == str(LAUNCHER)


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
