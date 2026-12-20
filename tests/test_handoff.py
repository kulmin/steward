"""`steward handoff` against a local bare origin (`lanefixtures`), a fake Syncthing REST API on loopback and
a stand-in for the vault's agent, never GitHub, a real device or the owner's Syncthing: each check refuses
at the first failure before anything changes, then the watchers stop, the vault locks, the log is flushed,
the `handoff` event is written and the lease released at its epoch, and the sync is waited for, bounded."""

import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath

import pytest
from helpers import KEY, ME, ORCA_FAKES, PEER, Cut, FakeSyncthing, cut, write_script
from lanefixtures import COORDINATOR, DEEP, WAIT, build, git, stop
from test_lease import OTHER, commit, host, read

from steward import (
    blobs,
    cli,
    dispatch,
    events,
    expect,
    filesystem,
    handoff,
    inbox,
    laneaction,
    laneremove,
    lanes,
    lease,
    linkcheck,
    locks,
    orca,
    owngit,
    process,
    refusals,
    resumelease,
    secret,
    watch,
)
from steward.ignorefile import synced
from steward.move import PAUSED, _paused, paused, unpause
from steward.park import digested
from steward.project import register
from steward.syncblock import BEGIN, END, OTHERS
from steward.syncrules import copied, excluded
from steward.syncthing import Unreachable, rest


@pytest.fixture
def lab(project, tmp_path, fake_bin, monkeypatch, made):
    """The lab's root, holding the lease at epoch 1, with a clean clone of its origin standing in for the
    tool's own checkout, at `src/steward` of a project of its own that lists it, as DESIGN lays it out, run
    from the root (`cli.main` in this process, so the waits can be short)."""
    lab = build(project, tmp_path, fake_bin, monkeypatch, made / "lab")
    lab.tool = tmp_path / "steward" / "src" / "steward"
    lab.tool.parent.mkdir(parents=True)
    (lab.tool.parent.parent / "project.toml").write_text('[[repos]]\nname = "steward"\nslug = "kulmin/app"\n')
    git("clone", "--quiet", "https://github.com/kulmin/app.git", str(lab.tool), cwd=tmp_path)
    monkeypatch.setattr(dispatch, "CHECKOUT", lab.tool)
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


def linked(at):
    """Handoff's and resume's refusal of a link at a path steward's block of `.stignore` excludes."""
    return (
        f"{at} is a link, and steward's block of .stignore excludes it by that path alone, so what it leads "
        "to would sync by its own; replace the link with a directory, what it leads to moved there"
    )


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


@pytest.mark.parametrize("left", ["unpushed", "deleted", "unasked", "tool"])
def test_a_handoff_refuses_on_a_checkout_that_is_dirty_or_whose_head_origin_does_not_hold_now(
    lab, syncthing, capsys, left
):
    if left == "unpushed":  # on origin only in a tag whose name ends in a branch's: no branch holds it
        git("commit", "--quiet", "--allow-empty", "-m", "local", cwd=lab.source)
        git("push", "--quiet", "origin", "HEAD:refs/tags/refs/heads/held", cwd=lab.source)
    elif left == "deleted":  # pushed, then deleted on origin: its remote-tracking ref still holds the head
        git("checkout", "--quiet", "-b", "topic", cwd=lab.source)
        git("commit", "--quiet", "--allow-empty", "-m", "topic", cwd=lab.source)
        git("push", "--quiet", "origin", "topic", cwd=lab.source)
        git("branch", "--quiet", "-D", "topic", cwd=lab.origin)
        git("tag", "topic", cwd=lab.source)  # of its name: the branch is still `topic`, never `heads/topic`
    elif left == "unasked":  # the tool's origin cannot be asked
        git(
            "config",
            "--global",
            f"url.{lab.tmp / 'gone'}.insteadOf",
            "https://github.com/kulmin/gone",
            cwd=lab.tmp,
        )
        (lab.tool.parent.parent / "project.toml").write_text(
            '[[repos]]\nname = "steward"\nslug = "kulmin/gone"\n'
        )
    else:  # dirty, as `…checks_the_state_now_in_each_state_a_run_starts_in` makes a repo's checkout
        (lab.tool / "README").write_text("changed\n")
    said = refused(capsys, "--to", "peer")
    if left in ("unpushed", "deleted"):
        assert f"no branch on origin holds the head of {lab.source}; push it, then hand off" in said
        assert said.endswith(f". Its branch: {'main' if left == 'unpushed' else 'topic'}\n")
    elif left == "unasked":
        assert f"steward cannot ask origin whether it holds the head of {lab.tool}: git ls-remote " in said
        assert "; reach origin, then hand off; `steward handoff` again is safe. Git said: " in said
    else:
        assert f"{lab.tool} has changes git has not committed" in said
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
    refs, fetched = git("for-each-ref", cwd=lab.source), sorted(lab.root.rglob("FETCH_HEAD"))
    assert cli.main(["handoff", "--to", "peer"]) == 0
    # Fetched with no ref written, nor FETCH_HEAD
    assert (git("for-each-ref", cwd=lab.source), sorted(lab.root.rglob("FETCH_HEAD"))) == (refs, fetched)


def test_a_handoff_reads_the_tool_checkout_by_no_config_a_lane_may_write(lab, syncthing, capsys):
    # The tool's head is only on a fork, and a lane, which shares the tool's repository, writes its config:
    # an `insteadOf` that sends origin's URL to the fork, and a clean filter, which a git reading that config
    # runs as the owner on a file whose stat its index no longer holds
    fork, ran = lab.tmp / "fork.git", lab.tmp / "filter-ran"
    git("clone", "--quiet", "--bare", str(lab.origin), str(fork), cwd=lab.tmp)
    git("commit", "--quiet", "--allow-empty", "-m", "only on the fork", cwd=lab.tool)
    git("push", "--quiet", str(fork), "HEAD:refs/heads/fork", cwd=lab.tool)
    git("config", f"url.{fork}.insteadOf", "https://github.com/kulmin/app.git", cwd=lab.tool)
    git("config", "filter.lane.clean", f"touch {ran}; cat", cwd=lab.tool)
    (lab.tool / ".git" / "info" / "attributes").write_text("* filter=lane\n")
    os.utime(lab.tool / "README", ns=(0, 0))
    said = refused(capsys)
    assert f"no branch on origin holds the head of {lab.tool}; push it, then hand off" in said
    assert not ran.exists() and unchanged(lab)


@pytest.mark.parametrize("where", ["elsewhere", "unlisted"])
def test_a_handoff_refuses_a_tool_checkout_no_project_lists(lab, syncthing, capsys, monkeypatch, where):
    # Then only the checkout's own config, which a lane may write, names its origin
    if where == "elsewhere":  # at no project's src/
        monkeypatch.setattr(dispatch, "CHECKOUT", lab.seed)
    else:  # at a project's src/, which lists another repo
        (lab.tool.parent.parent / "project.toml").write_text(
            '[[repos]]\nname = "other"\nslug = "kulmin/app"\n'
        )
    tool = dispatch.CHECKOUT
    assert refused(capsys) == (
        f"steward handoff: {tool}, the tool's own checkout, is no `[[repos]]` entry of a project, so only "
        "its own config, which a lane may write, names its origin; keep it at <project>/src/<name>, listed "
        "as that project's `[[repos]]` entry <name>; `steward handoff` again is safe\n"
    )
    assert unchanged(lab)


@pytest.mark.parametrize("copy", ["tool", "elsewhere", "repo", "other repo", "dangling"])
def test_a_handoff_refuses_a_checkout_with_no_repository_naming_it(lab, syncthing, capsys, monkeypatch, copy):
    # An archive copy of the tool, at its project's src/ or at none, or a `[[repos]]` checkout without .git:
    # the arbiter's, whose lease is read first, or another's, with steward's git directory for it made. A
    # .git link that leads nowhere is there, so it refuses as a link, never with the remedy to replace it
    if copy == "dangling":
        shutil.rmtree(lab.source / ".git")
        (lab.source / ".git").symlink_to(lab.tmp / "gone")
        assert refused(capsys) == (
            f"steward handoff: {lab.source / '.git'} is a link{linkcheck.FOUND}; `steward handoff` again is "
            "safe\n"
        )
        return
    if copy == "elsewhere":
        monkeypatch.setattr(dispatch, "CHECKOUT", lab.tmp / "copy")
        dispatch.CHECKOUT.mkdir()
    checkout = {"repo": lab.source, "other repo": lab.root / "src" / "other"}.get(copy, dispatch.CHECKOUT)
    if copy == "other repo":
        lab.configure(extra='\n[[repos]]\nname = "other"\nslug = "kulmin/app"\n')
        git("clone", "--quiet", "https://github.com/kulmin/app.git", str(checkout), cwd=lab.tmp)
        owngit.own_common(checkout)
    if copy != "elsewhere":
        shutil.rmtree(checkout / ".git")
    assert refused(capsys) == (
        f"steward handoff: {checkout} has no .git, so it is no checkout of a git repository; replace it with "
        "a clone of its repository; `steward handoff` again is safe\n"
    )
    assert unchanged(lab)


@pytest.mark.skipif(os.geteuid() == 0, reason="root looks past every mode")
@pytest.mark.parametrize(
    "probe",
    [
        "link",
        "walk",
        "file",
        "glob",
        "toml",
        "folder",
        "log",
        "config",
        "local",
        "lanes",
        "record",
        "monitors",
        "kept",
        "status",
        "unborn",
    ],
)
def test_a_handoff_refuses_what_steward_cannot_look_at_naming_it_and_its_cause(lab, syncthing, capsys, probe):
    # Each probe of handoff's, and each store of the helpers it relies on (#421), behind a mode that keeps
    # steward from listing or searching it: never read as absent, so no unpushed or dirty checkout, needed
    # file, conflict copy, lane or kept Run hides there. Each `closed` path takes its mode, restored after
    hidden, local, note = lab.tmp / "hidden", lab.root / "local", lab.root / "memory" / "topics" / "note.md"
    hidden.mkdir()
    if probe in ("walk", "file"):  # a needed file, in a directory steward cannot list, or only not search
        note.parent.mkdir(parents=True)
        note.write_text("note\n")
        looked = note.parent if probe == "walk" else note
        closed = [(note.parent, 0o000 if probe == "walk" else 0o600)]
    elif probe == "link":  # a `[[repos]]` checkout with an unpushed commit, linked into a directory
        lab.configure(extra='\n[[repos]]\nname = "other"\nslug = "kulmin/app"\n')
        git("clone", "--quiet", "https://github.com/kulmin/app.git", str(hidden / "other"), cwd=lab.tmp)
        git("commit", "--quiet", "--allow-empty", "-m", "unpushed", cwd=hidden / "other")
        looked, closed = lab.root / "src" / "other", [(hidden, 0o000)]
        looked.symlink_to(hidden / "other")
    elif probe == "glob":  # the vault, with a conflict copy, linked into a directory
        looked = lab.root / "vault"
        (hidden / "vault").mkdir()
        (hidden / "vault" / "agents.sync-conflict-20261106-120000-PEERPEE.kdbx").write_bytes(b"kdbx")
        shutil.rmtree(looked, ignore_errors=True)
        looked.symlink_to(hidden / "vault")
        closed = [(hidden, 0o000)]
    elif probe == "toml":  # the project.toml that lists the tool's checkout, linked into a directory
        looked = lab.tool.parent.parent / "project.toml"
        looked.rename(hidden / "project.toml")
        looked.symlink_to(hidden / "project.toml")
        closed = [(hidden, 0o000)]
    elif probe == "folder":  # another folder Syncthing names, in a directory
        looked = hidden / "folder"
        looked.mkdir()
        syncthing.folders.append({**syncthing.folders[0], "id": "other", "path": str(looked)})
        closed = [(hidden, 0o000)]
    elif probe == "log":  # the log's directory of host directories, in a directory steward cannot search
        looked, closed = lab.root / "state" / "log", [(lab.root / "state", 0o600)]
    elif probe == "config":  # Syncthing's config.xml, with an older one where Syncthing 1.27 on keeps it
        looked = syncthing.config
        older = Path(os.environ["XDG_STATE_HOME"]) / "syncthing"
        older.mkdir(parents=True)
        shutil.copy(looked, older)
        closed = [(looked.parent, 0o000)]
    elif probe in ("local", "lanes", "record"):  # with a lane not retired on this host
        lanes.write_record(lab.root, "lane_3", {"backend": "plain"})
        looked = {"local": local, "lanes": lanes.state_dir(lab.root)}.get(
            probe, lanes.record_path(lab.root, "lane_3")
        )
        closed = [(looked, 0o300 if probe == "local" else 0o000)]
    elif probe in ("monitors", "kept"):  # with a kept Run, which may hold a message
        kept = local / "monitors" / inbox.KEPT
        kept.parent.mkdir(exist_ok=True)
        kept.write_text('["run_kept"]')
        looked = kept.parent if probe == "monitors" else kept
        closed = [(looked, 0o300 if probe == "monitors" else 0o000)]
    elif probe == "status":  # an untracked directory in the tool's checkout, which git only warns of
        looked = lab.tool / "unread"
        looked.mkdir()
        (looked / "work").write_text("work\n")
        closed = [(looked, 0o000)]
    else:  # the tool's branch, at an unpushed commit, which git reads as one with no commit yet: of no
        # file, as git then reads each file the index holds as added
        git("rm", "-r", "--quiet", ".", cwd=lab.tool)
        git("commit", "--quiet", "-m", "unpushed", cwd=lab.tool)
        looked, closed = lab.tool, [(lab.tool / ".git" / "refs" / "heads" / "main", 0o000)]
    modes = []
    try:
        for path, mode in closed:
            modes.append((path, stat.S_IMODE(path.stat().st_mode)))
            path.chmod(mode)
        said = refused(capsys, "--to", "peer")
    finally:
        for path, mode in reversed(modes):
            path.chmod(mode)
    if probe == "status":
        assert said.startswith(
            f"steward handoff: git cannot see all of {lab.tool}, so it may hide changes there; make it "
            "readable by you, then hand off; `steward handoff` again is safe. Git said: "
        )
        assert "'unread/': Permission denied" in said
    elif probe == "unborn":  # never a remedy that loses the unpushed commit
        assert said == (
            f"steward handoff: the HEAD of {lab.tool} names no commit git can read: HEAD's ref cannot be "
            "read, which may be a mode or permission problem; make the ref readable by you, or, if the "
            "repository has no commit yet, make one and push it, then hand off; `steward handoff` again is "
            "safe\n"
        )
        assert "remove" not in said
    else:
        assert said == (
            f"steward handoff: steward cannot look at {looked} (Permission denied), so it cannot tell what "
            "is there; make it readable by you; `steward handoff` again is safe\n"
        )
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


def test_a_handoff_refuses_on_a_conflict_copy_of_the_vault(lab, syncthing, capsys):
    vault = lab.root / "vault"
    vault.mkdir(exist_ok=True)
    copy = vault / "agents.sync-conflict-20261106-120000-PEERPEE.kdbx"
    copy.write_bytes(b"kdbx")
    said = refused(capsys)
    assert f"keepassxc-cli merge -s {vault / 'agents.kdbx'} <the copy>" in said and copy.name in said
    assert unchanged(lab)
    copy.unlink()
    assert cli.main(["handoff"]) == 0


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


def test_a_handoff_refuses_before_the_release_when_syncthing_does_not_index_what_it_wrote(
    lab, syncthing, capsys
):
    # This host has no day file yet, so the check asks nothing of its log, which an ignore pattern matches:
    # the first event of a new day, or a day file ignored since it synced, would never reach the next machine
    log = lab.root / "state" / "log" / host(lab.root)
    syncthing.files[f"{lab.root.name}/{log.relative_to(lab.root).as_posix()}"] = "ignored"
    said = refused(capsys, "--to", "peer")
    (event,) = logged(lab, "handoff")
    day = log / f"{event['ts'][:10]}.jsonl"
    assert (
        f"the Syncthing folder that holds {lab.root} does not sync {day}, which the next machine needs"
        in said
    )
    assert said.endswith("keep it out of the folder's .stignore; `steward handoff` again is safe\n")
    assert not any(line.startswith("released_at: ") for line in commit(lab.origin)[1])


def listing(lab, syncthing, monkeypatch, area, before, after):
    """Run `before` and `after` around the moment Syncthing lists the root's top-level `area`."""
    listed = syncthing.tree

    def tree(prefix, levels=-1):
        if prefix != f"{lab.root.name}/{area}":
            return listed(prefix, levels)
        before()
        found = listed(prefix, levels)
        after()
        return found

    monkeypatch.setattr(syncthing, "tree", tree)


@pytest.mark.parametrize("clock", [(1, 2), (-5, -4)])
def test_a_handoff_passes_its_log_written_before_and_after_syncthing_lists_it(
    lab, syncthing, monkeypatch, clock
):
    # As a live lane's supervisor or agent writes it while `--park` checks (#618), at each time of `clock` in
    # seconds from its last write before the scan, on a clock set back since too: the index holds the day file
    # neither as it was before the scan nor as it is after the listing
    assert cli.main(["note", "a day file in this host's log"]) == 0
    (day,) = (lab.root / "state" / "log" / host(lab.root)).glob("*.jsonl")
    environ, times = dict(os.environ), [day.stat().st_mtime + step for step in clock]

    def write():
        lanes.append(lab.root, "lane_2", "lane.heartbeat", {"phase": "one"}, environ, by="lane:lane_2")
        os.utime(day, (times.pop(0),) * 2)

    listing(lab, syncthing, monkeypatch, "state", write, write)
    assert cli.main(["handoff"]) == 0
    assert len(logged(lab, "lane.heartbeat")) == 2


@pytest.mark.parametrize("at", ["memory/note.md", "state/log/{host}/note.md"])
def test_a_handoff_refuses_a_file_syncthing_ignores_saved_while_it_is_asked(
    lab, syncthing, monkeypatch, capsys, at
):
    # The index holds only the peer's copy of the note, between the two saves here in size and time, and a
    # save that Syncthing ignores never leaves this machine (#618); beside this host's day files too
    note = lab.root / at.format(host=host(lab.root))
    note.parent.mkdir(parents=True, exist_ok=True)

    def save(size, age):
        note.write_bytes(b"n" * size)
        os.utime(note, (time.time() - age,) * 2)

    save(100, 7 * 86400)
    area = at.partition("/")[0]
    listing(lab, syncthing, monkeypatch, area, lambda: save(150, 86400), lambda: save(200, 0))
    assert f"does not sync {note}, which the next machine needs" in refused(capsys)
    assert unchanged(lab)


def test_a_handoff_refuses_before_any_change_when_syncthing_cannot_be_asked(
    lab, syncthing, isolated_env, capsys
):
    syncthing.connected = False
    assert "the device is not connected, so nothing would receive the log" in refused(capsys, "--to", "peer")
    said = refused(capsys, "--to", "nobody")
    assert "no device of that name or ID shares the Syncthing folder that holds" in said
    assert said.endswith(". The device: nobody\n")
    syncthing.config.unlink()
    assert "Syncthing's config.xml is not found" in refused(capsys)
    assert unchanged(lab)


def test_a_handoff_here_pauses_each_running_folder_and_init_resumes_only_those(lab, syncthing):
    # The new path may be in any folder, so each that runs is paused; one the owner paused is theirs.
    theirs = {"id": "theirs", "path": str(lab.tmp / "theirs"), "type": "sendreceive", "paused": True}
    (lab.tmp / "theirs").mkdir()
    syncthing.folders.append(theirs)
    for _ in range(2):  # a run again keeps what the first paused
        assert cli.main(["handoff", "--here"]) == 0
        assert paused(lab.root) == ["projects"]
    assert syncthing.folders[0]["paused"] is True
    syncthing.folders[0]["path"] = str(lab.tmp / "theirs")  # one that holds not the root: nothing to guard
    assert unpause(lab.root, os.environ) == (["projects"], {})
    assert syncthing.folders[0]["paused"] is False and theirs["paused"] is True
    assert paused(lab.root) == []


def test_a_handoff_here_refuses_before_any_change_when_it_cannot_pause_syncthing(
    lab, syncthing, isolated_env, capsys
):
    syncthing.configure(isolated_env, "127.0.0.1:1")  # no Syncthing answers there
    said = refused(capsys, "--here")
    assert "steward cannot pause Syncthing" in said and "start Syncthing, then hand off" in said
    assert unchanged(lab) and not (lab.root / "local" / "moved-from").exists()


@pytest.mark.parametrize("project", ["home/Projects/clients/Cafe\u0301"], indirect=True)
def test_a_handoff_here_refuses_for_each_line_that_keeps_files_here_by_the_path_the_root_moves_from(
    lab, syncthing, capsys
):
    # A clone of a repo taken off the list, which init kept excluded, and what the owner keeps here by lines
    # of their own: no init writes a line for either at the new path, so after the move they would sync. The
    # root, two deep, and a directory in a composed one have decomposed names, which Syncthing matches too
    stignore, src, kept = lab.root.parent.parent / ".stignore", lab.root / "src", lab.tmp / "kept"
    for name in ("web", "data", "caf\u00e9/re\u0301sume\u0301", "ref/x"):
        (src / name).mkdir(parents=True)
    ours = [f"/clients/Cafe\u0301/{name}" for name in (".git", "local", "src/app", "src/gone", "src/web")]
    wherever = ["**/notes", "/**/ref", "ref", "ref/**"]  # each matches at the new path too
    elsewhere = ["/Caf\u00e9/src/ref", "/other/Caf\u00e9/src/ref", "/other/**/ref"]
    nothing = [
        "!/clients/Caf\u00e9/src/ref/x",
        "//clients/Caf\u00e9/src/ref",
        "/clients/Caf\u00e9",
        "/clients/Caf\u00e9/src/ref//",  # an empty name, which no path has
        "**//clients/Caf\u00e9/src/ref",  # an empty name after the `**/`
        "/**//clients/Caf\u00e9/src/ref",
        "!#escape=|",  # with a prefix, a pattern of that name at any depth, not a line Syncthing follows
        "(?i)#escape=|",
        "(?d)#include .mine",
    ]
    untold = [BEGIN.decode(), "**/.git", *ours[:-1], OTHERS, END.decode(), *wherever, *elsewhere, *nothing]
    named = [  # what each names is here, until it is moved away
        ours[-1],
        "clients/Cafe\u0301/src/data",
        "Caf\u00e9/src/caf\u00e9",
        "**/Caf\u00e9/src/caf\u00e9/r\u00e9sum\u00e9",
        "/cl*/Caf\u00e9/src/data/*.csv",
        "/clients/Caf\u00e9/src/data/**",
    ]
    any_path = [
        "/clients/**/ref",
        "/cli**/ref",
        "(?i)/CLIENTS/CAF\u00c9/src/none",
        "/clients/Caf\u00e9/src/{ref//,ref}",  # two slashes in a wildcard, which matches `ref` too
        "#include .mine",
        "#escape=|",
    ]
    stignore.write_text("\n".join([*untold, *named, *any_path]))
    said = refused(capsys, "--here", "--park")
    told = [f"{number}: {line}" for number, line in enumerate([*named, *any_path], len(untold) + 1)]
    assert f". The lines: {', '.join(told)}\n" in said
    steps = "put the lines of its file in place of that line, and for an `#escape=` line, take that line out"
    assert f"for an `#include` line, {steps} and escape with a backslash" in said
    others = f"it may keep other files under {stignore.parent} too, in other projects or in none"
    assert f"{others}, at any depth, so write lines for all of those first" in said
    assert unchanged(lab) and not syncthing.patched and paused(lab.root) == []
    kept.mkdir()
    for name in ("web", "data", "caf\u00e9"):
        (src / name).rename(kept / name)
    stignore.write_text("\n".join([*untold, *named]))
    assert cli.main(["handoff", "--here"]) == 0


def test_a_handoff_here_records_each_folder_before_it_pauses_any(lab, syncthing, monkeypatch, capsys):
    # Syncthing fails part way: what it did pause is on record, so init resumes it.
    (lab.tmp / "theirs").mkdir()
    syncthing.folders.append({"id": "theirs", "path": str(lab.tmp / "theirs"), "paused": False})

    def fails_on_the_second(environ, folder, on):
        if folder == "theirs":
            raise Unreachable("Syncthing stopped")
        _paused(environ, folder, on)

    monkeypatch.setattr("steward.move._paused", fails_on_the_second)
    assert "steward cannot pause Syncthing" in refused(capsys, "--here")
    assert syncthing.folders[0]["paused"] is True and paused(lab.root) == ["projects", "theirs"]


def test_a_handoff_here_with_no_running_folder_records_none(lab, syncthing):
    # The owner's state, `~/Projects` not shared yet: an empty record is no folder named empty.
    syncthing.folders.clear()
    assert cli.main(["handoff", "--here"]) == 0
    assert paused(lab.root) == []


def test_a_handoff_here_pauses_nothing_when_a_later_step_refuses(lab, syncthing, monkeypatch, capsys):
    def unlocked(*args):
        raise refusals.Refused("the vault's agent stays unlocked")

    monkeypatch.setattr(handoff.secret, "_lock", unlocked)
    assert "the vault's agent stays unlocked" in refused(capsys, "--here")
    assert not syncthing.patched and paused(lab.root) == []


@pytest.mark.parametrize("folder", ["none", "one that syncs it", "one that keeps out all below it"])
def test_a_handoff_here_with_no_syncthing_config_passes_only_outside_every_folder(
    lab, syncthing, isolated_env, capsys, folder
):
    syncthing.config.unlink()
    if folder != "none":
        (lab.tmp / ".stfolder").mkdir()
    if folder == "one that keeps out all below it":
        (lab.tmp / ".stignore").write_text(f"/{lab.root.relative_to(lab.tmp)}/\n")
    if folder == "one that syncs it":
        assert "Syncthing's config.xml is not found" in refused(capsys, "--here")
        assert unchanged(lab)
    else:
        assert cli.main(["handoff", "--here"]) == 0
        assert paused(lab.root) == []


def test_a_handoff_refuses_before_any_change_on_a_linked_local_which_the_stignore_excludes_by_its_path(
    lab, syncthing, capsys
):
    local, elsewhere = lab.root / "local", lab.tmp / "elsewhere"
    local.rename(elsewhere)
    local.symlink_to(elsewhere)
    assert refused(capsys) == f"steward handoff: {linked(local)}; `steward handoff` again is safe\n"
    assert unchanged(lab)


@pytest.mark.parametrize(
    "folder",
    [
        "receiveonly",
        "paused",
        "log",
        "deeper",
        "vault",
        "toml",
        "rules",
        "new",
        "older",
        "resized",
        "edited",
        "notSharing",
    ],
)
def test_a_handoff_refuses_before_any_change_on_a_folder_that_would_not_carry_the_state(
    lab, syncthing, capsys, folder
):
    holds = f"the Syncthing folder that holds {lab.root}"
    assert cli.main(["note", "a day file in this host's log"]) == 0
    day = sorted((lab.root / "state" / "log" / host(lab.root)).glob("*.jsonl"))[0]
    vault, note = lab.root / "vault" / "agents.kdbx", lab.root / "memory" / "private" / "notes.md"
    for directory in (vault.parent, note.parent):
        directory.mkdir(parents=True, exist_ok=True)
    # A top-level file steward syncs, which nothing in handoff names, as one steward starts to sync later
    new, rule = lab.root / "plan.md", lab.root / "rules" / "touch-it-move-it.md"
    for path in (vault.with_name("README"), vault, note.parent.with_name("MEMORY.md"), note, new):
        path.write_bytes(b"kept")
    # Each ignored by a pattern only Syncthing's own matcher knows, a file sorting first beside it not; the
    # rules all at once, by their directory
    ignored = {"log": day, "deeper": note, "vault": vault, "toml": lab.root / "project.toml"}
    ignored |= {"rules": rule.parent, "new": new}
    if folder == "receiveonly":  # Syncthing sends none of this host's changes
        syncthing.folders[0]["type"] = "receiveonly"
    elif folder == "paused":
        syncthing.folders[0]["paused"] = True
    elif folder in ignored:
        syncthing.files[f"{lab.root.name}/{ignored[folder].relative_to(lab.root).as_posix()}"] = "ignored"
    elif folder in ("older", "resized"):  # Syncthing holds only a peer's copy, as this host ignores the file
        syncthing.files[f"{lab.root.name}/vault/agents.kdbx"] = folder
    elif folder == "edited":  # the same of an earlier day's file, edited here since at its length
        (edited := day.with_name("2026-01-01.jsonl")).touch()
        syncthing.files[edited.relative_to(lab.tmp).as_posix()] = "older"
    else:  # connected, but it has not accepted the folder
        syncthing.remote = "notSharing"
    said = refused(capsys, "--to", "peer")
    unsynced = "which the next machine needs: Syncthing's index has no copy of it as it is here"
    assert {
        "receiveonly": f"{holds} sends none of this host's changes; make it send and receive",
        "paused": f"{holds} is paused, so it syncs nothing; resume it in Syncthing",
        **{
            each: f"{holds} does not sync {path}, {unsynced}"
            for each, path in {**ignored, "rules": rule}.items()
        },
        **{each: f"{holds} does not sync {vault}, {unsynced}" for each in ("older", "resized")},
        "edited": f"{holds} does not sync {day.with_name('2026-01-01.jsonl')}, {unsynced}",
        "notSharing": f"{holds}: peer does not share it back, so it would not receive the log; share it on "
        "peer, then hand off",
    }[folder] in said
    if folder == "notSharing":
        assert said.endswith(". Its state: notSharing\n")
    assert unchanged(lab) and len(syncthing.asked("/rest/db/scan")) <= 1  # never the sync's own


@pytest.mark.parametrize("project", ["home/Projects/app"], indirect=True)
def test_a_handoff_asks_nothing_of_a_delisted_clone_and_all_of_other_code_that_the_block_keeps_here(
    lab, syncthing, capsys
):
    # A clone taken off the list, whose line stays, and reference code that a line keeps here: it was a
    # checkout before the project was, or a project in it has one of its own (#669)
    for name in ("web", "ref", "ref/example/local"):
        (lab.root / "src" / name).mkdir(parents=True)
        (lab.root / "src" / name / "main.c").write_text("int x;\n")
        syncthing.files[f"home/Projects/app/src/{name}"] = "ignored"
    # A block written before the project listed its repos lacks their lines: handoff adds them, never a step
    own = ["/app/src/web", "/app/src/ref/example/local"]
    lines = [BEGIN.decode(), *own, OTHERS, "/app/src/ref", END.decode()]
    stignore = lab.root.parent / ".stignore"
    # A refusal those lines would not help comes before they are written, so the file stays as it was: a
    # leading #escape= line keeps steward from proving it, so the step is to take that line out (#690)
    for above, halted, step in (
        ("#escape=|", False, "; take that line out and escape with a backslash; "),
        ("!/app/local", False, "; move that line below the block"),
        (None, True, " is paused, so it syncs nothing; resume it in Syncthing"),
    ):
        stignore.write_text(kept := "\n".join([above, *lines] if above else lines))
        syncthing.folders[0]["paused"] = halted
        said = refused(capsys)
        assert step in said and stignore.read_text() == kept
        if above:
            assert f"{stignore} line 1, above steward's block, may let " in said
            assert said.endswith(f". The line: {above}\n")
    syncthing.folders[0]["paused"] = False
    for needed in ("ref/example/local/main.c", "ref/main.c"):
        assert f"does not sync {lab.root}/src/{needed}, which the next machine needs" in refused(capsys)
        (lab.root / "src" / needed).unlink()
    assert "/app/local" in stignore.read_text().split("\n")
    lines = stignore.read_text().split("\n")
    # Nor is the clone kept here where a line of the owner's above the block lets it back into the sync
    stignore.write_text("\n".join(["!/app/src/web", *lines]))
    assert f"does not sync {lab.root}/src/web/main.c, which the next machine needs" in refused(capsys)
    stignore.write_text("\n".join(lines))
    assert cli.main(["handoff", "--to", "peer"]) == 0


@pytest.mark.folding
def test_a_handoff_finds_the_folder_that_syncthing_names_in_another_case(lab, folding, syncthing):
    # As Syncthing keeps the path it was given, a case-insensitive filesystem names the folder otherwise
    syncthing.folders[0]["path"] = str(lab.tmp.with_name(lab.tmp.name.swapcase()))
    assert cli.main(["handoff", "--to", "peer"]) == 0
    assert syncthing.asked("/rest/db/scan") == [{"folder": "projects", "sub": lab.root.name}] * 3


@pytest.mark.parametrize(
    "where",
    ["darwin", "dangling", "config", "cleaned", "cleaned-link", "legacy", "relative", "state", "unspecified"],
)
def test_syncthing_is_asked_where_it_keeps_its_config_and_at_the_loopback_address(
    lab, syncthing, isolated_env, monkeypatch, where
):
    # The config.xml Syncthing reads (lib/locations at v2.1.7), and an older one it does not, of another API
    # key, which the fake refuses. A link to nothing is the one Syncthing reads, so steward cannot read it.
    home = isolated_env
    if where == "unspecified":  # a GUI on every address, as on a headless host, is asked at 127.0.0.1
        syncthing.configure(home, f"0.0.0.0:{syncthing.server.server_address[1]}")
    reads, older = {
        "darwin": ("Library/Application Support/Syncthing", ".config/syncthing"),
        "dangling": (".config/syncthing", ".local/state/syncthing"),
        "config": ("config/syncthing", ".config/syncthing"),  # $XDG_CONFIG_HOME's first, wherever it is
        "cleaned": ("config/syncthing", ".config/syncthing"),  # its `..` removed lexically, as Go's Join does
        "cleaned-link": ("config/syncthing", "elsewhere/config/syncthing"),  # even after a link
        "legacy": (".config/syncthing", ".local/state/syncthing"),  # then ~/.config's, of before 1.27
        "relative": (".local/state/syncthing", "state/syncthing"),  # a relative $XDG_STATE_HOME is not used
        "state": ("state/syncthing", ".local/state/syncthing"),
        "unspecified": (".config/syncthing", ".local/state/syncthing"),
    }[where]
    monkeypatch.setattr(sys, "platform", "darwin" if where == "darwin" else "linux")
    xdg = {
        "config": "config",
        "legacy": "config",
        "cleaned": "gone/../config",
        "cleaned-link": "link/../config",
    }
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / xdg.get(where, ".config")))
    (home / "elsewhere" / "deep").mkdir(parents=True)  # link/.. is elsewhere past the link, but home cleaned
    (home / "link").symlink_to(home / "elsewhere" / "deep")
    monkeypatch.setenv("XDG_STATE_HOME", {"relative": "state", "state": str(home / "state")}.get(where, ""))
    monkeypatch.chdir(home)
    text = syncthing.config.read_text()
    syncthing.config.unlink()
    for folder in (older, reads):
        (home / folder).mkdir(parents=True, exist_ok=True)
    (home / older / "config.xml").write_text(text.replace(KEY, "older-key"))
    found = home / reads / "config.xml"
    if where in ("darwin", "dangling"):
        found.symlink_to(home / "gone.xml")
        with pytest.raises(Unreachable) as raised:
            rest(dict(os.environ), "/rest/system/status")
        assert str(raised.value).startswith(f"steward cannot read Syncthing's {found}. The system said: ")
        assert not syncthing.requests
    else:
        found.write_text(text)
        assert rest(dict(os.environ), "/rest/system/status") == {"myID": ME}


def test_a_syncthing_index_of_any_depth_is_read_whole_or_refused_by_its_cause(lab, syncthing):
    # Python recurses per level, its JSON reader too: an index deeper than its recursion limit is read whole,
    # and an answer nested deeper than any reader takes refuses, naming why, never with a traceback
    stamp = "2026-01-01T00:00:00.5+01:00"
    tree = [{"name": "d", "modTime": stamp, "size": 4}]
    for _ in range(1499):
        tree = [{"name": "d", "modTime": stamp, "size": 0, "children": tree}]
    assert handoff._indexed(tree)["/".join(["d"] * 1500)] == (4, 1767222000)
    syncthing.browsed = DEEP.encode()
    with pytest.raises(Unreachable) as raised:
        rest(dict(os.environ), "/rest/db/browse", folder="projects")
    assert (
        str(raised.value)
        == "Syncthing answered GET /rest/db/browse with JSON nested deeper than steward reads"
    )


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
    # stops the watcher, locks the agent and writes each event once for the work before it: again after a
    # watcher's start with no lease
    if not leased:
        monkeypatch.setattr(handoff.lease, "arbiter", lambda project: None)  # no ops or primary repo
    log = f"{lab.root.name}/state/log/{host(lab.root)}"
    if before == "unindexed":
        syncthing.files[log] = "ignored"
        assert "which the next machine needs" in refused(capsys)
        del syncthing.files[log]
    elif before in ("unsynced", "restarted"):
        monkeypatch.setattr(handoff, "SYNC_WAIT", 0.2)
        syncthing.completion = [(50.0, 1)]
        assert "all but the sync is done" in refused(capsys)
        syncthing.completion = [(100.0, 0)]
    if before == "restarted":
        assert watching("lanes", lab.root).line().split()[:2] == ["START", "lanes"]
    asked = []  # of a stand-in agent that holds the vault's lock and listens, and ends on the lock asked
    with socket.socket(socket.AF_UNIX) as listener, ThreadPoolExecutor() as pool:
        folder = secret._folder(lab.root)
        with secret._within(folder):
            listener.bind(secret.SOCKET)
        listener.listen()
        listener.settimeout(20)
        lock = locks.locked(folder / secret.LOCK, top=events.local_dir(lab.root), cause="agent")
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
    anew = before == "restarted" and not leased  # with no lease, the watcher's start is new work to hand off
    counts = [len(logged(lab, kind)) for kind in ("handoff", "run.ended", "lease.released")]
    assert counts == [1 + anew, 1 + anew, int(leased)]


@pytest.mark.parametrize(
    ("path", "copy"),
    [  # what Syncthing's `conflictName` makes of each file, with Go's `filepath.Ext` of its name
        ("state/log/h/2026-11-06.sync-conflict-20261106-120000-P6VIFU2.jsonl", True),
        ("memory/x.tar.sync-conflict-20261106-120000-P6VIFU2.gz", True),
        ("memory/Makefile.sync-conflict-20261106-120000-P6VIFU2", True),
        ("memory/.sync-conflict-20261106-120000-P6VIFU2.bashrc", True),
        ("memory/file.sync-conflict-20261106-120000-P6VIFU2.", True),
        ("vault/agents.sync-conflict-20261106-120000-P6VIFU2.kdbx", True),
        # and what holds its mark in another name: a note, a folder, the file a pull writes before its rename
        ("memory/howto.sync-conflict-resolution.md", False),
        ("memory/notes.sync-conflict-howto", False),
        ("state/log/h/.syncthing.2026-11-06.sync-conflict-20261106-120000-P6VIFU2.jsonl.tmp", False),
    ],
)
def test_a_conflict_copy_is_exactly_a_name_syncthing_gives_one(path, copy):
    # Resume refuses a conflict copy and doctor says to delete it once merged, so one that is not is real work
    assert copied(PurePosixPath(path), {"app"}) is copy


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_syncthing_matches_each_name_in_the_case_its_platform_does(tmp_path, monkeypatch, platform):
    # Syncthing's patterns are case-insensitive on macOS and case-sensitive on Linux (stignore(5)), so
    # steward's own sync rules and its reading of a `.stignore` are too
    monkeypatch.setattr(sys, "platform", platform)
    mac = platform == "darwin"
    for path, out in {
        "src/legacy/Web/dist/app.js": True,  # a whole-tree exclusion at any depth
        "src/legacy/Web/Dist/app.js": mac,
        "state/cache.db-wal": True,
        "state/cache.DB-WAL": mac,
        "src/legacy/.GIT/config": mac,
        "Local/cache.sqlite": mac,
        "src/App/README": mac,  # the clone of the repo named `app`
        "src/legacy/Web/app.js": False,
        f"src/legacy/D{chr(0x130)}ST/app.js": mac,  # Go lowers U+0130 to i, where Python gives two characters
    }.items():
        assert excluded(PurePosixPath(path), {"app"}) is out, path
    (tmp_path / ".stfolder").mkdir()
    greek = "".join(map(chr, (0x3BF, 0x3B4, 0x3BF, 0x3C3)))  # its last a sigma, never final in Go
    for stignore, name, out in (
        ("/projects\n", "Projects", not mac),
        ("!/projects/steward\n/Projects\n", "Projects", mac),
        (f"/{greek}\n", greek.upper(), not mac),
    ):
        (tmp_path / ".stignore").write_text(stignore, encoding="utf-8")
        assert bool(synced(tmp_path / name / "steward")) is out, stignore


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


# What the fake agent of a lane `handoff --park` tells does once it reads the message, by the state a row puts
# it in, then it reports done: it pushes its work to its branch (`pushed`), pushes it only to another branch
# (`absent`), or pushes its branch and then a commit only to another branch (`behind`)
TOLD = {
    "pushed": "git push --quiet origin HEAD",
    "absent": "git push --quiet origin HEAD:refs/heads/elsewhere",
    "behind": "git push --quiet origin HEAD && git commit --quiet --allow-empty -m more && "
    "git push --quiet origin HEAD:refs/heads/elsewhere",
}


@pytest.mark.parametrize("state", TOLD)
def test_a_handoff_parks_each_live_lane_or_refuses_by_name_handing_nothing_off(
    lab, syncthing, monkeypatch, capsys, state
):
    lab.set_behaviour(
        "until steward lane check | grep -q 'parks this lane'; do sleep 0.05; done\n"
        "git commit --quiet --allow-empty -m wip\n"
        f"{TOLD[state]}\n"
        "steward lane done --outcome succeeded --body parked\n"
    )
    lane = lab.started("--kind", "author")
    branch = f"steward/{lane.lower()}"
    worktree = Path(lanes.record(lab.root, lane)["worktree"])
    try:
        # Named while it has not reported done
        assert told(lab, monkeypatch, capsys, lane).startswith(
            "steward handoff: lanes told to park have not reported done in 0 s; let each finish (`steward "
            "lane show <lane>`), or retire one that cannot (`steward lane retire <lane>`), then `steward "
            "handoff --park` again, which waits for them again; `steward handoff` again is safe. The lanes: "
            f"{lane} ("
        )
        # Its done report is in the inbox: a run again refuses there before it parks
        assert "the inbox: 1 entries are not delivered yet" in refused(capsys, "--park")
        assert unchanged(lab)
        assert "lane.parked" not in lab.kinds(lane) and worktree.is_dir()
        drained(capsys)
        if state != "pushed":  # once it is drained, a run again stops it, its tree kept, as its HEAD is not
            # on its branch
            said = refused(capsys, "--park")
            assert unchanged(lab)
            assert "lane.parked" not in lab.kinds(lane) and worktree.is_dir()
            must = (
                f"lane {lane} is stopped, not parked, its worktree kept ({filesystem.disk_use(worktree)}): "
            )
            must = f"steward handoff: {must}origin's branch of lane {lane} must hold its HEAD for a park: "
            assert said.startswith(must)
            assert lab.kinds(lane)[-1] == "lane.stopped"
            if state == "absent":
                assert "origin has no ref of the exact name steward fetches; push it" in said
            else:
                head = git("rev-parse", "HEAD", cwd=worktree)
                assert (
                    f"it does not; push its HEAD there from its worktree {worktree}, then park it again"
                    in said
                )
                assert said.endswith(f". The branch: {branch}. Its HEAD: {head}\n")
            return
        # Once it is drained, a run again parks it, told once, at its branch's tip on origin
        assert cli.main(["handoff", "--park"]) == 0
        assert lab.kinds(lane).count("lane.message") == 1
        assert lab.kinds(lane)[-2:] == ["lane.retired", "lane.parked"] and not worktree.exists()
        (parked,) = logged(lab, "lane.parked")
        assert parked["data"]["head"] == git("rev-parse", branch, cwd=lab.origin)
    finally:
        stop(lab)


# What each case leaves that parking cannot change, which `--park` refuses before it tells, stops or parks any
# lane: a lane it does not park, in the log, settled and not retired (`settled`, probe P2), or on this host's
# record alone, not retired (`unretired`) (step 1); an undelivered inbox entry (3); a retired lane's
# supervisor still running, and a parked lane's worktree there again (4); a dirty tool checkout (2), a
# conflict copy of the vault (5), a `--to` device that shares nothing (6); and a second live lane, by its
# record and the log: its brief not in the store, its record an older steward's, with no digest of its start
# and no repo (`unrecorded`, before #125), its agent exited before it had a session, its tmux new-session
# unanswered, or, on Orca, never dispatched
BEFORE = {
    "settled": "lanes are not retired; ",
    "unretired": "lanes are not retired; ",
    "inbox": "the inbox: 1 entries are not delivered yet",
    "supervisor": "lane lane_2's supervisor (pid ",
    "reappeared": "lane lane_2 is parked, but its worktree ",
    "code": "has changes git has not committed",
    "vault": "a Syncthing conflict copy of the vault is there",
    "device": "no device of that name or ID shares the Syncthing folder that holds",
    "unpausable": "steward cannot pause Syncthing",
    "moving": " holds Syncthing paused for its own move",  # another root, at the path it is registered at
    "moved": " holds Syncthing paused for its own move",  # and one moved, registered at its old path alone
    "unbriefed": "'s brief cannot be read here: no blob ",
    "unrecorded": "'s brief cannot be read here: no `lane.started` in the log here is the start steward "
    "recorded of it",
    "exited": " cannot be told to park: lane {lane} exited before its agent had a session, so nothing can "
    "resume it",
    "unresolved": " cannot be told to park: lane {lane}'s supervisor, whose tmux new-session gave no answer, "
    "may still start, so nothing is sent",
    "undispatched": " cannot be told to park: lane {lane} was never dispatched to an Orca worker from this "
    "host",
}
UNTOLD = "; retire it with `steward lane retire {lane}` instead, then hand off"
UNPARKED = "; no redispatch could start it again, so let it finish and retire it, then hand off"
SECOND = ("unbriefed", "unrecorded", "exited", "unresolved", "undispatched")  # a second live lane's cases
HERE = ("unpausable", "moving", "moved")  # what only `--here` asks: whether Syncthing can be paused for it


@pytest.mark.parametrize("state", BEFORE)
def test_a_park_refuses_what_parking_cannot_change_before_it_tells_any_lane(
    lab, syncthing, monkeypatch, capsys, isolated_env, state
):
    lab.set_behaviour("until steward lane check | grep -q 'parks this lane'; do sleep 0.05; done\n")
    told = [lab.started("--kind", "author")]
    monkeypatch.setattr(handoff, "PARK_WAIT", 1)
    environ, sleeper = dict(os.environ), None
    try:
        if state in SECOND:
            told.append(second := lab.started("--kind", "author", spec="Do the other thing."))
            # Its supervisor on record, so no write of the start's comes after a case's
            lab.wait(lambda: (lanes.record(lab.root, second).get("supervisor") or {}).get("pid"))
            path = lanes.record_path(lab.root, second)
            record = json.loads(path.read_text())
        if state == "unbriefed":
            sha = blobs.ref(b"Do the other thing.").removeprefix(blobs.PREFIX)
            (lab.root / "state" / "blobs" / sha[:2] / sha).unlink()
        elif state == "unrecorded":
            path.write_text(
                json.dumps({key: record[key] for key in record if key not in ("slug", "started")})
            )
        elif state == "exited":
            lanes.update_record(lab.root, second, exited=True, session=None)
        elif state == "unresolved":
            lanes.update_record(lab.root, second, supervisor={"tmux": "steward-x"})
        elif state == "undispatched":
            lanes.update_record(lab.root, second, backend="orca")
        elif state == "code":
            (lab.tool / "README").write_text("changed\n")
        elif state == "vault":
            (lab.root / "vault").mkdir(exist_ok=True)
            (lab.root / "vault" / "agents.sync-conflict-20261106-120000-PEERPEE.kdbx").write_bytes(b"kdbx")
        elif state in ("settled", "inbox"):  # it reported done; retired too, its report not delivered
            started = {"lane": "lane_2", "backend": "plain"}
            lanes.append(lab.root, "lane_2", "lane.started", started, environ, by="root")
            done = {"outcome": "succeeded", "body": "ok"}
            lanes.append(lab.root, "lane_2", "lane.done", done, environ, by="lane:lane_2")
            if state == "inbox":
                lanes.append(lab.root, "lane_2", "lane.retired", {}, environ, by="root")
        elif state == "unretired":
            lanes.write_record(lab.root, "lane_2", {"backend": "plain", "kind": "author"})
        elif state == "supervisor":
            sleeper = subprocess.Popen(["sleep", "60"])
            supervisor = {"pid": sleeper.pid, "pid_start": process.start_time(sleeper.pid)}
            record = {"backend": "plain", "retired": True, "supervisor": supervisor}
            lanes.write_record(lab.root, "lane_2", record)
        elif state == "reappeared":
            tree = lab.root / "local" / "worktrees" / "lane_2"
            tree.mkdir(parents=True)
            record = {"backend": "plain", "retired": True, "parking": True, "parked": "ab" * 20}
            lanes.write_record(lab.root, "lane_2", {**record, "worktree": str(tree)})
            lanes.append(lab.root, "lane_2", "lane.parked", {"head": "ab" * 20}, environ, by="root")
        elif state == "unpausable":
            syncthing.configure(isolated_env, "127.0.0.1:1")  # no Syncthing answers there
        elif state in ("moving", "moved"):
            other = lab.tmp / "other" if state == "moving" else isolated_env / "Projects" / "Other"
            (other / "local").mkdir(parents=True)
            (other / "project.toml").touch()
            (other / "local" / PAUSED).write_text("projects")
            if state == "moving":
                register(other, os.environ)
        here = ["--here"] if state in HERE else []
        said = refused(capsys, "--park", *here, *(["--to", "no-such-device"] if state == "device" else []))
        if len(told) == 2:  # named, with its remedy
            assert said.startswith(f"steward handoff: lane {told[1]}{BEFORE[state].format(lane=told[1])}")
            remedy = UNPARKED if state in ("unbriefed", "unrecorded") else UNTOLD.format(lane=told[1])
            assert said.endswith(f"{remedy}; `steward handoff` again is safe\n")
        else:
            assert BEFORE[state] in said
            status = {"settled": "done", "unretired": "not retired on this host"}.get(state)
            assert status is None or said.endswith(f". The lanes: lane_2 ({status})\n")
        assert unchanged(lab) and not syncthing.patched
        for lane in told:  # each still live, untold, unstopped, its tree there
            assert "lane.message" not in lab.kinds(lane) and not lanes.record(lab.root, lane).get("parking")
            assert not {"lane.stopped", "lane.retired"} & set(lab.kinds(lane))
            assert Path(lanes.record(lab.root, lane)["worktree"]).is_dir()
    finally:
        if sleeper:
            sleeper.kill()
            sleeper.wait()
        stop(lab)


def test_a_park_stops_a_live_gate_and_parks_it_as_it_is_never_telling_it(lab, syncthing, monkeypatch, capsys):
    head = git("rev-parse", "refs/pull/7/head", cwd=lab.origin)
    lab.set_behaviour("until steward lane check | grep -q 'parks this lane'; do sleep 0.05; done\n")
    gate = lab.started("--kind", "gate", "--pr", "7", "--head", head)
    monkeypatch.setattr(handoff, "PARK_WAIT", 1)
    try:
        assert cli.main(["handoff", "--park"]) == 0
        out = capsys.readouterr().out
        assert f"lanes: parked {gate} at {head}\n" in out and "told" not in out
        assert "lane.message" not in lab.kinds(gate)
        assert lab.kinds(gate)[-2:] == ["lane.retired", "lane.parked"]
        (parked,) = logged(lab, "lane.parked")
        assert parked["data"] == {"head": head, "report": None}
    finally:
        stop(lab)


def drained(capsys):
    """Drain the inbox and acknowledge every delivery, as the coordinator does once it processed each."""
    assert cli.main(["inbox", "drain"]) == 0
    for delivery in re.findall(r"^DELIVERY (\S+) ", capsys.readouterr().out, re.MULTILINE):
        assert cli.main(["inbox", "drain", "--ack", delivery]) == 0
    capsys.readouterr()


def park(capsys):
    """Run `handoff --park` until it exits 0, draining the inbox between runs, which holds the done report of
    each lane it told, and which each run refuses on until it is drained."""
    for _ in range(3):
        if cli.main(["handoff", "--park"]) == 0:
            return
        assert "steward handoff: the inbox: " in capsys.readouterr().err
        drained(capsys)
    raise AssertionError("handoff --park never finished")


def told(lab, monkeypatch, capsys, lane, *where):
    """Run `handoff [<where>] --park` with no park wait, which tells the lane and refuses on it as not done
    yet, then wait for its done report: so no park wait races its start (#651, #658). Returns the refusal."""
    monkeypatch.setattr(handoff, "PARK_WAIT", 0)
    assert cli.main(["handoff", *where, "--park"]) == 1
    said = capsys.readouterr()
    assert f"lanes: told {lane} to park\n" in said.out
    assert "lanes told to park have not reported done in 0 s" in said.err
    lab.wait_kind(lane, "lane.done")
    return said.err


# The fake agent of a lane the park cut-off rows park: it reports it runs, so a row parks it only then and no
# park wait races its start (#654); once root's park message is in its log, never one of its own actor's, and
# the park waits for it (`{go}`), it commits and pushes its work, writes its report and reports done
PARKING = (
    "steward lane heartbeat --phase working\n"
    "until steward lane show \"$STEWARD_LANE\" | grep -q '  root  lane.message  .*parks this lane'; do "
    "sleep 0.05; done\n"
    "until [ -e {go} ]; do sleep 0.05; done\n"
    "steward lane check > /dev/null\n"
    "git commit --quiet --allow-empty -m wip && git push --quiet origin HEAD\n"
    'id=$(steward report write --kind investigation --title wip) && echo left | steward report append "$id"\n'
    "steward lane done --outcome succeeded --body parked\n"
)


def _any(*args, **kwargs):
    return True


def _kind(kind):
    return lambda root, lane, event, *args, **kwargs: event == kind


def _field(key):
    return lambda *args, **kwargs: key in kwargs


# Each write of `handoff --park` for a live lane, in order, by where a row cuts the park off just after it
# (`helpers.cut`, at the call that makes the next write): `(owner, name, when)`. Before the first, nothing
# is written. A redispatch from where its park recorded the tip and no `lane.parked` names the retire that
# records it (`UNRECORDED`), and from where its agent is stopped and no tip recorded, following the lane
PARK_CUTS = {
    "untold": (lanes, "update_record", _field("parking")),  # nothing
    "parking": (laneaction.BACKENDS["plain"], "send", _any),  # its record says `parking`; not told
    "told": (laneaction, "state", _any),  # told (root's `lane.message`): its done waits
    "waited": (expect, "close_lane", _any),  # nothing: its done reported
    "stopped": (laneremove, "remove", _any),  # its expectations closed, its agent stopped, its tree checked
    "removed": (lanes, "update_record", _field("parked")),  # its tree removed
    "tipped": (lanes, "update_record", _field("retired")),  # its record holds the tip checked (`parked`)
    "retired": (lanes, "append", _kind("lane.retired")),  # its record says retired
    "receipted": (lease, "vouching", _any),  # root's `lane.retired`
    "vouched": (lanes, "append", _kind("lane.parked")),  # the vouch record holds it
    "parked": (handoff, "_stop_watchers", _any),  # root's `lane.parked`, every check made again
    "logged": (lease, "release", _any),  # `run.ended` and `handoff`, fsynced and in the index
    "released": (handoff, "_synced", _any),  # the release, which vouches for it
}
UNRECORDED = ("tipped", "retired", "receipted", "vouched")
REDISPATCHED = ("stopped", "removed", *UNRECORDED)


@pytest.mark.parametrize("cut_at", PARK_CUTS)
def test_a_park_cut_off_after_any_of_its_writes_is_finished_once_by_a_run_again(
    lab, syncthing, monkeypatch, capsys, cut_at
):
    go, look = lab.tmp / "go", laneaction.state
    lab.set_behaviour(PARKING.format(go=go))
    lane = lab.started("--kind", "author")
    branch, worktree = f"steward/{lane.lower()}", Path(lanes.record(lab.root, lane)["worktree"])
    lab.wait_kind(lane, "lane.heartbeat")
    monkeypatch.setattr(handoff, "PARK_WAIT", WAIT)
    # The lane finishes only once a park waits for it, after it decided whom to tell: so a run again after the
    # tell finds it live
    monkeypatch.setattr(laneaction, "state", lambda root, lane: go.touch() or look(root, lane))
    # A message root sent the lane before the park, which is no park message
    environ, own = dict(os.environ), lanes.actor(lane)
    lanes.append(lab.root, lane, "lane.message", {"text": "carry on"}, environ, by="root")
    try:
        with monkeypatch.context() as patched:
            cut(patched, *PARK_CUTS[cut_at])
            with pytest.raises(Cut):
                park(capsys)
        if cut_at not in ("untold", "parking", "told"):  # it went on, and reported done
            lab.wait_kind(lane, "lane.done")
        # What a lane writes in its own name steers nothing: a park message and a park of its own actor, and a
        # report another lane opens in its name, the latest
        lanes.append(lab.root, lane, "lane.message", {"text": handoff.PARK}, environ, by=own)
        lanes.append(lab.root, lane, "lane.parked", {"head": "ab" * 20, "report": None}, environ, by=own)
        opened = {"kind": "investigation", "title": "not its own", "lane": lane}
        lanes.append(lab.root, "lane_2", "report.opened", opened, environ, by="lane:lane_2")
        if cut_at in REDISPATCHED:
            assert cli.main(["lane", "redispatch", lane]) == 1
            remedy = (
                f"its park was cut off before it recorded it parked; `steward lane retire {lane}` records"
                if cut_at in UNRECORDED
                else f"follow it with `steward lane show {lane}`"
            )
            assert remedy in capsys.readouterr().err
        park(capsys)
        # Told once, retired and parked once, at its branch's tip, with its own report; vouched for by the
        # release; its tree gone, its expectation closed
        roots = [event for event in lab.events(lane) if event["actor"] == "root"]
        assert [event["data"] for event in roots if event["kind"] == "lane.message"] == [
            {"text": "carry on"},
            {"text": handoff.PARK},
        ]
        assert [event["kind"] for event in roots].count("lane.retired") == 1
        (parked,) = [event["data"] for event in roots if event["kind"] == "lane.parked"]
        (report,) = [event["id"] for event in lab.events(lane) if event["kind"] == "report.opened"]
        assert parked == {"head": git("rev-parse", branch, cwd=lab.origin), "report": report}
        assert f"parked: {lane}:{lanes.record(lab.root, lane)['started']}" in commit(lab.origin)[1]
        assert not os.path.lexists(worktree)
        query = "SELECT state FROM expectations WHERE lane = ?"
        assert read(lab.root, lambda connection: [row[0] for row in connection.execute(query, (lane,))]) == [
            "closed"
        ]
    finally:
        stop(lab)


def test_a_lane_that_settles_after_a_park_cut_off_before_its_tell_is_parked_untold_by_a_run_again(
    lab, syncthing, monkeypatch, capsys
):
    go = lab.tmp / "go"
    lab.set_behaviour(
        f"until [ -e {go} ]; do sleep 0.05; done\n"
        "git commit --quiet --allow-empty -m wip && git push --quiet origin HEAD\n"
        "steward lane done --outcome succeeded --body finished\n"
    )
    lane = lab.started("--kind", "author")
    monkeypatch.setattr(handoff, "PARK_WAIT", WAIT)
    try:
        with monkeypatch.context() as patched:
            cut(patched, *PARK_CUTS["parking"])
            with pytest.raises(Cut):
                cli.main(["handoff", "--park"])
        go.touch()  # it reports done on its own, untold
        lab.wait_kind(lane, "lane.done")
        park(capsys)
        roots = [event for event in lab.events(lane) if event["actor"] == "root"]
        assert "lane.message" not in [event["kind"] for event in roots]
        (parked,) = [event["data"] for event in roots if event["kind"] == "lane.parked"]
        assert parked["head"] == git("rev-parse", f"steward/{lane.lower()}", cwd=lab.origin)
    finally:
        stop(lab)


def test_a_park_of_a_lane_whose_record_names_no_repo_asks_the_origin_project_toml_names(
    lab, syncthing, monkeypatch, capsys
):
    lab.set_behaviour(
        "until steward lane check | grep -q 'parks this lane'; do sleep 0.05; done\n"
        "git commit --quiet --allow-empty -m wip && git push --quiet origin HEAD\n"
        "steward lane done --outcome succeeded --body parked\n"
    )
    lane = lab.started("--kind", "author")
    lab.wait(lambda: (lanes.record(lab.root, lane).get("supervisor") or {}).get("pid"))
    path = lanes.record_path(lab.root, lane)  # as an older steward's names none (#125)
    path.write_text(json.dumps({k: v for k, v in json.loads(path.read_text()).items() if k != "slug"}))
    try:
        told(lab, monkeypatch, capsys, lane)
        park(capsys)
        (parked,) = logged(lab, "lane.parked")
        assert parked["data"]["head"] == git("rev-parse", f"steward/{lane.lower()}", cwd=lab.origin)
    finally:
        stop(lab)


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
    with lease.vouching(lab.root) as found:  # as the redispatch's start records it
        found["lane_3"] = (digests["lane_3"], "lane_4")
    lanes.append(lab.root, "lane_3", "lane.redispatched", {"as": "lane_4"}, environ, by="root")
    started = {"lane": "lane_3", "kind": "author", "repo": "app", "backend": "plain", "agent": "claude"}
    lanes.append(lab.root, "lane_3", "lane.started", started, environ, by="lane:lane_4")
    lanes.append(lab.root, "lane_3", "lane.parked", {"head": "ab" * 20}, environ, by="root")
    assert lanes.read(lab.root, "lane_3").status == "parked"
    assert cli.main(["handoff"]) == 0
    assert f"parked: lane_2:{digests['lane_2']}" in commit(lab.origin)[1]  # a line of its own, lane_2 alone


@pytest.mark.parametrize("state", ["untellable", "unread"])
def test_a_park_refuses_a_lane_it_cannot_tell_or_whose_head_it_cannot_read(
    lab, syncthing, monkeypatch, capsys, state
):
    lab.set_behaviour(
        "until steward lane check | grep -q 'parks this lane'; do sleep 0.05; done\n"
        if state == "untellable"
        else "steward lane done --outcome succeeded --body done\n"
    )
    lane = lab.started("--kind", "author")
    launch = lanes.record(lab.root, lane)
    try:
        if state == "untellable":

            def unsent(backend, lane, body):
                raise refusals.Refused("tmux cannot reach it")

            monkeypatch.setattr(laneaction.BACKENDS["plain"], "send", unsent)
        else:  # told by an earlier run, it reported done, which the coordinator drained, an ack that leaves
            # it to the park; then its tree and git directory went
            lanes.update_record(lab.root, lane, parking=True)
            lab.wait_kind(lane, "lane.exited")
            assert cli.main(["inbox", "drain"]) == 0
            delivery = capsys.readouterr().out.split()[1]
            assert cli.main(["inbox", "drain", "--ack", delivery]) == 0
            shutil.rmtree(launch["worktree"])
            shutil.rmtree(launch["gitdir"])
        said = refused(capsys, "--park")
        assert unchanged(lab) and "lane.parked" not in lab.kinds(lane)
        if state == "untellable":
            assert said.startswith(
                f"steward handoff: lane {lane} cannot be told to park: tmux cannot reach it; retire it with "
                f"`steward lane retire {lane}` instead, then hand off"
            )
            assert "lane.message" not in lab.kinds(lane) and not lanes.record(lab.root, lane).get("parking")
        else:
            assert said.startswith(
                f"steward handoff: lane {lane} is stopped, not parked: steward cannot read lane {lane}'s "
                "HEAD, so it cannot tell whether origin holds it; "
            )
    finally:
        stop(lab)


def test_a_handoff_refuses_a_parked_lanes_worktree_that_is_there_again(lab, syncthing, capsys):
    tree = lab.root / "local" / "worktrees" / "lane_1"
    tree.mkdir(parents=True)
    record = {"backend": "plain", "retired": True, "parked": "ab" * 20, "worktree": str(tree)}
    lanes.write_record(lab.root, "lane_1", record)
    assert refused(capsys).startswith(
        f"steward handoff: lane lane_1 is parked, but its worktree {tree} is there again, which steward does "
        "not check; push what it holds to the lane's branch, then remove it and hand off"
    )
    assert unchanged(lab)
    tree.rmdir()
    assert cli.main(["handoff"]) == 0
