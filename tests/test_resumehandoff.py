"""A project handed off on one machine and resumed on the next, whole: a live lane the handoff parked,
redispatched there, and the watchers the handoff stopped, which only resume or `steward root` start again."""

import errno
import os
import shutil
import sys
from pathlib import Path

import pytest
import resumefixtures
from fakesyncthing import SYNCTHING, FakeSyncthing
from faketools import CLAUDE_CONFIG, ORCA_FAKES, accept_bypass, claude_config
from handofffixtures import drained, told
from helpers import CHECKOUT, soon, steward
from lanefixtures import COORDINATOR, git, stop
from leasefixtures import commit
from resumefixtures import PARKS, coordinating, logged, resume, sync
from rootfixtures import Session
from systemfixtures import write_script

from steward import (
    arming,
    cli,
    config,
    dispatch,
    doctor,
    handoffsync,
    lanerecord,
    lease,
    resumelease,
    watch,
)
from steward import relay as relay_module
from steward.memory import claude_memory

# The fixtures of resume's tests
lab = resumefixtures.lab
syncthing = resumefixtures.syncthing


def unvouched(root, previous):
    """`resumelease.record_vouched` out of descriptors, as a resume cut off after its take, before its vouch,
    finds it."""
    raise OSError(errno.EMFILE, os.strerror(errno.EMFILE))


# Machine A's root in its `~/Projects`, as `init` makes one there
@pytest.mark.parametrize("project", ["home/Projects/project"], indirect=True)
@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_a_live_lane_is_parked_by_handoff_resumed_on_the_next_machine_and_redispatched_there(
    lab, syncthing, monkeypatch, capsys, isolated_env, fake_bin, platform
):
    # Lanes on Orca, through the fake, as each machine's coordinator terminal starts them. Machine A's home is
    # the test's; the next machine, B, has its own, `<tmp>/Users/b`, as a Mac's is beside a Linux host's, with
    # its own git, Claude and Syncthing config (#568). They share the root by its synced parts alone (`sync`),
    # at `~/Projects/project` on each
    write_script(fake_bin / "orca-ide", ORCA_FAKES["stateful"])
    for name, value in {
        "FAKE_ORCA_STATE": lab.tmp / "orca",
        "FAKE_ORCA_CALLS": lab.calls,
        "FAKE_ORCA_BEHAVIOUR": lab.behaviour,
        "FAKE_ORCA_PATH": CHECKOUT / "bin",
        **COORDINATOR,
    }.items():
        monkeypatch.setenv(name, str(value))
    b = lab.tmp / "Users" / "b"

    def memory(root):
        checks = doctor.diagnose(None, dict(os.environ), root)["checks"]
        return [(each["status"], each["detail"]) for each in checks if each["name"] == "memory"]

    coordinating(monkeypatch, lab.root)
    assert cli.main(["init"]) == 0
    link = claude_memory(lab.root, os.environ)
    (link / "from-a.md").write_text("a's note\n")  # as Claude on A writes it
    assert memory(lab.root) == [("OK", f"{link} leads to {lab.root / 'memory'}")]
    monkeypatch.setattr(handoffsync, "POLL", 0.05)
    lab.set_behaviour(PARKS)
    lane = lab.started("--kind", "author", "--issue", "396")
    branch = f"steward/{lane.lower()}"
    if platform == "darwin":  # handoff and resume, in this process
        mac = isolated_env / SYNCTHING["darwin"]
        mac.mkdir(parents=True, exist_ok=True)
        shutil.move(syncthing.config, mac / "config.xml")
        monkeypatch.setattr(sys, "platform", "darwin")
        (lab.tmp / "Orca.app").mkdir()
        write_script(lab.tmp / "Orca.app" / "orca", ORCA_FAKES["stateful"])
        monkeypatch.setenv("ORCA_CLI_BIN_DIR", str(lab.tmp / "Orca.app"))
    other = None
    try:
        # The lab's machine parks it as it hands off: told, it pushes and reports done; the inbox then holds
        # its done report, which a run again refuses on, and once that is drained, parks it and goes on
        told(lab, monkeypatch, capsys, lane, "--to", "peer")
        assert cli.main(["handoff", "--to", "peer", "--park"]) == 1
        assert capsys.readouterr().err.startswith("steward handoff: the inbox: ")  # step 3
        drained(capsys)
        assert cli.main(["handoff", "--to", "peer", "--park"]) == 0
        out = capsys.readouterr().out
        head = git("rev-parse", branch, cwd=lab.origin)
        assert f"lanes: parked {lane} at {head}\n" in out
        assert "lanes: every lane is settled and retired, or parked\n" in out
        (parked,) = [event for event in logged(lab.root, "lane.parked")]
        (report,) = [event["id"] for event in logged(lab.root, "report.opened")]
        assert parked["data"] == {"head": head, "report": report}
        assert not os.path.lexists(lanerecord.record(lab.root, lane)["worktree"])
        # Its release vouches for it, by its start's digest, which the next machine starts it from alone
        assert f"parked: {lane}:{lanerecord.record(lab.root, lane)['started']}" in commit(lab.origin)[1]
        # B, with what A synced: the root's synced parts, and the tool's project, whose clone B makes
        (b / ".codex").mkdir(parents=True)
        shutil.copy(isolated_env / ".gitconfig", b)  # its maintenance off, and GitHub's URLs to the lab's
        (b / ".claude.json").write_text(claude_config(CLAUDE_CONFIG))
        accept_bypass(b)
        for name, value in {
            "HOME": b,
            "XDG_CONFIG_HOME": b / ".config",
            "XDG_CACHE_HOME": b / ".cache",
            "XDG_DATA_HOME": b / ".local" / "share",
            "XDG_STATE_HOME": b / ".local" / "state",
        }.items():
            monkeypatch.setenv(name, str(value))
        other = FakeSyncthing(b, b / "Projects")
        lab.taker, tool = b / "Projects" / "project", b / "Projects" / "steward" / "src" / "steward"
        shutil.copytree(lab.tool, tool, symlinks=True)
        shutil.copy(lab.tool.parents[1] / "project.toml", tool.parents[1])
        monkeypatch.setattr(dispatch, "CHECKOUT", tool)
        sync(lab)
        coordinating(monkeypatch, lab.taker)
        # B's init links B's own Claude path, keyed by B's root, so it recalls A's note
        assert cli.main(["init"]) == 0
        linked = claude_memory(lab.taker, os.environ)
        assert linked.is_relative_to(b) and (linked / "from-a.md").read_text() == "a's note\n"
        # A resume cut off between its take and its vouch (probe P1): the redispatch has it run again first,
        # never a lane start, which the redispatch that resume then allows would run a second time
        with monkeypatch.context() as cut:
            cut.setattr(resumelease, "record_vouched", unvouched)
            assert "this host holds the lease now" in resume(capsys, code=1).err
        refused = steward("lane", "redispatch", lane, cwd=lab.taker)
        assert refused.returncode == 1
        assert "; run `steward resume` here until it finishes, which is safe again, then " in refused.stderr
        # B takes over and lists it with the command that starts it again
        out = resume(capsys).out
        assert f"parked: the lease's release vouches for {lane}\n" in out
        listed = f"  {lane}  author  {branch} at {head[:12]}: steward lane redispatch {lane}\n"
        assert f"\nParked, to re-dispatch\n{listed}" in out
        assert memory(lab.taker) == [("OK", f"{linked} leads to {lab.taker / 'memory'}")]
        checks = doctor.diagnose(None, dict(os.environ), lab.taker)["checks"]
        assert not [each for each in checks if str(isolated_env) in each["detail"]]
        # It starts again in B's tree, from its brief after the redispatch preamble, on its branch at that
        # head: none of A's paths reach it
        redone = steward("lane", "redispatch", lane, cwd=lab.taker)
        assert redone.returncode == 0, redone.stderr
        new = redone.stdout.strip()
        call = lab.wait(lambda: lab.call(2), what="the redispatched lane's agent")
        assert Path(call["cwd"]).is_relative_to(lab.taker / "local" / "worktrees")
        assert git("rev-parse", "HEAD", cwd=call["cwd"]) == head
        assert git("branch", "--show-current", cwd=call["cwd"]) == branch
        assert (
            f"# Redispatch of lane {lane}\n" in call["stdin"]
            and f"`steward report show {report}`" in call["stdin"]
        )
        assert call["stdin"].index("# Redispatch") < call["stdin"].index("Do the thing.")
        assert str(isolated_env) not in call["stdin"] and str(lab.taker) in call["stdin"]
        (redispatched,) = logged(lab.taker, "lane.redispatched")
        assert (redispatched["subject"], redispatched["data"]) == (f"lane:{lane}", {"as": new})
        assert "\nParked, to re-dispatch\n  none\n" in steward("now", cwd=lab.taker).stdout
        # Once, whatever runs it again
        again = steward("lane", "redispatch", lane, cwd=lab.taker)
        assert again.returncode == 1
        assert f"lane {lane} is redispatched already, as lane {new}" in again.stderr
        retired = steward("lane", "retire", new, cwd=lab.taker)
        assert retired.returncode == 0, retired.stderr
        # B's note reaches A through A's own link
        (linked / "from-b.md").write_text("b's note\n")
        shutil.copy(lab.taker / "memory" / "from-b.md", lab.root / "memory")
        assert (link / "from-b.md").read_text() == "b's note\n"
        # Nothing B keeps of its own names A's home: its home's files, its `.stignore`, and its root's
        # `local/` but the cache, which holds the log, whose events A wrote are history
        kept = [path for path in b.rglob("*") if not path.is_relative_to(b / "Projects")]
        kept += [b / "Projects" / ".stignore", *(lab.taker / "local").rglob("*")]
        kept = [path for path in kept if not path.is_relative_to(lab.taker / "local" / "cache")]

        def held(path):
            return (
                os.fsencode(os.readlink(path))
                if path.is_symlink()
                else path.read_bytes()
                if path.is_file()
                else b""
            )

        assert not [path for path in kept if os.fsencode(isolated_env) in os.fsencode(f"{path}") + held(path)]
    finally:
        stop(lab)
        if other:
            other.server.shutdown()
            other.server.server_close()


@pytest.mark.parametrize("project", ["home/Projects/project"], indirect=True)
@pytest.mark.parametrize("leased", [True, False], ids=["--here", "no lease"])
def test_a_root_handed_off_gets_no_watcher_back_until_resume_or_steward_root_takes_the_project_up(
    lab, syncthing, monkeypatch, capsys, leased
):
    # #593: handoff stopped them on purpose whatever it did with the lease: kept for a move on this machine,
    # or none to release. Neither the old root nor a new session adopting says that the move is abandoned.
    names, agents = watch.instances(lab.root), lab.tmp / "agents"
    monkeypatch.chdir(lab.root)
    monkeypatch.setattr(handoffsync, "POLL", 0.05)
    if not leased:
        toml = lab.root / "project.toml"
        toml.write_text(
            toml.read_text().replace('slug = "kulmin/app"\n', 'slug = "kulmin/app"\nrole = "reference"\n')
        )
        assert lease.arbiter(config.load(lab.root)) is None

    def running():
        return [name for name in names if watch.running(lab.root, name)]

    def none_started(session, word):
        code, said = session.steward("adopt")
        assert code == 0 and said.startswith(f"{word}: ") and running() == [], said
        assert (
            "\nwatchers: none started: `steward handoff` stopped them" in said and "`steward resume`" in said
        )

    old = Session(agents, "claude", lab.root)
    try:
        assert old.steward("adopt")[0] == 0 and running() == names
        assert cli.main(["handoff", "--here"] if leased else ["handoff", "--to", "peer"]) == 0
        none_started(old, "ready")
        with monkeypatch.context() as patched:
            patched.setattr(os, "fork", lambda: pytest.fail("the relay armed what the handoff stopped"))
            relay_module._rearm(lab.root, dict(os.environ))
        detail = next(
            check["detail"]
            for check in doctor.diagnose(str(lab.root), dict(os.environ), lab.root)["checks"]
            if check["name"] == "watchers"
        )
        assert "; `steward handoff` stopped them" in detail
    finally:
        old.end()
    new = Session(agents, "claude", lab.root)
    try:
        none_started(new, "adopted")
        if leased:  # its move abandoned as docs/move-root.md says, which ends Syncthing's pause
            assert cli.main(["init"]) == 0
            resume(capsys)
            assert new.steward("adopt")[0] == 0 and running() == names
    finally:
        new.end()
    if not leased:
        soon(lambda: arming.armed(lab.root) is None, "the end of the session")
        root = Session(agents, "claude", lab.root, launcher=[CHECKOUT / "bin" / "steward", "root"])
        try:
            soon(lambda: running() == names, "the watchers `steward root` arms")
            assert f"watchers: {', '.join(names)} run" in root.steward("adopt")[1]
        finally:
            root.end()
