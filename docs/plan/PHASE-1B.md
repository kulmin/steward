# Phase 1b: portability and safety

Phase 1 built the core loop (`docs/plan/PHASE-1.md`). Phase 1b adds what a real project needs before steward
runs it: secrets for agents, a fixed tool set per lane, one GitHub poller, gate records that survive GitHub
refusing a write, and moving the coordinator between machines. The design is
[`docs/design/DESIGN.md`](../design/DESIGN.md) (§6, §7 and §9). This file is the index: the order, and for
each slice its goal, what it depends on and the DESIGN sections it implements. A slice's scope and acceptance
are written in its own issue when it is dispatched, against DESIGN as it stands then.

**Phase 1b is done** (#506): every slice and secret issue has merged, B5 last (#505, 2026-11-12), and every
spike has its answer. Recall on a second machine waits for phase 4b, as planned.

**What the order follows.** The owner asked whether steward is ready for a real project. The gaps named were
secrets, moving between machines, a GitHub watcher, per-lane tool access and gate records. The slices go
smallest and most useful first. One host can run a real project once the secret issues and B1 to B5 have
merged; B5 is what gives Orca lanes, the backend in use, their role's tool set. Moving between machines (B8 to
B12) comes after that, because phase 4b is the first time a second machine joins.

**How every slice is built.** As in phase 1: one issue in the `phase-1b` milestone, one PR that `Closes` it,
written by an author lane. A fresh gate lane runs `/code-review high <PR>` on the exact head, and the
coordinator merges once the gate is clean and CI is green. A spike is an investigate lane: its PR records the
answer, with its evidence, in DESIGN's "Verified vs assumed" rows, and changes no code.

**The owner's rulings since phase 1** bind every slice, and DESIGN states each where it applies:
- nothing of steward lives outside the project root, apart from the exceptions decision 24 names;
- steward supports macOS (owner, 2026-11-03), and each PR names what was not run on a real Mac;
- no process a lane starts prompts for, or holds, the vault password: secrets reach agents through the
  owner-started broker (#373) or the owner's own Secret Service session (#372);
- the CPU rule on local test runs (DESIGN §8);
- no slice touches FreightClaims;
- GitHub writes are paced, steward's own included.

## Filed or done

| Item | Issue | State |
| --- | --- | --- |
| Project memory in `<root>/memory/`, with Claude's path linked to it | #371 | Done (#376). The coordinator's live check is done: this host's coordinator memory resolves through the link into `<root>/memory/`, where its sessions have written notes since. Recall on a second machine waits for phase 4b. |
| `secret run --env` on Secret Service, the backend setting, the trusted tool path, the prefix allowlist, access events | #372 | Done (#375). It also corrected DESIGN §5's tree, §6.3's `vault/` and §6.5's vault, key file and broker text. |
| `secret unlock`: the owner-started broker, `secret list`, every `keepassxc-cli` read | #373 | Done (#384). |
| `secret run --file` | #377 | Done (#415): a file no name reaches, which `<cmd>` inherits at `/dev/fd/<n>`. |
| `secret set`, `get --to-file`, `show --reveal`, `doctor`'s secret scan | #374 | Done (#413), after the lease (B9), so its writes check the lease. |
| Refused oversized events leave no blob | #378, #379 | Done (#380, #381). |
| `pregate`'s shared gate and CI classifier | #359 | Done as `steward pr ready <N>` (#361). B1 adds recorded verdicts to it. |

## Spikes

| Spike (DESIGN §9) | State | What is left |
| --- | --- | --- |
| Claude memory through a symlink | Answered: the link is built (#376), and the coordinator's live check found this host's coordinator memory resolving through it into `<root>/memory/` | Recall on a second machine, in phase 4b. |
| KeePassXC as Secret Service, with the existing `secret-tool` attributes | Answered by B6 (#390): the lookups keep working; DESIGN §6.5 records the order of two matches, `Path`, exposure and the locked case | Nothing: the owner closed it (#447). KeePassXC never serves Secret Service, so no switch is made, and agents.kdbx is reached only through steward's own agent. |
| Cache rebuild time on 100,000 events | Answered in phase 1 (S3): under 4 s (DESIGN §3) | Nothing. |
| `--strict-mcp-config` against claude.ai connectors | Answered by B3 (#387): it keeps them out, plugin MCP servers too (claude 2.1.322, Linux; DESIGN §7) | Nothing for B4: plain lanes already launch with it. Not run on a Mac. |
| Orca dispatch into a pre-launched agent terminal | Answered by B3 (#387) for Claude: `worker-start --terminal` types the preamble and task into the running agent and starts none of its own (Orca 1.4.256, Linux; DESIGN §7 item 4) | Nothing for phase 1b: B5 built on it (#505). A pre-launched Codex terminal and macOS are not tested. |

## Slices

| Slice | Delivers | Depends on | Issue and PR |
| --- | --- | --- | --- |
| [B1](#b1-gate-records) | `steward gate record\|show`; `pr ready` reads a recorded verdict | — | #385, merged (#398) |
| [B2](#b2-the-github-watcher) | `steward watch github` and `steward pr wait` | — | #386, merged (#399) |
| [B3](#b3-spike-mcp-isolation-and-orca-pre-launch) | Answers to the two §7 spikes | — | #387, merged (#503) |
| [B4](#b4-mcp-catalog-and-rendering-for-plain-lanes) | `catalog/mcp.toml`, `[mcp]` in `project.toml`, `steward mcp list\|render`, plain lanes on their role's set | B3, #372 | #388, merged (#504) |
| [B5](#b5-steward-launch-steward-root-and-orca-lanes-on-the-rendered-set) | `steward launch`, `steward root`, `steward secret header`, Orca lanes on their role's set | B3, B4, #373 | #389, merged (#505) |
| [B6](#b6-spike-keepassxc-as-the-secret-service-provider) | The answer to the KeePassXC Secret Service spike | #372 | #390, merged (#409) |
| [B7](#b7-steward-report) | `steward report`; the viewer's Reports page | — | #391, merged (#401) |
| [B8](#b8-the-host-id-under-the-root) | The host id at `<root>/local/host-id` | — | #392, merged (#400) |
| [B9](#b9-the-lease) | `steward lease show\|take\|release` and the lease checks | B8, B2, #374 | #393, merged (#412) |
| [B10](#b10-steward-handoff) | `steward handoff` | B9 | #394, merged (#414) |
| [B11](#b11-steward-resume) | `steward resume` | B9, B10, #373 | #395, merged (#424) |
| [B12](#b12-parking-and-lane-redispatch) | `handoff --park` and `steward lane redispatch` | B7, B10, B11 | #396, merged (#435) |
| [B13](#b13-the-generic-check-runner) | `steward watch checks <group>` | — | #397, merged (#402) |

B1, B2, B3, B6, B7, B8 and B13 could start at once. The secret issues ran beside them in the order #372,
#373, #377, #374. Phase 1b is done when every slice has merged and every spike has an answer, with CI green on
`main` (DESIGN §9).

### B1. Gate records

A gate's verdict survives GitHub refusing the gate's write, and the coordinator reads it in one place:
`steward gate record|show`, with `steward pr ready` accepting a recorded verdict on the head.
- Depends on: nothing.
- DESIGN: §2, the `gate record|dispose|show` row. `gate dispose` is [Later](#later).

### B2. The GitHub watcher

One GitHub poller per project, so the coordinator stops reading PR state with `gh` on every wake:
`steward watch github` writes each PR's transitions as events, `steward now` shows them, and `steward pr wait`
reads them without polling GitHub itself.
- Depends on: nothing.
- DESIGN: §2, the `watch github` and `pr wait` rows; §3, the cache.
- Answered (#399): one expected-checks rule (`ci.judge`) judges a head for the watcher, `now`, `pr wait` and
  `pr ready`. A repo's `checks = [...]` names the checks to expect; a project that names none passes once
  every check seen has passed and none appeared or completed within `checks_settle` (60 s). The limit: a
  check that starts after that window is missed (DESIGN §2, CI on a head).

### B3. Spike: MCP isolation and Orca pre-launch

The two §7 spikes are answered before B4 and B5 depend on them: whether `--strict-mcp-config` keeps
claude.ai connectors out of a session, and whether Orca dispatches a worker into a terminal that already runs
the agent with steward's flags.
- Depends on: nothing.
- DESIGN: §7 item 4 and its "Verified vs assumed" rows.
- Answered (#387): `--strict-mcp-config` keeps the connectors out, and Orca dispatches into a pre-launched
  Claude terminal (the [Spikes](#spikes) table). The connector check ran with a real `claude` and the
  owner's login on the coordinator's host, and the Orca check on a scratch `orca-ide serve`, never the
  owner's. A pre-launched Codex terminal and macOS are not tested.

### B4. MCP catalog and rendering for plain lanes

Each plain lane gets exactly its role's MCP servers, with no token in any config, and the log records which.
- Depends on: B3, #372.
- DESIGN: §7 items 1 to 6 (elevation is [Later](#later)); decisions 17 and 18.
- Built (#388): the catalog holds decision 17's servers, a project selects from it in `[mcp] servers` and
  sets each role's subset in `[mcp.roles]`, within the hard limits steward enforces, and every plain lane
  launches on its role's rendered set, which its `lane.started` names. A plain Claude lane keeps its fixed
  `--allowedTools` list and gains exactly `mcp__<server>` per server of its set. A stdio server reads its
  token through `steward secret run`; `render` refuses a `header` server by name until B5's
  `steward secret header`. Nothing ran against a real MCP server, and nothing on a Mac.

### B5. `steward launch`, `steward root` and Orca lanes on the rendered set

Orca lanes and the root session get the same per-role set as plain lanes, which ends the phase 1 known limit
that Orca lanes inherit the user-global MCP set for Claude lanes. Codex Orca lanes keep the user config's
servers past B5 (DESIGN §2 Known limits): B3 did not test dispatch into a pre-launched Codex terminal.
- Depends on: B3, B4, #373.
- DESIGN: §2 Known limits; §7 items 4 and 5; decision 18.
- From B4: `mcp.rendered` and `mcp.arguments` render a role's set for either agent; `render` writes only
  beside a lane's worktree in `local/worktrees/`, so the root session needs its own place for its config,
  inside the root. B5 lifts `render`'s refusal of `header` servers and records the root's `connectors`
  (until #648 dropped them).
- Built (#389): a Claude Orca lane's start records its launch, opens a terminal at its worktree running
  `steward launch --role <kind>`, which execs that launch, and dispatches with `worker-start --terminal`
  once the agent sits at its prompt (a `SessionStart` hook marks it; a prompt that does not come in 60 s
  refuses the start, its terminal closed). The launch keeps the permission mode Orca gives its agents
  (`--dangerously-skip-permissions`) and adds only the MCP isolation of a plain lane, the deny of its
  question tool, the lane's model and effort, and `CLAUDE_CODE_AUTO_CONNECT_IDE=0` against the IDE's
  server; `lane.started` records the set. Steward marks the worktree trusted in Claude's config first, as
  Orca does for each agent it launches, since Claude reads no trust of the root's for a worktree (DESIGN §7
  item 4). `lane retire` closes the terminal. `steward root` starts Claude or Codex on the coordinator's set,
  its Claude config in `local/root.mcp.json`, keeping the claude.ai connectors project.toml listed (#648
  later gave the root the owner's own servers and connectors instead), and logs
  `root.started`. `steward secret header` prints a header server's headers through the broker, and `render`
  takes `header` servers. Codex Orca lanes and a Codex root session keep their user config's servers
  (DESIGN §2 Known limits). Nothing ran against a real Claude, Orca or MCP server, and nothing on a Mac.
- Live-checked by the coordinator on #505's head (a scratch Orca 1.4.256, claude 2.1.322): a Claude Orca
  lane lists only its role's servers, shows no trust dialog, and is dispatched after its `SessionStart`
  mark; `steward root` keeps exactly its listed connector. One case failed: a root with connectors admits
  a server at the URL of one of its http servers under another name, a DESIGN §2 known limit (#506) until
  #648 gave the root the owner's own servers and connectors and dropped the limit with its allowlist.

### B6. Spike: KeePassXC as the Secret Service provider

Steward knows whether today's `secret-tool lookup` calls by attribute keep working when KeePassXC, not
gnome-keyring, serves Secret Service, before phase 4b would switch the provider (the owner later decided
against it, #447). It runs on a private session bus with a scratch vault, never the owner's; Linux only.
- Depends on: #372.
- DESIGN: §6.5; decision 15.

### B7. `steward report`

Lanes bank their evidence as they go, in a report the coordinator and the viewer read. B12's parked lanes
write theirs here.
- Depends on: nothing.
- DESIGN: §2, the `steward report` row; §3, the `reports` and `attachments` tables; §4, the viewer.

### B8. The host id under the root

The host id moves to `<root>/local/host-id`, and every host keeps its log directory. It is steward's last
file outside the root that is not one of decision 24's named exceptions: the registry with the `init.lock`
that guards it, and the files other tools read where they look for them, steward's tmux socket among them.
- Depends on: nothing.
- DESIGN: §3, the host id; decision 24.

### B9. The lease

One coordinating machine per project, with split brain prevented by a compare-and-swap on a git ref, and the
lease checks that end the phase 1 exception (vault writes among them, #374's included).
- Depends on: B8, B2, #374.
- DESIGN: §6.2; §2's phase 1 exception; §6.5's "Lease holder only"; decision 3.

### B10. `steward handoff`

The machine giving up the lease leaves nothing behind that the next one needs.
- Depends on: B9.
- DESIGN: §6.6, handoff; §6.5, one writer.

### B11. `steward resume`

The machine taking over continues from the synced state. It also closes PHASE-1's "Later" note on the
unbounded `~/Projects` scans.
- Depends on: B9, B10, #373.
- DESIGN: §6.6, resume; §6.1, the home on macOS.

### B12. Parking and `lane redispatch`

A move does not wait for every lane to finish: live lanes are parked with their branch, head and report, and
the next machine re-dispatches them.
- Depends on: B7, B10, B11.
- DESIGN: §6.6 step 1; §2, the `lane redispatch` row.

### B13. The generic check runner

A project's own health checks run as a steward watcher, each throttled to its own interval.
- Depends on: nothing.
- DESIGN: §2, the `watch checks` row; decision 11.
- Out of this repository's scope: the FreightClaims checks. They are that project's plugins, ported there
  when the owner allows work on FreightClaims; this slice's fixtures are generic.

## Open questions

- **Heavy slots and dev-stack locks (for the owner, when `heavy` lands; not phase 1b).** DESIGN §2 had put
  them under `~/.local/state/steward/`, because they bound the host's RAM across projects: FreightClaims
  and steward lanes share this host. The owner's root rule allows nothing of steward outside a root, and
  per-root slots would not bound the host. The owner decides between the two. The PHASE-1 "Later" note on
  Codex writable roots for heavy slots waits for the same answer.

## Later

- `steward mcp elevate` (DESIGN §7 item 6, decision 19), with the first ops or incident lane, and the `ops`
  role with it.
- A project's own MCP catalog entries in `project.toml` (DESIGN §7 item 1), once a project needs a server
  steward's catalog lacks.
- `gate dispose` per finding, once findings are structured (B1).
- Issue, milestone and release transitions in `watch github`, with receipts (phase 2 and the release
  skill).
- `steward rules`, with `steward decide`, in phase 2. PHASE-1's S7 listed `rules` for phase 1b, but it
  prints the project's active `decision` events (DESIGN §1, item 2), and none exist until `decide` writes
  them and phase 2's import brings in the owner's rulings (DESIGN §9). Until then a project's rules reach
  every author and gate brief as `rules/` snippets (DESIGN §1, item 6), which phase 1 built. The
  `steward-entry` skill names `steward rules` once it lands.
- The PHASE-1 "Later" notes that no slice above closes stay there:
  - `watch lanes`' sign of life;
  - authenticated `lane.message` delivery;
  - `watch expectations` still runs every check on every tick, one after another (S6). Throttle each to
    its own interval, as B13's runner does, so a slow check does not delay the others.
