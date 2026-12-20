"""What `steward init` writes in `~/Projects/.stignore` and asks of Syncthing: a root that waits for its
first sync, steward's block written before `~/Projects` is made a Syncthing folder of its own, and `--new`,
which starts a project there, refused before it writes anything where the sync would refuse the root."""

import json
import os

import pytest
from fakesyncthing import ME
from helpers import steward
from initfixtures import block_of, origin, ours, synced_in
from lanefixtures import git

from steward import init, log, refusals, syncblock
from steward.project import registered


@pytest.mark.parametrize(
    "stignore",
    [
        None,
        "!/project\n*\n",  # the folder syncs the project alone, on purpose: still a sync to wait for
    ],
)
def test_init_waits_for_the_first_sync_then_registers_what_arrives(tmp_path, monkeypatch, stignore):
    (tmp_path / ".stfolder").mkdir()
    if stignore:
        (tmp_path / ".stignore").write_text(stignore)
    root = tmp_path / "project"
    root.mkdir()
    result = steward("init", str(root))
    assert result.returncode == 1
    assert (
        f"{root} has no project.toml yet; wait for the first sync instead of writing a second one, or, for a "
        f"project on no other machine yet, run `steward init --new {root}`" in result.stderr
    )
    assert list(root.iterdir()) == []
    assert registered(os.environ) == []

    # The other machine's project.toml arrives by sync; init registers it and adds only the local repository,
    # drop/, local/ with this host's id, memory/, which the notes that sync later fill, the directories
    # steward writes to, whichever of them the other machine had yet to fill, and the clone of its repo,
    # which never syncs, from origin (#573).
    (root / "project.toml").write_text('[[repos]]\nname = "app"\nslug = "o/app"\n')
    head = origin(tmp_path, monkeypatch, "app")
    assert steward("init", str(root)).returncode == 0
    assert registered(os.environ) == [root]
    assert sorted(path.name for path in root.iterdir()) == [
        ".claude",
        ".codex",
        ".git",
        ".gitignore",
        "drop",
        "local",
        "memory",
        "project.toml",
        "rules",
        "src",
        "state",
    ]
    assert all((root / path).is_dir() for path in init.LAYOUT)
    assert git("rev-parse", "HEAD", cwd=root / "src" / "app") == head


def test_init_on_a_second_machine_writes_the_stignore_block_before_the_share_then_waits(isolated_env):
    # The Mac before it accepts the share: Syncthing never syncs .stignore, so `install`'s init writes
    # steward's block first, excluding each checkout of the owner's whole (the tool's clone too, which
    # test_install shows, as steward runs from it there), and writes no project.toml of its own, which would
    # compete with the one the share brings (#471)
    projects = isolated_env / "Projects"
    root = projects / "steward"
    (root / "src").mkdir(parents=True)
    (projects / "reference" / "src" / "legacy" / ".git").mkdir(parents=True)  # a registered project's own
    (projects / "reference" / "project.toml").write_text(init.skeleton())
    held = (projects / "FreightCheck", projects / "TheBannonReport" / "src" / "app")
    for checkout in held:
        (checkout / ".git").mkdir(parents=True)
    result = steward("init", str(root))
    assert result.returncode == 1
    assert result.stdout == f"written: steward's block of {projects / '.stignore'}\n"
    assert (
        f"{root} has no project.toml yet; wait for the first sync instead of writing a second one, or, for a "
        f"project on no other machine yet, run `steward init --new {root}`" in result.stderr
    )
    lines = (projects / ".stignore").read_text().splitlines()
    assert {"/steward/local", "/FreightCheck", "/TheBannonReport/src/app"} <= set(lines)
    assert "/reference/src/legacy" not in lines  # reference code, which syncs without its .git (DESIGN §6.3)
    assert sorted(path.name for path in root.iterdir()) == ["src"] and registered(os.environ) == []
    # With `--new` forgotten in a folder that holds its checkouts, it drops no line of theirs
    plain = steward("init", str(projects / "TheBannonReport"))
    assert plain.returncode == 1 and f"holds the git checkout {held[1]}" in plain.stderr
    assert plain.stdout == "" and (projects / ".stignore").read_text().splitlines() == lines


def test_init_new_starts_a_project_in_the_synced_projects_folder_and_only_once(shared, isolated_env):
    # ~/Projects is the Syncthing folder steward makes it, where plain init waits for a project.toml to sync
    # in: `--new` is the one step that starts a project there, all of it in one run (#465).
    projects = isolated_env / "Projects"
    (projects / ".stfolder").mkdir()
    (projects / "clients").mkdir()
    root = projects / "clients" / "claims"
    made = steward("init", "--new", str(root))
    assert made.returncode == 0, made.stderr
    assert (root / "project.toml").read_text() == init.skeleton()
    assert all((root / path).is_dir() for path in init.LAYOUT)
    assert git("symbolic-ref", "HEAD", cwd=root) == "refs/heads/main"
    assert git("ls-files", cwd=root).split() == [".gitignore", "project.toml"]
    assert registered(os.environ) == [root]
    assert b"\n/clients/claims/local\n" in (projects / ".stignore").read_bytes()
    assert f"ok: {projects} is Syncthing folder projects" in made.stdout.splitlines()
    nested = projects / "clients" / "src" / "acme"  # the scan finds a root under a src/ of no project
    assert steward("init", "--new", str(nested)).returncode == 0
    assert b"\n/clients/src/acme/local\n" in (projects / ".stignore").read_bytes()
    # Around checkouts in its src/, as in DESIGN §5's migration, `--new` refuses, and by the step it names
    # each listed one stays excluded
    moved = projects / "migrated"
    (moved / "src" / "app" / ".git").mkdir(parents=True)
    assert steward("init", str(root)).returncode == 0
    around = steward("init", "--new", str(moved))
    step = f"write {moved / 'project.toml'} with a `[[repos]]` entry for each, then run `steward init` there"
    assert around.returncode == 1 and step in around.stderr
    assert "/migrated/src/app" in ours(projects) and not (moved / "project.toml").exists()
    synced_in(moved, "app")
    assert "dropped" not in steward("init", str(moved)).stdout
    assert set(block_of("migrated", "app")) <= set(ours(projects))
    # Once it has a project.toml, it is no new project: `--new` refuses, naming plain init, which finishes it
    again = steward("init", "--new", str(root))
    assert again.returncode == 1
    assert (
        f"{root} has a project.toml already, so it is no new project; run `steward init {root}`"
        in again.stderr
    )
    assert steward("init", str(root)).returncode == 0


@pytest.mark.parametrize(
    ("under", "refusal", "held"),
    [
        ("clients/node_modules/acme", "steward's scan of {projects} does not reach {root}", ""),
        ("acme/sub", "steward's scan of {projects} does not reach {root}", ""),
        ("", "{root} is the Syncthing folder that holds every project, so it is none itself", ""),
        ("claims", "{projects}/acme/src is a link", ""),
        ("clients", "{root} holds the project {root}/acme", "acme/project.toml"),
        ("clients", "{root} holds the project {root}/src/acme", "src/acme/project.toml"),
        ("clients", "{root} holds the git checkout {root}/deep/app", "deep/app/.git/HEAD"),
    ],
)
def test_init_new_writes_nothing_in_the_synced_folder_for_a_root_its_sync_refuses(
    shared, isolated_env, tmp_path, under, refusal, held
):
    # The head wrote the skeleton, the layout and drop/ there first, which synced to every peer, and only
    # then did the sync refuse: a root under node_modules/ or inside another project, where the scan
    # never looks, and any root while another project there has a link the sync refuses. ~/Projects itself
    # it made a project, inside whose working tree no other project could init. A root around a project or
    # a checkout (`held`) it made too, and the scan, which stops at a root, dropped their lines (#465).
    projects = isolated_env / "Projects"
    (projects / ".stfolder").mkdir()
    (projects / "acme").mkdir()
    (projects / "acme" / "project.toml").write_text(init.skeleton())
    if held:  # with no link the sync refuses, so the head made the root and exited 0
        (projects / under / held).parent.mkdir(parents=True)
        (projects / under / held).write_text(init.skeleton())
    else:
        (projects / "acme" / "src").symlink_to(tmp_path / "acme-src")
    root = projects / under if under else projects
    before = sorted(projects.rglob("*"))
    result = steward("init", "--new", str(root))
    assert result.returncode == 1 and len(result.stderr.splitlines()) == 1, result.stderr
    assert refusal.format(projects=projects, root=root) in result.stderr
    assert sorted(projects.rglob("*")) == before
    assert registered(os.environ) == []


@pytest.mark.parametrize("line", ["/Projects", "/Projects/steward/"])
def test_init_writes_a_skeleton_in_a_path_its_syncthing_folder_ignores(tmp_path, line):
    # This host's case: the home folder syncs but its .stignore excludes /Projects.
    (tmp_path / ".stfolder").mkdir()
    (tmp_path / ".stignore").write_text(f"// comment\n(?d)/.cache\n{line}\n!/.claude/settings.json\n")
    root = tmp_path / "Projects" / "steward"
    assert steward("init", str(root)).returncode == 0
    assert (root / "project.toml").is_file()


@pytest.mark.parametrize(
    "case",
    [
        "none there",
        "one there",
        "one there, its index no JSON",
        "one there, its index in another shape",
        "the home folder may sync it",
        "the home folder may sync it beside one there",
        "one inside",
        "one inside beside one there",
        "its ID taken",
        "not answering",
        "a name in another case",
    ],
)
def test_init_writes_stewards_stignore_block_then_makes_projects_a_syncthing_folder_of_its_own(
    shared, isolated_env, capsys, case
):
    # DESIGN §6.3: the block first, so nothing it excludes is ever shared; then ~/Projects as its own folder,
    # made through the REST API, or the owner's steps where steward cannot; never a change to another folder
    projects, home = isolated_env / "Projects", {**shared.folders[0], "id": "home", "path": str(isolated_env)}
    (isolated_env / ".stignore").write_text("/Projects\n")  # the home folder's, as on the owner's host
    steps = (
        f"in Syncthing's GUI, add the folder {projects}, labelled Projects, of type Send & Receive (its "
        "Advanced tab), and share it with the other machine once the two are paired"
    )
    said = {
        "none there": f"created: Syncthing folder steward-projects at {projects}, with this device alone; "
        "share it with the other machine once the two are paired",
        "one there": f"ok: {projects} is Syncthing folder projects",
        "the home folder may sync it": f"todo: Syncthing folder home at {isolated_env} may sync {projects}, "
        f"and reads no {projects / '.stignore'}, so it would send what steward's block excludes; add the "
        f"line /Projects to {isolated_env / '.stignore'} (steward changes no folder of yours), then run "
        f"`steward init {projects / 'app'}`, which makes {projects} a folder of its own",
        "one inside": f"todo: Syncthing folder inside at {projects / 'synced'} lies inside {projects}, so it "
        f"never reads {projects / '.stignore'}; remove it in Syncthing's GUI (steward changes no folder of "
        f"yours, and its files stay on disk), then run `steward init {projects / 'app'}`, which makes "
        f"{projects} a folder of its own",
        "its ID taken": f"todo: Syncthing folder steward-projects is at {isolated_env}, and Syncthing would "
        f"replace it by a folder of that ID, so steward makes none; {steps}",
        "not answering": f"todo: {steps}; steward made none: Syncthing's config.xml is not found, so steward "
        "cannot ask Syncthing",
        "a name in another case": f"todo: {projects / 'App'}, which another device has in the folder, "
        f"differs from {projects / 'app'} only by case, and a case-insensitive disk, as a Mac's, holds the "
        "two as one entry, where Syncthing brings neither beside the other and reports a case "
        "conflict; on the device that has it, rename or move it out of the folder",
    }[case.replace(" beside one there", "").partition(",")[0]]
    beside = case.endswith(" beside one there")
    if not case.startswith(("one there", "a name in another case")) and not beside:
        shared.folders[:] = [home]
    if case.startswith("one inside"):  # an owner's folder of one project, which ~/Projects holds too
        shared.folders.append({**home, "id": "inside", "path": str(projects / "synced")})
    if case.startswith("the home folder may sync it"):
        (isolated_env / ".stignore").write_text("/.cache\n")
        if beside:  # both sync ~/Projects' files, the home folder past steward's block (#454)
            shared.folders.append(home)
    elif case == "its ID taken":
        shared.folders[:] = [{**home, "id": "steward-projects"}]
    elif case == "not answering":
        shared.config.unlink()
    elif case == "a name in another case":  # the folder's index holds another device's names too (#471)
        shared.browsed = json.dumps([{"name": "App"}, {"name": "synced"}]).encode()
    elif case.startswith("one there, "):  # the folder is there, so a browse that fails asks for no new one
        shared.browsed = b"no JSON" if case.endswith("no JSON") else b'[{"nameless": 1}]'
    others = [dict(folder) for folder in shared.folders]
    (projects / "synced").mkdir()  # a project another machine's init made, which arrived by sync
    (projects / "synced" / "project.toml").write_text("")
    root = projects / "app"
    assert init.init(root, dict(os.environ), new=True) == 0
    out = capsys.readouterr().out.splitlines()
    assert said in out and f"registered: {projects / 'synced'}" in out
    assert {projects / "synced", root} <= set(registered(os.environ))
    written = (projects / ".stignore").read_bytes()
    assert (
        written.startswith(syncblock.BEGIN)
        and b"\n/app/local\n" in written
        and b"\n/synced/local\n" in written
    )
    changes = [(method, path) for method, path, _ in shared.requests if method != "GET"]
    if case == "none there":
        # Made once its .stignore holds steward's block, with this device alone; no other folder changed
        assert changes == [("POST", "/rest/config/folders")]
        folder = {"id": "steward-projects", "label": "Projects", "path": str(projects), "type": "sendreceive"}
        assert shared.posted == [(folder | {"devices": [{"deviceID": ME}]}, written)]
        assert shared.folders[:-1] == others
    else:
        assert changes == [] and shared.folders == others
    # A second init changes nothing: the block is as steward writes it, and no folder is made or changed
    assert init.init(root, dict(os.environ)) == 0
    out = capsys.readouterr().out.splitlines()
    assert f"ok: steward's block of {projects / '.stignore'} is as steward writes it" in out
    assert (projects / ".stignore").read_bytes() == written
    assert [(method, path) for method, path, _ in shared.requests if method != "GET"] == changes


def test_init_refuses_a_root_its_own_stignore_block_excludes_naming_the_move(isolated_env):
    # A client's folder named Target, which a whole-tree line excludes at any depth, on a macOS peer whatever
    # the case: steward never writes a block that keeps a project it registers on this machine, so doctor
    # never names one of its lines (#454)
    projects = isolated_env / "Projects"
    root, out = projects / "work" / "Target" / "proj", projects / "work" / "Target"
    with pytest.raises(refusals.Refusal) as refused:
        init.init(root, dict(os.environ))
    assert log.recordable(*refused.value.args) == (
        f"steward's block of {projects / '.stignore'} excludes {out}, so the project {root} there would sync "
        f"to no other machine; move the project out of {out}. The line: (?d)**/target"
    )
    assert not (projects / ".stignore").exists()
