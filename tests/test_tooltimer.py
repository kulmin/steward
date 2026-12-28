"""`steward update` (#902, `tooltimer`): the installed steward follows its branch with no coordinator, by a
user timer that `install` places, asking GitHub without a login."""

import os
import plistlib
import shlex
import subprocess
import sys

import pytest
import resumefixtures
import timerfixtures
from lanefixtures import git
from resumefixtures import installs, pushed
from systemfixtures import write_script

from steward import cli, dispatch, tooltimer, usertimer

# The fixtures of resume's tests, and the host of the timers'
lab = resumefixtures.lab
host = timerfixtures.host

URL = "https://github.com/kulmin/steward.git"


@pytest.fixture
def tool(host, tmp_path, monkeypatch):
    """An installed checkout that a project lists, on a host with a fake service manager of each kind."""
    root = tmp_path / "their $root"
    launcher = root / "src" / "steward" / "bin" / "steward"
    launcher.parent.mkdir(parents=True)
    write_script(launcher, "exit 0")
    (root / "project.toml").write_text('[[repos]]\nname = "steward"\nslug = "kulmin/steward"\n')
    monkeypatch.setattr(dispatch, "CHECKOUT", launcher.parent.parent)
    host.systemd()
    host.launchd()
    return launcher


def update(capsys):
    code = cli.main(["update"])
    out, err = capsys.readouterr()
    return code, out + err


@pytest.mark.parametrize("listed", [True, False], ids=["listed", "in no project yet"])
def test_an_update_needs_no_coordinator_no_key_and_no_login(lab, capsys, monkeypatch, listed):
    # Origin by SSH, as README had it, and an owner's config that sends all of GitHub over SSH and names a
    # credential helper. Under that config, without the lab's own rule, each git that reaches origin says
    # which URL it would ask and which helper it would run
    asked, real = lab.tmp / "asked", subprocess.check_output(["which", "git"], text=True).strip()
    git("remote", "set-url", "origin", "git@github.com:kulmin/steward.git", cwd=lab.tool)
    owners = lab.tmp / "owners"
    owners.write_text(
        '[url "git@github.com:"]\n\tinsteadOf = https://github.com/\n[credential]\n\thelper = theirs\n'
        '[http "https://github.com/"]\n\textraHeader = stale\n[http]\n\tproactiveAuth = basic\n'
    )
    says = real_says = f"GIT_CONFIG_GLOBAL={owners} {real}"
    says = f'echo "$({says} ls-remote --get-url {URL}) helper=$({says} config credential.helper)'
    says += "".join(
        f" $({real_says} config --get-urlmatch http.{key} {URL})" for key in ("extraHeader", "proactiveAuth")
    )
    says += '"'
    seen = f'case " $* " in *" ls-remote "*|*" fetch "*) {says};; esac >> "{asked}"'
    write_script(lab.bin / "git", f'{seen}\nexec {real} "$@"')
    if not listed:
        (lab.tool.parent.parent / "project.toml").unlink()
    monkeypatch.chdir(lab.tmp)  # where a timer runs it: in no project
    head = pushed(lab, {"README": "newer\n"})
    code, said = update(capsys)
    assert code == 0 and f"holds origin's main, at {head[:12]}, and installed again" in said, said
    assert git("rev-parse", "HEAD", cwd=lab.tool) == head and installs(lab) == [head]
    assert asked.read_text().splitlines() == [f"{URL} helper=  none"] * 2  # its listing and its fetch


def test_no_update_resumes_the_sync_of_a_root_about_to_move(lab, capsys):
    root = lab.tool.parent.parent
    (root / "local").mkdir(exist_ok=True)
    (root / "local" / "sync-paused").write_text("projects")
    (root / "local" / "moved-from").write_text(str(root))
    head = pushed(lab, {"README": "newer\n"})
    code, said = update(capsys)
    assert code == 1 and "is handed off to move and holds Syncthing paused" in said
    assert git("rev-parse", "HEAD", cwd=lab.tool) != head and installs(lab) == []
    # Once it moved, a folder init kept paused stops no update
    (root / "local" / "moved-from").write_text(str(root.with_name("old")))
    assert update(capsys)[0] == 0 and installs(lab) == [head]


def test_a_fork_is_fetched_as_its_owner_set_it(lab, capsys):
    (lab.tool.parent.parent / "project.toml").write_text(
        '[[repos]]\nname = "steward"\nslug = "someone/steward"\n'
    )
    git("remote", "set-url", "origin", "git@github.com:someone/steward.git", cwd=lab.tool)
    rewrite = f"url.{lab.tool_origin}.insteadOf"
    # Steward's own repository is not there, so nothing comes from it
    git("config", "--global", "--unset", rewrite, f"^{URL}$", cwd=lab.tmp)
    git("config", "--global", "--add", "url.file:///nowhere/.insteadOf", URL, cwd=lab.tmp)
    git("config", "--global", "--add", rewrite, "git@github.com:someone/steward.git", cwd=lab.tmp)
    head = pushed(lab, {"README": "newer\n"})
    assert update(capsys)[0] == 0
    assert git("rev-parse", "HEAD", cwd=lab.tool) == head


def test_an_update_keeps_a_local_commit_and_says_so(lab, capsys):
    git("commit", "--quiet", "--allow-empty", "-m", "mine", cwd=lab.tool)
    mine = git("rev-parse", "HEAD", cwd=lab.tool)
    pushed(lab, {"README": "newer\n"})
    code, said = update(capsys)
    assert code == 1 and "which keeps your commits" in said
    assert git("rev-parse", "HEAD", cwd=lab.tool) == mine and installs(lab) == []


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_the_timer_runs_an_update_as_the_shell_that_placed_it_would_and_goes_whole(
    host, tool, monkeypatch, platform
):
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/their claude")
    monkeypatch.setenv("HTTPS_PROXY", "http://user:password@proxy")  # which no unit file may hold
    assert host.steward("update", "on")[0] == 0
    folders = [f"{name}={os.environ[name]}" for name in ("XDG_CONFIG_HOME", "XDG_STATE_HOME")]
    folders.append("CLAUDE_CONFIG_DIR=/their claude")
    argv = ["/usr/bin/env", f"PATH={host.ours}", *folders, str(tool), "update"]
    placed = tooltimer.timer().placed()
    if platform == "darwin":
        assert plistlib.loads(placed[0].read_bytes()) == {
            "Label": "steward-update",
            "ProgramArguments": argv,
            "StartInterval": 300,
        }
    else:
        (line,) = [line for line in placed[0].read_text().splitlines() if line.startswith("ExecStart=")]
        assert shlex.split(line.removeprefix("ExecStart=").replace("$$", "$")) == argv
    assert host.steward("update", "off") == (0, f"off: removed {', '.join(map(str, placed))}\n")
    assert os.listdir(host.loaded) == [] and not any(path.exists() for path in placed)


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_install_places_the_timer_once_and_over_another_checkout_s(host, tool, monkeypatch, platform):
    # Once placed it stays, as an update runs `install` in the timer's own run, which launchd would end
    monkeypatch.setattr(sys, "platform", platform)
    assert tooltimer.arm().startswith("on: ")
    host.calls()
    monkeypatch.setenv("PATH", f"{host.ours}:/elsewhere")
    assert tooltimer.arm().startswith("ok: ")
    assert not [call for call in host.calls() if "enable" in call or "boot" in call]
    other = tool.parents[2] / "other"
    (other / "bin").mkdir(parents=True)
    write_script(other / "bin" / "steward", "exit 0")
    monkeypatch.setattr(dispatch, "CHECKOUT", other)
    assert tooltimer.arm().startswith("on: ")
    assert str(other).encode() in tooltimer.timer().placed()[0].read_bytes().replace(b"$$", b"$")
    tooltimer.disarm()  # `install` from a checkout no update moves
    assert tooltimer.timer().placed() == [] and os.listdir(host.loaded) == []


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_off_stays_off_until_on(host, tool, monkeypatch, platform):
    monkeypatch.setattr(sys, "platform", platform)
    place = usertimer.Timer.place

    def crossed(timer):  # an `off` while an `install`, in the timer's own run say, is placing the timer
        host.steward("update", "off")
        place(timer)

    with monkeypatch.context() as patched:
        patched.setattr(usertimer.Timer, "place", crossed)
        assert "`steward update off` turned the timer off" in tooltimer.arm()
    host.calls()
    assert "`steward update off` turned the timer off" in tooltimer.arm()  # each later `install`
    assert host.calls() == []
    assert tooltimer.timer().placed() == [] and os.listdir(host.loaded) == []
    off = f"no timer updates {dispatch.CHECKOUT}, by choice: `steward update on` turns it on"
    assert host.doctor("tool") == [("OK", off)]
    assert host.steward("update", "on")[0] == 0 and tooltimer.arm().startswith("ok: a timer keeps")


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_doctor_says_whether_steward_follows_its_branch_and_what_to_do(host, tool, monkeypatch, platform):
    def line():
        ((status, detail),) = host.doctor("tool")
        return status, detail

    monkeypatch.setattr(sys, "platform", platform)
    status, detail = line()
    assert status == "WARN" and detail.endswith("no timer updates it: run `steward update on`")
    host.steward("update", "on")
    assert line() == ("OK", f"{dispatch.CHECKOUT} follows its branch on origin, by a timer")
    host.systemd(ended=1)
    host.launchd(exit_code=1)
    status, detail = line()
    assert status == "WARN" and "its last update failed: run `steward update`, which says why" in detail
    assert "`git config --global http.proxy <URL>`" in detail
    (dispatch.CHECKOUT.parent.parent / "project.toml").unlink()
    status, detail = line()
    assert status == "WARN" and "keep it at <project>/src/<name>" in detail


def test_a_lane_neither_updates_the_host_s_steward_nor_touches_its_timer(host, tool, monkeypatch):
    monkeypatch.setenv("STEWARD_LANE", "lane_1")
    for argv in (["update"], ["update", "on"], ["update", "off"]):
        code, said = host.steward(*argv)
        assert code == 1 and "the timer is the host's, not a lane's" in said
    assert tooltimer.arm().startswith("note: no timer keeps steward up to date here: refused: ")
    tooltimer.disarm()
    assert host.calls() == []
