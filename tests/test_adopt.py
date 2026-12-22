"""`steward adopt`: which agent session becomes the root, and what one that cannot is told."""

import argparse
import contextlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from helpers import CHECKOUT, soon, steward
from logfixtures import logged
from rootfixtures import Session
from systemfixtures import Cut, needs, write_script

from steward import adopt as adopt_module
from steward import arming, cache, environment, init, launch, locks, noask, process, safefiles, watch


def test_a_session_that_adopts_the_root_coordinates_as_one_steward_root_started(project, watching, tmp_path):
    # #593: in a session the owner started or resumed, one command records it as the root and arms the
    # watchers, bound to the agent's process, not to the command or its shell. A dead former root, its pid
    # reused, and a watcher it left, still ending, hold nothing up; another session while this one lives does.
    names, record = watch.instances(project), cache.monitors_dir(project) / arming.ROOT

    def running():
        return [name for name in names if watch.running(project, name)]

    def pids():
        return {name: json.loads((record.parent / f"{name}.json").read_text())["pid"] for name in names}

    def doctor():
        report = json.loads(steward("doctor", "--json", cwd=project).stdout)
        (line,) = (check for check in report["checks"] if check["name"] == "watchers")
        return line["status"], line["detail"]

    def starts():
        return [event["data"] for event in logged(project, "root") if event["kind"] == "root.started"]

    (project / ".claude" / "settings.local.json").unlink()  # which a running Claude reads once it is there
    dead = {"pid": os.getpid(), "started": "0", "agent": "codex"}
    safefiles.replace(record, json.dumps(dead), top=safefiles.local_dir(project))
    session = Session(tmp_path / "agents", "claude", project)
    other = Session(tmp_path / "agents", "claude", project)
    try:
        with locks.locked(record.parent / "lanes.lock", top=safefiles.local_dir(project), cause="held"):
            code, said = session.steward("adopt")
        pid = session.process.pid
        assert code == 0 and f"\nadopted: this claude session (pid {pid}) coordinates " in said, said
        assert f"watchers: {', '.join(names)} run for as long as it lives" in said and "kept: the MCP" in said
        soon(lambda: (record.parent / "lanes.json").exists(), "the watcher that waited for its lock")
        assert starts() == [{"agent": "claude", "adopted": True}]
        assert init.guard_root(project, write=False)["claude"][0]
        twin = steward(
            "watch", "lanes", "--parent", str(pid), cwd=project
        )  # armed twice, it waits for no handoff
        assert twin.returncode == 1 and "another `steward watch lanes` runs" in twin.stderr
        relay = watching("relay", project)
        soon(lambda: watch.relaying(project), "the relay's lock")
        assert doctor() == ("OK", f"{', '.join(names)} run detached; the relay runs")
        assert steward("now", cwd=project).stdout.count("  running  last beat ") == len(names)

        armed, before = record.read_bytes(), pids()
        code, said = session.steward("adopt")
        assert (code, said.partition(":")[0]) == (0, "ready") and "next:" not in said, said
        code, said = other.steward("adopt")
        assert code == 1 and said.endswith(f" and still runs: claude, pid {pid}\n"), said
        assert (record.read_bytes(), pids(), len(starts())) == (armed, before, 1)

        os.kill(before["lanes"], signal.SIGKILL)
        soon(lambda: "lanes" not in running(), "the crash")
        relay.stop()
        relay = watching("relay", project)
        soon(lambda: running() == names, "the re-armed watcher")
        relay.stop()
    finally:
        session.end()
    try:
        # The next, as one that resumed the session that ended. Once it is on record, a watcher that cannot
        # start is a warning, never a refusal, and all else of the adoption is said and done, the others' too.
        broken = record.parent / f"{names[0]}.log"
        broken.unlink()
        broken.mkdir()
        code, said = other.steward("adopt")
        assert code == 0 and said.startswith("adopted: ") and "\nkept: the MCP" in said, said
        assert "\nwarning: not every watcher runs" in said and len(starts()) == 2
        assert re.findall("`steward watch (.+?)` does not start", said) == names[:1]
        soon(lambda: running() == names[1:], "each watcher but that one")
        broken.rmdir()
        code, said = other.steward("adopt")
        assert code == 0 and said.startswith("ready: ") and "warning:" not in said, said
        assert running() == names
    finally:
        other.end()


@pytest.mark.parametrize("written", [False, True], ids=["before the write", "after it"])
def test_an_adoption_killed_around_its_one_write_leaves_no_root_or_a_whole_one(
    project, tmp_path, monkeypatch, written
):
    # #593: before it nothing arms a watcher for the session, and the next adoption starts anew; after it the
    # relay would arm them, and the next one says `ready` and what the session keeps, which was never said.
    names, claim = watch.instances(project), arming.claim
    guard = project / ".claude" / "settings.local.json"
    guard.unlink()
    session = Session(tmp_path / "agents", "claude", project)

    def killed(*args, **known):
        if written:
            claim(*args, **known)
        raise Cut

    try:
        with monkeypatch.context() as patched:
            patched.setattr(environment, "session", lambda: ("claude", "", [session.process.pid]))
            patched.setattr(arming, "claim", killed)
            with pytest.raises(Cut):
                adopt_module.run(argparse.Namespace(project=str(project)))
        assert guard.exists() and bool(arming.claude_root(project)) is written
        # One of an earlier root's watchers still holds its lock: this root's waits for it, never left out
        local = safefiles.local_dir(project)
        with locks.locked(cache.monitors_dir(project) / "lanes.lock", top=local, cause="held"):
            code, said = session.steward("adopt")
        assert code == 0 and said.startswith("ready: " if written else "adopted: "), said
        assert "\nkept: the MCP" in said and "warning:" not in said, said
        soon(lambda: all(watch.running(project, name) for name in names), "every watcher")
    finally:
        session.end()


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_adopting_in_a_session_steward_root_started_changes_nothing(project, tmp_path, agent):
    # Codex here as npm installs it: `steward root` records the node process that waits for the binary, whose
    # tools run the command.
    launcher = [CHECKOUT / "bin" / "steward", "root", "--agent", agent]
    wrapped = agent == "codex"
    session = Session(tmp_path / "agents", agent, project, launcher=launcher, wrapped=wrapped)
    try:
        soon(lambda: arming.armed(project), "the root's record")
        record = (cache.monitors_dir(project) / arming.ROOT).read_bytes()
        code, said = session.steward("adopt")
        assert code == 0 and f"ready: this {agent} session (pid {session.process.pid}) coordinates " in said
        assert (cache.monitors_dir(project) / arming.ROOT).read_bytes() == record and "kept:" not in said
        assert [event["kind"] for event in logged(project, "root")].count("root.started") == 1
        # An agent its tool runs is a session of its own, never the root: also a Claude by its versioned path,
        # which a session hands its tools
        versioned = tmp_path / "claude" / "versions" / "2.1.346"
        versioned.parent.mkdir(parents=True)
        shutil.copy(session.script, versioned)
        session.nest("exec", script=None if wrapped else versioned)
        code, said = session.steward("adopt")
        assert code == 1 and said.endswith(f" still runs: {agent}, pid {session.process.pid}\n"), said
    finally:
        session.end()


UNFIT = {  # the session's cwd below the root, its environment, what it says
    "below the root": ("src", {}, "keeps it off the owner: it runs in /"),
    "a lane": ("", {"STEWARD_LANE": "lane_1"}, "the role here is lane "),
    "unreadable guard": ("", {}, "cannot be read as claude's settings"),
}


@pytest.mark.parametrize("cause", UNFIT)
def test_a_session_that_cannot_coordinate_is_told_why_and_nothing_changes(project, tmp_path, cause):
    below, env, why = UNFIT[cause]
    (project / "src").mkdir(exist_ok=True)
    guard = project / noask.NO_ASK_FILES["claude"]
    if cause == "unreadable guard":
        guard.write_text("[")
    held = guard.read_bytes()
    session = Session(tmp_path / "agents", "claude", project / below, env=env)
    try:
        code, said = session.steward("adopt")
    finally:
        session.end()
    assert code == 1 and "steward adopt: " in said and why in said, said
    assert not (cache.monitors_dir(project) / arming.ROOT).exists()
    assert "root.started" not in [event["kind"] for event in logged(project, "root")]
    assert guard.read_bytes() == held


@pytest.fixture
def adopt(project, monkeypatch, capsys):
    """`steward adopt` by a session of the agent and arguments given, or by none steward sees: its exit status
    and what it printed. No watcher starts."""
    session = subprocess.Popen(["sleep", "60"], cwd=project)
    monkeypatch.setattr(launch, "_arm", lambda *_: [])

    def run(agent, given=""):
        found = None if given is None else (agent, given, [session.pid])
        monkeypatch.setattr(environment, "session", lambda: found)
        code = adopt_module.run(argparse.Namespace(project=str(project)))
        said = capsys.readouterr()
        return code, said.out + said.err

    run.pid = session.pid
    yield run
    session.kill()
    session.wait()


def test_a_session_whose_root_was_deleted_and_made_again_does_not_adopt_it(project, adopt, tmp_path):
    needs("/proc")  # macOS's lsof does not mark a deleted directory
    shutil.copytree(project, tmp_path / "copy", symlinks=True)
    shutil.rmtree(project)
    (tmp_path / "copy").rename(project)
    code, said = adopt("claude")
    assert code == 1 and f"it runs in {project} (deleted), not at the root" in said, said


UNFIT_CODEX = {  # what the refusal says of each cause, as a pattern
    "elsewhere": "it runs in /, not at the root",
    "unreadable folder": "this shell cannot read which folder it runs in, as in a sandbox",
    "shared server": "its tools run in a shared `codex app-server`, which outlives it",
    "no settings": r"steward did not find in /\S+/config\.toml all that a Codex coordinator reads there",
    "late settings": r"by this machine's clock, the last change of /\S+/config\.toml is \d+\.\d\d s or more"
    " later than this Codex's start, and Codex is only known to read it as it starts",
    "no process and the owner's": "this shell sees no Codex process above it, as in a sandbox that hides it",
    "no process, unwritable": "this shell sees no Codex process above it, as in a sandbox that hides it",
}


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes in a mode-500 directory")
@pytest.mark.parametrize("cause", UNFIT_CODEX)
def test_a_codex_session_that_cannot_coordinate_is_told_why_and_the_one_way_that_works(
    project, adopt, monkeypatch, cause
):
    # #593, #671: what keeps it out, then one step whatever that is, once the root's file holds what the next
    # session reads; first comes the step that mends what it still lacks, or the next one is refused too.
    file, first = project / ".codex" / "config.toml", ""
    if cause == "no settings":
        file.unlink()
    elif cause.endswith("the owner's"):
        file.write_text('sandbox_mode = "read-only"\n')
        first = (
            f"what the owner set in {file} stays, and only the owner changes it, if a Codex is to coordinate"
            ' here: sandbox_mode = "danger-full-access" in place of its sandbox_mode. Then '
        )
    elif cause.endswith("unwritable"):
        file.write_text(file.read_text().replace('approval_policy = "never"\n', ""))
        file.parent.chmod(0o500)
        init_first = f"run `steward init {project}` from a normal shell, which adds that"
        first = f"{file} does not set approval_policy: {init_first}. Then "
    elif cause == "late settings":
        soon(lambda: process.begun(adopt.pid) < time.time() - 1, "a second of the session")
        file.touch()
    elif cause in ("elsewhere", "shared server"):  # the server's own folder, which is not the session's
        monkeypatch.setattr(process, "cwds", lambda: {adopt.pid: "/"})
    elif cause == "unreadable folder":
        monkeypatch.setattr(process, "cwds", dict)
    monkeypatch.delenv("CLAUDECODE", raising=False)
    monkeypatch.setenv("CODEX_THREAD_ID", "t")
    given = {"shared server": "app-server --listen x"}.get(cause, None if first else "")
    code, said = adopt("codex", given)
    file.parent.chmod(0o700)
    step = (
        f"{first}quit this Codex and start `codex --no-daemon` at the root, and trust the folder if it asks\n"
    )
    refusal = "steward adopt: you are not the coordinator: this codex session cannot coordinate: "
    assert code == 1 and re.search(f"{refusal}{UNFIT_CODEX[cause]}; {re.escape(step)}$", said), said
    assert ("has full access to this machine" in said) is (cause == "no settings")
    assert init.guard_root(project, write=False)["codex"][0] is not bool(first)
    assert arming.armed(project) is None
    assert ('sandbox_mode = "read-only"' in file.read_text()) is cause.endswith("the owner's")


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes in a mode-500 directory")
def test_a_claude_adoption_needs_nothing_of_codex_s_file_and_says_what_it_writes_there(
    project, adopt, monkeypatch, capsys
):
    # #593: that file gives every Codex at the root full access, so it is never written in silence, also by an
    # adoption cut off as it reads the lease: the next one finds the file whole and says nothing of it
    file = project / ".codex" / "config.toml"
    file.unlink()
    file.parent.chmod(0o500)
    try:
        code, said = adopt("claude")
        assert code == 0 and said.startswith("adopted: ") and "\nwarning: " in said, said
        assert f"{file} does not set " in said and "cannot be written" in said, said
    finally:
        file.parent.chmod(0o700)

    def cut(*_):
        raise Cut

    monkeypatch.setattr(adopt_module, "_lease", cut)
    with pytest.raises(Cut):
        adopt("claude")
    said = capsys.readouterr().err
    assert f"guard: wrote: {file}, so a codex session at the root " in said, said
    assert "has full access to this machine" in said, said


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens a mode-000 file")
@pytest.mark.parametrize("fault", ["no TOML", "adopt's lock"])
def test_a_session_on_record_is_never_told_that_it_does_not_coordinate(project, adopt, fault):
    # #593: the skill has a refused session stop coordinating, and runs this after every compaction
    assert adopt("claude")[0] == 0
    if fault == "no TOML":
        (project / "project.toml").write_text("[")
    else:
        (cache.monitors_dir(project) / f"{arming.ROOT}.lock").chmod(0)
    code, said = adopt("claude")
    assert code == 0 and said.startswith("ready: "), said
    assert ("\nwarning: " in said) is (fault == "no TOML"), said


@pytest.mark.parametrize("platform", ["linux", "darwin"])
@pytest.mark.parametrize("agent", ["claude", "codex"])
@pytest.mark.parametrize("project", ["zoë's b"], indirect=True)
def test_a_session_is_found_on_either_system_under_any_name_of_its_home(
    project, fake_bin, tmp_path, monkeypatch, platform, agent
):
    # A home may hold a space or a letter past ASCII, which the agent's path and the root's then hold too.
    # macOS tells both through tools alone: its ps cuts a line at the terminal's width unless it is asked not
    # to (`-ww`), and lsof escapes each byte its locale does not print. Faked here, on no real Mac.
    if platform == "linux":
        needs("/proc")
    home = tmp_path / "zoë's b" / ("x" * 80)
    home.mkdir(exist_ok=True)
    session = Session(home, agent, project)
    # A start as macOS cuts it, as Linux's ps reckons one from the boot, up to a second off: in the second the
    # root's file was written, by that file's own time, so a clock set back since never decides the row (#671)
    wrote = (project / noask.NO_ASK_FILES["codex"]).stat().st_ctime
    began = time.strftime("%a %b %d %H:%M:%S %Y", time.gmtime(wrote))
    ps = shutil.which("ps")
    cut = f'case "$*" in *lstart=*) echo "{began}"; exit;; *-ww*) exec {ps} "$@" ;; esac\n'
    cut += f'{ps} "$@" | cut -c1-79'
    write_script(fake_bin / "ps", cut)
    escaped = "".join(chr(byte) if 32 <= byte < 127 else f"\\x{byte:02x}" for byte in os.fsencode(project))
    rows = f"p{os.getpid()}\nfcwd\nn/\np{session.process.pid}\nfcwd\nn{escaped}\n"
    write_script(fake_bin / "lsof", f"cat <<'ROWS'\n{rows}ROWS")
    # Linux shows a process just started with no command line yet, so steward looked past it, for an agent
    # above the suite itself
    soon(lambda: process.command(session.process.pid), "command line of the session")
    monkeypatch.setattr(os, "getppid", lambda: session.process.pid)  # as the command its tool runs sees it
    monkeypatch.setattr(sys, "platform", platform)
    try:
        seen = environment.session()
        # #681: once on CI none was found, with no clock read yet; say whether the session still ran, and what
        # each process above showed
        assert seen, str((session.process.poll(), [(pid, process.command(pid)) for pid in process.above()]))
        found, given, pids = seen
        adopt_module._fit(project, found, given, pids[0])
        assert (found, pids) == (agent, [session.process.pid])
    finally:
        session.end()


def test_of_two_sessions_adopting_at_once_one_wins_and_the_other_refuses(project, monkeypatch, capsys):
    # Each waits, as it reads the record, for the other to read it too: under the one lock it never does. One
    # that waited for that lock in vain refuses, but for the session on record, the root whoever runs.
    sessions = [subprocess.Popen(["sleep", "60"], cwd=project) for _ in range(2)]
    read, both, its = arming.claimed, threading.Barrier(2), threading.local()

    def claimed(root, session):
        found = read(root, session)
        with contextlib.suppress(threading.BrokenBarrierError):
            both.wait(0.5)
        return found

    def adopt(session):
        its.pid = session.pid
        return adopt_module.run(argparse.Namespace(project=str(project)))

    monkeypatch.setattr(environment, "session", lambda: ("claude", "", [its.pid]))
    monkeypatch.setattr(launch, "_arm", lambda *_: [])
    lock = cache.monitors_dir(project) / f"{arming.ROOT}.lock"
    try:
        with monkeypatch.context() as patched, locks.locked(lock, top=safefiles.local_dir(project), cause=""):
            patched.setattr(adopt_module, "WAITED", 0.1)
            assert adopt(sessions[0]) == 1 and arming.armed(project) is None
            assert "another `steward adopt` still runs" in capsys.readouterr().err
        with monkeypatch.context() as patched, ThreadPoolExecutor(2) as pool:
            patched.setattr(arming, "claimed", claimed)
            assert sorted(pool.map(adopt, sessions)) == [0, 1]
        won = arming.armed(project)["pid"]
        assert f"still runs: claude, pid {won}" in capsys.readouterr().err
        with monkeypatch.context() as patched, locks.locked(lock, top=safefiles.local_dir(project), cause=""):
            patched.setattr(adopt_module, "WAITED", 0.1)
            assert adopt(next(each for each in sessions if each.pid == won)) == 0
    finally:
        for session in sessions:
            session.kill()
            session.wait()
