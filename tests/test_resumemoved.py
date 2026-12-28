"""A root moved to a case-renamed path by the runbook's steps, resume among them, works there and nothing
leads to the old path; and the owner's two renames, one after the other, leave doctor clean."""

import json
import os
from pathlib import Path

import pytest
import resumefixtures
from fakesyncthing import ME, PEER
from faketools import ORCA_FAKES
from handofffixtures import drained, told
from helpers import CHECKOUT, steward
from lanefixtures import COORDINATOR, git, stop
from resumefixtures import PARKS, coordinating, resume
from systemfixtures import folds, write_script

from steward import agenttmp, cli, doctor, init, lanerecord
from steward.memory import claude_memory

# The fixtures of resume's tests
lab = resumefixtures.lab
syncthing = resumefixtures.syncthing


# The case rename of #472: a root of the test's `~/Projects`, as `init` makes one there
@pytest.mark.parametrize("project", ["home/Projects/freightclaims"], indirect=True)
def test_a_root_moved_to_a_case_renamed_path_by_the_runbooks_steps_works_there_and_nothing_leads_to_the_old(
    lab, syncthing, monkeypatch, capsys, fake_bin
):
    write_script(fake_bin / "orca-ide", ORCA_FAKES["stateful"])
    for name, value in {
        "FAKE_ORCA_STATE": lab.tmp / "orca",
        "FAKE_ORCA_CALLS": lab.calls,
        "FAKE_ORCA_BEHAVIOUR": lab.behaviour,
        "FAKE_ORCA_PATH": CHECKOUT / "bin",
        **COORDINATOR,
    }.items():
        monkeypatch.setenv(name, str(value))
    old, new = lab.root, lab.projects / "FreightClaims"
    # What init made at the old path, in its Orca terminal: the Orca repos, the memory link and steward's
    # block of `.stignore`; a note in the root's memory, and one in the clone's, which Claude keys by its path
    coordinating(monkeypatch, old)
    assert cli.main(["init"]) == 0
    (old / "memory" / "note.md").write_text("the root's\n")
    clone = claude_memory(old / "src" / "app", os.environ)
    clone.mkdir(parents=True)
    (clone / "note.md").write_text("the clone's\n")
    assert "/freightclaims/local\n" in (lab.projects / ".stignore").read_text()
    lab.set_behaviour(PARKS)
    lane = lab.started("--kind", "author", "--issue", "472")
    branch = f"steward/{lane.lower()}"
    lanerecord.update_record(old, lane, keep_scratch=True)  # as a retire told to keep its folder records it
    try:
        # Handed off to stay here: the lane parked, with no device to sync to, and the lease kept
        syncthing.connected = False
        told(lab, monkeypatch, capsys, lane, "--here")
        assert cli.main(["handoff", "--here", "--park"]) == 1  # the inbox holds its done report
        assert capsys.readouterr().err.startswith("steward handoff: the inbox: ")
        drained(capsys)
        assert cli.main(["handoff", "--here", "--park"]) == 0
        out = capsys.readouterr().out
        assert "lease: kept by this host, as the project stays on this machine\n" in out
        (parked,) = [line for line in out.splitlines() if line.startswith(f"lanes: parked {lane} at ")]
        assert f", its folder {agenttmp.own_tmp(old, lane)} kept as asked (" in parked
        assert [row[:2] for row in syncthing.patched] == [("projects", True)]  # before the `mv`
        head = git("rev-parse", branch, cwd=lab.origin)
        os.rename(old, new)
        lab.root, lab.source = new, new / "src" / "app"
        coordinating(monkeypatch, new)
        # The index the folder kept across the pause, which holds the old name until its first scan ends, and
        # a peer's change that this device needs, so resume browses it
        syncthing.unscanned = json.dumps([{"name": old.name}]).encode()
        syncthing.need = ["other/notes.md"]

        def moved():
            checks = doctor.diagnose(None, dict(os.environ), new)["checks"]
            return [(each["status"], each["detail"]) for each in checks if each["name"] == "moved"]

        # At the new path, in its Orca terminal, doctor names what still leads to the old one, each with its
        # step; init then moves or removes each but the Orca repos, which only the owner can remove
        step = f"run `steward init {init.quoted(new)}`"
        gone, root_dir, clone_dir = (
            claude_memory(at, os.environ).parent for at in (old, new, new / "src" / "app")
        )
        own = new / "local" / "git" / "app"
        # Where the disk folds case each of Claude's directories answers to both names, so none moves
        keyed = [] if folds(lab.tmp) else [(gone, root_dir), (clone.parent, clone_dir)]
        in_orca = [
            f"Orca still has {path}, of {old}, where the root was; {init.ORCA_REMOVE}"
            for path in (old, old / "src" / "app")
        ]
        assert moved() == [
            ("FAIL", detail)
            for detail in [
                f"Syncthing folders projects are paused for the move; {step}",
                f"{old} is still registered; {step}",
                *(
                    f"Claude's project directory {at} is still keyed by {old}; {step}, which moves it to {to}"
                    for at, to in keyed
                ),
                f"{own} leads into {old}; {step}, which removes it",
                *in_orca,
            ]
        ]
        assert cli.main(["init"]) == 0
        out = capsys.readouterr().out
        for line in [
            *(f"moved: {at} to {to}" for at, to in keyed),
            f"unregistered: {old}",
            f"removed: {own}, which led into {old}; steward makes it again",
            *(f"todo: {detail}" for detail in in_orca),
        ]:
            assert f"{line}\n" in out
        # Resumed only once the block names the new path, so no scan ever reads the moved root's own files
        folder, resumed, ignores = syncthing.patched[-1]
        assert (folder, resumed) == ("projects", False) and len(syncthing.patched) == 2
        assert "/FreightClaims/local\n" in ignores and "/freightclaims/" not in ignores
        syncthing.connected = True
        resume(capsys)
        assert moved() == [("FAIL", detail) for detail in in_orca]
        # The owner removes them in Orca's window
        state = lab.tmp / "orca" / "state.json"
        data = json.loads(state.read_text())
        data["repos"] = [path for path in data["repos"] if not Path(path).is_relative_to(old)]
        state.write_text(json.dumps(data))
        report = doctor.diagnose(None, dict(os.environ), new)
        assert report["ok"], [each for each in report["checks"] if each["status"] == "FAIL"]
        assert moved() == [("OK", f"{new} moved from {old}; nothing here leads there")]
        # The folder a retire kept is named where it is now, and goes by the step doctor gives (#892)
        (left,) = [each["detail"] for each in report["checks"] if each["name"] == "lane.tmp"]
        own = agenttmp.own_tmp(new, lane)
        assert f"its folder {own} kept as asked" in left and f"retire {lane} --drop-scratch` deletes" in left
        assert cli.main(["lane", "retire", lane, "--drop-scratch"]) == 0 and not own.exists()
        # The parked lane starts again at the new path
        redone = steward("lane", "redispatch", lane, cwd=new)
        assert redone.returncode == 0, redone.stderr
        call = lab.wait(lambda: lab.call(2), what="the redispatched lane's agent")
        assert Path(call["cwd"]).is_relative_to(new / "local" / "worktrees")
        assert git("rev-parse", "HEAD", cwd=call["cwd"]) == head
        assert str(old) not in call["stdin"]
        # The memory at the new keys; Orca has the root once, at its new path; and nothing of this machine's
        # leads to the old path: no file, link or name outside the projects (the registry, Claude's,
        # Syncthing's config), nor steward's block of `.stignore` or its git directories in the root, but its
        # history (the log, the parked lane's records and its brief)
        assert (root_dir / "memory" / "note.md").read_text() == "the root's\n"
        assert (clone_dir / "memory" / "note.md").read_text() == "the clone's\n"
        assert [path for path in json.loads(state.read_text())["repos"] if Path(path) == new] == [str(new)]
        home = Path(os.environ["HOME"])
        # Claude's config keys each folder it ran in by its path, a lane's worktree trusted there too (as Orca
        # trusts each it launches an agent in): history, which leads Claude nowhere
        machine = [
            path
            for path in home.rglob("*")
            if not path.is_relative_to(lab.projects) and path != home / ".claude.json"
        ]
        machine += [lab.projects / ".stignore", *(new / "local" / "git").rglob("*")]

        def held(path):
            if path.is_symlink():  # where the disk folds case, one by the old name leads to the root
                return "" if folds(lab.tmp) and path.exists() else os.readlink(path)
            return path.read_text() if path.is_file() else ""

        assert not [path for path in machine if str(old) in f"{path}\n{held(path)}"]
        assert "/freightclaims/" not in held(lab.projects / ".stignore")
    finally:
        stop(lab)


# The owner's first use: Syncthing running, `~/Projects` not shared yet, so nothing is on record for the first
@pytest.mark.parametrize("project", ["home/Projects/freightclaims"], indirect=True)
def test_the_owners_two_renames_one_after_the_other_leave_doctor_clean(
    lab, syncthing, monkeypatch, capsys, fake_bin
):
    write_script(fake_bin / "orca-ide", ORCA_FAKES["stateful"])
    for name, value in {
        "FAKE_ORCA_STATE": lab.tmp / "orca",
        "FAKE_ORCA_CALLS": lab.calls,
        "FAKE_ORCA_BEHAVIOUR": lab.behaviour,
        "FAKE_ORCA_PATH": CHECKOUT / "bin",
        **COORDINATOR,
    }.items():
        monkeypatch.setenv(name, str(value))
    claims, check = lab.root, lab.projects / "freightcheck"
    assert steward("init", "--new", str(check)).returncode == 0
    for root in (claims, check):
        coordinating(monkeypatch, root)
        assert cli.main(["init"]) == 0
    syncthing.folders.clear()
    state = lab.tmp / "orca" / "state.json"

    def moved(old, new):
        coordinating(monkeypatch, old)
        assert cli.main(["handoff", "--here"]) == 0
        os.rename(old, new)
        coordinating(monkeypatch, new)
        assert cli.main(["init"]) == 0
        lab.root, lab.source = new, new / "src" / "app"
        data = json.loads(state.read_text())  # the owner's step, in Orca's window
        data["repos"] = [path for path in data["repos"] if not Path(path).is_relative_to(old)]
        state.write_text(json.dumps(data))
        for folder in syncthing.folders:  # and the one the first init made, once the other machine is paired
            folder["devices"] = [{"deviceID": ME}, {"deviceID": PEER}]
        return doctor.diagnose(None, dict(os.environ), new)

    for old, new in ((claims, lab.projects / "FreightClaims"), (check, lab.projects / "FreightCheck")):
        report = moved(old, new)
        assert report["ok"], [each for each in report["checks"] if each["status"] == "FAIL"]
        (line,) = [each for each in report["checks"] if each["name"] == "moved"]
        assert (line["status"], line["detail"]) == ("OK", f"{new} moved from {old}; nothing here leads there")
    assert [row[:2] for row in syncthing.patched] == [("steward-projects", True), ("steward-projects", False)]
    ignores = (lab.projects / ".stignore").read_text()
    assert "/FreightClaims/local\n" in ignores and "/FreightCheck/local\n" in ignores
    assert "/freightclaims/" not in ignores and "/freightcheck/" not in ignores
