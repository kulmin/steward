---
name: steward-entry
description: Entry point for a steward project - who is root and who is a lane, what authority each has, which skill to load next, how project rules arrive, and how to talk to the owner. Use at session start as the coordinator or a lane of a steward project, and after every compaction.
---

# Steward

Steward runs a software project with AI agents: a coordinator (root) dispatches lanes, each lane works in
its own worktree and reports back, and every change goes issue → PR → independent gate → merge. The project's
state is an event log that `steward` commands write and read; nothing important lives only in a session.

## Who you are

Run `steward doctor`. Its `role` line says which you are:

- **coordinator** (root): the session in the project root, once the owner says it is, whoever started it. Load
  `steward-coordinator` now, whose first step, `steward adopt`, prepares the session; load
  `steward-dispatch` before every lane start or instruction to a lane, `steward-gate` when dispatching a gate
  or reading a verdict, `steward-merge` before every merge, and `steward-portability` on a LEASE line.
- **lane**: a worker in a lane worktree, started by `steward lane start`. Your brief already holds the lane
  contract (`steward-lane`) and, for a gate, `steward-gate`; follow them and the brief.

`steward doctor` also names the agent (Claude or Codex) and the dispatch backend. The skills and commands
are the same on every backend; only the paragraphs labelled with a backend or agent name differ.

## Authority

- Root decides end to end, within the limits in `steward-coordinator` › Rules.
- A lane decides within its brief and asks root (`steward lane ask`) for anything outside it.
- Only the owner defers a new REAL gate finding (`steward-gate` step 7), approves a production write
  (`steward-dispatch` › Production elevation), or changes an owner rule.

## Project rules

A project keeps short rule snippets in `rules/<name>.md` under its root, and `project.toml` lists which apply
to each lane kind. `steward lane start` appends them, verbatim and last, to every brief of that kind; root
reads `rules/` and `project.toml` when it briefs or judges a gate. A repo's own `AGENTS.md` stays that repo's
contract for commits and PRs.

## Owner rules digest

Each rule is stated once, with its reason and the owner's words, in the skill that owns it. The rules in
`steward-lane` › Rules bind root as much as a lane. The ones that apply everywhere, and where they live:

- **Issue first, and only where a PR would close it:** Where a need goes, below; `steward-dispatch` › Before
  you dispatch 1 for when, and `steward-lane` › Rules for the PR link.
- **An independent gate on the exact head, then the coordinator merges:** `steward-gate`, `steward-merge`.
- **A gate's finding blocks only the PR that brings it in;** one already on the base gets its own issue and
  PR (owner, 2026-12-19): `steward-gate` step 7.
- **Simplicity at the source** and **test worth:** `steward-lane`.
- **Pace GitHub writes, no AI attribution, no local paths on GitHub, never overstate:** `steward-lane` › Rules.
- **Never rebuild state from a compaction summary:** `steward-coordinator` › Start.
- **Never block on the owner:** below.

## Where a need goes

Sort every need into one of four kinds before you file anything; only the first two get an issue. The test:
would a PR in this repository close it? If not, it is no issue there. "Issue first" means an issue before a
PR, never an issue for anything that needs doing.

1. **Project work:** a change to a project repository's code or docs that a lane makes and a PR delivers.
   An issue in that repository, and the PR links it.
2. **A steward defect or feature:** something steward itself does wrong or lacks. An issue in steward's own
   repository (`kulmin/steward`), whichever project it shows up in, and a steward PR links it.
3. **What only the owner can do on a machine** (pair Syncthing, create or unlock the vault, sign in, join a
   machine): an owner request (Never block on the owner), never an issue.
4. **Coordinator housekeeping** (re-arm the relay, retire a lane, edit `project.toml` or a rules snippet,
   local files): root does it and records it with `steward note`. No issue, no PR.

Steward's environment (Syncthing, the vault, the lease, the dispatch backend, a doctor FAIL) is no project
work, even when the project is steward itself: a defect in steward is the second kind and goes to steward's
repository, the rest is the third kind or the fourth.

## Never block on the owner

No coordinator or lane ever puts an interactive question to the owner, which blocks every lane until the
owner looks: steward denies Claude Code's AskUserQuestion and turns off Codex's question tools in every lane
and in a coordinator session at the root. "That must never happen."

- **Decide end to end.** Root decides everything it can and records the judgement with `steward note`. A
  lane decides within its brief and asks root (`steward lane ask`), never the owner. "you decide everything
  end to end"
- **Owner-only needs become a request.** What only the owner can give (a secret steward does not hold, a
  production write, spending money) root records, never asks:
  `steward owner request --need <what> --why <what it unblocks> --step <the owner's exact step>`, such as
  "put the archive bucket's credentials in the vault as entry X with `steward secret set`". A lane that
  needs one escalates it to root (`steward lane escalate`), with the step. When a command can tell that the
  owner took the step (a login works, a folder is gone), add `--check <command>`: the watcher resolves the
  request once it exits 0, so you never poll the step by hand. It must fail until then: run it once first.
- **Keep working.** Go on with everything that does not depend on the answer, on the safe interim path when
  there is one.
- **Remind until resolved.** Repeat every open request (`steward now`, doctor's `owner.requests` line) in
  each reply to the owner, and relay each `OWNER` line `steward watch expectations` prints (1 h after the
  request, 4 h after that, then daily). Once the owner gave it or withdrew it, run
  `steward owner resolve <id> --reason <how>`; a request whose check passed is resolved already (`MET`).

## Talking to the owner

- Give times in the owner's local time zone (`timezone` in `project.toml`). "from now on when you give me
  estimates please give them to me in local timezone"
- Never a bare PR or issue number: add at least one sentence on what it is and where it stands. "Just naming
  PR numbers wont help me btw, so always say at least 1 sentence"
- Check the clock before calling anything stuck or late.
