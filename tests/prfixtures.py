"""What the tests of `pr`, `gate`, `ci` and `githubwatch` share: a fake gh (`FAKE_GH`) serving PR #7 of
kulmin/app ready to merge (`served`) against the lab's local origin (`lab`, `lanefixtures`), and a PR and its
checks as the github watcher reads them (`pull`, `check`)."""

import contextlib
import json
import sys

import pytest
from helpers import steward
from lanefixtures import build, git
from systemfixtures import write_script

from steward import cache, ci, githubwatch, locks, safefiles

# The reads `pr ready` makes, served from $FAKE_GH: each paginated one as its pages, of which a call without
# --paginate gets the first alone. A page that is a string fails the read with it, after the pages before it,
# as gh fails on a later page. The watcher's poll is answered from the PRs `pulls` holds, open or not, for the
# first repo it names, any other having none, the first 100 open listed, and each PR a query asks for by
# number, with as many checks, suites and reviews as it asks for, as GitHub answers: a number `pulls` lacks is
# an error beside the rest, which fails gh, and a string, or a poll for more than 500,000 nodes, fails it all,
# as `unlisted`, when set, fails a query that lists none.
# A head's rollup holds no check of an Actions run on an event `rolled_up` leaves out, as GitHub's; its check
# suites hold the runs of all, read by the suites' ids, and `pr ready` reads the head's commit alone.
# Each repo's issues come from `issues`, by its slug, 100 at a time in the order of
# their last change and number, which its cursors hold, as GitHub's do: an issue whose title is null cannot be
# read, and a cursor of another form, or a string for the issues, is an error in their place. The checks on a
# head and the reviews of a PR are paged too, and a check or a review that is a string fails that read with
# it. The base's ref and each comparison are answered from the lab's origin repository, $FAKE_ORIGIN, as
# GitHub answers them: the three-dot diff, renames detected, at most 300 files, on the first page, and on each
# page its share of the commits only the tip has, verified unless `verification` holds another answer for the
# SHA, beside their number, or `ahead` when it is set; a read of the base's ref after
# the first is served `moved` instead, when it is set, as a base that moved meanwhile; a `pr view` after the
# first serves the fields of `later` instead, when it is set, as a PR edited meanwhile. A repo's name is
# answered from `renamed`, the current names by former name, in lower case otherwise, as GitHub names it, case
# aside. `pr merge` writes its arguments to $FAKE_GH.merged as JSON, and merges nothing. Every call is logged,
# one line each, in $FAKE_GH.calls. Any other call, such as another write, fails.
FAKE_GH = """import json, os, re, sys
args, served = sys.argv[1:], json.load(open(os.environ["FAKE_GH"]))
with open(os.environ["FAKE_GH"] + ".calls", "a") as calls:
    calls.write(" ".join(args[:2]) + "\\n")
UNRESOLVED = "Could not resolve to a PullRequest with the number of"
def origin(*command):
    import subprocess
    done = subprocess.run(["git", "-C", os.environ["FAKE_ORIGIN"], *command], capture_output=True, text=True)
    if done.returncode:
        sys.exit("gh: Not Found (HTTP 404)")
    return done.stdout
def on_head(pull):
    return pull["commits"]["nodes"][0]["commit"]["statusCheckRollup"]["contexts"]["nodes"]
def rolled_up(node):
    run = isinstance(node, dict) and node.get("checkSuite", {}).get("workflowRun")
    return not run or run["event"] in ("pull_request", "push")
def suites(pull):
    held = {}
    for node in on_head(pull):
        if isinstance(node, dict) and "checkSuite" in node:
            held.setdefault(node["checkSuite"]["id"], []).append(node)
    return held
def suite(id, runs):
    done = all(run["status"] == "COMPLETED" for run in runs)
    at = max(run["completedAt"] or run["startedAt"] for run in runs)
    run = runs[0]["checkSuite"]["workflowRun"] and {"id": f"WFR_{id}"}
    return {"id": id, "status": "COMPLETED" if done else "QUEUED", "updatedAt": at, "workflowRun": run}
def page_of(connection):
    size = re.search(connection + r"\\((?:first|last): (\\d+)\\)", args[-1])
    return int(size[1]) if size else 0
def first(pull):
    pull = json.loads(json.dumps(pull))
    commit = pull["commits"]["nodes"][0]["commit"]
    listed = [suite(id, runs) for id, runs in suites(pull).items()]
    page = page_of("checkSuites")
    commit["checkSuites"] = {"pageInfo": {"hasPreviousPage": len(listed) > page}, "nodes": listed[-page:]}
    nodes = [node for node in on_head(pull) if rolled_up(node)]
    page = page_of("contexts")
    contexts = {"pageInfo": {"hasNextPage": len(nodes) > page}, "nodes": nodes[:page]}
    commit["statusCheckRollup"]["contexts"] = contexts
    if not nodes:
        commit["statusCheckRollup"] = None
    reviews = pull["reviews"]["nodes"]
    page = page_of("reviews")
    pull["reviews"] = {"pageInfo": {"hasPreviousPage": len(reviews) > page}, "nodes": reviews[-page:]}
    return pull
def paged(nodes, connection):
    for node in nodes:
        if isinstance(node, str):
            sys.exit(node)
    for at in range(0, len(nodes), 100):
        info = {"hasNextPage": at + 100 < len(nodes), "endCursor": str(at + 100)}
        page = {"pageInfo": info, "nodes": nodes[at : at + 100]}
        print(json.dumps({"data": {"node": {connection: page}}}))
node = next((arg.removeprefix("id=") for arg in args if arg.startswith("id=")), None)
if args[:2] == ["api", "graphql"] and "fragment pull " in args[-1]:
    if isinstance(served["pulls"], str):
        sys.exit(served["pulls"])
    # A repo's 100 PRs, each with its head and these pages, and 100 issues, each with one item of its timeline
    repos = args[-1].count("pulls: pullRequests(")
    if repos * 100 * (4 + sum(map(page_of, ("checkSuites", "contexts", "reviews")))) > 500_000:
        sys.exit("gh: the query exceeds the maximum limit of 500,000 nodes")
    if not repos and served.get("unlisted"):
        sys.exit(served["unlisted"])
    pulls = {pull["number"]: pull for pull in served["pulls"]}
    numbers = [int(n) for n in re.findall(r"p(\\d+): pullRequest", args[-1])]
    listed = [first(pull) for pull in pulls.values() if pull["state"] == "OPEN"][:100]
    repo = {"pulls": {"nodes": listed}} if repos else {}
    repo |= {f"p{n}": pulls.get(n) and first(pulls[n]) for n in numbers}
    errors = [
        {"type": "NOT_FOUND", "path": ["r0", f"p{n}"], "message": f"{UNRESOLVED} {n}."}
        for n in numbers
        if n not in pulls
    ]
    answer = {"data": {"viewer": {"login": served["login"]}, "r0": repo}}
    answer["data"] |= {f"r{index}": {"pulls": {"nodes": []}} for index in range(1, repos)}
    asked = r'(i\\d+): repository\\(owner: "(.+?)", name: "(.+?)"\\) { issues\\(states: OPEN, '
    asked += r"(last|first): 100(?:, after: (.+?))?, orderBy"
    for alias, owner, name, end, after in re.findall(asked, args[-1]):
        issues, after = served.get("issues", {}).get(f"{owner}/{name}", []), json.loads(after or "null") or ""
        if after and not re.fullmatch(r"\\S{20} \\d{4}", after):
            issues = f"{after} does not appear to be a valid cursor."
        if isinstance(issues, str):
            errors.append({"path": [alias, "issues"], "message": issues})
            answer["data"][alias] = None
            continue
        nodes = {f"{each['updatedAt']} {each['number']:04}": each for each in issues}
        keys = [key for key in sorted(nodes) if key > after]
        keys = keys[-100:] if end == "last" else keys[:100]
        shown = [nodes[key] if nodes[key]["title"] else None for key in keys]
        page = {"pageInfo": {"endCursor": keys[-1] if keys else None}, "nodes": shown}
        answer["data"][alias] = {"issues": page}
    print(json.dumps(answer | ({"errors": errors} if errors else {})))
    if errors:
        sys.exit("gh: GraphQL: " + errors[0]["message"])
elif args[:2] == ["api", "graphql"] and "object(oid: " in args[-1]:
    oid = re.search(r'object\\(oid: "(\\w+)"\\)', args[-1])[1]
    head = next(first(pull) for pull in served["pulls"] if pull["headRefOid"] == oid)
    print(json.dumps({"data": {"repository": {"object": head["commits"]["nodes"][0]["commit"]}}}))
elif args[:2] == ["api", "graphql"] and "nodes(ids: " in args[-1]:
    if served.get("unread"):
        sys.exit(served["unread"])
    held = {id: runs for pull in served["pulls"] for id, runs in suites(pull).items()}
    found = []
    for id in json.loads(re.search(r"ids: (\\[.*?\\])", args[-1])[1]):
        info = {"hasNextPage": len(held[id]) > 100}
        found.append({"id": id, "checkRuns": {"pageInfo": info, "nodes": held[id][:100]}})
    print(json.dumps({"data": {"nodes": found}}))
elif args[:2] == ["api", "graphql"] and any("on CheckSuite" in arg for arg in args):
    paged(next(suites(pull)[node] for pull in served["pulls"] if node in suites(pull)), "checkRuns")
elif args[:2] == ["api", "graphql"] and any("on Commit" in arg for arg in args):
    head = next(pull for pull in served["pulls"] if pull["commits"]["nodes"][0]["commit"]["id"] == node)
    paged([suite(id, runs) for id, runs in suites(head).items()], "checkSuites")
elif args[:2] == ["api", "graphql"] and any("on StatusCheckRollup" in arg for arg in args):
    heads = [pull["commits"]["nodes"][0]["commit"]["statusCheckRollup"]["id"] for pull in served["pulls"]]
    paged([each for each in on_head(served["pulls"][heads.index(node)]) if rolled_up(each)], "contexts")
elif args[:2] == ["api", "graphql"] and any("on PullRequest" in arg for arg in args):
    paged(next(pull["reviews"]["nodes"] for pull in served["pulls"] if pull["id"] == node), "reviews")
elif args[:2] == ["pr", "view"]:
    view = served["view"]
    if open(os.environ["FAKE_GH"] + ".calls").read().count("pr view") > 1:
        view = {**view, **served.get("later", {})}
    print(json.dumps(view))
elif args == ["api", "user", "--jq", ".login"]:
    print(served["login"])
elif args[:2] == ["pr", "merge"]:
    with open(os.environ["FAKE_GH"] + ".merged", "w") as merged:
        json.dump(args, merged)
elif args[0] == "api" and "/git/ref/heads/" in args[1]:
    import urllib.parse
    name = "refs/heads/" + urllib.parse.unquote(args[1].split("/git/ref/heads/", 1)[1])
    sha = origin("rev-parse", "--verify", name).strip()
    if served.get("moved") and open(os.environ["FAKE_GH"] + ".calls").read().count("/git/ref/heads/") > 1:
        sha = served["moved"]
    print(json.dumps({"ref": name, "object": {"sha": sha}}))
elif args[0] == "api" and "/compare/" in args[-1]:
    since, tip, size = re.search(r"/compare/(\\w+)\\.\\.\\.(\\w+)\\?per_page=(\\d+)$", args[-1]).groups()
    merge_base = origin("merge-base", since, tip).strip()
    listed = origin("diff", "-z", "--name-status", "-M", merge_base, tip).split("\\0")[:-1]
    files = []
    while listed:
        status = listed.pop(0)
        names = [listed.pop(0) for _ in range(2 if status[0] in "RC" else 1)]
        renamed = {"previous_filename": names[0]} if len(names) == 2 else {}
        files.append({"filename": names[-1], "status": status, **renamed})
    commits = [
        {"sha": sha, "commit": {"verification": served.get("verification", {}).get(sha, {"verified": True})}}
        for sha in origin("rev-list", "--reverse", f"{since}..{tip}").split()
    ]
    answer = {"merge_base_commit": {"sha": merge_base}, "ahead_by": served.get("ahead", len(commits))}
    for at in range(0, max(len(commits), 1) if "--paginate" in args else 1, int(size)):
        page = {"commits": commits[at : at + int(size)], "files": [] if at else files[:300]}
        print(json.dumps(answer | page))
elif args[0] == "api" and args[2:] == ["--jq", ".full_name"]:
    name = args[1].removeprefix("repos/").lower()
    print(served.get("renamed", {}).get(name, name))
elif args[0] == "api" and "-X" not in args and "--method" not in args:
    path = next(arg for arg in args[1:] if not arg.startswith("-"))
    pages = served[path.split("?")[0].rsplit("/", 1)[-1]]
    for page in pages if "--paginate" in args else pages[:1]:
        if isinstance(page, str):
            sys.exit(page)
        print(json.dumps(page))
else:
    sys.exit(f"the fake gh serves no {args}")
"""
LOGIN = "steward-bot"
BODY = "Does the thing.\n\nNet **+3 / \N{MINUS SIGN}1** lines, no new files.\n\nCloses #12\n"
TITLE = 'feat: ships "it" $(touch pwned) `id`'  # a title a shell would run


def linked(*numbers, repo="kulmin/app"):
    """`closingIssuesReferences` as gh serves it: issues `numbers` of `repo`, which GitHub closes as the PR
    merges, linked by its body's closing keywords or by hand."""
    owner, name = repo.split("/")
    return [{"number": number, "repository": {"name": name, "owner": {"login": owner}}} for number in numbers]


def review(verdict, head, login=LOGIN):
    return {
        "user": {"login": login},
        "commit_id": head,
        "state": "COMMENTED",
        "submitted_at": "2026-01-01T00:00:00Z",
        "body": f"Gate verdict for {head}: {verdict}\n\n## REAL",
    }


def threads(*resolved):
    connection = {"nodes": [{"isResolved": each} for each in resolved], "pageInfo": {}}
    return {"data": {"repository": {"pullRequest": {"reviewThreads": connection}}}}


def served(head):
    """GitHub ready to merge PR #7 at `head`: a later CLEAN on page 2 of the reviews overrides an earlier
    verdict, and a review after it that is no verdict does not; CI passed, by a check run and by a
    status; every commit is verified and every thread, on two pages,
    resolved."""
    reply = {**review("", head), "body": "Thanks, fixed."}
    return {
        "view": {
            "state": "OPEN",
            "url": "https://github.com/kulmin/app/pull/7",
            "headRefOid": head,
            "baseRefName": "main",
            "isDraft": False,
            "body": BODY,
            "title": TITLE,
            "closingIssuesReferences": linked(12),
        },
        "login": LOGIN,
        "reviews": [[review("CHANGES REQUESTED", head)], [review("CLEAN", head), reply]],
        "pulls": [pull(head, *PASSED)],
        "graphql": [threads(True), threads(True)],
    }


@pytest.fixture
def lab(project, tmp_path, fake_bin, monkeypatch, made):
    """PR #7 of kulmin/app at origin's `feature`, a commit ahead of `main`, as GitHub serves it (`served`)."""
    lab = build(project, tmp_path, fake_bin, monkeypatch, made / "lab")
    write_script(fake_bin / "gh", FAKE_GH, interpreter=f"{sys.executable} -IS")
    lab.gh = tmp_path / "gh.json"
    monkeypatch.setenv("FAKE_GH", str(lab.gh))
    monkeypatch.setenv("FAKE_ORIGIN", str(lab.origin))
    lab.head = git("rev-parse", "feature", cwd=lab.seed)
    lab.served = served(lab.head)
    return lab


def commit(lab, branch, *command):
    """Run the git `command` on `branch` in the seed, commit it and push it to origin; then the PR's head is
    origin's `feature`, as GitHub serves it."""
    git("checkout", "--quiet", branch, cwd=lab.seed)
    git(*command, cwd=lab.seed)
    git("commit", "--quiet", "-m", f"change {branch}", cwd=lab.seed)
    git("push", "--quiet", "origin", branch, cwd=lab.seed)
    lab.head = git("rev-parse", "feature", cwd=lab.seed)
    git("update-ref", "refs/pull/7/head", lab.head, cwd=lab.origin)
    lab.served = served(lab.head)


def ready(lab, env=None):
    lab.gh.write_text(json.dumps(lab.served))
    return steward("pr", "ready", "7", cwd=lab.root, env=env)


NO_VERDICT = (
    "no gate verdict is on the head, by the lanes' account on GitHub or recorded. The account: steward-bot"
)


OLD = "2026-01-01T00:00:00Z"  # long before the settle window ends, at any clock a row runs at


RUNNING = {"queued", "in_progress"}  # the states of a check the rows serve that has not concluded


@pytest.fixture(autouse=True)
def unlimited(monkeypatch):
    """No rate-limited answer an earlier row's watcher met holds this row's back, and no line it said keeps
    this row's from being said, and no check suite it read is this row's."""
    monkeypatch.setattr(githubwatch, "_LIMITED", {"times": 0, "until": 0.0}, raising=False)
    monkeypatch.setattr(githubwatch, "_SAID", set(), raising=False)
    monkeypatch.setattr(ci, "_READ", {}, raising=False)


def slug(app):
    """The slug GitHub gives the app of id `app`."""
    return "github-actions" if app == 15368 else f"app-{app}"


def check(name, state="success", at=OLD, workflow=1, suite=1, event="pull_request", app=15368):
    """A check run of app `app` in check suite `suite`, a run of Actions workflow `workflow` on `event` unless
    `workflow` is None, on the head as the watcher's GraphQL reads it, started at `at` and completed then
    unless it waits; with no app, the commit status of context `name` created at `at`."""
    if app is None:
        return {"__typename": "StatusContext", "context": name, "state": state.upper(), "createdAt": at}
    done = state not in RUNNING
    return {
        "__typename": "CheckRun",
        "name": name,
        "status": "COMPLETED" if done else state.upper(),
        "conclusion": state.upper() if done else None,
        "startedAt": at,
        "completedAt": at if done else None,
        "checkSuite": {
            "id": f"CS_{suite}",
            "app": {"databaseId": app, "slug": slug(app)},
            "workflowRun": workflow and {"event": event, "workflow": {"databaseId": workflow}},
        },
    }


def pull(head, *checks, state="OPEN", reviews=(), number=7):
    """PR `number` of kulmin/app at `head` as the watcher's GraphQL reads it, every check on its head on one
    page, which the fake gh pages, and leaves out of the rollup, as GitHub does."""
    rollup = {"id": f"SCR_{number}_{head}", "contexts": {"nodes": list(checks)}}
    commit = {"id": f"C_{number}_{head}", "statusCheckRollup": rollup}
    return {
        "id": f"PR_{number}",
        "number": number,
        "title": "Does the thing",
        "state": state,
        "headRefOid": head,
        "mergeCommit": {"oid": "m" * 40} if state == "MERGED" else None,
        "commits": {"nodes": [{"commit": commit}]},
        "reviews": {"nodes": list(reviews)},
    }


PASSED = (check("test"), check("deploy", app=None))  # the checks on the head `served` serves


@contextlib.contextmanager
def github_runs(root):
    """As a running `steward watch github` holds its lock, which `pr wait` reads."""
    with locks.locked(cache.monitors_dir(root) / "github.lock", top=safefiles.local_dir(root), cause="held"):
        yield
