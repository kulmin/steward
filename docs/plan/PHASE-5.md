# Phase 5: Codex parity

Phase 1 built the core loop (`docs/plan/PHASE-1.md`) and phase 1b made it ready for a real project
(`docs/plan/PHASE-1B.md`), Claude first. Phase 5 closes the gaps a Codex root and Codex lanes still have, so
that the same skills and commands run a project end to end on Codex. The design is
[`docs/design/DESIGN.md`](../design/DESIGN.md) (§1, §2, §7 and §9). This file is the index: the order, and
for each slice its goal, what it depends on and the DESIGN sections it implements. A slice's scope and
acceptance are written in its own issue when it is dispatched, against DESIGN as it stands then.

**Why phase 5 comes next.** DESIGN §9 numbers phases 2 to 4 (import, shadow and switch of the FreightClaims
run) and 4b (a second machine) before phase 5. Phases 2 to 4 concern only the FreightClaims run, which this
repository never touches (the owner's rule), and 4b waits on the owner's Mac, so phase 5 runs first (#510).
What those phases are does not change.

**What the order follows.** Most of what Codex lacks rests on behaviour nobody has run: whether Orca
dispatches into a terminal where steward pre-launched Codex, whether interactive Codex can start without its
user config's servers, which `ORCA_*` a Codex worker sees, and whether `$code-review` and `$monitors` exist as
the skills say. One spike (C1) answers all of these on Linux first, and each later slice builds on its answer
or, where the answer is no, states the limit in DESIGN instead. Lanes and the root come before gates and
watchers, since a Codex gate on Orca must not run on its user config's servers. The macOS probe (C8) waits for
the owner's Mac, as phase 4b does, and the exit does not need it.

**How every slice is built.** As in phase 1b: one issue in the `phase-5` milestone, one PR that `Closes` it,
written by an author lane. A fresh gate lane runs `/code-review high <PR>` on the exact head, and the
coordinator merges once the gate is clean and CI is green. A spike is an investigate lane: its PR records the
answer, with its evidence, in DESIGN's "Verified vs assumed" rows, and changes no code.

**The owner's rulings bind every slice**, as they did phase 1b's, and DESIGN states each where it applies:
nothing of steward lives outside the project root, apart from decision 24's exceptions; steward supports macOS,
and each PR names what was not run on a real Mac; no process a lane starts prompts for, or holds, the vault
password; the CPU rule on local test runs (DESIGN §8); no slice touches FreightClaims; GitHub writes are paced.
And for this phase: **nothing runs against the owner's real Codex config.** Every probe uses a private
`CODEX_HOME` and a scratch Orca (`orca-ide serve` with its own HOME and data), as B3 did, never the owner's.

## The Codex gaps today

Each gap as the code and DESIGN state it at `main` (7430bb5), with the slice that closes it.

| Gap | Where it lives | Slice |
| --- | --- | --- |
| `install` skips the Codex plugin marketplace until a Codex plugin ships in this repo | `install:55`; DESIGN §2, install step 3; §1, "Claude first, Codex parity" | C4 |
| Codex reads the skills from `~/.agents/skills` natively: stated, with no "Verified vs assumed" row behind it | `install:40`; DESIGN §1; §9's phase 5 row | C1, C4 |
| A Codex Orca lane keeps its user config's MCP servers, its plugins' included, as Orca launches its agent: steward renders no set for it and pre-launches only Claude | `steward/lanecmd.py:389`, `:406`; `steward/orcabackend.py:369`; `steward/launch.py:85`; DESIGN §2 Known limits (since #503); §7 item 4 | C2 |
| Dispatch into a pre-launched Codex terminal is untested; the readiness mark steward waits for is a Claude `SessionStart` hook | DESIGN §7 item 4 and its "Verified vs assumed" row ("Codex and macOS not tested"); `steward/orcabackend.py:416` | C1 |
| A Codex Orca lane's `lane.started` records no MCP set, so `lane show` cannot say what it could reach | DESIGN §7 item 6 | C2 |
| A Codex Orca lane's question-tool deny is a guard file in its tree, so a repo that tracks `.codex/config.toml` runs it without the deny | `steward/orcabackend.py:246`; `steward/dispatch.py:65`; DESIGN §2 Known limits | C2 |
| An Orca-launched Codex lane takes `--effort` only with `--model` | `steward/lanecmd.py:391`, `:396` | C2 |
| A Codex root keeps its user config's servers, model and effort: interactive `codex` takes no `--ignore-user-config` (since #505) | `steward/launch.py:122`; DESIGN §2 Known limits; §7 item 4, the root session; the "Interactive `codex` takes `--ignore-user-config`" row | C1, C3 |
| Watchers under `$monitors`, re-armed at most every 30 minutes, through the `codex-monitors` plugin or the native no-waiter loop: never run against `steward watch` | `skills/steward-coordinator/SKILL.md:34`; DESIGN §1; §2, monitor protocol; decision 10 | C1, C5 |
| Workers clear the `ORCA_*` identity variables they inherit (the 2026-10-14 test). A plain lane's agent drops them; an Orca lane's environment is Orca's, as `worker-start` passes none, and what a Codex worker there inherits is untested | `steward/dispatch.py:42`, `:381`; DESIGN §2, the role rule and the agent's environment; §9's phase 5 row | C1, C2 |
| `$code-review` gates: the gate skill names `$code-review` for Codex, and no `code-review` skill is under `~/.agents/skills` on the coordinator's host (listed 2026-11-14, codex-cli 0.167.2) | `skills/steward-gate/SKILL.md:111`; DESIGN §1, the `steward-gate` row | C1, C6 |
| On macOS, Codex's Seatbelt profile with network on allows every outbound Unix socket, so the tmux deny may not stop a connect (read in Codex's source); neither that nor the Keychain was run on a Mac | DESIGN §2 Known limits (#455) | C8 |
| `steward memory export`, which renders the project's facts for Codex, does not exist, so nothing gives a Codex root the notes in `<root>/memory/` | DESIGN §1, item 3; §6.4; decision 5 | C7 |

## Spikes

| Spike | Questions | State |
| --- | --- | --- |
| [C1](#c1-spike-codex-under-orca-and-at-the-root) | Pre-launched Codex terminal; interactive Codex without the user config's servers; `ORCA_*` in a Codex worker; `~/.agents/skills`; `$code-review`; `$monitors` | Not started |
| [C8](#c8-spike-codexs-macos-sandbox) | Seatbelt and Unix sockets; the Keychain from a Codex lane | Waits for the owner's Mac |

## Slices

| Slice | Delivers | Depends on | Issue and PR |
| --- | --- | --- | --- |
| [C1](#c1-spike-codex-under-orca-and-at-the-root) | Answers to the Linux Codex questions | — | — |
| [C2](#c2-codex-orca-lanes-on-the-rendered-set) | Codex Orca lanes on their role's set, pre-launched by steward | C1 | — |
| [C3](#c3-a-codex-root-on-the-coordinators-set) | `steward root --agent codex` without the user config's servers | C1 | — |
| [C4](#c4-codex-in-install) | `install`'s Codex step | C1, C5 | — |
| [C5](#c5-watchers-under-monitors) | The coordinator's watchers under `$monitors` | C1 | — |
| [C6](#c6-codex-gates) | A Codex gate lane that posts its verdict | C1, C2 | — |
| [C7](#c7-steward-memory-export) | `steward memory export` | — | — |
| [C8](#c8-spike-codexs-macos-sandbox) | The answer to the macOS sandbox questions | the owner's Mac | — |
| [C9](#c9-the-acceptance-run) | Dispatch → gate → merge → receipt with a Codex root | C2 to C7 | — |

C1 and C7 can start at once; C2, C3 and C5 once C1 has merged. Phase 5 is done when C1 to C7 and C9 have
merged, with CI green on `main` (DESIGN §9). C8 is answered when the owner's Mac is available, in phase 5 or
with phase 4b.

### C1. Spike: Codex under Orca and at the root

The later slices build on answers, not assumptions. On Linux, with a private `CODEX_HOME` and a scratch Orca,
never the owner's, the spike answers:
- whether `worker-start --terminal` dispatches into a terminal where steward pre-launched interactive `codex`
  with a lane's flags, starting no agent of its own, as B3 found for Claude; what Orca names the terminal's
  agent; and what marks Codex at its prompt in place of Claude's `SessionStart` hook;
- whether interactive `codex` can start with none of its user config's servers and plugins, while its login
  still works: a root-local `CODEX_HOME` that holds only the login, a `-c` that empties `mcp_servers`, or
  none. That decides C2 and C3;
- which `ORCA_*` a Codex worker on Orca has, its own terminal's or the coordinator's too, and whether its
  shell tool passes them to the commands it runs;
- whether codex-cli reads the skills from `~/.agents/skills`, links included, as `install` makes them;
- what `$code-review` is in codex-cli (a skill, the built-in `/review`, or neither) and whether it reviews a
  PR by number;
- whether `steward watch inbox` runs under the `codex-monitors` plugin and under the native no-waiter loop,
  one line per event, and re-arms at its 30-minute end without losing a line.
- Depends on: nothing.
- DESIGN: §7 item 4 and its "Verified vs assumed" rows; §1; §2, the agent's environment and the monitor
  protocol.

### C2. Codex Orca lanes on the rendered set

A Codex Orca lane gets exactly its role's MCP servers, as a Claude Orca lane has since B5, which ends the §2
known limit: steward records its launch, opens its terminal running `steward launch`, and dispatches with
`--terminal` once Codex sits at its prompt. Its `lane.started` names the set, its question tools go off on its
launch rather than in a guard file in its tree (so a repo's tracked `.codex/config.toml` no longer drops the
deny), and `--effort` no longer needs `--model`. If C1 finds the agent inherits `ORCA_*` beyond its own
terminal's, the launch clears them. If C1 finds no launch without the user config's servers, the slice is
not built, and the known limit stays in DESIGN with C1's evidence.
- Depends on: C1.
- DESIGN: §2 Known limits; §7 items 4 and 6; decision 18.

### C3. A Codex root on the coordinator's set

`steward root --agent codex` starts Codex on the coordinator's set alone, as `steward root` starts Claude, by
the way C1 finds, with its model and effort from `project.toml` (`plain.codex_model` and
`plain.codex_effort`) once the user config that set them is skipped. If C1 finds no way, the known limit
stays as DESIGN states it.
- Depends on: C1.
- DESIGN: §7 item 4, the root session; §2 Known limits.

### C4. Codex in `install`

`install` does its Codex step instead of skipping it: it registers this repository's Codex plugin
marketplace when C5 ships the watchers' Codex path as a plugin here, and it links the skills where C1 found
Codex reads them. If no plugin ships in phase 5, the step still says so, and DESIGN's install step names the
phase that ships one instead of phase 5.
- Depends on: C1, C5.
- DESIGN: §2, install step 3; §1.

### C5. Watchers under `$monitors`

A Codex coordinator arms `steward watch inbox`, `lanes`, `expectations` and `github` under `$monitors` and
re-arms each at most every 30 minutes, losing no line, by C1's answer: through the `codex-monitors` plugin,
shipped in this repo if it is to be installed by `install` (C4), or the native no-waiter loop. The coordinator
skill's Codex paragraph names the exact steps.
- Depends on: C1.
- DESIGN: §2, the monitor protocol; §1, `steward-monitors` and the coordinator skill; decision 10.

### C6. Codex gates

`steward lane start --kind gate --agent codex` runs the gate skill on Codex, on either backend: the review
command C1 found, REAL and THEORETICAL apart, one verdict review naming the head, and `steward gate record`
when GitHub refuses it twice. The gate skill's Codex paragraph names that command.
- Depends on: C1, C2, so a Codex gate on Orca runs on the gate role's set, never its user config's.
- DESIGN: §1, the `steward-gate` row; §7 item 4.

### C7. `steward memory export`

A Codex root reads the project's facts: `steward memory export` renders the notes in `<root>/memory/` in a
form Codex loads, which the coordinator skill's Codex paragraph names.
- Depends on: nothing.
- DESIGN: §1, item 3; §6.4; decision 5.

### C8. Spike: Codex's macOS sandbox

On the owner's Mac, with a scratch project: whether a Codex lane's Seatbelt profile, with network on and no
proxy, connects to steward's tmux server despite its deny, and whether it reaches the login Keychain's vault
password. The answer replaces DESIGN's "read, not run on a Mac", and a deny of `network-outbound` on the tmux
directory, as Codex guards its own daemon's socket directory, is its candidate remedy.
- Depends on: the owner's Mac.
- DESIGN: §2 Known limits (#455); §6.5.

### C9. The acceptance run

The phase's exit: a Codex root on a small project dispatches a Codex lane, a Codex gate passes its PR, the
coordinator merges it with its merge record, and the watchers under `$monitors` carry each step. The
coordinator runs it as B5's live check was run, and a PR records the run in DESIGN §9 and here.
- Depends on: C2 to C7.
- DESIGN: §9, phase 5.

## Open questions

- **Which project, and whose Codex login, for C9 (for the owner, before C9).** The exit run needs a real
  Codex login, and nothing in this phase runs against the owner's real Codex config. The owner names the
  small project (steward's own is the default) and the login the run may use.
- **"Receipt" in §9's exit.** Release receipts come with the `steward-release` skill, which no phase so far
  builds. Until then C9 reads the receipt as the squash's merge record (`steward-merge`).

## Later

- The native-monitors fork of decision 10, once it exists.
