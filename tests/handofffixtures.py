"""What the tests of `steward handoff` share, and the tests of resume that hand a project off first: the lab,
whose root holds the lease at epoch 1 beside the tool's own checkout, a local bare origin (`lanefixtures`),
the fake Syncthing REST API on loopback (`fakesyncthing.FakeSyncthing`), and the helpers two or more files
use. Each test file binds the fixtures it takes."""

import re

import pytest
from fakesyncthing import FakeSyncthing
from lanefixtures import build, git
from leasefixtures import commit

from steward import cli, dispatch, handoffpark, handoffsync

# A fake agent's wait, in its worktree, for root's park message, by the log's own text: no `steward`
# started for each look
UNTIL_TOLD = """\
until grep -rqs '"actor":"root".*parks this lane' ../../../state/log; do sleep 0.05; done
steward lane check > /dev/null
"""


@pytest.fixture
def lab(project, tmp_path, fake_bin, monkeypatch, made):
    """The lab's root, holding the lease at epoch 1, with a clean clone of its origin standing in for the
    tool's own checkout, at `src/steward` of a project of its own that lists it, as DESIGN lays it out, run
    from the root (`cli.main` in this process, so the waits can be short)."""
    lab = build(project, tmp_path, fake_bin, monkeypatch, made / "lab")
    lab.tool = tmp_path / "steward" / "src" / "steward"
    lab.tool.parent.mkdir(parents=True)
    (lab.tool.parent.parent / "project.toml").write_text('[[repos]]\nname = "steward"\nslug = "kulmin/app"\n')
    git("clone", "--quiet", "https://github.com/kulmin/app.git", str(lab.tool), cwd=tmp_path)
    monkeypatch.setattr(dispatch, "CHECKOUT", lab.tool)
    monkeypatch.chdir(lab.root)
    monkeypatch.setattr(handoffsync, "POLL", 0.05)
    return lab


@pytest.fixture
def syncthing(lab, isolated_env):
    fake = FakeSyncthing(isolated_env, lab.tmp)
    yield fake
    fake.stop()


def logged(lab, kind):
    return [event for event in lab.events() if event["kind"] == kind]


def unchanged(lab):
    """Nothing of a handoff happened: the lease is held on origin, and no event of handoff's is logged."""
    released = any(line.startswith("released_at: ") for line in commit(lab.origin)[1])
    kinds = {event["kind"] for event in lab.events()}
    return not released and not kinds & {"handoff", "run.ended", "lease.released"}


def refused(capsys, *args):
    assert cli.main(["handoff", *args]) == 1
    return capsys.readouterr().err


def linked(at):
    """Handoff's and resume's refusal of a link at a path steward's block of `.stignore` excludes."""
    return (
        f"{at} is a link, and steward's block of .stignore excludes it by that path alone, so what it leads "
        "to would sync by its own; replace the link with a directory, what it leads to moved there"
    )


def drained(capsys):
    """Drain the inbox and acknowledge every delivery, as the coordinator does once it processed each."""
    assert cli.main(["inbox", "drain"]) == 0
    for delivery in re.findall(r"^DELIVERY (\S+) ", capsys.readouterr().out, re.MULTILINE):
        assert cli.main(["inbox", "drain", "--ack", delivery]) == 0
    capsys.readouterr()


def park(capsys):
    """Run `handoff --park` until it exits 0, draining the inbox between runs, which holds the done report of
    each lane it told, and which each run refuses on until it is drained."""
    for _ in range(3):
        if cli.main(["handoff", "--park"]) == 0:
            return
        assert "steward handoff: the inbox: " in capsys.readouterr().err
        drained(capsys)
    raise AssertionError("handoff --park never finished")


def told(lab, monkeypatch, capsys, lane, *where):
    """Run `handoff [<where>] --park` with no park wait, which tells the lane and refuses on it as not done
    yet, then wait for its done report: so no park wait races its start (#651, #658). Returns the refusal."""
    monkeypatch.setattr(handoffpark, "PARK_WAIT", 0)
    assert cli.main(["handoff", *where, "--park"]) == 1
    said = capsys.readouterr()
    assert f"lanes: told {lane} to park\n" in said.out
    assert "lanes told to park have not reported done in 0 s" in said.err
    lab.wait_kind(lane, "lane.done")
    return said.err
