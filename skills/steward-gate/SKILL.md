---
name: steward-gate
description: The independent exact-head gate - a fresh lane runs /code-review high on the PR's exact head, mutates rather than reads, rules findings REAL or THEORETICAL and posts one verdict review naming the commit. Use when dispatching or running a gate, or reading a gate's verdict; `steward lane start --kind gate` puts this text into every gate brief.
---

# Steward gate

A gate is the merge safety: an independent check that the PR at one exact commit does what its issue asks,
breaks nothing, and adds nothing it should not. Gate independence is why root may merge without reviewing.

## Dispatching a gate (coordinator)

- A gate is a **fresh lane** for every round (`steward-dispatch` › Before you dispatch 4):
  `steward lane start --kind gate --pr <N> --head <sha> --model opus --effort high --spec <file>`.
- `--head` is the PR head SHA you just read; steward checks the worktree out at exactly that commit and
  refuses a head that is not the PR's.
- The brief names the issue, the PR, the head, the delta since the last gated head (when there is one) and
  the earlier rounds' findings, so the gate verifies rather than redoes.
- **Circuit breaker:** once the PR's last 3 gated heads each got CHANGES REQUESTED, `steward lane start
  --kind gate` refuses until one audit of the whole PR (`steward lane start --kind investigate --pr <N>
  --model <family> --effort <effort> --spec <file>`), started after them, reports done;
  then fix what it lists in one round and gate that head.

## Running a gate (gate lane)

1. **Check the head.** Once your preamble's setup ran, fetch, and confirm that the PR head is still the SHA
   in your preamble and that your checkout is that SHA with no tracked file changed. If the PR moved, or
   setup changed the checkout, report `lane done --outcome failed` naming both SHAs or the change; never
   gate a head you were not given.
2. **Review.** Run `/code-review high <PR>` on that head, without `--comment`: that flag posts one write per
   finding, which the pacing rule (lane contract above) forbids. Its findings go into the verdict review in
   step 8. Let it finish before you change any file in the worktree: it reads the worktree, so a mutant left
   in place becomes a finding about code that is not in the PR. On a later round, review the delta since the
   last gated head and every caller and reader of what it changes; reopen anything outside it only with new
   evidence of harm, whatever the brief asks.
3. **Mutate, not read.** For each fix and each behaviour the PR claims, delete or break the code in the
   worktree and name the test that fails; restore it before the next mutant. Leave the worktree clean
   through step 9, with no mutant and no scratch file in it. A surviving mutant needs a new test only when it
   changes behaviour under test-worth criterion 1 (lane contract above), and the test you ask for is the one
   at the cheapest layer that meets all six criteria.
   When no such test exists (for example, only a costly end-to-end test would kill it), or the survivor is
   detail-level or equivalent, it gets a one-line note in the summary, never a pinning test and never a
   REAL finding.
4. **Check the diff and PR body** against the lane contract's **Simplicity at the source** section. Every
   violation of it, DRY, KISS or any numbered rule, is **REAL** and requires a **CHANGES REQUESTED** verdict.
   Specify the shared, simpler or cleaner form the author must use in this PR. For a visible change, judge its
   before and after screenshots as the owner would: an ugly or out-of-place result is REAL. "What is this
   ugly piece of garbage?" What else the body says is a finding only when it is untrue or breaks a rule of the
   lane contract, the project or the issue, never because it could say more. Keep the body as you read it in
   your `Scratch` folder, for step 7.
5. **Check the tests the PR adds or touches** against the six test-worth criteria. A new test that fails one
   is REAL (ask for its deletion); an absence guard is REAL wherever the PR touches it.
6. **Check the project rules appended to your brief**, each one, on the diff.
7. **Rule every finding REAL or THEORETICAL.** REAL: you can name the input or state that produces the wrong
   result, or the rule the diff breaks. THEORETICAL: it needs a state the code cannot reach, or it is a
   preference. Then rule each REAL finding by one test: it is **pre-existing** when the same input fails the
   same way on the base branch (show it by running that commit: lane contract, **Clean up after yourself**)
   and the PR neither makes it worse nor relies on it; every other REAL finding is **new**. Every new REAL
   finding at any severity is fixed before merge (never by you), and only the owner defers one; a pre-existing
   one blocks nothing and goes under its own heading, for the coordinator to file (owner, 2026-12-19), or as
   "known: #N" when it matches an open issue your brief names. A REAL finding names its class, not just the
   line: look for the other instances and list them, so the author fixes the class in one round. "every
   valid finding from now on, we have no time pressure anymore"

   **When the PR body's text alone needs a cure,** with no new REAL finding in code, tests or docs, ask the
   coordinator to correct it before you post. Ask once, with every such finding: the text as it stands, its
   replacement (the text to add where some is missing, none where it only has to go), checked as you check
   a finding, and what shows both. Write the question to a file in `Scratch` and pass it as
   `--question "$(cat <file>)"`, then repeat `steward lane ask --resume <id> --wait <s>`, `<s>` below your
   tool's time limit, until the reply or 20 minutes after the ask.
   - On the reply, check the head again (step 1) and compare the body with the one you kept. Read each changed
     line, asked for or not, as in step 4, and rule each finding the reply declines again, on the evidence it
     gives. Then post by what the body says now: CHANGES REQUESTED when it still holds a finding, an old or a
     new one, else CLEAN.
   - Without a reply by then, post CHANGES REQUESTED with the findings you asked about.
8. **Post the verdict** as one pull-request review, which is one write: `commit_id` the head, `event`
   `COMMENT`, the verdict as `body` and no `comments`. Every finding goes in the body with its file and line:
   an inline comment opens a thread that blocks the merge until someone resolves it, even under a CLEAN
   verdict, and one on a line outside the diff makes GitHub refuse the whole review. The body goes in on
   stdin, never through a file in the worktree, which `steward lane retire` would then refuse to remove. It
   keeps this form, with `<sha>` the full 40-character head SHA, so `steward-merge` can find it and the owner
   can check every ruling:

   ```sh
   gh api repos/<owner>/<repo>/pulls/<N>/reviews -f commit_id=<sha> -f event=COMMENT -F body=@- <<'EOF'
   Gate verdict for <sha>: CLEAN   (or: CHANGES REQUESTED, only for a new REAL finding)

   ## REAL
   - <file>:<line>: <the input or rule it breaks, its class and every instance>   (or: None.)

   ## PRE-EXISTING
   - <file>:<line>: <the input, and why it is pre-existing by step 7>   (or: known: #N, or: None.)

   ## THEORETICAL
   - <file>:<line>: <finding>: <why the state cannot happen, or why it is a preference>

   ## Evidence
   <each mutant and the test that killed it; one-line survivor notes; simplicity and test-worth results>
   EOF
   ```

   When GitHub refuses that write twice (the pacing rule in the lane contract above), record the verdict
   instead. When the head already holds a recorded verdict (`steward gate show <N>`), record yours as well as
   posting the review, so that source's latest is yours: a recorded `changes-requested` lifts only by a later
   recorded `clean`. Record with the same body on stdin: `steward gate record <N> --head <sha> --verdict
   clean` (or `changes-requested`) `--body-file - <<'EOF'`. It refuses a head that is not the PR's head now,
   or not the one you checked out. Then `steward pr ready` and the coordinator (`steward gate show <N>`) see
   the verdict. `pr ready` reads each source's latest verdict on the head, the reviews' and the recorded
   ones', and passes only when each is CLEAN: a recorded CLEAN never lifts a CHANGES REQUESTED review, nor the
   reverse.
9. **Report** with one `steward lane done` whose body gives the verdict, the head SHA and the review's
   link, or that `steward gate record` recorded it, with the event id it printed.

## Rules

- **Gates verify, not redo.** Check that the author's evidence matches the head rather than producing it
  again, and test by hand only behaviour nobody has tested yet. On a later round, within step 2's delta,
  verify that each earlier finding is fixed and no thread is left open (`steward-lane` › Rules); do not
  repeat checks the last round passed on unchanged code. "Why is [the] gate lane retesting the same shit
  the other idiot passed before"
- **Read a verdict's evidence and the diff, not its severity.** A coordinator reading a verdict checks that
  its evidence supports it, on the PR or, for a recorded one, in `steward gate show <N> --body`. "gate it up
  to the point where you can merge it theoretically. but don't merge even if ready."
- **Never change live behaviour by backfill.** A new setting defaults to today's behaviour, and a migration
  never silently changes what existing users see. "nothing about confirmation should change."
- **GitHub first.** Findings and the verdict live on the PR; only a verdict review GitHub refuses twice goes
  to `steward gate record` instead, and once a head holds a recorded verdict, every later gate on it records
  its verdict too (step 8). "migrate back to github for code-review ... and restore the old workflow"

Codex: no review command takes a PR on Codex, so step 2 is a review you make yourself, in your own turn.
Start no `codex` of your own: Codex's built-in review takes no PR, fails in a plain gate's sandbox, and starts
without your launch's flags. In place of step 2, with every other step as written:
- **Read the exact head.** `gh api repos/<owner>/<repo>/pulls/<N> --jq .base.ref,.body` gives the base and
  the PR body, and `gh api repos/<owner>/<repo>/issues/<issue> --jq .body` the issue it names. Then
  `git fetch origin <base>`, `git log --oneline refs/remotes/origin/<base>..HEAD` and the whole of
  `git diff refs/remotes/origin/<base>...HEAD`, three dots, so you see only the PR's changes, each by its
  full ref, which no local branch or tag of the same short name shadows. Read each changed file
  around every hunk, the callers of each changed function (`git grep -n <name>`, tests included) and the
  tests that cover it.
- **Find.** For each hunk, look for the input, state or order that makes it wrong: an edge it misses (empty,
  absent, a link, an error path, a concurrent caller), a caller it breaks, what the issue or a rule asks
  that it does not do, and a test that cannot fail. Note each candidate with its file and line.
- **Probe.** Show a candidate's input by the tests of the changed code, by a probe script in
  your `Scratch` folder, never in the worktree, or by a mutant (step 3). Step 7 alone rules it, as for any
  gate.
