import os
import plistlib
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


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_install_places_and_removes_the_alarm_timer_through_the_platform_s_service_manager(
    isolated_env, tmp_path, platform
):
    # #545: a timer outside every coordinator's session runs `steward alarm`, by this Python on both
    fakes, calls = tmp_path / "fakes", tmp_path / "calls"
    fakes.mkdir()
    for name in ("systemctl", "launchctl"):
        write_script(fakes / name, f'echo "$(basename "$0") $*" >> "{calls}"')
    env = {**os.environ, "PATH": f"{fakes}{os.pathsep}{os.environ['PATH']}"}
    faked = "import runpy, sys; sys.platform = sys.argv.pop(1); sys.argv.pop(0); "
    faked += "runpy.run_path(sys.argv[0], run_name='__main__')"

    def install_timer(*flags):
        calls.unlink(missing_ok=True)
        result = subprocess.run(
            [sys.executable, "-c", faked, platform, CHECKOUT / "install", *flags],
            capture_output=True,
            text=True,
            env=env,
            timeout=TIMEOUT,
        )
        assert result.returncode == 0, result.stderr
        return calls.read_text().splitlines() if calls.exists() else []

    def left_alone(*placed):  # by a plain install, as `steward resume` and every update run
        before = {path: path.read_bytes() for path in placed}
        assert install_timer() == []
        assert {path: path.read_bytes() for path in placed} == before

    domain, units = f"gui/{os.getuid()}", isolated_env / ".config" / "systemd" / "user"
    if platform == "darwin":
        plist = isolated_env / "Library" / "LaunchAgents" / "steward-alarm.plist"
        assert install_timer("--timer") == [
            f"launchctl bootout {domain}/steward-alarm",
            f"launchctl bootstrap {domain} {plist}",
        ]
        assert plistlib.loads(plist.read_bytes()) == {
            "Label": "steward-alarm",
            "ProgramArguments": [sys.executable, str(LAUNCHER), "alarm"],
            "StartInterval": 300,
        }
        left_alone(plist)
        assert install_timer("--no-timer") == [f"launchctl bootout {domain}/steward-alarm"]
        assert not plist.exists()
        return
    assert install_timer("--timer") == [
        "systemctl --user daemon-reload",
        "systemctl --user enable --now steward-alarm.timer",
    ]
    about = "[Unit]\nDescription=steward alarm: notify when a project's coordinator looks down\n\n"
    service = f'{about}[Service]\nType=oneshot\nExecStart="{sys.executable}" "{LAUNCHER}" "alarm"\n'
    assert (units / "steward-alarm.service").read_text() == service
    assert (units / "steward-alarm.timer").read_text() == (
        f"{about}[Timer]\nOnStartupSec=300\nOnUnitActiveSec=300\n\n[Install]\nWantedBy=timers.target\n"
    )
    left_alone(units / "steward-alarm.service", units / "steward-alarm.timer")
    assert install_timer("--no-timer") == [
        "systemctl --user disable --now steward-alarm.timer",
        "systemctl --user daemon-reload",
    ]
    assert os.listdir(units) == []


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
