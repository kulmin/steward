"""The lab of the rows on what `keep` saves: a project that sets `save_work`, a repository a fake `gh` calls
private, `origin` the lab's bare repository, and a look at a lane as a tick of `watch lanes` takes it."""

import datetime
import os
import re
import subprocess
from pathlib import Path

import pytest
from lanefixtures import git
from logfixtures import LATER, T0, logged
from systemfixtures import write_script

from steward import keep, lanerecord, lanewatch

TOKEN = "ghp_" + "a1B2" * 9


@pytest.fixture
def lab(plain, monkeypatch):
    """A lab whose repository GitHub calls private, with no look made before."""
    monkeypatch.setattr(keep, "UNSAVED", {})
    monkeypatch.setattr(keep, "_LOOKED", {})
    monkeypatch.setattr(keep, "_CLEAN", set())
    for name in ("STEWARD_CLOCK", "GIT_AUTHOR_DATE", "GIT_COMMITTER_DATE"):
        monkeypatch.setenv(name, T0)  # an hour before the first look
    called(plain, "echo private")
    saving(plain, "true")
    return plain


def saving(lab, says):
    config = lab.root / "project.toml"
    kept = re.sub(r"(?m)^save_work = .*\n", "", config.read_text())
    config.write_text(kept.replace("[lanes]\n", f"[lanes]\nsave_work = {says}\n"))


def called(lab, does):
    write_script(lab.bin / "gh", f'[ "$*" = "api repos/kulmin/app --jq .visibility" ] || exit 9\n{does}')


def author(lab, did="true"):
    lane = lab.worked("--kind", "author", did=did)
    return lane, Path(lanerecord.record(lab.root, lane)["worktree"])


def look(lab, minutes=0):
    """What a tick of `watch lanes` does `minutes` on."""
    now = datetime.datetime.fromisoformat(LATER["STEWARD_CLOCK"]) + datetime.timedelta(minutes=minutes)
    lanewatch._tick_lanes(lab.root, {**os.environ, "STEWARD_CLOCK": now.isoformat()})


def ref(lab, lane):
    return git("for-each-ref", "--format=%(objectname)", f"refs/keep/{lane}", cwd=lab.origin)


def said(lab):
    return [event["data"]["text"] for event in logged(lab.root, "lane.unpushed")]


def saved(lab, lane):
    """The files the lane's ref holds."""
    return git("ls-tree", "-r", "--name-only", f"refs/keep/{lane}", cwd=lab.origin).splitlines()


def everything(lab):
    """What each object `origin` has holds."""
    return subprocess.check_output(["git", "cat-file", "--batch-all-objects", "--batch"], cwd=lab.origin)
