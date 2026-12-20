"""Any sequence of changes under `~/Projects`, a person's init among them, never makes a write no person ran
(`syncplan`) lose a byte of `.stignore` or leave a project's files in the sync (#669); a size split from
`test_syncplan.py`."""

import contextlib
import os
import random
import re
import shutil
import tomllib
from pathlib import Path

import pytest
from initfixtures import QUOTED, block_of, ours, put, synced_in, unattended
from rootfixtures import initialised

from steward import refusals, syncblock, syncplan


@pytest.mark.skipif(os.geteuid() == 0, reason="root lists every directory")
@pytest.mark.parametrize("seed", range(12))
def test_no_sequence_of_changes_under_projects_makes_an_unattended_write_lose_a_byte_or_leave_a_project_in(
    isolated_env, made, seed
):
    # Whatever a project.toml or a .git says for now, what is on this disk may be more (#669). `was` is a
    # checkout init excluded whole, `acme` the folder a .git or a project appears in around others, for some
    # seeds around the root that writes, `data` one steward cannot list at times. A person's init runs in
    # between, once what it refuses is cleared. Some seeds start with no block, and any may lose it. The owner
    # writes lines above the block at times that may let something back in.
    pick, projects = random.Random(seed), isolated_env / "Projects"
    acme, path = projects / "acme", projects / ".stignore"
    root = initialised((acme if seed % 2 else projects) / "app", made)
    places = [projects / name for name in ("acme/shop", "acme/local", "ot\u2028her", "odd[1]", "was")]
    data, elsewhere = acme / "data", isolated_env / "elsewhere"
    (projects / "was" / ".git").mkdir(parents=True)
    path.write_bytes(QUOTED)
    if seed % 4 < 2:
        syncplan.write(projects, os.environ, lambda: syncplan.planned(projects, root))
        assert "/was" in ours(projects)
    put(data)
    put(elsewhere)
    healthy = isolated_env / "healthy"  # another ~/Projects, with one project at no fault
    synced_in(healthy / "app")
    listed = set()  # the lines of each clone a project has listed, while its path has been on this disk

    def lines():
        return path.read_bytes().decode().replace("\\", "").split("\n")

    def names(at):  # the block, or a folder it is in
        has = lines()
        named = has[has.index(syncblock.BEGIN.decode()) : has.index(syncblock.END.decode())]
        return any(f"/{at.relative_to(projects)}/".startswith(f"{each}/") for each in named if each)

    def repos(at):  # those its project.toml lists, None where it has none that loads
        with contextlib.suppress(FileNotFoundError, NotADirectoryError, tomllib.TOMLDecodeError):
            return [
                repo["name"] for repo in tomllib.loads((at / "project.toml").read_text()).get("repos", ())
            ]

    def links(at):
        return [at / name for name in ("src", "local") if (at / name).is_symlink()]

    def gone(at):
        if at.is_dir():
            shutil.rmtree(at)

    def lists(at):
        synced_in(at, *pick.sample(["api", "web", "ops"], pick.randrange(4)))

    def says(at, text):
        at.mkdir(parents=True, exist_ok=True)
        (at / "project.toml").write_text(text)

    def swap(at, aside):  # away, or back where it is away
        there, back = (at, aside) if at.exists() else (aside, at)
        if there.exists():
            gone(back)
            back.parent.mkdir(parents=True, exist_ok=True)
            there.rename(back)

    def toggle(at):
        gone(at) if at.exists() else at.mkdir(parents=True)

    def holds_a_project(at):  # in its reference code, with what is made in one
        synced_in(at / "src" / "ref" / "example", "lib")
        for name in ("local", "src/lib"):
            put(at / "src" / "ref" / "example" / name)

    def let_in(_):  # by a line for what the block names by its path, or for a place it does not
        own = [f"!{line}" for line in ours(projects)]
        line = pick.choice([*own, "!/acme/docs", "!local", "(?i)!/ODD*", "#include x"])
        path.write_bytes(f"{line}\n".encode() + path.read_bytes())

    def refused_for():  # each line a person's init refuses for, moved below the block once it does
        file, found = healthy / ".stignore", []
        file.write_bytes(path.read_bytes())
        while True:
            try:
                syncplan.planned(healthy, healthy / "app")
                return found
            except refusals.Refusal as error:
                found.append(str(error.args[-1]))
                file.write_text(file.read_text().replace(f"{found[-1]}\n", "", 1) + f"\n{found[-1]}\n")

    def person_s_init(_):
        path.write_bytes(re.sub(rb"(?m)^(!|#|\(\?i\)!).*\n", b"", path.read_bytes()))
        put(data)
        (acme / "project.toml").unlink(missing_ok=True)
        if root.is_relative_to(acme):
            gone(acme / ".git")
        for at in places:
            for link in links(at):
                link.unlink()
            if repos(at) is None:
                (at / "project.toml").unlink(missing_ok=True)
        had, end = lines(), syncblock.END.decode()
        syncplan.write(projects, os.environ, lambda: syncplan.planned(projects, root))
        has = lines()
        assert has[has.index(end) + 1 :] == had[had.index(end) + 1 if end in had else 0 :], said
        listed.intersection_update([each for each in listed if os.path.lexists(f"{projects}{each}")])
        assert listed <= set(has), (listed - set(has), said)
        for at in places:
            name = f"/{at.relative_to(projects)}/"
            own = re.compile(re.escape(name) + r"(\.git|\.git\.partial|local|src/[^/]+)")
            # a checkout excluded whole may be code of one now
            theirs = had[: had.index(syncblock.OTHERS)] if syncblock.OTHERS in had else []
            here = {each for each in theirs if own.fullmatch(each) and os.path.lexists(f"{projects}{each}")}
            assert here <= set(has), said  # what is on this disk stays out of the sync
            if repos(at) is not None:  # and a project's other code stays in it
                assert all(own.fullmatch(each) for each in has if each.startswith(name)), said

    def clone_before_it(at):  # a checkout a person's init names, whose project syncs in after it
        gone(at / ".git")
        (at / "project.toml").unlink(missing_ok=True)
        for link in links(at):
            link.unlink()
        put(at / "src" / "web" / ".git")
        person_s_init(at)
        synced_in(at, "web")

    steps = {
        "a checkout before its project was": clone_before_it,
        "appears, is made anew, or lists other repos": lists,
        "cut": lambda at: says(at, '[[repos]]\nname = "api"\nslu'),
        "emptied": lambda at: says(at, ""),
        "its project.toml away or back": lambda at: swap(at / "project.toml", at / "aside.toml"),
        "moved away or back": lambda at: swap(at, isolated_env / "aside" / at.name),
        "deleted": gone,
        "deleted elsewhere, its ignored files left": lambda at: (at / "project.toml").unlink(missing_ok=True),
        "a lane's worktree in its local": lambda at: synced_in(at / "local" / "worktrees" / "lane", "web"),
        "a .git above it": lambda at: toggle(acme / ".git"),
        "a project around it, or none": lambda at: (
            (acme / "project.toml").unlink() if (acme / "project.toml").exists() else synced_in(acme)
        ),
        "the .stignore lost": lambda at: (path.write_bytes(QUOTED), listed.clear()),
        "a .git in it": lambda at: toggle(at / ".git"),
        "a .git below it": lambda at: toggle(at / "src" / pick.choice(["ref", "web"]) / ".git"),
        "a project in its reference code": holds_a_project,
        "a link in it": lambda at: put(at / pick.choice(["src", "local"]), link=elsewhere),
        "its links gone": lambda at: [link.unlink() for link in links(at)],
        "a folder steward cannot list": lambda at: put(data, shut=os.access(data, os.R_OK)),
        "an owner's line above the block that lets in": let_in,
        "a save of the owner's": lambda at: path.write_bytes(path.read_bytes() + b"/mine/below\n"),
        "a person's init": person_s_init,
    }
    said = []
    for _ in range(60):
        step, at = pick.choice(list(steps)), pick.choice(places)
        said.append(f"{at.relative_to(projects)}: {step}")
        steps[step](at)
        before, first = lines(), syncblock.BEGIN.decode() not in lines()
        # A project ends the scan, and for a first block a .git does, but none does once a line excludes it
        around = (acme / "project.toml").exists()
        ends = around or (first and (acme / ".git").exists())
        unseen = {at for at in (*places, root) if ends and at.is_relative_to(acme)}
        shut = not ends and not os.access(data, os.R_OK)
        try:
            faults, *_ = unattended(root, projects)
        except refusals.Refused as error:  # a first block, which waits for all it must hold
            assert first and (shut or root in unseen) and lines() == before, (error, said)
            continue
        assert not (first and (shut or root in unseen)), said
        after, new, left = lines(), [], iter(before)
        line = next(left)
        for each in after:
            if each == line:
                line = next(left, None)
            else:
                new.append(each)
        assert line is None and next(left, None) is None, said  # each line that was there, in its order

        # The owner's lines told are those a person's init refuses for, whatever else is at fault
        lines_told = {line for line in faults if isinstance(line, str)}
        assert lines_told == set(refused_for()), said

        # Each place at fault is left out and told, unless the block excludes it whole, and no other is
        looked = {*places, root} - unseen
        fault = {at for at in looked if (at / "project.toml").exists() and (repos(at) is None or links(at))}
        fault |= ({data} if shut else set()) | ({root} & unseen)
        assert set(faults) - lines_told == {at for at in fault if not names(at)}, (faults, said)
        needs = {}  # the lines of each other project whose project.toml loads
        for at in {toml.parent for toml in projects.rglob("project.toml")} - fault - unseen:
            if (listing := repos(at)) is not None:
                needs[at] = block_of(at.relative_to(projects), *listing)
        if first:  # whole, so it names each checkout too, none of them around the root
            assert not names(root), said
        else:
            assert set(new) <= {each for found in needs.values() for each in found}, said  # no other kind
            assert len(new) == len(set(new)), said
        for at in looked & set(needs):
            assert all(names(Path(f"{projects}{each}")) for each in needs[at]), (at, said)
            if not names(at):  # else a line of the whole keeps its clones here
                listed.update(each for each in needs[at] if "/src/" in each)
