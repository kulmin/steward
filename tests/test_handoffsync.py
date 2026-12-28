"""What `steward handoff` asks Syncthing (`handoffsync`): that the folder that holds the root would carry
what the next machine needs, and that its index holds what handoff wrote, else refused before any change or
before the release; and how steward asks Syncthing (`syncthing.rest`) and matches its names (`syncrules`),
which handoff is the first to need."""

import os
import sys
import time
from pathlib import PurePosixPath

import handofffixtures
import pytest
from fakesyncthing import KEY, ME
from faketools import DEEP
from handofffixtures import linked, logged, refused, unchanged
from leasefixtures import commit, host

from steward import (
    cli,
    handoffsync,
    lanes,
)
from steward.ignorefile import synced
from steward.syncblock import BEGIN, END, OTHERS
from steward.syncrules import copied, excluded
from steward.syncthing import Unreachable, rest

# The fixtures of handoff's tests
lab = handofffixtures.lab
syncthing = handofffixtures.syncthing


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
    new, rule = lab.root / "plan.md", lab.root / "rules" / "checks-in-services.md"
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
    assert handoffsync._indexed(tree)["/".join(["d"] * 1500)] == (4, 1767222000)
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
