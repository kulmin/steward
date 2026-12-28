"""`steward watch github`, `pr wait` and `steward now`'s PRs, against the fake gh's poll answer
(`prfixtures.FAKE_GH`)."""

import contextlib
import datetime
import json
import os
import re
import sys

import prfixtures
import pytest
from helpers import steward
from lanefixtures import build
from prfixtures import FAKE_GH, LOGIN, OLD, check, github_runs, pull, review
from systemfixtures import write_script
from wording import GITHUB_TOKEN, WITHHELD

from steward import cache, events, github, githubwatch

# The fixtures of the PR tests
unlimited = prfixtures.unlimited

FIRST, SECOND = "a" * 40, "b" * 40
OLDER, LATER = "2025-01-01T00:00:00Z", "2026-01-02T00:00:00Z"  # than `OLD`
SOON, LATEST = "2026-01-01T00:00:01Z", "2026-01-03T00:00:00Z"


def verdict(said, head, review_id="PRR_1"):
    body = review(said, head)["body"]
    return {
        "id": review_id,
        "state": "COMMENTED",
        "body": body,
        "author": {"login": LOGIN},
        "commit": {"oid": head},
        "submittedAt": "2026-01-01T00:00:00Z",
    }


class Watched:
    """A project whose one repo, kulmin/app, project.toml marks watched, its PRs served by the fake gh."""

    def __init__(self, root, served):
        self.root, self.served, self.calls = root, served, served.with_name(f"{served.name}.calls")

    def serve(self, pulls, issues=None, unread=None, unlisted=None):
        """GitHub's answer: `pulls`, kulmin/app's PRs or a failure, `issues`, by each repo's slug, and the
        failures of a read of check suites (`unread`) and of PRs by number (`unlisted`), when they fail."""
        answer = {"login": LOGIN, "pulls": pulls, "issues": issues or {}}
        answer |= {"unread": unread, "unlisted": unlisted}
        self.served.write_text(json.dumps(answer))

    def tick(self, pulls, issues=None, unread=None, unlisted=None):
        """One tick of the watcher in this process, GitHub answering `pulls` and the rest (`serve`)."""
        self.serve(pulls, issues, unread, unlisted)
        githubwatch._tick(self.root, dict(os.environ), 10.0)

    def polls(self):
        return self.calls.read_text().count("api graphql") if self.calls.exists() else 0


@pytest.fixture
def watched(project, fake_bin, tmp_path, monkeypatch, made):
    """The lab's project, its one repo watched: the watcher starts where the lab's lease is held."""
    build(project, tmp_path, fake_bin, monkeypatch, made / "lab")
    toml = project / "project.toml"
    toml.write_text(
        toml.read_text().replace('slug = "kulmin/app"\n', 'slug = "kulmin/app"\nwatch = true\n', 1)
    )
    write_script(fake_bin / "gh", FAKE_GH, interpreter=f"{sys.executable} -IS")
    monkeypatch.setenv("FAKE_GH", str(tmp_path / "gh.json"))
    return Watched(project, tmp_path / "gh.json")


def test_watch_github_writes_each_transition_once_and_now_shows_the_pr_from_the_cache(watched, watching):
    watched.serve([pull(FIRST, check("test", "in_progress"))])
    watcher = watching("github", watched.root)
    assert [watcher.line(), watcher.line()] == ["START github -", f"HEAD app#7 {FIRST}"]
    watcher.quiet()
    watched.serve([pull(FIRST, check("test"), reviews=[verdict("CLEAN", FIRST)])])
    assert [watcher.line(), watcher.line()] == [
        f"REVIEW app#7 COMMENTED by {LOGIN} on {FIRST}: Gate verdict for {FIRST}: CLEAN",
        f"CI app#7 passed on {FIRST}",
    ]
    watcher.quiet()
    watcher.stop()
    calls = watched.calls.read_text()
    with contextlib.closing(cache.refresh(watched.root)) as connection:
        (taken,) = connection.execute("SELECT updated_at FROM prs").fetchone()
    # `now` as the snapshot is taken, and an hour later, long past its stale_at.
    shown = steward("now", cwd=watched.root, env={"STEWARD_CLOCK": taken}).stdout
    assert f"Open PRs\n  app#7  {FIRST}  CI passed  gate CLEAN  Does the thing\n" in shown, shown
    later = datetime.datetime.fromisoformat(taken) + datetime.timedelta(hours=1)
    shown = steward("now", cwd=watched.root, env={"STEWARD_CLOCK": later.isoformat()}).stdout
    line = f"app#7  {FIRST}  CI passed  gate CLEAN  stale, read 1h00m ago  Does the thing"
    assert f"Open PRs\n  {line}\n" in shown, shown
    assert watched.calls.read_text() == calls  # `now` called no gh
    # A rebuild empties the mirror; the transitions are read from the events, so none is written again.
    assert steward("cache", "rebuild", cwd=watched.root).returncode == 0
    rearmed = watching("github", watched.root)
    assert re.fullmatch(r"START github \w{26}", rearmed.line())
    rearmed.quiet()
    watched.serve([pull(SECOND, check("test", "failure"))])
    assert [rearmed.line(), rearmed.line()] == [
        f"HEAD app#7 {SECOND}",
        f"CI app#7 failed on {SECOND}. The checks: test (failure)",
    ]
    watched.serve([pull(SECOND, check("test", "failure"), state="MERGED")])
    assert rearmed.line() == f"MERGED app#7 as {'m' * 40}"
    rearmed.quiet()
    rearmed.stop()
    shown = steward("now", cwd=watched.root).stdout
    assert "Open PRs\n  none\n" in shown, shown


def issue(number, title="Breaks", opened=OLD, reopened=(), changed=None):
    """An open issue as the watcher's poll reads it, last changed as it was last opened unless `changed`; with
    no title, one GitHub cannot read."""
    timeline = {"nodes": [{"createdAt": at} for at in reopened]}
    changed = changed or max((opened, *reopened))
    fields = {"number": number, "title": title, "createdAt": opened, "updatedAt": changed}
    return {**fields, "timelineItems": timeline}


def said(watched):
    """The numbers of the issues announced, in order."""
    with contextlib.closing(cache.refresh(watched.root)) as connection:
        rows = cache.query(connection, kind="github.issue")
        return [int(row["subject"].removeprefix("issue:app#")) for row in rows]


def test_an_issue_opened_or_reopened_in_a_watched_repo_is_announced_once_across_restarts(watched, watching):
    toml = watched.root / "project.toml"  # kulmin/lib, which is not watched
    toml.write_text(
        toml.read_text().replace("[dispatch]", '[[repos]]\nname = "lib"\nslug = "kulmin/lib"\n\n[dispatch]')
    )
    watched.serve([], {"kulmin/app": [issue(3)]})
    watcher = watching("github", watched.root)
    assert watcher.line() == "START github -"
    watcher.quiet()  # an issue open before the first poll is not news
    titled = "Breaks \x1b]8;;https://evil.example\x07 the build\nHEAD app#7 " + "f" * 40
    opened = [issue(3, "Closed and reopened", reopened=[LATER]), issue(12, titled, LATER)]
    watched.serve([], {"kulmin/app": opened, "kulmin/lib": [issue(5, opened=LATER)]})
    shown = "Breaks \\x1b]8;;https://evil.example\\x07 the build HEAD app#7 " + "f" * 40
    assert [watcher.line(), watcher.line()] == ["ISSUE app#3 Closed and reopened", f"ISSUE app#12 {shown}"]
    watcher.quiet()
    watcher.stop()
    watched.serve([], {"kulmin/app": [issue(12, titled, LATER, reopened=[LATEST])]})
    rearmed = watching("github", watched.root)
    assert re.fullmatch(r"START github \w{26}", rearmed.line())
    rearmed.quiet()  # each issue is announced once, reopened again or not
    rearmed.stop()


# What each poll finds of the repo's issues, and the numbers of the ones announced
OPENED = {
    "opened in the second of the last change": ([[issue(3)], [issue(3), issue(4)]], [4]),
    "the newest at first, then commented on": ([[issue(3)], [issue(3, changed=LATER)]], []),
    "open at first, its reopening stamped after its change": ([[issue(3, reopened=[SOON], changed=OLD)]], []),
    "the first ever opened": ([[], [issue(1)]], [1]),
    "open at first, when GitHub could not read it": (["No access", [issue(3)]], []),
}


@pytest.mark.parametrize("case", OPENED)
def test_an_issue_is_news_once_when_it_was_opened_or_reopened_after_the_first_poll(watched, case):
    polls, numbers = OPENED[case]
    for issues in (*polls, polls[-1]):  # a tick keeps nothing in memory, so each is as after a restart
        watched.tick([], {"kulmin/app": issues})
    assert said(watched) == numbers


def test_a_watcher_behind_by_more_issues_than_a_page_catches_up_a_page_a_tick_and_misses_none(watched):
    watched.tick([], {"kulmin/app": [issue(0), *(issue(number, opened=OLDER) for number in range(1, 251))]})
    # While it was stopped, 250 issues changed in one second, and one was opened before that and one after
    changed = [issue(number, opened=OLDER, changed=LATER) for number in range(1, 251)]
    opened = [issue(251, opened=SOON), *changed, issue(252, opened=LATEST)]
    ticks = []
    for issues in (opened, opened, opened, [*opened, issue(253, opened="2026-01-04T00:00:00Z")]):
        watched.tick([], {"kulmin/app": issues})
        ticks.append(said(watched))
    assert ticks == [[251], [251], [251, 252], [251, 252, 253]]
    assert watched.polls() == 5  # one request a tick


# What GitHub answers for the issues while a PR's head moves, and what is logged as kept before that
OPEN = [issue(3), issue(4, opened=LATER), issue(5, opened=LATEST)]
UNREAD = {
    "an issue it cannot read": ([OPEN[0], issue(4, None, LATER), OPEN[2]], None),
    "an error for them all, as a rate limit": ("API rate limit exceeded", None),
    "a cursor it does not take": (OPEN, {"repo": "app", "since": OLD, "held": [3], "cursor": "soon"}),
    "a kept cursor of another type": (OPEN, {"repo": "app", "since": OLD, "held": [3], "cursor": 7}),
    "a kept time that is none": (OPEN, {"repo": "app", "since": "soon", "held": [3]}),
}


@pytest.mark.parametrize("case", UNREAD)
def test_an_issue_read_that_fails_costs_no_pr_event_and_later_ones_make_up_for_it(watched, case):
    answered, kept = UNREAD[case]
    watched.tick([pull(FIRST)], {"kulmin/app": [issue(3)]})
    if kept:
        how = {"actor": "monitor:github", "subject": "repo:app", "environ": dict(os.environ)}
        events.append(watched.root, "github.issues", data=kept, **how)
    watched.tick([pull(SECOND)], {"kulmin/app": answered})
    with contextlib.closing(cache.refresh(watched.root)) as connection:
        assert githubwatch._history(connection)[("app", 7)]["head"] == SECOND
    # An issue it could not read, skipped, comes back with its next change
    changed = [issue(4, opened=LATER, changed="2026-01-04T00:00:00Z"), OPEN[0], OPEN[2]]
    watched.tick([pull(SECOND)], {"kulmin/app": changed})
    assert sorted(said(watched)) == [4, 5]


WAITS = {
    "CI passed": ([[pull(FIRST, check("test"))]], FIRST, 0, f"PASSED: PR #7 at {FIRST}"),
    "CI failed": (
        [[pull(FIRST, check("test", "failure"))]],
        FIRST,
        4,
        f"FAILED: PR #7 at {FIRST}: CI has not passed on the head. The checks: test (failure)",
    ),
    "the head moved": (
        [[pull(FIRST, check("test", "in_progress"))], [pull(SECOND)]],
        FIRST,
        5,
        f"MOVED: PR #7 at {FIRST}: the head moved. Its head: {SECOND}",
    ),
    "merged": ([[pull(FIRST)], [pull(FIRST, state="MERGED")]], FIRST, 6, "MERGED: PR #7"),
    "closed": ([[pull(FIRST)], [pull(FIRST, state="CLOSED")]], FIRST, 7, "CLOSED: PR #7"),
    "CI still running": (
        [[pull(FIRST, check("test", "in_progress"))]],
        FIRST,
        8,
        f"TIMEOUT: PR #7 at {FIRST}: CI has neither passed nor failed in 1s",
    ),
    "a head the watcher has not seen yet": (
        [[pull(FIRST, check("test"))]],
        SECOND,
        8,
        f"TIMEOUT: PR #7 at {SECOND}: CI has neither passed nor failed in 1s",
    ),
}


@pytest.mark.parametrize("case", WAITS)
def test_pr_wait_ends_on_each_outcome_with_its_own_exit_code_and_never_calls_github(watched, case):
    ticks, head, code, line = WAITS[case]
    for pulls in ticks:
        watched.tick(pulls)
    calls = watched.calls.read_text()
    with github_runs(watched.root):
        result = steward("pr", "wait", "7", "--head", head, "--timeout", "1s", cwd=watched.root)
    assert (result.returncode, result.stdout) == (code, f"{line}\n"), result.stderr
    assert watched.calls.read_text() == calls


def test_pr_wait_refuses_while_no_github_watcher_runs(watched):
    watched.tick([pull(FIRST, check("test"))])
    result = steward("pr", "wait", "7", "--head", FIRST, cwd=watched.root)
    refusal = (
        "steward pr wait: refused: `steward watch github` does not run on this host, so nothing would tell\n"
    )
    assert (result.returncode, result.stdout, result.stderr) == (1, "", refusal)


def test_pr_wait_takes_only_a_full_sha_as_its_head(watched):
    result = steward("pr", "wait", "7", "--head", FIRST[:7], cwd=watched.root)
    assert result.returncode == 2 and "not a commit's full SHA of 40 hex digits: aaaaaaa" in result.stderr


def test_one_poll_takes_24_watched_repos_within_the_size_github_answers(watched):
    toml = watched.root / "project.toml"
    more = (f'\n[[repos]]\nname = "r{n}"\nslug = "kulmin/r{n}"\nwatch = true\n' for n in range(23))
    toml.write_text(toml.read_text() + "".join(more))
    watched.tick([pull(FIRST)])
    with contextlib.closing(cache.refresh(watched.root)) as connection:
        assert list(githubwatch._history(connection)) == [("app", 7)]


def test_a_rate_limited_poll_backs_off_twice_as_long_each_time_in_a_row_and_says_so(watched, capsys):
    primary, secondary = (
        "GraphQL: API rate limit exceeded",
        "HTTP 403: You have exceeded a secondary rate limit",
    )
    said = "steward watch github: GitHub limits the rate, so it waits {} s: gh api graphql -f failed. "
    said += "Gh said: {}\n"
    watched.tick(primary)
    assert (watched.polls(), capsys.readouterr().err) == (1, said.format(20, primary))
    watched.tick(primary)  # within the wait: no poll, and nothing more said
    assert (watched.polls(), capsys.readouterr().err) == (1, "")
    githubwatch._LIMITED["until"] = 0.0  # the wait passed
    watched.tick(secondary)
    assert (watched.polls(), capsys.readouterr().err) == (2, said.format(40, secondary))
    githubwatch._LIMITED["until"] = 0.0
    watched.tick([pull(FIRST)])
    watched.tick(primary)  # an answer between ends the run of limited ones
    assert (watched.polls(), capsys.readouterr().err) == (4, said.format(20, primary))


def test_a_rate_limited_read_of_checks_past_the_first_100_backs_off_as_a_limited_poll_does(watched, capsys):
    many = [check(f"test{each}") for each in range(100)]
    limited = "GraphQL: API rate limit exceeded"
    pulls = [pull(FIRST), pull(FIRST, *many, limited, number=8), pull(FIRST, *many, number=9)]
    said = "steward watch github: GitHub limits the rate, so it waits {} s: gh api graphql --paginate "
    said += f"failed. Gh said: {limited}\n"
    watched.tick(pulls)  # the poll, and PR #8's checks: PR #9's are not read
    assert (watched.polls(), capsys.readouterr().err) == (2, said.format(20))
    with contextlib.closing(cache.refresh(watched.root)) as connection:
        assert [number for (number,) in connection.execute("SELECT number FROM prs")] == [7]
    watched.tick(pulls)  # within the wait: no poll
    assert watched.polls() == 2
    # The wait passed: the poll answers, and PR #8's checks are limited in a row
    githubwatch._LIMITED["until"] = 0.0
    watched.tick(pulls)
    assert (watched.polls(), capsys.readouterr().err) == (4, said.format(40))


def dispatched(state="success", suite=2, at=OLD):
    return check("suite", state, at, 2, suite, "workflow_dispatch")


def test_checks_the_rollup_leaves_out_cost_one_request_for_all_heads_and_none_once_they_completed(watched):
    def requests(*pulls):
        before = watched.polls()
        watched.tick(list(pulls))
        return watched.polls() - before

    rolled, other = pull(FIRST, check("test")), pull(SECOND, dispatched(suite=3), number=8)
    running = pull(FIRST, check("test"), dispatched("in_progress"))
    ended, again = pull(FIRST, check("test"), dispatched()), pull(FIRST, check("test"), dispatched(at=LATER))
    assert requests(rolled) == 1
    assert [requests(running, other), requests(running, other)] == [2, 2]
    assert [requests(ended, other), requests(ended, other)] == [2, 1]
    assert [requests(again, other), requests(again, other)] == [2, 1]  # run again between two ticks


UNREAD_SUITES = {
    "refused": ("HTTP 502: Bad Gateway", "skipped each PR with checks its rollup leaves out: ", 0),
    "rate-limited": ("GraphQL: API rate limit exceeded", "GitHub limits the rate, so it waits 20 s: ", 1),
}


@pytest.mark.parametrize("case", UNREAD_SUITES)
def test_a_pr_whose_left_out_checks_cannot_be_read_is_never_judged_without_them(watched, capsys, case):
    failure, said, limited = UNREAD_SUITES[case]
    watched.tick([pull(FIRST, check("test"), dispatched("failure")), pull(SECOND, number=8)], unread=failure)
    line = f"steward watch github: {said}gh api graphql -f failed. Gh said: {failure}\n"
    assert (capsys.readouterr().err, githubwatch._LIMITED["times"]) == (line, limited)
    with contextlib.closing(cache.refresh(watched.root)) as connection:
        assert list(githubwatch._history(connection)) == [("app", 8)]
        assert [number for (number,) in connection.execute("SELECT number FROM prs")] == [8]


def test_the_latest_gate_verdict_counts_behind_100_later_reviews_and_now_withholds_a_secret_title(watched):
    later = [{**verdict("", "c" * 40, f"PRR_{each}"), "body": "Thanks."} for each in range(2, 102)]
    titled = {**pull(FIRST, check("test"), reviews=[verdict("CLEAN", FIRST), *later]), "title": GITHUB_TOKEN}
    watched.tick([titled])
    with contextlib.closing(cache.refresh(watched.root)) as connection:
        (taken,) = connection.execute("SELECT updated_at FROM prs").fetchone()
        shown = githubwatch.view(watched.root, connection, datetime.datetime.fromisoformat(taken))
    assert shown == [f"{WITHHELD}app#7  {FIRST}  CI passed  gate CLEAN  withheld"]


def test_a_pr_github_cannot_resolve_is_closed_and_said_once_while_the_others_update(watched, capsys):
    watched.tick([pull(FIRST, check("test", "in_progress")), pull(FIRST, number=9)])
    # GitHub no longer has PR #9, which it is asked for by number, and the read of PR #8's checks past the
    # first 100 fails.
    paged = pull(FIRST, *(check(f"test{each}") for each in range(100)), "HTTP 502: Bad Gateway", number=8)
    watched.tick([pull(SECOND, check("test")), paged])
    said = "steward watch github: skipped r0.p9. GitHub said: Could not resolve to a PullRequest with the "
    skipped = "steward watch github: skipped app#8: gh api graphql --paginate failed. Gh said: HTTP 502: Bad"
    assert capsys.readouterr().err == f"{skipped} Gateway\n{said}number of 9.\n"
    watched.tick([pull(SECOND, check("test"))])
    assert capsys.readouterr().err == ""
    with contextlib.closing(cache.refresh(watched.root)) as connection:
        history = githubwatch._history(connection)
        mirrored = connection.execute("SELECT number, head FROM prs").fetchall()
    assert (history[("app", 7)]["head"], history[("app", 9)]["ended"]) == (SECOND, "closed")
    assert [tuple(row) for row in mirrored] == [(7, SECOND)]


def test_a_poll_asks_by_number_only_for_the_known_prs_no_list_holds(watched, monkeypatch):
    requests, gh = [], github.gh

    def counted(*args, **kwargs):
        requests.append([int(number) for number in re.findall(r"pullRequest\(number: (\d+)\)", args[-1])])
        return gh(*args, **kwargs)

    def poll(pulls):
        requests.clear()
        watched.tick(pulls)
        return requests

    monkeypatch.setattr(github, "gh", counted)
    many = [pull(FIRST, number=number) for number in range(1, 102)]  # one more than the list holds
    assert poll(many[:100]) == [[]]
    assert poll(many[:100]) == [[]]  # each of them known, and asked for once, in the list
    assert poll(many[1:]) == [[], [1]]  # PR #1 closed unseen, and PR #101 moved up into the list
    closed = pull(FIRST, state="MERGED", number=2)
    moved = pull(SECOND, number=101)
    # PR #2 merged, and PRs opened before PR #101 pushed that one past the list's first page
    opened = [pull(FIRST, number=number) for number in (102, 103)]
    assert poll([closed, *many[2:100], *opened, moved]) == [[], [2, 101]]
    with contextlib.closing(cache.refresh(watched.root)) as connection:
        history = githubwatch._history(connection)
    assert [history[("app", number)]["ended"] for number in (1, 2)] == ["closed", "merged"]
    assert history[("app", 101)]["head"] == SECOND


UNLISTED = {
    "refused": ("HTTP 502: Bad Gateway", "skipped each PR no list holds: ", 0),
    "rate-limited": ("GraphQL: API rate limit exceeded", "GitHub limits the rate, so it waits 20 s: ", 1),
}


@pytest.mark.parametrize("case", UNLISTED)
def test_a_failed_read_by_number_costs_no_listed_pr_and_the_next_poll_makes_it_up(watched, capsys, case):
    failure, said, limited = UNLISTED[case]
    watched.tick([pull(FIRST), pull(FIRST, number=8)])
    after = [pull(SECOND), pull(FIRST, state="MERGED", number=8)]
    watched.tick(after, unlisted=failure)
    line = f"steward watch github: {said}gh api graphql -f failed. Gh said: {failure}\n"
    assert (capsys.readouterr().err, githubwatch._LIMITED["times"]) == (line, limited)
    githubwatch._LIMITED["until"] = 0.0  # the wait passed
    with contextlib.closing(cache.refresh(watched.root)) as connection:
        history = githubwatch._history(connection)
    assert (history[("app", 7)]["head"], history[("app", 8)]["ended"]) == (SECOND, None)
    watched.tick(after)
    with contextlib.closing(cache.refresh(watched.root)) as connection:
        assert githubwatch._history(connection)[("app", 8)]["ended"] == "merged"
