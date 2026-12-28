"""Steward's own tmux server for a project (`plaintmux`): a root short enough for its socket, a socket that
never answers blocking no command, and a lane an earlier steward started reached on its server after the
upgrade."""

import contextlib
import hashlib
import json
import os
import socket
import subprocess
import threading
import time
from pathlib import Path

import plainfixtures
import pytest
from helpers import steward
from lanefixtures import CHOSEN, HAS_TMUX
from plainfixtures import use_tmux

from steward import cli, doctor, lanelock, lanerecord, lanes, lanewatch, plainspawn, plaintmux

# The fixtures of the plain lane tests
lab = plainfixtures.lab


@pytest.mark.parametrize("lab", ["socket at the bound", "socket past"], indirect=True)
def test_a_plain_lane_on_tmux_starts_only_at_a_root_short_enough_for_its_servers_socket(lab, monkeypatch):
    # Steward's tmux server listens in the root (`plaintmux.server`), at a socket whose path takes at most 103
    # bytes, macOS's bound (`plaintmux.SOCKET_MOST`). At a deeper root, `lane start` refuses before tmux runs,
    # naming the bound and how long a root may be, and `doctor` says so, never tmux's own error (#449).
    lab.configure(backend="plain")
    lab.set_behaviour("exit 0")
    use_tmux(monkeypatch, lab)
    started = lab.start("--kind", "author")
    report = doctor.diagnose(str(lab.root), dict(os.environ), lab.root)
    named = [check["detail"] for check in report["checks"] if check["name"] == "tmux.server"]
    if len(os.fsencode(lab.tmux_socket)) == plaintmux.SOCKET_MOST:
        assert (started.returncode, named) == (0, []), started.stderr
    else:
        said = (
            f"steward's tmux server for this project cannot listen at {lab.tmux_socket}: a socket's path "
            "takes at most 103 bytes, and that one is 104; move the project to a root of at most 84 bytes"
        )
        assert started.returncode == 1 and said in started.stderr
        assert named == [f"{said}; until then, `lane start` refuses"]


@contextlib.contextmanager
def unanswered(path, seconds):
    """A listener at `path`, tmux's socket, that accepts every connection and answers none, as a lane that can
    write /tmp may plant (#231); once `seconds` pass it closes them, so a test of a bound fails on its clock
    then, rather than hang."""
    listener, held, stop = socket.socket(socket.AF_UNIX), [], threading.Event()
    listener.bind(str(path))
    listener.listen()
    listener.settimeout(0.05)
    began = time.monotonic()

    def serve():
        while not stop.is_set():
            with contextlib.suppress(TimeoutError):
                held.append(listener.accept()[0])
            while held and time.monotonic() - began > seconds:
                held.pop().close()

    server = threading.Thread(target=serve, daemon=True)
    server.start()
    try:
        yield
    finally:
        stop.set()
        server.join()
        for connection in held:
            connection.close()
        listener.close()
        path.unlink()


@pytest.mark.parametrize("lab", ["owner"], indirect=True)  # for steward's tmux socket
@pytest.mark.parametrize("call", ["new-session", "kill-session"])
def test_a_tmux_socket_that_never_answers_blocks_no_command(lab, monkeypatch, capsys, call):
    # A lane that can write /tmp, as a Codex lane's sandbox can, may plant a socket at tmux's path that
    # accepts and never answers: `lane start`'s new-session and `lane retire`'s kill-session each refuse in
    # one line once their bound passes, leaving the lane's lock free, with a remedy that names only steward's
    # own server, never the owner's, which no lane session or remedy reaches (#231). A start whose
    # new-session timed out may have launched its agent, so it keeps the worktree; a retire whose kill-session
    # timed out records the lane stopped, so the watcher never relaunches it.
    lab.configure(backend="plain")
    monkeypatch.chdir(lab.root)
    if not HAS_TMUX:
        pytest.skip("tmux is not on PATH")
    # The owner's own server, at tmux's default socket in the test's tmux directory.
    owner = Path(os.environ["TMUX_TMPDIR"], f"tmux-{os.getuid()}", "default")
    owner.parent.mkdir(mode=0o700)
    if call == "new-session":
        monkeypatch.delenv("STEWARD_TMUX")
        lab.tmux_socket.parent.mkdir(mode=0o700)
        (lab.tmp / "spec.md").write_text("Do the thing.")
        command = ["lane", "start", *CHOSEN, "--kind", "author", "--spec", str(lab.tmp / "spec.md")]
    else:
        use_tmux(monkeypatch, lab)
        lab.set_behaviour("sleep 600")
        lane = lab.started("--kind", "author")
        lanes.append(lab.root, lane, "lane.message", {"text": "go on"}, os.environ, by="root")
        command = ["lane", "retire", lane]
        # The test's server goes on at another name, so the planted socket is all a tmux of steward's reaches.
        moved = lab.tmux_socket.with_name("moved")
        lab.tmux_socket.rename(moved)
    subprocess.run(["tmux", "-S", owner, "new-session", "-d", "-s", "owners"], check=True)
    monkeypatch.setattr(plaintmux, "TMUX_WAIT", 1)
    try:
        began = time.monotonic()
        with unanswered(lab.tmux_socket, 10):
            code = cli.main(command)
        assert time.monotonic() - began < 10
        (refusal,) = capsys.readouterr().err.splitlines()
        again = plaintmux.TMUX_AGAIN.get(call, "; then try again")
        said = f"tmux {call} gave no answer in 1 s{plaintmux.TMUX_FIX.format(path=lab.tmux_socket)}{again}"
        assert code == 1 and said in refusal and "default" not in refusal
        if call == "new-session":
            lane = lab.events()[-1]["subject"].removeprefix("lane:")
            record = lanerecord.owned(lab.root, lane)
            assert record["launched"] and Path(record["worktree"]).is_dir()
            assert refusal.endswith(
                f"{said}; left for `steward lane retire {lane}`: the worktree "
                f"{record['worktree']}, where its agent may still write"
            )
        else:
            assert lab.status(lane) == "stopped"
        with lanelock.locked(lab.root, lane, wait=0) as free:
            assert free
        if call == "kill-session":
            moved.rename(lab.tmux_socket)
            lanewatch._tick_lanes(lab.root, dict(os.environ))  # leaves the lane its retire stopped
            assert lab.kinds(lane).count("lane.supervisor") == 1
            assert cli.main(command) == 0 and lab.status(lane) == "retired"
        listed = subprocess.run(["tmux", "-S", owner, "ls", "-F", "#{session_name}"], capture_output=True)
        assert listed.stdout.decode().split() == ["owners"]
    finally:
        subprocess.run(["tmux", "-S", owner, "kill-server"], capture_output=True)
        if call == "kill-session" and moved.exists():
            moved.rename(lab.tmux_socket)  # for the lab's own teardown to kill


@pytest.mark.folding
def test_a_tmux_lane_an_earlier_steward_started_is_reached_on_its_server_after_the_upgrade(
    lab, folding, monkeypatch
):
    # Before #228 steward named the root as it was given (`samefile.real`), and a lane's tmux server after it:
    # an owner's STEWARD_PROJECT in another case than the disk's started lanes on that text's server. The
    # upgraded steward names the root by the disk's names, and still reaches such a lane on the server it
    # started on, never moving or orphaning it: a new-session cut off before tmux answered (#231) is resolved
    # there, and `steward lane show` names that server from the record, for the owner to attach to.
    if not HAS_TMUX:
        pytest.skip("tmux is not on PATH")
    monkeypatch.delenv("STEWARD_TMUX")
    monkeypatch.setenv("STEWARD_PROJECT", str(lab.root.with_name(lab.root.name.upper())))
    monkeypatch.chdir(lab.root)
    lab.set_behaviour("exec sleep 60")
    (lab.tmp / "spec.md").write_text("Do the thing.")
    with monkeypatch.context() as earlier:  # the earlier steward's root, as given, and its events, no server
        earlier.setattr("steward.project.stored", lambda path: Path(os.path.realpath(path)))
        record = lanerecord.update_record  # and named no server on record: its lane's is reached by -L
        earlier.setattr(
            lanerecord, "update_record", lambda *args, server=None, **changes: record(*args, **changes)
        )
        assert (
            cli.main(["lane", "start", *CHOSEN, "--kind", "author", "--spec", str(lab.tmp / "spec.md")]) == 0
        )
    lane = lab.events()[0]["subject"].removeprefix("lane:")
    started = lanerecord.owned(lab.root, lane)["supervisor"]
    try:
        cut = {"via": "tmux", "tmux": started["tmux"], "sent": int(time.time())}
        lanerecord.update_record(lab.root, lane, supervisor=cut)
        plainspawn.resolve(lab.root, lane, dict(os.environ))
        assert lanerecord.owned(lab.root, lane)["supervisor"]["pid"] == started["pid"]
        server = json.loads(steward("lane", "show", lane, "--json", cwd=lab.root).stdout)["lane"]["server"]
        given = os.fsencode(os.path.realpath(lab.root.with_name(lab.root.name.upper())))
        sockets = Path(os.path.realpath(os.environ["TMUX_TMPDIR"]), f"tmux-{os.getuid()}")
        assert server == str(sockets / ("steward-" + hashlib.sha256(given).hexdigest()[:16]))  # main's
        attach = ["tmux", "-S", server, "has-session", "-t", f"={started['tmux']}"]
        assert subprocess.run(attach, capture_output=True).returncode == 0
    finally:  # whichever servers the lane's tmux calls made, all in the test's own tmux directory
        for server in Path(os.environ["TMUX_TMPDIR"], f"tmux-{os.getuid()}").iterdir():
            subprocess.run(["tmux", "-S", str(server), "kill-server"], capture_output=True)
