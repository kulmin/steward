"""`steward lane supervise` (`plainsupervise`): a reply delivered while its agent exits, the agent's output
teed without a secret its last line holds or a child that keeps it open, and each launch or relaunch that
fails (a log it cannot open, an agent that cannot start, a brief or a link it refuses) one exit in one line,
said once, on either backend."""

import os
import shutil
import signal
import subprocess

import plainfixtures
import pytest
from helpers import steward
from plainfixtures import use_tmux
from systemfixtures import needs
from wording import GITHUB_TOKEN, WITHHELD

from steward import (
    blobs,
    dispatch,
    lanelock,
    lanerecord,
    lanes,
    lanewatch,
    log,
    plainrelaunch,
    plainspawn,
    plainsupervise,
    process,
)
from steward.safefiles import REMEDY

# The fixtures of the plain lane tests
lab = plainfixtures.lab


def test_a_reply_written_while_the_agent_is_still_exiting_is_delivered_by_its_supervisor(lab):
    release, asked = lab.tmp / "release", lab.tmp / "asked"
    lab.set_behaviour(
        f"""
        if [ "$1" = 1 ]; then
            steward lane ask --question "ok?" --wait 0
            touch {asked}
            while [ ! -e {release} ]; do sleep 0.05; done
            exit 0
        fi
        steward lane heartbeat --phase resumed
        """
    )
    lane = lab.started("--kind", "author")
    lab.wait(asked.exists, what="the lane's ask", lane=lane)  # replied after it, the reply stays unread
    assert steward("lane", "reply", lane, "--body", "while exiting", cwd=lab.root).returncode == 0
    release.touch()
    lab.wait_kind(lane, "lane.heartbeat")
    kinds = lab.kinds(lane)
    assert "lane.exited" not in kinds[: kinds.index("lane.resumed")]
    assert "while exiting" in lab.call(2)["stdin"]


@pytest.mark.parametrize("before", [" ", "\\n"], ids=["text", "JSON"])
def test_an_agent_whose_last_line_holds_a_secret_still_exits_without_it(lab, before):
    # The error's cut keeps the line's first `head` bytes, which end in the token's first 19 characters, a
    # prefix too short for its pattern, and its last: the line is withheld by the whole. So is one with the
    # token right after an escaped line break, as an agent that prints JSON writes it (#861).
    head = (log.ERROR_BYTES - len(log.CUT.encode())) // 2
    said = f"{0:0{head - 19 - len(before)}}{before}{GITHUB_TOKEN} {0:0{log.ERROR_BYTES}}"
    lab.set_behaviour(f"printf '%s\\n' '{said}'; exit 1")
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.exited")
    exited = next(event["data"] for event in lab.events(lane) if event["kind"] == "lane.exited")
    assert "GitHub token" in exited["error"] and "ghp_" not in exited["error"]
    assert lab.status(lane) == "exited"


# Lines from 2 up and `the end`, as many as the pipe on its stdout holds (a page where its size is unknown),
# so it never blocks; the last number goes to the file it names.
FILLS_ITS_PIPE = """python3 -c 'import fcntl, sys
room = (fcntl.fcntl(1, fcntl.F_GETPIPE_SZ) if hasattr(fcntl, "F_GETPIPE_SZ") else 4096) - len("the end")
said = "".join(f"{n}\\n" for n in range(2, 20000))
said = said[: said.rindex("\\n", 0, room) + 1]
open(sys.argv[1], "w").write(said.split()[-1])
sys.stdout.write(said + "the end")'"""


def test_a_child_the_agent_left_holding_its_output_neither_holds_back_its_exit_nor_outlives_a_retire(lab):
    # The supervisor waited for the pipe's end, which a child the agent left (`server &`) holds (#330). It
    # stops while the agent writes and exits, so every line is still in the pipe when it reads again: on a
    # 64 KiB pipe, more than its one read before it sees the exit takes (32 KiB), which ends inside a line,
    # so the drain carries that line's head.
    needs("/proc")
    go, agent, leftover, last = lab.tmp / "go", lab.tmp / "agent", lab.tmp / "leftover", lab.tmp / "last"
    lab.set_behaviour(
        f"""
        while [ ! -e {go} ]; do sleep 0.05; done
        sleep 600 &
        echo $! > {leftover}
        {FILLS_ITS_PIPE} {last}
        echo $PPID > {agent}
        exit 1
        """
    )
    lane = lab.started("--kind", "author")
    lab.wait(lambda: lab.call(1), what="the agent", lane=lane)
    (supervisor,) = [event["data"]["pid"] for event in lab.events(lane) if event["kind"] == "lane.supervisor"]
    os.kill(supervisor, signal.SIGSTOP)
    try:
        go.touch()
        pid = int(lab.wait(lambda: agent.exists() and agent.read_text().strip(), what="the agent's pid"))
        lab.wait(lambda: process.start_time(pid) is None, what="the agent's exit")
    finally:
        os.kill(supervisor, signal.SIGCONT)
    lab.wait_kind(lane, "lane.exited")
    sleep = int(leftover.read_text())
    assert process.start_time(sleep) is not None  # the exit never waited for it
    log = (dispatch.worktrees_dir(lab.root) / f"{lane}.log").read_text()
    assert "".join(f"{number}\n" for number in range(2, int(last.read_text()) + 1)) + "the end" in log
    exited = next(event["data"] for event in lab.events(lane) if event["kind"] == "lane.exited")
    assert exited["code"] == 1 and exited["error"] == "the end"
    retired = steward("lane", "retire", lane, cwd=lab.root)
    assert retired.returncode == 0, retired.stderr
    lab.wait(lambda: process.start_time(sleep) is None, what="the leftover's end")


@pytest.mark.parametrize("lab", ["owner"], indirect=True)  # for steward's tmux socket
@pytest.mark.parametrize("plant", ["link", "directory"])
@pytest.mark.parametrize("launch", ["background", "tmux"])
def test_a_log_no_supervisor_can_open_is_one_exit_per_relaunch_said_once_on_either_backend(
    lab, monkeypatch, capsys, launch, plant
):
    # A supervisor in tmux opened the log only itself, so its failure recorded nothing and the watcher
    # started a new session every tick (#234): on both backends each relaunch is refused, counted as one that
    # died, and said once, and none follows the limit.
    if launch == "tmux":
        use_tmux(monkeypatch, lab)
    lab.set_behaviour("exit 0")
    lane = lab.started("--kind", "author")
    lab.wait_unlocked(lane, "lane.exited")
    log = dispatch.worktrees_dir(lab.root) / f"{lane}.log"
    log.unlink()
    log.symlink_to(lab.tmp / "outside") if plant == "link" else log.mkdir()
    lanes.append(lab.root, lane, "lane.message", {"text": "go on"}, os.environ, by="root")
    capsys.readouterr()
    for _ in range(lanes.MAX_DELIVERIES + 1):
        plainrelaunch.relaunch(lab.root, dict(os.environ), lanes.read(lab.root, lane))
    rows = lanes.history(lab.root, lane)
    exits = [row for row in rows if row["kind"] == "lane.exited" and row["actor"] == "monitor:lanes"]
    assert len(exits) == lanes.MAX_DELIVERIES and not lanes.read(lab.root, lane).deliverable()
    assert [row["kind"] for row in rows].count("lane.supervisor") == 1  # only the start's
    said = (
        f"{log} is a link, so steward does not use it: {REMEDY}. It leads to: {lab.tmp / 'outside'}"
        if plant == "link"
        else f"{log} is a link, a FIFO or another file steward did not make: remove it, and steward makes it"
        " anew"
    )
    line = f"steward watch lanes: {lane}: the lane's supervisor could not start: {said}"
    assert capsys.readouterr().err.splitlines() == [line] * lanes.MAX_DELIVERIES
    assert not (lab.tmp / "outside").exists()


@pytest.mark.parametrize(
    ("launch", "gone"), [("tmux", "worktree"), ("background", "agent"), ("tmux", "agent")]
)
@pytest.mark.parametrize("lab", ["owner"], indirect=True)  # for steward's tmux socket
def test_an_agent_that_cannot_start_is_one_exit_per_relaunch_said_once_on_either_backend(
    lab, monkeypatch, capsys, launch, gone
):
    # A supervisor whose agent could not start wrote only its traceback to the log (#237): tmux starts it in
    # HOME when the worktree is gone, and neither backend checks the agent's executable at a relaunch. Each
    # relaunch is one exit, counted toward the limit and said once, as a refused spawn's: one line each.
    if launch == "tmux":
        use_tmux(monkeypatch, lab)
    lab.set_behaviour("exit 0")
    lane = lab.started("--kind", "author")
    lab.wait_unlocked(lane, "lane.exited")
    record = lanerecord.owned(lab.root, lane)
    missing = record["worktree"] if gone == "worktree" else record["argv"][0]
    shutil.move(missing, lab.tmp / "moved")  # from the short root's filesystem too
    lanes.append(lab.root, lane, "lane.message", {"text": "go on"}, os.environ, by="root")
    capsys.readouterr()
    for attempt in range(lanes.MAX_DELIVERIES):
        assert plainrelaunch.relaunch(lab.root, dict(os.environ), lanes.read(lab.root, lane))
        lab.wait_unlocked(lane, "lane.exited", count=attempt + 2)
    assert not plainrelaunch.relaunch(lab.root, dict(os.environ), lanes.read(lab.root, lane))
    error = f"the agent could not start: [Errno 2] No such file or directory: '{missing}'"
    kinds = [event["kind"] for event in lab.events(lane)]
    exits = [event["data"] for event in lab.events(lane) if event["kind"] == "lane.exited"][1:]
    assert exits == [{"code": None, "error": error, "delivered": []}] * lanes.MAX_DELIVERIES
    assert kinds.count("lane.supervisor") == 1 + lanes.MAX_DELIVERIES
    assert not lanes.read(lab.root, lane).deliverable()
    lines = capsys.readouterr().err.splitlines()
    assert lines == [f"steward watch lanes: {lane}: {error}"] * lanes.MAX_DELIVERIES


@pytest.mark.parametrize(
    ("launch", "moved"), [("tmux", "executable"), ("background", "checkout"), ("tmux", "checkout")]
)
@pytest.mark.parametrize("lab", ["owner"], indirect=True)  # for steward's tmux socket
def test_a_relaunch_whose_supervisor_records_nothing_is_one_exit_per_relaunch_said_once_on_either_backend(
    lab, monkeypatch, capsys, launch, moved
):
    # `tmux new-session` exits 0 though its pane cannot exec the supervisor, as for a steward venv that moved,
    # and on either backend a steward whose checkout moved exits before its supervisor records anything: the
    # watcher relaunched such a lane every tick, counting nothing and saying nothing (#251). Each relaunch is
    # one exit, counted toward the limit and said once, and none follows the limit.
    if launch == "tmux":
        use_tmux(monkeypatch, lab)
    lab.set_behaviour("exit 0")
    lane = lab.started("--kind", "author")
    lab.wait_unlocked(lane, "lane.exited")
    if moved == "executable":
        monkeypatch.setattr(plainspawn.sys, "executable", str(lab.tmp / "moved" / "python"))
    else:
        monkeypatch.setattr(plainspawn, "CHECKOUT", lab.tmp / "moved")
    message = lanes.append(lab.root, lane, "lane.message", {"text": "go on"}, os.environ, by="root")
    capsys.readouterr()
    for _attempt in range(lanes.MAX_DELIVERIES):
        assert plainrelaunch.relaunch(lab.root, dict(os.environ), lanes.read(lab.root, lane))
        lab.wait(
            lambda: not plainspawn.running(lanerecord.owned(lab.root, lane)), what="the supervisor's end"
        )
    assert not plainrelaunch.relaunch(lab.root, dict(os.environ), lanes.read(lab.root, lane))
    error = "the lane's supervisor ended before it recorded anything; the lane's log may say why"
    exits = [event["data"] for event in lab.events(lane) if event["kind"] == "lane.exited"][1:]
    assert exits == [{"code": None, "error": error, "delivered": [message["id"]]}] * lanes.MAX_DELIVERIES
    assert lab.kinds(lane).count("lane.supervisor") == 1 + lanes.MAX_DELIVERIES
    lines = capsys.readouterr().err.splitlines()
    assert lines == [f"steward watch lanes: {lane}: {error}"] * lanes.MAX_DELIVERIES


@pytest.mark.parametrize("lab", ["owner"], indirect=True)  # for steward's tmux socket
@pytest.mark.parametrize("launch", ["background", "tmux"])
def test_a_launch_whose_brief_cannot_be_read_is_one_exit_said_once_on_either_backend(
    lab, monkeypatch, capsys, launch
):
    # A lane may rewrite the blob store between `lane start` storing the brief and its supervisor reading it,
    # which then ended in a traceback with no exit and nothing said (#245). Spawned again as a first launch,
    # once the first one's session is gone, as no first launch meets one.
    if launch == "tmux":
        use_tmux(monkeypatch, lab)
    lab.set_behaviour("exit 0")
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.exited")
    if launch == "tmux":
        gone = ["tmux", "-S", lab.tmux_socket, "has-session", "-t", f"=steward-{lane}"]
        lab.wait(lambda: subprocess.run(gone, capture_output=True).returncode, what="the session's end")
    sha = lanerecord.owned(lab.root, lane)["brief"].removeprefix(blobs.PREFIX)
    blobs.path(lab.root, sha).unlink()
    with lanelock.locked(lab.root, lane):
        plainspawn.spawn(lab.root, lane, dict(os.environ), relaunch=False)
    lab.wait_kind(lane, "lane.exited", count=2)
    refused = f"no blob {sha} in {lab.root / 'state' / 'blobs'}"
    error = f"the agent could not start: its brief cannot be read: {refused}"
    exits = [event["data"] for event in lab.events(lane) if event["kind"] == "lane.exited"]
    assert exits[1:] == [{"code": None, "error": error, "delivered": []}]
    capsys.readouterr()
    for _tick in range(2):
        lanewatch._tick_lanes(lab.root, dict(os.environ))
    assert capsys.readouterr().err.splitlines() == [f"steward watch lanes: {lane}: {error}"]


@pytest.mark.parametrize(
    "target",
    [b"outside", b"outside-\xff", b"\xffghp_" + b"A1b2" * 9],
    ids=["dangling", "not-utf-8", "secret"],
)
def test_a_supervisor_that_cannot_open_its_log_records_its_relaunch_exit(lab, target):
    # spawn opens the log first (#234), but a lane may replace it before the supervisor opens it again: with a
    # link to nothing, or to a file whose name is not UTF-8, which the record shows escaped, or withholds,
    # alone, keeping the path and the remedy (#264), when a secret follows a byte that is not UTF-8, which
    # the escape's last digit would hide from the scrub.
    if b"\xff" in target:
        needs("names of any bytes", lab.tmp)
    lab.set_behaviour("exit 0")
    lane = lab.started("--kind", "author")
    lab.wait_kind(lane, "lane.exited")
    message = lanes.append(lab.root, lane, "lane.message", {"text": "go on"}, os.environ, by="root")
    log = dispatch.worktrees_dir(lab.root) / f"{lane}.log"
    log.unlink()
    outside = lab.tmp / os.fsdecode(target)
    log.symlink_to(outside)
    kept = None if target == b"outside" else b""
    if kept is not None:
        outside.write_bytes(kept)
    secret = target.startswith(b"\xff")
    named = "withheld" if secret else f"{lab.tmp}/outside" + ("" if kept is None else "-\\xff")
    said = f"the lane's supervisor could not start: {log} is a link, so steward does not use it: {REMEDY}"
    said = (WITHHELD if secret else "") + f"{said}. It leads to: {named}"
    assert plainsupervise.supervise(lab.root, lane, dict(os.environ), relaunch=True) == 1
    exited = [event["data"] for event in lab.events(lane) if event["kind"] == "lane.exited"][-1]
    assert exited == {"code": None, "error": said, "delivered": [message["id"]]}
    assert (outside.read_bytes() if outside.exists() else None) == kept


@pytest.mark.parametrize("plant", ["log", "store", "fan-out"])
def test_a_launch_a_link_refuses_withholds_only_its_secret_shaped_target(lab, plant):
    # A lane may link the log, the blob store or a fan-out directory to a directory named like a secret: the
    # exit of the relaunch whose spawn opens that log, of the start that reads its brief and of the relaunch
    # that reads its message there withholds the target alone and still names the link and its remedy (#264).
    lab.set_behaviour("exit 0")
    lane = lab.started("--kind", "author")
    lab.wait_unlocked(lane, "lane.exited")
    message = lanes.append(lab.root, lane, "lane.message", {"text": "go on " * 1000}, os.environ, by="root")
    link = {
        "log": dispatch.worktrees_dir(lab.root) / f"{lane}.log",
        "store": lab.root / "state" / "blobs",
        "fan-out": blobs.path(lab.root, message["data"]["text"].removeprefix(blobs.PREFIX)).parent,
    }[plant]
    link.rename(lab.tmp / GITHUB_TOKEN)
    link.symlink_to(lab.tmp / GITHUB_TOKEN)
    if plant == "log":  # which spawn opens first (#234)
        plainrelaunch.relaunch(lab.root, dict(os.environ), lanes.read(lab.root, lane))
    else:  # in the supervisor its spawn recorded
        lanerecord.update_record(lab.root, lane, supervisor={"pid": os.getpid()})
        plainsupervise.supervise(lab.root, lane, dict(os.environ), relaunch=plant == "fan-out")
    cause = {
        "log": "the lane's supervisor could not start",
        "store": "the agent could not start: its brief cannot be read",
        "fan-out": "the agent could not start: a message to it cannot be read",
    }[plant]
    said = f"{WITHHELD}{cause}: {link} is a link, so steward does not use it: {REMEDY}. It leads to: withheld"
    exited = [event["data"] for event in lab.events(lane) if event["kind"] == "lane.exited"][-1]
    delivered = [] if plant == "store" else [message["id"]]
    assert exited == {"code": None, "error": said, "delivered": delivered}


@pytest.mark.parametrize("planted", [False, True], ids=["store", "planted-store"])
def test_messages_a_lane_forged_under_long_ids_are_delivered_by_a_relaunch_whose_exit_fits_its_line(
    lab, planted
):
    # A lane may forge messages to itself under ids of any length: a relaunch lists BATCH of them, which took
    # its exit past one line, to a blob a planted store refuses, and a blob the lane's state read character by
    # character, so no delivery counted toward MAX_DELIVERIES (#289). Such a message goes by its event's id.
    lab.set_behaviour("exit 0")
    lane = lab.started("--kind", "author")
    lab.wait_unlocked(lane, "lane.exited")
    by = lanes.actor(lane)
    forged = [
        lanes.append(
            lab.root, lane, "lane.message", {"text": "go on", "message": f"msg_{n:0100}"}, os.environ, by=by
        )
        for n in range(lanes.BATCH)
    ]
    if planted:
        store = lab.root / "state" / "blobs"
        store.rename(store.with_name("elsewhere"))
        store.symlink_to("elsewhere")
    log = dispatch.worktrees_dir(lab.root) / f"{lane}.log"
    log.unlink()
    log.symlink_to(lab.tmp / "outside")  # so the relaunch's supervisor cannot start, and records its exit
    assert plainsupervise.supervise(lab.root, lane, dict(os.environ), relaunch=True) == 1
    delivered = [event["data"] for event in lab.events(lane) if event["kind"] == "lane.exited"][-1][
        "delivered"
    ]
    assert delivered == [message["id"] for message in forged]
    assert lanes.read(lab.root, lane).deliveries == dict.fromkeys(delivered, 1)


def test_a_start_a_link_with_a_wide_target_refuses_records_its_exit_in_one_line(lab):
    # A link at the store whose target is as wide as a link holds, of 4-byte characters, is cut so the exit
    # still fits one line: it could not move to a blob in the store the link took (#264).
    needs("paths past 1024 bytes")
    lab.set_behaviour("exit 0")
    lane = lab.started("--kind", "author")
    lab.wait_unlocked(lane, "lane.exited")
    link, wide = lab.root / "state" / "blobs", chr(0x1F600) * 63  # 252 bytes: as long as a name may be
    link.rename(link.with_name(wide))
    link.symlink_to("/../".join([wide] * 15))
    lanerecord.update_record(lab.root, lane, supervisor={"pid": os.getpid()})  # its spawn's record names it
    assert plainsupervise.supervise(lab.root, lane, dict(os.environ), relaunch=False) == 1
    error = [event["data"] for event in lab.events(lane) if event["kind"] == "lane.exited"][-1]["error"]
    cause = (
        f"the agent could not start: its brief cannot be read: {link} is a link, so steward does not use it"
    )
    assert error.startswith(f"{cause}: {REMEDY}. It leads to: ")
    assert wide in error
