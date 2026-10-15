# Portable workflow: skills, one CLI, and work state that syncs per project

This is a design only, written 2026-10-15. Nothing has been moved, installed or changed. The working name for the tool and the
skill family is **`steward`** (open question 1). The inventories behind this design are in this folder:
`INVENTORY-tooling.md` (every bin/ script), `INVENTORY-memory.md` (all 166 memory notes, classified) and
`INVENTORY-orca-codex-layout.md` (Orca, Codex, the codex-monitors plugin, and ~/Projects today).

## What changes for the owner

- **The workflow becomes installable.** One git-hosted repo holds about a dozen skills, the CLI and the
  viewer. A fresh machine needs one command (§2). Claude Code and Codex read **the same skill files**,
  because Codex already reads `~/.agents/skills` natively.
- **Work state is portable.** Sync `~/Projects` with Syncthing, install the tool, and run `steward resume`
  on the other machine to continue. `steward handoff` on the old machine makes that safe (§6).
- **There are no more loose state files.** Each project's history is an append-only event log, with one
  file per machine per day, plus content-addressed blobs. Both are conflict-free under Syncthing. A local
  SQLite cache is rebuilt from them. Everything STATE.md, RECEIPTS.md, worker-specs/, ledger/ and
  state/*.jsonl hold today becomes events.
- **You can watch it in a browser.** `steward view` opens a local, read-only page per project with these
  views: Now, Lanes, PRs and gates, Releases and receipts, Decisions, Questions for you, Cases, Log,
  Reports, Secrets access.
- **Secrets are shared and safe.** A KeePassXC vault syncs encrypted. Agents use secrets only through
  `steward secret run … -- <cmd>`, never as values in argv or the transcript. A separate agent vault keeps
  your personal secrets out of their reach. Every access is logged by name.
- **MCP servers follow the project and the role.** One catalog, a selection per project, and a subset
  per role. The configuration is generated at each launch, so a reviewer never gets a server that can
  write to production, and each lane's servers are logged. Tokens come from the vault, never from config
  files (§7).
- **The tooling records state, not root's memory.** Dispatch, worker_done, retirement, pushes, CI,
  gates, merges, expectations and monitor alerts are recorded automatically. Root records only
  judgement: notes, decisions and questions.
- **Every FreightClaims rule carries over.** Generic rules become skill text with your verbatim quotes;
  FreightClaims facts stay project-scoped.
- **Nothing changes during the v1.1.5 release.** The plan is to build and shadow first, switch the
  coordinator between releases, and move folders only when you say go (the folder change is on hold).

---

## 1. Skills

All skills live in one repo, as `skills/<name>/SKILL.md`, with `references/*.md` for long material
loaded on demand (the same pattern Orca's own skills use). They are installed once into
`~/.agents/skills/`, which Codex reads natively. `~/.claude/skills/<name>` is a symlink into it, as
orchestration and orca-cli are today.

| Skill | Purpose | Trigger |
| --- | --- | --- |
| `steward` | Entry point and owner-rules digest: who is root, what authority it has, what to load next, and how to read project rules (`steward rules`). | Session start as root or lane in a steward project; after compaction. |
| `steward-coordinator` | The root loop: lease check, bind and fence the run, arm monitors, then wake → drain → process → ACK → end turn. Covers decide end to end, token economy, the single-root guard, and never ending a turn with stated intent. | Acting as root. |
| `steward-dispatch` | Briefing and launching lanes: file the issue first, check for a live lane, brief the property rather than the mechanism, choose the model, one dispatch per new task, an outcome check per instruction. The brief template lives here. | Before any worker-start or instruction to a lane. |
| `steward-lane` | The worker contract (today's "Worker digest"): checkpoints and inbox, exact-head verification, publish immediately, signed non-force pushes, heavy slots, stop what you start, bank evidence as you go, report through `steward report`, use secrets only through `steward secret run`. | Injected into every brief; a lane loads it first. |
| `steward-gate` | The independent exact-head gate: a fresh worker runs `/code-review high <PR> --comment` (Codex: `$code-review`). Gates verify rather than redo and mutate rather than read; REAL vs THEORETICAL findings; delta scope; circuit breaker at 5 rounds; the local ledger only when GitHub returns 422. | Dispatching or running a gate; reading a verdict. |
| `steward-merge` | Merge readiness, `steward pregate`, overlap prediction, disjoint-behind-main, no stacks (native stacks only when unavoidable), cancel red runs, squash with `--match-head-commit`. | Before every merge. |
| `steward-release` | A milestone per release, a receipt per merged PR, staging acceptance per merge, a final RC pass on the exact SHA, owner tags SemVer, features finished in the same release, never move a tag. | Release planning, acceptance, tagging. |
| `steward-acceptance` | Visible-browser evidence, labelled before/after screenshots for visible changes (`gh --attach`), the staging acceptance recipe, and the project's login plug-in. | Acceptance or browser-proof lanes. |
| `steward-monitors` | The monitor set, the line protocol, re-arming, proving a monitor emits, one GitHub poller, Monitors rather than background shells, and the Codex `$monitors` path. | Arming or debugging any watch. |
| `steward-state` | What is recorded automatically, what root records by hand (`note`, `decide`, `ask-owner`, `case`, `pin`), `steward now` after compaction, never rebuilding state from a summary, never overstating an outcome. | Any state change root must record; after compaction. |
| `steward-portability` | Handoff and resume, the lease, Syncthing rules, secrets (§6), and MCP sets per role and elevation (§7). | Moving between machines; a lease refusal; secret setup. |
| `steward-cleanup` | Retire every worker_done in the same turn (`steward lane retire`); worktree, process and container safety; RAM budget; sweeps. | worker_done, merge, sweep, shutdown. |
| `steward-memory` | Memory hygiene. A generic rule goes into a skill PR, a project fact into project memory, an owner ruling into `steward decide`. One fact per note, hubs, index size limits, supersession. | Saving or reorganising memory. |
| `steward-engineering` | Engineering lessons (probes, mutation hygiene, guards, profiling) and per-tool trap references (git, GitHub API, Actions, zsh, TypeScript, Vitest, Postgres, Orca browser). | Lanes debugging, testing or reviewing. |

**How project rules plug in, without forking the skills:**
1. One small `project.toml` per project names its repos, CI job names, staging and production commands,
   secret entry names and watchers.
2. Project owner rulings are `decision` events with scope `project`. `steward rules` prints the active ones
   with quotes and dates, and the `steward` skill has root and lanes run it at start.
3. Project facts stay in the agent's project memory, which moves into the project tree so it syncs
   (§6.4). `steward memory export` renders the facts for Codex (open question 5).
4. A repo's `AGENTS.md` stays that repo's own contract for commits and PRs, and both agents load it natively.
5. Project-specific procedures (FreightClaims production, ZITADEL, the legacy levers) become a **project
   skill** in the project's ops repo (`.agents/skills/freightclaims-ops/`), which both agents discover
   per repo. The generic skills never mention FreightClaims.

**Claude first, Codex parity.** Both agents use the same SKILL.md files. The differences are confined to
labelled "Codex:" paragraphs: the review command is `$code-review`; model choice goes through
`openai-docs`; monitors are armed through the `codex-monitors` plugin with a re-arm at most every 30
minutes, or Codex uses the native no-waiter loop proven on 2026-10-09. The parity checklist is phase 5 in §9.

## 2. Tooling: one CLI

**Language: Python 3.11 or later, standard library only** (`sqlite3`, `tomllib`, `http.server`, `urllib`,
`subprocess`, `fcntl`). Every working script today is already Python or bash. The owner's
`codex-monitors` helper is stdlib Python 3.11. SQLite and an HTTP server ship in the standard library, so
a fresh Linux or macOS machine has **nothing to install**, and agents read and patch Python easily.
Node was rejected because `node:sqlite` is newer and less settled than Python's and npm dependencies
creep. Go and Rust were rejected because they need a build per platform and slow iteration; they are
worth revisiting only if startup time matters. External tools it calls: `git`, `gh` (only for its auth
token), `orca-ide` or `$ORCA_CLI_COMMAND` (never bare `orca` on Linux), `docker` (cleanup checks),
`secret-tool` or `keepassxc-cli` (§6.5), and Syncthing's local REST API (handoff).

**Fresh machine install, one command** (the repo is git-hosted, private):

```sh
git clone git@github.com:<owner>/steward ~/Projects/<owner>/steward && ~/Projects/<owner>/steward/install
```

`install` is idempotent and does six things:
1. Links `~/.local/bin/steward`.
2. Links the skills into `~/.agents/skills` and `~/.claude/skills`.
3. Registers the Codex plugin marketplace.
4. Writes the `.stignore` templates (§6.3).
5. Prints the remaining per-machine steps: `gh auth login`, vault unlock and key file, Orca install.
6. Runs `steward doctor`.

Updating is `git pull` followed by `install`. The tool repo is moved by git, not by Syncthing.

**Project resolution.** Lanes run in Orca worktrees far from the project, so the tool looks for the
project in this order:
1. `--project`.
2. `$STEWARD_PROJECT`.
3. The git remote of the cwd, matched against `~/.config/steward/projects.toml` (slug → project root).
4. Walking up from the cwd to a `project.toml`.

**Configuration.** `project.toml` holds the static project config:
- repos: GitHub slug, role, remote, Orca repo id, default branch, setup command;
- CI job names, and Codex and gate bot names;
- RAM alert thresholds;
- watcher commands;
- secret entry names (never values);
- the owner's time zone, e.g. `Asia/Makassar`.

Host-wide items (heavy slots, dev-stack locks) live under `~/.local/state/steward/` because RAM belongs
to a host, not a project. Everything that changes over time is an event (§3).

**Script → subcommand map.** The generic scripts come from the inventory; the FreightClaims-only
scripts move to the project skill and plugins.

| Today | Becomes |
| --- | --- |
| worker-start by hand + `worker-specs/*.txt` + resume line 3 | `steward lane start --kind author\|gate\|accept\|investigate --pr N --issue N --spec - [--expect …]`. It stores the brief as a blob, prepends the project preamble, calls `orca-ide orchestration worker-start`, and records ctx, task, terminal, worktree and model. |
| re-dispatching after a reboot or move | `steward lane redispatch <old ctx>`: the stored brief + resume preamble, on the lane's pushed branch |
| `resolve_lane.py`, `live_lanes.py`, `lane_sample.py`, `worker_status.py`, `worktree-free.sh` | `steward lane list\|show\|resolve\|free\|cpu`: one worker-list parser (the inventory found six that disagree) |
| `retire-worker.sh`, `sweep-retired.sh` | `steward lane retire <ctx>` and `steward lane sweep [--no-release]`, using the union of both scripts' safety tests |
| `orca_inbox_monitor.py` | `steward watch inbox` |
| `drain.py`, `show_msgs.py` | `steward inbox drain [--ack <delivery>]` |
| `lane_stall_monitor.py` (+ the unpushed-commit check from `lane_watch.py`) | `steward watch lanes` |
| `expect.sh`, `expect_watch.py`, `expectations.done` | `steward expect add\|close\|list`, `steward watch expectations` |
| `gh_snapshot.py` (the only poller) | `steward watch github`: the same ETag REST + batched GraphQL, multi-repo, writing to the local cache, with transitions written as events |
| `pr_monitor.py` | `steward watch prs`: the same SNAPSHOT/CHANGED/ALERT lines, including HOST-MEMORY |
| `ghs` | `steward pr is <N> merged\|green\|moved\|gated…` (exit codes 0/1/2) |
| `pregate_check.sh`, `gate_state.py`, `codex_state.py` | `steward pregate <N>`: one shared gate/Codex/CI classifier (the inventory found 3 to 4 copies that diverge) |
| `pr-check-watch` | `steward pr wait <N> --head <sha>`: reads the snapshot instead of polling privately every 15 s |
| `gate_ledger.py`, `ledger/` | `steward gate record\|dispose\|show` |
| `heavy` | `steward heavy -- <cmd>` |
| `locks/dev-stack*` mkdir protocol | `steward lock take\|drop dev-stack` (flock + holder event) |
| `sweep_orphan_processes.sh` | `steward sweep processes` (dry run by default; exact PIDs only) |
| STATE.md head and log | `steward now`, `note`, `pin`, `decide`, `ask-owner`, `case` |
| RECEIPTS.md | `steward release open\|receipt\|status\|rc\|tagged` |
| reports/*.md written by lanes | `steward report write\|append\|attach` (lanes bank sections as they go) |
| SECRETS.md, `secret-tool` calls in scripts, the BWS token on stdin | `steward secret run\|set\|get\|list\|show` (§6.5) |
| `prod_watch/pwlib.py` runner (ALERT/CLEAR/EVENT with state) | `steward watch checks <group>`: a generic check runner. The FreightClaims checks (health, api, signin, inbound, outbound, jobs, forms, takein, plus a new containers check) become project plugins declared in `project.toml`. |
| `prod-legacy.sh`, `zitadel-mail.sh`, `prod_ro.sh`, `launch-oneshot-*` | Stay FreightClaims-only, in the project skill. The finished one-offs (`identity_watch`, `smtp_flush_watch`, `watch-runs`, `report_window_check`, `pr_watch`, `lane_watch`) are archived, not ported. |
| `~/.codex/config.toml` `[mcp_servers]`, `~/.claude.json` `mcpServers` (global, inherited by every lane) | `steward mcp list\|render\|elevate`, `steward launch --role <r> -- <agent …>`, `steward root`, `steward secret header <entry>` (§7) |
| — | `steward init`, `doctor`, `backup`, `search <text>` (FTS5), `view`, `import freightclaims`, `lease`, `handoff`, `resume` |

**Monitor protocol.** It is compatible with both the Claude Monitor and Codex `$monitors`. Each
`steward watch …` is a long-running process that prints **one flushed line per event**, edge-triggered,
and never repeats an unchanged state:
- The line format is `<TAG> <subject> <short text>`, for example `DELIVERY d_123 2 worker_done,question`,
  `ALERT CI-FAILED #1979 …` or `OVERDUE exp_… "#1966 gate verdict"`.
- Every line is also an event.
- Each watcher keeps a heartbeat and a cursor in the local cache, so a re-arm resumes where it stopped.
  This is required because Codex monitors end at 30 minutes and Claude Monitors are re-armed on expiry.
- Stderr stays visible.
- The first line on start is `START <watcher> <cursor>`, which proves the watcher emits.
- Watchers that act on shared external state (`github`, `inbox`) refuse to start without the lease.

## 3. State: per-machine event logs as the truth, SQLite as a local cache

The owner's requirement is to keep the work state portable through a Syncthing sync of `~/Projects`.
Syncthing copies files, not transactions. A live SQLite database (main file + `-wal` + `-shm`) copied
mid-write is corrupt or stale, and edits on two machines produce `.sync-conflict-` copies that cannot be
merged. **So the database is never synced.**

**Adopted model (root's proposal, refined):**

```
<project>/state/
  log/<host-id>/<YYYY-MM-DD>.jsonl     # append-only events; ONLY <host-id> ever writes its directory
  blobs/<sha256[:2]>/<sha256>          # immutable content: briefs, report sections, screenshots, PR bodies
~/.cache/steward/<project-id>.db       # derived cache, machine-local, outside ~/Projects (nothing to ignore)
```

- **Conflict-free by construction.** Each log file has exactly one writing machine. A blob's name is its
  hash, so two machines writing the same blob write identical bytes. Syncthing can therefore never
  produce a conflict copy in `state/`, and `doctor` treats any such copy as a bug and reports it.
- **One event per line:**
  `{"v":1,"id":"<ulid>","ts":"<UTC>","hlc":"<hybrid logical clock>","host":"<host-id>","epoch":<lease epoch>,"actor":"root|lane:<ctx>|monitor:<name>|owner|import","kind":"lane.started","subject":"pr:1979","data":{…,"spec":"blob:<sha>"}}`.
  Large text always goes to a blob, so lines stay small (under 4 KB).
- **Local writers.** Processes on one host (root, lanes, watchers) append under `flock` on the day file.
  Readers ignore a final line without a newline, because a writer may be mid-append, and Syncthing
  delivers files by atomic rename.
- **Ordering.** Events sort by (hybrid logical clock, host, ulid). On `resume`, the new host's clock
  starts above the highest clock it has seen, so clock skew between machines cannot reorder history.
- **The cache.** The cache holds the tables below. It is refreshed incrementally by remembering each
  file's byte offset and ingesting new lines, on start and on every CLI call and watcher tick. It is
  rebuilt from scratch when the schema version changes, when a file shrank, or when `steward cache
  rebuild` runs. A rebuild is fast at this scale, since about 1,000 events a day is roughly 3 MB of
  JSONL; phase 1 measures it. The viewer and every query read the cache.
- **Three kinds of data, treated differently:**
  1. *Authored facts* are logged: lanes, briefs, expectations, gates, findings, reports, receipts,
     decisions, questions, cases, pins, lease, secret access.
  2. *External mirrors* are cache-only and re-fetched, never logged in full: GitHub PR, check, thread and
     issue state, and the Orca worker list. Only their **transitions** are logged (new head, CI red,
     merged), for history. A new machine repopulates the mirror within one watcher cycle.
  3. *Derived data* is cache-only: `now`, receipt status and search indexes.
- **Schema change is free.** The logs are the contract, the cache is disposable, and readers ignore
  unknown event kinds.

**Alternatives considered:**
- *SQLite as the truth, copied at handoff.* Rejected: a crashed machine or a forgotten handoff loses
  everything since the last copy, whereas logs sync continuously.
- *A CRDT SQLite* (cr-sqlite or similar). Rejected: a native dependency and opaque merges.
- *A git-committed state repo.* Rejected: a commit per event is noisy and slow, and it brings merge
  conflicts.
- *Syncthing on the DB with only one machine active.* Rejected: WAL and SHM pairs still tear while a
  file is mid-sync.

**Cache schema.** The key columns are below; each table is a projection of events.

```sql
repos(id PK, slug, role /*primary|submodule|ops|reference*/, path, remote, orca_repo_id, default_branch, watch)
runs(run_id PK, host, coordinator_handle, agent, started_at, ended_at)
lanes(dispatch_id PK, task_id, run_id, host, name, kind /*author|gate|accept|investigate|design|ops*/,
      repo_id, pr, issue, release, spec_blob, base_ref, branch, worktree_path, terminal_handle, agent, model,
      effort, status /*starting|running|asked|done|failed|parked|retired*/, outcome, summary, report_id,
      started_at, done_at, retired_at, retire_receipt JSON, redispatched_as)
expectations(id PK, lane, what, check_cmd, created_at, due_at, msg_id, state /*open|met|overdue|closed*/,
             met_at, closed_reason)
prs(repo_id, number, title, state, draft, head, head_ref, base, merge_state, ci, failed JSON, checks JSON,
    codex_review, unresolved, threads_total, milestone, release, owner_lane, issues JSON, merged_sha,
    merged_at, updated_at, PRIMARY KEY(repo_id, number))                         -- mirror
pr_heads(repo_id, pr, sha, first_seen, ci_final)
threads(id PK, repo_id, pr, author_kind /*gate|codex|human*/, path, line, head, resolved, outdated,
        classification /*REAL|THEORETICAL|withdrawn*/, reply_url)                -- mirror + classification events
gates(id PK, repo_id, pr, head, scope /*full|delta*/, since_head, depth, lane, model,
      verdict /*APPROVE|CHANGES_REQUESTED|NOT_READY*/, comment_url, report_id, round, created_at)
findings(id PK, gate_id, severity, file, line, claim, scenario,
         status /*open|fixed|theoretical|withdrawn|deferred*/, disposition, fix_commit, thread_id)
reports(id PK, kind /*gate|acceptance|investigation|design|incident|support|release|record*/, title, repo_id,
        pr, issue, release, lane, sections JSON /*ordered blob refs*/, verdict, created_at, updated_at)
attachments(id PK, report_id, name, mime, blob, bytes, caption)
releases(version PK, milestone, state /*open|rc|tagged|deployed*/, prev_tag, rc_sha, tagged_sha, tagged_at,
         deployed_at, scope_note)
receipts(release, repo_id, pr, merge_sha, what, gate_id, accepted_on, acceptance_report_id,
         verdict /*PENDING|PASS|FAIL|NOT_NEEDED*/, note, PRIMARY KEY(release, repo_id, pr))
issues(repo_id, number, title, state, milestone, labels JSON, updated_at, PRIMARY KEY(repo_id, number))  -- mirror
milestones(repo_id, number, title, state, due_on)                                                       -- mirror
decisions(id PK, at, source /*owner|root*/, scope /*generic|project*/, topic, quote, rule,
          status /*active|superseded|lifted|spent*/, supersedes, memory_slug, skill)
owner_questions(id PK, asked_at, question, recommended, context, status /*open|answered|dropped*/, answer, answered_at)
cases(id PK, customer, contact, opened_at, summary, status, next_step, issues JSON, prs JSON)
pins(id PK, text, until)
lease(epoch PK, host, taken_at, released_at, reason)
secret_access(at, host, actor, lane, entry, op /*read|write|list|reveal*/, ok)
events(id PK, ts, hlc, host, epoch, actor, kind, subject, text, data JSON)    -- every log line, verbatim
monitors(name PK, host, pid, started_at, last_beat, last_event, cursor JSON)   -- machine-local only
search USING fts5(kind, ref, text)
```

**"Current state" (today's STATE.md head) is generated, never hand-edited.** `steward now` renders:
- the lease holder, the coordinator, the run and its armed monitors;
- live and parked lanes, with kind, PR, age and last phase;
- open PRs grouped by release, each with its next action (gate needed, CI red, threads open, merge
  candidate);
- release progress (receipts PASS vs pending);
- overdue expectations, open owner questions, active cases and active project decisions;
- root's pins.

After a compaction or a resume, root reads `steward now`, not a summary.

**When state is recorded:**

| Automatic (tooling) | Manual (root, one command each) |
| --- | --- |
| `lane start` → lane event, brief blob, a default expectation "worker_done by due" | `note`: a judgement or owner statement worth keeping |
| inbox watcher → worker_done, question and escalation events; lane status | `decide`: an owner ruling (verbatim quote, scope, what it supersedes) |
| `lane retire` → retired, with the receipt | `ask-owner` / `answered`: open owner questions |
| github watcher → new head, CI change, merged or closed, issue and milestone transitions; a merge auto-creates a PENDING receipt in the PR's release | `case`: customer and support case updates |
| `gate record` (by the gate lane) and detection of a gate comment at the head | `pin` / `unpin`: current priorities |
| expectations met or overdue; every watcher ALERT; `pregate` results; `heavy` and lock take/drop | `release tagged`, if the watcher has not yet seen the tag |
| `lease`, `handoff` and `resume` steps; every `secret` access (by name) | |

"Regularly" holds by construction. The watchers run continuously, and the coordinator loop runs the cheap
`steward doctor` on every wake. Doctor flags a dead watcher, a settled lane not yet retired, an overdue
expectation, a merged PR without a receipt, a log or memory conflict copy, and a missing lease.

## 4. Viewer

`steward view [--port N] [--all]` is built on Python's `http.server`:
- It is bound to **127.0.0.1 only** and opens the local cache with `file:…?mode=ro`, so it is read-only
  by construction.
- Pages are rendered on the server with one inline stylesheet: no build step and no framework.
- A vendored `marked.min.js` renders report Markdown, falling back to `<pre>`.
- Pages refresh themselves when the cache changes, polling `/api/version`.

**Pages:**
- **Now:** the `steward now` content, with links.
- **Lanes:** live, parked, settled and retired, with the brief, report and events for each lane.
- **PRs:** per release; head, CI, threads, and gates with verdicts and findings.
- **Releases:** the receipt table per version, RC SHA and tag.
- **Decisions:** owner rules with quotes, active and superseded.
- **Questions:** open owner questions with recommended defaults.
- **Cases.**
- **Log:** filter by host, actor, kind, subject and date. Times are shown in the owner's time zone and
  stored in UTC.
- **Reports:** with full-text search.
- **Secrets access:** names, actor, lane and time only, never values.
- **Monitors and Lease.**

The viewer is started by hand (`steward view` prints the URL) or as an optional per-project systemd
user unit. Each machine runs its own viewer on its own cache, so the viewer works on any synced machine,
including one that does not hold the lease. `--all` serves a project index from
`~/.config/steward/projects.toml`. A later, opt-in write mode could let the owner answer questions from
the page (open question 7); its answers would be events written by the viewer's host.

## 5. Project layout under ~/Projects (designed; ON HOLD)

```
~/Projects/                                  # Syncthing folder (its own .stignore, §6.3)
  .stignore
  .vault/agents.kdbx                         # agent-readable secrets, encrypted (§6.5)
  <owner>/steward/                           # the tool + skills repo   (git; NOT synced)
  CargoClaimSolutions/                       # org
    freightclaims/                           # one steward project
      project.toml                           # static project config     (synced; edited only by the lease holder)
      state/log/<host-id>/*.jsonl            # event logs                (synced)
      state/blobs/                           # content-addressed blobs   (synced)
      memory/                                # Claude project memory     (synced; symlinked, §6.4)
      src/
        freightclaims-platform/              # primary checkout; auth is its submodule deps/freightclaims-auth  (git; NOT synced)
        freightclaims-auth/                  # standalone clone of the submodule repo, Orca-registered          (git; NOT synced)
        .github/                             # org .github repo (issue forms)                                    (git; NOT synced)
      ops/                                   # git repo: project skill (.agents/skills/freightclaims-ops), watch plugins, prod/legacy/identity scripts (git; NOT synced)
      references/
        legacy/fc-*-ms, fc-claimsUI, …       # the ~30 legacy repos, read-only     (synced)
        knowledgebase/                       # the mkdocs knowledge base            (synced)
      archive/                               # frozen ~/freightclaims text (read-only)  (synced)
      local/                                 # machine-local, never synced: dumps (legacy-prod-dump, mode 700), scratch
```

- **Worktrees.** Orca's `workspaceDir` is global (`~/orca/workspaces`, nested by repo name) and has no
  per-repo setting today. Worktrees therefore stay in Orca's managed directory, which is outside
  `~/Projects` and machine-local, and the cache records their paths. Nesting them under a project needs a
  per-project Orca setting (open question 9); if that ever lands, the project's `workspaces/` is
  Syncthing-ignored.
- **Multi-repo projects.** Each repo has a `repos` entry in `project.toml`. The GitHub watcher polls every
  `watch=true` repo in one GraphQL batch, and PR keys are `(repo, number)`. Receipts may span repos: an
  auth fix ships in a platform release through the submodule bump. Each repo's `setup` command (for
  example `git submodule update --init && pnpm install`) runs on lane start and on resume.
- **Customer data stays machine-local.** The legacy production dump's MANIFEST says the data must never
  leave the machine, so it goes under `local/`, which is never synced (open question 13).
- **Migration plan for FreightClaims, for when the owner says go:**
  1. Run `steward handoff` to reach a clean point: no live lanes, inbox empty, monitors stopped.
  2. Move the folders:
     - `~/Projects/CargoClaimSolutions/freightclaims-platform` → `…/freightclaims/src/`;
     - the auth clone → `src/`;
     - the legacy repos → `references/legacy/`;
     - `knowledgebase` → `references/`;
     - `~/legacy-prod-dump` → `local/dumps/`, keeping mode 700.
  3. Re-point the Orca repo registrations (`path`) and the Codex project trust entries. Then **move the
     Claude memory directory** into `freightclaims/memory/` and symlink it from the new path-derived
     slug in `~/.claude/projects/` (§6.4). Verify recall.
  4. Change Syncthing: create the `~/Projects` folder with its `.stignore`, and keep `/Projects` excluded
     from the existing home folder so the two never overlap.
  5. Turn `~/freightclaims` into `archive/`: import its text, keep binaries as files, delete nothing.
     Leave a one-line README pointer.
  6. Run `steward resume`, `steward doctor` and one read-only lane end to end before work resumes.

## 6. Portability and multi-machine

The owner's requirement, verbatim: *"my idea behind that is to keep the workstate portable. I can set up a
sync of the ~/Projects folder via syncthing, install the tooling (git hosted) And then basically continue
the work on any machine"*. Addenda: *"honestly, we can make secrets shared... Is there a keepassxc cli?"*
and *"so we can add write and read secret tooling"*.

### 6.1 What moves how

| Moves by | What |
| --- | --- |
| **Syncthing** (`~/Projects`) | Event logs, blobs, `project.toml`, project memory, references, archive, the encrypted agent vault |
| **git** (GitHub) | All code: the tool repo, `src/*` checkouts, `ops/`. Lanes push branches; worktrees are recreated from branches; nothing unpushed survives a move. |
| **Re-fetched** | GitHub mirrors (PRs, CI, threads, issues), the Orca worker list |
| **Rebuilt** | The SQLite cache (`~/.cache/steward/`), `node_modules`, build outputs, dev stacks |
| **Machine-local, never moved** | Unlocked secret sessions and key files, Orca live state (`~/.config/orca`: runs, mailboxes, terminals), worktrees (`~/orca/workspaces`), Docker and dev stacks, Claude and Codex session transcripts, `gh auth`, heavy slots and locks, `local/` (customer dumps), monitor PIDs |

**Same path and username on every machine.** Claude Code's project memory directory and Codex's trust
entries are derived from the absolute cwd, so every machine uses user `patrick` and the same
`~/Projects/...` paths. `doctor` checks this.

### 6.2 The lease: one coordinating machine at a time

- **What the lease guards.** One machine holds the project lease, and only the holder may:
  - dispatch;
  - merge;
  - release or tag;
  - run `steward watch github` (still one GitHub poller across all machines) and `watch inbox`;
  - change the lease;
  - write `project.toml` or the vault.

  Elsewhere, those commands refuse with `LEASE: held by <host> since <time> (epoch N)`. Read-only commands,
  the viewer and `secret run` (reads) work everywhere.
- **The arbiter is a git ref with compare-and-swap,** because Syncthing events alone cannot prevent split
  brain. While sync is delayed, two online machines could each believe the lease is free. The lease is
  `refs/steward/lease` in the project's ops repo, a commit whose message records host, epoch and reason.
  - Taking it is `git push --force-with-lease=refs/steward/lease:<expected sha> …`, which is atomic on
    GitHub, so exactly one of two racing machines wins.
  - Every take and release is also written to the log as an event.
  - The holder re-reads the ref (`git ls-remote`, which is cheap and does not use the API rate limit)
    before each dispatch, merge or release.
- **Stealing the lease from a dead machine** is `steward lease take --steal --reason "<why>"`. The skill
  requires the owner's explicit OK. It bumps the epoch, and events from the old epoch that arrive later
  are shown as *fenced* in the viewer, never applied as current state.
- Taking the lease needs GitHub to be reachable, which dispatch and merge need anyway.

### 6.3 Syncthing rules

`~/Projects` is its own Syncthing folder. Today `/Projects` is excluded from the home folder, and it stays
excluded there. `install` writes `~/Projects/.stignore` from a template, observing the ordering rule
already learned on this host: Syncthing stops skipping ignored directories once it meets a nested `!`
include, so **every whole-tree exclusion comes first and the nested `!` includes come last**.

```
// 1. whole-tree exclusions (all before any "!" line)
(?d)**/node_modules
(?d)**/dist
(?d)**/.turbo
(?d)**/.angular
(?d)**/.nx
(?d)**/coverage
(?d)**/.pnpm-store
(?d)**/target
(?d)**/.venv
(?d)**/__pycache__
*/*/src
*/*/ops
*/*/local
*/*/workspaces
*/steward
**/*.db-wal
**/*.db-shm
// 2. nested includes LAST
```

The `src`, `ops` and tool checkouts are not synced, because code moves by git; syncing a live `.git`
directory risks a torn index. `doctor` checks that the ignore file matches the template, warns on any
`.sync-conflict-` file in `state/`, `memory/`, `project.toml` or `.vault/`, and checks Syncthing's
memory limit (the 2 GB cap already set on this host).

### 6.4 Memory and agent state

- **Claude project memory moves into the project tree** (`<project>/memory/`), so it syncs.
  `~/.claude/projects/<path-slug>/memory` becomes a symlink that `install` and `resume` create. Phase 1
  must verify that Claude Code follows the symlink for both read and write (risk; fallback: a bind mount).
  Only the lease holder's root writes memory. Lanes on other machines never run, because handoff requires
  them to be finished.
- Session transcripts and Codex's own memories stay machine-local. Anything worth keeping becomes a note,
  a decision or a memory fact.

### 6.5 Secrets: KeePassXC, shared and encrypted

**The KeePassXC CLI exists.** `keepassxc-cli` ships with KeePassXC and supports `show`, `ls`, `add`, `edit`,
`rm`, `merge`, `export`, key files (`-k`) and YubiKey challenge-response (`-y`). Neither KeePassXC nor
its CLI is installed on this host today. The current Secret Service provider is `gnome-keyring-daemon`.

- **Vaults.** There are two, so that personal secrets stay out of agents' reach by construction, not just
  by policy:
  - `~/Projects/.vault/agents.kdbx` holds only what agents may use, in a group per project
    (`agents/freightclaims/...`). It is synced: KDBX is encrypted at rest.
  - The owner's personal vault is never exposed through Secret Service on an agent machine and never
    opened by steward.
- **Unlock per machine** with the master password plus a **key file or YubiKey**. The key file lives at
  `~/.local/share/steward/keys/agents.keyx` (mode 600), **never inside a synced folder**, and is
  transferred once per machine out of band. A synced vault without the key file is useless to a thief.
- **Desktop path: Secret Service.** KeePassXC runs as the freedesktop Secret Service provider, exposing
  only the `agents` group. gnome-keyring's secrets component must stop owning `org.freedesktop.secrets`,
  because only one provider can own it. Entries carry the same attributes as today, for example
  `service=freightclaims-e2e environment=staging purpose=legacy-canonical-comparison`. Existing
  `secret-tool lookup …` calls then keep working unchanged; phase 1 verifies this on that exact entry,
  including the known ambiguity where two items match.
- **Headless fallback: `keepassxc-cli`.**
  - Reading is `keepassxc-cli show -s -a password -k <keyfile> <vault> <entry>`, with the vault password
    on **stdin**, never in argv.
  - On a headless machine, `steward secret unlock` prompts once on the TTY and holds the password in a
    small per-session agent process: a mode-600 unix socket, memory only, cleared on lock or logout,
    like ssh-agent.
- **One writer and merging.** Only the lease holder writes the vault. If Syncthing still produces
  `agents.sync-conflict-*.kdbx`, `handoff`, `resume` and `doctor` stop and run
  `keepassxc-cli merge -s <vault> <conflict copy>` (with confirmation), then archive the copy.
- **Existing secret sources** are mapped by name in `project.toml`:
  - the e2e keyring items and the Resend admin key move into the agent vault;
  - BWS stays the runtime store for the migration and deploys, with its access token as a vault entry;
  - repo `.env` files are machine-local and regenerated from vault entries by `steward secret run`
    rather than stored;
  - `gh` auth stays per machine;
  - the ZITADEL PAT stays in its server volume.

  SECRETS.md's location table becomes `steward secret list`, which shows names and modified times only.

**The `secret` command group.** All commands use one interface, `SecretBackend`: Secret Service through
`secret-tool` first, then `keepassxc-cli`. Values pass only through pipes into steward's own process.

| Command | Behaviour |
| --- | --- |
| `steward secret run --env NAME=<entry>[:field] … [--file NAME=<entry>] -- <cmd>` | **The default way agents use secrets.** Resolves the entries and execs `<cmd>` with them added to **that child's environment only**. `--file` writes a mode-600 temp file, passes its path in `NAME`, and deletes it when the child exits. The value never appears in argv, steward's stdout or the transcript. |
| `steward secret set <entry> [--field password]` | The value comes **only from stdin** (a no-echo prompt on a TTY, or a pipe). The vault's entry history keeps the previous value. Lease holder only. |
| `steward secret get <entry> --to-file <path>` | Creates `<path>` with O_EXCL and mode 600 and writes the value. The calling command must remove it, and steward logs the path so `doctor` can flag a file left behind. Prefer `secret run --file`. |
| `steward secret list <group>` | Entry names and modified times. Never values. |
| `steward secret show <entry> --reveal` | Prints a value only with the explicit flag **and** an interactive TTY on stdin and stdout. It also refuses when agent markers are present in the environment (`CLAUDECODE`, Codex thread variables, `ORCA_*` pane variables). This exists for the owner at a terminal. |

**Guardrails:**
- **Values are never in argv.** No subcommand accepts a value argument, and `keepassxc-cli` gets its
  password on stdin.
- **Agents see only the agent vault.** An allowlist of entry prefixes per project in `project.toml`
  (`secrets.agent_prefix = "agents/freightclaims/"`) is checked on every call, and the personal vault is
  not reachable at all.
- **Every access is logged by name only:** a `secret.read|write|list|reveal` event with host, actor, lane
  (from the Orca dispatch environment) and time. The viewer has a Secrets-access page.
- `doctor` scans the logs and blobs for strings matching secret patterns and for leftover `--to-file`
  paths. Every event and report write path scrubs secret-shaped strings and refuses when it finds one.

### 6.6 `steward handoff` and `steward resume`

`steward handoff [--to <device>] [--park]` runs on the machine giving up the lease. It refuses at the
first failed check and prints the reason:
1. **Lanes.** Every lane must be finished: worker_done processed and retired. Alternatively, with `--park`,
   live lanes are told (through Orca) to push their WIP to their branch, write their report and finish.
   They are then recorded `parked`, with branch, head, brief and report, for re-dispatch.
2. **Code.** Every checkout listed in `project.toml`, plus the tool repo, is clean or pushed. A dirty main
   checkout or an unpushed branch refuses.
3. **Inbox.** The run inbox is drained and ACKed, and the run is recorded as ended.
4. **Monitors.** Every `steward watch` on this host is stopped and its final cursor logged.
5. **Local resources.** Lanes' dev stacks, containers and browser pages are stopped (the cleanup rules).
6. **Vault.** The vault is saved, with no conflict copies.
7. **Flush.** The log is fsynced, then a `handoff` event is written.
8. **Lease.** The lease is released (CAS on the ref).
9. **Sync.** Steward waits until Syncthing reports `~/Projects` 100% complete toward the target device
   (Syncthing REST `/rest/db/completion`), then prints the summary.

`steward resume [--steal --reason …]` runs on the machine taking over:
1. **Tool.** `git pull` the tool repo and re-run `install` if it changed.
2. **Sync.** Syncthing reports the folder up to date from the previous holder (or warns when it is offline).
   There must be no conflict copies; vault copies go through `keepassxc-cli merge`.
3. **Lease.** Take it by CAS. A held lease refuses unless `--steal` is used with the owner's OK.
4. **Code.** Clone or fetch every repo at its recorded path, initialise submodules, and run each repo's
   `setup`.
5. **Memory and secrets.** Create the memory symlink, check that the vault is unlocked and the agent
   prefix is readable, and fail fast if the key file is missing.
6. **Cache.** Rebuild it from the logs and advance the hybrid logical clock past the highest value seen.
7. **Orca.** Create and bind a new Orca run. The old run lived on the other machine; it is recorded as
   ended, never rebound.
8. **Report.** Print `steward now` and the re-dispatch list. Root then runs
   `steward lane redispatch <old ctx>` for each parked lane (the stored brief, the resume preamble and the
   pushed branch, in a fresh worktree) and arms the monitors as the `steward-coordinator` skill says.

## 7. MCP servers: per project, per role, generated per launch

The owner, verbatim: *"I have something I really need ot discuss how to handle it wihc AI agents, and that is MCP
connections. Dependent on the context and project I might have different MCP server I am connected to.
How to handle it flexible?"*

**Today (read-only inventory, names only):**
- **Claude Code, user scope** (`~/.claude.json`): `cloudflare` (http, OAuth; no headers stored).
- **Claude Code, local and project scope:** no project carries `mcpServers` or `enabled/disabledMcpjsonServers`
  (0 of 1,235 project entries), and there is no `.mcp.json` under `~/Projects` or the Orca workspaces.
  `~/.claude/settings.json` has no MCP keys.
- **claude.ai account connectors ever connected:** `claude.ai Google Drive` and `claude.ai Claude Docs`.
- **Codex** (`~/.codex/config.toml`):
  - `[mcp_servers]` contains `twilio-docs`, `bluehost`, `aws-mcp` and `resend` (url), and `dokploy`
    (stdio `npx @dokploy/mcp`, whose `env` holds `DOKPLOY_API_KEY` and `DOKPLOY_URL` in plain text);
  - the `github@openai-curated` and `cloudflare@cloudflare` plugins may add more;
  - there are no profiles.
- **Consequence:** every lane inherits the user-global set. Today a Codex *gate* lane can reach production
  Dokploy and AWS (which has been retired), and a Claude gate lane gets Cloudflare account access plus the
  claude.ai connectors. Nothing records which lane had what.

**Design:**
1. **One catalog** in the tool repo (`catalog/mcp.toml`), which projects may extend in `project.toml`.
   Each server entry has:
   - `name`;
   - `transport` (`stdio` with command and args, or `http` with url);
   - `auth`: `none`, `oauth` (the agent's own login flow), `env` (an env var filled from a secret
     entry) or `header` (a header filled from a secret entry), naming the vault entry **by name only**;
   - `access`: `docs`, `read`, `write` or `prod-write`;
   - `environments` (e.g. `prod`, `staging`);
   - `agents`: `claude`, `codex` or both.
2. **Each project selects its servers.** `[mcp] servers = ["cloudflare", "dokploy-staging", "resend", …]`.
3. **Each role gets a subset**, set in `project.toml` and checked by the tool:

   | Role | Default set | Hard limit enforced by `steward` |
   | --- | --- | --- |
   | coordinator | the project set | none beyond the project set |
   | author | what the change codes against (e.g. docs servers, staging read) | no `prod-write` |
   | gate (reviewer) | docs only | nothing with `write` or `prod-write` |
   | investigator | read-only servers for the target environment | `access ∈ {docs, read}` only |
   | acceptance | staging read, plus the mail sandbox when needed | no `prod-*` |
   | ops | named per task | `prod-write` only through an elevation (item 6) |

4. **Agent configs are generated per launch** from catalog × project × role by
   `steward mcp render --agent claude|codex --role <r> --worktree <path>`. Lanes never inherit user-global
   servers:
   - **Claude Code**: it writes `<worktree>/.steward/mcp.json` (listed in `.git/info/exclude`) and launches
     with `--mcp-config <worktree>/.steward/mcp.json --strict-mcp-config`. It adds `--settings` carrying
     `disableClaudeAiConnectors: true` (connectors are off unless the role lists one) and an
     `allowedMcpServers` list equal to the role set, so nothing else can load.
   - **Codex**: it writes a profile file `$CODEX_HOME/steward-<project>-<role>.config.toml` holding that
     role's `[mcp_servers.*]` and launches with `--profile steward-<project>-<role>`. It adds
     `-c mcp_servers.<name>.enabled=false` for every user-global server outside the set. Codex has no
     "strict" flag that I could find, so the generator disables global servers by name, and `doctor` warns
     when a new global server appears.
   - **The root session** starts through `steward root` (Claude) or `steward root --agent codex`, which
     uses the same generator with the coordinator role.
   - **Where it plugs into Orca.** `orca-ide orchestration worker-start` takes no per-launch agent arguments
     or environment (verified in `--help`), so `steward lane start` creates the worktree first. Primary path:
     it opens a terminal running `steward launch --role <r> -- claude …` and then dispatches with
     `worker-start --task <id> --terminal <handle>`. Fallback, if Orca will not dispatch into a
     pre-launched agent: it writes `.claude/settings.local.json` (`disableClaudeAiConnectors`,
     `allowedMcpServers`, `enabledMcpjsonServers`) plus a generated `.mcp.json` into the worktree, and
     writes `.codex/config.toml` (a trusted project layer), before `worker-start --worktree path:<p>`. A
     phase 1 spike decides between the two.
5. **Tokens are never in config files.**
   - A stdio server is wrapped: `command = "steward"`,
     `args = ["secret","run","--env","DOKPLOY_API_KEY=agents/freightclaims/dokploy-staging","--","npx","@dokploy/mcp"]`.
     The secret reaches only the server process, not the agent and not the transcript.
   - An HTTP server uses a header helper, Claude `headersHelper` or Codex `http_headers_helper`, that runs
     `steward secret header <entry>`. It prints the header JSON at connection time.
   - OAuth servers keep their per-machine login, which is machine-local (§6.1).
   - `.mcp.json` `${VAR}` expansion is used only for non-secret values such as URLs and environment names.
   - The plain-text Dokploy key in `~/.codex/config.toml` moves to the agent vault when this ships.
6. **Logging and elevation.**
   - The `lane.started` event records `role`, `mcp: [names]`, `connectors: off|[names]` and the generated
     config's hash. The viewer shows it per lane.
   - The MCP set is fixed for the life of a lane. Temporary elevation, such as production read during an
     incident, is an explicit project switch:
     `steward mcp elevate --role investigator --add prod-db-read --reason "<incident>" --until <time>`.
   - The `steward-dispatch` skill requires the owner's OK for any `prod-*` elevation, following the
     production authority rules.
   - Elevation logs an event and applies only to lanes dispatched while it is active, and those lanes are
     labelled *elevated*. It expires automatically, and `doctor` flags any lane still running after expiry.

**Verified vs assumed:**

| Claim | Status |
| --- | --- |
| Claude scopes local/project/user (local and user in `~/.claude.json`, project in `.mcp.json`); precedence local > project > user > plugin > claude.ai connectors; `${VAR}` / `${VAR:-default}` in command, args, env, url, headers | Verified in docs (code.claude.com/docs/en/mcp) |
| `--mcp-config`, `--strict-mcp-config`, `--settings <file-or-json>`, `--setting-sources`, `--plugin-dir-no-mcp` exist in 2.1.296 | Verified in the installed `claude --help` and binary |
| `disableClaudeAiConnectors` setting and `ENABLE_CLAUDEAI_MCP_SERVERS=false` turn off claude.ai connectors | Verified in docs and in the installed binary's strings |
| `enabledMcpjsonServers`, `disabledMcpjsonServers`, `enableAllProjectMcpServers`, `allowedMcpServers`, `deniedMcpServers` are accepted in any settings file; `--settings` overrides project and user values for one session | Verified in docs (settings reference); names present in the binary |
| `headersHelper` for HTTP servers (shell command printing a JSON header object, 10 s limit, not cached) | Verified in docs; present in the binary |
| `--strict-mcp-config` also excludes claude.ai connectors and plugin MCP servers | **Assumed.** Not stated in the docs, though the binary has a message "MCP servers are restricted to explicitly passed config". The design also sets `disableClaudeAiConnectors` so it does not depend on this. Spike. |
| Codex `[mcp_servers.<n>]` keys: command, args, env, env_vars, url, bearer_token_env_var, http_headers, env_http_headers, http_headers_helper, enabled, enabled_tools, disabled_tools, startup_timeout_sec | Verified in docs (learn.chatgpt.com config reference); key names present in the 0.162.1 binary |
| Codex `--profile <name>` layers `$CODEX_HOME/<name>.config.toml` over the user config; legacy `[profiles.*]` tables are no longer read | Verified in the installed `codex --help` and the docs |
| A Codex profile file may define `mcp_servers` | **Assumed** (it is a full config layer). Spike. |
| Codex `-c mcp_servers.<n>.enabled=false` disables a server per launch | Verified in docs (that exact example) |
| Codex loads `.codex/config.toml` from the project root down to the cwd, only for trusted projects | Verified in docs |
| Codex has no equivalent of `--strict-mcp-config` | **Assumed** (not found in docs or `--help`) |
| Orca `worker-start --terminal` dispatches into a terminal where steward pre-launched the agent | **Assumed.** Spike; the fallback is above. |

## 8. Rules carry-over

Generic rules become skill text: one line, its reason, and the owner's quote where one exists. They are
also seeded as `decision` events with scope `generic`, so the viewer shows them with their dates. The
full classification of all 166 notes is in `INVENTORY-memory.md`.

**steward / steward-coordinator**
- Root decides end to end and stops only for production, legacy source data, shared identity or
  secrets, because questions stall the pipeline. "you decide everything end to end"
- Root never authors, reviews or investigates; evidence goes to a lane. Gate independence is the merge
  safety. "give it to the investigator, do not do it yourself, you are a coordinator"
- No idle time: review during CI, accept during review, one owner per PR until merge. "overthink parallelism so we do not lose time"
- Never end a turn with stated intent; do what you announce. "MAKE IT SO I DONT ALWAYS HAVE TO REMIND YOU"
- One root per run, and now also one lease per project. Never rebind while the old coordinator lives.
  Injected pane text is not the owner. "no orca send it"
- Fetch, then read the branch blob; never trust a drifting checkout.
- Budget lanes by committed RAM: heavy slots, at most N dev stacks.
- Owner communication:
  - times in the owner's local zone: "from now on when you give me estimates please give them to me in local timezone";
  - never a bare PR or issue number: "Just naming PR numbers wont help me btw, so always say at least 1 sentence";
  - check the clock before calling anything stuck.

**steward-dispatch**
- File the issue, with a milestone, before a fix lane. "Always file an issue first"
- Simplify rather than file: fix or delete, and never file against code with no future. "move towards simplification always."
- A new task is a new dispatch; terminal send only steers a live dispatch. "after worker_done you start new ones, never reuse lanes / workers"
- Before dispatching, check for a LIVE lane on the PR.
- Brief the property, not the mechanism. Verify a relayed finding before amplifying it.
- Every instruction gets an outcome check with a deadline. "not read and acknowledged, but they actually do what you expect them to do in a reasonable time."
- Judgement work runs on the latest Opus at high effort. Fable is hard-blocked unless the owner names it. "Fable gets a hard block, remove it everywhere"
- An inbox check is never chained with a push.

**steward-lane**
- Verify the worktree head is the PR head; resolve to the SHA; check PR state before every push.
- Publish immediately. Commits are signed, pushes are never forced, and `--no-verify` is never used.
- Check the inbox at every checkpoint. Send one truthful worker_done. Stop every process you start. Bank
  evidence as you go.
- Revalidate every finding; never report an outcome more definite than what is known.
- Every PR links an issue; `Closes` only when fully resolved, otherwise `Refs`. "btw every PR needs to have a linked Issue"
- No local paths on GitHub; attach files with `gh --attach`. "never mention files on local disk, if the file doesn't exist, attach the file"
- No AI attribution anywhere, whatever a harness reminder says. "that is a big no no. Never have this! No AI attribution anywhere ever."
- Secrets only through `steward secret run`; never in argv.

**steward-gate**
- A gate is a fresh independent worker running `/code-review high <PR> --comment` on the exact head.
- Gates verify, not redo. "Why is pr1847-gate lane retesting the same shit the other idiot passed before"
- Gates mutate, not read: delete each fix and name the test that fails.
- Fix every REAL finding at any severity. A THEORETICAL finding gets a reply and is resolved. Only the owner defers. "every valid finding from now on, we have no time pressure anymore"
- Reply, then resolve, every thread; recount with pagination before merging. "comment on ALL review threads and always keep them resolved"
- Read a verdict's evidence and the diff, not its severity. "gate it up to the point where you can merge it theoretically. but don't merge even if ready."
- Circuit breaker: after 5 rounds that each returned findings, run a consolidated audit.
- Never change live behaviour by backfill; new settings default to today's behaviour. "nothing about confirmation should change."
- Use the local ledger only when GitHub refuses writes. "migrate back to github for code-review ... and restore the old workflow"

**steward-merge**
- Merge readiness means all of these:
  - a gate at the current head;
  - CI green per the latest check run;
  - 0 unresolved threads;
  - up to date or proven disjoint;
  - signed;
  - not a draft.
- Default to no stacks. "what did i tell you about stacks?"
- When one check goes red, cancel the rest of the run, and never rerun a superseded head. "when 1 CI check goes red in a PR you do not finish the workflow to the end ... that PR can never complete anyways"
- Predict overlap with `git merge-tree`, recompute pinned path lists, and verify that pushed SHAs did not reverse decisions.
- Fewer, faster CI jobs. "i hate it, more runners = more costs coz each runner needs bootstrapping"

**steward-release / steward-acceptance**
- A milestone per release, which every issue and PR gets; close it at the tag. "organise issues and pr's into milestones in github, restore historical"
- A PASS receipt for every PR since the last tag, plus a final RC pass on the exact SHA. "I need acceptance receipts for all the pr since 1.0.1"
- Accept every merge on staging. The owner tags SemVer on the accepted SHA; never move a tag; pre-releases never deploy.
- Finish features in the same release. "But let's get everythind done nice"
- Fix a dark deploy in code, self-healing. "it needs to be done in code and self healing. Understand?"
- Production data is never disposable. "you can no longer treat the database as disposable"
- Visible changes get labelled before/after screenshots, attached and never committed.

**steward-monitors**
- Every watch is a Monitor, stopped once its purpose is proven. "the background shell make a monitor please not a background shell"
- Prove that a monitor emits. Watch the PR, not the lane. One GitHub poller. Detect stalls. "make sure you have some acceptance stall detection"

**steward-cleanup**
- Retire, never just release, in the same turn as the worker_done. "you had the directive to clean after you but you seem to ignore it"
- Kill exact PIDs only, remove volumes only by allowlist, never prune, and preserve source before
  removing a worktree.

**steward-state / steward-memory / steward-portability**
- Never rebuild state from a compaction summary. Read the span before replacing it.
- Memory: one fact per note, short hooks, the index under its size limit, hubs complete.
- One coordinating machine at a time (the lease). Code moves by git; state moves by the logs.

The tool-specific notes (git, GitHub API and Actions, Orca, zsh, TypeScript, Vitest, Postgres, parse5,
sanitize-html, ClamAV, S3/R2, Dokploy, ZITADEL) become `steward-engineering/references/<tool>.md`.
**The FreightClaims facts** (45 notes) stay in the project memory and the `freightclaims-ops` skill. Those
include rulings such as "we never switch back to aws, that is not an option" and "only one mechanism.
ever.". The 19 mixed notes split as listed in `INVENTORY-memory.md` §D.

Memory defects found (to fix during the switch, not now):
- `state-audit-after-compaction` is unreachable from the index and every hub.
- MEMORY.md is 23.5 KB, over its own limit of about 21 KB.
- The `root-monitor-set` hook still says "arm THREE".
- Several hubs miss notes.

## 9. Migration and rollout

| Phase | What | Exit condition |
| --- | --- | --- |
| 0 | This design; the owner answers §10. | Owner OK. |
| 1. Build | The tool repo: CLI, event log, cache, viewer, lease, handoff and resume, the `secret` group, skills (generic text from §8), and tests against fixtures (a fake `gh`, a fake `orca-ide`, a fake Syncthing API). Lanes build it in their own worktrees; it is light on RAM. Spikes:<br>• Claude memory through a symlink<br>• KeePassXC Secret Service with the existing `secret-tool` attributes<br>• cache rebuild time on 100k events<br>• `--strict-mcp-config` vs claude.ai connectors<br>• a Codex profile file with `mcp_servers`<br>• Orca dispatch into a pre-launched agent terminal (§7) Logs live at an interim path, `~/.local/share/steward/freightclaims/state/`, because the folder change is on hold. | Tests green; `doctor` passes on an empty project; the three spikes have answers. |
| 2. Import | `steward import freightclaims` reads `~/freightclaims` **read-only**. It is idempotent, keyed by source path + hash, and writes `import` events + blobs:<br>• STATE logs → events<br>• RECEIPTS.md → receipts<br>• reports → reports + blobs<br>• ledger/ → gates and findings<br>• expectations → expectations<br>• worker-specs → lane briefs (matched to dispatch ids through Orca)<br>• the email tracker and support files → cases<br>• owner rulings from memory → decisions | The viewer shows the v1.1.0–v1.1.6 receipts identical to the Markdown; 20 events spot-checked. |
| 3. Shadow | Watchers run beside today's monitors.<br>• **No second GitHub poller:** in shadow, `watch github` ingests the existing `gh-snapshot.json` instead of calling GitHub.<br>• The inbox stays with today's monitor (one waiter per run). Steward reads with `--peek` and never ACKs.<br>• STATE.md stays authoritative; `steward now` is compared with the STATE head daily. | One release cycle with no drift that matters to root. |
| 4. Switch | Between releases:<br>• root restarts with the steward skills and takes the lease;<br>• `watch github` takes over polling and `gh_snapshot.py` stops;<br>• `watch inbox` replaces the inbox monitor;<br>• STATE.md gets a frozen pointer line;<br>• bin/ stays untouched for one release as a fallback. | One release shipped with receipts only in steward. |
| 4b. Second machine | Install on a second machine. The KeePassXC vault and key file go there, and the Syncthing `~/Projects` folder is set up with its `.stignore` (a scratch project only until phase 6). Rehearse `handoff` → `resume` → dispatch → `handoff` back. | Round trip with no lost lane, receipt or secret. |
| 5. Codex parity | A Codex root on a small project:<br>• skills from `~/.agents/skills`;<br>• watchers under `$monitors`, re-armed at most every 30 minutes. Workers clear the `ORCA_*` identity variables they inherit, as the 2026-10-14 test found.<br>• `$code-review` gates | Dispatch → gate → merge → receipt on Codex. |
| 6. Folder change | Owner go only; the §5 plan; then the FreightClaims project joins the `~/Projects` sync. | `doctor` is clean in the new tree; memory recall verified on both machines. |
| 7. Second project | Adopt one other project (e.g. ensombl-auth). | No FreightClaims strings needed. |

**Must keep working during the v1.1.5 and v1.1.6 releases:**
- every file and script under `~/freightclaims`;
- the current run and its monitors;
- worker-specs;
- STATE.md as the only current record;
- the single GitHub poller;
- HEAVY slots and dev-stack locks;
- host RAM (building steward runs no heavy suites);
- the gnome-keyring Secret Service, which is not replaced until phase 4b, on the owner's go.

**Risks and mitigations**
- *Records drift during shadow* → STATE.md stays authoritative until the switch. Drift is reported, not
  fixed in two places.
- *Split brain across machines* → the CAS lease on a git ref, epoch fencing, and handoff before moving.
- *A machine dies holding the lease* → `lease take --steal` with the owner's OK. Its last logs are already
  synced, because they sync continuously; unpushed lane work on it is lost, and the push-early lane
  rules limit that.
- *A Syncthing lag or an offline peer* → resume checks completion and conflict copies before taking
  the lease.
- *Event-log growth* → day files, plus a cache rebuild that reads only new bytes. A yearly compaction
  writes a snapshot blob and archives old days; it is never needed for correctness.
- *Loss of grep* (agents grep reports today) → `steward search` (FTS5) and `steward report show`. JSONL
  stays greppable as a last resort.
- *Secrets in logs or the transcript* → `secret run` by default, no value arguments, scrubbing on write,
  reveal only for TTY plus flag, and access logged by name.
- *Customer data leaving the machine* → `local/` is never synced, and dumps are never imported.
- *Path-derived identities* (Claude memory, Codex trust, Orca repo path) → the same username and paths on
  every machine, the memory symlink, and the explicit steps in §5.
- *Version drift in Orca or Codex* → one wrapper module, plus a `doctor` contract test (`worker-list`,
  `check --peek`).
- *Rules lost in the rewrite* → the §8 list is generated from the classification and reviewed by the owner
  before the skills ship.
- *MCP drift* (a new user-global server silently reaching lanes) → strict launch flags for Claude, by-name disables for Codex, and a `doctor` diff of the global configs against the catalog.
- *Replacing gnome-keyring* breaks other apps' stored secrets → migrate their items into KeePassXC (into
  personal or agent groups) before switching the provider. Phase 4b, on the owner's go.

## 10. Open questions for the owner (each with a recommended default)

1. **Name** for the tool and skills? Default: `steward` (`steward lane start`, `steward-gate`).
2. **Where the tool lives:** a private GitHub repo under your account, cloned to `~/Projects/<owner>/steward`? Default: yes, private.
3. **Lease arbiter:** a `refs/steward/lease` ref in each project's ops repo (CAS by `git push --force-with-lease`)? Default: yes. The alternative is a single repo for all leases.
4. **Attachments:** content-addressed blobs (synced), not inside any database? Default: yes.
5. **Project facts:** keep Claude's auto-memory (moved into the project tree and symlinked), with an export for Codex? Default: yes. Owner rulings are also `decision` events.
6. **Switch timing:** shadow during v1.1.6 and switch at the start of v1.1.7? Default: yes; never mid-release.
7. **Viewer writes:** read-only only, or answering owner questions from the page? Default: read-only in v1; an answer form in v2.
8. **Import depth:** import all text from `~/freightclaims` and keep its binaries, runtime and archive (8+ GB) as a read-only archive? Default: yes.
9. **Worktree location:** keep Orca's global `~/orca/workspaces` (machine-local), or ask for a per-project Orca workspace setting? Default: keep it.
10. **Codex monitors:** the installed `codex-monitors` plugin now, or the native-monitors fork later? Default: the plugin now.
11. **FreightClaims production watchers:** port `prod_watch` into the generic check runner as project plugins in phase 1? Default: yes.
12. **Second project** to prove portability? Default: ensombl-auth.
13. **Customer data dumps:** keep them machine-local (`local/`, never synced), as the dump's MANIFEST says? Default: yes. Each machine that needs one fetches it again under the same rules.
14. **Vault unlock:** key file or YubiKey as the second factor? Default: a key file per machine (works headless), with a YubiKey optional on desktops.
15. **Replacing gnome-keyring** with KeePassXC as the Secret Service provider on this host? Default: yes, in phase 4b after migrating its items. Until then, steward's backend reads gnome-keyring through the same `secret-tool` interface.
16. **Which secrets agents may read:** start the agent vault with the e2e staging login, the Resend admin key and the BWS access token only? Default: yes; anything else is added by you with `secret set`.

17. **The MCP catalog's first contents:** carry over `cloudflare`, `resend` and `dokploy` (split into staging and production entries, with production as `prod-write`), and drop `aws-mcp` (AWS has been retired) and `bluehost` unless you still use it? Default: yes.
18. **claude.ai connectors** (Google Drive, Claude Docs) in lanes: off for every role, and on for the coordinator only when you list them? Default: off everywhere except a coordinator opt-in.
19. **Production elevation:** does every `prod-*` MCP elevation need your explicit OK, or may root grant a read-only production elevation for at most one hour during an incident, in the spirit of the delegated production authority? Default: read-only for at most 1 h may be granted by root and is logged; anything that writes needs your OK.

Side findings for the owner (no action taken):
- `~/.codex/config.toml` stores a Dokploy API key in plain text, and every Codex lane inherits that
  server, gate lanes included. The value was not copied into any
  report, and it is a candidate for the agent vault.
- The tooling has six worker-list parsers that disagree and three or four gate/CI classifiers that
  diverge, which explains past disagreements over whether a gate was present.
- `pr-check-watch` polls GitHub every 15 s per PR, outside the single-poller budget.
