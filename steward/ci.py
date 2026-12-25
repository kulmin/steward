"""CI on a head: its checks, as the github watcher and `pr ready` both read them from GitHub (`HEAD`,
`rolled`, `runs`, `checks`), and the one expected-checks rule (DESIGN §2) that they, `steward now` and `pr
wait` all judge it by (`judge`)."""

from __future__ import annotations

import datetime
import json

from steward import config, github
from steward.refusals import Marked, Written

PASSED = {"success", "neutral", "skipped"}  # the conclusions of a check run that let a PR merge
# The states of a check, a check run's or a commit status's, that has not concluded yet.
WAITING = {"queued", "in_progress", "pending", "waiting", "requested", "expected"}

RUN = """__typename name status conclusion startedAt completedAt
    checkSuite { id app { databaseId slug } workflowRun { event workflow { databaseId } } }"""
CHECK = f"__typename ... on CheckRun {{ {RUN} }} ... on StatusContext {{ context state createdAt }}"
SUITE = "id status updatedAt workflowRun { id }"
# What is read of a head's commit. GitHub's rollup leaves out the checks of the Actions runs of some events
# (`workflow_dispatch`, `dynamic`, `workflow_run`, `schedule`, `issue_comment`, ...), so the head's check
# suites tell which it lacks (`rolled`), whatever their event (#868). The suites on the first page and the
# reviews on theirs (`githubwatch.PULL`) are 100 a PR together, not 100 each: GitHub refuses a request for
# more than 500,000 nodes, and the watcher's one poll holds every watched repo.
HEAD = f"""id checkSuites(last: 50) {{ pageInfo {{ hasPreviousPage }} nodes {{ {SUITE} }} }}
  statusCheckRollup {{ id contexts(first: 100) {{ pageInfo {{ hasNextPage }} nodes {{ {CHECK} }} }} }}"""
# The suites `runs` read last, each as it was then and its check runs, by its id
_READ: dict[str, tuple[dict, list[dict]]] = {}


def rolled(commit: dict) -> tuple[list[dict], list[dict]]:
    """The checks in the rollup of `commit`, read as `HEAD`, and the check suites of the Actions runs on it
    that the rollup holds no check of. Another app's suite is none of them: the rollup holds its checks, and
    one it holds nothing of is empty, often for good."""
    rollup = commit["statusCheckRollup"]
    nodes = github.every(rollup, "contexts", "StatusCheckRollup", CHECK) if rollup else []
    held = {node["checkSuite"]["id"] for node in nodes if node["__typename"] == "CheckRun"}
    suites = github.every(commit, "checkSuites", "Commit", SUITE)
    return nodes, [suite for suite in suites if suite["workflowRun"] and suite["id"] not in held]


def runs(suites: list[dict]) -> dict[str, list[dict]]:
    """The check runs of each of `suites`, by its id, in one request per 100 suites, and one more per 100 runs
    of a suite that has more than 100. A suite that had completed when it was read last, its runs too, and has
    not changed since, is not read again."""
    listed = {each["id"]: each for each in suites}
    read = {
        id: (suite, found)
        for id, (suite, found) in _READ.items()
        if listed.get(id) == suite and all(each["status"] == "COMPLETED" for each in (suite, *found))
    }
    wanted = {id: suite for id, suite in listed.items() if id not in read}
    for at in range(0, len(wanted), 100):
        ids = json.dumps(list(wanted)[at : at + 100])
        query = f"""{{ nodes(ids: {ids}) {{ ... on CheckSuite {{
          id checkRuns(first: 100) {{ pageInfo {{ hasNextPage }} nodes {{ {RUN} }} }}
        }} }} }}"""
        for suite in json.loads(github.gh("api", "graphql", "-f", f"query={query}"))["data"]["nodes"]:
            found = github.every(suite, "checkRuns", "CheckSuite", RUN)
            read[suite["id"]] = (wanted[suite["id"]], found)
    _READ.clear()
    _READ.update(read)
    return {id: found for id, (_, found) in read.items()}


def checks(nodes: list[dict]) -> list[dict]:
    """`nodes`, each read as `CHECK`, as `judge` takes them. A check's source, half of its identity, is None
    for a commit status, and for a check run the GitHub Actions workflow and event of its run, when it has
    one, else its app: so a run started again on the head, in a new check suite, supersedes the last, and a
    namesake in another workflow does not."""
    listed = []
    for node in nodes:
        if node["__typename"] == "CheckRun":
            app, run = node["checkSuite"]["app"] or {}, node["checkSuite"]["workflowRun"]
            made = f"workflow {run['workflow']['databaseId']} on {run['event']}" if run else None
            check = {"name": node["name"], "source": made or f"app {app.get('databaseId')}"}
            check |= {"app": app.get("slug"), "state": (node["conclusion"] or node["status"]).lower()}
            check |= {"started": node["startedAt"], "at": node["completedAt"]}
        else:
            check = {"name": node["context"], "source": None, "app": None, "state": node["state"].lower()}
            check |= {"started": node["createdAt"], "at": node["createdAt"]}
        listed.append(check)
    return listed


def judge(checks: list[dict], repo: config.Repo, now: float) -> tuple[str, tuple[str, ...]]:
    """CI on a head by the expected-checks rule (DESIGN §2), from its checks as {name, source, app, state,
    started, at}, of which only the latest attempt of each check counts, a check being its name and source
    (`checks`), a key at least as fine as `gh pr checks`'s, which takes a workflow by its name and reads no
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
