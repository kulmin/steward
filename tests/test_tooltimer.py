"""`steward update` (#902, `tooltimer`): the installed steward follows its branch with no coordinator, by a
user timer that `install` places, asking GitHub without a login."""

import os
import plistlib
import re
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
    # What a folder's name may hold and a unit, a plist or `env` may read as something else
    root = tmp_path / "their=$root %h \"q' \\x41\n\x01"
    launcher = root / "src" / "steward" / "bin" / "steward"
    launcher.parent.mkdir(parents=True)
    says = 'printf "%s\\n" "$*" "$PATH" "$XDG_CONFIG_HOME" "$XDG_STATE_HOME" "$CLAUDE_CONFIG_DIR"'
    write_script(launcher, f'{says} > "$0.ran"')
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


@pytest.mark.parametrize("old", ["gone", "in use again"])
def test_no_update_abandons_the_move_of_a_root_about_to_move(lab, capsys, old):
    root, was = lab.tool.parent.parent, lab.tmp / "old"
    (root / "local").mkdir(exist_ok=True)
    (root / "local" / "moved-from").write_text(str(root))
    head = pushed(lab, {"README": "newer\n"})
    code, said = update(capsys)
    assert code == 1 and "is handed off to move, so steward is not updated" in said
    assert git("rev-parse", "HEAD", cwd=lab.tool) != head and installs(lab) == []
    # Once it moved, neither a folder init kept paused nor what is at the old path now stops an update
    (root / "local" / "sync-paused").write_text("projects")
    (root / "local" / "moved-from").write_text(str(was))
    if old == "in use again":
        was.mkdir()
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
    placed = tooltimer.timer().placed()
    held = placed[0].read_bytes()
    if platform == "darwin":
        agent = plistlib.loads(held)
        argv = agent.pop("ProgramArguments")
        assert agent == {"Label": "steward-update", "StartInterval": 300}
    else:  # as systemd reads it: C's escapes in each quoted word, then `%%` and `$$`
        (line,) = [line for line in held.decode().split("\n") if line.startswith("ExecStart=")]
        words = [word.encode().decode("unicode_escape") for word in re.findall('"([^"]*)"', line)]
        argv = [word.replace("%%", "%").replace("$$", "$") for word in words]
    assert b"password" not in held
    subprocess.run(argv, env={}, check=True)  # by a service manager, which has none of these
    folders = [os.environ[name] for name in ("XDG_CONFIG_HOME", "XDG_STATE_HOME")]
    ran = tool.with_name("steward.ran").read_text().splitlines()
    assert ran == ["update", str(host.ours), *folders, "/their claude"]
    assert tooltimer.arm().startswith("ok: ")  # `install` knows it for this checkout's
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
    assert str(other / "bin" / "steward") in tooltimer.timer().programs(tooltimer.timer().placed())
    for path in tooltimer.timer().placed():  # by hand, so one runs on with no file
        path.unlink()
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
        assert "`steward update off` turned it off" in tooltimer.arm()
    host.calls()
    assert "`steward update off` turned it off" in tooltimer.arm()  # each later `install`
    assert not [call for call in host.calls() if "enable" in call or "boot" in call]
    assert tooltimer.timer().placed() == [] and os.listdir(host.loaded) == []
    off = f"no timer updates {dispatch.CHECKOUT}, by choice: `steward update on` turns it on"
    assert host.doctor("tool") == [("OK", off)]
    # Another checkout's `install` placed its own since, which would link `steward` to that one again
    other = tool.parents[2] / "other"
    (other / "bin").mkdir(parents=True)
    write_script(other / "bin" / "steward", "exit 0")
    with monkeypatch.context() as patched:
        patched.setattr(dispatch, "CHECKOUT", other)
        patched.setattr(tooltimer, "_is_off", lambda: False)  # as in a project of its own
        assert tooltimer.arm().startswith("on: ")
    assert "`steward update off` turned it off" in tooltimer.arm()
    assert tooltimer.timer().placed() == [] and os.listdir(host.loaded) == []
    # An `off` the service manager refused: doctor says that the timer runs on
    assert host.steward("update", "on")[0] == 0 and tooltimer.arm().startswith("ok: a timer keeps")
    host.systemd(refuses="stop")
    host.launchd(refuses="bootout")
    assert host.steward("update", "off")[0] == 1
    ((status, detail),) = host.doctor("tool")
    assert status == "WARN" and "though `steward update off` turned it off: run that again" in detail
    # Asked where no service manager answers, as under `su`: nothing is known of one
    for name in ("systemctl", "launchctl"):
        host.fake(host.ours, name, "exit 1")
    for path in host.home.glob("Library/LaunchAgents/*"):
        path.unlink()
    assert host.doctor("tool") == [("OK", off)]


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
    assert "`git config --global http.proxy <URL>`" in detail and "SSH_AUTH_SOCK" not in detail
    (dispatch.CHECKOUT.parent.parent / "project.toml").write_text(
        '[[repos]]\nname = "steward"\nslug = "someone/steward"\n'
    )
    step = {
        "linux": "systemctl --user import-environment SSH_AUTH_SOCK",
        "darwin": 'launchctl setenv SSH_AUTH_SOCK "$SSH_AUTH_SOCK"',
    }[platform]
    assert f"run `{step}` after each login, or give origin an HTTPS URL" in line()[1]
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
