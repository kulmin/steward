"""What `steward lane start` checks before it makes anything (`startchecks.checked`): the brief, its
rules and the project root as the agent's input carries them, a root that is not UTF-8, the synced folder's
exclusion of what steward makes, a gate's exact head and its wait for an audit after three rounds of changes
requested, and a source whose git directory is not UTF-8."""

import json
import os
import shutil
from pathlib import Path

import plainfixtures
import pytest
from helpers import steward
from lanefixtures import git
from logfixtures import forge
from plainfixtures import worktree_of
from startfixtures import UNCARRIED, skill
from systemfixtures import needs, write_script

from steward import dispatch, events, lanerecord, lanes
from steward.syncblock import BEGIN, END, OTHERS

# The fixtures of the plain lane tests
lab = plainfixtures.lab


def test_a_missing_snippet_refuses_before_any_worktree_process_or_event(lab):
    lab.configure(author=["touch-it-move-it", "absent"])
    result = lab.start("--kind", "author")
    assert result.returncode == 1 and "absent" in result.stderr
    assert lab.events() == []
    assert not dispatch.worktrees_dir(lab.root).exists()
    assert lab.call(1) is None


def test_a_brief_that_is_not_utf8_refuses_before_any_worktree_process_or_event(lab):
    # On stdin, which steward reads as UTF-8 with surrogate escapes under any locale (here one whose stdin
    # Python reads strictly), as no event can hold.
    start = ["lane", "start", "--kind", "author", "--spec", "-"]
    env = {"LC_ALL": "en_US.UTF-8"}
    result = steward(*start, cwd=lab.root, stdin=b"Do th\xe9 thing.\n", text=False, env=env)
    assert result.returncode == 1 and b"surrogates not allowed" in result.stderr
    assert lab.events() == []
    assert not dispatch.worktrees_dir(lab.root).exists()
    assert lab.call(1) is None


@pytest.mark.parametrize(("spec", "rule", "setup", "refused"), UNCARRIED.values(), ids=UNCARRIED)
def test_a_control_character_in_the_agents_input_refuses_the_start_in_one_line_before_anything_runs(
    lab, spec, rule, setup, refused
):
    # Orca's worker start fails on one with no word of why; the plain backend refuses it the same.
    (lab.root / "rules" / "touch-it-move-it.md").write_text(rule)
    lab.configure(setup=setup)
    result = lab.start("--kind", "author", spec=spec)
    assert result.returncode == 1 and result.stderr.count("\n") == 1 and refused in result.stderr
    assert lab.events() == [] and not dispatch.worktrees_dir(lab.root).exists() and lab.call(1) is None


@pytest.mark.parametrize("project", ["pro" + chr(0x202E) + "ject"], indirect=True)
def test_a_project_root_the_agents_input_cannot_carry_refuses_the_start(lab):
    # The preamble names the root, which steward takes as any UTF-8 path.
    result = lab.start("--kind", "author", spec="Do the thing.\n")
    assert result.returncode == 1 and "the project root holds U+202E" in result.stderr
    assert lab.events() == [] and lab.call(1) is None


def test_a_root_that_is_not_utf8_is_refused_in_one_line_before_init_or_a_start_writes(lab, tmp_path):
    # A line break and ESC in the root too, which the one line shows as escapes.
    needs("names of any bytes", tmp_path)
    registry = Path(os.environ["XDG_CONFIG_HOME"], "steward")
    kept = {path.name: path.read_bytes() for path in registry.iterdir()}
    fresh = tmp_path / "fresh\n\x1b[31m\udcff"
    result = steward("init", str(fresh))
    assert (result.returncode, result.stdout) == (1, "")
    assert result.stderr == (
        f"steward init: {tmp_path}/fresh\\n\\x1b[31m\\xff is not UTF-8, as a project root must be\n"
    )
    assert not fresh.exists()
    assert {path.name: path.read_bytes() for path in registry.iterdir()} == kept

    local = sorted(path.relative_to(lab.root) for path in (lab.root / "local").rglob("*"))  # init's host id
    moved = lab.root.rename(tmp_path / "project\n\x1b[31m\udcff")  # a project moved under such a path
    result = steward("lane", "start", "--kind", "author", "--spec", "-", cwd=moved, stdin="Do the thing.")
    assert (result.returncode, result.stdout) == (1, "")
    assert result.stderr == (
        f"steward lane start: {tmp_path}/project\\n\\x1b[31m\\xff is not UTF-8, as a project root must be\n"
    )
    assert list((moved / "state" / "log").iterdir()) == []
    assert sorted(path.relative_to(moved) for path in (moved / "local").rglob("*")) == local
    assert lab.call(1) is None
    moved.rename(lab.root)


@pytest.mark.parametrize("project", ["home/Projects/café"], indirect=True)
def test_a_lane_starts_only_once_the_synced_folder_excludes_what_steward_makes_in_its_root(lab):
    # The root synced in a moment ago, before `steward watch sync` saw it (#669)
    projects, path = lab.root.parent, lab.root.parent / ".stignore"
    (projects / ".stfolder").mkdir()
    path.unlink(missing_ok=True)
    own = "\n/café/src/app\n/café/src/.app.clone\n/café/local\n".encode()
    lab.started("--kind", "investigate")
    assert own in path.read_bytes()
    # Another project's link and another's broken project.toml stop no lane of this root, whatever follows the
    # block, nor where there is none yet; a fault of its own does, before anything is made
    with path.open("ab") as file:
        file.write(b"!keep.md\n#include more\n/mine/\xff\n")
    for name, text in (("linked", ""), ("broken", "[[repos]\n")):
        (projects / name).mkdir()
        (projects / name / "project.toml").write_text(text)
    (projects / "linked" / "local").symlink_to(projects)
    lab.started("--kind", "investigate")
    path.unlink()
    lab.started("--kind", "investigate")
    written = path.read_bytes()
    assert own in written and b"/linked/" not in written
    made = sorted((lab.root / "local" / "worktrees").iterdir())
    path.write_bytes("!/café/local\n".encode() + written)
    refused = lab.start("--kind", "investigate")
    assert refused.returncode == 1
    assert f"may let {lab.root / 'local'} back into the sync" in refused.stderr
    # So does any line that may let in what it makes, also where the block names the root whole; no other does
    whole = b"\n".join([BEGIN, OTHERS.encode(), "/café".encode(), END, b""])
    at = "!/café"
    for line in (at, f"{at}/**", f"{at}/local", f"{at}/src/app", "!/cafe\u0301", "!/", "!café", "!local"):
        path.write_bytes(f"{line}\n".encode() + whole)
        refused = lab.start("--kind", "investigate")
        assert refused.returncode == 1 and "into the sync, as Syncthing's first matching" in refused.stderr
        assert refused.stderr.endswith(f"The line: {line}\n")
    assert sorted((lab.root / "local" / "worktrees").iterdir()) == made
    for block in (whole, written):
        path.write_bytes("!/café/notes\n!/linked\n".encode() + block)
        lab.started("--kind", "investigate")
    made = sorted((lab.root / "local" / "worktrees").iterdir())
    path.write_bytes(written)
    if os.geteuid():  # a folder above it that steward cannot list, where its project.toml may list more now
        projects.chmod(0o311)
        refused = lab.start("--kind", "investigate")
        projects.chmod(0o755)
        assert refused.returncode == 1 and f"steward cannot look at {projects} (" in refused.stderr
    assert sorted((lab.root / "local" / "worktrees").iterdir()) == made


def test_a_gate_checks_out_exactly_its_head_and_refuses_any_other(lab):
    head = git("rev-parse", "feature", cwd=lab.seed)
    no_head = lab.start("--kind", "gate", "--pr", "7")
    assert no_head.returncode == 2 and lab.events() == []

    stale = git("rev-parse", "main", cwd=lab.seed)
    wrong = lab.start("--kind", "gate", "--pr", "7", "--head", stale)
    assert wrong.returncode == 1 and head in wrong.stderr
    (refused,) = lab.events()
    assert refused["kind"] == "lane.refused" and refused["subject"].startswith("lane:lane_")

    lane = lab.started("--kind", "gate", "--pr", "7", "--head", head)
    assert git("rev-parse", "HEAD", cwd=worktree_of(lab, lane)) == head
    assert lanerecord.owned(lab.root, lane)["pr"] == 7  # the PR `gate record` lets it record on
    # The gate gets the gate skill in its brief, and the Skill tool `/code-review` runs through.
    call = lab.wait(lambda: lab.call(1), what="the gate's agent", lane=lane)
    assert skill("steward-lane") in call["stdin"] and skill("steward-gate") in call["stdin"]
    assert "Skill" in call["argv"][call["argv"].index("--allowedTools") + 1].split(",")


A, B, C, D = ("a" * 40, "b" * 40, "c" * 40, "d" * 40)
THREE = ((A, "review", False), (B, "recorded", False), (C, "review", False))
# The gate verdicts on PR #7, one a minute in turn, each (head, where it is, CLEAN), on GitHub as a review or
# recorded by `steward gate record`; a lane on the PR that reported done, if one did, as (its kind, the
# minute it started, the minute it reported done), each half a minute in; and whether a gate may then start.
BREAKER = {
    "changes requested on three heads in a row": (THREE, None, False),
    "an audit after them": (THREE, ("investigate", 3, 3), True),
    "an audit before them": (THREE, ("investigate", 0, 0), False),
    "an audit started before them and done after": (THREE, ("investigate", 0, 3), False),
    "an author round after them": (THREE, ("author", 3, 3), False),
    "a CLEAN between them": (((A, "review", False), (B, "recorded", True), (C, "review", False)), None, True),
    "two verdicts on one head count as its one round": (
        ((A, "review", False), (A, "recorded", False), (B, "review", False)),
        None,
        True,
    ),
}
BREAKER_REFUSED = (
    "steward lane start: refused: the last 3 gated heads of PR #7 each got CHANGES REQUESTED, and no audit "
    "of the whole PR started since has reported done. Start that audit first (`steward lane start --kind "
    "investigate --pr 7 --spec <brief>`), fix what it lists in one round, then gate that head\n"
)


def gated(lab, verdicts):
    """The gate verdicts `verdicts` (as `BREAKER` holds them) on PR #7, one a minute in turn."""
    reviews = []
    for minute, (head, where, clean) in enumerate(verdicts, 1):
        at = f"2026-01-01T00:{minute:02d}:00Z"
        if where == "review":
            said = f"Gate verdict for {head}: {'CLEAN' if clean else 'CHANGES REQUESTED'}\n\n## REAL"
            author = {"user": {"login": "steward-bot"}, "commit_id": head, "state": "COMMENTED"}
            reviews.append({**author, "submitted_at": at, "body": said})
        else:
            data = {
                "repo": "app",
                "pr": 7,
                "head": head,
                "verdict": "clean" if clean else "changes-requested",
            }
            clock = {**os.environ, "STEWARD_CLOCK": at}
            events.append(lab.root, "gate.recorded", actor="root", subject="pr:7", data=data, environ=clock)
    lab.reviews.write_text(json.dumps(reviews))


def gate_on_pr_7(lab):
    return lab.start("--kind", "gate", "--pr", "7", "--head", git("rev-parse", "feature", cwd=lab.seed))


@pytest.mark.parametrize("case", BREAKER)
def test_a_gate_waits_for_an_audit_after_three_rounds_in_a_row_with_changes_requested(lab, case):
    verdicts, lane, starts = BREAKER[case]
    gated(lab, verdicts)
    if lane is not None:
        kind, started, done = lane
        lane = {"kind": kind, "repo": "app", "pr": 7, "backend": "plain"}
        for event, data, by, minute in (
            ("lane.started", lane, "root", started),
            ("lane.done", {"outcome": "succeeded"}, "lane:lane_1", done),
        ):
            clock = {**os.environ, "STEWARD_CLOCK": f"2026-01-01T00:{minute:02d}:30Z"}
            lanes.append(lab.root, "lane_1", event, data, clock, by=by)
    gate = gate_on_pr_7(lab)
    if starts:
        assert gate.returncode == 0, gate.stderr
    else:
        assert (gate.returncode, gate.stderr) == (1, BREAKER_REFUSED)


def test_a_verdict_or_an_audit_whose_time_cannot_be_read_places_nothing(lab):
    # A synced line's time is foreign input (#452): were these placed, D's CLEAN or the audit would let the
    # gate start; read as times, they would stop every gate on the PR.
    gated(lab, THREE)
    clean = {"repo": "app", "pr": 7, "head": D, "verdict": "clean"}
    forge(lab.root, "gate.recorded", ("not a time", clean), ("2026-01-01T00:05:00", clean))
    audit = {"kind": "investigate", "repo": "app", "pr": 7, "backend": "plain"}
    forge(lab.root, "lane.started", ("2026-01-01T00:05:00", audit))
    lanes.append(lab.root, "lane_1", "lane.done", {"outcome": "succeeded"}, os.environ, by="lane:lane_1")
    gate = gate_on_pr_7(lab)
    assert (gate.returncode, gate.stderr) == (1, BREAKER_REFUSED)


def test_a_source_whose_git_directory_is_not_utf8_starts_abandons_and_retires(lab, monkeypatch):
    # Its worktree's git directory, as git names it, holds a surrogate escape, which the launch record keeps
    # and reads back, so the owner's commands act on the lane. A --model not UTF-8, which goes into the
    # lane.started event, refuses before the lane id; a record main df12ec1 wrote with one still retires, as
    # does one whose argv holds a NUL from project.toml, which a start now refuses in one line.
    needs("names of any bytes", lab.tmp)
    lab.configure(backend="plain")
    shutil.rmtree(lab.source)
    byte = os.fsdecode(b"\xff")
    (lab.tmp / byte).mkdir()
    apart = f"--separate-git-dir={lab.tmp / byte / 'app-git'}"
    git("clone", "--quiet", apart, f"file://{lab.origin}", str(lab.source), cwd=lab.tmp)
    git("remote", "set-url", "origin", "https://github.com/kulmin/app.git", cwd=lab.source)
    lane = lab.started("--kind", "author")
    assert f"/{byte}/app-git/worktrees/" in lanerecord.record(lab.root, lane)["gitdir"]
    lab.wait_kind(lane, "lane.exited")
    retired = steward("lane", "retire", lane, cwd=lab.root)
    assert retired.returncode == 0, retired.stderr
    assert not Path(worktree_of(lab, lane)).exists()
    model = lab.start("--kind", "author", "--model", byte)
    assert model.returncode == 2 and "--model \\xff is not UTF-8" in model.stderr
    assert list(lanerecord.records(lab.root)) == [lane]
    main = lab.started("--kind", "author")
    lab.wait_kind(main, "lane.exited")
    written = lanerecord.record_path(lab.root, main)
    found = json.loads(written.read_text())
    found |= {"model": byte, "effort": byte, "argv": [*found["argv"], "--x\0"]}
    written.write_text(json.dumps(found))
    retired = steward("lane", "retire", main, cwd=lab.root)
    assert retired.returncode == 0, retired.stderr
    assert not Path(worktree_of(lab, main)).exists()
    toml = lab.root / "project.toml"
    toml.write_text(toml.read_text().replace("claude_args = []", 'claude_args = ["--x\\u0000"]'))
    nul = lab.start("--kind", "author")
    assert nul.returncode == 1 and "argv holds a NUL" in nul.stderr and len(nul.stderr.splitlines()) == 1
    toml.write_text(toml.read_text().replace('claude_args = ["--x\\u0000"]', "claude_args = []"))
    monkeypatch.setenv("STEWARD_TMUX", write_script(lab.bin / "tmux-fails", "exit 1").name)
    assert lab.start("--kind", "author").returncode == 1
    for record in lanerecord.records(lab.root).values():
        assert record["retired"] and not Path(record["worktree"]).exists()
