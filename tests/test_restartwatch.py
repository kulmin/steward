"""`steward watch restart` restarting the coordinator's session onto the harness installed (#631), on the fake
host of `restartfixtures`: Claude's and Codex's, in an Orca terminal, a tmux pane or none, and the session it
judges."""

import json
import os
import shlex
import signal
import subprocess
import types

import pytest
import restartfixtures
from helpers import soon, steward
from restartfixtures import NEW, OLD, logged, root_in, tmux

from steward import arming, events, launch, process, restart, restartwatch, watch

# The fixtures of the restart watcher's tests
host = restartfixtures.host


def ancestors(pid):
    while pid > 1:
        yield pid
        pid = int(
            subprocess.run(["ps", "-o", "ppid=", "-p", str(pid)], capture_output=True, text=True).stdout
        )


# Every root a watcher restarts: Claude's on either backend, Codex's in its Orca terminal (DESIGN §2, Known
# limits: nothing wakes a Codex root elsewhere, so nothing is armed for it), which `steward root` started, as
# an adopted one's version no file names
ROOTS = [("claude", "orca"), ("claude", "tmux"), ("claude", "none"), ("codex", "orca")]


@pytest.mark.parametrize(("agent", "terminal"), ROOTS, ids=["-".join(each) for each in ROOTS])
def test_a_coordinator_goes_on_resumed_on_the_harness_installed_once_it_is_between_turns(
    project, host, agent, terminal, monkeypatch
):
    monkeypatch.chdir(project)  # where a coordinator's watchers run
    # A root on a home of its own, which the shell it runs in does not name: a Claude root `steward root`
    # started with `CLAUDE_CONFIG_DIR` for that command alone
    home = host.dir / "own-claude" if (agent, terminal) == ("claude", "tmux") else None
    environ, pane = root_in(project, agent, terminal, home)
    (old,) = host.roots(1)
    record = arming.armed(project)
    assert record["pid"] == old["pid"] and old["runs"] == OLD[agent]
    alone = {**os.environ, "STEWARD_LANE": "x", "CODEX_HOME": str(host.dir / "lane")}
    lane = subprocess.Popen([host.bin / agent], env=alone, cwd=host.dir)
    soon(lambda: len(host.starts()) == 2, "the lane's agent")
    message = {"message": "msg_1", "type": "status", "body": "hi"}  # a delivery that arrives meanwhile
    events.append(project, "inbox.message", actor="monitor:inbox", data=message, environ=environ)

    restartwatch._tick(project, environ)  # nothing newer is installed
    host.installed(agent, NEW[agent])
    # It goes on in another conversation, in a turn, while the one it started with is between turns
    live = host.another(old)
    restartwatch._tick(project, environ)
    host.turn(live, on=False)
    if terminal == "orca":  # one begins as Orca shows its terminal, the last call before the end
        host.begin("show", live)
        restartwatch._tick(project, environ)
        assert "session" not in restart.tried(project)
        host.turn(live, on=False)
    with restart.held_off(project):  # the coordinator starts or retires a lane
        restartwatch._tick(project, environ)
        assert len(host.starts()) == 2 and arming.armed(project)["pid"] == old["pid"]

    if terminal == "tmux":  # the owner scrolled its pane back, into copy mode, which takes keys as its own
        tmux("copy-mode", "-t", pane)
    restartwatch._tick(project, environ)
    new = host.starts()[-1]
    assert len(host.starts()) == 3 and new["runs"] == NEW[agent]
    resume = "--resume" if agent == "claude" else "resume"
    assert new["args"][-3:] == [resume, live["sid"], launch.AGAIN.format(agent=agent)]
    assert new["cwd"] == str(project) and new["home"] == old["home"]  # in the root, on its own home
    soon(lambda: (now := arming.armed(project)) and now["pid"] == new["pid"], "the new root on record")
    assert not process.alive(old["pid"], record["started"])

    def children():
        return host.pids("children")

    assert not process.alive(children()[0], process.start_time(children()[0]))  # the old session's ended
    assert process.alive(lane.pid, process.start_time(lane.pid))  # a lane runs on, on its harness
    relaunched = host.pids("relaunched")[0]  # by the old root's watcher, which ends by itself
    assert process.alive(relaunched, process.start_time(relaunched))

    # In its terminal, or a new tmux session; where the coordinator goes on as one: its adoption is ready,
    # a Claude root's relay is to be armed again, as none runs, and each watcher runs for it alone.
    shells = dict(
        line.split() for line in tmux("list-panes", "-a", "-F", "#{pane_id} #{pane_pid}").splitlines()
    )
    (runs,) = (each for each, shell in shells.items() if int(shell) in ancestors(new["pid"]))
    assert runs == pane if pane else len(shells) == 1
    said = host.dir / f"adopt.{new['pid']}"
    soon(said.exists, "its adoption")
    adoption = said.read_text()
    assert adoption.startswith(f"ready: this {agent} session (pid {new['pid']}) coordinates "), adoption
    assert ("next: arm `steward watch relay`" in adoption) is (agent == "claude")
    soon(lambda: len(children()) == 3, "the new session's child")  # the old session's, the lane's, its own
    assert process.alive(children()[2], process.start_time(children()[2]))  # one relay, the new session's
    names = [name for name in watch.instances(project) if agent == "claude" or name != "inbox"]
    soon(lambda: all(watch.running(project, name) for name in names), "its watchers")
    (done,) = logged(project, "restart.done")
    assert (done["data"]["from"], done["data"]["to"]) == (OLD[agent], NEW[agent])
    drained = steward("inbox", "drain", cwd=project).stdout  # pending still, for the new root to drain
    assert drained.startswith("DELIVERY ") and " msg_1: \n    hi\n" in drained, drained

    restartwatch._tick(project, environ)  # once per version
    assert len(host.starts()) == 3 and host.installs() == ""
    lane.terminate()
    lane.wait()


def test_a_session_that_does_not_resume_starts_afresh_and_one_that_cannot_start_is_said_once(
    project, host, monkeypatch
):
    # The resumed start ends without running, as one that finds no conversation: a fresh start follows in
    # its shell. Where that ends too, steward says so once, as a RESTART line. A process of the session that
    # steward may not signal, as a root-owned `sudo` it started, runs on, and the restart names it.
    monkeypatch.chdir(project)
    monkeypatch.setattr(restart, "ENDS", ((signal.SIGTERM, 1.0), (signal.SIGKILL, 1.0)))  # for that one
    environ, _ = root_in(project, "claude", "tmux")
    host.roots(1)
    (kept,) = host.pids("children")

    def kill(pid, number):
        if pid == kept:
            raise PermissionError(1, "Operation not permitted")
        os.kill(pid, number)

    monkeypatch.setattr(restart, "os", types.SimpleNamespace(**{**vars(os), "kill": kill}))
    host.installed("claude", NEW["claude"])
    (host.dir / "resume.fails").touch()
    restartwatch._tick(project, environ)
    _, resumed, fresh = host.starts()
    assert resumed["failed"] and "--resume" in resumed["args"]
    assert not fresh["failed"] and "--resume" not in fresh["args"] and fresh["runs"] == NEW["claude"]
    assert fresh["args"][-1] == launch.AGAIN.format(agent="claude")
    (done,) = logged(project, "restart.done")
    assert ", afresh, as the resumed session ended" in done["data"]["text"]
    assert f"; its processes {kept} run on, as steward could not end them" in done["data"]["text"]
    host.roots(2)  # the fresh one adopted

    host.installed("claude", "2.1.351")
    (host.dir / "starts.fail").touch()
    restartwatch._tick(project, environ)
    restartwatch._tick(project, environ)
    assert [each["failed"] for each in host.starts()[3:]] == [True, True]
    (said,) = logged(project, "restart.failed")
    text = said["data"]["text"]
    assert "neither the resumed session nor a fresh one ran on 2.1.351" in text and "none runs" in text


@pytest.mark.parametrize("remain", ["on", "off"], ids=["dead", "gone"])
def test_the_command_is_typed_only_into_a_pane_whose_process_runs(project, host, remain):
    # A pane whose own command was the coordinator, as one a restart started a session for, ends with it:
    # dead where tmux keeps it (`remain-on-exit`), which takes keys and loses them, else gone. The next
    # restart's command runs in a new session then, on the tmux server the owner's other sessions keep.
    tmux("new-session", "-d")
    pane = tmux("new-session", "-d", "-P", "-F", "#{pane_id}", "sleep 3600")
    tmux("set-option", "-w", "-t", pane, "remain-on-exit", remain)
    os.kill(int(tmux("display-message", "-p", "-t", pane, "#{pane_pid}")), signal.SIGTERM)

    def panes():
        return tmux("list-panes", "-a", "-F", "#{pane_id}#{?pane_dead,:dead,}").split()

    soon(lambda: pane not in panes(), "its end")
    assert (f"{pane}:dead" in panes()) is (remain == "on")
    typed = host.dir / "typed"
    runs = restartwatch._type(project, dict(os.environ), pane, f"touch {shlex.quote(str(typed))}")
    assert runs != pane
    soon(typed.exists, "the command's run")


def test_the_session_judged_is_the_one_its_agent_runs_now(tmp_path):
    # Claude names the session of its process, the next after a /clear; Codex's is the one on record while
    # its rollout is the one written last, so neither a /new nor a rollout no root named is judged as it.
    # Codex's version is the one `steward root` recorded as it started it: a rollout names the one it began
    # on, which a Codex resumed on a newer one names again, so an adopted root's is none, never restarted.
    def transcript(path, *rows):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(row) + "\n" for row in rows))
        os.utime(path, (len(list(tmp_path.rglob("*.jsonl"))),) * 2)  # each written after the one before

    claude = tmp_path / "claude"
    transcript(claude / "projects/-root/before.jsonl", {"type": "user"}, {"subtype": "turn_duration"})
    transcript(claude / "projects/-root/after.jsonl", {"type": "user"})
    (claude / "sessions").mkdir()
    (claude / "sessions/7.json").write_text(
        json.dumps({"pid": 7, "sessionId": "after", "version": "2.1.347"})
    )
    judged = restartwatch._session({"agent": "claude", "pid": 7, "home": str(claude)})
    assert (judged.id, judged.version, judged.idle) == ("after", "2.1.347", False)
    assert restartwatch._session({"agent": "claude", "pid": 8, "home": str(claude)}) is None

    codex = tmp_path / "codex"
    day = codex / "sessions/2026/12/15"
    idle = [{"type": "event_msg", "payload": {"type": kind}} for kind in ("task_started", "task_complete")]
    meta = {"type": "session_meta", "payload": {"id": "first", "cli_version": "0.177.4"}}
    transcript(day / "rollout-x-first.jsonl", meta, *idle)
    record = {"agent": "codex", "pid": 7, "home": str(codex), "session": "first"}
    judged = restartwatch._session(record)
    assert (judged.id, judged.version, judged.idle) == ("first", None, True)
    # `steward root` started
    assert restartwatch._session({**record, "version": "0.178.0"}).version == "0.178.0"
    assert restartwatch._session({**record, "session": None}) is None
    transcript(day / "rollout-x-second.jsonl", {**meta, "payload": {"id": "second"}}, idle[0])
    assert restartwatch._session(record) is None
