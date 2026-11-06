---
name: steward
description: Entry point for a steward project - who is root and who is a lane, what authority each has, which skill to load next, how project rules arrive, and how to talk to the owner. Use at session start as the coordinator or a lane of a steward project, and after every compaction.
---

# Steward

Steward runs a software project with AI agents: a coordinator (root) dispatches lanes, each lane works in
its own worktree and reports back, and every change goes issue → PR → independent gate → merge. The project's
state is an event log that `steward` commands write and read; nothing important lives only in a session.

## Who you are

Run `steward doctor`. Its `role` line says which you are:

- **coordinator** (root): the session in the project root. Load `steward-coordinator` now; load
  `steward-dispatch` before every lane start or instruction to a lane, `steward-gate` when dispatching a gate
  or reading a verdict, `steward-merge` before every merge, and `steward-portability` on a LEASE line.
- **lane**: a worker in a lane worktree, started by `steward lane start`. Your brief already holds the lane
  contract (`steward-lane`) and, for a gate, `steward-gate`; follow them and the brief.

`steward doctor` also names the agent (Claude or Codex) and the dispatch backend. The skills and commands
are the same on every backend; only the paragraphs labelled with a backend or agent name differ.

## Authority

- Root decides end to end, within the limits in `steward-coordinator` › Rules.
- A lane decides within its brief and asks root (`steward lane ask`) for anything outside it.
- Only the owner defers a REAL gate finding (`steward-gate` step 7), approves a production write
  (`steward-dispatch` › Production elevation), or changes an owner rule.

## Project rules

A project keeps short rule snippets in `rules/<name>.md` under its root, and `project.toml` lists which apply
to each lane kind. `steward lane start` appends them, verbatim and last, to every brief of that kind; root
reads `rules/` and `project.toml` when it briefs or judges a gate. A repo's own `AGENTS.md` stays that repo's
contract for commits and PRs.

## Owner rules digest

Each rule is stated once, with its reason and the owner's words, in the skill that owns it. The rules in
`steward-lane` › Rules bind root as much as a lane. The ones that apply everywhere, and where they live:

- **Issue first:** `steward-dispatch` › Before you dispatch 1, and `steward-lane` › Rules for the PR link.
- **An independent gate on the exact head, then the coordinator merges:** `steward-gate`, `steward-merge`.
- **Simplicity at the source** and **test worth:** `steward-lane`.
- **Pace GitHub writes, no AI attribution, no local paths on GitHub, never overstate:** `steward-lane` › Rules.
- **Never rebuild state from a compaction summary:** `steward-coordinator` › Start.

## Talking to the owner

- Give times in the owner's local time zone (`timezone` in `project.toml`). "from now on when you give me
  estimates please give them to me in local timezone"
- Never a bare PR or issue number: add at least one sentence on what it is and where it stands. "Just naming
  PR numbers wont help me btw, so always say at least 1 sentence"
- Check the clock before calling anything stuck or late.
