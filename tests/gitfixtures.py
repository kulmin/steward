"""What the tests of the gits steward runs and the links it follows share, with each other and with the
tests of a lane's start, retire and commands: origin's URL (`APP`), a refusal's words for a lane branch's
name (`NOT_A_LANE_BRANCH`), for a link (`FOUND`, `HIDDEN`) and for a permission bit (`RESTORE`, `denied`),
and for a git file steward cannot read (`UNCHECKED`), a person's removal of a tree as a refusal words it
(`removed_as_told`), the lab's repo in a ref format (`ref_format`), and a reason shaped like keys the event
log refuses (`TOKEN`)."""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from plainfixtures import AWS, GOOGLE

APP = "https://github.com/kulmin/app.git"  # origin's URL, as `gitfetch.origin_url` gives it


NOT_A_LANE_BRANCH = "is not a new lane branch: steward/ and lowercase letters and digits joined by -, _ or /"


def removed_as_told(text: str) -> bool:
    """A person's removal of a lane's tree as the refusal `text` words it, naming each path and holding no
    command (#176): refused, deleting nothing, when a directory the words say to check is a link; else each
    path deleted with all it holds, its own directories made readable, writable and searchable first, a link
    deleted alone. Whether it deleted."""
    assert not re.search(r"\brm\b", text), text
    told = re.search(
        "check that no directory above (.+?), from / down, is a link, unmount whatever is mounted at or in "
        "each, or the deletion empties that too, then make the directories in each "
        r"readable, writable and searchable by you \(u\+rwx\) and delete it with all it holds, a link alone, "
        "never what it points to",
        text,
    )
    assert told, text
    paths = [Path(each) for each in told.group(1).split(", ")]
    if any(up.is_symlink() for path in paths for up in path.parents):
        return False

    def writable(directory: str | Path) -> None:
        os.chmod(directory, 0o700)
        for entry in os.scandir(directory):
            if entry.is_dir(follow_symlinks=False):
                writable(entry.path)

    for path in paths:
        if path.is_symlink():
            path.unlink()
        elif path.is_dir():
            writable(path)
            shutil.rmtree(path)
        elif os.path.lexists(path):
            path.unlink()
    return True


def ref_format(lab, name):
    """The lab's repo in the ref format `name`: a reftable one migrated before any lane starts, or the row
    skipped where git cannot (`git refs migrate`, git 2.46)."""
    migrate = ["git", "refs", "migrate", f"--ref-format={name}"]
    if name == "reftable" and subprocess.run(migrate, cwd=lab.source, capture_output=True).returncode:
        pytest.skip("this git cannot migrate a repository to the reftable format")


# What every link refusal says steward does about the link, or what may hide one, naming no follower (#277)
FOUND = ", and steward deletes nothing through it"
HIDDEN = ", so it may hide a link, and steward touches nothing through one"
RESTORE = (
    " and all in it readable and writable by you, each directory searchable too (u+rw, u+rwx on a directory)"
)


def denied(cause, top, then, path, marker="The directory"):
    """How a refusal a permission bit caused ends (#104): steward's cause and whole step, then the path a
    lane's names chose, behind its fixed marker (#311)."""
    return f"{cause}; make {top}{RESTORE}{then}. {marker}: {path}\n"


UNCHECKED = (
    "steward cannot tell whether a link is in {source}'s git, so it touches nothing through one. The error: "
)


# Shaped like keys the event log refuses, the second and third each guarded by the one before it
TOKEN = GOOGLE + AWS + GOOGLE
