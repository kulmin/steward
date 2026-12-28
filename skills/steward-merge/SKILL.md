---
name: steward-merge
description: Merge readiness for a steward PR - gate verdict, CI and conflict check agreeing on one commit, threads, signatures, no stacks, cancelling red runs, `steward pr merge` and the merge record. Use before every merge.
---

# Steward merge

The coordinator merges, and only when every check below agrees **on the same commit**. A verdict, a green run
and a clean conflict check on three different heads prove nothing about the head that lands.

## Merge readiness

You run in the project root, a local git repository with no remote and no code: every `gh` command names
the repository with `-R <owner>/<repo>`, and every `git` command runs in its checkout with
`git -C src/<repo>`. Check the PR with one command, which writes nothing to GitHub:

```sh
steward pr ready <N>
```

It prints `READY: PR #<N> at <sha>, gated CLEAN by <sources>, its base at <base-sha>. The base: <base>` and
exits 0, or prints one `BLOCKED` line per check that fails and exits 1. Run it again after anything changes;
never merge on an earlier READY. A gh read that fails refuses, and prints no READY. It checks, all on the
head GitHub names now:

1. **The latest gate on the head is CLEAN, from each source that has one:** of the submitted reviews on
   that head by the account every lane runs as (`gh api user`) whose first line starts
   `Gate verdict for <sha>: `, the last in GitHub's order reads exactly `Gate verdict for <sha>: CLEAN` (the
   form in `steward-gate` step 8); of the verdicts `steward gate record` recorded on it, the last in the log's
   order (DESIGN §3, which clock skew cannot change) reads `clean`. At least one source has a verdict, and
   `<sources>` names each it used. No clock is compared across the two, so a recorded `changes-requested`
   blocks until a later recorded `clean`, and a GitHub CHANGES REQUESTED until a later GitHub CLEAN. A
   review by any other account is not a gate, and neither a PENDING review, which no one else sees, nor a
   verdict on an earlier head counts, however small the delta.
2. **CI passed on that head,** by the rule `steward pr wait` reads it by, from GitHub, never the cache's
   `prs` mirror, which a lane may write: no latest attempt of a check on it failed (a commit status by its
   context, an Actions check run by its name, workflow id and event, any other check run by its name and
   app: a key at least as fine as the one `gh pr checks` keeps, which takes a workflow by its name and reads
   no app, so it never merges two checks gh keeps apart), and every check the repo's `checks` in
   project.toml names succeeded, was skipped or was neutral; with no `checks`, every check seen did and none
   appeared or completed in the last `checks_settle` seconds (60), by GitHub's times, so a check that starts
   after that window is missed. With the repo's `checks_app`, a commit status or another app's run under a
   name in `checks` is as if it were not there; every workflow of the repository runs as the same app,
   `github-actions`, on any branch, so one that may write checks can still make a run of that name.
3. **No conflict:** the PR is up to date with its base, or no path changed on both sides since their merge
   base, a rename counting as both its paths, as GitHub's compare API lists them, never the checkout's git
   data, which a lane may write. A shared path means the PR is updated and gated again, because a clean
   textual merge proves nothing about the combined behaviour; so does a side that lists 300 files, the most
   GitHub lists.
4. **0 unresolved review threads,** counted over every page.
5. **Signed:** every commit the PR's head has and its base lacks is verified, up to 10,000, the most
   GitHub's compare API lists: a PR past that is BLOCKED and must be split, as the rest go unchecked. When
   GitHub does not list them all within 60 s, the check refuses: run it again, or split the PR.
6. **Open, not a draft,** and the body links its issue (`Closes #N` or `Refs #N`).
7. **The body states the net lines added and removed:** a line with the word net and a signed count, or
   with a count added and one removed and the word lines. This check is a heuristic aid, because you read
   every body when writing the merge record. Read the one-line reason for each new file yourself (the
   simplicity rule in the `steward-lane` contract); a PR without them goes back to its author.
8. **No attribution line** in the body (`Co-Authored-By:`, `Generated with`): the owner allows none.

Then verify that the pushed commits did not reverse an earlier decision or finding: read the delta since the
gated head, not the PR title.

## Merging

The merge is a GitHub write: pace it (`steward-lane` › Rules). Whether to merge, and the record's text, are
yours; the command does the rest:

```sh
steward pr merge <N> --record <file>
```

It runs every `pr ready` check above, and checks the record: a `Closes #N` or `Refs #N` line, the net lines,
no attribution line, no issue the merge would close that the record, the title or the body only refs (any
issue a `Refs` link lists), as partly done, no control or format character in the record or the title, and no
secret. The merge closes the issues GitHub links to the PR (by a closing keyword in its body, or by hand in
the Development sidebar), read from GitHub, and those a closing keyword (`Closes`, `Fixes`, `Resolves` and
their forms) in the record or the title links; an issue is its repo, by the name GitHub gives it now (after a
rename or a transfer), and its number, in any form GitHub links one (`#N`, `<owner>/<repo>#N`, `GH-N` or the
URL), so `#013` is `#13`. Each failure prints a `BLOCKED` line and nothing merges. When all pass, it squashes
with `--match-head-commit` at the head it checked, the PR's title and number the subject (one argument, never
through a shell, since anyone who can edit the PR chooses the title) and the record the body, and prints
`MERGED: PR #<N> at <sha>, squashed onto its base at <base-sha>`. It refuses, merging nothing, when what
GitHub reads as it merges changed since its check: the PR's base branch or that branch's SHA, its head, its
title, its body or the issues linked to it; GitHub refuses a head that moves after that.
Either way, run it again. `--record -` reads the record from stdin.

The record is the PR's summary, its net line count, the one-line reason for each new file, the gate
verdict's head SHA and the `Closes`/`Refs` line.

## Rules

- **No stacks.** Each PR branches from the base and merges into it; a PR never targets another PR's branch.
  Use a native stack only when there is no other way. "what did i tell you about stacks?"
- **Cancel red runs.** When one CI check goes red, cancel the rest of that run
  (`gh run cancel <id> -R <owner>/<repo>`), and never rerun a superseded head. "when 1 CI check goes red in a
  PR you do not finish the workflow to the end ... that PR can never complete anyways"
- **Fewer, faster CI jobs.** Prefer folding a check into an existing job over adding a runner. "i hate it,
  more runners = more costs coz each runner needs bootstrapping"
- **Recompute after every merge.** Another PR's merge changes the base: re-run the conflict check for every
  open PR you own before merging the next.
