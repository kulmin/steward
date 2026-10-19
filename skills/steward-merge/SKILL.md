---
name: steward-merge
description: Merge readiness for a steward PR - gate verdict, CI and conflict check agreeing on one commit, threads, signatures, no stacks, cancelling red runs, squash with --match-head-commit and the merge record. Use before every merge.
---

# Steward merge

The coordinator merges, and only when every check below agrees **on the same commit**. A verdict, a green run
and a clean conflict check on three different heads prove nothing about the head that lands.

## Merge readiness

You run in the project root, a local git repository with no remote and no code: every `gh` command names
the repository with `-R <owner>/<repo>`, and every `git` command runs in its checkout with
`git -C src/<repo>`. Read the PR once, then check each item against its head SHA:

```sh
gh pr view <N> -R <owner>/<repo> --json headRefOid,baseRefName,isDraft,state,mergeStateStatus,body
```

1. **The latest gate on the current head is CLEAN:** of the gate reviews attached to `headRefOid` and posted
   by `<login>`, the account every lane runs as (`gh api user --jq .login`), the last one's first line is
   exactly `Gate verdict for <headRefOid>: CLEAN` (the form in `steward-gate` step 8). This prints the last
   of them in posting order:

   ```sh
   gh api --paginate repos/<owner>/<repo>/pulls/<N>/reviews --jq '.[]
     | select(.commit_id == "<headRefOid>" and .user.login == "<login>")
     | .body | split("\n")[0] | select(startswith("Gate verdict for <headRefOid>: "))' | tail -n 1
   ```

   A review by any other account is not a gate, whatever its text. A later CHANGES REQUESTED on the same
   head overrides an earlier CLEAN, and a verdict on an earlier head does not count, however small the
   delta.
2. **CI green on that head**, per the latest check run for `headRefOid`
   (`gh pr checks <N> -R <owner>/<repo>`), not an earlier run and not a rerun of a superseded head.
3. **No conflict:** the PR is up to date with `baseRefName`, or proven disjoint from it. The paths both sides
   changed are:

   ```sh
   git -C src/<repo> fetch
   mb=$(git -C src/<repo> merge-base origin/<base> <head>)
   comm -12 <(git -C src/<repo> diff --no-renames --name-only "$mb" origin/<base> | sort) \
     <(git -C src/<repo> diff --no-renames --name-only "$mb" <head> | sort)
   ```

   `--no-renames` lists a rename as both its old and its new path, so a file the base edits and the PR
   renames is shared. An empty list is disjoint, and the PR may merge behind the base without a rebase; any
   shared path means the PR is updated and gated again, because a clean textual merge proves nothing about
   the combined behaviour. Recompute any path list pinned to the old base. Note the base you checked,
   `git -C src/<repo> rev-parse origin/<base>`, as `<base-sha>`.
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

Squash, pinned to the head and the base you checked, and carry the merge record into the commit:

```sh
base=$(git -C src/<repo> ls-remote origin refs/heads/<base> | cut -f1)
subject="$(gh pr view <N> -R <owner>/<repo> --json title --jq .title) (#<N>)"
if [ "$base" = <base-sha> ]; then
  gh pr merge <N> -R <owner>/<repo> --squash --match-head-commit <sha> \
    --subject "$subject" --body-file <record>
else
  echo "base moved to $base"
fi
```

The record is the PR's summary, its net line count, the one-line reason for each new file, the gate
verdict's head SHA and the `Closes`/`Refs` line. `--match-head-commit` makes GitHub refuse the merge if the
head moved after your check, and the base test skips it if the base moved: either way, start the readiness
list again. The title reaches `gh` through a variable, never typed into the command, because anyone who can
edit the PR chooses it and the shell would run a `$(...)` inside it.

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
