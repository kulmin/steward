"""What `steward resume` checks of the synced folder (`resumesync`): what the last holder left is here, and
each project under `~/Projects` is registered and excluded by steward's block of `.stignore` before resume
makes what it excludes, with every line of the owner's kept."""

import json
import os
import shutil
import sys
from pathlib import PurePosixPath

import pytest
import resumefixtures
from fakesyncthing import SYNCTHING
from leasefixtures import OTHER, host
from resumefixtures import AGAIN, change, resume, untaken
from systemfixtures import write_script

from steward import project, resumesync
from steward.memory import claude_memory
from steward.syncblock import BEGIN, END, OTHERS, ignores
from steward.syncrules import TREE, blocked

# The fixtures of resume's tests
lab = resumefixtures.lab
syncthing = resumefixtures.syncthing
taker = resumefixtures.taker


@pytest.mark.parametrize(
    "state",
    [
        *("vault", "copy", "needed", "stolen", "unneeded", "release", "steal", "offline", "unlooked"),
        *("paused", "own", "home", "home beside", "case"),
    ],
)
def test_a_resume_refuses_until_syncthing_has_brought_what_the_last_holder_left(
    lab, syncthing, taker, capsys, monkeypatch, state
):
    copy = "sync-conflict-20261106-120000-PEERPEE"
    if state == "vault":
        (taker / "vault").mkdir(exist_ok=True)
        (taker / "vault" / f"agents.{copy}.kdbx").write_bytes(b"kdbx")
    elif state == "copy":
        (taker / "memory" / f"notes.{copy}.md").write_text("theirs\n")
    elif state in ("needed", "stolen"):  # by pages: what this machine needs is on the second
        monkeypatch.setattr(resumesync, "PAGE", 2)
        syncthing.need = ["project/local/x", "project/src/app/y", "project/rules/new.md", "project/m.md"]
        if state == "stolen":  # held by a machine gone for good, whose files never came
            change(lab, OTHER, 2)
            syncthing.connected = False
    elif state == "unneeded":  # what this machine never needs of the root, and another project's
        syncthing.need = ["project/src/app/x", "project/local/y", "project/.DS_Store", "other/rules/z"]
        syncthing.need += [f"project/memory/n.{copy}.md", "project/node_modules/m", "project/state/a.db-wal"]
    elif state in ("release", "steal"):  # released by a push of steward's, whose event has not synced here
        change(lab, host(lab.root), 1, released=True, hlc="1777000000000-0000")
    elif state == "offline":
        syncthing.connected = False
    elif state == "unlooked":
        (taker / "memory" / "deep").mkdir()
        (taker / "memory" / "deep").chmod(0)
    elif state == "own":  # the root a Syncthing folder of its own, which reads no ~/Projects/.stignore
        syncthing.folders[0]["path"] = str(taker)
    elif state == "home":  # a folder around ~/Projects, which reads no ~/Projects/.stignore either
        syncthing.folders[0]["path"] = str(lab.projects.parent)
    elif state == "home beside":  # the same beside a ~/Projects folder, as the remedy once led to (#454)
        syncthing.folders.append({**syncthing.folders[0], "id": "home", "path": str(lab.projects.parent)})
    elif state == "case":  # a Mac's folder of the owner's, one directory with another device's root (#471)
        (lab.projects / "FreightClaims").mkdir()
        syncthing.browsed = json.dumps([{"name": "freightclaims"}, {"name": "project"}]).encode()
    else:
        syncthing.folders[0]["paused"] = True
    try:
        said = resume(
            capsys,
            *(["--steal", "--reason", "the owner: it died"] if state in ("steal", "stolen") else []),
            code=0 if state in ("unneeded", "steal", "stolen", "offline") else 1,
        )
    finally:
        if state == "unlooked":
            (taker / "memory" / "deep").chmod(0o755)
    holder, again = host(lab.root), "; `steward resume` again is safe"
    unbrought = f"Syncthing has not brought {holder}'s release of the lease (epoch 1) here yet, so what it"
    if state in ("unneeded", "steal", "stolen", "offline"):
        lost = "here, which this machine needs; taken over without it, by --steal\n"
        warned = {
            "stolen": f"WARN: sync: Syncthing has not brought {taker}/rules/new.md {lost}WARN: sync: "
            f"Syncthing has not brought {taker}/m.md {lost}",
            "unneeded": None,
            "steal": f"WARN: sync: {unbrought} wrote last may be missing; taken over without it, by "
            "--steal\n",
            "offline": "WARN: sync: peer shares the folder and is offline, so what it wrote since may not be "
            "here\n",
        }[state]
        assert warned is None or warned in said.out
        return
    steal = "only with the owner's explicit OK, `steward resume --steal --reason \"<the owner's words>\"`"
    expected = {
        "vault": "steward resume: a Syncthing conflict copy of the vault is there; merge it at your own "
        f"terminal with `keepassxc-cli merge {taker}/vault/agents.kdbx <the copy>`, adding `-k <key file>` "
        "if the vault still needs its key file (local/keys/agents.keyx) and `--key-file-from <key file>` if "
        "the copy does, and archive the copy"
        f"{again}. The copy: {taker}/vault/agents.{copy}.kdbx\n",
        "copy": "steward resume: a Syncthing conflict copy is there, as two machines wrote one file; merge "
        f"it into that file, then remove the copy{again}. The copy: {taker}/memory/notes.{copy}.md\n",
        "needed": f"steward resume: Syncthing has not brought {taker}/rules/new.md here yet, which this "
        "machine needs; wait until Syncthing has synced the folder, or, if the machine that holds it is gone "
        f"for good, {steal}{again}\n",
        "release": f"steward resume: {unbrought} wrote last may be missing; wait until it has synced, or, if "
        f"{holder} is gone for good, {steal}{again}\n",
        "unlooked": f"steward resume: steward cannot look at {taker}/memory/deep (Permission denied), so it "
        f"cannot tell what is there; make it readable by you{again}\n",
        "paused": f"steward resume: the Syncthing folder that holds {taker} is paused, so it syncs nothing; "
        f"resume it in Syncthing{again}\n",
        "own": f"steward resume: Syncthing folder projects at {taker} lies inside {lab.projects}, so it "
        f"never reads {lab.projects / '.stignore'}; remove it in Syncthing's GUI (steward changes no folder "
        f"of yours, and its files stay on disk), then run `steward init {taker}`, which makes "
        f"{lab.projects} a folder of its own{again}\n",
        "case": f"steward resume: {lab.projects / 'FreightClaims'} differs from "
        f"{lab.projects / 'freightclaims'}, which another device has in the folder, only by case, and a "
        "case-insensitive disk, as a Mac's, holds the two as one entry, where Syncthing brings neither "
        f"beside the other and reports a case conflict; rename or move {lab.projects / 'FreightClaims'} out "
        f"of {lab.projects}{again}\n",
    }.get(state) or (
        f"steward resume: Syncthing folder {'home' if state == 'home beside' else 'projects'} at "
        f"{lab.projects.parent} may sync {lab.projects}, and reads no {lab.projects / '.stignore'}, so it "
        "would send what steward's block excludes; add the line /Projects to "
        f"{lab.projects.parent / '.stignore'} (steward changes no folder of yours), then run `steward init "
        f"{taker}`, which makes {lab.projects} a folder of its own{again}\n"
    )
    assert said.err == expected
    assert untaken(lab) or state == "release"
    if state in ("own", "home", "home beside", "case"):  # before anything is made
        assert not (lab.projects / ".stignore").exists() and not (taker / "local" / "installed").exists()


def test_a_resume_registers_each_project_under_projects_by_a_bounded_scan_and_writes_its_stignore(
    lab, taker, capsys
):
    def made(path, toml=None):
        path.mkdir(parents=True, exist_ok=True)
        if toml is not None:
            (path / "project.toml").write_text(toml)
        return path

    projects = lab.projects
    made(projects / "group" / "nested", '[[repos]]\nname = "web"\nslug = "kulmin/web"\n')
    made(projects / "keep" / "repo" / ".git")  # a checkout that is no project: excluded whole, never entered
    made(projects / "keep" / "repo" / "inner", "")
    made(projects / "odd[1]" / ".git")
    made(projects / "group" / "node_modules" / "x", "")
    made(projects / "group" / "src" / "y", "")  # a root under a src/ of no project is found
    made(projects / ".stversions" / "project", "[[repos]\n")  # Syncthing's old copy of a project.toml
    # A link to a directory outside, a project's: never entered, as nothing outside ~/Projects syncs there
    outside = made(lab.tmp / "outside", '[[repos]]\nname = "out"\nslug = "kulmin/out"\n')
    (projects / "linked").symlink_to(outside)
    resume(capsys)
    lines = [line for line in (projects / ".stignore").read_text().splitlines() if not line.startswith("//")]
    assert lines == [
        *(f"(?d)**/{name}" for name in TREE),
        "**/.git",
        "**/*.db-wal",
        "**/*.db-shm",
        "/group/nested/.git",
        "/group/nested/.git.partial",
        "/group/nested/src/web",
        "/group/nested/src/.web.clone",
        "/group/nested/local",
        "/group/src/y/.git",
        "/group/src/y/.git.partial",
        "/group/src/y/local",
        "/project/.git",
        "/project/.git.partial",
        "/project/src/app",
        "/project/src/.app.clone",
        "/project/local",
        "/steward/.git",
        "/steward/.git.partial",
        "/steward/src/steward",
        "/steward/src/.steward.clone",
        "/steward/local",
        "/keep/repo",
        "/odd\\[1\\]",
    ]
    found = {projects / name for name in ("group/nested", "group/src/y", "project", "steward")}
    assert set(project.registered(os.environ)) == {lab.root, *found}


def test_a_resume_excludes_from_the_sync_what_it_makes_before_it_makes_it(lab, taker, capsys, fake_bin):
    # What .stignore excludes as step 1 asks origin for the tool's tip, and as the arbiter's clone, in step 2,
    # starts: each name a clone takes, and `local/`
    seen, ignores = lab.tmp / "seen", lab.projects / ".stignore"
    names = ("/project/src/app", "/project/src/.app.clone", "/project/local", "/steward/local")
    look = f'grep -cxF {" ".join(f"-e {name}" for name in names)} "{ignores}" 2>/dev/null'
    write_script(
        fake_bin / "git",
        f'case " $* " in *" ls-remote "*kulmin/steward*|*" clone "*kulmin/app*) echo "$({look})" >> "{seen}"'
        f' ;; esac\nexec {shutil.which("git")} "$@"',
    )
    resume(capsys)
    assert seen.read_text().split() == ["4", "4"] and (taker / "src" / "app" / ".git").is_dir()


def test_a_projects_block_at_the_top_of_projects_is_anchored_there(tmp_path):
    # A project.toml in ~/Projects itself, which the scan takes as a project: its lines name `/local`, as
    # Syncthing matches no `/./local`
    block = ignores(blocked(tmp_path, {PurePosixPath(): {"app"}}), [])
    assert "\n/.git\n/.git.partial\n/src/app\n/src/.app.clone\n/local\n" in block and "/./" not in block


def test_a_resume_refuses_a_root_its_scan_of_projects_does_not_reach(lab, taker, capsys, monkeypatch):
    # Under a `node_modules/`, which the bounded scan never enters: no block would exclude what resume makes
    hidden = lab.projects / "node_modules" / "project"
    shutil.copytree(taker, hidden, symlinks=True)
    monkeypatch.chdir(hidden)
    said = resume(capsys, code=1).err
    assert said == (
        f"steward resume: steward's scan of {lab.projects} does not reach {hidden}, as it enters no project, "
        "checkout, .git or node_modules on its way, so no block of .stignore would exclude what "
        f"steward makes there; move the project where the scan reaches it{AGAIN}\n"
    )
    assert not (lab.projects / ".stignore").exists() and not (hidden / "local" / "installed").exists()


def test_a_resume_refuses_a_line_break_in_any_name_of_a_projects_path(lab, taker, capsys):
    group = lab.projects / "group\nbreak"  # in an ancestor of the project: its every line would split
    (group / "app").mkdir(parents=True)
    (group / "app" / "project.toml").write_text("")
    said = resume(capsys, code=1).err
    assert said == (
        f"steward resume: {lab.projects}/group\\nbreak holds a line break in its name, which no .stignore "
        f"line can hold; rename it{AGAIN}\n"
    )
    assert not (lab.projects / ".stignore").exists()


@pytest.mark.parametrize(
    "state",
    [
        "owners",
        "escaped",
        "broken",
        "twice",
        "reversed",
        "included",
        "nested",
        "suffix",
        "checkout",
        "spaced",
        "below",
        "whole",
        "shut",
    ],
)
def test_a_resume_writes_only_its_own_block_of_the_stignore_and_keeps_every_line_of_the_owners(
    lab, taker, capsys, state
):
    path = lab.projects / ".stignore"
    owners = b"// the owner's\r\n#include more.stignore\n!/project/keep\n\xff/odd"  # no line break at its end
    begin, end = (marker + b"\n" for marker in (BEGIN, END))
    if state == "owners":  # no markers: the block comes first, before any `!` line of the owner's
        path.write_bytes(owners)
        resume(capsys)
        first = path.read_bytes()
        assert first.startswith(begin) and first.endswith(end + owners) and b"\n/project/local\n" in first
        # A run again adds the line the block lacks, after the projects' others, and keeps every byte there is
        held, heading = first.replace(b"/project/local\n", b""), OTHERS.encode()
        path.write_bytes(b"/mine\n" + held + b"\n/last\n")
        resume(capsys)
        added = held.replace(heading, b"/project/local\n" + heading)
        assert path.read_bytes() == b"/mine\n" + added + b"\n/last\n"
        return
    if (
        state == "whole"
    ):  # the root was a checkout, which init excluded whole: only a person's init drops that
        path.write_bytes(begin + OTHERS.encode() + b"\n/project\n" + end)
        assert resume(capsys, code=1).err == (
            f"steward resume: {path} line 3 excludes {lab.projects}/project from the sync, so it stays on "
            f"this machine; run `steward init {taker}`{AGAIN}. The line: /project\n"
        )
        return
    if state == "shut":  # a folder steward cannot list, in a checkout made since, stops no project's lines
        if os.geteuid() == 0:
            pytest.skip("root lists every directory")
        path.write_bytes(begin + end)
        (lab.projects / "new" / ".git").mkdir(parents=True)
        (lab.projects / "new" / "data").mkdir(mode=0)
        said = resume(capsys).out
        assert (
            f"left out of steward's block of .stignore: steward cannot look at {lab.projects}/new/data"
            in said
        )
        assert b"\n/project/local\n" in path.read_bytes()
        return
    pair = begin + b"/old\n" + end
    if state == "below":  # the owner's lines below the block are Syncthing's after it: none is checked
        (lab.projects / "odd[1]").mkdir()
        (lab.projects / "odd[1]" / "project.toml").write_text("")
        path.write_bytes(pair + b"#include more.stignore\n!/project/**\n")
        resume(capsys)
        assert b"\n/odd\\[1\\]/local\n" in path.read_bytes()
        return
    if state == "escaped":  # the block would go below the line, which Syncthing needs before every pattern
        written = b"#escape=|\n" + owners
        path.write_bytes(written)
        assert resume(capsys, code=1).err == (
            f"steward resume: {path} line 1, above steward's block, may let {lab.projects}/project/.git back "
            "into the sync, as Syncthing reads each line, steward's block too, with the escape character it "
            "sets, and refuses the whole file where it stands below a pattern; take that line out and escape "
            f"with a backslash{AGAIN}. The line: #escape=|\n"
        )
        assert path.read_bytes() == written
        return
    if state == "included":  # an owner's include above the block, which Syncthing's first match lets decide
        written = b"// mine\n(?i)!/PROJECT/local\n" + pair
        path.write_bytes(written)
        said = resume(capsys, code=1).err
        assert said == (
            f"steward resume: {path} line 2, above steward's block, may let {lab.projects}/project/local "
            "back into the sync, as Syncthing's first matching line decides; move that line below the block"
            f"{AGAIN}. The line: (?i)!/PROJECT/local\n"
        )
        assert path.read_bytes() == written and not (taker / "local" / "installed").exists()
        path.write_bytes(pair + b"(?i)!/PROJECT/local\n")  # below it: the block's exclusion comes first
        resume(capsys)
        return
    if state in ("nested", "suffix", "checkout"):  # what only a whole-tree line or section 3 excludes
        (lab.projects / "keep" / "repo" / ".git").mkdir(parents=True)
        lines = {
            "nested": ["!/project/src/legacy/**"],
            # a name of the class above it, the suffix's own too, proves no class: each other such file is
            # the `!` line's
            "suffix": [
                ".git",
                *TREE,
                "x.db-wal",
                "*x.db-wal",
                ".db-wal",
                "*.db-shm",
                "!/project/other.db-wal",
            ],
            "checkout": ["!/keep/repo/**"],
        }[state]
        written = "".join(f"{line}\n" for line in lines).encode() + pair
        path.write_bytes(written)
        what = {
            "nested": f"each .git under {lab.projects}",
            "suffix": f"each *.db-wal file under {lab.projects}",
            "checkout": f"{lab.projects}/keep/repo",
        }[state]
        assert resume(capsys, code=1).err == (
            f"steward resume: {path} line {len(lines)}, above steward's block, may let {what} back into the "
            f"sync, as Syncthing's first matching line decides; move that line below the block{AGAIN}. The "
            f"line: {lines[-1]}\n"
        )
        assert path.read_bytes() == written and not (taker / "local" / "installed").exists()
        return
    if state == "spaced":  # a checkout whose name ends in a space, which Syncthing drops from every line
        (lab.projects / "repo " / ".git").mkdir(parents=True)
        assert resume(capsys, code=1).err == (
            f"steward resume: no line of {path} can exclude {lab.projects}/repo , as Syncthing reads each "
            f"line without the spaces at its ends; rename it so no space ends its name{AGAIN}\n"
        )
        assert not path.exists()
        return
    written = {
        "broken": begin + owners,
        "twice": pair + owners + b"\n" + pair,
        "reversed": end + owners + b"\n" + begin,
    }[state]
    path.write_bytes(written)
    said = resume(capsys, code=1).err
    counts = {"broken": "1 begin and 0", "twice": "2 begin and 2", "reversed": "1 begin and 1"}[state]
    assert said == (
        f"steward resume: {path} holds {counts} end lines of steward's block, where it keeps one of each, in "
        "that order; repair those lines alone and keep every other: remove a stray one, or put back a "
        f"missing one, `{BEGIN.decode()}` before the block's first line, `{END.decode()}` after its last"
        f"{AGAIN}\n"
    )
    assert path.read_bytes() == written


def test_a_resume_on_macos_asks_syncthing_where_it_keeps_its_config_there_and_folds_names(
    lab, taker, syncthing, capsys, monkeypatch, isolated_env
):
    mac, linux = isolated_env / SYNCTHING["darwin"], isolated_env / SYNCTHING["linux"]
    for folder in (mac, linux):
        folder.mkdir(parents=True, exist_ok=True)
    shutil.move(syncthing.config, mac / "config.xml")
    # Syncthing's matcher folds case on macOS, so these are the clone's and `local/`'s, which never sync
    syncthing.need = ["project/SRC/App/x", "project/Local/y"]
    monkeypatch.setattr(sys, "platform", "darwin")
    out = resume(capsys).out
    assert "sync: no conflict copy, and Syncthing has brought each file this machine needs\n" in out
    link = claude_memory(taker, os.environ)
    assert link.is_relative_to(isolated_env) and link.resolve() == (taker / "memory").resolve()
    monkeypatch.setattr(sys, "platform", "linux")  # where the same names are other files, which it needs
    shutil.move(mac / "config.xml", linux / "config.xml")
    assert f"Syncthing has not brought {taker}/SRC/App/x here yet" in resume(capsys, code=1).err
