---
name: steward-merge
description: Merge readiness for a steward PR - gate verdict, CI and conflict check agreeing on one commit, threads, signatures, no stacks, cancelling red runs, squash with --match-head-commit and the merge record. Use before every merge.
---

# Steward merge

The coordinator merges, and only when every check below agrees **on the same commit**. A verdict, a green run
and a clean conflict check on three different heads prove nothing about the head that lands.

## Merge readiness

Read the PR once, then check each item against its head SHA:

```sh
gh pr view <N> --json headRefOid,baseRefName,isDraft,state,mergeStateStatus,body
```

1. **A gate at the current head:** a gate review attached to `headRefOid` whose first line is exactly
   `Gate verdict for <headRefOid>: CLEAN` (the form in `steward-gate` step 8), found with
   `gh api --paginate repos/<owner>/<repo>/pulls/<N>/reviews --jq '.[] | select(.commit_id == "<headRefOid>")
   | .body | split("\n")[0]'`. A verdict on an earlier head does not count, however small the delta.
2. **CI green on that head**, per the latest check run for `headRefOid` (`gh pr checks <N>`), not an earlier
   run and not a rerun of a superseded head.
3. **No conflict:** the PR is up to date with `baseRefName`, or proven disjoint from it. After a fetch, with
   `<mb>` from `git merge-base origin/<base> <head>`, the paths both sides changed are
   `comm -12 <(git diff --name-only <mb> origin/<base> | sort) <(git diff --name-only <mb> <head> | sort)`.
   An empty list is disjoint, and the PR may merge behind the base without a rebase; any shared path means
   the PR is updated and gated again, because a clean textual merge proves nothing about the combined
   behaviour. Recompute any path list pinned to the old base.
4. **0 unresolved review threads,** recounted with pagination (`gh api graphql --paginate` over
   `reviewThreads`), never from the first page alone.
5. **Signed:** every commit on the PR is verified
   (`gh api --paginate repos/<owner>/<repo>/pulls/<N>/commits --jq '.[].commit.verification.verified'`).
6. **Not a draft,** and the PR links its issue (`Closes #N` or `Refs #N`).
7. **The body states the net lines added and removed and a one-line reason for each new file** (the
   simplicity rule in the `steward-lane` contract). A PR without them goes back to its author.

Then verify that the pushed commits did not reverse an earlier decision or finding: read the delta since the
gated head, not the PR title.

## Merging

The merge is a GitHub write: pace it (`steward-lane` › Rules).

Squash, pinned to the head you checked, and carry the merge record into the commit:

```sh
gh pr merge <N> --squash --match-head-commit <sha> --subject "<title> (#<N>)" --body-file <record>
```

The record is the PR's summary, its net line count, the one-line reason for each new file, the gate
verdict's head SHA and the `Closes`/`Refs` line. `--match-head-commit` makes GitHub refuse the merge if the
head moved after your check; when it refuses, start the readiness list again on the new head.

## Rules

- **No stacks.** Each PR branches from the base and merges into it; a PR never targets another PR's branch.
  Use a native stack only when there is no other way. "what did i tell you about stacks?"
- **Cancel red runs.** When one CI check goes red, cancel the rest of that run (`gh run cancel <id>`), and
  never rerun a superseded head. "when 1 CI check goes red in a PR you do not finish the workflow to the end
  ... that PR can never complete anyways"
- **Fewer, faster CI jobs.** Prefer folding a check into an existing job over adding a runner. "i hate it,
  more runners = more costs coz each runner needs bootstrapping"
- **Recompute after every merge.** Another PR's merge changes the base: re-run the conflict check for every
  open PR you own before merging the next.
