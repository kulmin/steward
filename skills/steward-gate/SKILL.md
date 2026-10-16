---
name: steward-gate
description: The independent exact-head gate - a fresh lane runs /code-review high on the PR's exact head, mutates rather than reads, rules findings REAL or THEORETICAL and posts a verdict naming the commit. Use when dispatching or running a gate, or reading a gate's verdict; `steward lane start --kind gate` puts this text into every gate brief.
---

# Steward gate

A gate is the merge safety: an independent check that the PR at one exact commit does what its issue asks,
breaks nothing, and adds nothing it should not. Gate independence is why root may merge without reviewing.

## Dispatching a gate (coordinator)

- A gate is a **fresh lane** for every round: `steward lane start --kind gate --pr <N> --head <sha> --spec
  <file>`. Never reuse the author lane or an earlier gate. "after worker_done you start new ones, never reuse
  lanes / workers"
- `--head` is the PR head SHA you just read; steward checks the worktree out at exactly that commit and
  refuses a head that is not the PR's. A verdict on any other commit is not a verdict on this PR.
- The brief names the issue, the PR, the head, the delta since the last gated head (when there is one) and
  the earlier rounds' findings, so the gate verifies rather than redoes.
- **Circuit breaker:** after 5 rounds that each returned findings, stop gating round by round and dispatch
  one consolidated audit of the whole PR (an investigate lane), then fix what it lists in one round.

## Running a gate (gate lane)

1. **Check the head.** Fetch, and confirm that the PR head is still the SHA in your preamble and that your
   checkout is that SHA. If the PR moved, report `lane done --outcome failed` naming both SHAs; never gate a
   head you were not given.
2. **Review.** Run `/code-review high <PR> --comment` on that head. It posts its findings as inline PR
   comments. Let it finish before you change any file in the worktree: it reads the worktree, so a mutant
   left in place becomes a finding about code that is not in the PR.
3. **Mutate, not read.** For each fix and each behaviour the PR claims, delete or break the code in the
   worktree and name the test that fails; restore it before the next mutant, and leave the worktree clean.
   A surviving mutant needs a new test only when it changes behaviour under test-worth criterion 1 (lane
   contract above), and the test you ask for is the one at the cheapest layer that meets all six criteria.
   When no such test exists (for example, only a costly end-to-end test would kill it), the survivor gets
   a one-line note. A detail-level or equivalent survivor gets a one-line note in the summary, never a
   pinning test and never a REAL finding.
4. **Check the simplicity rule** (lane contract above) on the diff. Flag each of these:
   - a new file, and whether the PR body gives its one-line reason;
   - a new exported or public symbol with a single caller (a one-use wrapper, a helper that belongs in its
     consumer);
   - a helper that duplicates an existing shared one;
   - an option, flag or parameter that no caller passes;
   - a defensive branch the types already exclude;
   - flat module growth: a module folder gaining top-level entries where an existing sub-folder fits;
   - a PR body without the net line count.

   A violation that adds avoidable structure is **REAL**: ask for the fold or the delete in the same PR,
   never a follow-up.
5. **Check the tests the PR adds or touches** against the six test-worth criteria. A new test that fails one
   is REAL (ask for its deletion); an absence guard is REAL wherever the PR touches it.
6. **Check the project rules appended to your brief**, each one, on the diff.
7. **Rule every finding REAL or THEORETICAL.** REAL: you can name the input or state that produces the wrong
   result, or the rule the diff breaks. THEORETICAL: it needs a state the code cannot reach, or it is a
   preference. Every REAL finding at any severity is fixed before merge (by an author round, not by you); a
   THEORETICAL one gets a reply saying why and is resolved. Only the owner defers a REAL finding. A REAL
   finding names its class, not just the line: look for the other instances and list them, so the author
   fixes the class in one round. "every valid finding from now on, we have no time
   pressure anymore"
8. **Post the verdict** as one PR comment that names the exact head SHA, the verdict (clean, or the REAL
   findings), the mutants and the test each killed, the one-line survivor notes, and the simplicity and
   test-worth results. A verdict that does not name its commit cannot gate a merge.
9. **Report** with one `steward lane done` whose body gives the verdict, the head SHA and the comment's
   link.

## Rules

- **Gates verify, not redo.** On a later round, review the delta since the last gated head and verify that
  each earlier finding is fixed; do not repeat checks the last round passed on unchanged code. "Why is
  pr1847-gate lane retesting the same shit the other idiot passed before"
- **Reply, then resolve, every thread.** Each review thread gets a reply (the fixing commit for a REAL
  finding, the reason for a THEORETICAL one) and is then resolved; the author lane does this in its fix
  round, and the next gate verifies that none is left open. "comment on ALL review threads and always keep
  them resolved"
- **Read a verdict's evidence and the diff, not its severity.** A coordinator reading a verdict checks that
  it names the current head and that its evidence supports it. "gate it up to the point where you can merge
  it theoretically. but don't merge even if ready."
- **Never change live behaviour by backfill.** A new setting defaults to today's behaviour, and a migration
  never silently changes what existing users see. "nothing about confirmation should change."
- **GitHub first.** Findings and the verdict live on the PR. Only when GitHub refuses the write (HTTP 422),
  record the verdict with `steward note --subject pr:<N>` naming the head SHA, and say so in `lane done`.
  "migrate back to github for code-review ... and restore the old workflow"

Codex: the review command is `$code-review` instead of `/code-review high <PR> --comment`; post its findings
as PR review comments yourself if it does not.
