# Phase 1b: portability and safety

Phase 1 built the core loop (`docs/plan/PHASE-1.md`). Phase 1b adds what a real project needs before steward
runs it: secrets for agents, a fixed tool set per lane, one GitHub poller, gate records that survive GitHub
refusing a write, and moving the coordinator between machines. The design is
[`docs/design/DESIGN.md`](../design/DESIGN.md) (§6, §7 and §9); this file is the build order.

**What the order follows.** The owner asked whether steward is ready for a real project. The gaps named were
secrets, moving between machines, a GitHub watcher, per-lane tool access and gate records. The slices go
smallest and most useful first. One host can run a real project once the secret issues and B1 to B5 have
merged; B5 is what gives Orca lanes, the backend in use, their role's tool set. Moving between machines (B8 to B12) comes after that, because phase 4b is the first time a second
machine joins.

**How every slice is built.** The same way as in phase 1. Each slice has one issue in the `phase-1b`
milestone and ships as one PR that `Closes` it. An author lane writes it, and a fresh gate lane runs
`/code-review high <PR>` on the exact head. The coordinator merges once the gate is clean and CI is green.
Lanes are dispatched with `steward lane start` and read with `steward watch inbox`. A spike is an
investigate lane. Its PR records the answer, with its evidence, in DESIGN's "Verified vs assumed" rows, and
changes no code.

**Conventions for all slices.** These are PHASE-1's conventions, plus the owner's rulings since then. Each
ruling binds every slice, and DESIGN states each one where it applies.
- **Nothing of steward lives outside the project root** (owner, 2026-10-19: *"yes i deleted that folder
  that is not to be steward's home"*; decision 24).
  - What a slice keeps for a project goes under `<root>/` (synced) or `<root>/local/` (machine-local),
    never under `~/.config`, `~/.local` or an `XDG_*` home.
  - A slice that finds an older path outside the root moves it, as B8 does for the host id.
  - Two kinds of file are named exceptions:
    - the registry `~/.config/steward/projects.toml`, which is a machine's index of roots and holds no
      project data;
    - the files other tools read where those tools look for them: `~/.local/bin/steward`, the skill links,
      Claude's memory link, `~/Projects/.stignore` and a user service unit.
  - Where heavy slots and dev-stack locks live is open; see [Open questions](#open-questions).
- **Steward must support macOS** (owner, 2026-11-03). Every slice works on macOS as on Linux. CI runs on
  Linux only, so rows fake the platform wherever steward's code branches on it (`sys.platform`, `ps` in
  place of `/proc`, no Secret Service, `launchd` in place of systemd). Each PR names what was not run on a
  real Mac.
- **Secrets reach agents only through the owner-started broker** (ruling of 2026-11-05, #373).
  - No steward process that a lane starts ever prompts for, or holds, the vault password.
  - Every `keepassxc-cli` read comes from the broker (`steward secret unlock`, #373), which the owner starts
    at their own terminal. It checks `agent_prefix` itself and returns only an allowed entry's value.
  - The one other path is the `secret-service` backend on a Linux desktop (#372). It reads through
    `secret-tool` from KeePassXC, which the owner's own session unlocks, so there too no lane-started
    process ever sees the password.
  - A slice that needs a secret (an MCP token, a check's credential) gets it through `secret run` or
    `secret header`, which use those two paths, and never from a config file or argv.
- **CPU** (owner rule, relayed 2026-10-20: *"the host is pegged"*). A lane runs only the test files for the
  code it changed, with `-n 2` or `-n 0` passed explicitly, once per change. It never runs the whole suite,
  a mutation batch or a repeat loop locally. CI runs the full suite, and a PR cites the CI run on its head.
  A benchmark, mutant or flake check that needs more runs goes in the report as a request.
- **Never touch FreightClaims.** No slice reads or writes a FreightClaims repo, folder, vault entry or
  plugin. Fixtures use generic names, as S4's rule fixture does.
- **GitHub writes are paced:** at most one per lane per 60 s, never in parallel. This holds for steward's
  own writes too: B9's lease push is one.
- **Tests are fixtures only.** Each slice uses a fake `gh`, a bare git remote, fake `keepassxc-cli` and
  `secret-tool`, the fake `orca-ide` and a fake Syncthing REST API (an `http.server` in a thread). Tests
  never use the network, the owner's keyring, Orca, GitHub or `~/Projects`. Every row meets the test-worth
  rule (DESIGN §8).

## Filed or done

| Item | Issue | State |
| --- | --- | --- |
| Project memory in `<root>/memory/`, with Claude's path linked to it | #371 | Done (#376). The coordinator's live check is still pending: a note written through Claude's path lands in `<root>/memory/`, and a new session recalls it. Recall on a second machine waits for phase 4b. |
| `secret run --env` on Secret Service, the backend setting, the trusted tool path, the prefix allowlist, access events | #372 | PR #375 open. It also corrects DESIGN §5's tree, §6.3's `vault/` and §6.5's vault, key file and broker text. |
| `secret unlock`: the owner-started broker, `secret list`, every `keepassxc-cli` read | #373 | Open. Follows #372. |
| `secret run --file` | #377 | Open. Follows #372. |
| `secret set`, `get --to-file`, `show --reveal`, `doctor`'s secret scan | #374 | Open. Follows #373, since writes need the vault password and only the broker holds it. Lands before the lease, so B9 adds the lease check to its writes. |
| Refused oversized events leave no blob | #378, #379 | Done (#380, #381). |
| `pregate`'s shared gate and CI classifier | #359 | Done as `steward pr ready <N>` (#361). B1 adds recorded verdicts to it. |

## Spikes

| Spike (DESIGN §9) | State | What is left |
| --- | --- | --- |
| Claude memory through a symlink | Link built (#376) | The coordinator's live check (read and write through the link, and recall in a new session); recall on a second machine in phase 4b. |
| KeePassXC as Secret Service, with the existing `secret-tool` attributes | Open | B6. |
| Cache rebuild time on 100,000 events | Answered in phase 1 (S3): under 4 s (DESIGN §3) | Nothing. |
| `--strict-mcp-config` against claude.ai connectors | Open | B3. |
| Orca dispatch into a pre-launched agent terminal | Open | B3. |

## Slices

| Slice | Delivers | Depends on | Issue |
| --- | --- | --- | --- |
| [B1](#b1-gate-records) | `steward gate record\|show`; `pr ready` reads a recorded verdict | — | new |
| [B2](#b2-the-github-watcher) | `steward watch github` for the project's PRs, and `steward pr wait` | — | new |
| [B3](#b3-spike-mcp-isolation-and-orca-pre-launch) | Answers to the two §7 spikes | — | new |
| [B4](#b4-mcp-catalog-and-rendering-for-plain-lanes) | `catalog/mcp.toml`, `[mcp]` in `project.toml`, `steward mcp list\|render`, plain lanes on their role's set | B3, #372 | new |
| [B5](#b5-steward-launch-steward-root-and-orca-lanes-on-the-rendered-set) | `steward launch`, `steward root`, `steward secret header`, Orca lanes on their role's set | B3, B4, #373 | new |
| [B6](#b6-spike-keepassxc-as-the-secret-service-provider) | The answer to the KeePassXC Secret Service spike | #372 | new |
| [B7](#b7-steward-report) | `steward report write\|append\|attach\|show`; the viewer's Reports page | — | new |
| [B8](#b8-the-host-id-under-the-root) | The host id at `<root>/local/host-id` | — | new |
| [B9](#b9-the-lease) | `steward lease show\|take\|release`, epochs, fencing, the lease checks (vault writes among them) | B8, B2, #374 | new |
| [B10](#b10-steward-handoff) | `steward handoff` | B9 | new |
| [B11](#b11-steward-resume) | `steward resume` | B9, B10, #373 | new |
| [B12](#b12-parking-and-lane-redispatch) | `handoff --park` and `steward lane redispatch` | B7, B10, B11 | new |
| [B13](#b13-the-generic-check-runner) | `steward watch checks <group>` | — | new |

B1, B2, B3, B7, B8 and B13 can start at once. The secret issues run beside them in the order #372, #373,
#377, #374.

**Phase 1b is done when:**
- CI is green on `main`.
- Every spike above has an answer.
- On one host, a steward slice ships with each of these in use: its lanes get their role's MCP set (B4,
  B5), a token reaches an MCP server only through `secret run`, the coordinator reads PR state from
  `watch github` instead of `gh`, and the gate's verdict is on the PR or recorded (B1).
- A `handoff` and `resume` round trip between two scratch roots on this host keeps every lane, report and
  event (B10 to B12). Each root runs under its own HOME with `XDG_CONFIG_HOME` unset, so neither adopts
  this host's old id (B8) and the two get distinct host ids, as two machines would. The copy between the
  roots leaves out `local/`, as `.stignore` does, so no host id is copied. The real two-machine round
  trip is phase 4b.

---

## B1. Gate records

**Goal:** a gate's verdict survives GitHub refusing the gate's write, and the coordinator reads it in one
place (DESIGN §2, the `gate record|dispose|show` row; the owner's "gate records" gap).

**Scope:**
- `steward gate record --pr N --head <sha> --verdict clean|findings --body -`, run by a gate lane. It writes
  a `gate.recorded` event with the PR, the head, the verdict and the body as a blob. It refuses outside a
  gate lane. It also refuses when the head is not the one the lane was started with (`lane.started`'s
  `--head`), so a verdict always names the commit it reviewed.
- `steward gate show <N>` prints every recorded verdict on the PR, per head, newest first, with the lane
  that recorded it.
- `steward pr ready <N>` accepts a recorded verdict on the current head only when no GitHub verdict by the
  lanes' account is there. It names that source on its READY line. A recorded verdict counts only from a
  lane started `--kind gate` for that PR at that head.
- The `steward-gate` skill: when GitHub refuses the verdict review twice, the gate runs `gate record` in
  place of today's `steward note --subject pr:<N>`. The `steward-merge` skill names the recorded source.
- `gate dispose` (REAL or THEORETICAL per finding) waits until findings are structured. This slice records
  the verdict and its body only.

**Acceptance criteria:**
- A gate lane's `gate record` on its own head writes one `gate.recorded`, and `gate show` prints it.
  - An author lane's `gate record` is refused, and so is a record for another head.
  - Neither refusal writes an event.
- `pr ready` with no GitHub verdict and a clean record on the head prints READY and names the record.
  - With the record on an older head, it prints the "no gate verdict" blocker.
  - With a GitHub verdict on the head, that verdict decides, whatever is recorded.
- A body holding a secret-shaped string is refused by the scrubber, naming the pattern and never the value.
- `now` and the viewer's Lanes page show a gate lane's recorded verdict.
- It works on macOS as on Linux.

**Tests:** a fake `gh` that answers or refuses the review read; gate and author lanes from the S4 fixtures.

## B2. The GitHub watcher

**Goal:** one GitHub poller per project, so the coordinator stops reading PR state with `gh` on every wake
(DESIGN §2's `watch github` and `pr wait` rows; the owner's "GitHub watcher" gap).

**Scope:**
- `steward watch github` follows the monitor protocol: `START` first, edge-triggered lines, a cursor in
  `<root>/local/monitors/`, and every line an event.
  - It polls the open PRs of every `[[repos]]` slug in `project.toml`. Conditional REST requests carry
    ETags, so an unchanged answer costs no rate limit. One batched GraphQL query per tick reads review
    threads and reviews.
  - It writes transitions as events: `pr.head` (new head), `pr.ci` (a check run's or commit status's state
    on the head, pending ones included), `pr.verdict` (a gate verdict review by the lanes' account on the
    head), `pr.threads` (unresolved count), `pr.merged`, `pr.closed`.
  - Its lines are `HEAD`, `CI`, `VERDICT`, `THREADS`, `MERGED` and `CLOSED`, each with `pr:<N>` as the
    subject.
  - Its token comes from `gh auth token`, read once per start and never logged.
- `steward pr wait <N> --head <sha> [--timeout <s>]` reads those events and never polls GitHub itself.
  - CI on the head *passes* by `pr ready`'s rule, and never while a check that will run on the head has not
    started yet: a second workflow, a `workflow_run` chain or a status posted later. The slice decides how
    steward knows which checks to expect, for example the CI job names `project.toml` lists (DESIGN §1
    item 1) or a settle window, and states the limit that remains. `pr ready`, which has the same race,
    uses the same answer.
  - Each outcome has its own exit code: passed, failed, `--timeout` with CI still pending, the head moved,
    and the PR merged or closed. No outcome's code is one steward already gives another meaning: 0 is
    success; 1 is every refusal (`cli.main`'s and each command's own), the launcher under a Python older
    than 3.11 and a traceback; 2 is a usage error; 3 is `lane ask`'s "no reply yet". So a refusal or a
    crash is never read as an outcome.
- The cache gains a `prs` table projected from those events. `steward now` shows each open PR's head, CI,
  verdict and unresolved threads.
- A second copy of the watcher on the same host refuses. That is the phase 1 exception, until B9 adds the
  lease check.
- Issues, milestones and receipts are left for the release phase.

**Acceptance criteria:**
- With a fake GitHub API (an `http.server` in a thread):
  - a new head, a CI conclusion, a verdict, a thread change, a merge and a close each print one line and
    write one event;
  - an unchanged state prints nothing;
  - a 304 answer counts as unchanged.
- Killing and re-arming the watcher repeats at most the line in flight, with the same subject.
- `pr wait` exits with each outcome's own code against recorded events, and never calls the fake API. A
  refusal (run from a removed cwd) exits 1 and a usage error 2, and no outcome exits 1, 2 or 3.
- With one check run green and another pending, `pr wait` keeps waiting. With one run green and an expected
  check not created yet, it keeps waiting, and `pr ready` does not print READY.
- A 403 that names the secondary rate limit, or a `retry-after` header, delays the next tick by at least
  that long. The watcher says so in one line and never retries in a loop.
- No request, line or event holds the token. The fake API checks that the header carries it.
- It works on macOS as on Linux.

**Tests:** the fake API with recorded REST and GraphQL shapes; the watcher read line by line with timeouts;
the injected clock.

## B3. Spike: MCP isolation and Orca pre-launch

**Goal:** answer the two §7 spikes before B4 and B5 depend on them.

**Scope:**
- **`--strict-mcp-config` against claude.ai connectors.** Launch a real `claude -p` with an empty
  `--mcp-config` and `--strict-mcp-config`, first without and then with `--settings`
  `{"disableClaudeAiConnectors": true}`. Record which MCP servers and connectors the session lists each
  time. Use an account that has a connector connected, and do this on the coordinator's host, not in a
  lane, since it needs the owner's login.
- **Orca dispatch into a pre-launched terminal.** On a scratch Orca (an isolated `orca-ide serve`, never the
  owner's), open a terminal that runs `claude` with steward's flags, then run
  `worker-start --task <id> --terminal <handle>`. Record whether the worker is dispatched into that agent,
  and whether `worker_done` comes back.
  - If it is not, test the fallback: `.claude/settings.local.json` and `.mcp.json` written into the
    worktree before `worker-start --worktree path:<p>`.
  - For Codex, record whether a trusted project's `.codex/config.toml` can turn off the user config's
    plugin servers.

**Acceptance criteria:**
- DESIGN §7's two "Assumed" rows become "Verified" or "No", each with the version tested, the date and the
  commands. §7 item 4 names the chosen Orca path.
- The PR body holds the evidence: commands and outputs, with no token or account id.
- Every process and Orca instance the spike starts is stopped.

## B4. MCP catalog and rendering for plain lanes

**Goal:** each lane gets exactly its role's MCP servers, and the log records which (DESIGN §7 items 1 to 6;
decisions 17 and 18; the owner's "per-lane tool access" gap).

**Scope:**
- `catalog/mcp.toml` in the tool repo, with decision 17's first contents: `cloudflare`, `resend`, and
  `dokploy` split into staging (`write`) and production (`prod-write`).
- In `project.toml`, `[mcp] servers` selects the project's set, `[mcp.roles]` gives each lane kind its
  list, and the project's own entries extend the catalog as `[mcp.catalog.<name>]` tables, under a key of
  their own, since `servers` is already the list (checked with `tomllib.loads`):

  ```toml
  [mcp]
  servers = ["cloudflare", "dokploy-staging", "mine"]

  [mcp.roles]
  gate = ["cloudflare"]

  [mcp.catalog.mine]
  transport = "stdio"
  command = "mine-mcp"
  args = ["--read-only"]
  auth = "none"
  access = "read"
  ```

  Config validation enforces each role's hard limit from §7's table.
- `steward mcp list [--role <r>]` prints names, transport, access and auth kind, never a secret.
- `steward mcp render --agent claude|codex --role <r> --worktree <path>`:
  - for Claude, it writes `<worktree>.mcp.json` and the `--settings` JSON, with
    `disableClaudeAiConnectors: true` and `allowedMcpServers` equal to the role set;
  - for Codex, it prints the `-c mcp_servers.<name>.<key>=…` overrides.
  - An `env`-auth stdio server is wrapped as `steward secret run --env NAME=<entry> -- <command>`.
  - An `http` server with header auth gets a header helper that runs `steward secret header <entry>`
    (built in B5). Until then, rendering such a server refuses by name.
- `lane start` on the plain backend renders the set in place of S4's empty config, without changing the
  launch flags. `lane.started` records `role`, `mcp` (names), `connectors` (`off`) and the rendered
  config's hash. The viewer's Lanes page shows them.
- `doctor` diffs the user-global configs (`~/.claude.json` `mcpServers`, `~/.codex/config.toml`
  `[mcp_servers]`) against the catalog by name only. It warns on each server that is not in the catalog.
- `mcp elevate` waits for the first ops or incident lane; see [Later](#later).

**Acceptance criteria:**
- A gate lane's rendered set has no `write` or `prod-write` server, and an investigator's has only `docs`
  and `read` servers. A `project.toml` that gives a role more fails validation, naming the role and the
  server.
- The fake `claude` records `--mcp-config <worktree>.mcp.json --strict-mcp-config` and a `--settings` JSON
  that holds `disableClaudeAiConnectors: true` and the role's `allowedMcpServers`. The fake `codex` records
  `--ignore-user-config` and exactly the role's `-c mcp_servers.*` overrides.
- No rendered file, argument, event or line holds a secret value. An `env` server's command is
  `steward secret run …`, and the fake vault's value reaches only the server process.
- The rendered config's hash on `lane.started` matches the file the lane got.
- `doctor` names a user-global server that is not in the catalog, by name only.
- It works on macOS as on Linux.

**Tests:** the S4 plain-lane fixtures with a fixture catalog; a fake stdio MCP server that records its
environment; fake `secret-tool`.

## B5. `steward launch`, `steward root` and Orca lanes on the rendered set

**Goal:** Orca lanes and the root session get the same per-role set as plain lanes. This ends the phase 1
known limit that Orca lanes inherit the user-global MCP set (DESIGN §2 Known limits, §7 item 4).

**Scope:**
- `steward launch --role <r> -- <agent …>` renders the role's set (B4) and execs the agent with the
  rendered flags.
- `steward root [--agent codex]` launches the coordinator through it with the coordinator role.
  Connectors stay off unless the owner lists them (decision 18).
- `steward secret header <entry>` prints the header JSON for an `http` server's header helper. It reads
  through `secret run`'s backends and prefix check, and its event is `secret.read`.
- `lane start` on the Orca backend uses the path B3 chose: pre-launch through `steward launch`, or the
  fallback files. `lane.started` records the same `role`, `mcp`, `connectors` and hash as on plain.
- DESIGN §2 drops the Orca MCP known limit.

**Acceptance criteria:**
- Against the fake `orca-ide`, an Orca gate lane's agent gets the gate's rendered set, by B3's path. The
  fake records the order: the worktree, then the launch or the files, then `worker-start`.
- `steward launch` passes the agent the rendered flags and nothing of the user-global set.
  `steward root` uses the coordinator role.
- `secret header` prints the header for an allowed entry and refuses one outside `agent_prefix`, before
  any read. Its output never reaches a log, event or refusal.
- One live smoke test, run by the coordinator on a scratch Orca and recorded in the PR: an Orca lane
  started with `steward lane start` lists only its role's servers.
- It works on macOS as on Linux.

**Tests:** fake `orca-ide` replay, the fake agent's recorded arguments, fake `secret-tool`.

## B6. Spike: KeePassXC as the Secret Service provider

**Goal:** know whether existing `secret-tool lookup …` calls by attribute keep working when KeePassXC, not
gnome-keyring, serves Secret Service (DESIGN §6.5, decision 15). The answer is needed before phase 4b
switches the provider on the owner's go.

**Scope:**
- Run KeePassXC as the Secret Service provider in a private session bus (`dbus-run-session`), never on the
  owner's session bus and never against the owner's keyring or vault.
- Use a scratch vault whose exposed `agents` group holds an entry with the same attribute shape as today's
  (`service`, `environment`, `purpose`), and a second entry that matches the same lookup.
- Record:
  - what `secret-tool lookup` by those attributes returns;
  - what it returns when two items match;
  - what `secret-tool lookup Path /…` (#372's read) returns;
  - whether anything outside the exposed group is reachable.
- Linux only: macOS has no Secret Service and uses the broker (#373).

**Acceptance criteria:**
- DESIGN §6.5's "phase 1b verifies this" sentence becomes the recorded answer, with the KeePassXC version,
  the date and the commands. A wrong assumption gets a DESIGN correction or an issue.
- No FreightClaims entry, value or file is used.
- The private bus and every process the spike starts are stopped.

## B7. `steward report`

**Goal:** lanes bank their evidence as they go, in a report the coordinator and the viewer read (DESIGN §2,
the `report` row; §3's `reports` and `attachments` tables). B12's parked lanes write theirs here.

**Scope:**
- `steward report write --kind <kind> --title <t> [--pr N] [--issue N] --body -` starts a report. It writes
  a `report.written` event, with the section as a blob, and prints the report id.
- `report append <id> --body -` adds a section. `report attach <id> --name <n> --file <path>` adds a file
  as a blob, with its media type.
- `report show <id>|--lane <lane>` prints the sections in order. `lane done --report <id>` links the report
  to the lane.
- A report is written by the lane that started it, or by root.
- The viewer gains the Reports page, with each section HTML-escaped and attachments served from blobs.
- The `steward-lane` skill: the lane banks its evidence with `report append` and names the report in
  `lane done`. That adds back the S7 omission.

**Acceptance criteria:**
- write, append, attach and show round-trip the exact bytes, including a section that holds `<script>`,
  which the viewer renders as text.
- A lane cannot append to another lane's report; the refusal writes no event.
- A secret-shaped section is refused by the scrubber.
- A rebuilt cache shows the same reports.
- It works on macOS as on Linux.

**Tests:** the S4 lane fixtures; the viewer in a thread, as S8 does.

## B8. The host id under the root

**Goal:** the host id, steward's last file outside the root that is not a named exception, moves in (the
owner's root rule; decision 24).

**Scope:**
- The host id, which names the log directory `state/log/<host-id>/`, is read from `<root>/local/host-id`.
- The old id sits beside the registry, where `events.host_id` keeps it today:
  `$XDG_CONFIG_HOME/steward/host-id` when `XDG_CONFIG_HOME` is set, otherwise `~/.config/steward/host-id`
  (`registry_path`). Adoption reads that same path, so a host with `XDG_CONFIG_HOME` set keeps its log
  directory too.
- Who creates `local/host-id`: the first owner-side command that needs the id. That is `init` for a new
  root and, for an existing root after the update, root's first command that appends, or `doctor`, or a
  watcher. It writes the old id's value when that file exists, and otherwise a new id, as today.
- A lane never creates it, on either agent. A Codex lane cannot: its writable roots under `local/` are
  `local/cache` and its own worktree in `local/worktrees/` (DESIGN §2), never `local/` itself. A Claude
  lane does not, so one rule covers both. A lane that finds it missing reads the old file's value and
  writes nothing. That is the case of a lane live across the update whose `lane heartbeat` or `lane done`
  comes before root's first command, so its event still lands in the host's existing log directory. With
  neither file, the lane's command refuses in one line and names `steward doctor`, which root runs. The
  lane's event is not written, and the refusal says so.
- The old file is never written again and never removed: it is the owner's to delete.
- DESIGN §3 and decision 24 name the new path.

**Acceptance criteria:**
- With an old host id, the root's id equals it and new events go to the same directory, both with
  `XDG_CONFIG_HOME` set and without it.
- With none, a new id is written once, mode 600. Two roots on one host each get their own id.
- A lane's append with `local/host-id` missing lands under the old id and creates no file. With neither
  file, it refuses, naming `steward doctor`.
- Nothing beside the registry is created or changed.
- A `local/host-id` that is a link, or that does not hold one id line, refuses in one line with its
  remedy, as other `local/` files do (`events.beneath`).
- It works on macOS as on Linux.

**Tests:** temporary roots and HOME; the two-host fixtures of S3.

## B9. The lease

**Goal:** one coordinating machine per project, with split brain prevented by a compare-and-swap on a git
ref (DESIGN §6.2; decision 3).

**Scope:**
- The lease is `refs/steward/lease` in the ops repo that `project.toml` names (steward's own in
  `kulmin/steward`). Each take or release is a commit whose message records host, epoch and reason.
- A take is DESIGN §6.2's compare-and-swap, a fast-forward that is never forced: of two racing takes, the
  ref's first create included, exactly one wins.
- `steward lease show` reads the ref with `git ls-remote`. `lease take [--steal --reason <why>]` and
  `lease release` push it, paced as GitHub writes. Each writes a `lease.taken` or `lease.released` event.
- Events carry the holder's epoch. Fencing follows DESIGN §6.2: an older-epoch event that had not reached
  the stealing host when it ran `lease take --steal` is *fenced*, shown so in `now` and the viewer and
  never projected as current state. Every other older-epoch event is history and projects as before, so
  the previous holder's lanes, reports and other state survive a handoff and a steal.
- Which events are fenced follows from the log alone: the same on every host and on every rebuild, whatever
  order the day files sync in. The slice designs what a steal records and how projection applies it
  wherever the steal sorts, and proves this property.
- The lease checks, which end the phase 1 exception (§2):
  - `lane start`, `pr ready`, `watch inbox` and `watch github` refuse without the lease, with
    `LEASE: held by <host> since <time> (epoch N)`;
  - so does every vault write (§6.2, and §6.5's "Lease holder only"): B9 adds this check to #374's writes,
    `secret set` among them;
  - the holder re-reads the ref before each dispatch and each merge check;
  - `doctor` flags a missing lease.
  Read-only commands, the viewer and `secret run` (reads) work everywhere.
- The `steward-coordinator` and `steward-portability` skills. `--steal` needs the owner's explicit OK.

**Acceptance criteria:**
- Two scratch hosts take the lease against one bare remote at once: exactly one wins, and the other
  refuses with the holder's line.
- The fake remote's log shows no forced update.
- With the lease held elsewhere, `lane start`, `pr ready`, `watch inbox`, `watch github` and `secret set`
  refuse before any side effect; the fake vault is unchanged. `now`, `log`, `view` and `secret run` still
  work.
- After `take --steal`, each old-epoch event that had not reached the stealer is fenced, and each that had
  still projects, with the incremental cache equal to a rebuild on the stealer, the old holder and a third
  host. Rows cover an event written before the steal but synced after it (it sorts before the steal's
  `lease.taken`), an event in a day file that syncs after the same host's next one, a host none of whose
  log had reached the stealer, and two steals, where the steal that ended an event's epoch fences it.
- After an ordinary release and take, no event of the old epoch is fenced.
- `lease take` on the host that already holds the lease succeeds and writes no event.
- It works on macOS as on Linux.

**Tests:** a bare remote as the ops repo; two host directories, as in S3; the injected clock.

## B10. `steward handoff`

**Goal:** the machine giving up the lease leaves nothing behind that the next one needs (DESIGN §6.6; the
owner's "moving between machines" gap).

**Scope:**
- `steward handoff [--to <device>]` runs §6.6's steps in order and refuses at the first that fails,
  naming it:
  1. every lane is retired;
  2. every checkout `project.toml` lists, and the tool repo, is clean or pushed;
  3. the inbox is drained and acknowledged, and the run is recorded as ended (`run.ended`);
  4. every watcher on this host is stopped, with its last cursor logged;
  5. no `agents.sync-conflict-*.kdbx` is in `vault/`;
  6. the log is fsynced and a `handoff` event is written;
  7. the lease is released (B9);
  8. steward waits for Syncthing's `/rest/db/completion` to reach 100% toward `--to`, or warns when that
     device is offline.
- This slice defines the coordinator run record: the events that start and end a run, and how root starts
  a new one, which `lane start` requires after `run.ended` and a refusal after step 3 names. A run ends
  once, even when a refused handoff is retried.
- A refusal at steps 1 to 6, or a release that GitHub refuses at step 7, leaves the lease held.
- Step 8 comes after the release. When the device is still below 100% at the timeout, handoff exits
  non-zero and says that the lease is already released and the sync is incomplete, naming the device and
  its completion. It never takes the lease back, since another host may already hold it.
- A vault conflict copy refuses the handoff and names the copy. The owner merges it at their own terminal,
  since only the owner's process holds the vault password (#373).
- §6.6 step 5's dev stacks and containers wait for steward's cleanup commands. Until then, handoff names
  each process this host's lane records still hold.
- `--park` is B12.

**Acceptance criteria:**
- Each failure at steps 1 to 6, and a refused release at step 7, refuses with its own reason and leaves the
  lease held.
- A clean scratch project hands off, and the log holds `run.ended`, then `handoff`, then `lease.released`.
- A handoff refused at step 4 and run again writes no second `run.ended` for the run. While the run is
  ended, `lane start` refuses until root starts a new one.
- Syncthing's API is the fake. A device below 100% blocks until the timeout; handoff then exits non-zero
  with the lease released, says so, and writes no new `lease.taken`.
- The Syncthing API key is read from Syncthing's own config and never printed or logged.
- It works on macOS as on Linux.

**Tests:** scratch roots, the bare remote, the fake Syncthing API, a fixture conflict copy.

## B11. `steward resume`

**Goal:** the machine taking over continues from the synced state (DESIGN §6.6).

**Scope:**
- `steward resume [--steal --reason <why>]` runs §6.6's steps in order:
  1. the tool repo is pulled, and `install` re-run when it changed;
  2. Syncthing is up to date from the previous holder, with no conflict copies in `state/`, `memory/`,
     `project.toml` or `vault/`;
  3. the lease is taken (B9);
  4. projects are registered, and every listed repo is cloned or fetched at its path, with submodules and
     its `setup`;
  5. memory and secrets:
     - `init`'s memory link is made;
     - resume fails fast when the agent key file (§6.5) is missing, naming its path: the key file is
       machine-local and never synced, so a new machine is exactly where it is absent;
     - the broker check runs: #373's broker answers for `agent_prefix`, or resume warns and names
       `steward secret unlock`, never prompting;
  6. the cache is rebuilt and the hybrid logical clock advanced;
  7. a new coordinator run is started (B10's run record); under Orca, a new Orca run is created and
     bound. The old run lived on the other machine: it is recorded as ended when handoff did not (a
     steal), and it is never rebound;
  8. `steward now` is printed.
- Resume can be run again after any refusal and goes on from where it stopped: a step already done changes
  nothing the second time, and a lease this host already holds is not a refusal.
- Regenerating `.stignore` (§6.3 step 4) is phase 4b; until then resume says it skipped it.
- The scan of `~/Projects` for `project.toml` runs once and stops at `.git`, `node_modules` and `src/`.
  This closes the PHASE-1 "Later" note.
- On a Mac, the home is `/Users/<user>`. Resume relies on no absolute path from the other machine.

**Acceptance criteria:**
- After B10's handoff of a scratch project, resume on a second scratch host takes the lease, clones the
  repo from the bare remote, rebuilds the cache, and prints the same `now` as the first host's last one.
- A lease another host holds refuses without `--steal`.
- A conflict copy refuses and names it.
- A missing broker warns, naming `steward secret unlock`, and never prompts: the in-process row fails on
  any `getpass`.
- A missing key file refuses at step 5, naming its path, before the broker check and the cache rebuild.
  With the key file installed, resume run again succeeds without `--steal` and writes one `lease.taken`.
- Against the fake `orca-ide`, resume creates and binds a new Orca run and never binds the old run's id.
  After a steal, the old run is recorded as ended; after a handoff, it is not ended again.
- The first event written after resume orders after every synced event, even with the new host's clock an
  hour behind.
- Resume run with a HOME under `/Users/` (faked) resolves the same project.
- It works on macOS as on Linux.

**Tests:** two scratch hosts; the bare remote; the fake Syncthing API; a fake broker socket.

## B12. Parking and `lane redispatch`

**Goal:** a move does not wait for every lane to finish (DESIGN §6.6 step 1, and the `redispatch` row).

**Scope:**
- `handoff --park`:
  - tells each live lane, with `lane send`, to push its work to its branch, append its report (B7) and
    finish, and waits for each one's `lane done`;
  - records each finished lane as `parked`, with branch, head, brief and report;
  - parks no lane that finished with unpushed commits, and refuses the handoff naming it.
- `steward lane redispatch <old lane>` starts a fresh lane of the same kind:
  - its brief is the stored brief behind a resume preamble that names the branch, the head and the report;
  - it runs on the pushed branch, in a fresh worktree;
  - it records `redispatched_as` on the old lane.
- `resume` prints the parked lanes as its re-dispatch list.

**Acceptance criteria:**
- A parked fake lane's branch and report reach the second host through the bare remote and the log.
  Redispatch there starts on that head with the stored brief and the resume preamble, in that order.
- A lane that finishes with unpushed commits is not parked, and the handoff refuses, naming it.
- A parked lane is redispatched once; a second `redispatch` refuses and names the new lane.
- It works on macOS as on Linux.

**Tests:** the S4 fake agent, two scratch hosts and the bare remote.

## B13. The generic check runner

**Goal:** a project's own health checks run as a steward watcher (DESIGN §2's `watch checks` row;
decision 11).

**Scope:**
- `steward watch checks <group>` runs the checks that `[checks.<group>.<name>]` in `project.toml` declares:
  a command, an interval and a timeout.
  - A check whose command exits non-zero prints `ALERT <group>/<name> …` once.
  - The next success prints `CLEAR`.
  - A line the check prints in the form `EVENT <text>` is passed on as an `EVENT` line.
  - State and cursor live in `<root>/local/monitors/`.
- Each check is throttled to its own interval, so a slow check never delays another. This applies the
  PHASE-1 "Later" note about `watch expectations` to the new runner.
- A check runs as the owner, so it runs only as `project.toml` declares it, which a Codex lane cannot
  write; DESIGN names the Claude lane limit (§2 Known limits). An expectation's check differs: it runs
  from the host copy that `expect add` writes under `local/`, never from `project.toml`.
- A check that needs a credential names it as `secret run --env NAME=<entry> -- <cmd>`.
- **Out of this repository's scope:** the FreightClaims checks (health, api, signin, inbound, outbound,
  jobs, forms, takein, containers). They are that project's plugins, ported there when the owner allows
  work on FreightClaims. This slice's fixtures are generic.

**Acceptance criteria:**
- A fixture check that fails, then passes, prints `ALERT` once and then `CLEAR` once. An unchanged state
  prints nothing.
- A check that hangs past its timeout counts as failed, and its process group is ended.
- A slow check does not delay a fast one's interval.
- Kill and re-arm repeat at most the line in flight.
- It works on macOS as on Linux.

**Tests:** fixture checks as small scripts; the watcher read line by line; the injected clock.

## Open questions

- **Heavy slots and dev-stack locks (for the owner, when `heavy` lands; not phase 1b).** DESIGN §2 had put
  them under `~/.local/state/steward/`, because they bound the host's RAM across projects: FreightClaims
  and steward lanes share this host. The owner's root rule allows nothing of steward outside a root, and
  per-root slots would not bound the host. The owner decides between the two. The PHASE-1 "Later" note on
  Codex writable roots for heavy slots waits for the same answer.

## Later

- `steward mcp elevate` (DESIGN §7 item 6, decision 19), with the first ops or incident lane.
- `gate dispose` per finding, once findings are structured (B1).
- Issue, milestone and release transitions in `watch github`, with receipts (phase 2 and the release
  skill).
- `steward rules`, with `steward decide`, in phase 2. PHASE-1's S7 listed `rules` for phase 1b, but it
  prints the project's active `decision` events (DESIGN §1, item 2), and none exist until `decide` writes
  them and phase 2's import brings in the owner's rulings (DESIGN §9). Until then a project's rules reach
  every author and gate brief as `rules/` snippets (DESIGN §1, item 6), which phase 1 built. The
  `steward` skill names `steward rules` once it lands.
- The PHASE-1 "Later" notes that no slice above closes stay there:
  - `watch lanes`' sign of life;
  - authenticated `lane.message` delivery;
  - `watch expectations` still runs every check on every tick, one after another (S6). Throttle each to
    its own interval, as B13's runner does, so a slow check does not delay the others.
