"""`steward handoff` against a local bare origin (`lanefixtures`), a fake Syncthing REST API on loopback and
a stand-in for the vault's agent, never GitHub, a real device or the owner's Syncthing: each check refuses
at the first failure before anything changes, then the watchers stop, the vault locks, the log is flushed,
the `handoff` event is written and the lease released at its epoch, and the sync is waited for, bounded."""

import json
import os
import shutil
import socket
import subprocess
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from helpers import write_script
from lanefixtures import build, git
from test_lease import OTHER, commit, host

from steward import cli, dispatch, events, handoff, lanes, lease, process, secret, watch

ME, PEER = "MEMEMEM-AAAAAAA", "PEERPEE-BBBBBBB"
KEY = "test-api-key"


class FakeSyncthing:
    """Syncthing's REST API as handoff asks it, on 127.0.0.1: one folder holding the lab, shared with PEER.
    It answers only a request that carries the API key, and records each one."""

    def __init__(self, home, folder):
        self.requests, self.completion = [], [100.0]
        self.connected = True
        self.folders = [
            {
                "id": "projects",
                "label": "Projects",
                "path": str(folder),
                "devices": [{"deviceID": ME}, {"deviceID": PEER}],
            }
        ]
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                self.answer()

            def do_POST(self):
                self.answer()

            def answer(self):
                path, _, query = self.path.partition("?")
                fake.requests.append((self.command, path, dict(urllib.parse.parse_qsl(query))))
                if self.headers.get("X-API-Key") != KEY:
                    return self.send(403, b"forbidden")
                body = {
                    "/rest/system/status": {"myID": ME},
                    "/rest/config/folders": fake.folders,
                    "/rest/config/devices": [
                        {"deviceID": ME, "name": "here"},
                        {"deviceID": PEER, "name": "peer"},
                    ],
                    "/rest/system/connections": {"connections": {PEER: {"connected": fake.connected}}},
                    "/rest/db/scan": None,
                    "/rest/db/completion": {"completion": fake.completion[0], "needItems": 1},
                }[path]
                if path == "/rest/db/completion" and len(fake.completion) > 1:
                    fake.completion.pop(0)
                self.send(200, b"" if body is None else json.dumps(body).encode())

            def send(self, code, body):
                self.send_response(code)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.configure(home, f"127.0.0.1:{self.server.server_address[1]}")

    def configure(self, home, address):
        folder = home / ".config" / "syncthing"
        folder.mkdir(parents=True, exist_ok=True)
        gui = f'<gui enabled="true" tls="false"><address>{address}</address><apikey>{KEY}</apikey></gui>'
        (folder / "config.xml").write_text(f"<configuration>{gui}</configuration>\n")

    def asked(self, path):
        return [query for _, each, query in self.requests if each == path]


@pytest.fixture
def lab(project, tmp_path, fake_bin, monkeypatch, made):
    """The lab's root, holding the lease at epoch 1, with the clean seed clone standing in for the tool's own
    checkout, run from the root (`cli.main` in this process, so the waits can be short)."""
    lab = build(project, tmp_path, fake_bin, monkeypatch, made / "lab")
    monkeypatch.setattr(dispatch, "CHECKOUT", lab.seed)
    monkeypatch.chdir(lab.root)
    monkeypatch.setattr(handoff, "POLL", 0.05)
    return lab


@pytest.fixture
def syncthing(lab, isolated_env):
    fake = FakeSyncthing(isolated_env, lab.tmp)
    yield fake
    fake.server.shutdown()
    fake.server.server_close()


def logged(lab, kind):
    return [event for event in lab.events() if event["kind"] == kind]


def unchanged(lab):
    """Nothing of a handoff happened: the lease is held on origin, and no event of handoff's is logged."""
    released = any(line.startswith("released_at: ") for line in commit(lab.origin)[1])
    kinds = {event["kind"] for event in lab.events()}
    return not released and not kinds & {"handoff", "run.ended", "lease.released"}


def refused(capsys, *args):
    assert cli.main(["handoff", *args]) == 1
    return capsys.readouterr().err


def test_a_handoff_logs_its_event_releases_the_lease_at_its_epoch_and_waits_for_the_sync(
    lab, syncthing, capsys
):
    syncthing.completion = [40.0, 100.0]
    assert cli.main(["handoff", "--to", "peer"]) == 0
    out = capsys.readouterr().out
    assert "released the lease: released by" in out and "(epoch 1)" in out
    assert out.endswith(
        "sync: the Syncthing folder that holds the project is 100% complete toward peer\n"
        "handed off: the next machine takes over with `steward resume`\n"
    )
    assert any(line.startswith("released_at: ") for line in commit(lab.origin)[1])
    (event,) = logged(lab, "handoff")
    (released,) = logged(lab, "lease.released")
    assert event["epoch"] == event["data"]["epoch"] == released["data"]["epoch"] == 1
    assert event["data"]["to"] == "peer"
    assert event["hlc"] < released["hlc"]
    assert len(logged(lab, "run.ended")) == 1
    # It asked Syncthing to scan the project for what it wrote, then for the completion toward the peer
    assert syncthing.asked("/rest/db/scan") == [{"folder": "projects", "sub": lab.root.name}]
    assert syncthing.asked("/rest/db/completion") == [{"folder": "projects", "device": PEER}] * 2


def test_a_handoff_refuses_on_a_lane_not_retired_naming_it(lab, syncthing, capsys):
    environ = dict(os.environ)
    for lane, last in (("lane_1", "lane.stopped"), ("lane_2", "lane.retired")):
        lanes.append(lab.root, lane, "lane.started", {"lane": lane, "backend": "plain"}, environ, by="root")
        lanes.append(lab.root, lane, last, {}, environ, by="root")
    said = refused(capsys, "--to", "peer")
    assert said.endswith("then hand off; `steward handoff` again is safe. The lanes: lane_1 (stopped)\n")
    assert unchanged(lab) and not syncthing.requests


@pytest.mark.parametrize("left", ["dirty", "unpushed", "tool"])
def test_a_handoff_refuses_on_a_checkout_that_is_dirty_or_whose_head_no_remote_holds(
    lab, syncthing, capsys, left
):
    if left == "dirty":
        (lab.source / "new").write_text("work\n")
    elif left == "unpushed":
        git("commit", "--quiet", "--allow-empty", "-m", "local", cwd=lab.source)
    else:
        (lab.seed / "README").write_text("changed\n")
    said = refused(capsys, "--to", "peer")
    if left == "unpushed":
        assert f"no remote holds the head of {lab.source}; push it, then hand off" in said
        assert said.endswith(". Its branch: main\n")
    else:
        assert f"{lab.seed if left == 'tool' else lab.source} has changes git has not committed" in said
    assert unchanged(lab)


def test_a_handoff_refuses_until_the_inbox_is_drained_and_acknowledged(lab, syncthing, capsys):
    environ = dict(os.environ)
    lanes.append(
        lab.root, "lane_1", "lane.started", {"lane": "lane_1", "backend": "plain"}, environ, by="root"
    )
    lanes.append(
        lab.root, "lane_1", "lane.done", {"outcome": "succeeded", "body": "ok"}, environ, by="lane:lane_1"
    )
    lanes.append(lab.root, "lane_1", "lane.retired", {}, environ, by="root")
    assert "the inbox: 1 entries are not delivered yet" in refused(capsys)
    assert cli.main(["inbox", "drain"]) == 0
    delivery = capsys.readouterr().out.split()[1]
    assert f"the inbox: deliveries not acknowledged: {delivery};" in refused(capsys)
    assert unchanged(lab)
    assert cli.main(["inbox", "drain", "--ack", delivery]) == 0
    assert cli.main(["handoff"]) == 0
    assert len(logged(lab, "run.ended")) == 1


def test_a_handoff_stops_each_watcher_here_and_logs_its_final_cursor(lab, syncthing, watching, capsys):
    watcher = watching("lanes", lab.root)
    assert watcher.line().startswith("START lanes")
    assert cli.main(["handoff"]) == 0
    assert watcher.process.wait(timeout=10) == 0
    assert not watch.running(lab.root, "lanes")
    (stopped,) = logged(lab, "monitor.stopped")
    (event,) = logged(lab, "handoff")
    assert event["data"]["cursors"] == {"lanes": stopped["data"]["cursor"]}
    assert "monitor: stopped `steward watch lanes`" in capsys.readouterr().out


def test_a_handoff_refuses_while_a_retired_lanes_supervisor_or_terminal_still_runs(
    lab, syncthing, monkeypatch, capsys
):
    sleeper = subprocess.Popen(["sleep", "60"])
    try:
        supervisor = {"pid": sleeper.pid, "pid_start": process.start_time(sleeper.pid)}
        lanes.write_record(
            lab.root, "lane_1", {"backend": "plain", "retired": True, "supervisor": supervisor}
        )
        assert f"lane lane_1's supervisor (pid {sleeper.pid}) still runs; end it" in refused(capsys)
    finally:
        sleeper.kill()
        sleeper.wait()
    # An Orca lane's terminal that Orca still shows running, as a retire with --agent-stopped leaves it
    lanes.write_record(lab.root, "lane_2", {"backend": "orca", "retired": True, "terminal": "term_2"})
    shown = {"term_2": str(lab.root)}
    monkeypatch.setattr(handoff.orca, "terminal_worktree", lambda environ, terminal: shown.get(terminal))
    said = refused(capsys)
    assert "lane lane_2's Orca terminal still runs; close it, then hand off" in said
    assert said.endswith(". The terminal: term_2\n")
    assert unchanged(lab)
    shown.clear()
    assert cli.main(["handoff"]) == 0


def test_a_handoff_refuses_on_a_conflict_copy_of_the_vault_and_locks_the_agent(lab, syncthing, capsys):
    vault = lab.root / "vault"
    vault.mkdir(exist_ok=True)
    copy = vault / "agents.sync-conflict-20261106-120000-PEERPEE.kdbx"
    copy.write_bytes(b"kdbx")
    said = refused(capsys)
    assert f"keepassxc-cli merge -s {vault / 'agents.kdbx'} <the copy>" in said and copy.name in said
    assert unchanged(lab)
    copy.unlink()
    # An unlocked agent ends on the lock handoff asks for, and handoff waits for its lock to be free
    asked = []
    with socket.socket(socket.AF_UNIX) as listener, ThreadPoolExecutor() as pool:
        folder = secret._folder(lab.root)
        with secret._within(folder):
            listener.bind(secret.SOCKET)
        listener.listen()
        listener.settimeout(20)
        lock = watch.locked(folder / secret.LOCK, top=events.local_dir(lab.root), cause="agent")
        lock.__enter__()

        def agent():
            with listener.accept()[0] as connection:
                asked.append(json.loads(secret._received(connection, time.monotonic() + 20)))
                connection.sendall(b"{}")
            lock.__exit__(None, None, None)

        served = pool.submit(agent)
        assert cli.main(["handoff"]) == 0
        served.result()
    assert asked == [{"lock": True}]


def test_a_handoff_fsyncs_the_log_before_its_event(lab, syncthing, monkeypatch, capsys):
    flushed, real = [], os.fsync

    def fsync(fd):
        flushed.append(os.fstat(fd).st_ino)
        real(fd)

    monkeypatch.setattr(os, "fsync", fsync)
    directory = lab.root / "state" / "log" / host(lab.root)
    assert cli.main(["handoff"]) == 0
    (event,) = logged(lab, "handoff")
    day = directory / f"{event['ts'][:10]}.jsonl"
    assert {day.stat().st_ino, directory.stat().st_ino} <= set(flushed)


def test_a_handoff_refuses_before_any_change_when_syncthing_cannot_be_asked(
    lab, syncthing, isolated_env, capsys
):
    syncthing.connected = False
    assert "the device is not connected, so nothing would receive the log" in refused(capsys, "--to", "peer")
    said = refused(capsys, "--to", "nobody")
    assert "no device of that name or ID shares the Syncthing folder that holds" in said
    assert said.endswith(". The device: nobody\n")
    shutil.rmtree(isolated_env / ".config" / "syncthing")
    assert "Syncthing's config.xml is not found" in refused(capsys)
    assert unchanged(lab)


def test_syncthing_is_sent_its_api_key_only_on_a_loopback_address(lab, syncthing, isolated_env, capsys):
    # Each other address refuses, naming it, before any request: one of TEST-NET-1 would never answer.
    syncthing.configure(isolated_env, "192.0.2.1:8384")
    said = refused(capsys)
    assert (
        "Syncthing's GUI address is no loopback address with an API key, so steward sends it no key" in said
    )
    assert said.endswith(". Its address: 192.0.2.1:8384\n") and KEY not in said
    assert unchanged(lab) and not syncthing.requests


def test_a_handoff_that_fails_after_the_release_says_what_is_left_and_runs_again_safely(
    lab, syncthing, monkeypatch, capsys
):
    monkeypatch.setattr(handoff, "SYNC_WAIT", 0.2)
    syncthing.completion = [50.0]
    said = refused(capsys, "--to", "peer")
    assert "all but the sync is done; left: the sync, not complete after 0.2 s;" in said
    assert said.endswith(". Behind: peer at 50%\n")
    assert "`steward handoff` with the same --to again waits for it" in said
    syncthing.completion = [100.0]
    assert cli.main(["handoff", "--to", "peer"]) == 0
    out = capsys.readouterr().out
    assert out.endswith("handed off: the next machine takes over with `steward resume`\n")
    assert "released the lease" not in out  # only the sync was left
    assert [len(logged(lab, kind)) for kind in ("handoff", "run.ended", "lease.released")] == [1, 1, 1]


def test_a_handoff_whose_release_fails_runs_again_writing_each_event_once(lab, syncthing, capsys):
    hook = lab.origin / "hooks" / "pre-receive"
    write_script(hook, "echo origin is down >&2\nexit 1")
    said = refused(capsys)
    assert "`steward handoff` again is safe" in said
    assert not any(line.startswith("released_at: ") for line in commit(lab.origin)[1])
    hook.unlink()
    assert cli.main(["handoff"]) == 0
    assert [len(logged(lab, kind)) for kind in ("handoff", "run.ended", "lease.released")] == [1, 1, 1]


def test_a_handoff_refuses_on_a_host_that_does_not_hold_the_lease(lab, syncthing, capsys):
    from lanefixtures import hold

    hold(lab.origin, OTHER, epoch=2, parent=git("rev-parse", lease.REF, cwd=lab.origin))
    assert f"LEASE: held by {OTHER} since" in refused(capsys)
    assert not syncthing.requests and not logged(lab, "handoff")
    # Nor does a lease this host released by hand, with no handoff of its own, let one run
    hold(lab.origin, host(lab.root), epoch=3, released_at="2026-01-02T00:00:00.000Z")
    assert "LEASE: released by" in refused(capsys)
    assert not syncthing.requests


def test_a_handoff_refuses_park_by_name(lab, capsys):
    assert "--park is B12's and not built yet" in refused(capsys, "--park")
    assert unchanged(lab)
