"""What the tests of saved work share (`keep`): the lab of a project that saves it (`lab`), a lane at work in
it (`author`) and what a save tells that lane (`told`), its ref on `origin`, the lab's bare repository
(`ref`), and what a tree holds, as it is (`files`) and as git keeps it (`work`)."""

import datetime
import os
import stat
from pathlib import Path

import pytest
from lanefixtures import git
from logfixtures import LATER, T0
from systemfixtures import write_script

from steward import keep, lanerecord, lanes


@pytest.fixture
def lab(plain, monkeypatch):
    """A project that saves work, in a repository GitHub calls private, its lanes' commits an hour old."""
    for name in ("STEWARD_CLOCK", "GIT_AUTHOR_DATE", "GIT_COMMITTER_DATE"):
        monkeypatch.setenv(name, T0)
    write_script(plain.bin / "gh", "echo private")
    config = plain.root / "project.toml"
    config.write_text(config.read_text().replace("[lanes]\n", "[lanes]\nsave_work = true\n"))
    return plain


def author(lab, did="true", *args):
    """A lane that did `did` and still runs, and its tree."""
    append = lanes.append
    with pytest.MonkeyPatch.context() as patch:
        ended = ("lane.done", "lane.exited")
        patch.setattr(lanes, "append", lambda *a, **how: a[2] in ended or append(*a, **how))
        lane = lab.worked("--kind", "author", *args, did=did)
    return lane, Path(lanerecord.record(lab.root, lane)["worktree"])


def at(minutes):
    """The clock `minutes` after an hour from the lane's start."""
    now = datetime.datetime.fromisoformat(LATER["STEWARD_CLOCK"]) + datetime.timedelta(minutes=minutes)
    return {"STEWARD_CLOCK": now.isoformat()}


def told(lab, lane, capsys, minutes=0, kind="lane.heartbeat"):
    """What the lane is told by the save of a report at that clock."""
    keep.save(lab.root, {**os.environ, **at(minutes)}, lane, kind)
    return capsys.readouterr().err


def ref(lab, lane):
    return git("for-each-ref", "--format=%(objectname)", f"refs/keep/{lane}", cwd=lab.origin)


def files(top):
    """Every file, link and directory below `top`: its mode and its bytes."""
    found = {}
    for where, names, entries in os.walk(top):
        for name in [*names, *entries]:
            path = os.path.join(where, name)
            mode = os.lstat(path).st_mode
            link, below = os.path.islink(path), os.path.isdir(path)
            held = os.readlink(path) if link else None if below else Path(path).read_bytes()
            found[os.path.relpath(path, top)] = (mode, held)
    return found


def work(tree):
    """The files of `tree` as git keeps them: each one's kind, whether it is executable, and its bytes."""
    return {
        name: (stat.S_IFMT(mode), bool(mode & 0o100), held)
        for name, (mode, held) in files(tree).items()
        if name.split("/")[0] != ".git"
    }
