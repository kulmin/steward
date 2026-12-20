import json
import os

import doctorfixtures
import pytest
from doctorfixtures import blocked
from fakesyncthing import ME
from rootfixtures import initialised
from systemfixtures import needs

from steward import doctor, syncblock, syncthing
from steward.memory import link_memory

# Doctor's own project root, in place of conftest's
project = doctorfixtures.project


# Each line that makes Syncthing refuse the whole .stignore, and what Syncthing 2.2.0 said of it (#678)
UNLOADED = {
    "a pattern that is not UTF-8": (
        b"\xff",
        'invalid pattern "\\xff" in ignore file: parse error: could not read rune',
    ),
    "an #include of a missing file": (
        b"#include missing.txt",
        "parse error: failed to load include file missing.txt: file not found",
    ),
    "an open bracket": (
        b"!/my project/loc[al",
        'invalid pattern "!/my project/loc[al" in ignore file: parse error: unexpected end of input',
    ),
    "an #escape= line below the block": (b"#escape=|", "#escape= line found after patterns in ignore file"),
}


@pytest.mark.parametrize(
    "case",
    [
        "synced",
        "no block",
        "a stale block",
        "a line of a clone that is gone",
        "a checkout's line of one that is gone",
        "a line that keeps the vault from coming here",
        "a checkout's line in a project",
        "a line in the block that lets files out",
        "a line in the block that keeps the log here",
        "an owner's line excludes it",
        "an owner's line without the block",
        "no folder",
        "the home folder",
        "the home folder, with an #escape= line below",
        "the home folder, with an #escape= line above",
        "the home folder, with an #escape= line alone",
        "the home folder, with an #include and an #escape= line above",
        "the home folder, with a ! line above",
        "the home folder, with a ! line alone",
        "the home folder beside ~/Projects",
        "a folder inside ~/Projects",
        "no other device",
        "not answering",
        "a pattern that is not UTF-8",
        "an #include of a missing file",
        "an open bracket",
        "an #escape= line below the block",
        "an #escape= line above the block",
        "paused, with a file Syncthing cannot load",
        "outside ~/Projects",
        "a Mac's name in another case",
        "a project's name in another case",
        "another device's name in another case",
        "another device's name in another case, deleted here",
        "two of the owner's folders by case",
        "two of the owner's folders by case, ignored",
        "another device's folder by case, ignored here",
    ],
)
def test_doctor_fails_naming_why_while_the_root_syncs_to_no_other_machine(
    project, shared, isolated_env, tmp_path, made, monkeypatch, case
):
    # DESIGN §6.3: ~/Projects is the Syncthing folder, shared with another device, its .stignore holding
    # steward's block as steward writes it now; else memory, the log and the vault stay on this machine (#454)
    root, projects = project, isolated_env / "Projects"
    if case.startswith(("two of the owner's", "a project's name")):
        needs("names apart by case", tmp_path)
    # A busy host's Syncthing, whose browse of the folder's whole index takes longer than another call may
    monkeypatch.setattr(syncthing, "TIMEOUT", 1.0)
    shared.slow = 1.5
    run = f"run `steward init '{project}'`"
    lacks = f"{projects / '.stignore'} lacks steward's block as steward writes it now; {run}"
    last = 0  # the number of the owner's line that excludes the root's memory, once written
    if case == "no block":
        (projects / ".stignore").unlink()
    elif case == "a stale block":  # a repo added since, whose clone the block does not exclude yet
        (project / "project.toml").write_text('[[repos]]\nname = "app"\nslug = "o/app"\n')
    elif "a line" in case or "a checkout's line" in case:  # one more than init writes, in its block
        line = {
            "a line of a clone that is gone": "/my project/src/web",
            "a checkout's line of one that is gone": "/shop",  # a project made anew there would not come
            "a line that keeps the vault from coming here": "/my project/vault",
            "a checkout's line in a project": "/my project/src/ref",
            "a line in the block that lets files out": "!/my project/src/ref/dist",
            "a line in the block that keeps the log here": "/my project/state/log",
        }[case]
        (root / "src" / "ref").mkdir(parents=True)
        heading, text = syncblock.OTHERS + "\n", (projects / ".stignore").read_text()
        after = f"{heading}{line}\n" if "checkout" in case else f"{line}\n{heading}"
        (projects / ".stignore").write_text(text.replace(heading, after))
        last = (projects / ".stignore").read_text().splitlines().index(line) + 1
    elif case == "an owner's line excludes it":  # below steward's block, which keeps it as it is
        with (projects / ".stignore").open("a") as file:
            file.write("// the owner's own\n/my project/memory\n")
        last = len((projects / ".stignore").read_text().splitlines())
    elif case == "an owner's line without the block":  # its number is the file's, not the one init writes
        (projects / ".stignore").write_text("// the owner's own\n/my project/memory\n")
        last = 2
    elif case == "no folder":
        shared.folders.clear()
    elif case.startswith("the home folder") and "beside" not in case:  # one around ~/Projects holds the root
        shared.folders[0]["path"] = str(isolated_env)  # which reads no ~/Projects/.stignore
        if ", with " in case:  # its line excluding ~/Projects, which then proves nothing, or none at all
            directed = {
                "an #escape= line below": "/Projects\n#escape=|\n",
                "an #escape= line above": "#escape=|\n/Projects\n",
                "an #escape= line alone": "#escape=|\n",
                "an #include and an #escape= line above": "#include more\n#escape=|\n/Projects\n",
                "a ! line above": "!/Projects/steward\n/Projects\n",
                "a ! line alone": "!/Projects/steward\n",
            }
            (isolated_env / ".stignore").write_text(directed[case.split(", with ")[1]])
    elif case == "the home folder beside ~/Projects":  # it syncs ~/Projects too, past steward's block (#454)
        shared.folders.append({**shared.folders[0], "id": "home", "path": str(isolated_env)})
    elif case == "a folder inside ~/Projects":  # the deepest holds the root, beside ~/Projects
        shared.folders.append({**shared.folders[0], "id": "inside", "path": str(root)})
    elif case == "no other device":
        shared.folders[0]["devices"] = [{"deviceID": ME}]
    elif case == "not answering":
        shared.config.unlink()
    elif case in UNLOADED or case.startswith("paused"):  # below the block, Syncthing's words recorded (2.2.0)
        line, shared.unloaded = UNLOADED.get(case, UNLOADED["an open bracket"])
        with (projects / ".stignore").open("ab") as file:
            file.write(line + b"\n")
        last = len((projects / ".stignore").read_bytes().splitlines())
        shared.folders[0]["paused"] = case.startswith("paused")
        if case == "an #escape= line below the block":  # a project made since: the block to write is longer
            (projects / "second").mkdir()
            (projects / "second" / "project.toml").write_text("")
    elif case == "an #escape= line above the block":
        (projects / ".stignore").write_bytes(b"#escape=|\n" + (projects / ".stignore").read_bytes())
    elif case == "outside ~/Projects":
        root = initialised(tmp_path / "project", made)
        link_memory(root, os.environ)
    elif case.startswith("two of the owner's folders by case"):  # neither a project (#530)
        (projects / "Notes").mkdir()
        (projects / "notes").mkdir()
        if case.endswith("ignored"):  # by a line steward cannot prove, so Syncthing's own matcher decides
            with (projects / ".stignore").open("a") as file:
                file.write("/[Nn]otes\n")
            shared.files |= {"Notes": "ignored", "notes": "ignored"}
    elif case == "another device's folder by case, ignored here":  # its Notes, counted but not needed here
        (projects / "notes").mkdir()
        with (projects / ".stignore").open("a") as file:
            file.write("/Notes\n")
        shared.browsed = json.dumps([{"name": name} for name in ("Notes", "notes", "my project")]).encode()
        shared.held = "ignored"
    elif "in another case" in case:  # one directory on a case-insensitive disk, as a Mac's (#471)
        if not case.startswith("another device's"):  # a folder of the owner's, no checkout
            (projects / "FreightClaims").mkdir()
            (projects / "FreightClaims" / ".mcp.json").write_text("{}\n")
        if case == "a project's name in another case":  # beside it here, as a case-sensitive disk holds them
            (projects / "freightclaims").mkdir()
            (projects / "freightclaims" / "project.toml").write_text("")
            blocked(root)
        else:  # the folder's index, which holds another device's names too
            theirs = "freightclaims" if case == "a Mac's name in another case" else "My Project"
            shared.browsed = json.dumps([{"name": name} for name in (theirs, "my project")]).encode()
            if case.endswith("deleted here"):  # a Mac renamed it; its deleted record counts here (#530)
                shared.held = "deleted"
    report = doctor.diagnose(str(root), dict(os.environ), root)
    found = [(check["status"], check["detail"]) for check in report["checks"] if check["name"] == "sync"]
    memory = next(check for check in report["checks"] if check["name"] == "memory")
    upper, lower = projects / "FreightClaims", projects / "freightclaims"
    clash = (
        ", and a case-insensitive disk, as a Mac's, holds the two as one entry, where Syncthing brings "
        "neither beside the other and reports a case conflict; "
    )
    # The step for each line of the home folder's .stignore steward cannot prove past, after its number
    stignore = isolated_env / ".stignore"
    escaped = (
        "is an `#escape=` line, so steward cannot prove what that file ignores, as Syncthing reads each line "
        "with the escape character it sets, and refuses the whole file where it stands below a pattern; take "
        "that line out and escape with a backslash"
    )
    included = (
        "is an `#include` line, so steward cannot prove what that file ignores, as Syncthing reads the lines "
        "of the file it names in its place, and steward does not follow it; put the lines of its file in "
        "place of that line"
    )
    reincluded = (
        "is a `!` line, so steward cannot prove what that file ignores, as Syncthing's first matching line "
        "decides, and it may bring back what a line below it excludes; put it below every line that "
        f"excludes {projects}, or narrow it so it cannot reach there; either way, what it brings back under "
        f"{projects} stops syncing through this folder"
    )
    nowhere = {
        "no block": [lacks],
        "a stale block": [lacks],
        "a line that keeps the vault from coming here": [
            f"{projects / '.stignore'} line {last} excludes {project / 'vault'} from the sync, so it stays "
            f"on this machine; {run}. The line: /my project/vault"
        ],
        "a checkout's line in a project": [lacks],
        "a checkout's line of one that is gone": [lacks],
        "a line in the block that lets files out": [lacks],
        "a line in the block that keeps the log here": [lacks],
        "an owner's line excludes it": [
            f"{projects / '.stignore'} line {last} excludes {project / 'memory'} from the sync, so it stays "
            "on this machine; remove that line. The line: /my project/memory"
        ],
        "an owner's line without the block": [
            lacks,
            f"{projects / '.stignore'} line {last} excludes {project / 'memory'} from the sync, so it stays "
            "on this machine; remove that line. The line: /my project/memory",
        ],
        "no folder": [
            f"{projects} is no Syncthing folder, so none reads its .stignore; {run}, which makes it one"
        ],
        **{
            case: [
                f"Syncthing folder {name} at {isolated_env} may sync {projects}, and reads no "
                f"{projects / '.stignore'}, so it would send what steward's block excludes; add the "
                f"line /Projects to {isolated_env / '.stignore'} (steward changes no folder of yours), then "
                f"{run}, which makes {projects} a folder of its own"
            ]
            for case, name in [
                ("the home folder", "projects"),
                ("the home folder beside ~/Projects", "home"),
            ]
        },
        **{
            f"the home folder, with {lines}": [
                f"Syncthing folder projects at {isolated_env} may sync {projects}, and reads no "
                f"{projects / '.stignore'}, so it would send what steward's block excludes; {step} (steward "
                f"changes no folder of yours), then {run}, which makes {projects} a folder of its own"
            ]
            for lines, step in {
                "an #escape= line below": f"{stignore} line 2 {escaped}",
                "an #escape= line above": f"{stignore} line 1 {escaped}",
                # Each line's step, then the line to add
                "an #escape= line alone": (
                    f"{stignore} line 1 {escaped}; add the line /Projects to {stignore}"
                ),
                "an #include and an #escape= line above": (
                    f"{stignore} line 1 {included}; {stignore} line 2 {escaped}"
                ),
                "a ! line above": f"{stignore} line 1 {reincluded}",  # not the line it has already
                # The line to add first, so moving the ! line puts it below that line
                "a ! line alone": f"add the line /Projects to {stignore}; {stignore} line 1 {reincluded}",
            }.items()
        },
        "a folder inside ~/Projects": [
            f"Syncthing folder inside at {root} lies inside {projects}, so it never reads "
            f"{projects / '.stignore'}; remove it in Syncthing's GUI (steward changes no folder of yours, "
            f"and its files stay on disk), then {run}, which makes {projects} a folder of its own"
        ],
        "no other device": [
            f"Syncthing folder projects ({projects}) is shared with no other device, so it syncs nowhere; "
            "pair the other machine and share the folder with it"
        ],
        "not answering": ["Syncthing's config.xml is not found, so steward cannot ask Syncthing"],
        **{
            case: [
                f"Syncthing cannot load {projects / '.stignore'}, so it stops folder projects at its next "
                f"scan and syncs nothing of it; correct what Syncthing names. Syncthing said: {said}"
            ]
            for case, (_, said) in UNLOADED.items()
        },
        **{
            f"an #escape= line {where} the block": [
                f"{projects / '.stignore'} line {at}, {where} steward's block, may let {root / '.git'} back "
                "into the sync, as Syncthing reads each line, steward's block too, with the escape character "
                "it sets, and refuses the whole file where it stands below a pattern; take that line out and "
                "escape with a backslash. The line: #escape=|"
            ]
            for where, at in (("above", 1), ("below", last))
        },
        "paused, with a file Syncthing cannot load": [
            f"the Syncthing folder that holds {root} is paused, so it syncs nothing; resume it in Syncthing"
        ],
        "outside ~/Projects": [
            f"{root} is not under {projects}, the Syncthing folder steward sets up (DESIGN §6.1), so it "
            "syncs to no other machine; move the project there",
        ],
        "a Mac's name in another case": [
            f"{upper} differs from {lower}, which another device has in the folder, only by case"
            f"{clash}rename or move {upper} out of {projects}"
        ],
        "a project's name in another case": [
            f"{upper} differs from {lower} only by case{clash}rename or move {upper} out of {projects}"
        ],
        "another device's name in another case": [
            f"{projects / 'My Project'}, which another device has in the folder, differs from {root} only by "
            f"case{clash}on the device that has it, rename or move it out of the folder"
        ],
        "two of the owner's folders by case": [
            f"{projects / 'notes'} differs from {projects / 'Notes'} only by case{clash}rename or move "
            f"{projects / 'notes'} out of {projects}"
        ],
        "another device's folder by case, ignored here": [
            f"{projects / 'notes'} differs from {projects / 'Notes'}, which another device has in the "
            f"folder, only by case{clash}rename or move {projects / 'notes'} out of {projects}"
        ],
    }.get(case.removesuffix(", deleted here"))  # the same name, its record here deleted
    if nowhere is None:
        assert found == [("OK", f"{root} syncs through {projects}")]
        assert (memory["status"], report["ok"]) == ("OK", True)
        # A browse only for two names here that fold alike, as the index then holds no other clash (#530)
        assert bool(shared.asked("/rest/db/browse")) == case.endswith("ignored")
    else:
        assert found == [("FAIL", detail) for detail in nowhere]
        assert not report["ok"]
        # Its memory link is in place, but what it leads to stays on this machine
        assert memory["status"] == "WARN" and memory["detail"].endswith(
            "which syncs to no other machine, as the sync line says"
        )
