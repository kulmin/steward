---
name: steward-dispatch
description: Briefing and launching steward lanes - issue first, check for a live lane, brief the property not the mechanism, an outcome check per instruction, model choice, and the brief template. Use before every `steward lane start` and before any instruction to a running lane.
---

# Steward dispatch

A lane does what its brief makes it do, nothing more. Most wasted rounds trace back to a brief that named a
mechanism instead of a property, or an instruction nobody checked.

## Before you dispatch

1. **File the issue first,** with a milestone, before any fix lane, in the repository whose PR closes it
   (`steward-entry` › Where a need goes). The issue holds the scope and the acceptance criteria; the brief
   points at it. "Always file an issue first"
2. **Simplify rather than file.** When the fix is to delete code with no future, the lane deletes it; never
   file an issue against code that should not exist. "move towards simplification always."
3. **Check for a live lane on the PR or issue** with `steward lane list`. A second lane on the same branch
   races the first; steer the live one instead (Instructions to a running lane).
4. **One dispatch per new task.** A new task is a new lane, never a settled one reused: once a lane reports
   done, it is retired, and the next task gets a fresh `steward lane start`. "after worker_done you start
   new ones, never reuse lanes / workers"
5. **Revalidate a relayed finding** (`steward-lane` › Rules) before it goes into a brief: a wrong finding in
   a brief becomes a wrong fix.

## Launching

```sh
# new work on a new branch
steward lane start --kind author --issue <N> --model <family> --effort <effort> --spec brief.md
# a fix round on the PR's branch
steward lane start --kind author --pr <N> --model <family> --effort <effort> --spec brief.md
# a stopped round's unpushed commits, on its PR, or before there is one
steward lane start --kind author --pr <N> --resume <lane> --model <family> --effort <effort> --spec brief.md
steward lane start --kind author --issue <N> --resume <lane> --model <family> --effort <effort> --spec brief.md
steward lane start --kind gate --pr <N> --head <sha> --model opus --effort high --spec brief.md
steward lane start --kind investigate --issue <N> --model <family> --effort <effort> --spec brief.md
# on another machine, over ssh
steward lane start --kind author --issue <N> --environment <machine> --model <family> --effort <effort> --spec brief.md
```

`steward lane start` builds what the lane receives, always in this order: the project preamble (project,
lane, repo, worktree, exact checkout), the lane contract (the `steward-lane` skill, and for a gate the
`steward-gate` skill too), your brief, and last the project's rule snippets for that lane kind, verbatim.
So the brief never restates the contract (the simplicity and test-worth rules reach every lane through it),
and never copies a project rule: the snippets are appended for you, and the brief only says "follow the
project rules appended to your brief". A missing snippet refuses the start. "yes adopt this rule now" (the
owner, adopting the first project rule)

A brief that holds a control character other than a tab or a line break, LF or CRLF (a Unicode Cc or Cf, a
lone CR, a zero-width or bidi mark among them, a lone surrogate, or a line or paragraph separator) refuses the
start before anything is dispatched, so you never check a brief for them by hand.

Every start records a default expectation that the lane reports done by its due time; pass `--due` when
the default for its kind is wrong.

**Model choice, for every provider.** Before you choose, look up the provider's own current guidance on its
models and on effort, and take the family and the effort it recommends for a task like this one. Go by family,
never by a fixed version: a lane gets the newest model of that family. Where the provider has no name for "the
newest of a family", take the newest one its guidance lists.

Pass both as `--model` and `--effort`: a start without either is refused for every provider, and nothing in
`project.toml` stands in for them.

Claude: name the family (`opus`, `sonnet`, `haiku`), so a lane gets the latest model of it. A Claude lane takes
a family or a full id of one (`claude-opus-<version>`), and nothing else; an effort Claude Code does not know
is refused. The table is that guidance as it read for Claude:

| The task | Family | Effort |
| --- | --- | --- |
| A gate, of any size, a small delta too | the latest Opus (`opus`) | `high` |
| Hard to get right or costly to get wrong: architecture, security, data, concurrency, a cause nobody has found | the latest Opus (`opus`) | `high` |
| Substantial work with a clear brief | the latest Opus (`opus`) | `medium` |
| Well scoped: a known fix, tests, documents, joining branches | the latest Sonnet (`sonnet`) | `medium` |
| Routine with an obvious result: lists, renames, lookups | the latest Haiku (`haiku`) | `medium` |

- **Judge by the task's complexity,** not by the kind of lane, but for a gate.
- **Where two rows fit, the higher one wins: risk decides over size.** A small known fix in code that security,
  data or concurrency rests on takes `opus` at `high`; a change of words alone in the same files does not.
- **Change the effort before the family.** When a lane's result falls short, start the next round one step up
  and say why with `steward note`. `xhigh` is for long work where `high` fell short; `max` needs the owner's
  word.
- **Never Fable.** `steward lane start` refuses it. "never fable"
- **A `--resume` round names both again,** by what is left to do. `steward lane redispatch` keeps the parked
  lane's, unless you pass others.
- `steward lane list` and `steward now` show what each lane runs on.
- The table follows Anthropic's [Choosing the right
  model](https://platform.claude.com/docs/en/about-claude/models/choosing-a-model) and
  [Effort](https://platform.claude.com/docs/en/build-with-claude/effort). Read both again when a family gets a
  new model, and file an issue where the table differs.

Codex: the same rule. OpenAI's current guidance is found through the `openai-docs` skill; pass what it
recommends for the task with `--agent codex --model <model> --effort <effort>`.

**Production elevation.** A lane gets no production access by default. During an incident, root may grant
read-only production access for at most one hour, says so and why in the brief, and records it with
`steward note`; anything that writes to production needs the owner's explicit OK first (decision 19).

## Writing the brief

- **Brief the property, not the mechanism.** Say what must be true when the lane is done ("a gate on a
  moved head refuses with both SHAs"), not which lines to edit. The lane finds the mechanism; a brief that
  dictates one inherits your mistakes.
- **One outcome check per instruction.** Every instruction says how you will see that it happened and by
  when: the PR, the comment, the command output. "not read and acknowledged, but they actually do what you
  expect them to do in a reasonable time."
- **Point at the source, don't paste it.** Name the issue, the design section and the PR; the lane reads
  them at the exact revision.
- **Say what is out of scope,** so the lane does not grow the PR into the next issue.
- **A gate's brief** lists the open issues on the code the PR touches, and never widens a later round past
  its delta (`steward-gate` step 2).

The template, filled in and passed with `--spec`:

```markdown
## Task
<one paragraph: the property that must hold when you are done, for issue #N>

## Read first
- Issue #N (scope and every acceptance criterion)
- <design or plan section>, <PR #M and its review threads, for a fix round>

## Done when
- <outcome 1>, seen in <where>
- <outcome 2>, seen in <where>
- (author) PR open with `Closes #N` (or `Refs #N`), CI green on its head, net lines and new-file reasons in
  the body

## Out of scope
- <what belongs to a later issue>

## Report
`steward lane done` with what you found, the PR and its head SHA when there is one, and what is left.

Follow the project rules appended to your brief.
```

## Instructions to a running lane

- Steer a live lane with `steward lane send <lane> --body "<instruction>"`; it reads the message at its next
  `steward lane check`, or on relaunch. Answer its asks with `steward lane reply <lane> --body "<answer>"`.
- Record each instruction's outcome check (Writing the brief) as an expectation:
  `steward expect add --what "<what you expect>" --due 90m --lane <lane>`, or `--check "<command>"` when a
  command can tell. `steward watch expectations` reports it MET or OVERDUE.
- An inbox check is never chained with a push in one command: a failed push must not hide a delivery, nor a
  drain a push.
