"""`steward handoff` against a local bare origin (`lanefixtures`), a fake Syncthing REST API on loopback and
a stand-in for the vault's agent, never GitHub, a real device or the owner's Syncthing: each check refuses
at the first failure before anything changes, then the watchers stop, the vault locks, the log is flushed,
the `handoff` event is written and the lease released at its epoch, and the sync is waited for, bounded."""

import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from helpers import ORCA_FAKES, write_script
from lanefixtures import COORDINATOR, build, git
from test_lease import OTHER, commit, host

from steward import cli, dispatch, events, handoff, inbox, lanes, lease, orca, process, secret, watch
from steward.syncthing import rest

ME, PEER = "MEMEMEM-AAAAAAA", "PEERPEE-BBBBBBB"
KEY = "test-api-key"


def record(name, ignored=False):
    """What Syncthing (v2.1) answers `/rest/db/file` for a file in its index, `ignored` by its patterns or
    not, as its local flag says: handoff reads `local.ignored`."""
    info = {
        "deleted": False,
        "ignored": ignored,
        "invalid": False,
        "localFlags": 2 if ignored else 0,
        "modified": "2026-11-07T10:00:00.000000000+01:00",
        "modifiedBy": ME[:7],
        "mustRescan": False,
        "name": name,
        "noPermissions": False,
        "numBlocks": 1,
        "permissions": "0644",
        "platform": {},
        "sequence": 42,
        "size": 1024,
        "type": "FILE_INFO_TYPE_FILE",
        "version": [f"{ME[:7]}:1"],
    }
    return {
        "availability": [] if ignored else [{"id": PEER, "fromTemporary": False}],
        "global": info | {"ignored": False, "localFlags": 0},
        "local": info,
        "mtime": {"err": None, "value": {"real": info["modified"], "virtual": info["modified"]}},
    }


class FakeSyncthing:
    """Syncthing's REST API as handoff asks it, on 127.0.0.1: one folder holding the lab, shared with PEER.
    It answers only a request that carries the API key, and records each one. `files` names what its ignore
    patterns ignore (`ignored`) or it has no record of (`unknown`), by path in the folder; each other file is
    in its index. PEER shares the folder back as `remote` says (`remoteState`). `completion` is what each
    look at the completion after a scan answers in turn, its percentage and the items left, the last one
    again."""

    def __init__(self, home, folder):
        self.requests, self.completion, self.files = [], [(100.0, 0)], {}
        self.connected, self.remote = True, "valid"
        self.folders = [
            {
                "id": "projects",
                "label": "Projects",
                "path": str(folder),
                "type": "sendreceive",
                "paused": False,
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
                if path == "/rest/db/file":
                    name = dict(urllib.parse.parse_qsl(query))["file"]
                    if fake.files.get(name) == "unknown":
                        return self.send(404, b"No such object in the index")
                    body = record(name, ignored=fake.files.get(name) == "ignored")
                    return self.send(200, json.dumps(body).encode())
                body = {
                    "/rest/system/status": {"myID": ME},
                    "/rest/config/folders": fake.folders,
                    "/rest/config/devices": [
                        {"deviceID": ME, "name": "here"},
                        {"deviceID": PEER, "name": "peer"},
                    ],
                    "/rest/system/connections": {"connections": {PEER: {"connected": fake.connected}}},
                    "/rest/db/scan": None,
                    "/rest/db/completion": {
                        "completion": fake.completion[0][0],
                        "globalBytes": 4096,
                        "globalItems": 4,
                        "needBytes": 0,
                        "needDeletes": 0,
                        "needItems": fake.completion[0][1],
                        "remoteState": fake.remote,
                        "sequence": 42,
                    },
                }[path]
                scanned = fake.asked("/rest/db/scan")
                if path == "/rest/db/completion" and scanned and len(fake.completion) > 1:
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
    # At 100% while the peer still applies an item, the folder is not in sync yet
    syncthing.completion = [(40.0, 2), (100.0, 1), (100.0, 0)]
    assert cli.main(["handoff", "--to", "peer"]) == 0
    out = capsys.readouterr().out
    assert "released the lease: released by" in out and "(epoch 1)" in out
    assert out.endswith(
        "sync: the Syncthing folder that holds the project is in sync toward peer\n"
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
    # Before any change, whether the peer shares the folder back, then the completion toward it
    assert syncthing.asked("/rest/db/completion") == [{"folder": "projects", "device": PEER}] * 4
    # And, before that, Syncthing's word on one file of each of what the next machine needs, else on its
    # directory: the log, as this host has none yet, the blobs and the memory, with no vault yet
    asked = [query["file"] for query in syncthing.asked("/rest/db/file")]
    assert asked == [f"{lab.root.name}/{name}" for name in ("state/log", "state/blobs", "memory")]


def test_a_handoff_refuses_on_a_lane_not_retired_naming_it(lab, syncthing, capsys):
    environ = dict(os.environ)
    for lane, last in (("lane_1", "lane.stopped"), ("lane_2", "lane.retired")):
        lanes.append(lab.root, lane, "lane.started", {"lane": lane, "backend": "plain"}, environ, by="root")
        lanes.append(lab.root, lane, last, {}, environ, by="root")
    lanes.write_record(lab.root, "lane_3", {"backend": "plain"})  # retired in no log, nor on this host
    said = refused(capsys, "--to", "peer")
    assert said.endswith(
        "then hand off; `steward handoff` again is safe. The lanes: lane_1 (stopped), lane_3 (not retired on "
        "this host)\n"
    )
    assert unchanged(lab) and not syncthing.requests


@pytest.mark.parametrize("left", ["dirty", "unpushed", "deleted", "unasked", "tool"])
def test_a_handoff_refuses_on_a_checkout_that_is_dirty_or_whose_head_origin_does_not_hold_now(
    lab, syncthing, capsys, left
):
    if left == "dirty":
        (lab.source / "new").write_text("work\n")
    elif left == "unpushed":
        git("commit", "--quiet", "--allow-empty", "-m", "local", cwd=lab.source)
    elif left == "deleted":  # pushed, then deleted on origin: its remote-tracking ref still holds the head
        git("checkout", "--quiet", "-b", "topic", cwd=lab.source)
        git("commit", "--quiet", "--allow-empty", "-m", "topic", cwd=lab.source)
        git("push", "--quiet", "origin", "topic", cwd=lab.source)
        git("branch", "--quiet", "-D", "topic", cwd=lab.origin)
    elif left == "unasked":  # the tool's origin cannot be asked
        git("remote", "set-url", "origin", str(lab.tmp / "gone.git"), cwd=lab.seed)
    else:
        (lab.seed / "README").write_text("changed\n")
    said = refused(capsys, "--to", "peer")
    if left in ("unpushed", "deleted"):
        assert f"no branch on origin holds the head of {lab.source}; push it, then hand off" in said
        assert said.endswith(f". Its branch: {'main' if left == 'unpushed' else 'topic'}\n")
    elif left == "unasked":
        assert f"steward cannot ask origin whether it holds the head of {lab.seed}: git ls-remote " in said
        assert "; reach origin, then hand off; `steward handoff` again is safe. Git said: " in said
    else:
        assert f"{lab.seed if left == 'tool' else lab.source} has changes git has not committed" in said
    assert unchanged(lab)


def test_a_handoff_passes_a_checkout_only_behind_origin(lab, syncthing):
    # Its branch merged on origin into a main this checkout has not fetched, and deleted there: origin's main
    # holds the head, at a tip this checkout lacks
    git("checkout", "--quiet", "-b", "topic", cwd=lab.source)
    git("commit", "--quiet", "--allow-empty", "-m", "topic", cwd=lab.source)
    git("push", "--quiet", "origin", "topic", cwd=lab.source)
    tree = git("rev-parse", "topic^{tree}", cwd=lab.origin)
    merge = git("commit-tree", "-p", "main", "-p", "topic", "-m", "merge", tree, cwd=lab.origin)
    git("update-ref", "refs/heads/main", merge, cwd=lab.origin)
    git("branch", "--quiet", "-D", "topic", cwd=lab.origin)
    assert cli.main(["handoff", "--to", "peer"]) == 0
    assert git("rev-parse", "origin/main", cwd=lab.source) != merge  # fetched with no ref written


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
    inbox.keep(lab.root, "run_1", True)  # a retire keeps a Run that may still hold a message
    said = refused(capsys)
    assert "the inbox: kept Orca Runs may hold messages; drain it" in said and said.endswith(
        ". The Runs: run_1\n"
    )
    inbox.keep(lab.root, "run_1", False)
    assert cli.main(["handoff"]) == 0
    assert len(logged(lab, "run.ended")) == 1


def test_a_handoff_stops_each_watcher_here_and_logs_its_final_cursor(lab, syncthing, watching, capsys):
    # One of them runs the checks of a group project.toml no longer declares: it runs on all the same
    toml = (lab.root / "project.toml").read_text()
    check = '\n[[checks]]\nname = "old"\ngroup = "old"\ncommand = ["true"]\ninterval = 60\ntimeout = 5\n'
    (lab.root / "project.toml").write_text(toml + check)
    watchers = [watching(name, lab.root) for name in ("lanes", "checks old")]
    assert [watcher.line().split()[:2] for watcher in watchers] == [["START", "lanes"], ["START", "checks"]]
    (lab.root / "project.toml").write_text(toml)
    assert cli.main(["handoff"]) == 0
    assert [watcher.process.wait(timeout=10) for watcher in watchers] == [0, 0]
    assert not watch.running(lab.root, "lanes") and not watch.running(lab.root, "checks old")
    stopped = {event["data"]["watcher"]: event["data"]["cursor"] for event in logged(lab, "monitor.stopped")}
    (event,) = logged(lab, "handoff")
    assert event["data"]["cursors"] == stopped and set(stopped) == {"lanes", "checks old"}
    assert "monitor: stopped `steward watch checks old`" in capsys.readouterr().out


def test_a_handoff_refuses_while_a_retired_lanes_supervisor_or_terminal_still_runs(
    lab, syncthing, fake_bin, monkeypatch, capsys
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
    # An Orca lane's terminal that Orca still lists, as a retire with --agent-stopped leaves it: one listing
    # asks Orca of every lane on record, through the fake `orca-ide`, which lists its open dispatches' own
    write_script(fake_bin / "orca-ide", ORCA_FAKES["stateful"])
    orca_state = lab.tmp / "orca"
    for name, value in {
        **COORDINATOR,
        "ORCA_WORKTREE_ID": f"repo_root::{lab.root}",
        "FAKE_ORCA_STATE": orca_state,
    }.items():
        monkeypatch.setenv(name, str(value))
    orca_state.mkdir()
    dispatches = {f"ctx_{n}": {"terminal": f"term_{n}", "worktree": str(lab.tmp)} for n in (3, 4)}
    (orca_state / "state.json").write_text(json.dumps({"dispatches": dispatches}))
    for lane in ("lane_2", "lane_3"):
        record = {"backend": "orca", "retired": True, "terminal": f"term_{lane[-1]}"}
        lanes.write_record(lab.root, lane, record)
    said = refused(capsys)
    assert "lane lane_3's Orca terminal still runs; close it, then hand off" in said
    assert said.endswith(". The terminal: term_3\n")
    calls = [json.loads(line)["argv"] for line in (orca_state / "calls.jsonl").read_text().splitlines()]
    assert [argv[:2] for argv in calls] == [["terminal", "list"]]
    # A listing of only some of them is no answer for each
    monkeypatch.setattr(orca, "LISTED", 1)
    assert "terminal list: Orca lists more than 1 terminals, so not each one" in refused(capsys)
    monkeypatch.setattr(orca, "LISTED", 10000)
    monkeypatch.setenv("FAKE_ORCA_FAILS", "terminal list: Orca is not running")
    assert refused(capsys) == (
        "steward handoff: steward cannot tell whether an Orca lane's terminal still runs: terminal list; "
        "hand off at the coordinator's terminal while Orca runs; `steward handoff` again is safe. Orca said: "
        "fake_failure: Orca is not running\n"
    )
    assert unchanged(lab)
    monkeypatch.delenv("FAKE_ORCA_FAILS")
    for each in dispatches.values():
        each["closed"] = True
    (orca_state / "state.json").write_text(json.dumps({"dispatches": dispatches}))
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


def test_a_handoff_fsyncs_its_event_before_the_release(lab, syncthing, monkeypatch, capsys):
    flushed, real = [], os.fsync
    directory = lab.root / "state" / "log" / host(lab.root)

    def fsync(fd):  # what was flushed, once the event is written and while the lease is still held
        lines = [line for day in directory.glob("*.jsonl") for line in day.read_text().splitlines()]
        logged = any(json.loads(line)["kind"] == "handoff" for line in lines)
        released = any(line.startswith("released_at: ") for line in commit(lab.origin)[1])
        if logged and not released:
            flushed.append(os.fstat(fd).st_ino)
        real(fd)

    monkeypatch.setattr(os, "fsync", fsync)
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


@pytest.mark.parametrize("folder", ["receiveonly", "paused", "ignored", "unknown", "notSharing"])
def test_a_handoff_refuses_before_any_change_on_a_folder_that_would_not_carry_the_state(
    lab, syncthing, capsys, folder
):
    holds = f"the Syncthing folder that holds {lab.root}"
    assert cli.main(["note", "a day file in this host's log"]) == 0
    day = sorted((lab.root / "state" / "log" / host(lab.root)).glob("*.jsonl"))[0]
    vault = lab.root / "vault" / "agents.kdbx"
    vault.parent.mkdir(exist_ok=True)
    vault.write_bytes(b"kdbx")
    if folder == "receiveonly":  # Syncthing sends none of this host's changes
        syncthing.folders[0]["type"] = "receiveonly"
    elif folder == "paused":
        syncthing.folders[0]["paused"] = True
    elif folder == "ignored":  # by a pattern for the log's files, which only Syncthing's own matcher knows
        syncthing.files[f"{lab.root.name}/state/log/{host(lab.root)}/{day.name}"] = "ignored"
    elif folder == "unknown":  # ignored before Syncthing ever saw it, or not scanned yet
        syncthing.files[f"{lab.root.name}/vault/agents.kdbx"] = "unknown"
    else:  # connected, but it has not accepted the folder
        syncthing.remote = "notSharing"
    said = refused(capsys, "--to", "peer")
    unsynced = "which the next machine needs, as Syncthing ignores it or has not scanned it yet"
    assert {
        "receiveonly": f"{holds} sends none of this host's changes; make it send and receive, then hand off",
        "paused": f"{holds} is paused, so it syncs nothing; resume it, then hand off",
        "ignored": f"{holds} does not sync {day}, {unsynced}",
        "unknown": f"{holds} does not sync {vault}, {unsynced}",
        "notSharing": f"{holds}: peer does not share it back, so it would not receive the log; share it on "
        "peer, then hand off",
    }[folder] in said
    if folder == "notSharing":
        assert said.endswith(". Its state: notSharing\n")
    assert unchanged(lab) and not syncthing.asked("/rest/db/scan")


@pytest.mark.folding
def test_a_handoff_finds_the_folder_that_syncthing_names_in_another_case(lab, folding, syncthing):
    # As Syncthing keeps the path it was given, a case-insensitive filesystem names the folder otherwise
    syncthing.folders[0]["path"] = str(lab.tmp.with_name(lab.tmp.name.swapcase()))
    assert cli.main(["handoff", "--to", "peer"]) == 0
    assert syncthing.asked("/rest/db/scan") == [{"folder": "projects", "sub": lab.root.name}]


@pytest.mark.parametrize("where", ["darwin", "state", "unspecified"])
def test_syncthing_is_asked_where_it_keeps_its_config_and_at_the_loopback_address(
    lab, syncthing, isolated_env, monkeypatch, where
):
    config = isolated_env / ".config" / "syncthing" / "config.xml"
    if where == "unspecified":  # a GUI on every address, as on a headless host, is asked at 127.0.0.1
        syncthing.configure(isolated_env, f"0.0.0.0:{syncthing.server.server_address[1]}")
    else:
        if where == "darwin":
            monkeypatch.setattr(sys, "platform", "darwin")
            moved = isolated_env / "Library" / "Application Support" / "Syncthing"
        else:  # where Syncthing 1.27 and later keeps it on Linux
            monkeypatch.setenv("XDG_STATE_HOME", str(isolated_env / "state"))
            moved = isolated_env / "state" / "syncthing"
        moved.mkdir(parents=True)
        config.rename(moved / "config.xml")
    assert rest(dict(os.environ), "/rest/system/status") == {"myID": ME}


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
    syncthing.completion = [(50.0, 3)]
    said = refused(capsys, "--to", "peer")
    assert "all but the sync is done; left: the sync, not done after 0.2 s;" in said
    assert said.endswith(". Behind: peer at 50% with 3 items left\n")
    assert "`steward handoff` with the same --to again waits for it" in said
    # This host logs on at that epoch, as a note needs no lease, and that is no new work to hand off
    assert cli.main(["note", "the peer was offline"]) == 0
    syncthing.completion = [(100.0, 0)]
    assert cli.main(["handoff", "--to", "peer"]) == 0
    out = capsys.readouterr().out
    assert out.endswith("handed off: the next machine takes over with `steward resume`\n")
    assert "released the lease" not in out  # only the sync was left
    assert [len(logged(lab, kind)) for kind in ("handoff", "run.ended", "lease.released")] == [1, 1, 1]


def test_a_handoff_with_no_lease_runs_again_with_the_sync_alone_writing_each_event_once(
    lab, syncthing, monkeypatch, capsys
):
    monkeypatch.setattr(handoff.lease, "arbiter", lambda project: None)  # no ops or primary repo
    monkeypatch.setattr(handoff, "SYNC_WAIT", 0.2)
    syncthing.completion = [(50.0, 1)]
    assert "all but the sync is done; left: the sync" in refused(capsys)
    syncthing.completion = [(100.0, 0)]
    assert cli.main(["handoff"]) == 0
    assert "vault:" not in capsys.readouterr().out  # only the sync was left
    assert [len(logged(lab, kind)) for kind in ("handoff", "run.ended")] == [1, 1]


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
