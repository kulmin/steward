"""A lane's own folder and its agent's temporary directories (`agenttmp`): inside the root, or the agent's
default at a root too deep for them, given to every run as its record names them, a link at one refused, at
the start too, and deleted by its retire with Claude Code's own directory for the tree and the scratchpads of
its sessions alone."""

import contextlib
import hashlib
import os
import re
import socket
import stat
import sys
from pathlib import Path

import plainfixtures
import pytest
from helpers import steward
from lanefixtures import orca_lab, plain_lab
from plainfixtures import at_depth, supervise

from steward import agenttmp, cli, doctor, filesystem, lanerecord, laneremove, lanes, plainrelaunch

# The fixtures of the plain lane tests
lab = plainfixtures.lab


TMP_NAMES = ("CLAUDE_CODE_TMPDIR", "TMPDIR", "TMP", "TEMP")  # what an agent's temporary roots come from


@pytest.fixture(params=["plain", "orca"])
def owners_lab(request, project, tmp_path, fake_bin, monkeypatch, made):
    """The lab on each backend, at a root as deep as the owner's."""
    made_lab = plain_lab if request.param == "plain" else orca_lab
    yield from made_lab(at_depth(project, "owner"), tmp_path, fake_bin, monkeypatch, made)


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_a_lanes_commands_put_their_temporary_files_in_its_own_folder_which_its_retire_deletes_whole(
    owners_lab, agent
):
    # Nothing of steward's lives outside the root (#427): a lane on either backend has a folder of its own in
    # the root (#842), its agent's temporary directory, which its brief names and its retire deletes, a
    # subtree a test left at mode 000 or 500 too, and never a live lane's, and `doctor` names neither. At a
    # root as deep as the owner's, the longest socket path found under one, Claude Code's sandbox's, binds
    # there, and fits macOS's 104 bytes too. A git there, outside any repository, never finds the root's.
    lab = owners_lab
    lab.set_behaviour(
        'mkdir -p "$TMPDIR/sealed/deeper" "$TMPDIR/read-only" && echo x > "$TMPDIR/sealed/deeper/file" && '
        '(cd "$TMPDIR/read-only" && ! git rev-parse --git-dir) && '
        'echo x > "$TMPDIR/read-only/file" && chmod 500 "$TMPDIR/read-only" && '
        'chmod 0 "$TMPDIR/sealed/deeper" "$TMPDIR/sealed" && touch "$TMPDIR/made"; exec sleep 60'
    )
    live, retiring = (lab.started("--kind", "author", "--agent", agent) for _ in range(2))
    try:
        tmp = {lane: Path(lanerecord.owned(lab.root, lane)["tmp"][0]) for lane in (live, retiring)}
        lab.wait(lambda: all((each / "made").exists() for each in tmp.values()), what="the agents' files")
        assert len(set(tmp.values())) == 2 and all(each.is_relative_to(lab.root) for each in tmp.values())
        given = {(call["env"]["CLAUDE_CODE_TMPDIR"], call["env"]["TMPDIR"]) for call in map(lab.call, (1, 2))}
        assert given == {(str(each), str(each)) for each in tmp.values()}
        assert f"\n- Scratch: {tmp[live]}, " in lab.call(1)["stdin"]
        sandbox = tmp[live] / f"claude-socks-{'f' * 16}.sock"  # the one Claude Code 2.1.316's sandbox binds
        with socket.socket(socket.AF_UNIX) as bound:
            bound.bind(str(sandbox))
        assert len(os.fsencode(sandbox)) < 104 and len(os.fsencode(lab.root)) == 30
        sandbox.unlink()
        retired = steward("lane", "retire", retiring, cwd=lab.root)
        assert retired.returncode == 0, retired.stderr
        assert not os.path.lexists(tmp[retiring]) and lab.status(retiring) == "retired"
        assert lab.status(live) not in lanes.TERMINAL and (tmp[live] / "made").exists()
        report = doctor.diagnose(str(lab.root), dict(os.environ), lab.root)
        assert [check["detail"] for check in report["checks"] if check["name"] == "lane.tmp"] == []
    finally:  # what the agents made and a failed retire left, deletable again, wherever it is in the root
        for top in (*lab.root.rglob("sealed"), *lab.root.rglob("read-only")):
            for path in (top, top / "deeper"):
                with contextlib.suppress(OSError):
                    os.chmod(path, 0o700)
    assert steward("lane", "retire", live, cwd=lab.root).returncode == 0
    assert not os.path.lexists(tmp[live])


def test_a_start_refuses_a_link_planted_at_the_lanes_folder_and_leaves_what_it_leads_to(
    owners_lab, monkeypatch, capsys
):
    # Another lane sees the new one's id in `local/worktrees/` while its tree is still being made, so it may
    # put a link where the start then makes the lane's folder: followed, the retire would delete what it leads
    # to as the lane's (#842).
    lab, new_id, folders = owners_lab, lanes.new_id, owners_lab.root / "local" / "t"
    folders.mkdir()
    (outside := lab.tmp / "outside").mkdir()
    (outside / "file").write_text("kept\n")

    def planted(environ):
        lane = new_id(environ)
        (folders / lane[-8:]).symlink_to(outside)
        return lane

    monkeypatch.setattr(lanes, "new_id", planted)
    monkeypatch.chdir(lab.root)
    assert cli.main(["lane", "start", "--kind", "author", "--spec", __file__]) == 1
    (link,), said = folders.iterdir(), capsys.readouterr().err
    assert f"File exists: '{os.path.realpath(folders)}/{link.name}'" in said, said
    assert link.is_symlink() and os.listdir(outside) == ["file"]


def test_a_start_records_no_path_a_link_led_to_while_it_looked(owners_lab, monkeypatch):
    # A lane may have a link above the new lane's tree or folder just while the start finds their real paths:
    # on record, what it led to would be what the retire deletes (#842).
    lab, real = owners_lab, os.path.realpath
    local = real(lab.root / "local")

    def led(path, **how):  # until both are on record
        recorded = any("tmp_own" in each for each in lanerecord.records(lab.root).values())
        return real(path, **how) if recorded else real(path, **how).replace(f"{local}/", f"{lab.tmp}/")

    monkeypatch.setattr(os.path, "realpath", led)
    monkeypatch.chdir(lab.root)
    assert cli.main(["lane", "start", "--kind", "author", "--spec", __file__]) == 0
    ((lane, record),) = lanerecord.records(lab.root).items()
    assert (record["resolved"], record["tmp"][0]) == (f"{local}/worktrees/{lane}", f"{local}/t/{lane[-8:]}")


@pytest.mark.parametrize("lab", ["past the bound"], indirect=True)
def test_at_a_root_too_deep_for_a_sockets_path_a_plain_lanes_agent_keeps_its_default_doctor_names(lab):
    # Never a refused start: where a socket's path under the lane's own folder would be too long
    # (`agenttmp.TMP_MOST`), its commands get that folder by name alone, and the agent keeps Claude Code's own
    # for its tree, which the record names, `doctor` says so, and the retire deletes both (#427, #842).
    lane = lab.started("--kind", "author")
    lab.wait_unlocked(lane, "lane.exited")
    tree = os.path.realpath(lanerecord.owned(lab.root, lane)["worktree"])
    top = Path(os.path.realpath(os.environ["CLAUDE_CODE_TMPDIR"]), f"claude-{os.getuid()}")
    tmp = top / re.sub("[^a-zA-Z0-9]", "-", tree)
    own = os.path.realpath(agenttmp.own_tmp(lab.root, lane))
    assert lanerecord.owned(lab.root, lane)["tmp"] == [own, str(tmp)]
    assert lab.call(1)["env"]["CLAUDE_CODE_TMPDIR"] == os.environ["CLAUDE_CODE_TMPDIR"]
    assert os.path.isdir(own) and len(os.fsencode(own)) > agenttmp.TMP_MOST
    report = doctor.diagnose(str(lab.root), dict(os.environ), lab.root)
    assert [check["detail"] for check in report["checks"] if check["name"] == "lane.tmp"] == [
        f"{lane}'s agent keeps its temporary files outside its own folder, as {own} is "
        f"{len(os.fsencode(own))} bytes, past the 58 that leave a socket's path under it room: it uses its "
        f"default, {tmp}, which its retire deletes"
    ]
    (tmp / "session").mkdir(parents=True)
    assert steward("lane", "retire", lane, cwd=lab.root).returncode == 0
    assert not os.path.lexists(tmp) and not os.path.lexists(own)


@pytest.mark.parametrize("path", ["lane send", "watch lanes", "its supervisor"])
@pytest.mark.parametrize("lab", ["at the bound", "past the bound"], indirect=True)
def test_every_run_of_a_plain_lanes_agent_gets_the_temporary_roots_its_record_names(lab, monkeypatch, path):
    # The record says what the agent got (#427): its start and each relaunch, by `lane send`, `watch lanes` or
    # its supervisor's own, give the agent exactly the temporary roots its first spawn recorded, each set or
    # unset, whatever the relauncher's environment, so its retire deletes what the agent used. At the bound
    # (`agenttmp.TMP_MOST`) the agent's own directory leaves the longest socket found under one, Chromium's
    # ProcessSingleton's, room in macOS's 104 bytes; a byte past it, the agent keeps its default.
    for name in ("start", "start-tmp", "elsewhere"):
        (lab.tmp / name).mkdir()
    monkeypatch.setenv("TMPDIR", str(lab.tmp / "start"))
    monkeypatch.setenv("TMP", str(lab.tmp / "start-tmp"))
    monkeypatch.delenv("TEMP", raising=False)
    started = {name: os.environ.get(name) for name in TMP_NAMES}
    lane = lab.started("--kind", "author")
    lab.wait_unlocked(lane, "lane.exited")
    record, own = lanerecord.owned(lab.root, lane), os.path.realpath(agenttmp.own_tmp(lab.root, lane))
    if len(os.fsencode(own)) == 58:
        given, tmp = {**started, "CLAUDE_CODE_TMPDIR": own, "TMPDIR": own}, [own]
        chromium = Path(own, "org.chromium.Chromium.XXXXXX", "SingletonSocket")
        chromium.parent.mkdir()
        with socket.socket(socket.AF_UNIX) as bound:
            bound.bind(str(chromium))
        assert len(os.fsencode(chromium)) == 103
    else:
        assert len(os.fsencode(own)) == 59
        slug = re.sub("[^a-zA-Z0-9]", "-", os.path.realpath(record["worktree"]))
        given = started
        default = os.path.join(os.path.realpath(started["CLAUDE_CODE_TMPDIR"]), f"claude-{os.getuid()}")
        tmp = [own, os.path.join(default, slug)]
    assert record["tmp"] == tmp
    monkeypatch.delenv("CLAUDE_CODE_TMPDIR")
    monkeypatch.delenv("TMP")
    monkeypatch.setenv("TMPDIR", str(lab.tmp / "elsewhere"))
    monkeypatch.setenv("TEMP", str(lab.tmp / "elsewhere"))
    if path == "lane send":
        sent = steward("lane", "send", lane, "--body", "go on", cwd=lab.root)
        assert sent.returncode == 0, sent.stderr
    else:
        lanes.append(lab.root, lane, "lane.message", {"text": "go on"}, os.environ, by="root")
    if path == "watch lanes":
        assert plainrelaunch.relaunch(lab.root, dict(os.environ), lanes.read(lab.root, lane))
    elif path == "its supervisor":
        supervised = supervise(lab, lane, lane, "--relaunch", env=lab.lane_env(lane))
        assert supervised.returncode == 0, supervised.stderr
    lab.wait_unlocked(lane, "lane.exited", 2)
    agents = [{name: lab.call(number)["env"].get(name) for name in TMP_NAMES} for number in (1, 2)]
    assert agents == [given, given] and lanerecord.owned(lab.root, lane)["tmp"] == tmp


@pytest.mark.parametrize("lab", ["owner"], indirect=True)
def test_doctor_words_a_lane_started_before_427_as_such_and_its_first_relaunch_records_its_default(
    lab,
):
    # A plain lane a steward before #427 started has no own temporary directory, as no start tried to make
    # one: its first relaunch since records what its agent uses, which `doctor` names with that cause, never
    # as one that could not be made (#427).
    lane = lab.started("--kind", "author")
    lab.wait_unlocked(lane, "lane.exited")
    os.rmdir(agenttmp.own_tmp(lab.root, lane))  # as a start before #427 wrote, at the owner's root
    lanerecord.update_record(lab.root, lane, tmp=None, tmp_env=None, tmp_own=None)
    tree = os.path.realpath(lanerecord.owned(lab.root, lane)["worktree"])
    top = Path(os.path.realpath(os.environ["CLAUDE_CODE_TMPDIR"]), f"claude-{os.getuid()}")
    tmp = top / re.sub("[^a-zA-Z0-9]", "-", tree)
    sent = steward("lane", "send", lane, "--body", "go on", cwd=lab.root)
    assert sent.returncode == 0, sent.stderr
    lab.wait_unlocked(lane, "lane.exited", 2)
    assert lanerecord.owned(lab.root, lane)["tmp"] == [str(tmp)]
    report = doctor.diagnose(str(lab.root), dict(os.environ), lab.root)
    assert [check["detail"] for check in report["checks"] if check["name"] == "lane.tmp"] == [
        f"{lane}'s agent has no folder of its own, as an older steward started it: it uses its default, "
        f"{tmp}, which its retire deletes"
    ]


@pytest.mark.parametrize("lab", ["owner"], indirect=True)
def test_a_link_at_a_lanes_temporary_directory_is_refused_as_a_link_and_keeps_the_lane_stopped(lab):
    # As for a dirty worktree, the lane stays stopped, its refusal naming the link, through which nothing is
    # deleted, and the next retire, once that is cleared, retires it (#427). What is there after, as a retire
    # before #427 left Claude Code's, the lane's retire again deletes, as `doctor` says (`lane.tmp`).
    lane = lab.started("--kind", "author")
    lab.wait_unlocked(lane, "lane.exited")
    tmp, outside = Path(*lanerecord.owned(lab.root, lane)["tmp"]), lab.tmp / "outside"
    (outside / "kept").mkdir(parents=True)
    tmp.rmdir()
    tmp.symlink_to(outside)
    kept = steward("lane", "retire", lane, cwd=lab.root)
    assert kept.returncode == 1 and kept.stderr == (
        f"steward lane retire: stopped {lane}, not retired: could not remove its agent's temporary directory "
        f"{tmp}: {tmp} is a link, and steward deletes nothing through it; clear that, then retire the lane\n"
    )
    assert lab.status(lane) == "stopped" and (outside / "kept").is_dir()
    tmp.unlink()
    assert steward("lane", "retire", lane, cwd=lab.root).returncode == 0
    assert lab.status(lane) == "retired" and (outside / "kept").is_dir()
    (tmp / "session").mkdir(parents=True)
    assert steward("lane", "retire", lane, cwd=lab.root).returncode == 0 and not os.path.lexists(tmp)


def test_claude_codes_own_directory_for_a_tree_is_found_under_the_sandbox_and_removed_on_macos_too(
    tmp_path, monkeypatch
):
    # As Claude Code 2.1.316's JS names it (`b0`), for an Orca lane or a record from before #427: an astral
    # character is two UTF-16 units, so two `-`; past 200 units, the first 200, a `-` and the absolute value
    # of the path's signed 32-bit hash in base 36. An Orca lane's agent has the Orca app's environment, never
    # the TMPDIR Claude Code's sandbox gives the coordinator's commands (`SANDBOX_RUNTIME`): on Linux, which
    # cannot say what the app's was, each root it may be, under each of which a retire deletes the tree's
    # directory alone; on macOS, the per-user one launchd gives every app as TMPDIR, by confstr, ending in a
    # `/`, which /var's link leads to under /private/var. Claude Code resolves its root there, and steward,
    # without O_PATH, deletes by that path. A plain lane's agent has the environment its spawn gives it: its
    # record from before #427, which names none, is derived by its own environment's root, on both systems.
    monkeypatch.setattr(sys, "platform", "linux")
    scratch = Path(os.path.realpath(tmp_path))

    def named(tree, environ, **given):
        return agenttmp.agent_tmp({"agent": "claude", "worktree": tree, "resolved": tree, **given}, environ)

    top, long = scratch / f"claude-{os.getuid()}", "/home/a/" + "x" * 250
    assert named("/home/\U0001f600/proj", {"CLAUDE_CODE_TMPDIR": str(scratch)}) == [top / "-home----proj"]
    assert named(long, {"TMPDIR": str(scratch)}) == [
        top / f"{re.sub('[^a-zA-Z0-9]', '-', long)[:200]}-u8w88h"
    ]
    sandboxed = {"SANDBOX_RUNTIME": "1", "TMPDIR": "/tmp/claude"}
    default = Path(os.path.realpath("/tmp"), top.name, "-w")
    assert named("/w", {**sandboxed, "TMP": str(scratch)}) == [top / "-w", default]
    plain_own = [Path(os.path.realpath("/tmp/claude"), top.name, "-w")]
    assert named("/w", sandboxed, backend="plain") == plain_own
    held = [scratch / "a" / top.name / "-w", scratch / "b" / top.name / "-w"]
    for each in (*held, held[0].with_name("-w-2")):
        (each / "session").mkdir(parents=True)
    assert laneremove.agent_tmp({"agent": "claude", "tmp": list(map(str, held))}, {}) == []
    assert not any(map(os.path.lexists, held)) and (held[0].with_name("-w-2") / "session").is_dir()
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.delattr(os, "O_PATH", raising=False)
    monkeypatch.setattr(os, "O_NOFOLLOW_ANY", 0, raising=False)  # Linux has none; the path is real
    monkeypatch.setattr(filesystem, "mounted", lambda path: None)  # nor a Mac's `mount`
    folders = f"{scratch}/var/folders/zz/T/"
    monkeypatch.setattr(os, "confstr", lambda name: folders if name == 65537 else pytest.fail(name))
    (scratch / "private" / "var" / "folders" / "zz" / "T").mkdir(parents=True)
    (scratch / "var").symlink_to(scratch / "private" / "var")
    tree = scratch / "Users" / "owner" / "Projects" / "app" / "local" / "worktrees" / "lane_01MAC"
    tree.mkdir(parents=True)
    launch = {"agent": "claude", "worktree": str(tree), "resolved": str(tree)}
    mine = (
        scratch
        / "private"
        / "var"
        / "folders"
        / "zz"
        / "T"
        / top.name
        / re.sub("[^a-zA-Z0-9]", "-", str(tree))
    )
    other = mine.with_name(f"{mine.name}-2")
    for each in (mine, other):
        (each / "session").mkdir(parents=True)
    os.chmod(mine / "session", 0)
    try:
        assert agenttmp.agent_tmp(launch, sandboxed) == [mine]
        assert named("/w", sandboxed, backend="plain") == plain_own
        assert laneremove.agent_tmp(launch, sandboxed) == []
    finally:
        with contextlib.suppress(OSError):
            os.chmod(mine / "session", 0o700)
    assert not os.path.lexists(mine) and (other / "session").is_dir()


def test_a_retire_deletes_its_sessions_scratchpads_and_none_whose_owner_it_cannot_tell(tmp_path):
    # Claude Code 2.1.346 names a session's scratchpad by its id alone (#589); the first id's is what Claude
    # made for it. Each session of the lane's counts, named by its transcript or only by the tree's own
    # directory, at mode 000 too, which stays while a scratchpad cannot be deleted. Nothing is deleted by a
    # look that fails, in a config directory without transcripts, or while Claude keeps every tree's in one
    # folder, nor, or its mode changed, through a link above, where a lane with nothing left there retires.
    # Kept: a live lane's, the coordinator's, though the lane's directory names its id, one whose transcript
    # is in two projects, one that only another tree's directory names too, and one nothing accounts for.
    top = Path(os.path.realpath(tmp_path), f"claude-{os.getuid()}")
    projects = tmp_path / "home" / ".claude" / "projects"
    ours, live, root = "-root-local-worktrees-lane-01A", "-root-local-worktrees-lane-01B", "-root"
    uuids = [f"7b782758-8ace-4422-b0a1-8ce02a08c35{digit}" for digit in "abcdef0"]
    transcribed, unprompted, living, coordinator, moved, visiting, _ = uuids
    made = {}
    for session in uuids:
        number = int.from_bytes(hashlib.sha256(session.encode()).digest()[:8], "big")
        made[session] = top / "s" / str(number)[-12:]
        (made[session] / "sealed").mkdir(parents=True)
    assert made[transcribed].name == "347503001470"
    for slug, session in (
        (ours, transcribed),
        (live, living),
        (root, coordinator),
        (ours, moved),
        (root, moved),
    ):
        (projects / slug).mkdir(parents=True, exist_ok=True)
        (projects / slug / f"{session}.jsonl").touch()
    for slug, session in (
        (ours, unprompted),
        (ours, coordinator),
        (live, living),
        (ours, visiting),
        (live, visiting),
    ):
        (top / slug / session).mkdir(parents=True)
    launch, environ = {"agent": "claude", "tmp": [str(top / ours)]}, {"HOME": str(tmp_path / "home")}
    shared = {"CLAUDE_CONFIG_DIR": str(projects.parent), "CLAUDE_CODE_PROJECT_DIR_NAME": "shared"}
    for elsewhere, said in (
        ({"CLAUDE_CONFIG_DIR": str(tmp_path)}, f"It could not look up: {tmp_path / 'projects'}"),
        (shared, "CLAUDE_CODE_PROJECT_DIR_NAME has Claude keep every tree's transcripts in one folder"),
    ):
        (left,) = laneremove.agent_tmp(launch, elsewhere)
        assert said in "".join(left) and (top / ours / unprompted).is_dir()
        assert all(map(os.path.lexists, made.values()))
    os.chmod(made[transcribed] / "sealed", 0)
    os.chmod(top / ours, 0)
    for unread in (projects / root, projects):  # whether another names a session, then which are the lane's
        os.chmod(unread, 0)
        try:
            (left,) = laneremove.agent_tmp(launch, environ)
        finally:
            os.chmod(unread, 0o700)
        assert "could not tell" in "".join(left) and f"It could not look up: {unread}" in "".join(left)
        assert all(map(os.path.lexists, made.values())) and (top / ours / unprompted).is_dir()
    link = made[unprompted]
    link.rename(tmp_path / "outside")
    link.symlink_to(tmp_path / "outside")
    (left,) = laneremove.agent_tmp(launch, environ)
    assert f"{link} is a link" in "".join(left) and (top / ours / unprompted).is_dir()
    link.unlink()
    (tmp_path / "outside").rename(link)
    os.chmod(top / ours, 0)
    assert laneremove.agent_tmp(launch, environ) == []
    gone = [top / ours, made.pop(transcribed), made.pop(unprompted)]
    assert not any(map(os.path.lexists, gone))
    assert all((path / "sealed").is_dir() for path in made.values()) and (top / live / living).is_dir()
    top.rename(tmp_path / "disk")
    top.symlink_to(tmp_path / "disk")
    assert laneremove.agent_tmp(launch, environ) == []
    for path in gone[:2]:
        path.mkdir(0o500)
        (left,) = laneremove.agent_tmp(launch, environ)
        assert f"{top} is a link" in "".join(left) and stat.S_IMODE(path.stat().st_mode) == 0o500
        path.rmdir()
