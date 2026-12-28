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
And for this phase, in the owner's Codex home (`~/.codex`, or `$CODEX_HOME`): **steward writes nothing to
the owner's Codex config** (`config.toml`, plugins, marketplaces), and links skills only into
`~/.agents/skills`, outside that home, under decision 24's skill-link exception; **Codex itself keeps its
own runtime files in its home** (session rollouts, its state and log databases, `skills/.system`), as in any
run the owner starts, the lanes and gates steward launches there included. So every Codex route a slice
builds works with nothing registered there. C1 reads that home (the skills it holds, the servers its config
starts) to say what a lane launched without it would miss. C1 launches Codex only with
a private `CODEX_HOME` and a scratch Orca (`orca-ide serve` with its own HOME and data), as B3 did, never
the owner's Orca, and records how that home got a login without signing the owner's out. C9 runs on the
owner's existing Codex login on this host: steward writes nothing to the owner's Codex config, and Codex
itself keeps its own runtime files in its home ([Rulings](#rulings)).

## The Codex gaps today

Each gap as the code and DESIGN state it at `main` (7430bb5), with the slice that closes it.

| Gap | Where it lives | Slice |
| --- | --- | --- |
| `install` prints that it skipped the Codex plugin marketplace until phase 5, while steward registers none, as it writes nothing in the owner's Codex home | `install:55`; DESIGN §2, install step 3; decision 24 | C4 (closed, #518) |
| Codex reads the skills from `~/.agents/skills` natively: stated, with no "Verified vs assumed" row behind it | `install:40`; DESIGN §1; §9's phase 5 row | C1, C4 (closed, #518) |
| A Codex Orca lane keeps its user config's MCP servers, its plugins' included, as Orca launches its agent: steward renders no set for it and pre-launches only Claude | `steward/lanecmd.py:389`, `:406`; `steward/orcabackend.py:369`; `steward/launch.py:87`-`:88`; DESIGN §2 Known limits (since #503); §7 item 4 | C2 (closed, #514) |
| Dispatch into a pre-launched Codex terminal is untested; the readiness mark steward waits for is a Claude `SessionStart` hook | DESIGN §7 item 4 and its "Verified vs assumed" row ("Codex and macOS not tested"); `steward/orcabackend.py:416` | C1 (closed, #512) |
| A Codex Orca lane's `lane.started` records no MCP set, so `lane show` cannot say what it could reach | DESIGN §7 item 6 | C2 (closed, #514) |
| A Codex Orca lane's question-tool deny is a guard file in its tree, so a repo that tracks `.codex/config.toml` runs it without the deny, unless the file denies them itself | `steward/orcabackend.py:246`; `steward/dispatch.py:65`; DESIGN §2 Known limits | C2 (closed, #514) |
| An Orca-launched Codex lane takes `--effort` only with `--model` | `steward/lanecmd.py:391`, `:396` | C2 (closed, #514) |
| A Codex root keeps its user config's servers, model and effort: interactive `codex` takes no `--ignore-user-config` (since #505) | `steward/launch.py:122`; DESIGN §2 Known limits; §7 item 4, the root session; the "Interactive `codex` takes `--ignore-user-config`" row | C1, C3 (closed, #516) |
| Watchers under `$monitors`, re-armed at most every 30 minutes, through the `codex-monitors` plugin or the native no-waiter loop: never run against `steward watch`. A Codex root steward starts runs with `-c features.plugins=false`, which stopped Codex fetching its installed plugins in §7's verified row (under `codex exec`) | `skills/steward-coordinator/SKILL.md:34`; `steward/launch.py:123`; DESIGN §1; §2, monitor protocol; decision 10 | C1, C5 (closed, #519) |
| Workers clear the `ORCA_*` identity variables they inherit (the 2026-10-14 test). A plain lane's agent drops them; an Orca lane's environment is Orca's, as `worker-start` passes none, and what a Codex worker there inherits is untested | `steward/dispatch.py:42`, `:380`; DESIGN §2, the role rule and the agent's environment; §9's phase 5 row | C1, C2 (closed, #514) |
| `$code-review` gates: the gate skill names `$code-review` for Codex, and the one `code-review` skill on the coordinator's host (described as for "PR review gates") is the owner's own, in their `$CODEX_HOME/skills`, outside what `install` links; none is under `~/.agents/skills` (listed 2026-11-14, codex-cli 0.167.2). A lane launched on a private `CODEX_HOME`, or without its user config, may not see it | `skills/steward-gate/SKILL.md:111`; DESIGN §1, the `steward-gate` row | C1, C6 (closed, #521) |
| On macOS, Codex's Seatbelt profile with network on allows every outbound Unix socket, so the tmux deny may not stop a connect (read in Codex's source); neither that nor the Keychain was run on a Mac | DESIGN §2 Known limits (#455) | C8 |
| `steward memory export`, which renders the project's facts for Codex, does not exist, so nothing gives a Codex root the notes in `<root>/memory/` | DESIGN §1, item 3; §6.4; decision 5 | C7 (closed, #524) |

## Spikes

| Spike | Questions | State |
| --- | --- | --- |
| [C1](#c1-spike-codex-under-orca-and-at-the-root) | Pre-launched Codex terminal; interactive Codex without the user config's servers; a tracked `.codex/config.toml`'s servers; the trust prompt in a login-only home; `ORCA_*` in a Codex worker; `~/.agents/skills`; `$code-review`; `$monitors` | Answered (#512); rules out no slice |
| [C8](#c8-spike-codexs-macos-sandbox) | Seatbelt and Unix sockets; the Keychain from a Codex lane | Waits for the owner's Mac |

## Slices

| Slice | Delivers | Depends on | Issue and PR |
| --- | --- | --- | --- |
| [C1](#c1-spike-codex-under-orca-and-at-the-root) | Answers to the Linux Codex questions | — | #512 |
| [C2](#c2-codex-orca-lanes-on-the-rendered-set) | Codex Orca lanes on their role's set, pre-launched by steward | C1 | #514 |
| [C3](#c3-a-codex-root-on-the-coordinators-set) | `steward root --agent codex` without the user config's servers | C1 | #516 |
| [C4](#c4-codex-in-install) | `install`'s Codex step, by skill links alone | C1 | #518 |
| [C5](#c5-codex-watchers) | The coordinator's watchers on Codex | C1 | #519 |
| [C6](#c6-codex-gates) | A Codex gate lane that posts its verdict | C1; C2 unless C1 rules it out | #521 |
| [C7](#c7-steward-memory-export) | `steward memory export` | — | #524 |
| [C8](#c8-spike-codexs-macos-sandbox) | The answer to the macOS sandbox questions | the owner's Mac | — |
| [C9](#c9-the-acceptance-run) | Dispatch → gate → merge → receipt with a Codex root | C2 to C7, each merged or ruled out | #526 |

C1 and C7 can start at once; C2 to C5 once C1 has merged. **A slice C1 rules out is settled, not
built:** C1's PR records the limit in DESIGN with its evidence, and the coordinator closes the slice's issue
naming that PR, which unblocks whatever depended on it. C2 is ruled out when C1 finds no interactive launch
without the user config's servers, and C3 on the same answer. Then:
- without C2, C6 builds the Codex gate on the plain backend (`dispatch.backend = "plain"`), where
  `codex exec --ignore-user-config` already runs the gate role's set, and refuses a Codex gate on Orca,
  naming the known limit, so no gate runs on its user config's servers;
- without C2, C9 runs its lane and its gate on the plain backend;
- without C3, C9's root is `steward root --agent codex` as it starts today, on the user config, and C9's
  record states that limit; its watchers run on C5's route, which works under that launch's flags.

Phase 5 is done when C1, C9 and every slice from C2 to C7 that C1 does not rule out have merged, with CI
green on `main`. C8 is answered when the owner's Mac is available, in phase 5 or with phase 4b.

### C1. Spike: Codex under Orca and at the root

The later slices build on answers, not assumptions. On Linux, launching Codex only with a private
`CODEX_HOME` and a scratch Orca, and reading the owner's Codex home without changing it, the spike answers:
- whether `worker-start --terminal` dispatches into a terminal where steward pre-launched interactive `codex`
  with a lane's flags, starting no agent of its own, as B3 found for Claude; what Orca names the terminal's
  agent; and what marks Codex at its prompt in place of Claude's `SessionStart` hook;
- whether interactive `codex` can start with none of its user config's servers and plugins, while its login
  still works: a root-local `CODEX_HOME` that holds only the login, a `-c` that empties `mcp_servers`, or
  none. That decides C2 and C3. For a home that holds only the login: how it holds it without forking it
  (a copied refresh token that Codex rotates may sign out the other copy), and whether `codex` shows its
  trust prompt for the worktree there, which Orca's typed preamble would answer, the failure B3 found for
  Claude and steward's `trust` (`steward/orcabackend.py:111`, called at `:425`) prevents;
- whether a checkout's tracked `.codex/config.toml` still starts its `[mcp_servers]` under interactive
  `codex` launched each way C1 finds. DESIGN §2 verified that the file's servers start even in an
  untrusted project and that only `codex exec --ignore-user-config` skips them; if no interactive launch
  skips them, C2 states that a lane in such a repo also runs the file's servers;
- which `ORCA_*` a Codex worker on Orca has, its own terminal's or the coordinator's too, and whether its
  shell tool passes them to the commands it runs;
- whether codex-cli reads the skills from `~/.agents/skills`, links included, as `install` makes them;
- what `$code-review` is in codex-cli (a skill, the built-in `/review`, or neither) and whether it reviews a
  PR by number; whether a lane under C2's or C3's launch (a private home, or the user config skipped)
  still sees the owner's `code-review` skill; and which C6 then builds on: a review skill steward ships, the
  owner's linked read-only, or the built-in review;
- whether `steward watch inbox` runs in a Codex root launched with exactly the root's own flags: today's
  `steward root --agent codex` (`steward/launch.py:123`, with `plainargv.NO_SERVERS_CODEX`, so
  `-c features.plugins=false`), and C3's launch too if C1 finds one that differs. It tests the native
  no-waiter loop, and `$monitors` only as it runs with no plugin or marketplace registered: one line per
  event, and a re-arm at the monitor's 30-minute end without losing a line.
- Depends on: nothing.
- DESIGN: §7 item 4 and its "Verified vs assumed" rows; §1; §2, the agent's environment and the monitor
  protocol.

**Answers (#512, codex-cli 0.167.2, orca-ide 1.4.256, Linux, 2026-11-14).** Every Codex ran on a private
`CODEX_HOME` and HOME, most against a local fake Responses API; Orca was a scratch `orca-ide serve` in its own
unit; the owner's `~/.codex/config.toml` and plugin list hashed the same before and after. The evidence is
in DESIGN §7's "Verified vs assumed" rows and the lane's report.
- **Pre-launched Codex terminal: PASS.** `worker-start --terminal` reused it, started no agent, and typed
  the preamble and task in as its next prompt; the `worker_done` its shell tool sent reached the
  coordinator. Orca names it `agentIdentity: codex`. **The prompt mark: NO hook.** Codex's `SessionStart`
  runs only once the first prompt is submitted; Orca marks the prompt instead (`agentIdentity: codex` at
  the prompt, none at a dialog, and `worker-start` refuses a dialog at `agent_readiness`).
- **Interactive Codex without the user config's servers, the login kept: PASS by a login-only home,
  PARTIAL on the login.** `-c mcp_servers={}` empties nothing (NO); disabling each server by name works; a
  `CODEX_HOME` whose `auth.json` links the owner's has no user config, needs `NO_SERVERS_CODEX` still, and
  rotates a (fake) login through the link in the one file. It does not stay the link alone: Codex writes its
  interface's keys into a `config.toml` there at the first launch. The owner's real login was not run: it had
  already expired (owner request: `codex login`). **The trust prompt there: shows**, and Orca refuses to
  type into it; `-c 'projects={"<folder>"={trust_level="trusted"}}'` skips it and writes no trust record.
  So C2 and C3 are not ruled out.
- **A tracked `.codex/config.toml`'s servers: PARTIAL.** They start in every launch that skips the trust
  dialog, the login-only home's too; only `-c mcp_servers.<name>.enabled=false` for each keeps one out,
  and on a ChatGPT login only with the server's own transport in the same `-c` table (#515).
  Interactive Codex also adds `codex_tui`, its own thread and worktree server, under every launch.
- **`ORCA_*` in a Codex worker: PASS.** Its own terminal's alone, none of the coordinator's; its shell tool
  passes all of them to the commands it runs.
- **`~/.agents/skills`: PASS**, links included.
- **`$code-review`: NO as a Codex review.** It is the owner's skill (`~/.codex/skills`, loaded only when
  mentioned), which reviews a PR by number; Codex's built-in review takes a base, a commit or the
  uncommitted changes. A private home sees the owner's skill only through a link in its `skills/`;
  `codex exec --ignore-user-config` on a home that holds it sees it. The built-in review is no fallback:
  run from a plain Codex gate's shell tool it fails in the gate's sandbox (below). Fallback: C6's gate
  reviews in its own turn.
- **`steward watch inbox` in a Codex root on its own flags: PARTIAL.** It runs as a background terminal of
  the root's shell tool and keeps every line, but no line wakes the idle root: the model reads them only
  when a turn polls. **The native no-waiter loop: PASS on Orca**: with no waiter, Orca typed its nudge into
  the idle Codex coordinator, which took it as a turn. **A plain-backend root: NO**, nothing wakes it
  (DESIGN §2 Known limits).
  **`$monitors`: NO**, the owner's plugin, gone with plugins off, and without the daemon a `-c` launch
  lacks; the 30-minute re-arm has nothing to apply to. Fallback: C5 takes the native no-waiter loop.

What the later slices take from this:
- **C2** launches a Codex Orca lane on a `CODEX_HOME` of the lane's own, in the root's `local/`, whose
  `auth.json` links the owner's and which holds none of the user config (Codex adds its own `config.toml`
  keys and runtime files there); with `NO_SERVERS_CODEX`, the question-tool deny, the role's
  `-c mcp_servers`, `-c 'projects={"<worktree>"={trust_level="trusted"}}'`, its model and effort, and
  Orca's permission flag; it waits for Orca's `agentIdentity: codex` rather than a hook, and lets
  `worker-start`'s readiness stage refuse a dialog. It clears no `ORCA_*`. A tracked `.codex/config.toml`'s
  servers are disabled by name or named in `lane.started`, and `codex_tui` is named as Codex's own.
- **C3** starts the root the same way (its home in the root's `local/`, the root's folder trusted by flag),
  with `plain.codex_model` and `plain.codex_effort` and the permission mode the skipped user config set;
  until the owner logs in again it can be run on the fake login only.
- **C5** arms no `steward watch inbox` waiter in a Codex root on Orca, as its waiter keeps Orca from
  nudging and its lines wake nothing: the root drains on Orca's nudge. A line of the other watchers, run
  the same way, would wake nothing either (not run), so C5 decides how a wake reads what they hold; a
  plain-backend Codex root has no wake, a limit DESIGN §2 Known limits states.
- **C6** has the Codex gate review in its own turn, with no nested `codex`: the gate skill's Codex
  paragraph, in place of `$code-review`, carries the review steps (the diff of the PR's checked-out head
  against its base, each finding verified and ruled REAL or THEORETICAL), and the gate follows them itself.
  The gate brief holds the skill's text, so the steps reach the gate on any home, with no skill of the
  owner's and no new file. The built-in review does not work there: `codex exec review --base`, run from a
  plain Codex gate's shell tool, fails in the gate's sandbox ("Read-only file system" on its `CODEX_HOME`,
  the owner's `~/.codex`, which the gate's profile leaves read-only; DESIGN §7), and under C2 it would start
  without the gate's `-c` flags. C1 ran no Codex gate, so C6's first check is one: a Codex gate launched as
  steward launches it, on each backend, follows the steps on a scratch PR and posts its one verdict review.
  The gate skill keeps resolving the PR and posting that review.

### C2. Codex Orca lanes on the rendered set

A Codex Orca lane gets exactly its role's MCP servers, as a Claude Orca lane has since B5, which ends the §2
known limit: steward records its launch, opens its terminal running `steward launch`, and dispatches with
`--terminal` once Codex sits at its prompt. Its `lane.started` names the set, its question tools go off on its
launch rather than in a guard file in its tree (so a repo's tracked `.codex/config.toml` no longer drops the
deny), and `--effort` no longer needs `--model`. If C1 finds the agent inherits `ORCA_*` beyond its own
terminal's, the launch clears them; if Codex shows a trust prompt there, steward answers it before
dispatch, as `trust` does for Claude; if a tracked `.codex/config.toml`'s servers still start, `lane.started`
names them beside the role's set. If C1 finds no launch without the user config's servers, C1 rules the
slice out (above).
- Depends on: C1.
- DESIGN: §2 Known limits; §7 items 4 and 6; decision 18.

**Built (#514), on C1's answers.** The lane runs on `<root>/local/codex/<lane>` as its `CODEX_HOME`, whose
`auth.json` links the owner's and which a retire deletes with the tree (on the record as the agent's own
directory, `tmp`), with `NO_SERVERS_CODEX`, the role's `-c mcp_servers`, the question tools off by `-c`, the
worktree trusted by `-c projects`, the model and effort (`plain.codex_model` and `plain.codex_effort` unless
given; since #900 the start's alone) and `--dangerously-bypass-approvals-and-sandbox`. Steward waits for Orca
to name the terminal's agent `codex`, then dispatches with `--terminal`. It clears no `ORCA_*` (C1: the terminal's own alone). A tracked
`.codex/config.toml`'s servers are disabled by name, and a file steward cannot read as TOML, reads only through
a link, or that names a server no `-c` reaches or one of the role's set refuses the start. `lane.started` names the set and
`agent_mcp: ["codex_tui"]`. With every Orca lane launched by steward, no lane's tree gets a guard file, and
`worker-start` always takes `--terminal`. Run on the owner's real Codex login in C9 (#526), on a scratch
Orca; not run on a Mac (DESIGN §2 Known limits).

### C3. A Codex root on the coordinator's set

`steward root --agent codex` starts Codex on the coordinator's set alone, as `steward root` starts Claude, by
the way C1 finds, with its model and effort from `project.toml` (`plain.codex_model` and
`plain.codex_effort`) once the user config that set them is skipped. If C1 finds no way, C1 rules the slice
out and the known limit stays as DESIGN states it.
- Depends on: C1.
- DESIGN: §7 item 4, the root session; §2 Known limits.

**Built (#516), on C1's answers and C2's launch.** The root starts as a Codex Orca lane does, by the same
`orcaargv.codex_args`, at the root whatever the cwd, on `<root>/local/codex/root` as its `CODEX_HOME`,
whose `auth.json` links the owner's (a file there that is no such link refuses the start): the coordinator's
set, `NO_SERVERS_CODEX`, the question tools off, the root trusted by `-c projects`, each server the root's
`.codex/config.toml` names disabled (#649 later left them on and added the owner's user servers, by a
profile in that home, as a plain `codex` at the root gets them), `plain.codex_model` and `plain.codex_effort`,
and `--dangerously-bypass-approvals-and-sandbox`, the mode the owner's skipped config sets, stated on the
launch.
`root.started` names the set and `agent_mcp: ["codex_tui"]`. Steward hands it, as each Codex Orca lane, the
owner's Codex home in `STEWARD_OWNER_CODEX_HOME`, so the commands it runs find the owner's, not its own (#517);
a login that would chain through a home of steward's or dangle refuses the start.
On Orca it runs no inbox waiter, as the
coordinator skill's Orca paragraph says, and Orca's nudge wakes it; on plain it says, as it starts, that
nothing will wake it and how to run it on Orca. Run on a scratch Orca on the owner's real Codex login in
C9 (#526); the plain root not, nor on a Mac.

### C4. Codex in `install`

`install` gives Codex steward's skills by link alone: the links step 2 already makes in `~/.agents/skills`,
which C1 confirms Codex reads, links included. It registers no Codex plugin marketplace or plugin, as that
writes the owner's `~/.codex/config.toml`, and it stops printing that it skipped one. If C1 finds Codex does
not read the links there, C4 states that limit in DESIGN and links nothing into the owner's Codex home.
- Depends on: C1.
- DESIGN: §2, install step 3; §1; decision 24.

**Built (#518), on C1's answer that Codex reads the links.** `install` prints, once, that Codex reads
steward's skills from the links in `~/.agents/skills`, in place of the skipped marketplace step, and writes
nothing in the owner's Codex home: `tests/test_install.py` checks a fake one's files are unchanged after two
runs. Doctor prints no skills line, so none names Codex. Not run on a Mac.

### C5. Codex watchers

A Codex coordinator arms `steward watch inbox`, `lanes`, `expectations` and `github`, and `steward watch
checks <group>` for each `[[checks]]` group, and re-arms each at most every 30 minutes, losing no line, by
a route that needs no write to the owner's Codex home and works under the root's own flags, plugins off
(C1): the native no-waiter loop, or `$monitors` only if C1 found it runs there with nothing registered. The
`codex-monitors` plugin route is out, as steward registers no plugin and its root runs with plugins off. The
coordinator skill's Codex paragraph and DESIGN §1 name the exact steps, and decision 10 records the route.
- Depends on: C1.
- DESIGN: §2, the monitor protocol; §1, `steward-monitors` and the coordinator skill; decision 10.

**Built (#519), on a spike on a scratch Orca.** Neither route above: the native no-waiter loop wakes the
root for Orca's own messages alone, and `$monitors` does not exist there (C1). `steward root --agent codex`,
in the root's Orca terminal, arms `watch lanes`, `expectations`, `github` and each `checks <group>`, never
`inbox`, as its children with `--wake <its pid>`: each logs a line as an inbox entry (`inbox.line`) and then
sends the root's Run a `status` message naming it, which Orca nudges the idle root for; a drain delivers the
line once, and the pull takes the wake and logs nothing of it. The entry carries the line because the spike
found Orca's nudge, typed into the terminal's shell once the root's agent quit, takes the message and
discards it. The watchers end with their root and the next start arms them again, their cursors kept, so
none is re-armed every 30 minutes. A plain-backend root still has no wake. Run on the owner's real Codex
login in C9 (#526), on a scratch Orca, with no checks watcher, as the project declares no `[[checks]]`;
not run on a Mac.

### C6. Codex gates

`steward lane start --kind gate --agent codex --model M --effort E` runs the gate skill on Codex, on
either backend (on the plain backend alone if C1 rules out C2, above): the review in
the gate's own turn that C1's answers name, REAL
and THEORETICAL apart, one verdict review naming the head, and `steward gate record` when GitHub refuses it
twice. The gate skill's Codex paragraph carries that review's steps.
- Depends on: C1; C2 unless C1 rules it out, so a Codex gate on Orca runs on the gate role's set, never its
  user config's.
- DESIGN: §1, the `steward-gate` row; §7 item 4.

**Built (#521), on C1's answers and C2's launch.** The gate skill's Codex paragraph replaces `$code-review`
with the review's steps in the gate's own turn: read the exact head (the PR and its issue through `gh api`,
`git diff origin/<base>...HEAD`, each hunk's file, callers and tests), find, and show a finding's input by a
test, a probe in `$TMPDIR` or a mutant; then the skill's steps 3 to 9 as written, step 7's bar for REAL and
`steward gate record` included, and no nested `codex`. The launch did not change: a Codex gate starts as
every Codex lane of its backend, on the gate role's set. The first check ran it on both (DESIGN §7, Verified
vs assumed): a scripted fake model drove a Codex gate that steward started on a scratch PR, and on plain, in
its sandbox, as on Orca, it read the head, ran the tests, killed a mutant, posted its review through the real
`gh`, recorded its verdict and sent its `lane done`. Run on a scratch Orca on the owner's real Codex login
and a real GitHub PR in C9 (#526); the plain gate not, nor on a Mac.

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

The phase's exit: a Codex root on steward's own repository dispatches a Codex lane for one small real issue,
a Codex gate passes its PR, the coordinator merges it with its merge record, and the watchers on C5's
route (the checks watchers included) carry each step. It runs on the owner's existing Codex login on this
host, where steward writes nothing to the owner's Codex config and Codex itself keeps its own runtime files
in its home, as in any run the owner starts; its receipt is the one the [rulings](#rulings) define. The
coordinator runs it as B5's live check was run, and a PR records the run in DESIGN §9 and here, naming each
slice C1 ruled out and the limit the run kept for it.
- Depends on: C2 to C7, each merged or ruled out by C1.
- DESIGN: §9, phase 5.

**Run (#526, 2026-11-18, codex-cli 0.167.2, orca-ide 1.4.256, Linux; times in the project's zone).** Issue
#527 (lanes keep to DRY and KISS) went from dispatch to merge under a Codex root, with no hand in it but the
prompts typed into that root as the owner's. C1 ruled out no slice, so the run used C2's Orca lanes and C3's
root on Orca. The rig: a scratch `orca-ide serve` in its own unit and HOME, and a scratch root made by
`steward init` whose one repo is `kulmin/steward`, with this project's `project.toml` (only `dispatch.agent = "codex"` changed)
and its `rules/`, the DRY and KISS rule included. Its terminals ran on the owner's login. The root had this
host's id, so it held the project lease by reading it from origin and never wrote it (`refs/steward/lease`
stayed at its commit).
- **Start.** `steward root --agent codex` in the root's Orca terminal logged `root.started` at 22:25:37
  (no servers, `agent_mcp: ["codex_tui"]`) and armed `watch lanes`, `expectations` and `github` with `--wake`
  by 22:25:38.
  The project declares no `[[checks]]`, so no checks watcher ran.
- **One stall, steered.** Asked to run #527, the root stopped on doctor's `sync` FAIL (a scratch root outside
  `~/Projects`), since the coordinator skill clears a FAIL before dispatching. An owner ruling typed into the
  root accepted it for the run, and the root went on.
- **Dispatch.** At 22:27:48 an author lane started (Codex on Orca, `gpt-6.2-sol`, effort high). It opened
  #528 at `f3c2d27`.
- **Gates.** The first Codex gate on `f3c2d27`, started at 22:32:12, found one REAL duplication: CHANGES
  REQUESTED ([review](https://github.com/kulmin/steward/pull/528#pullrequestreview-5958694579)). The root sent
  the finding to the author, which pushed `540a7ca`. The second gate, started at 22:39:21, posted CLEAN on
  `540a7ca` ([review](https://github.com/kulmin/steward/pull/528#pullrequestreview-5958799042)). The root
  retired each gate within 35 s of its done.
- **The lane's done.** At 22:52:43, once CI run 44326493668 had passed on `540a7ca`, the author reported done.
  The root retired it at 22:53:04.
- **Merge.** After the CLEAN verdict and CI's pass on `540a7ca`, the root squashed #528 at 22:53:27 with
  `--match-head-commit 540a7ca` and the base pinned, as `bb698e7`, and #527 closed. The commit message is the merge record: summary,
  net lines, the gate verdict's head SHA, and `Closes #527`.
- **The receipt.** The squash's merge record, and the author lane's logged report, which the recording lane's
  report keeps, as the scratch root is gone.
- **Watcher lines.** Each one has a `status` message in Orca's scratch database, and the database shows every
  one read.

  | Line (watcher) | Logged | The root's step |
  | --- | --- | --- |
  | `HEAD steward#528 f3c2d27` (github) | 22:31:46 | drained at 22:31:54; first gate at 22:32:12 |
  | `MET` the first gate's done (expectations) | 22:36:40 | drained at 22:36:49, after the gate's `worker_done` (drained at 22:36:38); retired at 22:37:03 |
  | `REVIEW steward#528 … CHANGES REQUESTED` (github) | 22:36:52 | drained at 22:37:11; the finding sent to the author at 22:37:23 |
  | `HEAD steward#528 540a7ca` (github) | 22:38:54 | drained at 22:39:02; second gate at 22:39:21 |
  | `MET` the second gate's done (expectations) | 22:42:22 | drained with its `worker_done` at 22:42:30; retired at 22:42:40 |
  | `REVIEW steward#528 … CLEAN` (github) | 22:43:00 | drained at 22:43:06; after its acknowledgement at 22:43:10, the root logged nothing until 22:52:55 |
  | `MET` ×2, the author's done (expectations) | 22:52:45 | drained with its `worker_done` at 22:52:55; retired at 22:53:04; merged at 22:53:27 |
  | `CI steward#528 passed on 540a7ca` (github) | 22:53:11 | drained at 22:53:37, after the merge; CI ended at 22:51:44 |
  | `MERGED steward#528 as bb698e7` (github) | 22:54:13 | drained at 22:54:20; acknowledged at 22:54:24, the log's last event |
- **The owner's files.** The owner's `~/.codex/config.toml`, `hooks.json` and `plugins/`,
  `~/.claude/settings.json` and `~/.claude.json`'s `mcpServers` hashed the same before and after the run.
  The Codex login's `auth.json` kept its 22:14 mtime through the run. `~/.config/orca`, read by stat,
  changed only in what the owner's own Orca writes as it runs (caches, its terminals' history, its plugins'
  data, its stats, and one existing device's last seen); none of it names the scratch run's directories or
  its Orca runtime.
- **Limits kept.** C8: not run on a Mac (Seatbelt, the Keychain). The plain-backend wake: the run's root was
  on Orca, while a Codex root on the plain backend still has no wake (DESIGN §2, Known limits). And the root
  was a scratch one, not this project's own.

## Rulings

The coordinator's rulings, which C9 runs on; none waits on the owner.
- **The owner's Codex home.** Steward may link its skills into `~/.agents/skills`, as `install` already does
  for Claude under decision 24's skill-link exception. It never writes the owner's `~/.codex/config.toml`,
  so it registers no Codex plugin marketplace or plugin there: C4 installs the skills by link alone, and C5's
  watchers take a route that needs no config write. DESIGN states this beside decision 24's exceptions.
- **C9's project and login.** C9 runs on steward's own repository, with one small real issue, on the owner's
  existing Codex login on this host: steward writes nothing to the owner's Codex config (`config.toml`,
  plugins, marketplaces), and links skills only into `~/.agents/skills`; Codex itself keeps its own runtime
  files in its home, as in any run the owner starts.
- **"Receipt" in §9's exit.** Receipts come with phase 2 (its import of `RECEIPTS.md`) and the
  `steward-release` skill (PHASE-1B's Later), which run after phase 5. Until then a receipt is the squash's
  merge record (`steward-merge`) and the lane's logged report.

## Later

- The native-monitors fork of decision 10, once it exists.
