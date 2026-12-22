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
from prfixtures import FAKE_GH, LOGIN, check, github_runs, pull, review
from systemfixtures import write_script
from wording import GITHUB_TOKEN, WITHHELD

from steward import cache, githubissues, githubwatch

# The fixtures of the PR tests
unlimited = prfixtures.unlimited

FIRST, SECOND = "a" * 40, "b" * 40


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

    def serve(self, pulls, issues=None):
        """GitHub's answer: `pulls`, kulmin/app's PRs or a failure, and `issues`, by each repo's slug."""
        self.served.write_text(json.dumps({"login": LOGIN, "pulls": pulls, "issues": issues or {}}))

    def tick(self, pulls, issues=None):
        """One tick of the watcher in this process, GitHub answering `pulls` and `issues` (`serve`)."""
        self.serve(pulls, issues)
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


def issue(number, title, opened, reopened=(), changed=None):
    """An open issue as the watcher's poll reads it, last changed as it was last opened unless `changed`."""
    timeline = {"nodes": [{"createdAt": at} for at in reopened]}
    changed = changed or max((opened, *reopened))
    return {
        "number": number,
        "title": title,
        "createdAt": opened,
        "updatedAt": changed,
        "timelineItems": timeline,
    }


def test_an_issue_opened_or_reopened_in_a_watched_repo_is_announced_once_across_restarts(watched, watching):
    toml = watched.root / "project.toml"  # kulmin/lib, which is not watched
    toml.write_text(
        toml.read_text().replace("[dispatch]", '[[repos]]\nname = "lib"\nslug = "kulmin/lib"\n\n[dispatch]')
    )
    # Opened after the first poll read the issues, but long before this host's clock says it ended
    before, after = "2020-01-01T00:00:00Z", "2020-01-01T00:00:01Z"
    watched.serve([], {"kulmin/app": [issue(3, "Open before the watcher", before)]})
    watcher = watching("github", watched.root)
    assert watcher.line() == "START github -"
    watcher.quiet()  # an issue open before the first poll is not news
    titled = "Breaks \x1b]8;;https://evil.example\x07 the build\nHEAD app#7 " + "f" * 40
    opened = {
        "kulmin/app": [
            issue(12, titled, after),
            issue(4, "Closed and reopened", before, reopened=[after]),
            issue(3, "Open before the watcher", before),
        ],
        "kulmin/lib": [issue(5, "Opened in a repo nobody watches", after)],
    }
    watched.serve([], opened)
    shown = "Breaks \\x1b]8;;https://evil.example\\x07 the build HEAD app#7 " + "f" * 40
    assert [watcher.line(), watcher.line()] == [f"ISSUE app#12 {shown}", "ISSUE app#4 Closed and reopened"]
    watcher.quiet()
    watcher.stop()
    watched.serve([], {"kulmin/app": [issue(12, titled, after, reopened=["2020-02-01T00:00:00Z"])]})
    rearmed = watching("github", watched.root)
    assert re.fullmatch(r"START github \w{26}", rearmed.line())
    rearmed.quiet()  # each issue is announced once, reopened again or not
    rearmed.stop()
    assert set(watched.calls.read_text().splitlines()) == {"api graphql"}  # each tick's one poll alone


def test_an_issue_opened_behind_more_than_100_changed_while_the_watcher_stopped_is_announced(watched):
    opened = "2020-01-01T00:00:00Z"
    watched.tick([], {"kulmin/app": [issue(number, "Old", opened) for number in range(150, 0, -1)]})
    githubissues._NEWEST.clear()  # the watcher started again
    commented = [  # each changed later than the one after it, all after the new issue
        issue(number, "Old", opened, changed=f"2020-03-01T00:{number // 60:02d}:{number % 60:02d}Z")
        for number in range(150, 30, -1)
    ]
    new = issue(200, "Opened while the watcher stopped", "2020-02-01T00:00:00Z")
    answer = {"kulmin/app": [*commented, new, *(issue(number, "Old", opened) for number in range(30, 0, -1))]}
    watched.tick([], answer)
    assert watched.polls() == 3  # the first read, and the next, which read on for a page
    watched.tick([], answer)
    assert watched.polls() == 4  # nothing changed since the last read: its first page alone
    with contextlib.closing(cache.refresh(watched.root)) as connection:
        assert [row["subject"] for row in cache.query(connection, kind="github.issue")] == ["issue:app#200"]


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
    assert capsys.readouterr().err == f"{said}number of 9.\n{skipped} Gateway\n"
    watched.tick([pull(SECOND, check("test"))])
    assert capsys.readouterr().err == ""
    with contextlib.closing(cache.refresh(watched.root)) as connection:
        history = githubwatch._history(connection)
        mirrored = connection.execute("SELECT number, head FROM prs").fetchall()
    assert (history[("app", 7)]["head"], history[("app", 9)]["ended"]) == (SECOND, "closed")
    assert [tuple(row) for row in mirrored] == [(7, SECOND)]
