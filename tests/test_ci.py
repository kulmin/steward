"""CI on a head by `ci`'s one rule, the named checks or else every check seen settled; `pr ready`, reading
GitHub, and `pr wait`, reading the github watcher's mirror, judge it alike, and `pr wait` trusts only a fresh
mirror of the head."""

import contextlib
import datetime
import json
import os

import prfixtures
import pytest
from helpers import steward
from prfixtures import OLD, RUNNING, check, github_runs, pull, ready

from steward import ci, config, githubwatch

# The fixtures of the PR tests
lab = prfixtures.lab
unlimited = prfixtures.unlimited


T0 = "2026-11-06T12:00:00Z"


def at(seconds):
    """`seconds` before T0, as GitHub writes a time."""
    moment = datetime.datetime.fromisoformat(T0) - datetime.timedelta(seconds=seconds)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def seen(name, state="success", seconds=600, app="github-actions"):
    done = None if state in RUNNING else at(seconds)
    made = {"name": name, "source": app and f"app {app}", "app": app}
    return made | {"state": state, "started": done, "at": done}


# Each row: the checks the repo names, the checks on the head, and how CI on it reads at T0; then the repo's
# `checks_app`, when it sets one.
RULES = {
    "a named check not seen yet": (("test", "build"), [seen("test")], "pending", "build (not seen)"),
    "every named check passed, another still running": (
        ("test", "build"),
        [seen("test"), seen("build"), seen("lint", "in_progress")],
        "passed",
        None,
    ),
    "a check no list names failed": (
        ("test",),
        [seen("test"), seen("lint", "failure")],
        "failed",
        "lint (failure)",
    ),
    "checks no list names failed, made by another app and as a status, with an app set": (
        ("test",),
        [seen("test"), seen("sonar", "failure", app="sonar"), seen("deploy", "failure", app=None)],
        "failed",
        "sonar (failure), deploy (failure)",
        "github-actions",
    ),
    "no list, within the settle window": ((), [seen("test", seconds=30)], "pending", "checks_settle"),
    "no list, past the settle window": ((), [seen("test", seconds=61)], "passed", None),
    "no list, a late check appeared": (
        (),
        [seen("test", seconds=120), seen("late", "queued")],
        "pending",
        "late (queued)",
    ),
    "no list, the late check completed within the window": (
        (),
        [seen("test", seconds=120), seen("late", seconds=10)],
        "pending",
        "checks_settle",
    ),
    "no list, no check yet": ((), [], "pending", "no CI check has run on the head"),
}


@pytest.mark.parametrize("case", RULES)
def test_ci_passes_by_the_named_checks_or_once_every_check_seen_has_settled(case):
    named, checks, state, why, *app = RULES[case]
    repo = config.Repo(
        "app", "kulmin/app", "primary", "main", "", True, named, checks_app="".join(app), checks_settle=60
    )
    judged, said = ci.judge(checks, repo, datetime.datetime.fromisoformat(T0).timestamp())
    assert judged == state and (why is None) == (said == ()), said
    assert why is None or why in "".join(said), said


LATER = "2026-01-02T00:00:00Z"  # a re-run's start, after OLD and long before the window ends
FAILED = "CI has not passed on the head. The checks: {} (failure)"
NAMED = 'checks = ["test"]\n'
BY_ACTIONS = NAMED + 'checks_app = "github-actions"\n'
ELSEWHERE = "CI has not passed on the head. The checks: test (not seen from github-actions, only from {})"
DISPATCHED = ("test", "success", OLD, 2, 2, "workflow_dispatch")
# The checks on the head, each as `check` takes it, what both commands then say of CI at T0, and `pr wait`'s
# exit code; then what project.toml says of the repo's checks, when it does.
AGREED = {
    "passed": ([("test",)], "READY", 0),
    "failed": ([("test", "failure")], FAILED.format("test"), 4),
    "running": (
        [("test", "in_progress")],
        "CI has not passed on the head. The checks: test (in_progress)",
        8,
    ),
    "settling": ([("test", "success", at(10))], "checks_settle", 8),
    "a failed namesake in another workflow": (
        [("build", "failure", OLD, 1, 1), ("build", "success", LATER, 2, 2)],
        FAILED.format("build"),
        4,
    ),
    "a failed run, then the same workflow run again in a new suite, as a reopened PR's": (
        [("build", "failure", OLD, 1, 1), ("build", "success", LATER, 1, 2)],
        "READY",
        0,
    ),
    "a failed push run, then a pull_request run of the same workflow": (
        [("build", "failure", OLD, 1, 1, "push"), ("build", "success", LATER, 1, 2)],
        FAILED.format("build"),
        4,
    ),
    "a failed run of one app, then a namesake of another, neither an Actions run": (
        [("lint", "failure", OLD, None, 1, "", 1), ("lint", "success", LATER, None, 2, "", 2)],
        FAILED.format("lint"),
        4,
    ),
    "a passing status, listed before an older failed status of another context": (
        [("preview", "success", LATER, None, 1, "", None), ("deploy", "failure", OLD, None, 1, "", None)],
        FAILED.format("deploy"),
        4,
    ),
    "a re-run, listed before the attempt it supersedes": (
        [("build", "success", LATER), ("build", "failure", OLD)],
        "READY",
        0,
    ),
    "a failure past the first 100 checks": (
        [*((f"test{each}",) for each in range(100)), ("late", "failure")],
        FAILED.format("late"),
        4,
    ),
    "a status under a named check's name, with no app set": (
        [("test", "success", OLD, None, 1, "", None)],
        "READY",
        0,
        NAMED,
    ),
    "the app's run of a named check": ([("test",)], "READY", 0, BY_ACTIONS),
    "a status in place of the app's run": (
        [("test", "success", OLD, None, 1, "", None)],
        ELSEWHERE.format("a commit status"),
        8,
        BY_ACTIONS,
    ),
    "another app's run in place of the app's": (
        [("test", "success", OLD, None, 1, "", 2)],
        ELSEWHERE.format("app-2"),
        8,
        BY_ACTIONS,
    ),
    "a failed status and another app's failed run beside the app's run": (
        [("test",), ("test", "failure", OLD, None, 1, "", None), ("test", "failure", OLD, None, 2, "", 2)],
        "READY",
        0,
        BY_ACTIONS,
    ),
    # The rollup leaves these runs' checks out
    "a named check of a dispatched run passed": ([("lint",), DISPATCHED], "READY", 0, BY_ACTIONS),
    "a named check of a dispatched run failed": (
        [("lint",), ("test", "failure", *DISPATCHED[2:])],
        FAILED.format("test"),
        4,
        BY_ACTIONS,
    ),
    "a named check of a dispatched run still runs": (
        [("lint",), ("test", "in_progress", *DISPATCHED[2:])],
        "CI has not passed on the head. The checks: test (in_progress)",
        8,
        BY_ACTIONS,
    ),
    "a named check of a dispatched run has not started": (
        [("lint",), ("prepare", "in_progress", *DISPATCHED[2:])],
        "CI has not passed on the head. The checks: test (not seen)",
        8,
        BY_ACTIONS,
    ),
    "only a dispatched run, no list": ([DISPATCHED], "READY", 0),
    "a dispatched run within the settle window, no list": (
        [("lint",), ("test", "success", at(10), *DISPATCHED[3:])],
        "checks_settle",
        8,
    ),
    "a check no list names of a run GitHub started itself failed": (
        [("test",), ("review", "failure", OLD, 2, 2, "dynamic")],
        FAILED.format("review"),
        4,
        NAMED,
    ),
    "a failed dispatched run, then the workflow dispatched again": (
        [("test", "failure", *DISPATCHED[2:]), ("test", "success", LATER, 2, 3, "workflow_dispatch")],
        "READY",
        0,
        NAMED,
    ),
    "a failure past the first 100 checks of a dispatched run": (
        [*((f"test{each}", *DISPATCHED[1:]) for each in range(100)), ("late", "failure", *DISPATCHED[2:])],
        FAILED.format("late"),
        4,
    ),
    "a failure past the first 100 dispatched runs": (
        [
            *((f"test{n}", "success", OLD, n, n, "workflow_dispatch") for n in range(1, 101)),
            ("late", "failure", OLD, 101, 101, "workflow_dispatch"),
        ],
        FAILED.format("late"),
        4,
    ),
    "a dispatched run behind 100 later check suites": (
        [("test", "failure", *DISPATCHED[2:]), *((f"lint{n}", "success", OLD, n, n) for n in range(3, 103))],
        FAILED.format("test"),
        4,
    ),
    "the app's failed run beside a passing status": (
        [("test", "failure"), ("test", "success", LATER, None, 1, "", None)],
        FAILED.format("test"),
        4,
        BY_ACTIONS,
    ),
}


@pytest.mark.parametrize("case", AGREED)
def test_pr_ready_and_pr_wait_judge_ci_alike_from_github_and_from_the_cache(lab, case):
    specs, said, code, *named = AGREED[case]
    toml = lab.root / "project.toml"
    watched = "".join(['slug = "kulmin/app"\nwatch = true\n', *named])
    toml.write_text(toml.read_text().replace('slug = "kulmin/app"\n', watched))
    env = {"STEWARD_CLOCK": T0}
    lab.served["pulls"] = [pull(lab.head, *(check(*spec) for spec in specs))]
    direct = ready(lab, env)
    assert said in direct.stdout and direct.stdout.startswith("READY") == (code == 0), (
        direct.stdout + direct.stderr
    )
    githubwatch._tick(lab.root, {**os.environ, **env}, 10.0)
    with github_runs(lab.root):
        waited = steward("pr", "wait", "7", "--head", lab.head, "--timeout", "1s", cwd=lab.root, env=env)
    assert waited.returncode == code, waited.stdout + waited.stderr


# Each row: how the mirror stands beside GitHub, where `test` failed on the head: the head the watcher saw
# `test` pass on and when that check ran, the watcher's interval, the seconds after T0 both commands read at,
# whether the repo stays watched and whether the watcher runs; then `pr wait`'s exit code. `pr ready` blocks
# on GitHub's failed `test` in every row: the mirror is in the cache, which a lane may write (#450).
TRUSTED = {
    "a fresh snapshot of the head, as a lane may forge it": (None, OLD, 10, 0, True, True, 0),
    "a stale snapshot": (None, OLD, 10, 30, True, True, 8),
    "a snapshot within its settle window": (None, at(1), 60, 60, True, True, 8),
    "an unwatched repo": (None, OLD, 10, 0, False, True, 1),
    "no watcher": (None, OLD, 10, 0, True, False, 1),
    "an older head": ("c" * 40, OLD, 10, 0, True, True, 8),
}


@pytest.mark.parametrize("case", TRUSTED)
def test_pr_ready_reads_ci_from_github_and_pr_wait_trusts_only_a_fresh_mirror_of_the_head(lab, case):
    head, ran, interval, later, stays, runs, code = TRUSTED[case]
    toml = lab.root / "project.toml"
    watched = toml.read_text().replace('slug = "kulmin/app"\n', 'slug = "kulmin/app"\nwatch = true\n')
    toml.write_text(watched)
    lab.served["pulls"] = [pull(head or lab.head, check("test", at=ran))]
    lab.gh.write_text(json.dumps(lab.served))
    githubwatch._tick(lab.root, {**os.environ, "STEWARD_CLOCK": T0}, interval)
    lab.served["pulls"] = [pull(lab.head, check("test", "failure"))]
    if not stays:
        toml.write_text(watched.replace("watch = true\n", ""))
    env = {"STEWARD_CLOCK": at(-later)}
    with github_runs(lab.root) if runs else contextlib.nullcontext():
        result = ready(lab, env)
        waited = steward("pr", "wait", "7", "--head", lab.head, "--timeout", "1s", cwd=lab.root, env=env)
    assert result.stdout == f"BLOCKED: PR #7 at {lab.head}: {FAILED.format('test')}\n", (
        result.stdout + result.stderr
    )
    assert waited.returncode == code, waited.stdout + waited.stderr
