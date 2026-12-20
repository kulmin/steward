"""`steward watch restart` restarting Orca's app onto the Orca installed (#631), on the fake host of
`restartfixtures`, and a restart of either target that cannot be made."""

import json
import os
import signal
import types

import pytest
import restartfixtures
from helpers import soon
from restartfixtures import NEW, app_in, logged, root_in
from rootfixtures import initialised

from steward import arming, lanerecord, orca, process, restart, restartwatch
from steward.project import registry_path

# The fixtures of the restart watcher's tests
host = restartfixtures.host


def lane_at(project, tmp_path, lane):
    """A live lane of the project as `lanelive.on_host` tells it: its launch record and its worktree."""
    tree = tmp_path / lane
    tree.mkdir()
    lanerecord.state_dir(project).mkdir(parents=True, exist_ok=True)
    lanerecord.write_record(project, lane, {"backend": "orca", "worktree": str(tree)})
    return tree


@pytest.mark.parametrize("onto", ["proven", "unproven"])
@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_orca_s_app_is_restarted_onto_the_installed_orca_with_its_terminals_kept_at_a_safe_point(
    project, host, tmp_path, made, monkeypatch, platform, onto
):
    # The app is restarted onto the Orca installed while every coordinator on the host, of either project, is
    # between turns and starts or retires no lane, and no lane's process is one of the app's, which its end
    # would end; lanes whose terminals run in Orca's daemons run on, as the coordinators do. On Linux as
    # the app was started, in a unit of the user manager's, so in its environment alone and as no child of
    # steward's; on a Mac by `open`, in the background.
    monkeypatch.chdir(project)
    old, new = ("1.4.300", orca.PROVEN) if onto == "proven" else (orca.PROVEN, "1.4.399")
    host.installed("orca", old)
    other = initialised(tmp_path / "other", made)
    roots = {each: root_in(each, "claude", "none")[0] for each in (project, other)}
    host.roots(2)
    (host.dir / "app.hosted").write_text(str(lane_at(project, tmp_path, "lane_hosted")))
    (host.dir / "app.lane").write_text(str(in_app := lane_at(other, tmp_path, "lane_app")))
    executable, environ = app_in(tmp_path, host, platform, "--disable-features=Vulkan")
    soon((host.dir / "hosted").exists, "the lane in Orca's terminal host")
    hosted = int((host.dir / "hosted").read_text())
    if platform == "darwin":
        monkeypatch.setattr(restartwatch, "sys", types.SimpleNamespace(platform="darwin"))
    (app,) = host.apps()
    ran = process.command(app["pid"]).split()  # as the OS started it, its interpreter first
    host.installed("orca", new)

    before = {each: arming.armed(each)["pid"] for each in roots}
    (theirs,) = (each for each in host.starts() if each["pid"] == before[other])
    restartwatch._tick(project, environ)  # a lane runs in the app's own processes
    assert len(host.apps()) == 1
    with restart.held_off(other):  # the other project's coordinator starts or retires a lane
        ((inside, _),) = process.inside(str(in_app))[0]
        os.kill(inside, signal.SIGTERM)
        (host.dir / "app.lane").unlink()
        soon(lambda: process.start_time(inside) is None, "the lane in the app to end")
        restartwatch._tick(project, environ)
        assert len(host.apps()) == 1
    lanerecord.state_dir(other).chmod(0)  # the other project's lanes cannot be told
    try:
        restartwatch._tick(project, environ)
    finally:
        lanerecord.state_dir(other).chmod(0o700)
    assert len(host.apps()) == 1
    if platform == "linux":  # the other project's coordinator begins a turn as the user manager answers
        host.begin("systemctl", theirs)
    else:
        host.turn(theirs, on=True)
    restartwatch._tick(project, environ)  # that turn alone holds it off
    assert len(host.apps()) == 1 and "orca" not in restart.tried(project)
    host.turn(theirs, on=False)

    restartwatch._tick(project, environ)
    (_, again) = host.apps()
    assert process.start_time(app["pid"]) is None
    assert orca.running(environ) == (again["pid"], new)
    if platform == "linux":
        assert again["argv"] == app["argv"] == [str(executable), "--disable-features=Vulkan"]
        (unit,) = host.lines("units")
        assert unit == ["--user", "--collect", "--quiet", "--property=KillMode=process", "--", *ran]
        assert again["pid"] not in process.below(os.getpid())  # no child of what restarted it
        manager = dict(line.split("=", 1) for line in host.manager.read_text().splitlines())
        assert {k: v for k, v in again["environ"].items() if k not in ("LC_CTYPE", "PWD")} == manager
    else:
        assert (host.dir / "opened").read_text().split() == ["-g", str(executable.parents[2])]
    assert process.start_time(hosted) is not None  # what runs in Orca's terminals runs on
    assert {each: arming.armed(each)["pid"] for each in roots} == before
    (done,) = logged(project, "restart.done")
    assert (done["data"]["from"], done["data"]["to"]) == (old, new)
    proved = [event["subject"] for event in logged(project, "restart.unproven")]
    assert proved == ([] if onto == "proven" else [f"orca:{new}"])

    restartwatch._tick(project, environ)
    restartwatch._tick(other, roots[other])  # once per version, whichever project's watcher looks
    assert len(host.apps()) == 2 and host.installs() == ""


def test_orca_s_app_waits_while_a_coordinator_runs_among_its_own_processes(
    project, host, tmp_path, monkeypatch
):
    # A coordinator in a terminal the app runs itself would end with it, and nothing would start it again
    monkeypatch.chdir(project)
    (host.dir / "app.root").write_text(str(project))
    _, environ = app_in(tmp_path, host, "linux")
    host.roots(1)
    host.installed("orca", "1.4.400")
    (app,) = host.apps()
    restartwatch._tick(project, environ)
    assert orca.running(environ) == (app["pid"], orca.PROVEN) and "orca" not in restart.tried(project)
    assert not logged(project, "restart.done") and not logged(project, "restart.failed")


@pytest.mark.parametrize("moved", [False, True], ids=["new", "moved"])
def test_orca_s_app_counts_each_project_on_the_host_once_and_the_caller_s_own_always(
    project, host, tmp_path, made, monkeypatch, moved
):
    # The caller's project is not registered, as after a move, and another that is sorts before it, under two
    # names: the caller's lane among the app's own processes holds the restart off, and the other project's
    # second name is no second lock that the restart can never take beside the first (#633's review). Where
    # the registry still names the path the caller's project moved from, the restart makes nothing there, as
    # `steward init` at the new path reads a path that is there again as one the project never left.
    monkeypatch.chdir(project)
    other = initialised(tmp_path / "other", made)
    (link := tmp_path / "link").symlink_to(other)
    old = tmp_path / "moved-from"
    registry_path(os.environ).write_text(
        "".join(f"[[projects]]\nroot = {json.dumps(str(each))}\n" for each in (other, link, old)[: 2 + moved])
    )
    (host.dir / "app.lane").write_text(str(in_app := lane_at(project, tmp_path, "lane_app")))
    _, environ = app_in(tmp_path, host, "linux")
    host.installed("orca", "1.4.400")
    (app,) = host.apps()
    restartwatch._tick(project, environ)
    assert orca.running(environ) == (app["pid"], orca.PROVEN) and "orca" not in restart.tried(project)
    ((inside, _),) = process.inside(str(in_app))[0]
    os.kill(inside, signal.SIGTERM)
    (host.dir / "app.lane").unlink()
    soon(lambda: process.start_time(inside) is None, "the lane in the app to end")
    restartwatch._tick(project, environ)
    (_, again) = host.apps()
    assert orca.running(environ) == (again["pid"], "1.4.400")
    assert not os.path.lexists(old)


def test_a_restart_that_cannot_be_made_leaves_the_old_running_says_so_once_and_waits_for_a_newer_version(
    project, host, tmp_path, made, monkeypatch
):
    monkeypatch.setattr(restartwatch, "READY_WAIT", 3.0)  # for the app that does not start
    monkeypatch.setattr(restartwatch, "RUN_WAIT", 1.0)  # for the user manager that does not answer
    # Orca: a user manager that does not answer, then one with no display, where an app started would find
    # none (2026-12-15), then an app that does not start; a session: one in no terminal, with no tmux to
    # start one in. Each is tried once, whichever project's watcher looks.
    monkeypatch.chdir(project)
    other = initialised(tmp_path / "other", made)
    environ, _ = root_in(project, "claude", "none")
    host.roots(1)
    _, orca_environ = app_in(tmp_path, host, "linux")
    (app,) = host.apps()
    (host.dir / "systemctl.hangs").touch()
    host.installed("orca", "1.4.399")
    restartwatch._tick(project, orca_environ)
    (said,) = logged(project, "restart.failed")
    assert "systemctl --user show-environment did not end in 1 s" in said["data"]["text"]
    (host.dir / "systemctl.hangs").unlink()

    host.manager.write_text(f"HOME={os.environ['HOME']}\nFAKE_HOST={host.dir}\n")
    host.installed("orca", "1.4.400")
    restartwatch._tick(project, orca_environ)
    restartwatch._tick(project, orca_environ)
    restartwatch._tick(other, orca_environ)
    assert orca.running(orca_environ) == (app["pid"], orca.PROVEN)
    said = logged(project, "restart.failed")[1]
    assert said["subject"] == "restart:orca" and "names no DISPLAY or WAYLAND_DISPLAY" in said["data"]["text"]
    assert f"Orca {orca.PROVEN} runs" in said["data"]["text"]
    assert len(logged(project, "restart.failed")) == 2 and not logged(other, "restart.failed")

    host.manager.write_text(f"HOME={os.environ['HOME']}\nFAKE_HOST={host.dir}\nWAYLAND_DISPLAY=wayland-1\n")
    (host.dir / "app.fails").touch()
    host.installed("orca", "1.4.401")  # a newer one is tried
    restartwatch._tick(project, orca_environ)
    texts = [event["data"]["text"] for event in logged(project, "restart.failed")]
    assert len(texts) == 3 and "no Orca runs: start it" in texts[2] and orca.running(orca_environ) is None
    restartwatch._tick(project, orca_environ)
    assert len(logged(project, "restart.failed")) == 3

    record = arming.armed(project)
    host.installed("claude", NEW["claude"])
    without = {**environ, "PATH": str(host.bin)}  # its fakes alone: no tmux
    restartwatch._tick(project, without)
    restartwatch._tick(project, without)
    session = [event for event in logged(project, "restart.failed") if event["subject"] == "restart:claude"]
    assert len(session) == 1 and f"the coordinator runs as pid {record['pid']}" in session[0]["data"]["text"]
    assert arming.armed(project)["pid"] == record["pid"] and host.installs() == ""

    # A session in an Orca terminal, which Orca shows as the last step before the end, and then neither
    # shows again nor opens a new one for: whichever watcher tick tries it says so once.
    monkeypatch.chdir(other)  # its root, where the coordinator calls Orca
    environ, _ = root_in(other, "claude", "orca")
    host.roots(2)
    host.installed("claude", "2.1.351")
    (host.dir / "orca.goes").touch()
    restartwatch._tick(other, environ)
    (said,) = logged(other, "restart.failed")
    assert "Orca did not open a terminal for the coordinator: " in said["data"]["text"]
    assert "none runs" in said["data"]["text"] and (host.dir / "orca.gone").exists()
