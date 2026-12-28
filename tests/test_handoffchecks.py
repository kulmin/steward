"""What `steward handoff` checks before it changes anything (`handoffchecks`), each refusing at the first
failure, naming it and its remedy, with nothing changed: the lanes, the code and the tool's own checkout, what
steward cannot look at, the inbox, what is left of a lane on this host, and the vault."""

import json
import os
import shutil
import stat
import subprocess
from pathlib import Path

import handofffixtures
import pytest
from faketools import ORCA_FAKES
from handofffixtures import logged, refused, unchanged
from lanefixtures import COORDINATOR, git
from systemfixtures import write_script

from steward import cli, dispatch, inbox, lanerecord, lanes, linkcheck, orcaterminals, owngit, process

# The fixtures of handoff's tests
lab = handofffixtures.lab
syncthing = handofffixtures.syncthing


def test_a_handoff_refuses_on_a_lane_not_retired_naming_it(lab, syncthing, capsys):
    environ = dict(os.environ)
    for lane, last in (("lane_1", "lane.stopped"), ("lane_2", "lane.retired")):
        lanes.append(lab.root, lane, "lane.started", {"lane": lane, "backend": "plain"}, environ, by="root")
        lanes.append(lab.root, lane, last, {}, environ, by="root")
    lanerecord.write_record(lab.root, "lane_3", {"backend": "plain"})  # retired in no log, nor on this host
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


@pytest.mark.parametrize("where", ["elsewhere", "a src/ of no root", "unlisted"])
def test_a_handoff_refuses_a_tool_checkout_no_project_lists(lab, syncthing, capsys, monkeypatch, where):
    # Then only the checkout's own config, which a lane may write, names its origin
    if where == "elsewhere":  # at no project's src/
        monkeypatch.setattr(dispatch, "CHECKOUT", lab.seed)
    elif where == "a src/ of no root":  # where `install` runs no init and takes the update's timer away
        monkeypatch.setattr(dispatch, "CHECKOUT", lab.tmp / "src" / "steward")
        shutil.copytree(lab.tool, dispatch.CHECKOUT, symlinks=True)
        git("remote", "set-url", "origin", "git@github.com:kulmin/steward.git", cwd=dispatch.CHECKOUT)
    else:  # at a project's src/, which lists another repo, a clone of a fork
        git("remote", "set-url", "origin", "https://github.com/someone/steward.git", cwd=lab.tool)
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
        lanerecord.write_record(lab.root, "lane_3", {"backend": "plain"})
        looked = {"local": local, "lanes": lanerecord.state_dir(lab.root)}.get(
            probe, lanerecord.record_path(lab.root, "lane_3")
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


def test_a_handoff_refuses_while_a_retired_lanes_supervisor_or_terminal_still_runs(
    lab, syncthing, fake_bin, monkeypatch, capsys
):
    sleeper = subprocess.Popen(["sleep", "60"])
    try:
        supervisor = {"pid": sleeper.pid, "pid_start": process.start_time(sleeper.pid)}
        lanerecord.write_record(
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
        lanerecord.write_record(lab.root, lane, record)
    said = refused(capsys)
    assert "lane lane_3's Orca terminal still runs; close it, then hand off" in said
    assert said.endswith(". The terminal: term_3\n")
    calls = [json.loads(line)["argv"] for line in (orca_state / "calls.jsonl").read_text().splitlines()]
    assert [argv[:2] for argv in calls] == [["terminal", "list"]]
    # A listing of only some of them is no answer for each
    monkeypatch.setattr(orcaterminals, "LISTED", 1)
    assert "terminal list: Orca lists more than 1 terminals, so not each one" in refused(capsys)
    monkeypatch.setattr(orcaterminals, "LISTED", 10000)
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
    assert f"keepassxc-cli merge {vault / 'agents.kdbx'} <the copy>" in said and copy.name in said
    assert unchanged(lab)
    copy.unlink()
    assert cli.main(["handoff"]) == 0


def test_a_handoff_refuses_a_parked_lanes_worktree_that_is_there_again(lab, syncthing, capsys):
    tree = lab.root / "local" / "worktrees" / "lane_1"
    tree.mkdir(parents=True)
    record = {"backend": "plain", "retired": True, "parked": "ab" * 20, "worktree": str(tree)}
    lanerecord.write_record(lab.root, "lane_1", record)
    assert refused(capsys).startswith(
        f"steward handoff: lane lane_1 is parked, but its worktree {tree} is there again, which steward does "
        "not check; push what it holds to the lane's branch, then remove it and hand off"
    )
    assert unchanged(lab)
    tree.rmdir()
    assert cli.main(["handoff"]) == 0
