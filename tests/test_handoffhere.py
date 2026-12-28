"""`steward handoff --here`, for a root about to move to another directory of this machine
(docs/move-root.md): it pauses each running Syncthing folder, which `steward init` at the new path resumes,
those alone, and refuses before any change where it cannot pause Syncthing or a line of `.stignore` would keep
files here by the path the root moves from."""

import os

import handofffixtures
import pytest
from handofffixtures import refused, unchanged

from steward import (
    cli,
    handoff,
    locks,
    move,
    refusals,
)
from steward.move import _paused, paused, unpause
from steward.syncblock import BEGIN, END, OTHERS
from steward.syncthing import Unreachable

# The fixtures of handoff's tests
lab = handofffixtures.lab
syncthing = handofffixtures.syncthing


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


def test_a_handoff_here_pauses_once_no_update_of_steward_runs_and_the_next_waits(lab, syncthing, monkeypatch):
    # An update under way would run init, which resumes the sync; the next one goes by both records, so an
    # earlier move's never stands for this one's
    local, pause, found = lab.root / "local", move.pause, []
    (local / "moved-from").write_text(str(lab.tmp / "gone"))

    def pausing(root, environ, *, check=False):
        if not check:
            found.append((locks.held(local / "tool.lock", top=local, cause=""), move.move_record(root)))
        return pause(root, environ, check=check)

    monkeypatch.setattr(move, "pause", pausing)
    assert cli.main(["handoff", "--here"]) == 0
    assert found == [(True, lab.root)]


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

    monkeypatch.setattr(handoff.secretclient, "lock", unlocked)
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
