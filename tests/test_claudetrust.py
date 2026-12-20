"""An Orca lane's worktree recorded trusted in Claude's config (`claudedialogs.trust`), under Claude's own
lock, the rest of the file as Claude wrote it, and a config steward cannot read left as it was."""

import contextlib
import json
import os
import re
import time
import types
from pathlib import Path

import orcafixtures
import pytest
from lanefixtures import CLAUDE_CONFIG, DEEP, claude_config, data_of
from orcafixtures import commands

from steward import claudedialogs, dispatch, refusals

# The fixtures of the Orca lane tests
lab = orcafixtures.lab


def test_a_claude_lane_s_worktree_is_recorded_trusted_in_claude_s_config_and_nothing_else_changes(lab):
    # Claude reads no trust of the project root's for a lane's worktree, its own git root, so steward records
    # that worktree trusted before the launch, as Orca does for every agent it launches: that one record,
    # under Claude's own lock, the rest of the file as Claude wrote it, byte for byte, and its mode kept.
    config = Path(os.environ["HOME"]) / ".claude.json"
    config.chmod(0o600)
    lab.set_behaviour("exec sleep 60")
    lanes_ = [lab.started("--kind", "author") for _ in range(2)]
    trees = [data_of(lab, lane, "lane.started")["worktree"] for lane in lanes_]
    trusted = {tree: {"hasTrustDialogAccepted": True} for tree in trees}
    expected = {**CLAUDE_CONFIG, "projects": {**CLAUDE_CONFIG["projects"], **trusted}}
    assert config.read_text() == claude_config(expected)
    assert config.stat().st_mode & 0o777 == 0o600 and not Path(f"{config}.lock").exists()


@pytest.mark.parametrize(
    "writer, taken",
    [("live, done at 15 s", 15.0), ("dead at 0 s", 10.0), ("live past the bound", None)],
)
def test_claude_s_config_lock_is_taken_by_claude_s_own_rule(lab, monkeypatch, writer, taken):
    # Steward takes Claude's config lock as Claude does (#564): a writer that keeps its lock fresh, touching
    # it every 5 s as Claude's do, is waited for up to the longest a Claude save waits, TRUST_WAIT, and a
    # dead writer's lock, its mtime 10 s old (CLAUDE_STALE), is removed and taken. A fresh lock past the bound
    # refuses by name, the config unchanged and the lock left to its writer. Time is faked.
    config = Path(os.environ["HOME"]) / ".claude.json"
    lock, before = Path(f"{config}.lock"), config.read_bytes()
    clock = {"now": 0.0, "base": time.time()}

    def sleep(seconds):
        clock["now"] += seconds
        assert clock["now"] < 60, "waited past any bound"
        stamp = clock["base"] + clock["now"]
        if writer == "live, done at 15 s" and clock["now"] >= 15:
            with contextlib.suppress(FileNotFoundError):
                lock.rmdir()
        elif writer != "dead at 0 s" and lock.exists() and stamp - lock.stat().st_mtime >= 5:
            os.utime(lock, (stamp, stamp))

    fake = types.SimpleNamespace(
        monotonic=lambda: clock["now"], time=lambda: clock["base"] + clock["now"], sleep=sleep
    )
    monkeypatch.setattr(claudedialogs, "time", fake)
    lock.mkdir()
    os.utime(lock, (clock["base"], clock["base"]))
    tree, refusal = lab.tmp / "tree", f"{re.escape(str(lock))} stayed held, and fresh, for 20.4 s"
    if taken is None:
        with pytest.raises(refusals.Refused, match=refusal):
            claudedialogs.trust(os.environ, tree)
        assert config.read_bytes() == before and lock.is_dir() and 20.4 < clock["now"] <= 20.5
        return
    claudedialogs.trust(os.environ, tree)
    assert taken < clock["now"] <= taken + 0.1
    assert json.loads(config.read_text())["projects"][str(tree)] == {"hasTrustDialogAccepted": True}
    assert not lock.exists()


@pytest.mark.parametrize(
    "case",
    [
        "it is no JSON",
        "it holds NaN",
        "it is UTF-16LE",
        "it is nested too deep",
        "it holds no projects object",
    ],
)
def test_a_claude_config_steward_cannot_read_refuses_and_is_left_as_it_was(lab, case):
    # Steward writes Claude's config only from a config it read whole: one its reader finds no value in, or
    # no object of projects, refuses by name, unchanged. A start refused so has opened no terminal and leaves
    # nothing.
    config = Path(os.environ["HOME"]) / ".claude.json"
    held = {
        "it is no JSON": '{"numStartups": 7,',
        "it holds NaN": '{"numStartups": NaN, "projects": {}}',  # Python's json takes it, Claude does not
        # Python's json takes it, while Claude 2.1.346 stops at its "Configuration error" dialog
        "it is UTF-16LE": b"\xff\xfe" + '{"projects": {}}'.encode("utf-16-le"),
        "it is nested too deep": f'{{"projects": {{}}, "x": {DEEP}}}',  # steward's reader refuses it by name
        "it holds no projects object": '{"projects": []}',
    }[case]
    config.write_bytes(held if isinstance(held, bytes) else held.encode())
    before = config.read_bytes()
    with pytest.raises(refusals.Refused, match=re.escape(f"Claude's config {config}, as Claude would show")):
        claudedialogs.trust(os.environ, lab.tmp / "tree")
    assert config.read_bytes() == before
    if case == "it is no JSON":  # where Claude stops at its "Configuration error" dialog: refused at once
        refused = lab.start("--kind", "author")
        assert refused.returncode == 1, refused.stderr
        assert (
            f'"Configuration error" dialog, which no one answers there: {config} does not parse as JSON'
            in (refused.stderr)
        )
        assert "terminal create" not in commands(lab) and not dispatch.worktrees_dir(lab.root).exists()
        assert config.read_bytes() == before


@pytest.mark.parametrize(
    "held, read",
    [("1e999", None), ("-1e999", None), ("1" * 5000, None), ('"\\ud800"', "\ud800")],
    ids=["1e999", "-1e999", "an integer of 5000 digits", "a lone surrogate escape"],
)
def test_whatever_claude_read_in_its_config_before_trust_it_reads_after_with_only_the_record_added(
    lab, held, read
):
    # Trust writes Claude's config as Claude 2.1.346's own save does (#578): a number past a double's range,
    # which Claude reads as Infinity, as the null its save writes, never `Infinity`, at which Claude stops at
    # its "Configuration error" dialog on every start; a lone surrogate as its escape, never refused.
    config, tree = Path(os.environ["HOME"]) / ".claude.json", lab.tmp / "tree"
    config.write_text(f'{{"x": {held}, "projects": {{}}}}')
    claudedialogs.trust(os.environ, tree)
    written = json.loads(config.read_text(), parse_constant=lambda constant: pytest.fail(f"{constant} kept"))
    trusted = {key: {"hasTrustDialogAccepted": True} for key in (str(tree), os.path.realpath(tree))}
    assert written == {"x": read, "projects": trusted}


def test_a_folder_whose_path_is_not_utf8_is_refused_by_name_and_claude_s_config_is_left_as_it_was(lab):
    # Python reads a byte of a path that is not UTF-8 as a surrogate (0xE9 as U+DCE9), by which Claude keys no
    # folder: a record under it would trust no folder Claude sees, and the lane would wait at the trust
    # dialog. So trust refuses by name at once, and writes nothing.
    config = Path(os.environ["HOME"]) / ".claude.json"
    before = config.read_bytes()
    with pytest.raises(refusals.Refused, match=f"{re.escape(str(config))}, .* its path is not UTF-8"):
        claudedialogs.trust(os.environ, Path(os.fsdecode(os.fsencode(lab.tmp) + b"/caf\xe9/tree")))
    assert config.read_bytes() == before
