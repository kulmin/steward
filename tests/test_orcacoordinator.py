"""Only the coordinator changes the owner's Orca (`orcacoordinator`): a lane, a tmux session the
coordinator's terminal started and a registry steward cannot read, against the fake `orca-ide`
(`fakeorca.py`)."""

import os
import subprocess
from pathlib import Path

import orcafixtures
import pytest
from helpers import TIMEOUT
from lanefixtures import HAS_TMUX, git
from orcafixtures import commands, orca_calls

from steward import dispatch, doctor, lanerecord, lanes, lanewatch, orca, orcacoordinator, orcaworkers
from steward.project import registry_path

# The fixtures of the Orca lane tests
lab = orcafixtures.lab


def test_only_the_coordinator_changes_the_owners_orca(lab, monkeypatch):
    # A lane reaches the owner's Orca, whose CLI cannot undo a `repo add` (#124), so steward changes nothing
    # there without positive evidence of the coordinator: its Orca terminal is at the project root, and the
    # role there is coordinator. A lane its variables name refuses `init` before it writes anything; one
    # that clears them or empties its environment, in its worktree or a scratch cwd, inits the root and says
    # why Orca is left alone, as the coordinator does for a root its terminal is not at; at its root, it
    # registers. A lane is one from its own linked git worktree, whatever root owns it or it targets (#136):
    # an Orca lane of a project whose local/ is a symlink, whose ORCA_WORKTREE_ID holds the physical path git
    # records, refuses too, also with its HOME and config home redirected to a scratch dir, with its src/
    # linked as well, or with a clone that is a worktree of one elsewhere.
    worktree = dispatch.worktrees_dir(lab.root) / "lane_01X"
    worktree.mkdir(parents=True)
    in_lane = {**os.environ, "ORCA_TERMINAL_HANDLE": "term_lane", "ORCA_PANE_KEY": "pane_lane"}
    in_lane["ORCA_WORKTREE_ID"] = f"repo_app::{worktree}"
    other, third = lab.tmp / "other", lab.tmp / "third"
    for link in (other / "local", third / "local", third / "src"):  # each to <root name>-<dir>
        (lab.tmp / f"{link.parent.name}-{link.name}").mkdir()
        link.parent.mkdir(exist_ok=True)
        link.symlink_to(lab.tmp / f"{link.parent.name}-{link.name}")
    for clone in (other / "src" / "app", third / "src" / "app"):
        git("clone", "--quiet", str(lab.origin), str(clone), cwd=lab.tmp)
    lane_add = ("worktree", "add", "--quiet", "--detach")
    git(*lane_add, str(third / "src" / "elsewhere"), cwd=other / "src" / "app")
    for lane, repo in [
        ("lane_01Y", other / "src" / "app"),
        ("lane_01Z", third / "src" / "app"),
        ("lane_01W", third / "src" / "elsewhere"),
    ]:
        git(*lane_add, str(repo.parents[1] / "local" / "worktrees" / lane), cwd=repo)  # as `lane start` does
    linked = lab.tmp / "other-local" / "worktrees" / "lane_01Y"  # the physical paths git records
    in_src, of_elsewhere = (lab.tmp / "third-local" / "worktrees" / lane for lane in ("lane_01Z", "lane_01W"))
    in_linked = {**in_lane, "ORCA_WORKTREE_ID": f"repo_other::{linked}"}
    home = lab.tmp / "scratch-home"  # a lane's own, whose registry names no root
    redirected = {**in_linked, "HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config")}
    scratch, registry = lab.tmp / "scratch", registry_path(os.environ).read_text()
    for env, cwd, target, why in [
        (in_lane, lab.tmp, scratch, f"ORCA_WORKTREE_ID names the lane worktree {worktree}"),
        (in_lane, worktree, scratch, f"ORCA_WORKTREE_ID names the lane worktree {worktree}"),
        ({**os.environ, **lab.lane_env("lane_01X")}, lab.tmp, scratch, "STEWARD_LANE=lane_01X"),
        (in_lane, lab.root, lab.root, f"ORCA_WORKTREE_ID names the lane worktree {worktree}"),
        (in_linked, linked, scratch, f"ORCA_WORKTREE_ID names the lane worktree {linked}"),
        (redirected, linked, scratch, f"ORCA_WORKTREE_ID names the lane worktree {linked}"),
        *[
            (
                {**in_lane, "ORCA_WORKTREE_ID": f"repo_third::{path}"},
                path,
                scratch,
                f"ORCA_WORKTREE_ID names the lane worktree {path}",
            )
            for path in (in_src, of_elsewhere)
        ],
    ]:
        refused = init(target, cwd, env)
        assert refused.returncode == 1 and refused.stdout == "", refused.stdout
        assert f"refused: this command writes to {target}" in refused.stderr
        assert f"the role here is lane ({why})" in refused.stderr
    written = (scratch.exists(), home.exists(), registry_path(os.environ).read_text())
    assert (orca_calls(lab), written) == ([], (False, False, registry))

    cleared = {name: value for name, value in in_lane.items() if name != "ORCA_WORKTREE_ID"}  # `env -u`
    emptied = {name: os.environ[name] for name in ("PATH", "HOME", "XDG_CONFIG_HOME", "FAKE_ORCA_STATE")}
    elsewhere = "the role here is unknown (not a lane, and the cwd is outside the project root)"
    for env, cwd, target, why in [
        (cleared, worktree, scratch / "cleared", "ORCA_WORKTREE_ID is not set"),
        (emptied, worktree, scratch / "emptied", "ORCA_WORKTREE_ID is not set"),
        (emptied, scratch / "here", ".", "ORCA_WORKTREE_ID is not set"),  # `cd <scratch> && env -i …`
        (os.environ, lab.tmp, scratch / "coordinator", elsewhere),
        (os.environ, lab.root, scratch / "other", f"this is the Orca terminal of {lab.root}"),
    ]:
        Path(cwd).mkdir(parents=True, exist_ok=True)
        made = init(target, cwd, env)
        root = (Path(cwd) / target).resolve()
        assert made.returncode == 0 and (root / "project.toml").is_file(), made.stderr
        unregistered = f"not registered in Orca: {root}; run `steward init` in an Orca terminal there"
        assert f"{unregistered}. Why: {why}\n" in made.stdout
    assert orca_calls(lab) == []

    # Nor is any process steward's own rules say is not the coordinator's Orca terminal at a root: one at a
    # lane worktree that holds a project.toml (a source repo may track one), at a worktree Orca made of the
    # root's repository, which tracks project.toml, or at a repository that is no project; one without the
    # terminal's handle; a lane by STEWARD_LANE at the root.
    (worktree / "project.toml").write_text("")
    copy = lab.tmp / "orca-worktree"
    git("worktree", "add", "--quiet", "--detach", str(copy), cwd=lab.root)
    rows = [
        *[
            (
                {"ORCA_WORKTREE_ID": f"repo::{path}"},
                path,
                f"ORCA_WORKTREE_ID names {path}, which is no project root",
            )
            for path in (worktree, copy, lab.source)
        ],
        ({"ORCA_PANE_KEY": ""}, lab.root, "ORCA_TERMINAL_HANDLE and ORCA_PANE_KEY are not set"),
        ({"STEWARD_LANE": "lane_01X"}, lab.root, "the role here is lane (STEWARD_LANE=lane_01X)"),
    ]
    for variables, cwd, why in rows:
        monkeypatch.chdir(cwd)
        with pytest.raises(orca.OrcaError) as refusal:
            orca.call({**os.environ, **variables}, "repo", "add", "--path", str(scratch))
        assert (
            str(refusal.value)
            == f"repo add: refused: this is no coordinator's Orca terminal at its root. Why: {why}"
        )
    monkeypatch.chdir(lab.root)
    assert orca_calls(lab) == []

    made = init(lab.root, lab.root, os.environ)  # the coordinator, in its terminal at the root
    assert made.returncode == 0, made.stderr
    assert f"registered in Orca: {lab.root}\nregistered in Orca: {lab.source}\n" in made.stdout


@pytest.mark.parametrize(
    "text",
    ["[[projects]\n", "[[projects]]\npath = '/x'\n", '[[projects]]\nroot = "/a\\u0000b"\n'],
    ids=["toml", "entry", "nul"],
)
def test_a_registry_steward_cannot_read_refuses_only_what_reads_it(lab, text):
    # A lane is placed from its own worktree, never from the registry (#136), so under a registry steward
    # cannot read the coordinator still starts an Orca lane and pulls, the lane still reports, and doctor
    # names the role. `init`, which registers, refuses on one line naming the file before it writes anything,
    # in any terminal: here no ORCA_WORKTREE_ID names a root, so only `init` itself can refuse.
    registry = registry_path(os.environ)
    registry.write_text(text)
    lab.set_behaviour(
        "steward lane heartbeat --phase testing\nsteward lane done --outcome succeeded --body done\n"
    )
    lane = lab.started("--kind", "author", "--issue", "4", spec="Build the thing.\n")
    lab.wait_kind(lane, "lane.done")
    assert "lane.heartbeat" in lab.kinds(lane)
    assert orcacoordinator.coordinator(os.environ, pull=True)[0] == lab.root
    checks = {check["name"]: check for check in doctor.diagnose(None, dict(os.environ), lab.root)["checks"]}
    assert checks["role"]["detail"].startswith("coordinator (")
    scratch = lab.tmp / "scratch"
    unnamed = {name: value for name, value in os.environ.items() if name != "ORCA_WORKTREE_ID"}
    refused = init(scratch, lab.tmp, unnamed)
    assert (refused.returncode, refused.stdout, refused.stderr.count("\n")) == (1, "", 1)
    assert refused.stderr.startswith(f"steward init: {registry}: ") and not scratch.exists()


def test_a_lanes_session_on_the_coordinators_tmux_changes_nothing_in_orca(lab, monkeypatch):
    # A new tmux session gets its server's environment, not its client's (gate r4 on PR #131): a lane's
    # session on the server the coordinator's Orca terminal started (#81's setup) carries no lane variable
    # and the coordinator's ORCA_*, as the coordinator's own session does. So nothing that changes the owner's
    # Orca runs there (#124); only the pull of the coordinator's Run, which changes nothing else, still does.
    if not HAS_TMUX:
        pytest.skip("tmux is not on PATH")
    lab.tmux_socket = Path(os.environ["TMUX_TMPDIR"], "coordinator")  # its server, which the lab's end stops
    tmux = ["tmux", "-S", str(lab.tmux_socket)]
    subprocess.run([*tmux, "new-session", "-d", "-s", "coordinator"], check=True)  # from its terminal
    worktree = dispatch.worktrees_dir(lab.root) / "lane_01X"
    worktree.mkdir(parents=True)
    lane = {**os.environ, **lab.lane_env("lane_01X"), "ORCA_TERMINAL_HANDLE": "term_lane"}
    lane |= {"ORCA_PANE_KEY": "pane_lane", "ORCA_WORKTREE_ID": f"repo_app::{worktree}"}
    dump = lab.tmp / "session.env"
    shell = f"env -0 > {dump}.part && mv {dump}.part {dump}"
    subprocess.run([*tmux, "new-session", "-d", "-c", str(lab.root), shell], env=lane, check=True)
    lab.wait(dump.exists, what="the session's environment")
    session = dict(row.split("=", 1) for row in dump.read_text().split("\0") if row)
    assert "STEWARD_LANE" not in session and session["ORCA_WORKTREE_ID"] == os.environ["ORCA_WORKTREE_ID"]

    handle = os.environ["ORCA_TERMINAL_HANDLE"]
    why = f"ORCA_* inherited through tmux ($TMUX is set); they name {handle} at {lab.root}"
    made = init(lab.root, lab.root, session)
    assert made.returncode == 0, made.stderr
    unregistered = f"not registered in Orca: {lab.root}; run `steward init` in an Orca terminal there"
    assert f"{unregistered}. Why: {why}\n" in made.stdout
    monkeypatch.chdir(lab.root)
    for args in [
        ("repo", "add", "--path", str(lab.tmp / "elsewhere")),
        ("worktree", "rm", "--worktree", f"path:{worktree}", "--force"),
        ("orchestration", "run-create", "--objective", "theirs"),
        ("orchestration", "worker-stop", "--dispatch", "ctx_x"),
    ]:
        with pytest.raises(orca.OrcaError) as refusal:
            orca.call(session, *args)
        refused = f"{' '.join(args[:2])}: refused: this is no coordinator's Orca terminal at its root"
        assert str(refusal.value) == f"{refused}. Why: {why}"
    assert orca_calls(lab) == []
    assert orcaworkers.current_run(session, pull=True) is None  # the pull's read, as #81 left it
    assert commands(lab) == ["orchestration run-current"]

    # With a Run bound, `lane start` there refuses before it names a lane and doctor says why; only the
    # coordinator's reads of its Run (the pull, `watch lanes`' worker list) still run.
    lab.configure(backend="orca")
    lab.set_behaviour("steward lane heartbeat --phase working; exec sleep 60")
    lane = lab.started("--kind", "investigate")
    lab.wait_kind(lane, "lane.heartbeat")
    lab.reported(lane)
    started = lab.start("--kind", "investigate", env=session)
    said = f"run-current: refused: this is no coordinator's Orca terminal at its root. Why: {why}"
    assert started.returncode == 1 and said in started.stderr
    assert list(lanerecord.records(lab.root)) == [lane]  # no lane id, so no event, for the refused start
    assert {event["subject"] for event in lab.events()} == {lanes.subject(lane)}
    report = doctor.diagnose(str(lab.root), session, lab.root)
    status = {check["name"]: check["status"] for check in report["checks"]}
    assert (status["orca.run"], status["inbox"]) == ("FAIL", "OK")
    lanewatch._tick_lanes(lab.root, session)
    assert "lane.dead" in lab.kinds(lane)


def init(target, cwd, env):
    """`steward init` with exactly `env`, as `env -i` or `env -u` leave it."""
    launcher = dispatch.CHECKOUT / "bin" / "steward"
    return subprocess.run(
        [launcher, "init", str(target)], capture_output=True, text=True, cwd=cwd, env=env, timeout=TIMEOUT
    )
