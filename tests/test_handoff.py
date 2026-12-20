"""`steward handoff` as a whole, against a local bare origin (`lanefixtures`), a fake Syncthing REST API on
loopback and a stand-in for the vault's agent, never GitHub, a real device or the owner's Syncthing
(`handofffixtures`): once every check passes, the watchers stop, the vault locks, the log is flushed, the
`handoff` event is written and the lease released at its epoch, and the sync is waited for, bounded; each
state a run starts in, a run again among them; and a host that does not hold the lease. The checks are
`test_handoffchecks`', `--here` is `test_handoffhere`'s, Syncthing `test_handoffsync`'s, and `--park`
`test_handoffpark`'s and `test_handoffparkcut`'s."""

import json
import os
import socket
from concurrent.futures import ThreadPoolExecutor

import handofffixtures
import pytest
from fakesyncthing import PEER
from handofffixtures import logged, refused
from lanefixtures import git
from leasefixtures import OTHER, commit, host
from systemfixtures import write_script

from steward import (
    blobs,
    cache,
    cli,
    handoff,
    handoffsync,
    lanes,
    lease,
    locks,
    park,
    resumelease,
    safefiles,
    secretsocket,
    watch,
)
from steward.park import digested

# The fixtures of handoff's tests
lab = handofffixtures.lab
syncthing = handofffixtures.syncthing


def test_a_handoff_logs_its_event_releases_the_lease_at_its_epoch_and_waits_for_the_sync(
    lab, syncthing, capsys
):
    # Many files of what the next machine needs, beside files steward needs not, which Syncthing ignores, a
    # conflict copy of a day file too
    assert cli.main(["note", "a day file in this host's log"]) == 0
    stored = [blobs.put(lab.root, f"blob {n}\n".encode()) for n in range(40)]
    fan_out = stored[0].removeprefix(blobs.PREFIX)[:2]
    (lab.root / "memory" / "topics").mkdir(parents=True)
    for n in range(20):
        (lab.root / "memory" / "topics" / f"note-{n}.md").write_text(f"note {n}\n")
    (lab.root / "vault").mkdir(exist_ok=True)
    (lab.root / "vault" / "agents.kdbx").write_bytes(b"kdbx")
    copy = f"state/log/{host(lab.root)}/2026-11-06.sync-conflict-20261106-120000-PEERPEE.jsonl"
    for junk in ("memory/.DS_Store", f"state/blobs/{fan_out}/.DS_Store", "vault/.DS_Store", copy):
        (lab.root / junk).write_bytes(b"Finder's")
        syncthing.files[f"{lab.root.name}/{junk}"] = "ignored"
    # At 100% while the peer still applies an item, the folder is not in sync yet (whether the peer shares it
    # back is asked before any scan, so it reads the first answer too)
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
    # It asked Syncthing to scan the project, for the check, for what it wrote before the release and for the
    # sync, and, before any change, whether the peer shares the folder back, then for the completion toward it
    assert syncthing.asked("/rest/db/scan") == [{"folder": "projects", "sub": lab.root.name}] * 3
    assert syncthing.asked("/rest/db/completion") == [{"folder": "projects", "device": PEER}] * 4
    # Its index of each top-level area of what the next machine needs, in one listing, however many files it
    # holds, the root's own entries alone, and of this host's log once more for what handoff wrote
    areas = ("", "/memory", "/rules", "/state", "/vault", f"/state/log/{host(lab.root)}")
    assert [query["prefix"] for query in syncthing.asked("/rest/db/browse")] == [
        f"{lab.root.name}{area}" for area in areas
    ]
    assert [query.get("levels") for query in syncthing.asked("/rest/db/browse")] == ["0", *[None] * 5]
    assert len(syncthing.requests) == 17


def test_a_handoff_stops_each_watcher_here_and_logs_its_final_cursor(lab, syncthing, watching, capsys):
    # One of them runs the checks of a group project.toml no longer declares: it runs on all the same. The
    # other's file, which a lane may write, names a last event a few KB long, which the cursor would carry
    # into a blob (#291): only an id steward makes is named.
    toml = (lab.root / "project.toml").read_text()
    check = '\n[[checks]]\nname = "old"\ngroup = "old"\ncommand = ["true"]\ninterval = 60\ntimeout = 5\n'
    (lab.root / "project.toml").write_text(toml + check)
    files = {name: cache.monitors_dir(lab.root) / f"{name}.json" for name in ("lanes", "checks old")}
    files["lanes"].parent.mkdir(parents=True, exist_ok=True)
    files["lanes"].write_text(json.dumps({"last_event": "e" * 5000}))
    watchers = [watching(name, lab.root) for name in ("lanes", "checks old")]
    assert [watcher.line().split()[:2] for watcher in watchers] == [["START", "lanes"], ["START", "checks"]]
    (lab.root / "project.toml").write_text(toml)
    assert cli.main(["handoff"]) == 0
    assert [watcher.process.wait(timeout=10) for watcher in watchers] == [0, 0]
    assert not watch.running(lab.root, "lanes") and not watch.running(lab.root, "checks old")
    (event,) = logged(lab, "handoff")
    last = {name: json.loads(file.read_text())["last_event"] for name, file in files.items()}
    assert last["lanes"] == "e" * 5000  # as each one's file holds it once it stopped
    assert event["data"]["cursors"] == {"lanes": None, "checks old": last["checks old"]}
    assert "monitor: stopped `steward watch checks old`" in capsys.readouterr().out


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


def test_a_handoff_that_fails_after_the_release_says_what_is_left_and_runs_again_safely(
    lab, syncthing, monkeypatch, capsys
):
    monkeypatch.setattr(handoffsync, "SYNC_WAIT", 0.2)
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
    assert "released the lease" not in out  # the first run released it, once
    assert [len(logged(lab, kind)) for kind in ("handoff", "run.ended", "lease.released")] == [1, 1, 1]


@pytest.mark.parametrize("before", ["nothing", "unindexed", "unsynced", "restarted"])
@pytest.mark.parametrize("leased", [True, False], ids=["lease", "no-lease"])
def test_a_handoff_checks_the_state_now_in_each_state_a_run_starts_in(
    lab, syncthing, watching, monkeypatch, capsys, leased, before
):
    # A run starts with the lease held or none, after no earlier run or one that refused once its `handoff`
    # event was logged: at step 10, before the release, or at the sync, after it, so the lease is released,
    # and then a watcher started (`restarted`). Every other start refuses at the LEASE line before any check
    # (`…not_hold_the_lease`, `…new_work_and_a_release_by_hand`). In each, with the vault's agent unlocked
    # since, as commands without the lease may, a checkout dirtied since refuses; once it is clean, a run
    # stops the watcher, locks the agent and writes each event once for the work before it: a watcher's start
    # alone is no new work
    if not leased:
        monkeypatch.setattr(handoff.lease, "arbiter", lambda project: None)  # no ops or primary repo
    log = f"{lab.root.name}/state/log/{host(lab.root)}"
    if before == "unindexed":
        syncthing.files[log] = "ignored"
        assert "which the next machine needs" in refused(capsys)
        del syncthing.files[log]
    elif before in ("unsynced", "restarted"):
        monkeypatch.setattr(handoffsync, "SYNC_WAIT", 0.2)
        syncthing.completion = [(50.0, 1)]
        assert "all but the sync is done" in refused(capsys)
        syncthing.completion = [(100.0, 0)]
    if before == "restarted":
        assert watching("lanes", lab.root).line().split()[:2] == ["START", "lanes"]
    asked = []  # of a stand-in agent that holds the vault's lock and listens, and ends on the lock asked
    with socket.socket(socket.AF_UNIX) as listener, ThreadPoolExecutor() as pool:
        folder = secretsocket.agent_folder(lab.root)
        with secretsocket.within(folder):
            listener.bind(secretsocket.SOCKET)
        listener.listen()
        listener.settimeout(20)
        lock = locks.locked(folder / secretsocket.LOCK, top=safefiles.local_dir(lab.root), cause="agent")
        lock.__enter__()

        def agent():
            with listener.accept()[0] as connection, connection.makefile("rb") as request:
                asked.append(json.loads(request.read()))  # all the caller sends before it shuts its end
                connection.sendall(b"{}")
            lock.__exit__(None, None, None)

        served = pool.submit(agent)
        (lab.source / "new").write_text("work\n")
        assert f"{lab.source} has changes git has not committed" in refused(capsys)
        assert len(logged(lab, "handoff")) == (before != "nothing")
        (lab.source / "new").unlink()
        assert cli.main(["handoff"]) == 0
        served.result()
    assert asked == [{"lock": True}] and not watch.running(lab.root, "lanes")
    counts = [len(logged(lab, kind)) for kind in ("handoff", "run.ended", "lease.released")]
    assert counts == [1, 1, int(leased)]


def test_a_handoff_whose_release_fails_runs_again_writing_each_event_once(lab, syncthing, capsys):
    hook = lab.origin / "hooks" / "pre-receive"
    write_script(hook, "echo origin is down >&2\nexit 1")
    said = refused(capsys)
    assert "`steward handoff` again is safe" in said
    assert not any(line.startswith("released_at: ") for line in commit(lab.origin)[1])
    hook.unlink()
    assert cli.main(["handoff"]) == 0
    assert [len(logged(lab, kind)) for kind in ("handoff", "run.ended", "lease.released")] == [1, 1, 1]
    # No root moves on this machine after that release: `--here` stays only with a lease held here
    assert "LEASE: released by" in refused(capsys, "--here")
    assert not (lab.root / "local" / "moved-from").exists()


def test_a_handoff_whose_release_failed_refuses_after_new_work_and_a_release_by_hand(lab, syncthing, capsys):
    hook = lab.origin / "hooks" / "pre-receive"
    write_script(hook, "echo origin is down >&2\nexit 1")
    assert "`steward handoff` again is safe" in refused(capsys)
    hook.unlink()
    # New work, then a release that checks nothing: the handoff released nothing, so no check is skipped
    assert cli.main(["note", "new work after the handoff"]) == 0
    assert cli.main(["lease", "release"]) == 0
    assert "LEASE: released by" in refused(capsys)
    assert len(logged(lab, "handoff")) == 1


def test_a_handoff_refuses_on_a_host_that_does_not_hold_the_lease(lab, syncthing, capsys):
    from lanefixtures import hold

    hold(lab.origin, OTHER, epoch=2, parent=git("rev-parse", lease.REF, cwd=lab.origin))
    assert f"LEASE: held by {OTHER} since" in refused(capsys)
    assert not syncthing.requests and not logged(lab, "handoff")
    # Nor does a lease this host released by hand, with no handoff of its own, let one run
    hold(lab.origin, host(lab.root), epoch=3, released_at="2026-01-02T00:00:00.000Z")
    assert "LEASE: released by" in refused(capsys)
    assert not syncthing.requests


def test_a_handoffs_release_vouches_for_each_lane_its_vouch_record_holds_unused_whatever_the_log_says(
    lab, syncthing
):
    # Parked on the machine before, whose release vouched for each; lane_3 redispatched since, here, which
    # used its vouch up, and parked again in the log by a lane's own lines, a start and a park in root's form
    environ, digests = dict(os.environ), {}
    for lane in ("lane_2", "lane_3"):
        started = {"lane": lane, "kind": "author", "repo": "app", "backend": "plain", "agent": "claude"}
        lanes.append(lab.root, lane, "lane.started", started, environ, by="root")
        lanes.append(lab.root, lane, "lane.retired", {}, environ, by="root")
        lanes.append(lab.root, lane, "lane.parked", {"head": "ab" * 20}, environ, by="root")
        digests[lane] = digested(started)
    took = lease.Lease("", OTHER, 1, "", "2026-11-08T00:00:00Z", "2026-11-08T00:00:00Z")
    resumelease.record_vouched(lab.root, took._replace(parked=tuple(digests.items())))
    with park.vouching(lab.root) as found:  # as the redispatch's start records it
        found["lane_3"] = (digests["lane_3"], "lane_4")
    lanes.append(lab.root, "lane_3", "lane.redispatched", {"as": "lane_4"}, environ, by="root")
    started = {"lane": "lane_3", "kind": "author", "repo": "app", "backend": "plain", "agent": "claude"}
    lanes.append(lab.root, "lane_3", "lane.started", started, environ, by="lane:lane_4")
    lanes.append(lab.root, "lane_3", "lane.parked", {"head": "ab" * 20}, environ, by="root")
    assert lanes.read(lab.root, "lane_3").status == "parked"
    assert cli.main(["handoff"]) == 0
    assert f"parked: lane_2:{digests['lane_2']}" in commit(lab.origin)[1]  # a line of its own, lane_2 alone
