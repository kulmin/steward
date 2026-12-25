"""CI on a head, by the one expected-checks rule (DESIGN §2) that the github watcher, `steward now`, `pr wait`
and `pr ready` all judge it by (`judge`), and where a check comes from, half of its identity (`source`)."""

from __future__ import annotations

import datetime

from steward import config
from steward.refusals import Marked, Written

PASSED = {"success", "neutral", "skipped"}  # the conclusions of a check run that let a PR merge
# The states of a check, a check run's or a commit status's, that has not concluded yet.
WAITING = {"queued", "in_progress", "pending", "waiting", "requested", "expected"}


def judge(checks: list[dict], repo: config.Repo, now: float) -> tuple[str, tuple[str, ...]]:
    """CI on a head by the expected-checks rule (DESIGN §2), from its checks as {name, source, app, state,
    started, at}, of which only the latest attempt of each check counts, a check being its name and source
    (`source`), a key at least as fine as `gh pr checks`'s, which takes a workflow by its name and reads no
    app, so it never merges two checks gh keeps apart: an attempt drops only for one of the same check that
    started later or has not started yet. `failed` once a check completed otherwise than PASSED; `passed`
    once every check `repo` names completed in PASSED, or, when it names none, once every check seen did and
    none appeared or completed (`at`, GitHub's time) within the last `checks_settle` seconds before `now`;
    else `pending`. With `checks_app`, a commit status or another app's run under a name in `checks` is as if
    it were not there.
    With what keeps it from passing, as `pr ready` says it."""
    others: dict[str, set[str]] = {}  # who else made a check `repo` names, by its name
    if repo.checks_app:
        for check in checks:
            if check["name"] in repo.checks and check["app"] != repo.checks_app:
                maker = "a commit status" if check["source"] is None else check["app"] or "an unnamed app"
                others.setdefault(check["name"], set()).add(maker)
        checks = [each for each in checks if each["name"] not in others or each["app"] == repo.checks_app]
    # GitHub's times, in the one form that sorts as the time does; "~" sorts after every one of them.
    started = [((check["name"], check["source"]), check["started"] or "~") for check in checks]
    newest: dict[tuple, str] = {}
    for key, at in started:
        newest[key] = max(newest.get(key, ""), at)
    latest = [check for check, (key, at) in zip(checks, started, strict=True) if at == newest[key]]
    failed = [(check["name"], check["state"]) for check in latest if check["state"] not in PASSED | WAITING]
    if repo.checks:
        named = [(check["name"], check["state"]) for check in latest if check["name"] in repo.checks]
        only = {
            name: f" from {repo.checks_app}, only from {' and '.join(sorted(others[name]))}"
            for name in others
        }
        missing = [name for name in repo.checks if name not in {each for each, _ in named}]
        unseen = [(name, f"not seen{only.get(name, '')}") for name in missing]
        waiting = [(name, state) for name, state in named if state in WAITING] + unseen
    else:
        waiting = [(check["name"], check["state"]) for check in latest if check["state"] in WAITING]
    if blocking := failed + waiting:
        listed = ", ".join(f"{name} ({state})" for name, state in blocking)
        said = Marked(("CI has not passed on the head",)).marked("The checks", Written(listed))
        return ("failed" if failed else "pending"), said
    if not latest:
        return "pending", ("no CI check has run on the head",)
    times = [datetime.datetime.fromisoformat(check["at"]).timestamp() for check in latest if check["at"]]
    if not repo.checks and times and now - max(times) < repo.checks_settle:
        settling = f"a check appeared or completed on the head within its last {repo.checks_settle} s"
        return "pending", (f"CI may still start a check: {settling} (checks_settle)",)
    return "passed", ()


def source(app: int | None, run: tuple[int, str] | None) -> str:
    """Where a check run comes from, half of its identity (`judge`): the GitHub Actions workflow and event of
    its `run`, when it has one, else its app; so a run started again on the head, in a new check suite,
    supersedes the last, and a namesake in another workflow does not."""
    return f"workflow {run[0]} on {run[1]}" if run else f"app {app}"
