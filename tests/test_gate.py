"""`steward gate record|show` against a fake gh and a local origin (`prfixtures`): the verdicts `pr ready`
counts, the latest of each source on the head, and who may record one."""

import contextlib
import json
import re

import prfixtures
import pytest
from helpers import steward
from lanefixtures import git
from prfixtures import NO_VERDICT, commit, ready, review
from rootfixtures import old_host_id

from steward import blobs, cache, lanerecord

# The fixtures of the PR tests
lab = prfixtures.lab


def gate_lane(lab, kind="gate", pr=7, head=None):
    """A live lane of `kind` on PR #`pr` that checked out `head` (the PR's head), as `lane start` records it
    on this host."""
    lane = f"lane_{kind}_{pr}"
    launch = {"backend": "plain", "kind": kind, "repo": "app", "pr": pr, "checked_out": head or lab.head}
    lanerecord.write_record(lab.root, lane, launch)
    return lane


def record(lab, verdict, head=None, lane=None, clock=None):
    """`gate record` on PR #7 at `head` (the PR's head), by `lane`, or by root when it is None, with the wall
    clock at `clock` when one is given."""
    lab.gh.write_text(json.dumps(lab.served))
    head = head or lab.head
    argv = ("gate", "record", "7", "--head", head, "--verdict", verdict, "--body-file", "-")
    env = {"STEWARD_LANE": lane} if lane else {}
    env |= {"STEWARD_CLOCK": clock} if clock else {}
    return steward(*argv, cwd=lab.root, env=env, stdin=f"Gate verdict for {head}\n\n## REAL\nNone.\n")


# The gate's reviews on the head, the verdict the gate lane records, and what `pr ready` then prints: each
# source's latest verdict counts, and every one there must be CLEAN.
LATEST = {
    "a recorded verdict alone": ((), "clean", "READY by `steward gate record`"),
    "both sources CLEAN": (("CLEAN",), "clean", "READY by a GitHub review and `steward gate record`"),
    "a recorded verdict beside GitHub's CLEAN": (
        ("CLEAN",),
        "changes-requested",
        "the last gate verdict on the head, by `steward gate record`, is not CLEAN. "
        "It reads: changes-requested",
    ),
    "GitHub's verdict beside a recorded CLEAN": (
        ("CHANGES REQUESTED",),
        "clean",
        "the last gate verdict on the head, by a GitHub review, is not CLEAN. "
        "It reads: Gate verdict for {head}: CHANGES REQUESTED",
    ),
}


@pytest.mark.parametrize("case", LATEST)
def test_the_latest_gate_verdict_on_the_head_counts_on_github_or_recorded(lab, case):
    reviews, verdict, expected = LATEST[case]
    lab.served["reviews"] = [[review(said, lab.head) for said in reviews]]
    recorded = record(lab, verdict, lane=gate_lane(lab))
    assert recorded.returncode == 0, recorded.stderr
    steward("now", cwd=lab.root)  # any command between refreshes the cache, which projects the verdict then
    result = ready(lab)
    base = git("rev-parse", "main", cwd=lab.seed)
    if expected.startswith("READY by "):
        line = f"READY: PR #7 at {lab.head}, gated CLEAN {expected[6:]}, its base at {base}. The base: main\n"
    else:
        line = f"BLOCKED: PR #7 at {lab.head}: {expected.format(head=lab.head)}\n"
    assert result.stdout == line, result.stdout + result.stderr


def test_recorded_verdicts_count_in_the_logs_order_whatever_the_wall_clock_says(lab):
    lab.served["reviews"] = [[]]
    assert record(lab, "changes-requested", clock="2026-11-05T12:00:00Z").returncode == 0
    assert (
        record(lab, "clean", clock="2026-11-05T11:58:00Z").returncode == 0
    )  # a clock behind, or stepped back
    result = ready(lab)
    assert result.stdout.startswith(f"READY: PR #7 at {lab.head}, gated CLEAN by `steward gate record`, ")
    shown = steward("gate", "show", "7", cwd=lab.root).stdout.splitlines()
    assert [line.split()[-1] for line in shown] == [f"{lab.head}:", "clean", "changes-requested"]


def test_a_gate_lane_records_as_itself_and_makes_no_host_id(lab):
    # The actor decides whether a write may make the host id (#400), so a lane's verdict logged as root would.
    host_id = lab.root / "local" / "host-id"
    host_id.unlink()
    old_host_id()
    assert record(lab, "clean", lane=gate_lane(lab)).returncode == 0
    with contextlib.closing(cache.refresh(lab.root)) as connection:
        [recorded] = cache.query(connection, kind="gate.recorded")
    assert (recorded["actor"], host_id.exists()) == ("lane:lane_gate_7", False)


def test_a_verdict_recorded_on_an_earlier_head_does_not_count(lab):
    assert record(lab, "clean").returncode == 0
    commit(lab, "feature", "mv", "README", "README.md")
    lab.served["reviews"] = [[]]
    result = ready(lab)
    assert (result.returncode, result.stdout) == (1, f"BLOCKED: PR #7 at {lab.head}: {NO_VERDICT}\n")


def test_gate_show_lists_the_recorded_verdicts_per_head_newest_first(lab):
    earlier = lab.head
    assert record(lab, "changes-requested").returncode == 0
    commit(lab, "feature", "mv", "README", "README.md")
    assert record(lab, "changes-requested", lane=gate_lane(lab)).returncode == 0
    assert record(lab, "clean").returncode == 0
    body = f"Gate verdict for {earlier}\n\n## REAL\nNone.\n".encode()
    blobs.path(lab.root, blobs.ref(body).removeprefix(blobs.PREFIX)).unlink()  # it has not synced here yet
    shown = steward("gate", "show", "7", "--body", cwd=lab.root)
    lines = [
        re.sub(r"\d\d\d\d-\d\d-\d\d \d\d:\d\d:\d\d", "<time>", line) for line in shown.stdout.splitlines()
    ]
    assert lines == [
        f"{lab.head}:",
        "  <time>  root  clean",
        f"    Gate verdict for {lab.head}",
        "",
        "    ## REAL",
        "    None.",
        "  <time>  lane_gate_7  changes-requested",
        f"    Gate verdict for {lab.head}",
        "",
        "    ## REAL",
        "    None.",
        f"{earlier}:",
        "  <time>  root  changes-requested",
        "    (its text is in a blob not readable here yet)",
    ], shown.stderr


REFUSED = {
    "an author lane on the PR": (
        {"lane": "author"},
        "the caller is lane_author_7 (STEWARD_LANE=lane_author_7)",
    ),
    "a gate lane on another PR": (
        {"lane": "gate", "pr": 8},
        "the caller is lane_gate_8 (STEWARD_LANE=lane_gate_8)",
    ),
    "a gate lane on another head": (
        {"lane": "gate", "checked_out": "c" * 40},
        "the caller is lane_gate_7 (STEWARD_LANE=lane_gate_7)",
    ),
    "a head that is not the PR's": (
        {"head": "c" * 40},
        f"--head is not PR #7's head on GitHub, so nothing is recorded. --head: {'c' * 40}. The PR's head: ",
    ),
}


@pytest.mark.parametrize("case", REFUSED)
def test_gate_record_refuses_a_caller_but_the_prs_gate_and_root_and_a_head_but_its_own(lab, case):
    caller, refusal = REFUSED[case]
    lane = (
        gate_lane(lab, caller["lane"], caller.get("pr", 7), caller.get("checked_out"))
        if "lane" in caller
        else None
    )
    result = record(lab, "clean", head=caller.get("head"), lane=lane)
    assert result.returncode == 1 and refusal in result.stderr, result.stderr
    assert steward("gate", "show", "7", cwd=lab.root).stdout == ""
