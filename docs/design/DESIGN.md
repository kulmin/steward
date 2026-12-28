# Portable workflow: skills, one CLI, and work state that syncs per project

**Accepted design**, 2026-10-15. The owner accepted it with *"kulmin/steward are right and you decide the rest
with start now"*: every question in §10 took its recommended default (decisions 2, 3 and 11 restate theirs for
the project-root model and the phase split), and the owner's later feedback is folded in (environment
detection and two dispatch backends in §2, rule snippets in §1, the project-root model in §5).
The tool and the skill family are named **`steward`**. The phase 1 build order is in
[`docs/plan/PHASE-1.md`](../plan/PHASE-1.md), phase 1b's in [`docs/plan/PHASE-1B.md`](../plan/PHASE-1B.md),
and phase 5's in [`docs/plan/PHASE-5.md`](../plan/PHASE-5.md).

*"Let's use this workflow to develop the workflow (steward)"*: steward is built with the workflow it describes.
Every change starts with an issue, one PR per issue, an independent gate (`/code-review high` on the exact head)
passes before any merge, and the coordinator merges. As each slice lands, the steward project itself becomes
its first user.

The inventories behind this design (every FreightClaims `bin/` script, all 166 memory notes classified, and
the Orca, Codex and `~/Projects` layout as it was) were written during the FreightClaims workflow redesign and
are not part of this repo.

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
- **It works with or without Orca.** `steward doctor` detects Orca, the agent (Claude or Codex) and the
  role (coordinator or lane). Lanes dispatch through Orca when the coordinator runs in an Orca terminal, and
  otherwise through steward-made git worktrees running headless `claude -p` or `codex exec`. A chosen
  backend that does not answer makes `lane start` refuse; it never falls back to the other. The skills and
  commands are the same in both modes (§2).
- **Project rules reach every brief.** A project's rule snippets, such as FreightClaims' "touch it, move it"
  authorization rule, are appended to every author and gate brief automatically (§1).
- **The project root is the coordinator's home.** The Orca project is the synced project folder where the
  coordinator runs: a local git repository that holds no code, which steward creates and registers in Orca.
  The folder holds everything the project needs, every code and reference repo under `src/` included, so
  syncing it is enough to resume on another machine. Each code repo under `src/` is registered in Orca only
  as a source of lane worktrees (§5).
- **Every FreightClaims rule carries over.** Generic rules become skill text with your verbatim quotes;
  FreightClaims facts stay project-scoped.
- **FreightClaims keeps today's workflow until the switch.** The plan is to build and shadow first, switch
  the coordinator between releases, and move folders only when you say go (the FreightClaims folder change
  is on hold). Steward's own project uses the new layout from the start.

---

## 1. Skills

All skills live in one repo, as `skills/<name>/SKILL.md`, with `references/*.md` for long material
loaded on demand (the same pattern Orca's own skills use). They are installed once into
`~/.agents/skills/`, which Codex reads natively, links included (C1, #512: codex-cli 0.167.2 listed each
linked skill folder there under a private `CODEX_HOME`). `~/.claude/skills/<name>` is a symlink into it, as
orchestration and orca-cli are today.

| Skill | Purpose | Trigger |
| --- | --- | --- |
| `steward-entry` | Entry point and owner-rules digest: who is root, what authority it has, what to load next, how to read project rules (`steward rules`), and where a need goes (an issue only where a PR in that repository would close it). | Session start as root or lane in a steward project; after compaction. |
| `steward-coordinator` | The root loop: lease check, bind and fence the run, arm monitors, then wake → drain → process → ACK → dispatch → end turn. Covers decide end to end, token economy, the single-root guard, and never ending a turn with stated intent. | Acting as root. |
| `steward-dispatch` | Briefing and launching lanes: file the issue first, check for a live lane, brief the property rather than the mechanism, choose the model, one dispatch per new task, an outcome check per instruction. The brief template lives here. | Before any worker-start or instruction to a lane. |
| `steward-lane` | The worker contract (today's "Worker digest"): checkpoints and inbox, exact-head verification, only tests that pass the test-worth rule (§8), publish immediately, signed non-force pushes, heavy slots, stop what you start, bank evidence as you go, report through `steward report`, use secrets only through `steward secret run`. | Injected into every brief; a lane loads it first. |
| `steward-gate` | The independent exact-head gate: a fresh worker runs `/code-review high <PR>` (Codex: the same review in its own turn, by the skill's Codex paragraph, with no nested `codex`) and posts its findings and the verdict as one pull-request review naming the head, REAL and THEORETICAL apart. Gates verify rather than redo and mutate rather than read, demanding a new test only for a surviving mutant that changes behaviour that matters (test worth, §8); REAL vs THEORETICAL findings, new vs pre-existing; delta scope; a circuit breaker `lane start` enforces after 3 rounds; `steward gate record` when GitHub refuses the paced verdict review twice, and on a head that already holds a recorded verdict, as well as the review. | Dispatching or running a gate; reading a verdict. |
| `steward-merge` | Merge readiness, `steward pr ready`, overlap prediction, disjoint-behind-main, no stacks (native stacks only when unavoidable), cancel red runs, the squash with `steward pr merge`. | Before every merge. |
| `steward-release` | A milestone per release, a receipt per merged PR, staging acceptance per merge, a final RC pass on the exact SHA, owner tags SemVer, features finished in the same release, never move a tag. | Release planning, acceptance, tagging. |
| `steward-acceptance` | Visible-browser evidence, labelled before/after screenshots for visible changes (`gh --attach`), the staging acceptance recipe, and the project's login plug-in. | Acceptance or browser-proof lanes. |
| `steward-monitors` | The monitor set, the line protocol, re-arming, proving a monitor emits, one GitHub poller, Monitors rather than background shells, and a Codex root's watchers, which `steward root` arms (C5). | Arming or debugging any watch. |
| `steward-state` | What is recorded automatically, what root records by hand (`note`, `decide`, `ask-owner`, `case`, `pin`), `steward now` after compaction, never rebuilding state from a summary, never overstating an outcome. | Any state change root must record; after compaction. |
| `steward-portability` | Handoff and resume, the lease, Syncthing rules, secrets (§6), and MCP sets per role and elevation (§7). | Moving between machines; a lease refusal; secret setup. |
| `steward-cleanup` | Retire every worker_done in the same turn (its ack retires it); worktree, process and container safety; RAM budget; sweeps. | worker_done, merge, sweep, shutdown. |
| `steward-memory` | Memory hygiene. A generic rule goes into a skill PR, a project fact into project memory, an owner ruling into `steward decide`. One fact per note, hubs, index size limits, supersession. | Saving or reorganising memory. |
| `steward-engineering` | Engineering lessons (probes, mutation hygiene with survivors judged by the test-worth rule in §8, guards, profiling) and per-tool trap references (git, GitHub API, Actions, zsh, TypeScript, Vitest, Postgres, Orca browser). | Lanes debugging, testing or reviewing. |

**How project rules plug in, without forking the skills:**
1. One small `project.toml` per project names its repos, CI job names, staging and production commands,
   secret entry names and watchers.
2. Project owner rulings are `decision` events with scope `project`. `steward rules` prints the active ones
   with quotes and dates, and the `steward-entry` skill has root and lanes run it at start.
3. Project facts stay in the agent's project memory, which moves into the project tree so it syncs
   (§6.4). `steward memory export` renders the facts for Codex (decision 5): the notes in `<root>/memory/`,
   whole, in the root's Codex home's `AGENTS.md`, which `steward root --agent codex` writes again before
   each launch (C7, #524).
4. A repo's `AGENTS.md` stays that repo's own contract for commits and PRs, and both agents load it natively.
5. Project-specific procedures (FreightClaims production, ZITADEL, the legacy levers) become a **project
   skill** in the project's ops repo (`.agents/skills/freightclaims-ops/`), which both agents discover
   per repo. The generic skills never mention FreightClaims.
6. **Rule snippets are appended to every author and gate brief.** A project keeps short, self-contained rule
   texts in `<project>/rules/<name>.md`, and `project.toml` lists which apply to which lane kinds
   (`[rules] author = ["touch-it-move-it"]`, `gate = ["touch-it-move-it"]`). `steward lane start` appends
   them, in order and verbatim, last: a lane receives the project preamble, the lane contract (the
   `steward-lane` skill, and for a gate `steward-gate` too), the brief, then the snippets (the one brief
   order, §2). It stores each snippet as a blob and records the `blob:<sha>` refs on the `lane.started`
   event, so the viewer shows the exact text a lane was
   given even after the file changes. A missing snippet refuses the dispatch. Example: FreightClaims'
   "touch it, move it" rule says that a lane changing a controller method moves that method's
   authorization checks into the service and lowers the ratchet count in the same PR, and that gates
   verify the count fell for each touched method. The rule belongs in the snippet; the
   generic skills only say "follow the project rules appended to your brief" and never carry this or any
   other project's example.

**Claude first, Codex parity.** Both agents use the same SKILL.md files. The differences are confined to
labelled "Codex:" paragraphs: a gate makes its review in its own turn; model choice goes through
`openai-docs`; a Codex root on Orca arms no watcher itself, as `steward root` arms them (C5, below). The
parity checklist is phase 5 in §9.
C1 (#512, codex-cli 0.167.2, Linux) found what these name. `$code-review` is not Codex's: it is the owner's
own skill in `$CODEX_HOME/skills`, which only an explicit mention loads (its `allow_implicit_invocation` is
false), and Codex's built-in review (`/review`, `codex exec review`) takes a base, a commit or the uncommitted
changes, never a PR number. `$monitors` is the owner's `codex-monitors` plugin's skill: with plugins off, as
`steward root --agent codex` runs (`-c features.plugins=false`), it does not exist, and any `-c` makes
interactive Codex run without the shared app-server daemon whose socket the plugin's helper needs. The
native no-waiter loop is the coordinator with no watcher waiting on its Orca mailbox, so that Orca types its
"You have N orchestration messages" nudge into the idle Codex root, which then drains (`steward inbox
drain`); headless orca-ide 1.4.256 typed it into an idle Codex coordinator in C1. A watcher line does not
wake an idle Codex, and a plain-backend root has no nudge at all, so nothing wakes it (§2 Known limits;
§7, Verified vs assumed). C5 (#519) closes the first on Orca: `steward root --agent codex`, in the root's
Orca terminal, arms `watch lanes`, `expectations`, `github` and each `checks <group>`, never `inbox`, as its
own children with `--wake`; each logs every line as an inbox entry and sends the root's Run a wake, which
Orca nudges the root for, and the root drains as for a lane's report (§2, the monitor protocol). Nor does the built-in review serve a Codex gate: run from a plain Codex gate's
shell tool, `codex exec review` fails in the gate's sandbox, and on Orca it would start without the gate's
`-c` flags (§7). So a Codex gate reviews in its own turn (C6, #521): the gate skill's Codex paragraph,
which every gate brief carries, gives the steps, and needs no skill of the owner's. On either backend it
posts its verdict review, records a verdict and runs the PR's tests (§7, Verified vs assumed).

## 2. Tooling: one CLI

**Language: Python 3.11.5 or later, standard library only** (`sqlite3`, `tomllib`, `http.server`, `urllib`,
`subprocess`, `fcntl`). Every working script today is already Python or bash. The owner's
`codex-monitors` helper is stdlib Python 3.11. SQLite and an HTTP server ship in the standard library, so
a Linux or macOS machine with Python 3.11.5 or later has **nothing else to install**, and agents read and
patch Python easily. Steward must support macOS (owner, 2026-11-03), whose bundled `python3` (Apple's Command
Line Tools) may be older than 3.11, so a Mac may need a newer Python first; `install` and the launcher refuse
an older one by name. The floor is 3.11.5, the first 3.11 whose possessive repeats (the scrub's, §6.5) match
right: 3.11.0 to 3.11.4 misread a string ended by C1 ST, so a token it splits went unseen. Debian 12's
`python3` is 3.11.2, so a Debian 12 host needs a newer Python first, as an older Mac does.
Node was rejected because `node:sqlite` is newer and less settled than Python's and npm dependencies
creep. Go and Rust were rejected because they need a build per platform and slow iteration; they are
worth revisiting only if startup time matters. External tools it calls: `git`, `gh` (only for its auth
token), Orca's CLI (§2 says which command), `docker` (cleanup checks),
`claude` or `codex` and optionally `tmux` (the plain dispatch backend), `secret-tool` or `keepassxc-cli` (§6.5), and Syncthing's local REST API (handoff).

**Fresh machine install, one command.** The repo is `kulmin/steward` (public). Steward is itself a steward
project, so its checkout sits under its project root like any other code repo (§5), at `<root>/src/steward`
wherever that root is (`~/Projects/kulmin/steward` on the owner's hosts, #646):

```sh
git clone https://github.com/kulmin/steward.git ~/Projects/kulmin/steward/src/steward && ~/Projects/kulmin/steward/src/steward/install
```

`install` is idempotent and does eight things:
1. Links `~/.local/bin/steward`.
2. Links the skills into `~/.agents/skills` and `~/.claude/skills`, and removes its own links to a skill
   folder the checkout no longer has, so a renamed skill leaves no stale link (#643).
3. Writes nothing in the owner's Codex home (decision 24): Codex gets the skills only through step 2's links
   in `~/.agents/skills`, and `install` registers no Codex plugin marketplace or plugin, which would write
   `~/.codex/config.toml`. It says so once: `codex: reads steward's skills from the links in
   <HOME>/.agents/skills`.
4. Has `init` (step 5) write steward's block of `~/Projects/.stignore` (§6.3) from every `project.toml`
   found under `~/Projects`, plus the block of the root whose `src/` holds the tool's checkout, so its clone
   never syncs, even before that root's `project.toml` is there (#646), and make `~/Projects` a Syncthing
   folder of its own (§6.3, #454), before the root's local repository is made and before anything is shared.
5. Registers projects: `steward init <root>` on the project root the checkout is in, `<root>/src/<repo>`
   (decision 22), never a fixed path (#646), plus every other `project.toml` found under `~/Projects`. A
   `<root>` counts when it holds a `project.toml`, or has none yet and is under `~/Projects`, but is not
   `~/Projects` itself, which holds every project; a checkout anywhere else (in no `src/`, in the `src/` of a
   folder outside `~/Projects` with no `project.toml`, or at `~/Projects/src/<repo>`) gets its links and one
   line, `note: <checkout> is in no project root's src/, so install runs no init or doctor`, in place of
   steps 4, 5 and 8, so `init` never writes a skeleton at a root `install` only guessed. `init` registers an existing `project.toml` and writes a skeleton only when there is none,
   the root is not under `~/Projects`, **and** no Syncthing folder syncs the directory. A Syncthing folder holds a `.stfolder` marker in the
   directory or an ancestor, and it counts as not syncing the directory only when its `.stignore` provably
   excludes it: a literal `/a/b` line naming the directory or an ancestor (one with a slash at its end,
   `/a/b/`, excludes what is below `b` and not `b` itself, as Syncthing reads it), or a literal single-name line
   matching one of its path components, with no `!` include that could reach back in, no `#include` above it
   and no `#escape=` anywhere in the file, as Syncthing's first matching line decides (`ignorefile.decides`, the one rule for every such answer).
   Every step that answer leads to (exclude the path, add `/Projects`, wait for the first sync) names that file's `#include` and `#escape=`
   lines instead where those lines are all that keep the path unproven, as no exclusion added below them makes such a file provable:
   an `#include` line, to put the lines of its file in its place, and an `#escape=` line, to take out and escape with a backslash. A step
   that keeps the path out (exclude it, add `/Projects`) names a `!` line that brings it back the same way, to put below every line that
   excludes the path or narrow so it cannot reach there, which stops what it brings back from syncing through that folder, and comes first
   where the file has no such exclusion yet, so the line it adds stands above the `!` line once that is moved; init's wait for the first
   sync stays as it is, as there such a line syncs the project on purpose (`ignorefile.ignore_step`).
   Under `~/Projects`, or inside a synced folder, with no `project.toml` yet, plain `init` refuses and says to
   wait for the first sync, so a second machine never creates a competing `project.toml` (phase 4b);
   `install` reports the refusal and goes on. Under `~/Projects` it first writes
   steward's block of its `.stignore` (step 4), but around a checkout or a project (§6.3), so a second machine has its block before it accepts the share: Syncthing never
   syncs `.stignore`, and a `~/Projects` without one would send each of its checkouts whole (#471). The refusal names the one step that starts a project on no other machine yet: `steward init --new
   <root>`, which writes the skeleton there, synced or not, and does all the rest of `init`; it refuses a root
   that has a `project.toml` already, naming plain `init`, so it never writes over one (#465). Before `init`
   writes a skeleton under `~/Projects`, it makes every check of that folder's sync (§6.3) as if the root
   were a project already, so a root the sync would refuse (`~/Projects` itself, one its scan does not
   reach, or any while another project there is refused) leaves nothing in the folder. On every run, `init`
   makes the directories steward writes to where nothing is at their names: `state/log`, `state/blobs` and
   `rules/`, on a new root and on one whose `project.toml` synced in alike; a second run changes nothing. A
   link at one of those names is left as it is, a `rules` link to shared rules among them, and a link on the
   way refuses, so none leads the directories out of the root (#208, #227).
   `init` also makes the root its local git repository when it has no `.git` yet (§5), and in an Orca
   terminal at the root, when Orca answers, it registers the root as an Orca repo (`repo add`) unless Orca has
   it already (§2).
6. Prints the remaining per-machine steps: `gh auth login`, vault unlock, Orca install.
7. Places the update's timer (below, Updating), unless one runs this checkout's steward already or `steward
   update off` turned it off. A checkout in
   no project root's `src/`, which no update moves, takes away another checkout's instead, as that one's next
   `install` would link `steward` back to it.
8. Runs `steward doctor --project <root>` on step 5's root, as a report: `install` exits non-zero only when a link
   is refused (step 1 or 2), never on doctor's verdict, which on a second machine FAILs on `lease` until
   `steward resume`, whose step 1 runs `install`, takes the lease (§6.6, #454).

**Updating (#585).** The tool repo is moved by git, not by Syncthing. `steward watch tool`, which `steward
root` arms as every other watcher, runs `steward resume`'s step 1 (§6.6) every 5 minutes: it asks origin for
the tip of the branch the checkout is on, fast-forwards to it, unless HEAD holds it already, and runs
`install`, once per commit and project (`local/installed`). So a host follows `main` while a root
coordinates any project on it, steward's own or not. A machine that only runs lanes for another one (§6.2)
makes one such try after each start its home sends, one its code cannot read too, in a process that outlives
the login (`hostedlogin`, #803), and logs any failure at once, as no later tick would, where home's log shows
it once synced. One lock, in the `local/` of the project that holds the checkout, admits one update at a time,
whichever project's watcher, resume, hosted start or timer makes it.
- **Without a coordinator (#902)** a user timer runs the same step for the checkout's own project every 5
  minutes, as `steward update`, while this user is logged in: the systemd units `steward-update.service` and
  `.timer`, or the launchd agent `steward-update`, by the code that places the alarm's (`usertimer`). `install`
  places it, `steward update on` places it anew and `steward update off` removes it and leaves
  `local/update-off`, by which each later `install`, an update's too, places none until `on`; doctor then says
  so, without a WARN. Nothing inside the root
  can start anything while no steward runs, and an update as steward is used would leave the skills old, which
  agents read without it. Its runs get the `PATH` it was placed with, as a service manager's own may find only
  a Python too old, and the `XDG_CONFIG_HOME`, `XDG_STATE_HOME` and `CLAUDE_CONFIG_DIR`, so its `install`
  finds the user's registry and folders; never a proxy, whose URL may hold a password: git's `http.proxy` is
  where that goes. One that is there stays as it is through each update, whose `install` may run in the
  timer's own run, which launchd would end. It logs nothing: its exit is what the service manager keeps, and
  doctor's `tool` line WARNs when no timer runs this checkout's steward or its last run failed, which `steward
  update` says the cause of. A coordinator's watcher logs what stops it, as before.
- **Steward's own repository is public,** so its fetch goes over HTTPS with no login, whatever form origin
  has: no credential helper runs, and no `insteadOf`, `http.extraHeader` or `http.proactiveAuth` the owner set
  for all of GitHub holds, only an `insteadOf` of the whole URL `https://github.com/kulmin/steward.git`.
  A clone of it at a project's `src/` that no `[[repos]]` lists is followed too. A project that lists another
  repository, a fork or a private copy, has it fetched by origin's own transport, with the owner's git settings.
- **A root about to move** (`handoff --here`) that holds the checkout gets no update until it has moved, as the
  `install`'s init would resume the sync the handoff paused. The handoff takes the update's lock to pause it,
  so an update under way ends first.
- **The trial.** Every command of the host runs from that checkout, so a commit is tried from a temporary copy
  before it is merged: told of no project, Orca or home, its launcher must load every module but the viewer
  and print `steward watch`'s help, with the word by which a watcher takes a hand-over. One that fails is left,
  a revert to a steward without the hand-over too (to go back there, check it out by hand and start the root
  again), and a later good one is merged over it. Whatever stops the trial from its end is no verdict.
- **Running processes** each run to their end on the one version they started with: the launcher loads every
  module it can read before the command's first step (the viewer's web stack for `view` alone), under a shared
  lock on the checkout's directory, waited for 60 s at most, which the merge takes alone, with stops held back.
  What a process starts afterwards is the new version. The viewer and a lane's supervisor stay on theirs.
- **The watchers and the relay** go over between two ticks, once the times of the launcher and the modules
  differ from those they loaded and the checkout passes the trial, asked again as a hand may have changed it:
  each execs its own command line, the same watcher to every reader. It keeps its PID, its session, its stdout
  and its lock, whose descriptor the exec hands over, so that is never free; and, through the lock's file, what
  its start read (host id, cursor, `started_at`), its last good read of the lease and `renewal.KEPT`: what would
  else say a line twice to the root or forget a wait. What the new code cannot use of it counts as none kept. A
  runner of checks first lets its runs in flight end, and runs on under an invalid project.toml. Whatever fails
  up to the exec, or code that changed since its trial, leaves the process on its code, doing all its work: it
  tries the same code again 5 minutes after the last trial, and changed code at the next tick. Going over is
  no start of the relay, so it arms no watcher then, as `steward handoff` may have stopped them. Watchers
  that a steward from before this started do not go over: after its first install, a root is restarted once.
- **A merge that fails part way,** as on a full disk, leaves no mix: before it, steward makes a hard link to
  each file it may touch and to git's index, in `steward-old/` in the checkout's git directory, and without
  every link starts no merge. It puts them back by a rename, which needs no space, and removes each file that
  was not there before, with the directories that leaves empty, all before it gives the lock back, so a hand's
  change stays. What could not be put back, if anything, is named with its step. A kill or a power cut in the
  middle is not covered: the next merge only clears the links it left.
- **Why a merge fails, steward does not tell:** one text serves every failure. It says that the checkout is as
  it was, gives the step for commits of its own or a change there, and the one for a write that failed, for
  which alone it says that the next try updates by itself, and quotes git, whose words name the cause.
- **What cannot update is left as it is,** and said as a `TOOL` line with its fix (`tool.stuck`): a checkout on
  no branch, one origin lacks, diverged or changed by a hand, a failed write, trial or `install`, and, once
  it has lasted an hour, anything else, such as an origin that does not answer. A failed trial's fix is made
  where the code is: on origin, or in a checkout a hand changed, and each step named leads back to the tip of
  the branch the checkout followed. Each state is said once until the next update (`tool.updated`), whatever
  fails between, as the log holds it: the checkout's HEAD, steward's own words for the cause and what was
  tried, a commit on origin or the checkout's code as last saved, never what it printed. So a failed trial is
  said once per commit or save and a failed `install` once per merge, never per poll; any other line is said
  again only once HEAD or the cause is another. Silence after a step does not show that it helped.

**Restarts onto an installed update (#631).** Steward never installs or upgrades Orca or an agent harness: the
OS, a package manager or the tool's own updater does (#586 stays closed). What it does is restart what still
runs the old version, at a safe point, and carry on. `steward watch restart`, which `steward root` and `steward
adopt` arm as every other watcher, looks every minute at two targets; a host where no root coordinates has no
watcher, and doctor's `orca.cli` line alone names a version gap there.
- **The coordinator's session.** It judges the session that runs now, never a transcript a /clear or /new left
  behind. Claude names it for its process in `<home>/sessions/<pid>.json` (`sessionId`, which a /clear
  changes, and the `version` that runs); the transcript of that session says whether a turn is on (it ends
  one with a `turn_duration`; claude 2.1.347). Codex names its thread to its tools alone, so the root's record
  (`local/monitors/root.armed`) holds it, which `steward adopt` writes from `CODEX_THREAD_ID` whenever it
  differs, with the agent's home (`CODEX_HOME`); it is judged only while its rollout is the one its home
  wrote last, so after a /new nothing is until adopt records the new one, and a root that named no thread yet
  is never judged by a rollout of another. Its version is the one `steward root` recorded as it started the
  Codex that runs, never a rollout's `session_meta`, which names the version the conversation began on, a
  resumed one's too; its turns run from `task_started` to `task_complete` or `turn_aborted` (codex-cli
  0.177.4). When `<agent> --version` names a newer one, the session is between turns and the coordinator
  starts or retires no lane of the project (the restart lock below), it reads the session again as the last
  step before the end, then ends the session and every process below it but the root's watchers (`--parent
  <pid>`, a Codex root's `--wake <pid>`, on their command line), a Claude root's relay Monitor among them
  (SIGTERM, then SIGKILL). The watchers end by themselves with their root, and what one relaunched, a lane,
  runs on. A process steward may not signal, or one that outlives its SIGKILL, runs on too, and `restart.done`
  names it; only a root that did not end leaves the session running, as a `RESTART` line. It types `cd
  <root> && steward root --again <session>` into the terminal the session ran in: its Orca terminal
  (`terminal send`) or tmux pane (`send-keys`), whose shell is back at its prompt. Where that terminal is
  gone, it opens a new Orca terminal at the root, or a tmux session where it ran in none, and the
  `restart.done` event names where. `--again` resumes the conversation (`claude --resume`, `codex resume`) on
  the installed harness, Claude on the home on record (`CLAUDE_CONFIG_DIR`), which the shell it is typed into
  need not name, Codex on the root's own (`CODEX_HOME`), with a prompt that has it follow the coordinator
  skill from its Start: `steward adopt`, which says to arm the relay
  again, doctor, drain, process; the owner is asked nothing. It counts as done once the new root on record
  runs the installed version and has written its transcript since; once that start ended without, one that
  starts afresh follows, and a failure of both is one `RESTART` line. What nothing can start again, no
  terminal and no tmux, refuses before the session ends. Lanes are never restarted: one on an old harness
  finishes on it, and the next lane starts on the new one.
- **Orca's app,** for the whole host, when `orca-ide --version` names a newer Orca than the app that runs
  (`status --json`: `app.pid`, `runtime.appVersion`). Orca's terminals run in its terminal host
  (`orca-terminal-host`), which outlives the app even where the app's daemon started it below the app (seen on
  the server and on toaster, and in #631's live run, 2026-12-15), so lanes and coordinators run on and their
  asks, heartbeats and dones reach the coordinator after it. It waits until every coordinator of every
  registered project is between turns and starts or retires no lane in any of them, and no coordinator
  or live lane of the host has a process below the app but not below a terminal host, which the app's end
  would end; while it cannot tell, a project whose lanes cannot be listed among them, it waits. A registered
  path with no directory at it, a project that moved or was removed, it skips, and makes nothing there, so
  `steward init` at the new path still finds the move. It judges that again as the last step before the end. On Linux it starts the app by the command line it was started with,
  in a user unit of its own (`systemd-run --user`, `KillMode=process`, so the unit's end ends nothing the app
  started): in the user manager's environment as systemd hands it over, never another process's environ (one
  started from niri's found no display, 2026-12-15), and as no child of steward's, so no later restart of a
  session and no watcher's end reaches it. With no `DISPLAY` or `WAYLAND_DISPLAY` in that environment
  (`systemctl --user show-environment`) it refuses before the app ends. It counts as done once the installed
  version answers as running. On macOS it starts it by `open
  -g` on the bundle that holds the CLI, as Orca's own `orca open` does. Onto a version other than `PROVEN` it
  restarts all the same, since the owner installed it: doctor warns as before, and the coordinator gets one
  `PROVE <version>` line naming it to re-prove.
- **The restart lock** (`local/monitors/restarting.lock`): a lane start and a lane retire, both the
  coordinator's, hold it shared from their first step that a restart would break, a resumed start's hand-over
  among them, and wait for a restart that holds it, 5 minutes at most. A restart takes it alone, without
  waiting: its own root's for the session, every registered root's, in one order, for Orca. A delivery that
  arrives meanwhile stays pending in the log, and the next root drains it. A lane's own command (`done`,
  `heartbeat`, `escalate`, `ask`, `check`) holds nothing, as a Codex lane's sandbox cannot open the lock: on
  the plain backend its report only appends to the log, which no restart breaks, and on the Orca backend a
  call Orca answers `runtime_unavailable`, as while no app runs, is made again every 2 s for 5 minutes at
  most, so a report sent in the app's restart reaches the Orca that runs after it.
- **Once per version.** Before it ends anything, it records the installed version it tries
  (`local/monitors/restart.tried`; for Orca any registered root's record counts), so whatever happens, it never
  tries that version again. Each restart is logged with its from- and to-version (`restart.done`). A failure
  leaves the old version running when it failed before the end, else says what runs now, and is said once as
  a `RESTART` line (`restart.failed`); only a newer version is tried again. A call of tmux, systemctl,
  systemd-run or `open` that does not end in 30 s is such a failure, never the watcher's end.
- **Limits.** A transcript's shape is its agent's own: one steward cannot read shows no turn ended, so nothing
  is restarted, never one in a turn. A Codex root names no thread until `steward adopt` ran in it, which
  records it, as the skill has it do after each compaction; an adopted one on the owner's home is judged only
  while no other Codex there wrote a rollout since. An adopted Codex, whose version no file of its names, is
  never restarted: only one `steward root` started is. A Codex root on the plain backend arms no watcher
  (Known limits), so nothing restarts it.

**Project resolution.** The coordinator runs in the project root, and lanes, on both backends, in worktrees
under `<root>/local/worktrees/`. So the tool looks for the project in this order:
1. `--project`.
2. `$STEWARD_PROJECT`.
3. Walking up from the cwd to a `project.toml` (the coordinator's case).
4. The git remote of the cwd, matched against the `[[repos]]` slugs in the `project.toml` of each project root
   that `~/.config/steward/projects.toml` registers, read at every lookup, so a repo added after `steward
   init` resolves too. When several projects list the slug, the one whose `src/<repo>` clone the cwd is a
   worktree of wins. Only the slugs are read, so one project's broken `project.toml` never breaks or
   misroutes another's lookup; a project whose config does not validate still resolves, and its commands
   report the error.

A root whose path is not UTF-8 is refused in one line, by `steward init` and by every source above, before
anything is written: `projects.toml` and each lane's brief hold the root as UTF-8 text. Every source returns
its root through one check, made on the path a registered root's link leads to too, and the refusal shows each
byte that is not UTF-8 and each control character as an escape, so it stays one inert line wherever it prints.
Wherever steward decides that two paths name one directory (a root and the cwd, a registry entry, Orca's
worktree root and repos, a lane's worktree, a common directory, steward's links into it, a registration's
`commondir`), it compares their identity, device and inode, never their text (`samefile.same`): on a
filesystem that folds case (macOS's default APFS, a casefold ext4 or tmpfs), `~/projects/x` given for
`~/Projects/x` is the same root, a casefold ext4's getcwd names a directory in the case its first lookup used,
and APFS opens a name given in NFC for one stored in NFD, so git, Orca, an earlier steward and the owner may
each have written the same directory differently (#228). A path compared before it is made, or after it is
gone, is the same as another only where the names that do not exist below their deepest common directory are
the same text. Where one side is text steward recorded earlier, real then (a lane's `src/<repo>`, the targets
of steward's links), a link on its way now leads elsewhere before any comparison, so a link a lane swaps in is
never the same directory. Each source's root, and `steward init`'s, is named as the listing of each directory
above it holds it (`project.stored`), never as getcwd names it, which follows lookups, so the text steward
hands git and Orca, which use paths as text, is one name however and whenever the root was typed. Every lookup
of an entry by its name in a directory goes through one rule (`filesystem.listed`): a sibling that goes while
the listing is walked is skipped, and what steward cannot tell is a refusal. Two texts steward hands on stay
fixed where they would otherwise move: a lane's tmux server is the one the lane's own launch record names, or
for a lane from before #449 is named from the root as that record holds it, so a lane an earlier steward
started stays on its server; and Orca's `path:` selector of a repo compares text,
case and all (orca-ide 1.4.245), so each repo selector steward sends names the repo by the text Orca holds it
by.
Steward does not depend on the locale: it runs in Python's UTF-8 mode wherever the locale is not UTF-8. Python
encodes paths, argv and a child's argv in the filesystem encoding, and stdio and a file opened without an
encoding in the locale's, so under ASCII or Latin-1 a UTF-8 root, message or body fails to encode or reads as
other text. The launcher therefore execs itself once with `-X utf8` when either encoding is not UTF-8, before
it reads an argument or a file: a flag, not `PYTHONUTF8`, so no lane or child inherits it. Under a UTF-8 locale
both are UTF-8 already and it does not exec. Every file steward reads or writes names `encoding="utf-8"` all
the same.

**Configuration.** `project.toml` holds the static project config:
- repos: GitHub slug, role, remote, default branch, setup command;
- the dispatch backend (`auto`, `orca` or `plain`) and the rule snippets per lane kind (§1);
- CI job names, and Codex and gate bot names;
- RAM alert thresholds;
- watcher commands;
- secret entry names (never values);
- the owner's time zone, e.g. `Asia/Makassar`.

**Runtime data.** Everything steward keeps for a project on this machine lives under the project root in
`local/`, which is machine-local and never synced (§5, §6.3, decision 24): every lane's worktree, with a plain
lane's log and MCP config (`local/worktrees/`), each lane's own folder (`local/t/`), the lane locks and launch
records (`local/lanes/`), the watcher state (`local/monitors/`), the cache (`local/cache/`), the lock on what
steward creates in Orca (`local/orca.lock`) and the host id (`local/host-id`, §3). Every path derives from the
root alone: `XDG_*` never moves one, and steward sets none for its lanes. A heavy run's ticket lies there too
(`local/cache/heavy/`), in the project it runs for, though its line is the whole host's (Heavy runs, below).
Where dev-stack locks live is open, for the owner when they land: the owner's rule allows nothing of steward
outside a root (decision 24; PHASE-1B, Open questions).
Everything that changes over time is an event (§3).

**The host's memory limit** (#595). The lanes of every project on a host share its memory, so each `lane
start` counts them all: it refuses unless the host has available its floor, 2 GiB for the new lane, and 2 GiB
for each live lane of any project (`lanelive.on_host`) that started there in the last 30 minutes, by its
launch record's time (`began`), never its id's, which another machine may have made (#779), as no
reading shows yet what such a lane will need. An older lane counts by what it uses alone, which the reading
shows, so one whose coordinator ended before it retired the lane keeps nothing for good.
- The floor is the project's `[lanes] min_available_mb`, else an eighth of the host's memory, worked out on
  the host that starts the lane, as project.toml syncs between hosts of other sizes: 2, 4 and 8 GiB on hosts
  of 16, 32 and 64 GiB, where a first lane so starts with 4, 6 and 10 GiB available.
- Available is Linux's `MemAvailable`, `free`'s available column; on macOS, `vm_stat`'s pages free, inactive
  and speculative; never swap. A start refuses while it cannot be read.
- The 2 GiB rest on one short sample of steward's own lanes (2026-12-14, 29 minutes): the highest peak was 850
  MiB, of a lane that ran its tests on 2 workers in that time, though what ran at the peak itself is not
  known; an agent alone held some 250. They are 2.4 times that peak, a margin chosen, not measured, and
  unproven for a lane that builds or runs a dev stack: a project with such lanes sets a higher floor.
- The starts of every project take one lock, on the registry's directory itself, so it makes no file there. A
  start that does not get it in 60 s refuses, naming the process that holds it where Linux's `/proc/locks`
  tells, so one that is paused or stuck never leaves the others waiting without a word.
- The caller's own project always counts, registered or not, and each root once, whatever names it is
  registered by. A registered project that moved away, or whose lanes cannot be read, refuses no start;
  `steward now` and doctor name it, and a registry that cannot be read, whose lanes then go uncounted.
- `watch lanes` says `LOW` once the memory available falls below the floor while lanes run, with the three
  lanes of any project whose processes hold most, and not again until a lane may start, which
  `local/monitors/lanes.low` keeps for a watcher armed again meanwhile: steward ends none.
  Each project's watcher says it to its own coordinator. A container a lane started is no process of its, so
  it is not counted as the lane's.

**Heavy runs** (#826). `steward heavy -- <command>` runs a build, test suite or render once it has one of the
host's places, so all projects' lanes take turns. The command's stdin, stdout, stderr and exit code pass
through unchanged; steward's own go to stderr, none for a run that neither waits nor is late.
- **The line.** A run writes a ticket into its own project's `local/cache/heavy/`, where a Codex lane may
  write already, and holds its lock while it lives. The line is every project's tickets on the host, in the
  order their runs asked, so nothing lies outside a root. Each second the first that waits goes, once fewer
  run than there are places and an eighth of the host's memory is available: the floor's default above, never
  a project's, which would hold back the others. Stderr says once why a run waits.
- **A run that stands still** (stopped, its stderr full, a look that hangs) holds up the others for seconds,
  whatever the cause: no run waits for a lock, and a ticket counts only until the time it names, on the
  host's monotonic clock, which stands still while a laptop sleeps. A run that waits sets that time 5 s ahead
  after each look, so one that stands still for longer is passed over, and has its old turn again once it
  looks. Ctrl-Z stops a waiter as it does any program. A run that works sets it to its time limit, so a
  stopped one keeps its place no longer, though its command may then work on beside the next.
- **Without a lock,** a run that finds its turn come writes its claim into its ticket and looks a second time;
  it withdraws if another claimed the place too, and claims anew if its claim ran out before that look ended.
  One stopped after that look, in the instant before its command starts, may make one run too many.
- **Places and the time limit** are `[heavy]`'s in project.toml: `places`, else one for every 6 CPUs, at least
  1, worked out on each host as the floor is; and `time_limit`, else 1 hour, at most 20 days, counted from the
  command's start, so a run that hangs holds its place no longer. Where two projects set other `places`, each
  run obeys its own project's, still in the one order. Past its limit the command is ended and the exit code
  is 124; where steward did not run it, 125, for wrong arguments and a refusal too: no failed test's codes.
- **Its end.** The command runs in a process group of its own, which steward ends whole at the time limit and
  on SIGTERM, SIGHUP and Ctrl-C; what a command that ends by itself leaves running works on, as from a shell,
  beside the next run and without a place. While the command works, steward ignores a terminal's stop signals
  (Ctrl-Z, `stty tostop`), which would stop the time limit and not the command. Killed with SIGKILL it frees
  its place at once, and the next run first ends what it left, only while that is still what the ticket names
  (`process.stop_group`).
- **A pause.** `steward heavy pause` holds back every run on the host that has not started its command, of any
  project, until `steward heavy resume`; what runs goes on. It is by hand only, by the owner or a coordinator
  (a lane is refused), in the folder of any project of the host, and no time ends it. Each prints one line:
  what is so now, and how many runs still work; a second pause keeps the first one's time. The pause is a file,
  `paused`, in the `local/cache/heavy/` of the project it was made in, and a resume removes it in whichever
  project it is. It counts by being there, so one that a hand broke still shows and still ends. A run looks for
  it last in each look, the second one after its claim too, so only one that has passed that look already, in
  the instant before its command starts, still goes. A run that waits keeps its turn and says the pause once,
  with the command that ends it. In a project that is not registered on the host a pause is refused, with what
  to do, as no other project would see it; one whose project is moved or removed from the registry later is
  unseen by every other project, a `resume` there included, until that project is registered again, and then
  holds again.
- A `steward heavy` within another's command runs in place, a pause or not, in that one's group, while that
  one's ticket (`STEWARD_HEAVY`) is held; else it asks for a place as any other.
- `steward now` shows the line of the whole host: a pause and since when, also while nothing waits; what runs,
  who waits, who has stopped, since when, and that the first waits for memory. The viewer's Now page shows it
  as of its last load: the line reloads none.
- **Not covered.** A lane that does not use the command is not held back. A container, or a child in a session
  of its own, outlives the time limit and a kill too. The command has no controlling terminal, so what asks on
  `/dev/tty` fails. What a killed run left is not ended, only said, where its leader is gone and nothing names
  the rest as its (macOS), or where the run was killed as its command started, before the ticket held that
  one's start time (before it held the pid, a moment earlier, unsaid); nor, unsaid, where a Codex lane's
  sandbox, with process numbers of its own, holds the killed run or the next one. A lane that writes a false
  ticket can have the process it names ended (Known limits). A registered root on a disk that does not answer
  stops every run's look. A stopped run whose command has ended keeps its place until its time limit. A hand
  that deletes `local/cache` while runs work drops their tickets, and so their places, and a pause made there.
  A handoff checks the lanes (§6.6) and not the line; root's run ends by its limit.

A lane may write `state/`, and a Claude lane any directory of the owner's, `local/` too, so steward reaches
each file it writes there, or reads and acts on, a directory at a time from the root or from `local/`, each
opened in the one above it and never through a link (`safefiles.beneath`, #227): `O_NOFOLLOW` guards only a
path's last name. The root and `local/` are opened as they resolve, since the owner may link either
elsewhere (though `resume` and `handoff` refuse a linked `local/`, as `.stignore` excludes it by its path
alone, §6.3), and so is steward's config directory, whose files sit in it directly. A link on the way refuses as
one at the file's own name does: steward's cause and remedy first, and where the link leads only after them,
behind `It leads to:`, `Written`. Some writers take paths alone, so they walk first, to refuse a link there
then, and go by path after it, where a link swapped in after the walk still leads them:
- SQLite, which opens the cache's database, its journal, WAL and shm in `local/cache` by path
  (`cache.connect`);
- git, which `lane start` runs in `local/worktrees/<lane>` and `local/git/<repo>`, and `lane start`'s own
  steps in `local/git`: the partial common directory's `mkdtemp`, the `git config --file` into it, its `info`
  directory, its links to the shared git directory, its rename into place, the check, when that rename fails,
  that another steward made it first (`is_dir`), and the partial's removal at the end of every first start
  (`shutil.rmtree`), all in `owngit.own_common`; `linkcheck.planted` checks `local/git` again before every git
  through those links.
  And the work check's scratch in `local/git` (`changes.changed`): its directory and that directory's
  removal (`tempfile.TemporaryDirectory`), the `common` directory and its `info` directory in it, their links
  to steward's own common directory, the `info/attributes` written there, and the index of HEAD's tree git
  writes beside them.

Only a Claude lane can replace `local/cache`, `local/worktrees` or `local/git`, and it can write the owner's
files anyway; closing these would need a SQLite that opens files relative to a descriptor and a git that
takes descriptors.

**Environment detection.** `steward doctor` (and every command, through a cached probe) reports:
- **Orca:** whether the CLI exists (`$ORCA_CLI_COMMAND`, else `orca-ide`, or on macOS, where it is named
  `orca`, the one in `$ORCA_CLI_BIN_DIR`, which Orca's terminals set there, else in `/Applications/Orca.app`,
  #610; never a bare `orca`, which may be another program, on Linux the GNOME screen reader) and
  which Orca it is (`--version`, which answers without a running Orca): OK on the version steward's suite
  proved (`orca.PROVEN`, orca-ide 1.4.322, whose answers on a scratch serve are the recorded ones, #841),
  else a WARN naming the version to re-prove (#546); whether it is
  reachable (a read-only `worker-list` call that answers), and whether this process runs in an
  Orca terminal at this project: `ORCA_TERMINAL_HANDLE` and `ORCA_PANE_KEY` are set, no multiplexer serves it
  (`TMUX`, `STY` and `ZELLIJ` are unset; a tmux, screen or zellij server started from an Orca terminal hands its
  `ORCA_*` to every later session), and `ORCA_WORKTREE_ID`'s path is the project root, or for a lane its
  recorded worktree. When it is not, doctor says why and names the terminal and worktree the variables point
  at. `dispatch.backend = auto` selects Orca by the same predicate, and its reason carries that why.
- **Agent:** Claude Code (`CLAUDECODE` is set) or Codex (`CODEX_THREAD_ID` or `CODEX_SESSION_ID` is set),
  else none.
- **git's heap** (`git.heap`): which bound holds the memory of steward's gits on this host (§6, #216): the heap
  bound, OK, or, where the host refuses it, as macOS does, a WARN that none holds, so a file of a lane's
  git reads whole or an object a lane wrote that inflates can take all of the host's memory (§6, #229).
- **Orca's reads** (`orca.reads`): whenever doctor needs Orca (below), a WARN that Orca's own process and
  the git it runs read files lanes write without steward's bounds (known limits, #233).
- **Role:** a lane when `$STEWARD_LANE` is set, or `ORCA_WORKTREE_ID`'s path is a lane worktree
  (`<root>/local/worktrees/<lane>`), wherever the cwd is, or when the cwd is at or below the worktree that
  this host's launch record of a lane not yet retired names; the coordinator when the cwd is at or below the
  project root (for example `src/<repo>`) but not under its `local/`, and the process is not a lane;
  otherwise unknown.
  Every lane's worktree sits under the root's `local/` (`local/worktrees/`), so the worktree lookup comes
  first, and the rest of `local/` is never the coordinator's, because an Orca lane has no `$STEWARD_LANE` and
  may cd up out of its worktree. The cwd is physical, and `local/`, the root and each worktree compare by
  identity past every link (`samefile.cwd_within`), so a symlinked `local/` never moves a cwd out of its lane or
  out of `local/`, nor a lane out of the worktree `ORCA_WORKTREE_ID` names, in whatever case git recorded it
  or Orca names it. A linked
  git worktree (its `.git` a file naming a `<common>/worktrees/<name>` git directory) that `ORCA_WORKTREE_ID`
  names is a lane's too, whatever root owns it or a command targets, and wherever its clone, `src/` or
  `local/` lie (#136). The rule fails safe: the coordinator's `ORCA_WORKTREE_ID` names its root, a main
  worktree. A lane that clears `ORCA_WORKTREE_ID` may still init a root, and #124 leaves Orca alone; the cwd
  is no sign, as lanes run the test suite, which inits scratch roots, from their worktrees. The machine
  registry places no lane, as a lane may write it or redirect its config home, so a registry steward cannot
  read refuses only a command that reads it, and `init` reads it before it writes anything. The lookup reads
  the launch
  records alone: a lane may write the log and the cache, so an event or cache row of its own never makes the
  root a lane's or a lane's worktree the coordinator's, and an unreadable cache never changes a role. Of the
  inherited `ORCA_*` variables (a 2026-10-14 test found that Codex workers inherit them), only
  `ORCA_WORKTREE_ID` naming a lane worktree makes a process a lane: Orca sets it in each terminal, at the
  lane's worktree for a lane and at the root for the coordinator, and steward can set no other variable for
  an Orca lane (#76). This rule is the one source of who the caller is: the write gate, `doctor`, the lane a
  lane's own command acts for and the actor `note` records all take it from here, so a lane in its own
  worktree never writes an event as `root`, whatever its environment. Every command declares where it
  registers who runs it.
  A command that writes to the project is a coordinator command: it refuses, before it touches the project,
  unless this rule, worktree lookup included, says coordinator, and its refusal names a clean environment for
  a scratch project. When the rule says unknown, which a coordinator outside the root and an Orca lane under
  `local/` or outside the root both are, the refusal also says that a coordinator runs it at or below the
  root but outside its `local/`, and a lane from its worktree, never only the root, which would make that lane
  the coordinator. `init`, which names its own root, runs outside it too, but never in a lane.
  **Orca changes need positive evidence of the coordinator (#124).** A lane reaches the owner's Orca, whose
  CLI cannot undo a `repo add`, so `orca.call` runs an Orca command, other than a lane's own messages and
  mailbox reads, only with that evidence: the coordinator's Orca terminal at its root, as steward defines it
  elsewhere. `ORCA_WORKTREE_ID`, which Orca sets in each terminal, names a project root: it holds a
  `project.toml` in a repository of its own, so neither a lane worktree nor a worktree Orca made of the
  root's repository, whose `.git` is a file, counts. The Orca-terminal test above holds there, its
  multiplexer clause included: a new tmux, screen or zellij session gets its server's environment, not its
  client's, so a lane's session on a server the coordinator's terminal started carries no lane variable and
  the coordinator's `ORCA_*`, and no variable tells it from the coordinator. Only the coordinator's pull, a
  read of its own Run that changes nothing in Orca but that Run's read state, skips that clause: its mailbox
  and its id (`watch inbox`, `inbox drain`, doctor's `inbox`) and its workers (`watch lanes`), so a tmux
  started in the coordinator's terminal still pulls and watches its lanes (#81). Binding a Run is no pull, so
  `lane start` and doctor's `orca.run` refuse there, `lane start` before it names a lane. And the role
  rule says coordinator, so no variable names a lane and the physical cwd is at or below that root, outside
  its `local/`. Without it, the command refuses before the CLI runs and names why. The absence of a lane
  signal is never the evidence, so a lane that clears its variables (`env -u`), empties its environment
  (`env -i`) or runs from a scratch cwd changes nothing in Orca. `init` reads the same evidence before it calls Orca at
  all: it registers only the root the terminal is at, and for any other root it sets up the root and says in
  one line to run `steward init` in an Orca terminal there. A lane that sets `ORCA_WORKTREE_ID` to the root's
  and cds there would forge the evidence, but such a lane could as well run `orca-ide` itself, which no
  steward check can prevent: the guard stops accidents, and the rule that a lane never changes the owner's
  Orca covers the rest.
  A lane's own commands (`lane done|ask|heartbeat|escalate|check`, `note`, and the `lane supervise` a launch
  runs in the lane's environment) write only as a lane of the project that is not retired: the lane this rule
  names, or `lane supervise`'s argument, must have a launch record on this host that is not retired,
  never a lane only the log or the cache holds, so a scratch demo whose fake lane inherits `STEWARD_PROJECT`
  never writes to it. Without a lane, `note` records `root`, but never under `local/`: only a lane is there,
  so it refuses rather than credit that lane's note to the coordinator.
  A lane supervises only itself, and only the coordinator another lane of its project: role unknown is no
  coordinator for this, as for a write.
  Commands that only read (`doctor`, `now`, `log`, `view`, `lane list|show`, `expect list`, `blob cat`,
  `cache rebuild`; the cache is host-local and derived) stay open to every role, with `--project` from
  anywhere. So a lane whose environment still names its project, wherever its cwd is, never writes to it but
  as itself.
- **Backend:** the dispatch backend chosen below, and why.
- **Project root:** whether the root is the local git repository of §5 (`root.repo`): a repository of its
  own, not the working tree of a directory above it, with a commit, no remote, and a `.git` that no
  Syncthing folder may sync. A lane's `doctor` skips it, as it is the coordinator's and its fix, `steward
  init`, a lane may not run. When Orca answers, the coordinator's `doctor` checks whether Orca has the root
  as a repo (`orca.project`) and, in its Orca terminal at the root (§2), registers a missing one, as `init`
  does.
- **Orca repos:** when Orca answers, the coordinator's `doctor` checks whether it has each `src/<repo>` clone
  as an Orca repo; a missing one is registered (`orca-ide repo add --path`), as `steward init` and `lane
  start` do, and one Orca refuses warns.
- **Host id** (`host-id`): the coordinator's `doctor` names this host's id, making `local/host-id` when it is
  missing (§3), and warns about the old file beside the registry once every registered root has its own that
  reads as a host id, saying the owner may remove it; it names a root it cannot read, which keeps the old
  file.
- **Unfinished acks** (`lane.retire`): the coordinator's `doctor` warns about each lane whose done is
  acknowledged and which is not retired, with the step, `steward inbox drain` (§3, #825); none while an ack
  runs.
- **Agent leftovers** (`lane.tmp`): the coordinator's `doctor` warns about each lane this host retired, or
  stopped once a removal of steward's took its tree (`removing`), with its own folder or one of its agent's
  temporary directories still there, its sessions' scratchpads too (`lane retire`, #427, #589, #842), naming
  the one-line cleanup: `steward lane retire <lane>` again, which deletes them. A folder a retire was told to
  keep is named so, with what it takes and the one command that deletes it, `steward lane retire <lane>
  --drop-scratch` (#892). Such a stopped lane's missing tree is no `lane.worktree` failure: steward removed
  it, so no work is lost.
- **Lane folders** (`lane.folder`): the coordinator's `doctor` warns about each folder in `local/worktrees/`
  of no live lane, with what it takes on disk and the step that frees it (#687), a lane the log still calls
  running included, by steward's own liveness test, never the log (#694): never one a process works in or
  whose lane's lock is held, nor a link; a tree Orca moved aside is its lane's. A retire that keeps a tree
  says what it takes too, and what the lane's own folder does. The same line names what a lane left where no
  retire looks (#842, `doctorlanes.outside_folders`): each folder of this user's in `~/.cache`, `TMPDIR` or
  `/tmp` whose name carries, in any case, the id of a lane this host's record says is retired. Never one with
  the id of any other lane, a stopped one's too, as it may be resumed, nor one a process works in, any while
  the processes cannot be listed, or a link; one doctor cannot look at hides no other. Every size is counted
  for 5 seconds at most, and past that says `at least` (`filesystem.disk_use`). Doctor names no docker
  container or volume: the lane contract has a lane remove its own, and steward deletes none, as an unused
  volume may hold the only copy of something.
- **Left processes** (`lane.process`): the coordinator's `doctor` warns about each process of this user's whose
  working directory is, or was below, a deleted folder in `local/worktrees/` (#776) or a retired lane's own
  folder (`local/t/`), there or gone (#845), by PID, program, age and memory, never its arguments: the five
  largest by memory, then a count of the rest. None in a tree that is there, but a retired lane's, made
  again since, which only Linux tells, nor in the own folder of a lane that is not retired. Steward ends none
  and gives no step to, as it cannot tell whose one is: a finished lane's, a lost worktree's lane's, or the
  owner's.
- **Orca Run:** when the chosen backend is Orca and Orca answers, the Run bound to the coordinator's terminal
  (`run-current`): OK when one is bound, or when none is, since `lane start` then creates and binds one; FAIL
  when Orca cannot say, as `lane start` then refuses too. Binding a Run fixes none of those failures (and
  `run-create` would rebind a bound one), so each names its own fix: run steward from the coordinator's
  terminal when Orca refuses, wait for an Orca that does not answer, and for an answer steward cannot read,
  the contract error it is (the orca-ide release steward reads, or a steward that reads this one).

Each check prints `OK`, `WARN` or `FAIL`, and `doctor` exits 1 only when one fails. A missing or unreachable
Orca fails only when the caller's own commands use it (below); an unknown role, a `project.toml` key this
version does not know (a newer steward may have written it) and a root repository Orca cannot use warn, each
with its fix (`steward init <root>`, the remote's section to remove by hand, or the `.stignore` line).

**Two dispatch backends behind one interface.** `steward lane …` and the skills never call Orca directly.
They go through `DispatchBackend`, which has the operations `start`, `send` (steer a live lane), `report` and
`ask` (lane side), `reply`, `alive` and `stop`. The coordinator's inbox pulls what Orca lanes sent into the
log (below), so its deliveries and acknowledgements are steward events on both backends.

| | Orca backend | Plain backend |
| --- | --- | --- |
| Worktree | as plain; Orca shows it under the clone's Orca repo, and the agent is dispatched into it afterwards (`worker-start --worktree path:<p>`) | steward runs `git worktree add` under `<root>/local/worktrees/<lane>` (machine-local) |
| Agent | the Orca worker terminal | headless `claude -p` or `codex exec`, given the brief on stdin, run by a steward supervisor in a tmux session `steward-<lane>` on steward's own tmux server for the project, or as a background process with a log file when tmux is absent |
| Lane → coordinator (`done`, `ask`, `heartbeat`, `escalate`) | Orca orchestration messages | events in steward's own log; `steward lane ask` waits briefly for the matching `lane.reply` event, then returns a resumable ask id (below) |
| Coordinator → lane (`send`) | Orca terminal send or durable message | a `lane.message` event the lane reads at its next checkpoint (`steward lane check`); a headless agent cannot be interrupted, and one that has exited is relaunched to read it (below) |
| Liveness | Orca worker list | the supervisor's PID verified by its start time, plus the last heartbeat |

- **Selection.** `project.toml` sets `dispatch.backend = "auto" | "orca" | "plain"`. `auto` picks Orca when
  the coordinator runs in an Orca terminal at the project root (§2), and plain otherwise. The inbox pull
  follows the lanes, not the setting or the terminal: it reads Orca while a lane this host started on Orca is
  not retired, as that lane reports to the Run mailbox, which Orca nudges the coordinator for until a pull
  takes each message (#25), and it reads only the Run that lane recorded at its start, from its `task-create`.
  It also reads a Run whose lanes all retired while it is *kept* (`local/monitors/inbox.kept`): a Run is kept
  while it may hold a message no pull logged. A pull marks it whenever Orca hands it a batch, before it
  logs any, and the retire that ends the Run's last live lane marks it once that lane's agent is stopped;
  only a pull Orca hands none clears it, as a batch the pull holds, or was cut off from, stays with Orca
  under the pull's request for the next pull (below). Nothing else (an Orca error, a refusal, a wait `until`
  ended before Orca answered) changes the mark. That retire then pulls the Run itself, once the lane's lock
  is free, unless the inbox watcher runs, which pulls it next. So every message a lane sent before its
  retire is logged: one a pull read while that retire held the lane's lock, one a pull was cut off from, and
  one no pull read at all (#143). A settled lane's late report is logged as its event; the lane keeps its
  status and its first outcome, and the late report's outcome and summary are its outcome when it settled
  without one (#140). A kept Run this process cannot pull and no live lane records is named without lanes,
  with what the owner can do (`inbox.cannot_pull`, which picks it in one place, `_remedy`), so no message
  names a retired lane (#149). When Orca said this terminal coordinates it, and refused its pull all the
  same: a pull here, the inbox watcher's or, while none runs on this host, `steward inbox drain`'s, which
  logs what it holds once Orca gives it (#153). A lone Run is pulled without asking, and once that pull is
  refused (any Orca error refuses it), Orca is asked which Run this terminal coordinates, so a Run's remedy
  depends on whose it is, never on how many Runs there are. Otherwise (another terminal coordinates it, or
  Orca did not say which one does): drain in the terminal that coordinates it, while no inbox watcher runs
  on this host, which logs what it holds and clears the mark once Orca answers with no batch; or, once that
  terminal is closed, `steward inbox drain --drop <run>`, which clears the mark and loses what the Run may
  hold. The drop refuses only while this terminal coordinates that Run or Orca does not say which one it
  coordinates: nothing tells steward whether the terminal that coordinates it is still open, so a drop
  elsewhere while it is open loses a message a drain there would log, and the owner drops only once it is
  closed.
  When lanes recorded several (the coordinator moved terminals and got a new Run), it reads the one the
  caller's terminal coordinates (`run-current`) and names each other one with its live lanes, which that
  terminal cannot pull: those lanes' steward reports are events already, and only the messages they sent
  Orca directly wait there, named; their last retire keeps that Run, which stays named until a pull of it
  finds it empty or `--drop` (above). Orca gives a Run's mailbox only to that Run's coordinator terminal
  (`check --run`), and refuses any other caller before it reads anything, so a pull never reads
  another Run's or terminal's mailbox, whatever `ORCA_*` it inherited; from a tmux started in the coordinator's
  terminal it still pulls. A process that cannot pull says why (a watcher in its `NOPULL` line, below; a
  retire's or drain's stderr, as only while no inbox watcher runs do they pull), and so does `doctor`'s `inbox`
  line, which reads the caller's Run (`run-current`); `doctor` treats Orca as needed while such a lane is live
  (#55). `doctor` checks what the caller's own commands use. That line is the coordinator's alone (the role
  above), so a lane, a process under `local/` and one outside the root have none, even in the coordinator's
  terminal. A lane's `backend` line names the backend its launch record holds, never `dispatch.backend`, so its
  doctor needs Orca exactly when the lane started on it, and it has no `orca.run` line, as only `lane start`
  binds that Run (#86). Nor has a caller of unknown role, which starts no lane and pulls nothing, so it never
  needs Orca. A lane's doctor checks only that lane: Orca registrations and other lanes' worktrees are the
  coordinator's, and a lane retired or with no launch record here fails its `role` line with the write gate's
  refusal and needs no Orca (#89). Reachability never changes the choice: when the chosen backend does not
  answer, `lane start` refuses with the reason instead of falling back, so one slow probe cannot put a headless
  lane into an Orca run. A lane keeps the backend recorded on its `lane.started` event for its whole life.
- **Checkout before the agent, on both backends; setup is the lane's.** `lane start` prepares the worktree before any
  agent runs, the same way on both backends: a gate needs both `--pr N` and `--head <sha>` (it refuses
  without them), fetches `refs/pull/N/head`, refuses when it is not `<sha>`, and checks out exactly that SHA;
  an investigate with `--pr N` starts detached the same way, at whatever head `origin` has, so it holds no
  branch and starts beside the PR's author lane; any other lane with `--pr N` (an author's fix round, an
  accept) checks out that PR's head branch, so it pushes to the same PR
  without forcing (a kept worktree that still holds the branch makes the start refuse, naming that
  worktree). `--resume <lane>` resumes a fix round whose author stopped with unpushed commits (a paused
  round), or, with `--issue`, a lane that had no PR yet; one whose worktree is gone goes on from what it saved
  on GitHub (`save_work`, below); else, under that lane's lock, and from this host's launch record of it
  (never a local branch alone), it refuses a lane whose start has not launched its agent (that start launches under the same lock, so it
  never launches after this) or whose git directory on record is gone or no directory, stops the lane's agent as `lane retire` does (`--agent-stopped` when nothing
  on record names it), refuses a tree a lane made a link on the way to, before any git runs there, by the
  walk `lane retire` makes (below; `git status` would write the index and the checkout the tree and HEAD
  through it, #183) or a link inside its git directory where git can reach it, which a sandboxed lane writes
  (the checkout appends its reflog line to `logs/HEAD` through it), or a directory there it cannot list but
  git can search, which may hide one, refuses unless the lane is an author of the repo whose worktree is clean and at the
  tip of its branch, and detaches that worktree there. Whatever follows the stop, the lane is recorded
  stopped (`lane.stopped`, with why), so neither `lane send`, a relaunch nor `watch lanes` ever runs or
  judges it again beside the new lane, and its expectations are closed, as `lane retire` closes them. The new lane then checks the branch out at that tip, once it is the
  PR's branch and holds all of `origin`'s, and records `resumed_by` on the stopped lane's launch record once
  its agent started. No lane starts on the branch of another lane of this host that took work over and is
  neither retired nor resumed, while that one's git directory is there or not made yet: it may have
  started off its branch, as in a rebase, where git keeps no second lane off it; every other lane starts on
  its branch, and there git does. This is looked up under the lock each start's launch record is written
  under, so of two resumes at once one refuses, naming the other's lane. From then on the
  stopped lane's work is what neither a remote nor its branch, which the new
  lane holds, has, so a plain `lane retire` of it removes its worktree once its commits are on the branch,
  and `watch lanes` no longer counts them as its own. The branch is the one on `origin` whose tip is
  `refs/pull/N/head` (steward reads no GitHub API for it, and `ls-remote` fetches nothing); once the start has
  checked its name it is fetched, and a local branch of that name is fast-forwarded to it, or the start
  refuses when the local branch has commits `origin` lacks. A lane without `--pr` fetches the remote's
  default branch (or `--base`) and puts the worktree on a new `<branch>` (`--branch`, default the
  project's `[lanes] branch_prefix`, `steward/` unless set, and the lane id) at the fetched SHA, never at the
  local checkout's branch, which may be stale or on another branch. An existing `<branch>` is reused,
  fast-forwarded as a PR branch is, only while no worktree holds it, in any case, and `origin/<base>` has all
  its commits (an earlier lane kept it, holding nothing new); one holding other commits refuses the start.
  Before the lane id, the start refuses a `--branch` outside one allowlist, the prefix and lowercase letters
  and digits joined by `-`, `_` or `/`, a name that no object id and no shorthand ever has (a prefix is any such words ending in `/`, which `project.toml`'s load checks, so a branch's first
  word is always the project's; a redispatch keeps its parked lane's branch, whatever the prefix is now); a
  new lane branch the repo has no room for (a branch, local or `origin`'s, at one of its directories or below
  it, such as `steward`); a lane's branch (a PR's too) or base that git does not take as given; and a branch
  that is a base in any case. A refused start writes or moves no ref. Steward names a lane's branch as
  `refs/heads/<branch>` and `refs/remotes/origin/<branch>`, or where git reads only a branch name, so a tag
  or ref of the same short name, git's own such as `refs/bisect/<x>` or a tool's such as GitHub's
  `refs/pull/<x>`, or a file git writes in `.git` such as `info/refs`, never moves it, and no first word of a prefix is refused. A gate fetches the PR's head by
  its SHA into no ref, so steward keeps no ref of its own among `origin`'s branches. An existing branch
  moves only by compare-and-swap from the tip the start checked, and an absent one
  is made by the checkout with `-b`, which git refuses once it exists, so neither backend ever resets a
  branch. Both backends check out with `git worktree add` under `<root>/local/worktrees/<lane>` (#61). Then
  the agent starts there. Steward runs no `setup`: the preamble tells the lane to run the repo's `setup`
  first, in its own session, with its own environment and under its own sandbox, so a build file a lane wrote
  (on a fix round's or a resume's branch) runs with nothing of the coordinator's the lane lacks (#141). The
  start writes it to `setup.sh` in the lane's scratch folder, and the preamble gives every lane the finished
  command, `sh -c "$(cat <path>)"`, its path quoted by `shlex.quote`, to run from the worktree, and quotes the
  setup exactly, between fences longer than any run of backticks it holds: Codex refuses a forced `rm` it reads
  in a command (below), but not one in a file, and the script finds its own folder as under `steward resume`,
  which runs it by `sh -c` too. A Claude lane runs it as the owner's user, as any of its commands. A plain
  backend's Codex lane runs it in Codex's sandbox, which writes the worktree and, of the repo's git directory,
  only what `git_dirs` names (its objects, refs, reflogs and LFS store, so `git lfs pull` works, and the
  lane's own git directory), and which the
  preamble names to that lane: there a setup that writes the repo's shared `config` (`git submodule update
  --init`; a setup checks out the submodules it needs without it, below) or under HOME (a package manager's
  store or cache, as pnpm's or npm's) fails, so such a repo points its store at a path in the worktree that it
  ignores, as steward's own setup's `.venv` is. A setup that fails is the lane's `lane done --outcome
  failed`, and a gate whose setup changed a tracked file or moved `HEAD` reports it so (`steward-gate` step 1), since its tree would no longer be `<sha>`. Under Orca
  the agent is dispatched into the worktree afterwards (`worker-start --worktree path:<p>`), so Orca never
  starts an agent on an unchecked tree; there is no `worktree create`, whose worktree Orca places in its own
  workspace directory, outside the root. The order under Orca: the fetch and every checkout refusal first (so
  a gate whose head moved never creates a worktree), then the clone's registration (`repo add` when Orca
  lacks it, then `repo set --external-worktree-visibility show`, as a new Orca repo hides worktrees it did not
  make), `git worktree add`, a wait until Orca has discovered the worktree (`worktree
  show`; orca-ide 1.4.223 rescans a repo's worktrees only every 30 s and refuses `worker-start` on one it has
  not found), its label in Orca's sidebar, the agent's launch and its prompt wait, and only then `task-create` and `worker-start`.
  `task-create` needs a Run bound to the coordinator's terminal, so the start reads it (`run-current`) before
  it makes the lane id, so a Run refusal makes nothing, and, when none is, creates and binds one (`run-create`,
  as steward creates Orca projects on demand) only once the agent sits at its prompt, right before
  `task-create`: no command of Orca's unbinds a Run (orca-ide 1.4.305), so a start refused before then leaves
  none bound (#580), and a failure from there to `worker-start`, Orca's or not, closes the agent's terminal
  and refuses as any other. Nor does any remove a task, so such a refusal names what it leaves in Orca: each
  task it made, failed, or not, when Orca refuses that while the worker it typed the brief to is unsettled,
  and the Run, which stays bound when this start bound it, for the next start to dispatch into (#582). Every
  task is failed in one place, on every exit from the start, steward's own errors and interrupts included,
  and only once the dispatch of a worker the start started is on record, so nothing past `worker-start`
  leaves a running worker no record names; a dispatch steward cannot record, a started worker's or a refused
  one's that Orca would not stop, the refusal names instead. An Orca call fails with an Orca error alone, steward's own error
  as it reads the coordinator's evidence too, so each cleanup's one handler catches it. A
  `run-create` or `task-create` whose answer steward could not read (none in time, unreadable, a field
  missing) may have made its object all the same: the Run bound once `run-create` failed is the one it bound,
  and the refusal says Orca may hold a task, or a Run when steward cannot read the bound one either, that it
  could not name. A bound Run is reused, since `run-create` always makes a new Run and rebinds, which would strand the running
  lanes' messages in the old one. That check and create, like `repo list` and `repo add`, run under one
  host-wide lock, since Orca refuses neither duplicate (orca-ide 1.4.223): two starts at once bind one Run
  and add a repo once.
- **A lane's label in Orca's sidebar** (#612). Orca names a worktree by its branch, or by its repo when it has
  none. A lane on a new branch is linked to its issue, whose title Orca then shows, also once the lane's PR is
  open; one on a PR's branch is left alone, as Orca finds the PR and shows its title; and a gate or an
  investigate on a PR, which has no branch, is linked to its PR and named `<kind> PR #<N>`. The start sets it once,
  so a name the owner gives later stays, and what Orca refuses costs the label alone. No lane is put below the coordinator: Orca lists a
  worktree with a parent under the parent's project, so the lane would leave its repo's heading.
- **The agent's input holds no control character.** Before it calls Orca or tmux, changes anything or stops
  a resumed lane, and before it names a lane, so nothing is recorded, `lane start` refuses in one line a
  brief, a rule snippet, or of what the preamble names the repo's setup, the project root, the base or the
  branch, that holds a control character other than a tab or a line break, LF or CRLF (`log.controls`:
  Unicode Cc and Cf, so a C0, a lone CR among them, a C1, a bidi control or a zero-width mark, a lone
  surrogate, or a line or paragraph separator): Orca's
  `worker-start` failed on a raw U+202E with only `outcome_unknown` (#193). The rest of the preamble steward
  makes or config's patterns bound. CI's scan of tracked text files, the lane contract among them, reads the
  same class.
- **Nothing a start makes is orphaned, and no lane's branch is deleted.** Once the fetch passes, the start
  writes the lane's launch record (below) before it makes anything, and adds the worktree to it as it is made.
  Every refusal from then on, before `lane.started` or after it, and every `lane retire`, end in one cleanup
  that reads that record: it removes the worktree (through Orca's `worktree rm` under Orca while steward counts
  its git directory as a worktree's, its directory gone too, which also drops Orca's record of it; with
  steward's own deletion for one Orca has not discovered or steward counts as no worktree's) and returns what
  is still there. It removes the lane's own tree and nothing else: no repository-wide prune, so another lane's
  tree and the owner's keep their git directories and the commits only their HEADs hold, their directories
  gone too. Steward's rule, not git's, counts a git directory as a worktree's only while it holds both its
  HEAD, without which git cannot read it, and its `gitdir`, without which git neither lists it nor keeps it
  (#275). Once Orca's own `git worktree remove` finds no such tree, Orca prunes every tree of the repo whose
  directory is gone, so steward never deletes while Orca's removal may still run (#118): orca-ide 1.4.269
  on answers `worktree rm` only once that removal ended, and steward deletes what is left only after Orca
  answered that it removed the tree (1.4.305 so answers one whose `.git` the lane deleted, all in it left),
  has no record of it, or ended a removal git refused (`Failed to force delete worktree at …`, as for a file
  it cannot delete, Orca keeping its record of the tree), and names whatever neither deletion took. A `.git`
  the lane redirected or made a link, which 1.4.322 refuses at every retry before it ends the tree's
  terminals, steward first puts back as git made it, so Orca ends them, removes the tree and drops its record
  (#841): it writes the file in the lane's git directory and renames it over the changed one, so a retire cut
  off at any step leaves the tree its `.git`, by which the next one checks it for work. Orca-ide 1.4.305 deletes a tree
  whose `.git` git's removal left (a read-only top level) by moving it aside to `.orca-trash-<uuid>` first, and leaves there what it cannot
  delete, also after steward stopped waiting for it, and so while a later retire deletes. Each time
  steward's deletion finds nothing at the tree's path, steward moves a directory of Orca's names
  (`.orca-trash-<uuid>`, `<name>-orca-restored-<uuid>`) with the device and inode the start recorded for
  the tree back to that path and deletes again, and a retire ends only once a look at the path after that
  search finds nothing either, as Orca may move the tree back there; so its deletion deletes the tree and
  names what is left, or steward names where the tree is when it cannot move it, and never moves another
  tree's (#574). Any other answer
  keeps the tree and names it with the step: a `worktree rm` that gave no answer in time, as Orca may still
  remove it, is retried once Orca is done (#71); an answer that Orca still removes it in the background
  (`removing`, as an Orca before 1.4.269 answers at once), which steward does not read, names the Orca it
  reads; 1.4.305's answer that it kept the tree as git lists a checkout at its path, or it could not ask git
  (`replacementCheckoutAtPath`, exit 1), and any other failure, what to clear. A tree git keeps locked (`git worktree lock`) is removed by
  neither backend, also when it was locked only while Orca was removing it, and the refusal names the lock. A retire holds the lane's lock while Orca's `worktree rm`
  runs, up to `orca.CALL_TIMEOUT`, which no watcher refuses on: `watch lanes`
  leaves the lane to a later tick and the inbox watcher holds its batch (below, #127). The
  lane's branch is kept, and named in the receipt, on every path: it holds either nothing the base lacks,
  which a later start on that `--branch` reuses, or the lane's work. Steward deletes no branch, and since
  Orca's `worktree rm` deleted the branch checked out in the worktree once it could tell it was merged
  (orca-ide 1.4.223; 1.4.305 keeps it unless asked), the worktree's HEAD is detached first; a worktree git cannot detach (a stale
  `index.lock`) is never removed through Orca, but kept and
  named, as a dirty one is. A failed `worker-start`
  also marks its task failed (`task-update --status failed --result cancelled`; orca-ide 1.4.305 refuses it,
  `task_not_startable`, while the task's worker is not settled, as after a `stop_unknown`, and the task
  stays as it is), after stopping the dispatch a
  not-ready (or unreadable ready) answer names (`worker-stop`) and closing its agent terminal
  (`worker-release`), which Orca keeps even for a failed start (verified on orca-ide 1.4.223, 2026-10-16: a
  readiness timeout answers `ok: true`, `state: failed`, exit 1, with the dispatch and a `worker-release`
  recovery hint). When Orca answers that `worker-stop` `dispatch_not_found` (it restarted, or forgot the
  dispatch), or the release `dispatch_inactive` (a stop it could not confirm, `stop_unknown`, #544), no
  worker of it is left to release, so the start closes the agent terminal its answer named as
  a retire does: only while Orca shows it at the lane's worktree, and goes on once Orca shows it gone; a
  terminal it cannot close, or none its answer named, keeps the worktree for `lane retire --agent-stopped`
  (#305). A start whose agent did not become ready within `--timeout-ms`, as under heavy load (#461), is
  tried once more: one Orca fails at its agent-readiness stage (`state: failed`, `failedStage:
  agent_readiness`), as orca-ide 1.4.269 answered it, or answers still `starting` (`stage: awaiting_agent`),
  as 1.4.305 does, waiting on to type the brief once the agent is ready, which the cleanup's `worker-stop`
  ends only when it answers `stopped`; any other answer (`stop_unknown` once Orca typed the brief) leaves
  a worker that may run, refused as above for `lane retire`, never started twice (#574). It is tried once more
  5 s (`RESTART_WAIT`) after that cleanup, and only when it left nothing running: a fresh `task-create`
  and `worker-start` in the same worktree. orca-ide 1.4.256 fails such a start's dispatch, worker and
  task itself and keeps only its agent terminal (`residualResources`, closed by `worker-release`), so
  what is left of the first attempt is its failed task and dispatch in the Run's history. A second such
  failure, and any other failure, refuses as above, in Orca's words. So a refused start leaves no
  worktree, task, running worker or terminal behind, and it retires itself (`lane.retired`) once that
  removal is confirmed. The start holds the lane's lock from before
  its launch record exists to its launch and its `worker_done` expectation, or its refusal, so a `lane
  retire` meanwhile waits for it. So which lanes live on the host, of every project registered there, is read
  without any log (`lanelive.on_host`): one not retired whose supervisor runs, in whose worktree a process
  works, or whose lock is held, as while it starts; what steward cannot read counts as live. A command that waits for a lane's lock refuses after 60 s, in one line naming the lane,
  as Orca's discovery and readiness may take longer, so the coordinator never hangs on a start; it says it waits only when its stderr is
  a terminal, so a wait that gets the lock wakes no Monitor and adds nothing to a refusal. A retire records
  `retired` on the launch record before it appends `lane.retired`; when that append fails, the next `lane
  retire` appends it, with the receipt the record holds, unless the log holds a `lane.retired` of `root`'s,
  in whatever form an older steward wrote it; one the lane wrote does not count. When Orca's `worktree
  rm` gives no answer, or fails other than by having no record of the tree or by ending a removal git
  refused, steward deletes none of the worktree, which stays registered in Orca, though Orca's removal may
  have taken part of it; after those two answers steward deletes what is left (above). What steward deletes
  of a lane's tree and the git directory its launch record names it deletes itself, never through git, which
  deletes by name: on Linux and on macOS 11 or later that deletion never follows a link and deletes nothing
  that was not in that tree or git directory (#214). A
  file a lane left at either path, a FIFO too, it deletes as the rest; a link it finds there it names and
  never deletes, though one swapped in between its look and its unlink it may delete, the link alone (#275).
  Nor does it delete anything while the system's list of mounts has one at or below it, a bind mount too, or
  cannot be read (`filesystem.mounted`, #842): before it looks at the tree or asks Orca, whose git deletes
  what a mount holds, a retire then keeps all of the lane and names the mount, a network mount that died too,
  and one finishes once it is gone. One made after that look is not seen. Nor is a size counted there. The
  step that has a hand delete a lane's leftover folder says to unmount what is mounted there first
  (`lanetree.removal`). It opens no directory above the two to read, so one the user may search but not read,
  as a shared /srv or a /home of mode 0711, is no obstacle, save on macOS, which has no `O_PATH` and opens the
  parent of each (`local/worktrees`, git's `worktrees`) to read. The refusal names whatever of the two a
  removal leaves, one cause at a time, a link that keeps it first, with the remedy that clears it (its event's
  reason); a link a process the lane left swaps in during the removal is never followed either, but may go
  unnamed. A plain `lane retire`, which the launch record lets act even on a start refused before
  `lane.started`, removes what is left once that is cleared; a retire that cannot remove it all stops the lane
  (`lane.stopped`, naming what is left), so `watch lanes` never takes the lane its owner stopped for dead.
  Once the tree is gone, the same removal deletes the lane's own folder, where the root is now, and its agent's
  temporary directories, all of which its launch record names (`tmp`), and nothing else, as nothing of
  steward's lives outside the root
  (#427; 547 retired lanes' held about 610,000 inodes of a shared /tmp); a retire that keeps the lane keeps
  them, and names the folder and what it takes. One that deletes the folder names it with what it took, counted
  for a second at most once the agent is stopped, from 1 MiB on, or whatever it took when told to drop it
  (#892). `--keep-scratch` leaves the folder alone, for a lane that goes on with the work: the launch record
  says so before anything is stopped (`keep_scratch`), and no ack, park or plain `lane retire` deletes it
  then, in whatever state the lane is, but says that it is kept, with the one command that deletes it: `lane
  retire --drop-scratch`, which takes the mark off and then retires as without it. Where the folder is gone,
  or the lane has none here, `--keep-scratch` refuses, and so it does for a lane on another machine, as home
  would never name a folder kept there. `--drop-scratch` refuses, before it does anything, on a machine with no
  launch record of the lane, its home or one the project was handed to, and says to run it on the machine that
  ran the lane. What home passes on of a retire there that names the folder starts with that machine's name.
  Every lane, on either backend, Claude or Codex, gets the folder at its
  start, made anew,
  `<root>/local/t/<the lane id's last 8 characters>/` (`agenttmp.own_tmp`, #842), for all it makes outside its
  worktree; its brief names it (`Scratch`), and a start that cannot make it refuses, as where a lane put a
  link at that name; the start follows none below `local/` (`safefiles.real`). It is the agent's
  `CLAUDE_CODE_TMPDIR` and `TMPDIR` too (`agenttmp.own_env`), so what its
  commands write to a temporary directory lands there by itself: a plain lane's by its spawn, and an Orca
  lane's by `steward launch`, which execs its agent, as Orca's `worker-start` passes no environment. With them
  goes `GIT_CEILING_DIRECTORIES`, `local/`, so a git there, in no repository, never finds the root's. A command
  that names a path of its own, `/tmp/x` or `~/.cache`, or a tool with a cache of its own, goes there only as
  the contract asks. It is their temporary directory where its path is at most 58 bytes (`agenttmp.TMP_MOST`),
  47 at a 30-byte root: so the longest socket path found under a `TMPDIR` fits macOS's 104-byte AF_UNIX path
  with its NUL (Linux's is 108). Each socket maker found, with the bytes it binds past the directory:
  Chromium's ProcessSingleton, `/org.chromium.Chromium.XXXXXX/SingletonSocket`, 45, where a longer path aborts
  Playwright's and Puppeteer's full Chromium (`Socket path too long`, build 1248: a 62-byte `TMPDIR` works, 63
  aborts); Claude Code 2.1.316's sandbox, `/claude-socks-<16 hex>.sock`, 35; Python's multiprocessing,
  `/pymp-XXXXXXXX/listener-XXXXXXXX`, 32; tmux and ssh-agent bind elsewhere (`local/tmux/`, `~/.ssh/agent/`).
  Where it is longer, the lane has the folder by name alone, a Codex sandbox's grant too, and the agent keeps
  what it takes from its environment, Claude's own directory for the tree (below), Codex's none. Either way, a
  plain lane's first spawn records what its agent's temporary roots are (`tmp_env`): `CLAUDE_CODE_TMPDIR`,
  `TMPDIR`, `TMP` and `TEMP`, each set or unset, as its own folder or the spawning environment gives them, and
  adds to the record's `tmp` what they lead to outside that folder; every run of the agent, the start's and
  each relaunch's (`lane send` or `reply`, `watch lanes`, the supervisor's own resume), gets exactly those,
  whatever the relauncher's environment, so the record says what the agent got. A relaunch of a record from
  before #427, which has none, records them as its first spawn.
  Claude Code 2.1.316 ignores both names in a project's settings. An Orca lane's start also records Claude
  Code's own directory for the tree, outside the root, under each temp root the Orca app's environment may
  give, which its agent uses at a root too deep; a retire or `doctor` derives a record's that names none, from
  before #427, by its backend's rule, a plain lane's from its own environment (`agenttmp.agent_tmp`):
  `<root>/claude-<uid>/<slug>/`, its root `CLAUDE_CODE_TMPDIR` where the environment has it, else for an Orca
  lane on macOS the per-user directory launchd gives every app as `TMPDIR`, by
  `confstr(_CS_DARWIN_USER_TEMP_DIR)`, under `/var/folders`, which no `TMPDIR` changes, and otherwise
  `os.tmpdir()`'s `TMPDIR`, `TMP`, `TEMP` or `/tmp` from the environment, but for an Orca lane under Claude
  Code's sandbox (`SANDBOX_RUNTIME`), whose `TMPDIR` for every command is its own (`/tmp/claude`) and the app's
  cannot be known, each of `TMP`, `TEMP` and `/tmp`, under each of which a retire deletes that slug alone;
  each resolved; its slug the tree's real path, the agent's cwd, with each UTF-16 unit but an ASCII letter or
  digit a `-`, cut past 200 units to its first 200, a `-` and the path's 32-bit Java-style hash in base 36.
  Claude Code 2.1.346 still makes that directory, with one `<session id>/` in it per session, but keeps an
  interactive session's scratchpad beside it, in `<root>/claude-<uid>/s/<12 digits>/`, a name that shows no
  tree (#589): the first 8 bytes of the SHA-256 of the session id, as a big-endian number, modulo 10^12. Its
  JavaScript ships compiled, so the rule was read from a host's directories, each matched to its session's
  transcript, not from its source. A retire deletes those too (`agenttmp.scratchpads`), for each session, by a
  UUID, that the tree's slug names: in the slug's own directory, or in Claude's transcripts
  (`projects/<slug>/` in its config directory, by the retire's environment), which outlive it, so `doctor`
  finds what an earlier retire left. A session another slug names too, in either place, may be someone else's,
  and a scratchpad no session of the lane's accounts for has no owner steward can tell: both are kept. They
  go before the slug's own directory, which may be all that names them. A retire deletes on proof alone: while
  steward cannot tell whose a scratchpad is, it deletes neither, says why, and a retire again tries again.
  That is so when a look fails, but for the slug's own directory, whose owner's bits the retire first gives
  back; and, only for a scratchpad whose session steward found, by the slug's own directory or by a transcript
  in `projects/<slug>/`, when there is no `projects/` (so only the slug's own directory can have named it),
  which Claude must have written, so the config directory is not the agent's, and while `CLAUDE_CONFIG_DIR` and
  `CLAUDE_CODE_PROJECT_DIR_NAME` are both set, as Claude then keeps every tree's transcripts in one folder. A
  scratchpad that only a transcript names is not found, and not reported, from a config directory that lacks
  that transcript, or from that one folder. A config directory that is not the agent's but has a `projects/`
  is not noticed, and can let another session's scratchpad be deleted, when the slug's own directory names that
  session and no other slug steward finds does. Left behind, by choice, is the
  same version's `bash-edit-diff/`, its Bash tool's diffs, named by another hash of the session id: 17 to 35
  inodes and 14 to 82 KB a session, over 14 sessions.
  Codex 0.166.0 keeps none of its own; a Codex Orca lane's `CODEX_HOME` in the root is on its record
  as its agent's own directory too (§7 item 4). The deletion
  is the tree's, never through a link, and gives the owner's bits back on each directory in it first, so a
  subtree at mode 000 goes too (a link swapped in between the look at one it cannot open and its chmod gets
  the owner's bits added to what it leads to, never anything deleted). What it cannot delete keeps the lane
  stopped as above, its refusal naming the cause, a link there or above it as a link, and the first entry
  left; `doctor` names it (`lane.tmp`), and a retire again deletes it. A
  git directory steward counts as no worktree's is neither detached nor handed to Orca, but left to
  steward's deletion alone. A later retire does not check again what a removal of steward's left once it took
  the tree's git link, whatever is at the tree's path without that link or a git directory steward counts as
  no worktree's, while the launch record holds that removal's receipt (`removing`, which only a retire whose
  checks found the tree clean and pushed, or a refused start before any agent ran there, first writes, and a
  removal that leaves the link whole clears). Anything else with a git directory is checked again, launched
  or not, so work its owner added since is kept, and whatever is at the tree's path without its link, or
  with none on record, is refused without that receipt, since only the receipt says it holds no work.
  Steward looks first, before anything is removed (`followed`): a link a lane made at or on the
  way to the tree or its git directory, or in that git directory where git can reach it, which a sandboxed
  lane writes, keeps all of both, and the refusal names it, or what keeps steward from telling, and says
  only what steward itself does: it deletes nothing through a link it found, and touches nothing through
  one a directory may hide. It names no follower, since which one would run differs by backend and state,
  nor what stays, as Orca's removal by name may have deleted through the link already (#269, #277). Orca's
  removal, and the gits steward runs in the tree before any removal, would each follow one on the way out of
  the repository and the tree, into another repository too (#176), and the Orca removal first detaches the tree from its branch, and that
  checkout, or `update-ref` once the tree's directory is gone, appends its reflog line to `logs/HEAD`
  through one inside (#183). No git of steward's runs in a lane's tree while any of these links is
  there, on either backend, whatever command runs it: the check is made where every such git runs
  (`lane_git`); retire, resume and the removal make it first too, so their refusal names the link and its
  remedy. Nor does any git of steward's in `src/<repo>` or against its own common directory
  (`local/git/<repo>`), which every git of steward's on the repo runs against: the start's fetch, `update-ref`
  and `worktree add -b`, and Orca's `worktree rm` (#187, #194). Before
  each, steward refuses a link at `local/git`, `local/git/<repo>` or `src/<repo>/.git`, a `.git` it cannot read
  as git does (a `gitdir:` or `commondir` that is empty or over 4,096 bytes), one of its links in
  `local/git/<repo>` leading elsewhere than into the common directory that
  `src/<repo>/.git` leads to (a `.git` file by its `gitdir:` and that directory's `commondir`), so neither is
  judged by the other alone, and a link on the way to that directory's `config`, what steward's links lead
  to, or the reflog of a ref the git writes, through which git would append its line out of the repository; a
  link anywhere in what every git of steward's reads and a sandboxed lane writes, the loose refs below `refs`, the
  tables in `reftable` and the loose objects, packs and indexes below `objects`, such as a ref linked to
  /dev/zero that a tree's HEAD names, which git would read to its end (#216), or a symbolic ref git itself
  made a link (`core.preferSymlinkRefs`, which git deprecates), as a lane may plant one, and an
  `objects/info/alternates` file, which would lead it into other object stores, with the remedy in words:
  check that no lane of the repo is live and that `objects` and `objects/info` are no links, then, whoever
  made it, copy every object it borrows in, as a full repack does, before deleting the file, or the
  repository is left without them: once any git, a lane's too, wrote there while the file named the other
  stores, it needs objects only they hold;
  and, before a fetch, `worktree list`, `worktree add` and Orca's
  `worktree rm`, which read every tree's registration (its HEAD, gitdir, rebase and bisect state), a link in
  any registration, or a `commondir` there that leads, as git reads it (trailing line ends dropped, relative
  to the registration or absolute, as a libgit2 tool writes it), elsewhere than to the common directory or
  through a link, in whose refs that tree's HEAD would resolve, each walked within the bounds below
  (`linkcheck.planted`). What is no directory in `worktrees`, such as a `.DS_Store`, git ignores, and so does
  steward. A registration's `gitdir` git only looks up, never opens or lists; and a retire refuses once `src/<repo>` leads elsewhere than at the lane's start,
  through an owner's link there a lane re-pointed (`source` on the launch record). Each path read from a link
  or a `.git` is marked as not steward's. Once none of steward's links leads where `.git` does, as when the
  owner moved the repository, every start and every git of steward's on its lanes refuses with the remedy in
  words: check that no lane of the repo is live and that no directory above `local/git/<repo>`, from / down,
  is a link, then delete `local/git/<repo>` with all it holds, a link there alone, never what it leads to,
  which the next start makes again. Only a live lane blocks that: the directory holds steward's config and
  links alone, no lane's work, so a stopped, exited, done, failed or parked lane loses nothing by its
  deletion, and its retire, which this refusal stops too, then counts its tree's work, or names what it
  cannot count and keeps the tree. That steward checks these paths and then runs git, in two steps, a live
  lane may race (#214). Neither check (`planted`, `followed`) raises, on any input and any Python: each one's
  body is one boundary, so whatever it raises, from any helper (a NUL byte in a path, a chain of links Python
  3.11's `realpath` recurses through, a launch record's short path), is that check's one line of refusal,
  naming the exception's class and message as not steward's, in the start, retire, resume and watcher alike;
  only an interrupt or an exit passes through.
  The check reads at most 10,000 entries of the git directory, and no path more than 4,096 characters
  below it (#197), and at most 100,000 of each of `refs`, `reftable` and `objects`, one per loose ref and
  loose object, of which a repository nobody packs holds some thousands (6 ms for 5,000 at a load average of
  15): past any, it refuses, naming the bound. The store's bound counts every entry, as each costs the walk
  the same and any may be a link git follows, and a repository steward alone uses reaches it, since steward
  turns git's maintenance off; its refusal says so, with the remedy in words: once no lane of the repo is
  live, check that nothing below `refs`, `reftable` and `objects` is a link, then pack the loose objects and
  refs, which brings all git made there back under the bound. The depth bound's refusal, of any walk, says
  that git makes and opens no path that long, so once no lane is live, deleting what lies that deep loses
  nothing git reads. Each directory costs the check the same however
  deep it lies, as it is opened, or searched when it cannot be, in the one above it, never by its path, so a
  lane that fills its git directory costs a check 130 ms in the worst run measured (41 to 127 ms at a load
  average of 8.5 on 16 cores, for 8,000 directories nobody can open at the bottom of a 1,900-level chain, and
  for 10,000 side by side), and `watch lanes` prints that refusal once and goes on to the others. The removal
  has no such bound: it deletes a tree however deep, as `rm -rf` does. Steward trusts what the owner set up
  and checks only what a lane could change since its start: the launch record
  holds the tree's real path and its git directory's, as they were before any agent ran, so an owner's link
  at the root, `local/`, `src/<repo>` or its git directory (`--separate-git-dir`), there then, is on neither.
  A link at either, or at any directory above either, looked for a component at a time from /
  down, is a lane's, and so is a tree path that now leads elsewhere than its real one, through an owner's
  link re-pointed. A record an older steward wrote holds no real path for the tree: its `local/` is taken as
  it resolves at the retire, an owner's link there or above it trusted, and `local/worktrees` and the tree
  itself are checked. Steward checks before it reads anything there: retire checks neither work there (git's
  status may write that index) nor a lock git keeps there.
  Each refusal names every tree
  left, whether its git link is whole (the owner clears what Orca or git names, then retires the lane) or
  gone (or never recorded: the owner makes what is left deletable, then retires the lane).
  No git steward runs looks above the directory it names (`GIT_CEILING_DIRECTORIES`), so none reaches the
  root's repository from such a tree. A start killed
  before `lane.started` (in its checkout, say) logs nothing, so `steward now` lists the launch records with neither
  `lane.started` nor a retirement as unfinished starts, for `lane retire`. A refused start removes the
  worktree it made unchecked only while no agent was ever launched there, since only its checkout is there;
  `lane retire` removes a worktree only once the owner's checks find it clean and pushed, launched or not,
  its directory gone too, save what the receipt above covers and what has no git directory: the checks read
  through the launch record's git directory, whatever is left of it, whose HEAD, index and `modules` the
  removal would delete, its index's staged changes standing for the uncommitted ones a gone directory took
  with it, and what they cannot read counts as work (#275). Of a start killed before it recorded that git
  directory, whose registration holds the branch, a retire first records the one git made, only while its
  `gitdir` names the lane's tree, and lifts git's own lock there, never the owner's, so the same checks run
  (#608): one killed before its checkout, with no index and at most a `.git` in the tree, holds no work, while
  one killed during it is kept and named, as its missing files read as changes. A tree or a lock steward
  cannot read is never taken for untouched or git's own. With no index there, the refusal of work never says
  to commit it, which would delete every file not checked out from the branch: only the step by hand.
  A directory in the tree the owner cannot read and
  search, of which `git status` only warns, listing nothing in it, refuses a retire or a resume before
  anything is removed or handed over, found by a walk that follows no link: the refusal names it, and its
  step makes it and all in it readable and writable by the owner, each directory searchable too, after which
  the checks see what it holds (#310). Nor does git list what is in a directory it cannot open for a reason no
  chmod clears, a relative path past PATH_MAX or a chain deeper than its open files reach, of which it only
  warns: so whatever `git status` warns of as it reads the tree refuses too, before any other check can answer
  (a staged change would send the owner to the step that deletes the tree), quoted whole in git's words. Its
  step only says to clear what git says, making a part readable or moving what is needed out of one too deep
  and deleting that by hand, and names no path: git's words are free text a lane's names can make say
  anything, so steward reads no path to delete out of them. Both refusals say steward's cause and whole step
  first, and only then, behind a fixed marker (`The directory:`, `Git said:`), the path or git's words, so a
  name a lane chose cannot read as a step of steward's. A tree whose directory is gone hides nothing, so a
  warning while its index is read refuses nothing. Every refusal a permission bit causes on a retire or a
  resume takes that form (#104): in the tree, its git directory, the shared store's refs, reftable and
  objects (walked after the lane's agent is stopped, and on a resume before its first git too), and the
  registrations a retire's removal reads. Its step gives the owner's bits back on a directory steward names,
  which keeps the lane, and only then, behind `The directory:` or `The file:`, comes the path. A start takes
  that form too once one of its gits exits non-zero (#313), on what of the shared store they read and write,
  the reflogs in `logs` with it, and git's words follow the path (`Git said:`), so the owner sees both:
  walked only after a git's failure, so a start whose gits succeed pays nothing and a refusal of steward's
  own stands as it is, and the retry after the chmod starts. Any step the start adds (what a refused start
  leaves for `lane retire`) comes before the marker. Every refusal that quotes git takes that form too
  (#320): steward's words of the git that failed (`git <command> failed`), then the steps, the start's and
  what a removal left, and git's words last, behind `Git said:`. A command that names a branch or another
  name a lane or origin chose is named by its words before its first option, and quoted whole only behind
  `The command:`, since git takes a branch with U+00A0 for its spaces, which reads as a step. So does every
  link check's (#318): a path a lane's names chose, a path read from what a lane writes, or where a lane's
  link leads, comes only after the whole step, behind `The link:`, `The directory:`, `The file:` or `It
  leads to:`. A refusal with no step takes the same form (#326): a branch, a case twin, a worktree path that
  `worktree list` reads from a registration a lane writes, comes only after steward's whole cause, behind
  `The branch:`, `The worktree:`, `It opens:` and their like, so it cannot read as the refusal's only step.
  So do the stop's and the start's refusals that quote Orca or tmux (#322): the Orca call that failed, or
  the tmux command, in steward's words, then the steps, and Orca's or tmux's words last, behind `Orca
  said:` or `Tmux said:`, with the dispatch, terminal and path Orca named behind `The dispatch:`, `The
  terminal:` and `It runs at:`. So do doctor's lines and the inbox's (#356): Orca's words last, behind `Orca
  said:`, the Run Orca says this terminal coordinates behind `The Run it coordinates:`, a remote's name git
  read behind `The remote:`, and the system's error at a lock under `local/` behind `The system said:`,
  after steward's cause and, for a permission bit, the owner's bits back on `local/`. A permission bit is
  EACCES alone: every refusal that answers an error with the owner's bits back, or with a path to make
  readable by them, decides so by `refusals.restorable` (#440). No bit of theirs clears EPERM, which a
  sandbox, a file's flags or macOS privacy controls raise, nor any other errno, so each keeps the system's
  words with no such step. A look decides the others: a mode the owner's bits lack, or a directory another
  user owns, whose `chown` clears its EPERM too; a step after git's warning reads no errno. The words come
  marked from where they arise: an Orca call's error holds the system's behind `The system said:` and
  what `ORCA_*` say behind `Why:` or `Its name:`, a held batch's dispatch id, which its worker chose, sits
  behind `The dispatch:`. Every lock steward takes or probes, under `local/` or beside the registry,
  goes through `locks.locked` or `locks.held`, each of which requires steward's cause, so each refuses in
  that one form, and so does the cache's directory (`cache.Unreachable`); what an Orca call's `until`, a
  check of steward's own, raises passes as it is, for that check's own form.
  What counts as work is the same for every tree: uncommitted changes, new files counted whatever
  `status.showUntrackedFiles` says and ignored ones unless a rule the owner trusts ignores them (below),
  and commits no remote has, beyond, in a tree no agent ran in, what its start checked out (`checked_out`).
  So do the commits that only refs private to the tree hold, which its removal deletes with its git
  directory: `refs/worktree/*`, `refs/bisect/*`, `refs/rewritten/*` and the tree's reflogs, HEAD's too,
  unless origin, HEAD, a shared ref or reflog, or the owner's checkout also holds them, and a private ref git
  cannot read counts as work (#328). A shared symref holds nothing, a resumed lane's branch as one neither:
  a lane may point one, or a chain, into a tree's own refs or HEAD, where it dangles once they go; one into
  a shared ref holds as that ref, and its own reflog as a shared reflog. The cost: a commit only a shared
  reflog holds, one amended or rebased before its push, say, survives the retire but expires there as git's
  gc expires reflogs; and a commit only HEAD's reflog holds is work, so a fixup or autosquash rebase onto a
  moved base, which leaves the pre-fixup pick there, makes the retire refuse even after a clean push.
  What the tree's git directory holds beyond a clean tree's counts as well (#334), as `git status` never shows
  it: an allowlist, never a list of the states known to hold work, which misses the next one (a notes merge's
  resolution in `NOTES_MERGE_WORKTREE`, a merge's autostash that a reftable keeps as a ref), and one that
  holds at every depth: a name on it admits nothing below it. Each file below the git directory counts,
  whatever it holds, unless it is a clean tree's (`gitdirs.CLEAN`) or one the repository's ref format reads
  there of the tree's own refs (`gitdirs.OWN_REF`). A clean tree's, as plain git and steward leave it on
  either format once every git feature that writes there ran to its end (probed on git 2.56): `FETCH_HEAD`,
  `COMMIT_EDITMSG`, `MERGE_RR` (a rerere merge's conflict ids; the resolutions are in the shared `rr-cache`),
  `EDIT_DESCRIPTION` (what `branch --edit-description` saved in the shared config), `REPLACE_EDITOBJ` (the
  object `replace --edit` stored), `gc.log` (what a detached `gc --auto` warned of, such as too many
  unreachable loose objects, which rebasing lanes leave), `gc.log.lock` (that gc's stderr while it still runs,
  for minutes on a large repository, which git commits to `gc.log` or removes at its end, #343; its `gc.pid`
  is in the common directory, and the ref and reflog locks its reflog expiry takes for a moment there count),
  `info/sparse-checkout` (patterns, which `sparse-checkout disable` leaves), `sharedindex.<id>` (a split
  index's shared part, under `core.splitIndex`, kept after it is rewritten until git expires it),
  `fsmonitor--daemon.ipc` (the socket of the
  `core.fsmonitor` daemon, which outlives the lane's agent), `..git.<hex>` (the tree's `.git` that a retire
  wrote and was killed before it renamed it into the tree, #841), `index`, `commondir`, `gitdir` and
  `config.worktree`; and what steward refuses on apart, `locked` (a tree git keeps), a stale `index.lock`,
  which no git reads and a detach names, and all below `modules` (submodules, below). A failed `tag -a` leaves
  its message in `TAG_EDITMSG`, which counts. The tree's own refs: `HEAD`, `ORIG_HEAD`, `AUTO_MERGE` (the tree
  a merge, a rebase or a stash wrote out), `REBASE_HEAD` (which a rebase that stopped leaves once continued or
  skipped) and `refs/worktree/`, `refs/bisect/` and `refs/rewritten/`, each by a name git's
  `check_refname_format` takes, as git writes no other: on files, a file there by any other name
  (`refs/worktree/a.lock`, `.a`, `a..b`) counts, whatever it holds: git's walk of loose refs skips one below a
  dot or ending in .lock and fails on any other, and its walk of reflogs skips each unread. Each counts by the
  commits steward itself reads it to name (above), every object id in its file or its record in a table, its
  reflog's lines too, as git's count reads no pseudo-ref and, on files, no reflog line dated 0; an object that
  is no commit, the tree `AUTO_MERGE` names, holds none. On files each is a file, its reflog one below `logs`,
  and nothing else below `refs` or `logs` is the tree's: git reads any other name from the common directory,
  so a file there counts, as does all of `reftable`. On reftable git reads neither `refs` nor `logs`, only the
  stubs `HEAD` and `refs/heads` it writes for older gits, and `reftable/tables.list` and the tables it lists;
  anything else there counts. Every ref those tables hold counts too unless it is the tree's own:
  `MERGE_AUTOSTASH`, and a name no git command lists, as git keeps any name of capitals, dashes and
  underscores in the tree's table (`WIP_STASH`) and `for-each-ref --include-root-refs` lists only git's root
  refs. So steward reads the tables itself, as git's reader (v2.56) walks their ref and log blocks, in the
  documented format (`reftable.adoc`, versions 1 and 2, SHA-1 and SHA-256). A list line that is no table name
  git writes, or a list without its last line break, counts, as does a table git refuses or that the walk
  reads otherwise than git's lookup by name in a way steward checks: a block longer than the block size, a
  restart at no record the walk read, a ref index whose footer position or entry offsets name a block the walk
  did not read (git writes an index past 3 ref blocks), a prefix longer than the last name, names out of order
  or holding a NUL, a log block that does not inflate to its length, a footer that does not repeat the header
  or fails its CRC. The keys and order of a ref index's entries go unchecked: the check keeps the work that
  git commands and common tools leave, not that of a lane forging git's binary formats to hide its own
  commits, which such a lane could as well delete. Every file is read whole, opened through no link and
  without blocking, so a FIFO in place of one counts rather than stopping the retire, and any error at all
  counts, a ref format steward does not know too, never stopping the retire. Of a reftable's reflogs, steward
  counts the object ids of every log record the tables hold, whatever its name, as it counts an own ref's:
  `reflog write worktrees/<tree>/refs/worktree/x`, run in the tree or any other, puts a log record in the
  tree's table under that whole name, which git there never reads back, as `reflog exists` says (probed on git
  2.56; a ref `update-ref` writes there under such a name counts already, as above). The cost: the table
  reader, some 100 lines that follow git's format; a file of gigabytes a lane wrote there
  costs as much memory, failing at worst, which counts; and an entry steward does not know, a pending merge
  with nothing put aside, a stopped cherry-pick or bisect, or a file a lane wrote there, refuses the retire.
  The refusal names each entry and the step that clears every one, the removal of the tree and its git
  directory; a pending operation's own `--abort` or `--quit` clears its state too, and the retire runs again.
  Nor does what counts depend on a file a lane can
  write (#121): it is decided from what a lane cannot forge, HEAD's tree, the files themselves and the rules
  the owner trusts, and what git cannot answer, or answers in a form steward does not read, counts. So
  `git status` runs against an index steward builds from HEAD's tree, which hashes each file, never trusting
  the stat data or the skip-worktree and assume-unchanged flags of the lane's own index, and what that index
  stages counts too, read as its entries against HEAD's, never through its extensions (a cache-tree that
  names HEAD's directory). Each index of steward's is whole in its file: no split index, whose shared part
  git would write into the lane's git directory. Each file is read with `ident` unset, the one conversion
  by which git takes other text for HEAD's (`$Id: … $` for `$Id$`), so no attribute the tree or HEAD sets
  hides an edit: by an `info/attributes` of `* -ident` in a common directory the check makes in its own
  scratch, outside every lane's sandbox, linked to steward's own and removed with it, so no checkout reads
  it. What `git status` never shows counts as well, each named by its kind and count: an ignored file,
  unless the rule that decides it (`git check-ignore`, each path given as `./<path>`, so none reads as
  pathspec magic, and none matched against the index as a glob, `--no-index`) ignores it from a
  `.gitignore` file HEAD holds and the tree holds byte for byte, as git reads its rules, never as a
  checkout converts it (`hash-object --no-filters`; as pushed, else its commit counts), or from the
  owner's own excludes file, as git names it, outside every lane's tree and the shared git directory, so a
  `!` rule, a `.gitignore` HEAD lacks or the tree changed, the repository's `info/exclude` and no rule at all count; and an entry named `.git`, which
  git never looks into, below the tree's top or as a directory in place of its git link, unless such a rule
  ignores it (a clone in an ignored venv). Claude Code's lock for its scheduled tasks,
  `.claude/scheduled_tasks.lock`, which it writes at its session's project root, the lane's tree, ignored
  by the rules it adds to `info/exclude` or not, is none of the lane's work (#508): while HEAD tracks
  nothing at its path, where its directory goes or below it, the check leaves it out of what git lists, as
  it does a Codex Orca lane's guard from before #514 (below), and counts it unless it is Claude's record alone: a regular file, no link,
  of at most 512 bytes, a JSON object of its session id, pid, process start and acquisition time, as Claude
  2.1.322 writes it, and the hash of the machine it runs on, which 2.1.346 adds (64 hex digits, a 194-byte
  lock), each of its JSON type and nothing else (#570), so lane text in a field of its own, a nested
  object, a link or a directory written there still counts. The
  other paths in Claude's rules count: `scheduled_tasks.json` holds the prompts of the lane's durable
  tasks, `agent-memory-local` its agents' memory and `worktrees/` its agents' trees, all the lane's
  writing, and the rest appear in Claude 2.1.322 only in those rules. The shared config's settings, `core.fileMode` and
  `core.excludesFile` among them, steward's git never reads (below). The cost: what the owner puts in
  `info/exclude` counts too, since every lane shares that file and steward cannot tell who wrote a line, so
  build output the owner wants ignored goes in a tracked `.gitignore` or the owner's own excludes file
  (`core.excludesFile` in their global config, else `$XDG_CONFIG_HOME/git/ignore` or
  `~/.config/git/ignore`), at an absolute path: git reads a relative one from the tree's top, so what it
  ignores counts, as does what one in a lane's tree or the shared git directory ignores. So do the caches and venvs that
  write a `.gitignore` of `*` into their own directory, which a lane can write as well: pytest's
  `.pytest_cache/`, ruff's `.ruff_cache/`, mypy's `.mypy_cache/` and a venv of Python 3.13 or newer
  (`.venv/`). Unless the repository's tracked `.gitignore` lists them, every retire and resume of a lane that
  ran such a tool, or whose setup made such a venv, refuses until the owner deletes them; steward's own lists
  `.pytest_cache/`, `.ruff_cache/` and `.venv/` (it runs no mypy). A sparse checkout's absent files count as
  deleted. A checked-out submodule is checked apart (below), so the `.git` file git writes at its top is
  none of the tree's entries named `.git`. Every file `ident` applies to, which a checkout expands, reads as
  changed, so a repository whose `.gitattributes` sets it refuses every retire and resume; a `.gitignore` a
  checkout converts (`eol=crlf`,
  an encoding) keeps nothing out; and a change of line endings alone under `text` does not count, as git
  would not commit it either, nor does a file re-spelled as other bytes of the same text under a
  `working-tree-encoding` (a UTF-16 file's byte order flipped with its BOM), whose text is HEAD's.
  A checked-out submodule goes with the tree when it holds no work, and its work counts as the tree's (#464),
  named with the submodule's path behind `The submodule:`: a gitlink path that is a readable directory
  reached inside the tree, one component at a time and through no symlink, holding a `.git` file, of the one
  submodule HEAD's `.gitmodules` names at that path, by a name git takes (no empty, `.` or `..` part), whose
  git directory is that name in the tree's `modules` (`<gitdir>/modules/<name>`, where git puts a linked
  tree's). Steward checks it as it checks the tree, with no git reading the config or hooks a lane wrote in
  its git directory: each git runs on a common directory steward makes in its own scratch, its config
  steward's (`own_common`), all else linked into the submodule's git directory, which git then takes as the
  repository, but its objects: a store of the scratch's own borrows the submodule's
  (`objects/info/alternates`), so what steward fetches stays there (`changes.scratch_common`). Its uncommitted changes and new and ignored files count as the tree's do,
  against an index of its HEAD's tree, and so does each of its own gitlink paths that is not an empty
  directory, whose files no `git status` of steward's lists (`--ignore-submodules=all`); what its git directory holds counts beyond an allowlist of what a
  clone, a fetch, a commit, a reset and a gc leave (its config, description, hooks, info, objects, refs,
  reflogs, packed refs, index and the pseudo-refs a clean tree keeps), so a pending operation's state, a
  nested submodule's git directory, a worktree of its own, LFS objects, rerere's resolutions or a
  `commondir` count; and so does every commit its HEAD, its refs and reflogs but the remote-tracking ones
  (which hold what a remote had, and may have dropped since) and its pseudo-refs name, each read from its
  file for every object id in it, that its GitHub repo holds on none of its branches and tags (`refs/heads/*`
  and `refs/tags/*`, what "on its remote" means, never a PR's head or merge ref), asked of GitHub by steward's own URL as the tree's
  origin is (`origin_url`): the repo its URL in HEAD's `.gitmodules` names,
  absolute or relative to the tree's own, as git resolves `../name.git`. Each branch tip GitHub lists that the
  clone lacks, as GitHub's branches gain commits after the lane's setup cloned it, is fetched first (a tag
  tip never is, as a shallow clone lacks its history, which may be long; a tag subtracts by its commit, so
  one whose commit the clone holds subtracts, the tag itself held or not, and one whose commit the clone
  lacks, and so the tag too, subtracts nothing), by its id, into that scratch store,
  bounded by that store's progress as resume's fetches are, never by a total time; being by id, it writes no
  ref and no `FETCH_HEAD`, and nothing in the submodule's git directory, and runs no git there for the borrowed store's refs (`core.alternateRefsCommand`), which would
  read its config. In a shallow clone (`--depth`, `shallow = true`), whose cut history no tip reaches there,
  each counted commit that no other counted commit descends from (the one it is at, or an earlier one its
  reflogs hold) also counts as pushed, with the commits below it, once GitHub's compare API says the repo's
  default branch reaches it (`gh api repos/<repo>/compare/HEAD...<commit>`, `behind` or `identical`), never
  by deepening the clone (#470). The asking stops at the first commit it does not reach, a 404 being GitHub's
  word that it lacks the commit, as the refusal then stands; that commit counts with the commits below it,
  pushed or not, and what gh says when it cannot answer is quoted. A full clone, each branch tip fetched,
  holds every branch's history, so no answer could change its count, and GitHub is not asked. So a submodule at the commit the tree
  records, shallow or not, bumped there or not, or at any other commit a branch of its GitHub repo or a tag
  whose commit its clone holds reaches, however far its branches moved since, with nothing else in it, goes;
  one at a commit only tags reach whose tag and commit its clone both lack, and a shallow one holding a
  commit that only another branch or a tag reaches, keep the tree (Known limits); one at a commit
  only it holds keeps the tree, the recorded one too. One whose URL names no GitHub repo counts commits
  steward could not check, so it keeps the tree until the owner removes it. A submodule whose object or ref
  format differs from the tree's fails steward's reading, which reads it by the tree's format, and so
  counts as work it could not check; and a submodule's own checked-out submodule counts as its work (its
  git directory in the submodule's, its `.git` an entry named `.git`), so it keeps the tree.
  A tree that holds any other submodule is refused first, since steward never checks one: a gitlink path
  that is anything but a readable, empty directory reached inside the tree or such a checked-out submodule
  (files written there, a `.git` directory, a file or pipe in its place, or nothing), a gitlink path that
  leads out of the tree (absolute or through `..`, as written, or through a symlink at any component, which
  steward never follows), or anything else in the tree's `modules` (a deinit'd submodule's git directory
  too), which go with the tree; what steward cannot read counts as held. Nothing forces past those checks:
  the only way to remove a tree that holds work is the owner's own, to commit and push that work or keep
  what they need and discard it, then retire the lane, as the
  refusal says; for one with submodules, to inspect them and keep what they need. To discard it, every refusal
  of a tree says, in words and no command, how to remove the tree's directory and its git directory, whichever
  of them is still there: check that no directory above them, from / down, is a link, the check steward's
  removal makes, then make each one's directories readable, writable and searchable
  (owner `rwx`; a directory left mode 000 needs all three before it can be deleted) and delete it with all it
  holds, a link there alone, never what it points to, naming only the launch record's real paths, so the next
  retire finds no tree to check. A command would follow a link a lane
  made on its way, as `rm -rf` does at any directory above the path it is given (#176). Removing
  the directory alone would leave the git directory, which that retire checks. Before those words, the
  refusal names what it deletes that a retire refuses to, as the launch record's git directory reads it
  whatever else refused (a held submodule, an index steward cannot list, a lost git link): uncommitted
  changes, read as the index stages them and, with the directory there, as they differ from the index or are
  new, never through a submodule's git, and the commits no remote has, with HEAD; what git cannot read, it
  says it could not check, and only after the whole step, behind `Git said:`, what git said, which a lane's
  files can make read as a step (a line in the shared `shallow`, #314). Where only `<gitdir>/modules` holds submodules, the refusal's
  step is the same words for it alone, then a retire or resume of the lane, whose own checks and backend
  remove the tree; a held gitlink path, and an index steward cannot list, whatever refused, no step short of the tree's removal clears:
  the refusal names the cause, says so and gives that removal. Whatever refuses, the refusal names what
  `modules` holds, which that retire removes with the git directory. Each of these refusals takes one form
  (`refusals.Marked`): steward's words, a `modules` that is no directory or cannot be read among them, before
  the first marker, and a lane's names and git's words only behind one, so no word of steward's but a marker
  follows a marker (#314). Steward goes by what the filesystem
  reports, opening each component in the one before, never by comparing names, which no rule makes agree with
  every filesystem (case, Unicode normalization); nothing a lane writes there costs steward more than time and
  memory linear in it. A refusal's text, which names a lane's paths and what git said of its files, is recorded
  and printed as it is, its bytes that are not UTF-8 as backslash escapes. Steward's own text in it is only
  what steward wrote: its literals and the launch record's paths. Everything else is marked as not steward's
  where it comes in, whatever the refusal: what git prints or answers on error (which can echo a value a lane
  set in its git config), what Orca and tmux answer, the names given as `--base`, `--branch` or read from
  origin or the repository's refs and config, also where they stand in the command git ran (whose step,
  flags, SHAs and `refs/heads/` prefixes stay steward's), and the names read from the tree or its git
  directory, each as its own part, so a withheld part leaves the rest of the sentence in place; an error
  nothing marks counts as not steward's, whole. When the text holds a secret-shaped string, steward withholds
  every part it did not write, whole, and says so, naming the pattern; steward's own text stays, so the owner
  still reads every step and launch-record path, `modules` and its command among them, the removal of the tree
  and its git directory, and `--agent-stopped` where Orca kept the agent's terminal. Only a secret in steward's
  own text, which holds no byte a lane wrote, gets a fixed reason that holds none of it and names no remedy,
  since no remedy fits every caller. The scrub reads the bytes before they are escaped, as an escape's last digit
  would hide a secret right after it, and the text as a terminal prints it, its lines joined, which can
  complete a key header. The same rule holds every refusal `lane start` records, before its launch record
  and after it (git's stderr, tmux's, a source repository's paths), and every refusal a lane command, a watcher
  or `inbox` prints or records (NOPULL), whatever it names: each keeps its own reason and remedy, only the
  untrusted parts withheld. A remedy is a command that runs as printed, or words: none holds a part that may
  be withheld, and none is a command that deletes or rewrites what a lane can redirect with a link (`rm`,
  `git pack-refs`, a `chmod -R`): such a step is words that name each path in steward's own text and what to
  check first (#176). A case twin's refusal has no remedy at all (known limits, below): it names the ref steward
  needs, the twin it opens, and the path the start reads only where that path is steward's own text, and
  says that steward starts no lane that needs such a ref until a person resolves the twin. The
  backend sets `launched` on the launch record, under the lane's lock, just before
  anything can start the agent (`tmux new-session` or the supervisor's `Popen`; `worker-start`), and clears it
  only on its own refusal that confirms nothing started. While it is set, a refused start keeps the worktree
  and names it, for `lane retire` and its checks; with
  neither a supervisor nor a dispatch on record (the start was cut off in the launch, its record failed, or no
  answer named the dispatch), it refuses until the owner stopped that agent and says so (`--agent-stopped`).
  `worker-start` passes `--timeout-ms` below steward's own call timeout, so Orca answers with its dispatch
  rather than steward giving up first; when the stop or the release then fails, the launch record and
  `lane.refused` keep the dispatch, and `lane retire` stops and releases it first.
- **Plain lanes run with the narrowest permissions that still run headless.** Claude gets
  `--permission-mode dontAsk` with the lane kind's `--allowedTools` list (anything else is denied, never
  prompted; a gate's default list adds `Skill`, so it can run `/code-review`), and Codex a permission profile
  of its own (`-c default_permissions="steward"`, beta in codex-cli 0.166.0), which grants what its legacy
  `-s workspace-write` sandbox did, with network access, and can also deny: the directory of steward's own
  tmux server's socket (`<root>/local/tmux`, below) is denied, so the lane can neither list it nor connect to
  that server, which would run its commands outside the sandbox (#449). Every lane of the project reaches that
  one server, whoever starts or relaunches it and whatever `TMUX_TMPDIR` they have, so every launch denies the
  server its lane runs on. Codex's deny holds only for a path that exists when its sandbox starts: a lane
  reached a server in a directory made after its start (codex-cli 0.166.0, 2026-11-09). A lane in the
  background starts no server, and a later lane on tmux may start it while that lane's agent still runs, so
  every plain lane's start makes the directory, mode 700, before its agent starts (`spawn`).
  The profile is TOML, which names only UTF-8 paths, and Codex reads `*`, `?`, `[`
  and `]` in a profile's path as a glob, with no escape (a write grant on one refuses Codex's start, and a
  deny on one misses the path itself), so a Codex lane's start whose root or git directory holds either is
  refused, naming the path. Its approval policy is `never`, at its launch and each relaunch, so Codex refuses a
  command its model asks to run outside the sandbox. Unset, Codex's default decides: codex-cli 0.177.4 refused,
  but since 0.180.0 a reviewer model may allow it, and it runs outside (#896). `never` also refuses what Codex
  would ask about inside the sandbox: a forced `rm` (`rm -f`, `rm -rf`) in a command, wherever it points, so
  the lane contract names `rm -r`; a question an MCP server asks back (read in the source of both versions); and an
  MCP tool, unless its server marks it read-only, or both not destructive and not open-world, so a plain lane's
  launch allows the tools of its role's servers, and of no other, with
  `mcp_servers.<name>.default_tools_approval_mode="approve"`, as a Claude lane has them (below; tried on both,
  2026-12-28, with a stand-in model; `codex sandbox` skips these checks). A Codex Orca lane and a Codex root,
  which are refused a forced `rm` too, have no sandbox to leave: `--dangerously-bypass-approvals-and-sandbox` is full access with the policy
  `never`, over any config file (read in 0.180.0's source), and a plain `codex` at the root gets both from the
  root's file, where a value the owner set stays (`noask.CODEX_ROOT`, below). A plain lane's environment holds
  no `TMUX` or `TMUX_PANE` either (`dispatch.lane_env`), though a supervisor in tmux runs in a pane. What the
  network grant still
  reaches is a known limit (below). Neither inherits the user-global MCP servers: Claude launches with
  a generated per-role `--mcp-config <worktree>.mcp.json --strict-mcp-config` (next to
  the worktree, never in it, so it cannot change a tracked file or be committed), each of the role's servers
  allowed as `mcp__<server>` after the fixed `--allowedTools` list, `--settings` with an `allowedMcpServers`
  list of the role's servers, connectors off, `--no-chrome` and `--setting-sources ""`, so no user, project or local settings file loads: a gate's
  checked-out `.claude/settings.json` cannot add permissions or hooks (without the flag it loads, verified
  with a marker `apiKeyHelper` on claude 2.1.296, 2026-10-16). Auth still comes from Claude's stored
  credentials or `ANTHROPIC_API_KEY`/`CLAUDE_CODE_OAUTH_TOKEN`, never from a settings file. Codex launches
  with `codex exec --ignore-user-config`, which skips `$CODEX_HOME/config.toml`
  (its `[mcp_servers.*]` and the plugins it enables) while auth still comes from `$CODEX_HOME`, and with the
  features off that bring in servers past any config (`-c features.apps=false`, `features.plugins=false`,
  `features.skill_mcp_dependency_install=false`, §7 item 4); it also skips
  a checkout's own `.codex/config.toml`, whose MCP servers otherwise start even in an untrusted project
  (verified with a marker server on codex-cli 0.162.1, 2026-10-16). Disabling servers by name is not enough: a plugin's MCP server has no `[mcp_servers.*]` table, and on 2026-10-15
  `cloudflare` from the `cloudflare@cloudflare` plugin stayed enabled with all five named servers disabled.
  Codex's writable roots are, as the legacy sandbox's were, `/tmp`, `TMPDIR`, the worktree, the lane's own folder,
  `<project>/state`, `<project>/local/cache` (its heavy runs' tickets too, §2), the repo's `.git/objects`, `.git/refs` and `.git/logs` (what a commit and a push write), `.git/lfs` (what `git lfs pull` writes, in
  the lane's setup too), and the worktree's own git directory
  (`.git/worktrees/<lane>`), which Codex otherwise keeps read-only as the target of the cwd's `.git` pointer,
  so a commit fails (codex-cli 0.162.1, 2026-10-16). At the top of the worktree Codex also keeps `.agents`,
  `.codex` and `.aws` read-only, so a lane could neither edit the repo's own skills nor merge a base that
  changed them: `.agents` is granted where the checkout holds it as a folder, never as a link, as Codex would
  grant what the link leads to; the other two stay read-only. The repo's `config` and `hooks` stay read-only, so a
  Codex lane cannot plant an fsmonitor, a filter or a hook that later runs as the owner in the owner's
  checkout or another lane. The owner's git in a lane's tree (`lane retire`'s checks, after the lane stopped,
  and `watch lanes`' `UNPUSHED`, while it runs) reads the git directory the launch record names, never the one
  the worktree's `.git` pointer names, and, as every git steward runs on a lane's repository, a git common
  directory of steward's own (`<project>/local/git/<repo>`, `owngit.own_common`), never the one its
  `commondir` names, which a lane may flip at any moment. Refs excepted: git's ref store takes its common
  directory from that `commondir` file, never from `GIT_COMMON_DIR`, so a lane that rewrites or deletes it
  makes that git read the shared refs and their reflogs, the tip of the branch HEAD names too, from a store
  the lane chose; the tree's own refs and reflogs still come from its git directory. That loses no work
  (#335): a forged tip shows no more than the lane's own checkout of that commit would, the shared refs it
  adds to a retire's count only count more, a retire's removal refuses a `commondir` leading elsewhere, and
  its count a ref planted in the git directory. The config in steward's own common directory is steward's
  (the repo's format and extensions, and the settings that change only how a tree's files compare with its
  index, as `core.filemode`, copied by value once, when steward makes that directory, the latter as the
  owner's git in `src/<repo>` resolves the repository's config, each file it includes followed and judged as
  every read of the owner's settings is (`owngit.settings`, #429), so it sees a lane's tree as the lane's
  git does; an include there by a condition, which may hold for some trees and not others, of a file that
  sets them, or another such include, refuses that copy, naming the file and the line, and a later change of
  the owner's applies once steward makes that directory again, as `planted`'s remedy says; one a steward
  before #429 made keeps what it copied then, from the repository's config file alone, no include followed,
  so a compare setting the owner sets in an included file, as `core.filemode`, still differs there from
  their git's, and a handoff may refuse a clean tree as changed: to have git's answer, delete
  `local/git/<repo>` once no lane of the repo is live, as `planted`'s remedy says, and the next start makes
  it again) and the rest of
  that directory links to the repo's refs, objects, reflogs, shallow file and worktrees, so that git reads no
  other repo config, `config.worktree`, included file or `info/attributes` a lane may write, only the owner's
  global and system config (#132), so a query of origin goes where the owner's git sends it. The owner's
  global and system config applies, each `includeIf` of theirs matching as in the repository, save
  `"hasconfig:remote.*.url:"`, which git before 2.36 never matches, and git 2.36 or newer matches on the
  remote URLs that config sets and, on a call that may reach origin, the URL steward asks origin by
  (`origin_url`), never one the repository's config sets. Its
  checkout leaves each LFS file as its pointer, so git-lfs asks no host, whatever a committed `.lfsconfig`
  names: a lane that needs the content fetches it itself, with the lane's own git (`git lfs pull` in the
  repo's `setup`). It never runs a submodule's own git, which reads the config and hooks a lane wrote in the
  submodule's git directory: it checks a checked-out submodule against a common directory of its own
  (`lane retire`, above), and finds submodules only as the index's paths, directory listings and HEAD's
  `.gitmodules` read as data, never parsing a byte a lane wrote into a git option, config or environment
  variable, so `lane retire` and `lane start --resume` refuse a tree that holds any other; and fsmonitor
  and hooks are off. No git steward runs waits on anything for long, a file a lane made neither (a
  FIFO that a lane-written `include.path`, its index, a `.gitattributes` or a tree's registration names,
  which git blocks on reading): each runs in a session of its own and refuses in one line once its bound
  passes, 60 s (`GIT_WAIT`), save the checkout of a lane's tree, which writes all of it and so gets an hour
  (`CHECKOUT_WAIT`), apart from the `worktree add --no-checkout` that reads every registration. Nor does
  one read a file a lane made endless to its end, a sparse HEAD of any size as much as a device: each, with
  what it runs, takes at most 2 GiB of heap (`GIT_MEMORY`, RLIMIT_DATA, which no pack git maps from its file
  counts), or the owner's lower limit, and fails at once past it, in one line (#216). A fetch's index-pack
  takes 3 threads, never git's own half of the CPUs up to 20, each of which holds a delta base and the object
  it rebuilds, so a large fetch stays within the bound on a host of any size (#230). Orca's own reads of
  those files, by its process and by the git it runs, have no such bound (known limits, #233). A host may
  refuse steward's bound: XNU refuses any RLIMIT_DATA below the size of the whole address map, which macOS's
  shared region alone passes. There git runs without it, unbounded (known limits, #229); `doctor` says
  which holds (`git.heap`, §2). A git that cannot be set up, for
  whatever reason, refuses in one line. The two
  gits that resolve a project from a checkout outside every project refuse once 60 s pass too, each in a
  session of its own (#141, #135). A bound that fires leaves nothing half-done on
  record: a removal git did not finish, steward finishes, as one git refused, so a retire still retires or
  records `lane.stopped`, and a refused start still records `lane.refused`; a checkout cut off leaves no
  registration holding the branch, since the start deletes the one it made, at its real path, never through
  a link swapped in meanwhile (#277).
  Because the user config is skipped, steward passes the model and the reasoning effort (`--model` and
  `--effort`, else `plain.codex_model` and `plain.codex_effort` in `project.toml`; a lane
  that either is missing for is refused) and the sandbox settings to Codex explicitly. The generated set is
  the lane's role's (§7 item 4, B4): Codex's servers
  are `-c mcp_servers.<name>.…` overrides, which still load under `--ignore-user-config` (verified
  2026-10-15), and an empty set gives either agent no MCP server at all, the ChatGPT apps server and the
  account's plugins included, which Codex's default features would otherwise add (§7 item 4).
- **No agent steward launches, nor a coordinator session at the root, can put an interactive question to
  the owner (#448).** Such a question blocks until the owner looks, so it is refused by what steward passes
  or writes, never only by a skill's words (`noask.NO_ASK_*`). Claude Code's question tool is
  AskUserQuestion, denied by `{"permissions":{"deny":["AskUserQuestion"]}}`; Codex has two,
  `request_user_input` (Plan mode) and `request_user_input_async`, both offered even by `codex exec`, and
  both off with `tools.experimental_request_user_input = { enabled = false }` (Codex's parser refuses a
  bare `false` there). Every lane takes them as flags: Claude's deny in its `--settings`, Codex's as a
  `-c`, a plain lane and an Orca lane of either agent, which steward launches (§7 item 4), and so does the
  root session `steward root` starts, of either agent, whatever guard files the root has and whatever its
  cwd. So no lane's tree holds a guard file, and a repo that tracks the agent's own config file
  (`.claude/settings.local.json`, `.codex/config.toml`) keeps the deny all the same (C2, #514). Before C2,
  Orca launched a Codex lane's agent with flags of its own, and its tree held a guard file, ignored by the
  repository's `info/exclude`; `lane retire`'s check still leaves such a file out of what git lists while
  it holds the bytes its record names (`guard`), for a lane a steward before #514 started. `steward init`
  writes both
  files at the root for a coordinator session started there some other way than `steward root`, beside what each holds (Claude Code writes its own
  permission grants into Claude's), on a new root and an existing one. Claude's is read as Claude reads it,
  by the decoding steward's reader of Claude's settings uses (`environment.claude_value`: a UTF-8 BOM
  dropped, an invalid byte replaced, FF FE read as UTF-16LE, a blank file as `{}`, numbers as Claude reads
  them), and written as Claude's own save writes it, as `trust` writes Claude's config (#578), so the deny
  is never added to a file Claude then skips, nor refused on one Claude reads. A file it cannot read as the
  agent's (no JSON as Claude reads it, no UTF-8 TOML, nested deeper than Python's json reads or writes, or of
  another shape) stays as it is, with a line that says why and to mend it, then run `steward init`, and names no
  key, as steward does not know what the file sets; one it cannot add to stays too, with a line naming what to
  add; never a traceback. No agent edits either file by hand: that is the owner's (`steward-coordinator`).
  Codex's also gets what a plain `codex` at the root needs to coordinate (`noask.CODEX_ROOT`, #593): `sandbox_mode =
  "danger-full-access"` and `approval_policy = "never"`, as `steward root --agent codex` passes, since the
  default sandbox hides the session's process from steward and a coordinator needs `gh`, git and the host
  outside the root; and `features.daemon_auto_start = false`, so it starts no shared server for its tools. So
  any Codex in the trusted root has full access and asks for no approval, which each command that writes it
  says once, in those words and at once, before anything slow. A value the owner set stays, and
  `default_permissions` counts as the sandbox's, beside which steward adds no `sandbox_mode`. Which keys the
  file does not hold as needed, unset or set otherwise, is one answer (`noask.codex_lacks`), which init's
  line, doctor and `steward adopt`'s refusal of a Codex read: each names the step that mends it, `steward init`
  from a normal shell or the keys and values to set by hand, which for a key set otherwise is the owner's
  alone to do. Steward never writes the owner's `~/.codex`, and
  Codex elsewhere and in the clones under `src/` is unchanged. `steward resume`, `steward root` and `steward
  adopt` write both files the same way, as Syncthing carries no dot name, and doctor's `root.guard` line is a
  WARN, with that step, while either lacks any of this, as on a root made before #448. Each channel was
  probed with the agent against a local fake API that records the tools a request offers (Claude Code
  2.1.316 interactive with `--dangerously-skip-permissions`, project, local, worktree and root files and
  both flags; Codex 0.166.0, exec, with the flag and with a trusted and an untrusted project file;
  2026-11-08); headless `claude -p` offers no AskUserQuestion at all, and gets the deny all the same. That
  interactive Codex, as an Orca lane runs it, offers neither tool under the `-c` was not probed: it takes the
  `-c` that `steward root --agent codex` passes too. Approval prompts are no question to the owner here:
  a plain Codex lane's approval policy is `never`, and an Orca lane and a Codex root run in the bypass mode
  Orca gives its agents.
- **The agent is chosen, never guessed.** `--agent claude|codex` defaults to `dispatch.agent` in
  `project.toml` (default `claude`), never to the agent the coordinator happens to run in, so a lane started
  from a plain shell is deterministic.
- **Asking without being killed.** An agent runs `steward lane ask` as a tool call, which its harness kills
  at its timeout (2 minutes by default for Claude Code, much shorter for Codex's shell tool unless the model
  sets one). So `lane ask` writes the question and **prints the ask id at once**, flushed, before it waits;
  then it waits at most `--wait` and prints the reply if one arrived, or exits 3. The default `--wait` is
  per agent, below that agent's default tool timeout (90 s for Claude Code, 5 s for Codex), and
  `project.toml` may override it. A kill during the wait therefore never loses the id. The lane continues
  or ends its turn, and later gets the reply with `steward lane ask --resume <id>` or `steward lane check`,
  never asking twice. Under Orca the id is the Orca message id.
- **A supervisor owns each plain lane's process.** A headless `claude -p` or `codex exec` process exits when
  the agent ends its turn, for example after `lane ask` exits 3, so nothing would be left to read a late
  reply or message. The tmux session or background process therefore runs `steward lane supervise <lane>`
  (internal), which runs the agent and:
  - first takes the lane's lock, which its spawn holds until the launch record names it, and starts no agent
    unless the record names its pid (or a `new-session` that gave no answer, below). Its spawn ends one whose
    record could not be written, as on a full disk; while steward cannot end it, the spawn refuses saying it
    may still run, with its pid, the write's error and the owner's step, so `lane start` keeps the lane
    launched with its tree, and a relaunch counts no failed launch (#489);
  - tees the agent's stdout to `<lane>.log` next to the worktree and records the session id in a
    `lane.session` event: Claude's is the `--session-id` steward passes, and Codex's is the `thread.started`
    id that `codex exec --json` prints after launch, which only the supervisor sees on the tmux path. The tee
    ends when the agent exits, with every line it wrote (what its output holds then), never at the output's
    end: a child the agent left that still holds it (`server &`, a `nohup` job) never delays the steps below.
    Such a leftover may outlive the supervisor's read of the agent's output, and the pane. A retire, a
    resume, and every relaunch of an exited lane by a new supervisor (`spawn` with `relaunch`: a `lane reply`
    or `lane send` to it, or the watcher's) end the supervisor's process group (`process.stop_group`), with
    every leftover still in it, or refuse, saying that steward cannot identify the group, or that a process
    is left in it that steward could not end (Process identity, below); a `lane send` or `lane reply` whose
    relaunch fails, by a refusal or any other error, says its message or reply is recorded and reaches the agent once
    the lane runs again, so it is not sent twice (#484): an error steward refuses with as a refusal in those words,
    any other (a bug) as a note on its own type and traceback. A leftover that left the group (`setsid`, a daemon) may outlive
    everything steward does. A leftover that writes once the supervisor no longer reads may lose that output
    or be signalled; the coordinator ruled this an acceptable cost. So a lane ends every process it starts
    before `lane done`, and must not rely on a leftover;
  - when the agent exits, takes the lane's lock and either relaunches it resumed in that session, with every
    unread `lane.reply` and `lane.message` on stdin and a `lane.resumed` event naming them, or, when nothing
    is unread, writes `lane.exited` and ends. `lane.exited` names the agent's exit code and, when it is not
    0, the agent's own error: its last line of output, which for `claude -p` is the final result's message
    (`Not logged in · Please run /login`, or the usage-limit text), and for `codex exec --json` its
    `turn.failed` event, scrubbed, then cut out of its middle to 2000 bytes, so the event needs no blob. The
    lane is then `exited`, never `running`, unless it has an open ask: then it waits for its reply and is
    `asked`, however its agent exited. The relaunch is `claude -p --resume <id>` with the launch flags
    minus `--session-id` (claude 2.1.296 refuses `--session-id` with `--resume` unless `--fork-session` is
    given), or `codex exec <launch flags> resume <id> -` with the launch flags before `resume` (`codex exec
    resume` has no `-s` or `--add-dir`; 0.162.1 rejects them after the subcommand). Both verified 2026-10-15.
  `lane reply` and `lane send` take the same lock: while the supervisor lives they only append, and the
  supervisor sees the event when the agent exits; once `lane.exited` is written they end the last
  supervisor, whose process may not have ended yet, and start a new one that relaunches the lane the same
  way. A reply landing while the agent is still ending its turn is therefore never lost. A message counts as
  read when `lane ask` or `lane check` printed it, or when
  a relaunch's stdin delivered it and the agent then ran a lane command of its own (`heartbeat`, `ask`,
  `check`, `escalate`, `done`): a relaunched agent that dies before acting on its stdin gets the message
  again, at most three times. A message whose blob is not here yet is held, never printed or read: `lane
  check` prints the ones before it and says on stderr that it and every later one wait, and `lane ask`
  says its reply waits, as no reply yet; a blob that is there but refused still refuses. A launch whose
  agent cannot start, on either backend, counts as one that
  died: `spawn` refuses the supervisor of the watcher's relaunch, or the supervisor cannot start the agent.
  `spawn` refuses, on both backends, a NUL in the record's argv or a log it cannot open; in tmux, a failed
  `tmux new-session`; in the background, a supervisor that `Popen` cannot start, as in a worktree that is
  gone. The supervisor cannot start the agent when its executable is no longer there, or when its worktree is
  gone: in tmux whenever it went, since tmux then starts the supervisor in HOME, and in the background when it
  went after the spawn, nor when it cannot read its log, its brief or a message a lane replaced since steward
  wrote it: a blob that is there but refused (a link, other content than its hash names, over 64 MiB, or
  unreadable). A message whose blob is not here yet is no such failure, since a blob syncs apart from its
  event: a relaunch's batch stops before it, and with nothing before it the supervisor writes `lane.exited`
  (`its next message's blob has not synced here yet`) and counts no delivery. Either failure writes
  `lane.exited` with no code and the error. So does the watcher, before its next
  relaunch, for a relaunch whose supervisor ended before it recorded anything: a tmux pane that could not
  exec it, as for a steward venv or checkout that moved (`tmux new-session` still exits 0), or a steward
  that exited or raised first, on either backend. A spawn that `lane start`,
  `lane send` or `lane reply` asked for and that refuses is that command's refusal and writes no
  `lane.exited`: a send's or reply's message stays appended and the record `exited`, so the watcher retries
  its delivery with a relaunch of its own. `watch lanes` says a failed launch once, unless a later launch
  (`lane send`'s or `lane reply`'s, or a relaunch) replaced it before the watcher's next tick, so the latest
  launch's failure is always said; it judges the lane DEAD once no relaunch is left: past the limit, or at
  once when it has no message to deliver or no session to resume, as after a failed first launch that no
  message reached since. Past the limit, while nothing runs the agent, it also prints `UNDELIVERED` once per
  message no relaunch delivers any more, naming the message, why, and the step: fix the cause, then `lane
  send` it again, or retire the lane (#488). A
  lane that is done, failed, stopped or retired is never relaunched, and
  `lane reply` and `lane send` refuse it. The lane lock is machine-local
  (`<root>/local/lanes/<lane>.lock`); the lane's own commands never take it, so it
  needs no place in a Codex lane's writable roots. `watch lanes` repeats the check on every tick, so a
  supervisor that was killed still leaves no unread message behind. A plain lane in `asked` with no process
  is waiting for its reply, not dead.
- **Owner-side actions read only the launch record.** A Codex lane may write the log, the cache and the
  blobs, so no action steward takes as the owner gets its target from a lane's events. `lane start` writes
  the lane's launch record beside the lock (`<lane>.launch.json`, machine-local, outside every sandbox's
  writable roots): backend, agent, kind, repo, branch, `checked_out` and `launched` before it makes
  anything; then the worktree with its real path (`resolved`) and, as git makes it, its git directory; then
  model, effort, argv, brief and session.
  The steward process that makes anything later adds it there: `spawn` the supervisor's PID, start time and
  tmux session, the supervisor its exit and a Codex session, the Orca start its dispatch, task, Run and
  terminal (before `lane.dispatched`), the backend's start `launched`, a failed start its dispatch, a failed
  start and `lane retire` the head they began removing the worktree
  at (`removing`), and `lane retire` that it retired. What runs and where, what is
  stopped (the supervisor, only while its start time and command line still match), which dispatch is
  messaged, judged and stopped, which worktree and repo are checked and removed, which session is resumed,
  and which lane a mailbox message or dispatch id names all come from it. The log says the same, but a lane's
  forged `lane.started`, `lane.supervisor`,
  `lane.session`, `lane.dispatched` or `lane.retired` steers none of them, and the lane a supervisor or
  relaunch writes to is the one its events' subject names, never a `lane` field a lane wrote. A lane with
  no record on this host (started elsewhere, or by an older steward) is refused every owner action with a
  message that says so; `lane retire --by-hand` records it retired once the owner stopped it and removed
  its tree. A blob whose content is not its hash's is refused, and a lane id that is not a plain name never
  names a file.
- **What steward trusts in the log, and from whom.** An event's actor is `root` for what the coordinator's
  commands write, `lane:<id>` for what a lane's own commands write (`steward lane done`, say), and
  `monitor:<name>` for a watcher's. A lane's events are its own word, about itself: its status and what
  `steward now` shows of it, never an owner action's target, which comes from the launch record (above). The
  one owner action that runs where no launch record of the lane is, `lane redispatch` on the next machine
  (§6.6), starts an agent only for a lane the lease vouches for, as no lane writes the lease: `lane start`
  records on the launch record the digest of its `lane.started` (`park.digested`: the kind, repo, PR,
  issue, branch, base, head, agent, model, effort and the brief's blob, as canonical JSON); the release of
  `handoff --park` carries each parked lane's id and that digest in its lease commit (`parked`, §6.2); and
  `steward resume` records the set it read from the lease commit it took over from, by exact ref and CAS (§6.6
  step 3), in the vouch record, `local/parked`, which no lane writes, and this host's park records its own
  there. The vouch record alone vouches: it is root-written, machine-local and kept under its own lock, and
  each lease take empties it, so a lease taken by `lease take` vouches for no lane an earlier resume did. A
  vouch is used at most once: the start of a redispatch records the new lane on the old lane's line (`<old>
  <digest> <new>`), as `lane start --resume` records `resumed_by`, before it starts the agent, and a line
  naming a new lane is never vouched for again nor carried on by a release (§6.6 step 11). A start cut off
  between the two leaves the vouch used, which fails closed: the refusal names the new lane. The new lane's
  launch record names the lane it is a redispatch of (`redispatching`), so a redispatch run again after a
  start cut off before it used the vouch, which no agent can have run in, refuses, naming that lane and its
  retire, then a redispatch again, and never starts a second lane beside it. The `lane.redispatched` the
  start logs is for every machine's view of the log, and never trusted; a run again after a start cut off
  before it logs it, its agent launched, logs it. A redispatch
  refuses, by name, a lane not in that set, or whose vouch is used, and starts one from the `lane.started`
  whose digest it carries, refusing one with none in the log here, so a start a lane wrote with root's actor
  and a backdated clock is never the one taken. Each refusal names a remedy safe in every state that reaches
  it, so following it never runs a lane's work twice nor loses a parked lane: a lane the vouch record lacks,
  which a resume cut off before its vouch leaves, `steward resume` run here until it finishes, and `lane
  start` only if the redispatch still refuses after it; a used vouch, by the new lane's launch record,
  following that lane, or, where its start launched no agent, `lane retire` of it and then `lane start`; a
  lane not parked, following it with `lane show`, or, where this host's park of it was cut off before its
  `lane.parked`, `lane retire`, which records it; a `lane.parked` steward never writes, `--head`; a start this
  steward cannot run, a steward that can. The brief comes from that start's blob, whose content the store
  checks against its hash; the lane's `lane.parked` gives the head and the report; a PR lane's branch is the
  PR's, read from origin (`pr_branch`), and every head is checked against origin's before it is checked out.
  `lane.parked` and `lane.redispatched` count only from root, everywhere (`lanes.ROOT_KINDS`): one of a lane's
  actor is no event, so no lane makes itself parked, or another lane started in its place; but a lane can
  write either in root's form, so neither vouches for anything. A command steward prints names a lane id alone
  (`lanerecord.NAME`): `steward now`'s re-dispatch list shows any other id the log names quoted, with no
  command, `lane redispatch` refuses one, quoted, before its lock, and a `lane.redispatched` naming one names
  no lane: `lane show`, where a redispatch's remedy sends the owner, prints a `lane.redispatched`'s lane, a
  `lane.parked`'s report and `steward now` a park's head only as steward writes each (`lanerecord.NAME`,
  `eventread.ID`, a full SHA). A park records the latest report the lane opened itself, never one another lane
  opened in its name, and counts a lane told only by root's park message.
- **The agent's environment** drops every `ORCA_*` variable and the agent markers
  `CLAUDECODE`, `CODEX_THREAD_ID` and `CODEX_SESSION_ID`, so a lane started from an Orca terminal or from
  inside an agent detects itself, not the coordinator, and `CLAUDE_CODE_EFFORT_LEVEL`, which would win over
  the lane's own effort (#890); it gains `STEWARD_PROJECT`, `STEWARD_LANE`, and this steward checkout's `bin/`
  first on `PATH`. A background supervisor starts in its own session, so stopping its process group never
  reaches the coordinator. An Orca lane's agent has its own terminal's environment, as Orca starts that
  terminal: a Codex worker on Orca had its own terminal's `ORCA_*` alone
  (`ORCA_TERMINAL_HANDLE` its own handle, none of the coordinator's), and Codex's shell tool passed every
  one of them to the commands it ran, `ORCA_AGENT_HOOK_TOKEN` and `ORCA_PANE_KEY` included, adding
  `CODEX_THREAD_ID`, `CODEX_SESSION_ID` and `CODEX_CI` (C1, #512). These are what the lane's own `orca` and
  `steward lane` commands need, so nothing is cleared there.
- **Process identity.** Steward records the supervisor's PID together with its start time
  (`/proc/<pid>/stat` on Linux; on macOS `ps -o lstart=`, asked in the C locale and in UTC and kept in seconds
  since the epoch, so it is one whatever the caller's locale and zone; a record from before #624 holds the
  text `ps` wrote, and is compared with what it writes in the caller's) and checks both before every liveness
  check and signal, so a reused PID is treated as gone and never signalled; before a signal the leader's
  command line must still be `lane supervise <lane>`, or read empty, as a leader's does in its exit window (its
  memory released before it is a zombie), when it runs no other program. One just started shows the command
  line of what started it at first, so steward gives it 2 s to show its own (#814). Stopping signals the supervisor's process
  group: SIGTERM, then SIGKILL for whatever is left once the leader has ended or 5 s passed. Steward signals
  a group only once it identifies it as the supervisor's: its recorded leader, with its recorded start
  time, or, when the leader is gone (an orphaned agent, a child the agent left), a living member that
  started no earlier than that start time and whose environment holds the `STEWARD_LANE=<lane>` steward
  gave the supervisor and everything it starts (read through `/proc`, so on Linux only). A group known only
  by its number is never signalled: once its leader is gone, the number may be another group's, and a pid on
  record without its start time identifies nothing. A live PID with another start time means nothing of the
  recorded group is left, since a PID is not handed out again while a group of its number exists. The group
  counts as ended only once no live process is left in it within 2 s of the SIGKILL. Where steward cannot
  end the group, a retire or resume refuses in one line, steward's step first, naming the remedy (stop the
  agent and whatever it left, then `--agent-stopped`), and a relaunch refuses, counted as one whose agent
  could not start: when no pid is on record for a supervisor that may have run (a tmux one whose
  `new-session` gave no answer and that then recorded its exit, or one that a start cut off never
  recorded), when a group of the recorded number is left that steward cannot identify, when killpg refuses
  (EPERM: every process left is another user's; macOS answers the same once each has ended but is not reaped
  yet, so off Linux alone steward counts the group as ended when ps lists no live process in it within those
  2 s, #614), when processes are still left after the SIGKILL (one
  of another user's beside the lane's), and when ps cannot list what runs (missing, or failing, as a
  status 1 with a message on stderr, which, for a query of one PID, only an empty stderr makes "no such
  process"): never "nothing left" or "ended". A tmux server older than the `new-session`'s send that
  answers without its session is taken to run none (below), so nothing is left to end. Off Linux, a
  supervisor whose start time ps cannot tell once it started is on record all the same, by its PID, marked
  `unlisted`: taken to run while a process holds that PID, so neither judged DEAD nor relaunched, and once
  ps says none does, ended; a stop refuses while its group holds a process, saying that its start time is
  not on record.
- **No child outlives steward.** Each child steward waits on that may block (a git on a repository, an Orca
  CLI call, a tmux call, an expectation's check) runs as the leader of a process group of its own
  (`children.group`). Every tmux call of steward's runs on steward's own tmux server for the project, never the
  owner's, nor another project's: the socket `local/tmux/steward` under the real path of the root
  (`plaintmux.server`, `tmux -S`), in a directory of mode 700 that `spawn` makes, which no caller's `TMUX_TMPDIR`
  moves. A lane's start records it (`server`), so a lane stays on the server it started on whatever text a
  later steward is given the root by (#228). A socket's path takes at most 103 bytes (macOS's, with its NUL),
  so at a root of more than 84 bytes a plain lane on tmux is refused before tmux runs, naming the bound and how
  long a root may be, and `doctor` fails `tmux.server`. A lane started before #449 has no `server` on record:
  its server stays the socket `steward-<hash>` in tmux's directory as the caller's `TMUX_TMPDIR` names it
  (`tmux -L`), where `<hash>` is the first 16 hex digits of the SHA-256 of the real path of the root as its
  launch record names it; that form goes once no live lane started before #449 is left. `steward lane show
  <lane>` prints the lane's socket (`server`), and the owner attaches to its session with
  `tmux -S <server> attach -t steward-<lane>`. A tmux call (a lane's
  `new-session`, a stop's `kill-session`, the watcher's look for a session) refuses in one line once 30 s pass
  (`TMUX_WAIT`), naming that socket and a remedy that acts only on that server: a tmux server listening there
  is steward's own, stopped or busy, to resume, wait for or end; any other process listening there, or holding
  its lock while nothing listens, a lane outside a sandbox may have planted, to stop before deleting the
  socket and the lock (#231). A timed-out call's outcome is unknown, since the server goes on with a command
  it was sent once it answers again: a `new-session` cut off, by its bound or however steward ends (a
  watcher's stop, Ctrl-C, SIGTERM, SIGKILL), may still start the supervisor, so its remedy never says to try
  again, as the others' do. So before it is sent, `spawn` records the session with no pid, and the time; tmux's
  answer replaces it with the pid, and its refusal undoes it. Until then the start stays `launched` and keeps
  the worktree, a relaunch counts nothing, and the lane is taken to run, neither relaunched nor judged DEAD,
  until the watcher's next tick, or a stop, asks tmux for the session's pane: its pid is then recorded, or,
  with a server that answers, started before the call was sent, and has no such session, none runs, and a
  relaunch's that recorded no resume since the send counts as one whose supervisor ended before it recorded
  anything. While no server answers at the socket, or
  the one that answers started since (another start made it at a deleted socket), the session may still run on
  one whose socket was deleted, so it stays unknown; the refusal names tmux's remedy (SIGUSR1 makes the socket
  anew) and `--agent-stopped` once the owner stopped the agent, and the watcher says it once while it lasts
  and goes on to UNPUSHED. While it is unknown nothing launches the lane again: `lane send` and `lane reply`
  refuse, saying the watcher finds out (one whose own relaunch timed out says its message is recorded, as every
  failed relaunch's does), and a `lane start` for the same kind, repo, PR and issue refuses until that lane's retire,
  or a `--resume` of it, stops it. A stop whose tmux call refuses is why the agent may still write, so `lane
  retire` and `lane start --resume` still record the lane stopped, which the watcher never relaunches, and
  refuse in one line.
  However steward ends (an exception, Ctrl-C, SIGTERM, SIGHUP), the group of a call that did not finish (its
  leader not yet reaped, or its reads not yet returned) is SIGKILLed whole and its leader reaped
  within 2 s, never by draining a pipe a `setsid` child may hold; the signal handler kills it itself, never
  waiting for the reap, before steward goes on as without it, and a signal the caller ignores (`nohup`)
  stays ignored. A call returns once its
  leader has exited, never waiting for a `setsid` child that holds its output (#134): steward looks for the
  exit every 50 ms whatever the output does, before its timeout may end the call, then reads all the
  output waiting at that moment, however long that takes and even past the call's timeout: a leader cannot
  exit while its write waits, so that is all it wrote. If the output has not reached its end then, the
  leader's whole group is SIGKILLed, a daemon of it that closed the output too; once nothing holds it, the
  group is left alone (git's credential cache). A watcher's stop kills the group in flight, whose call then
  returns within 50 ms, and whatever a cancelled group did or raised is recorded nowhere (#135).
- **Identical in both modes.** A lane reports with `steward lane done|ask|heartbeat|escalate|check` in both
  modes, and the coordinator reads `steward watch inbox` in both. Every Orca call lives in `orca.py`, which
  runs the CLI and reads its envelope (`orca.call`) and makes the read-only calls (`orca.probe`,
  `orca.version`, `orca.running`), and in the four modules of Orca's commands that its docstring names
  (`orcarepos`, `orcaworkers`, `orcaterminals`, `orcamessages`); these five alone build Orca's command lines
  and read the fields of its answers. They are the only place the Orca CLI's version drift can
  break, but for a message's payload, which the inbox pull reads as Orca hands it over (`orcainbox`), and
  Orca's error codes and the start of one error of its (`orca.REFUSED`), which `orca.py` names and the Orca
  backend compares. They read the answers of the Orca `orca.PROVEN` names, and `orca.call` passes each
  `orchestration` call `--full`: orca-ide 1.4.256 answers a compact view otherwise, which leaves out fields
  steward reads (`worker-list`'s `dispatchStatus`, `run-current`'s `run`).
- **Orca lanes talk through Orca, and the log records it.** A lane's `done`, `heartbeat` and `escalate` are
  `orchestration send --type worker_done|heartbeat|escalation` with `--task-id`, `--dispatch-id` and
  `--from` the worker's terminal (all three from `lane.dispatched`); `lane ask` is `orchestration ask` with a
  100 ms timeout, which returns the question's message id at once (Orca stamps both ids on it), and then
  `ask --resume <id>` waits up to `--wait`. `lane check` peeks at the worker's mailbox, writes each
  message as the lane's event, then takes them, and prints the lane's unread replies and messages from the
  log, as the plain backend does, so a kill before it prints leaves them unread there. A message threaded on
  one of the lane's asks is its reply only when `ask --resume` names it that ask's answer: orca-ide 1.4.305
  and 1.4.310 thread their own notices on an ask in a reply's shape (that a coordinator with no running agent
  took the question, which they send as soon as the inbox watcher takes it; that it was withdrawn; that no one
  coordinates the Run), answer `ask --resume` with it while it is unread, and leave the ask open.
  Steward's coordinator answers asks from the log, so the notice is false here and written as no event:
  the coordinator's reply still answers the ask. `lane check` resumes each open ask before it writes or
  takes a message, and refuses when Orca cannot tell the reply, so a reply is never logged as a message
  (#574). The coordinator's
  `lane send` is `send --to dispatch:<id> --type merge_ready`, and `lane reply` is `reply --id <ask>`.
  Neither ever starts a worker (#477). orca-ide 1.4.256 continues a settled dispatch with a new one for a
  `status`, `dispatch` or `handoff` message, and refuses any other message or reply to it
  (`dispatch_inactive`) within the call, so a send to a lane steward counts live whose Orca worker has
  finished refuses and names `lane retire`. When a worker reports, it also starts one for such a message
  still unread in its mailbox, and it stores a reply as `status`: so `lane done` first peeks at the mailbox,
  holding the lane lock that `send` and `reply` hold through to its `worker_done`, and refuses while
  anything there is unread, naming `lane check`, whose take marks it read in Orca.
  Each of these is also written as the same steward event as under the plain backend, with the Orca message
  id in `message`; that id is the
  ask's or message's id in steward too. Orca's own runtime sends the Run an `escalation` when a message to a
  worker is still unread five minutes after a send Orca held back, once, with why in its payload (`reason`,
  `unreadCount`, `latestMessageId`; orca-ide 1.4.310 and 1.4.317). For a lane in a turn that is no news: the
  lane reads the message at its next `lane check` or when its turn ends. So the pull logs no event for the
  notice whose reason Orca gives only while the agent itself says it works ("is running a program Orca does
  not type into") once a `lane check` since its latest message put the lane's whole mailbox in the log, or
  while the log holds as many up to that, itself and the unread ones, as it counts (a `lane ask` reads its
  reply alone); any other reason (a draft, a dialog, an agent not at work) and any other wording reach the
  coordinator as the lane's escalation, whose `latest` is that message. One that stays unread is then
  `watch lanes`' to say (`UNDELIVERED`, below), and `steward now` names each live lane's unread ones (#823).
  Whichever side reads a message no event records yet (one sent with
  `orca-ide` directly, as Orca's own preamble says) writes its event: the coordinator's inbox for a lane's
  report (and any other message in its mailbox as an `inbox.message`), and the lane's `ask` or `check` for a
  reply or message. Orca-ide 1.4.256 marks what a consuming `check` returns read as it returns it (its
  runtime's `takeMailboxDelivery`), the 50 oldest unread at most, and has no way to take a chosen message;
  `check --peek` marks nothing and answers the 100 oldest unread in the same order. So `lane check` peeks,
  logs every message the peek showed, and only then takes them (#476): a message it holds, and a check that
  dies before its take, leave the messages unread in Orca for the next one; the take also takes a message
  that landed after the peek, logged as the take returns it. The inbox pull instead takes each batch in its
  wait, so Orca reads the batch as it lands, before its nudge for it is due (below, #547), under a request
  id (`--retry-request`, a UUID) that the pull puts on record (`local/monitors/inbox.request`, one per Run,
  as the coordinator moves terminals) with the wait's arguments before the call and forgets once it logged
  the whole batch; a record not in exactly the form steward writes (a UUID, and the wait in integer
  milliseconds below a JavaScript timer's bound) is no record. Orca-ide 1.4.269 keeps a
  check's answer under its id (30 days, 10 000 at most): the same check again answers the same batch, waits
  with the first while that one waits, or answers none once it was cut off or timed out, and other
  arguments are refused. So a batch the pull holds, a wait cut off (`until`), and a pull that dies before
  it logged the batch leave the id on record, and the next pull asks again under it, as first asked, and
  logs what no event records yet. Another CLI (an upgrade, a restart onto another app, #631) asks it with
  other arguments, as Orca's fingerprint covers the params a CLI sends, which orca-ide 1.4.310 refuses
  (`request_mismatch`) before it reads anything; its take marked the batch read in the transaction that kept
  its answer, so the pull takes the Run's history (`check --all`, its 100 newest, read or not), oldest
  first, as the batch it took: it holds the Run, logs what no event records yet or holds the id on record as
  for any batch, then forgets the id and takes under a new one (#639). Heartbeats are left out
  there: a `worker_done` marks its dispatch's heartbeats read, so the history holds ones no pull took, and
  the next heartbeat says what a lost one would. An id whose wait Orca's own death cut off (a crash, a
  kill), orca-ide 1.4.310 to 1.4.317 refuse at every retry (`operation_unknown`), as they keep its receipt
  `pending` for good, while a retry of a wait still in flight joins it, and an orderly stop settles it as
  cut off. It took nothing, as Orca commits a take with its receipt, so the pull forgets it and takes under
  a new one, which finds all of it unread, oldest first; asked again for ever, it left the Run without a
  waiter for hours, each message nudged for and unread (#772).
  A drain's pull, which never waits, asks a check on record that did not
  wait again as any check, and one that waits (the watcher's, say) only for as long as a check that does
  not wait takes it, plus 3 s, so a slow CLI start still reaches Orca; a check it cuts off stays on record,
  held. Steward's own
  acknowledgements, not Orca's, decide what the coordinator processed. A message of a lane whose
  `lane.dispatched` is not written yet holds the pull. That is a
  message of no dispatch on record while an Orca lane's start is in `worker-start`: its launch record names
  the Run, which the start records just before `worker-start`, and no dispatch, and its lane lock is held,
  as the start holds it until it records the dispatch, however long the agent's readiness takes. A start
  still in its checkout or Orca's rescan has no worker that could have sent anything, so it holds nothing. A
  message of a lane whose lock is still held after the watcher's wait (60 s, a retire waiting for Orca's
  removal) holds the watcher's pull too, rather than refuse; a drain's pull refuses, naming the lane, as any
  command does (#127). A watcher holds quietly; a drain says on stderr what it held (#140). Orca wakes
  the coordinator's terminal for a Run message ("You have 1 orchestration
  message") that lands while no waiter waits for it, and, in orca-ide 1.4.269, 2 s after any other message
  but a heartbeat that is still unread then, as a message uses up the waits it wakes (#547). So `watch inbox`
  keeps a waiter there and is its only consumer: its pull is a consuming `check --wait` of up to twelve
  intervals (120 s at the default, as Orca's own), which takes each batch as it lands, and it waits again
  once it logged the batch. Once the log holds an entry no delivery holds, however it got there (a lane on
  this host that logged its own `lane.done`, a heartbeat logged as an `inbox.message`), the pull returns on
  the first batch that holds a message other than a heartbeat; not on one of heartbeats only, which keeps
  its waiter on the Run.
  Until such a take comes, the pull waits on only until one interval after it started, so the entry is
  delivered within that interval and the watcher's next tick, due by then, waits again at once. An entry no
  Orca message brings (a plain lane's report, while the pull is Orca's) ends the long wait at the next
  interval it finds it, so it too is delivered within one. `inbox drain` leaves the pull to the watcher while one runs on this
  host, and to any pull under way. A `--peek` waiter holds off the nudge for a message that lands as it
  waits, as any waiter does (orca-ide 1.4.310's pointer `deliver` types nothing while a waiter of no type
  is on the mailbox). So the pull starts a holder, the same wait as a `--peek` of up to twelve intervals,
  whose answer nothing reads and which marks nothing handled: halfway through each long wait, and at once
  on each batch it is handed, before it logs it (#634). The watcher keeps the holder past the wait's
  timeout and past the tick, and a tick whose pull logged all of the batch that started it is followed by
  the next at once, with no rest of its interval. A tick whose pull holds its batch (such as a lane's
  message while its start has not recorded the dispatch), or that fails, rests its interval as before, the
  holder held through it, so the batch is asked for again, and the lease read, once an interval. So a Run
  message that lands as the next wait starts, while the pull logs a batch (as it waits for a lane's lock
  that `lane done` holds from its send to its event), or while the tick delivers it, wakes the holder and
  stays unread for the next wait, which takes it (#30, #634). Any other end of a pull,
  a tick that starts none, and the watcher's end close it; a Run with a holder left stays kept, and a Run
  kept with no live lane gets none, so its pulls end with no steward wait on it. A watcher killed outright
  leaves its holder and its wait running until they time out. What still gets a nudge is under Known
  limits. A message whose text
  holds a secret-shaped string, or a surrogate that stands for no byte (Orca's JSON may hold one), is logged as
  that rule withholds it, a list (an ask's options) item by item, so it can never stall the inbox; `lane check` and `lane ask` print it as logged. The sender holds the lane lock from its
  Orca send to its own event, and the reader takes it before it looks, so no message is logged twice, and
  two coordinators never both answer one ask; `lane reply` also refuses when Orca answers `duplicate` (the
  ask was answered with `orca-ide` directly or from another machine), since the lane gets that answer. A worker can run its first lane command before
  `worker-start` returned to the coordinator, so lane commands wait up to 30 s for `lane.dispatched`. An Orca lane resolves its project from its worktree's place under the root and
  its lane from the worktree, since Orca, not steward, sets the worker's environment. `lane retire` stops
  the worker (`worker-stop`), then releases it (`worker-release`, which closes a settled worker's still
  idle agent terminal; Orca keeps one it counts as taken over by the user, and answers `retained` for it even
  once it is closed, so the retire then asks Orca for that terminal (`terminal show`), and while it still runs
  (Orca neither forgets its handle nor shows it with an `exitCause`), closes it itself (`terminal close`, then `terminal show` again to confirm it is gone), as the worker is stopped and only its idle agent is left there; it closes only the terminal on the lane's launch record, and only while Orca shows it at the lane's recorded worktree, and when it cannot close it, keeps everything and stops the lane, naming the terminal in one line (`lane.stopped`, exit 1, as for a dirty worktree, so `watch lanes` never takes it for dead); a failed start records its terminal with its dispatch for this, and a lane with no terminal on record (an older failed start's, or a start whose answer named none) is kept the same way until the owner closed it and says so with `--agent-stopped`; a `worker-stop`, `worker-release` or `terminal show` that fails keeps everything and stops the lane the same way, naming what Orca answered as text steward did not write, and a retire or resume again with `--agent-stopped`, once the owner stopped the agent, goes on whatever Orca answers or whichever terminal it cannot close, as on plain; a `worker-stop` Orca answers `dispatch_not_found` (Orca restarted, or forgot the dispatch), or a `worker-release` it answers `dispatch_inactive` (a stop it could not confirm, `stop_unknown`, #544), or a `worker-stop` it answers so (orca-ide 1.4.305 stops a worker once, and refuses a second stop of one it could not confirm, as every retire after one that kept the tree sends, #574), leaves no worker of it to release, but its agent's terminal may still run, so without the flag the retire or resume goes on only once Orca shows the terminal on record gone, or steward closed it and Orca then shows it gone, and a lane with no terminal on record is kept the same way until `--agent-stopped`; a retire or resume whose `worker-stop` never ran, as steward refused it (outside the coordinator's terminal, say) or the Orca CLI did not start, records nothing), keeps a dirty or unpushed worktree as on plain, and otherwise removes it through Orca; when Orca's `worktree rm` gives no answer in time, an answer steward does not read (`removing`) or any failure but Orca having no record of it or a removal git refused, the retire stops the lane and keeps the worktree, so it is retried rather than leaving the worktree registered in Orca; once Orca answered that it ended a removal git refused, which every retry gets alike, the retire deletes what is left itself, Orca keeping its record of the tree (#118, #275). `doctor` checks the
  installed CLI's `worker-list` (and, in an Orca terminal, `check --all`, which marks nothing read) output
  against the fields steward reads, names a missing one, and warns when a sample has no rows to check.
- **Lane ids are steward's own on both backends.** `lane start` makes a `lane_<ulid>` before it touches a
  worktree, so the checkout refusal, the snippet blobs on `lane.started` and the default
  expectation all name the lane. Under Orca the task id and dispatch id exist only after `worker-start`;
  they are recorded on a `lane.dispatched` event as attributes of the lane, and messages that carry them map
  back to it. Every `steward lane …` command accepts either the lane id or the Orca dispatch id.
- **Known limits (phase 1).** These are the trust boundary of today's workflow, not new exposure, and the
  owner may tighten them later:
  - Lanes run as the owner's user with no OS sandbox. A Claude lane's `Bash` entry is unrestricted (so,
    unlike a Codex lane, it can also change the repo's git config), and the repo's `setup` (for example `pnpm
    install`), which the lane runs as one of its own commands, runs the checked-out PR's lifecycle scripts.
    Today's Orca workers already run repo code under `bypassPermissions`, and PRs come only from the owner's
    own lanes on private repos. An OS sandbox is a later decision.
  - A Codex lane's sandbox guards against an agent's mistakes, not against a hostile agent (#455). Its network
    grant (`permissions.steward.network.enabled`, as `network_access=true` was) lets it connect to every Unix
    socket on a path it can reach, and several run commands as the owner, outside the sandbox: on Linux, the
    session bus (`systemd-run --user`) and the compositor's IPC (`niri msg action spawn`), both reached from
    the sandbox on codex-cli 0.166.0 (2026-11-08; reached, nothing run); and every tmux server but its own
    project's steward server in `<root>/local/tmux` (above). That includes the owner's default one; the `-L`
    servers in tmux's directory of a project's lanes started before #449, while one of their sessions runs;
    and every other registered project's steward server, in that project's root, which only that project's
    lanes deny (a lane reached one from the sandbox on codex-cli 0.166.0, 2026-11-09). Tmux's directory stays
    open because Codex masks a denied path that does not exist yet with a read-only file there, on the host's
    filesystem, for the whole run (codex-cli 0.166.0, 2026-11-08): denying `/tmp/tmux-<uid>` before the
    owner's first tmux since boot would keep the owner's tmux from starting while any Codex lane runs. The
    lane needs the bus and the ssh agent, for gh's token in the keyring and the signing of its commits, so
    they stay open; Codex's proxy mode (`features.network_proxy`) would refuse every Unix socket and break
    both. This puts a Codex lane on the same footing as a Claude lane, which runs as the owner. On macOS,
    Codex's Seatbelt profile with network on and no proxy allows all outbound traffic, Unix sockets included,
    and the profile's deny becomes a deny of file reads and writes there; Codex guards its own daemon's socket
    directory with a separate deny of `network-outbound` too (codex-rs/sandboxing at rust-v0.166.0, read, not
    run on a Mac). So on macOS the tmux deny may not stop a connect, and a Codex lane may still reach
    steward's tmux server.
  - The vault's password in the OS keyring (#447) is readable by every process of the owner's uid that
    reaches the session bus on Linux, or the login Keychain on macOS, as the owner's own `secret-tool lookup`
    is: a Claude lane, which runs as the owner, and a Codex lane too, whose network grant reaches the session
    bus (above; probed with `codex sandbox`, codex-cli 0.166.0, in workspace-write: `NameHasOwner
    org.freedesktop.secrets` answered true; with network access off, the connect fails with EPERM).
    Steward cannot refuse a lane's own `secret-tool`. The password opens the whole agent vault, outside
    `agent_prefix` too, so keeping it there trades that for autonomy. The agent vault's own password, never
    reused (§6.5), bounds
    what it opens; `steward secret forget` and a new password end it. Codex's macOS sandbox (Seatbelt) and
    the Keychain were not probed.
  - A Codex Orca lane runs on its role's set (C2, #514), as a Claude Orca lane does (B5, #389), plus
    `codex_tui`, the thread and worktree server interactive Codex adds of its own, which no flag turns off
    (C1); its `lane.started` names it (`agent_mcp`, §7 item 6). What its tools reach from a lane was not
    run. C2's launch ran on the owner's real Codex login in C9 (#526), on a scratch Orca; not on a Mac.
  - A Codex root session (`steward root --agent codex`) runs on the coordinator's set as a Codex Orca lane
    runs on its role's (C3, #516): on a `CODEX_HOME` of its own in the root, whose `auth.json` links the
    owner's login, plus `codex_tui`, which `root.started` names (§7 item 4). Like C2's launch, it ran on a
    scratch Orca on the owner's real Codex login in C9 (#526); on the plain backend not, nor on a Mac.
  - A Codex root on the plain backend has no wake: nothing makes an idle one take a turn, which
    `steward root --agent codex` says as it starts there, naming the Orca route below; it still starts.
    Orca's nudge, which wakes an idle Codex coordinator there (C1, #512), does not exist on plain; `$monitors` is gone under the root's own flags
    (`-c features.plugins=false`); and a `steward watch inbox` line, held by a background terminal of the
    root's shell tool, reaches the model only when a turn polls it (§7, Verified vs assumed). So such a root
    drains only when a turn starts, the owner's prompt or a turn still running. Remedy: a Codex root runs on
    the Orca backend, with no inbox waiter, so Orca's nudge wakes it. On plain it would close only with
    something that types a wake into the root's terminal, as Orca does, which none has built or tested: C5
    built the Orca route alone, whose wake is an Orca message to the root's Run, so `steward root` arms the
    watchers only in the root's Orca terminal, and on plain this limit stands.
  - The log does not authenticate messages: a lane that can write it (a Codex lane) can address a
    `lane.message` to any lane, including a Claude one, which reads it at its next `lane check` or
    relaunch. Authenticated delivery is a later decision.
  - A redispatch starts an agent only for a lane the lease's release vouched for, from the start whose
    digest it carries (above), and lanes never write the lease: no command of steward's a lane runs pushes
    `refs/steward/lease`, and no lane is briefed to. A lane that pushes it itself, with the owner's GitHub
    credentials, which a lane's `git push` uses, could write a release that vouches for a lane and a start
    it wrote in the log, and so have its own brief redispatched as a Claude lane on the next machine.
    Protecting `refs/steward/*` on GitHub, so only the owner's machines' steward may update them, would close
    it; that is a repository setting the owner decides.
  - A vouch is used before the redispatch's agent starts (above), so a redispatch cut off between the two,
    by a crash or a refused start, leaves the parked lane unredispatchable anywhere: its refusal names the
    new lane, which never ran, and, as its launch record shows no agent launched, `steward lane retire` of it
    and then `steward lane start` with the lane's brief. One cut off before it used the vouch refuses
    too, naming the new lane, until its retire; then a redispatch again starts the lane. It fails closed by design; a lane's own
    `lane.started` and `lane.parked` in root's form still make the log show the old lane parked, and
    `steward now` lists it with its command, which the redispatch then refuses.
  - A lane, Claude or Codex, can move any local ref of the repo, `main`, tags and other lanes' branches
    included: a Claude lane has no sandbox, and a Codex lane's sandbox writes the repo's whole `refs` and
    `logs`, and its `reftable` in a reftable-format repo (`git_dirs`). The grant is not narrowed to the lane's
    own branch (#158): fetch writes every remote-tracking ref, `stash` and `notes` need the refs root,
    `pack-refs`, maintenance or `fetch --prune` outside the sandbox would remove narrower directories under a
    running lane, and a planted symlink would turn them into a path outside the repo, while the default Claude
    lane would stay unsandboxed anyway. A Codex lane can create and update refs but cannot delete one in a
    files-format repo (#165): a ref deletion takes `packed-refs.lock` in the git directory's root, which is not
    granted, because granting it would also grant `config` and `hooks`, which stay read-only. So any git
    operation that has to delete a ref fails or leaves it behind: `branch -D`, `branch -m`, `fetch --prune` and
    the last `stash pop` or `stash drop` fail or leave their ref. Git 2.98.0 deletes a pseudo-ref without that
    lock (#895), but with an older git a rebase, cherry-pick or revert, with or without conflicts, leaves
    `CHERRY_PICK_HEAD` (a rebase also `REBASE_HEAD`, a revert `REVERT_HEAD`), and `git status` reports it still
    in progress and the next commit can take the picked commit's author; a merge leaves `AUTO_MERGE`. These
    pseudo-refs lie in the lane's own git directory, which it writes, so a Codex lane's preamble tells it to
    remove them after each such operation, harmless where git already did, with a `find … -delete`, as Codex
    refuses `rm -f`, and to avoid the rest (#167). Codex's macOS sandbox (Seatbelt) grants the same writable roots
    as its Linux one, so the limit and the remedy are the same there. A reftable-format repo has no such limit,
    because every ref write stays under `reftable`.
  - A repository that borrows objects from another (`objects/info/alternates`, as `clone --reference` or
    `--shared` writes it) starts no lane: a lane may write that file, so steward cannot tell the owner's
    from one a lane planted (#216), until a person copies the borrowed objects in and deletes the file, as
    its refusal says.
  - Steward reads the owner's git config as git does, each include followed, but refuses, by name, a setting
    or include line git reads from a file a Codex lane writes though it cannot write that config: below
    `state/`, `local/cache`, `local/t` or a lane's tree of any project registered on the host, or in a git
    directory's store, reflogs, LFS objects or worktrees, judged by each directory of the path git names as
    well as the file (`owngit.settings`, #429). It reads the registry for that only where the config git
    reads holds an include line, matched or not, and then refuses while it cannot read it. It follows an
    include into a temporary directory every process may write, `/tmp` or macOS's per-user `TMPDIR`, which a
    Codex lane's sandbox writes too: the owner should keep no included git config there. And its gits that
    compare or write a tree read the owner's global and system config as every git of theirs does, each
    include followed, unjudged (#132). For either to matter, the owner's own config must point an include
    there, or where a lane writes.
  - An owner's `includeIf "hasconfig:remote.*.url:"` that sets how a tree compares matches, for steward's
    gits, on the URL steward asks origin by alone, never on the repository's remote URLs as the owner's and
    the lane's own git do, as before #429: such a setting may apply to steward's checkout and count of a
    lane's tree and not to the lane's own git, or the reverse.
  - A link check and the git it guards are two steps (#269). The start's gits in `src/<repo>` run while other
    lanes of the repo are live, whose sandbox writes the shared `objects`, `refs`, `logs` and `reftable`, and
    the watcher's `git log` runs while its lane is live: a link swapped in below them after the check leads
    that git out of the repository. Retire and resume run theirs only once the lane is stopped, but a process
    outside what the stop reaches (one that called `setsid`, one in another window of the lane's tmux session
    that ignores SIGHUP, a `nohup` child of an Orca terminal) may still swap one before those gits or Orca's
    `worktree rm`, which deletes by name. Only steward's own removal is closed: it deletes the tree and its git
    directory itself, never through a link (#214).
  - The check of a file an owner's include names comes after git read it (#429): a lane may swap that file,
    or a directory on its path, for a link once git read it, which is closed where that path passes a
    directory a lane writes (`owngit.lane_written` judges each), but not for a link of the owner's that
    leads into one: a lane may swap the file it leads to, or a directory on the way there, for a link to
    one of the owner's once git read the lane's, and the check then finds only the owner's. Nor, where git
    reads a `hasconfig:` include, for a file an owner's include names where a lane writes, which a lane
    gives a remote's URL while git looks for the URLs that include matches on, and takes it out again before
    git lists that file's lines, a step later in the same git.
  - On a host that refuses git's heap bound (macOS), nothing bounds the memory of steward's gits (#229): a
    file a lane wrote that git reads whole, such as a sparse loose ref or tree's HEAD, or a commit-graph or
    multi-pack-index chain, and a loose object or pack entry a lane wrote whose content inflates past memory,
    such as a commit a ref of its names, can each take all of the host's memory in the git that reads it;
    `doctor` warns (`git.heap`).
  - Under Orca, nothing steward controls bounds Orca's reads of the files lanes write in the repo's git
    directory and trees (#233). Orca's own process and the git it runs read them (the registrations, the
    trees' `.git` files, the refs a HEAD names, and more) without steward's bounds, and a lane can plant them:
    every lane its own tree's `.git` file, its own registration's files and any loose ref, and a Claude lane,
    which has no sandbox, those of any registration. Made a sparse file of any size, such a file can take the
    host's memory in Orca's process or its git. Made a FIFO, it can block Orca's read forever, and while Orca
    is blocked it may not see new trees, so lane starts in that repo, which wait for Orca to find their tree,
    can refuse. Steward refuses a link in a registration before it asks Orca's `worktree rm` (above), but Orca
    reads these files at other times too, and steward cannot bound a process it does not run. #233 records
    what one Orca version was read to do. `doctor` warns whenever it needs Orca (`orca.reads`).
  - Case twins. On a filesystem that folds case and normalization (a `chattr +F` directory on a casefold
    ext4 or tmpfs, or macOS's default APFS), two refs whose names differ only in case, such as `steward/x`
    and a kept `Steward/y`, share one loose file or directory, and so do their reflogs: git reads and writes
    the one through the other, while its packed lookup and its listings go by the bytes. A start refuses before it
    makes anything when a ref it reads or writes, or its reflog, opens another's (`gitfetch.unfolded`), and
    steward starts no lane that needs such a ref until a person resolves the twin; a start that needs no such
    ref goes ahead. Steward gives no automatic fix, neither a command nor words to follow: every git command
    that repairs a twin (`pack-refs`, a ref deletion) or removes what no pack holds (a reflog, a symbolic
    ref, a directory) follows links, and a lane can plant one at `refs/`, `logs/`, `packed-refs` or any
    directory under them, before the refusal or after it, so a repair would change another repository or a
    file outside this one, as a removal of a tree by name would through a link on its way (#176).
  - A retire or resume of a lane with a checked-out submodule fetches, into a store it then discards, each
    branch tip of its GitHub repo that the clone lacks, with its history down to the commits the clone holds,
    before it counts the submodule's commits (#464), and so fetches it again on every retire and resume. A
    clone of every branch at full depth fetches only what the branches gained since the setup, a branch
    created on GitHub after the setup included, and nothing while they are unchanged; a `--single-branch`
    clone also fetches the other branches' own commits. A shallow clone (`shallow = true`, `--depth`) never
    fetches its own branch's history below its depth boundary, but a branch that forks below that boundary
    brings its whole history, down to the root: 5.5 MB (5,530,463 bytes) in a probe whose one other branch
    held a 5 MiB file.
  - A clean checked-out submodule at a commit that only tags reach whose tag and commit its clone both lack
    is refused, as "N commits not pushed" (#464): the check lists every tag of its GitHub repo but fetches
    none, and subtracts a tag by its commit, so a tag whose commit the clone lacks subtracts nothing, while
    one whose commit it holds counts the commits below as pushed, the tag itself held or not. A shallow or
    `--single-branch` clone lacks a tag's commit beyond the history it fetched, and any clone lacks a commit
    pushed to GitHub after the setup, and so a tag on it; a tag on the commit itself still counts it as
    pushed. No work is lost, and a submodule whose repo has no tags is unaffected. The owner pushes a branch
    that contains the commit, or, as the refusal says, removes the tree's directory and its git directory by
    hand, then retires the lane.
  - A clean shallow submodule (`--depth`, `shallow = true`) at, or holding in its reflogs, a commit that its
    repo's default branch does not reach, only another branch or a tag, is refused, as "N commits not
    pushed" (#470): the clone holds no history down to the commit from that branch's tip, and steward asks
    GitHub only whether the default branch reaches it, never deepening the clone. No work is lost. The owner
    merges the commit into the default branch, or deepens the clone (`git -C <path> fetch --unshallow`), or,
    as the refusal says, removes the tree's directory and its git directory by hand, then retires the lane; a
    setup that clones the submodule at full depth avoids it.
  - Orca's nudge still reaches the coordinator's terminal in a few windows of `steward watch inbox` (#634,
    #30). Orca (1.4.310's pointer `deliver`) types "You have N orchestration messages" into an idle
    coordinator for a Run message that lands while no waiter of no type is on the Run. And a message wakes
    every waiter on the Run at once, the holder too (§2). So these still get a nudge:
    - a message that lands as the holder of the batch before it starts, which takes its CLI's start-up
      (0.2-0.3 s on a scratch 1.4.310: two messages 0.25 s apart drew a nudge, 0.4 s apart none). One
      such is a lane that, against its contract, still sends the `worker_done` Orca's worker brief asks
      for right after `lane done` (#637): Orca stores it as a `status`, which lands that CLI's start-up
      after `lane done`'s `worker_done`. Before the contract said `lane done` is that `worker_done`, every
      lane sent it: in the server's Orca from 2026-12-12 to 2026-12-15, 2 of 315 Run messages other than
      heartbeats landed within a second of the one before, both such a pair, and 1 of the 7 lane reports
      after #635 drew a nudge. Only the contract stops that send; no launch setting denies it. Codex takes
      a command rule only from an execpolicy file, which a lane's Codex home holds none of (`link_login`)
      and which no probe has shown to hold under its bypass mode, and a deny for Claude lanes alone would
      hold on one agent only;
    - one that lands after the holder woke and before the next wait takes what woke it, or once the
      coordinator's agent turns idle in that span, as the pointer then names what woke the holder;
    - one after a pull that ended in an error or Ended, which leaves no holder;
    - one while a pull holds its batch (a lane's lock, a start in `worker-start`), as the holder ends at once
      while a message is unread: 5 messages 5 s apart drew 5 nudges on a scratch 1.4.313 and 1.4.317 (#772);
    - one in the up to 10 s after a project's first Orca lane starts, as the watcher's last tick found no Run
      to wait on (#772).
    The cost is a stray prompt in the coordinator's session, a turn that finds its mail already delivered;
    the message is never lost, as the watcher still takes and logs it. Only Orca can close these windows: a
    waiter that a delivery does not end, or a Run consumer whose life keeps the pointer off (#30's asks).
  - A lane that asks gets Orca's pointer ("You have 1 orchestration message") typed into its terminal for
    the coordinator's reply. When the coordinator's agent was not in a turn as the question was taken, it
    also gets one for Orca's notice on the ask ("Your coordinator stopped without answering your
    question"). Orca types them even once `lane ask --resume` has read that mail (#634; a scratch 1.4.310
    with stand-in agents, not a real Claude, and none of these notices on the server's Orca in the two days
    read). Typed while a stand-in lane worked, the pointer waited as queued input in its terminal at its
    Stop, which came right after `lane done` for its last turn. A real agent would likely take it as a new
    prompt and spend one short turn on a check that finds nothing; no run showed a real agent do so. The
    likely cost is at most one such turn per answered ask; nothing is lost or repeated. Steward cannot keep
    it off without a waiter on every lane's mailbox, which would also keep off the pointer that wakes an
    idle lane for its reply. The fix is Orca's: drop the pointer for mail a question's resume already read.

**Script → subcommand map.** The generic scripts come from the inventory; the FreightClaims-only
scripts move to the project skill and plugins.

| Today | Becomes |
| --- | --- |
| worker-start by hand + `worker-specs/*.txt` + resume line 3 | `steward lane start --kind author\|gate\|accept\|investigate --pr N --issue N --model M --effort E --spec - [--expect …]`. It stores the brief as a blob, prepends the project preamble and the lane contract, appends the project's rule snippets (§1) after the brief, prepares the checkout (above), whose `setup` the preamble has the lane run first, starts the lane through the dispatch backend (Orca `worker-start`, or the plain backend), and records the lane id, task, dispatch id (Orca), terminal, worktree, model and backend. Before it makes anything, it refuses past the host's memory limit (below), or past `[lanes] max` slots in use, a slot being that of a live lane this host started or of its unfinished start; both counted under one lock for every project on the host, and counted again under it as the lane's launch record takes its room, so two starts, of two projects too, never both take the last. A start so refused changes nothing: it stops no lane, writes no record and dispatches nothing. A resume takes the room of the lane it stops, and counts again after that stop: whatever refuses the resume once that lane's worktree is detached (the hand-over's own end, a fetch, that second count, as when a start took the freed room before the resume's record, the record's write, the checkout or the launch) is printed, then logged as `lane.refused`, each whatever the other does. It says the lane is stopped, the branch and commit its commits are at, and to run the resume again once the cause is put right, and once the new lane is retired where the refusal leaves any of it; one that cannot be logged says that the new lane's record may hold a slot until its `lane retire`. Where the launch failed but the new lane's agent may run, it may have committed too, so the refusal names that lane and `steward now` instead. What fails once the agent runs (the plain backend's `lane.supervisor`, the old lane's `resumed_by`, the expectation) refuses nothing: the start warns, naming the lane, which stays live. A resume killed there says nothing: `steward now` lists the old lane as stopped for `lane start --resume`, and the killed start, which is retired before the resume runs again, under "Unfinished starts", or as a live lane once its `lane.started` is logged. With no `max` set, no slot is refused and the cache is not read. |
| re-dispatching after a reboot or move | `steward lane redispatch <old lane> [--head <sha>] [--model <m>] [--effort <e>]`: for a lane the lease's release vouched for, the brief its vouched `lane.started` names + one resume preamble, with that event's kind, repo, PR, agent, model and effort (§2), on the lane's pushed branch from its base, a PR's read from origin, at exactly the head its park recorded (an investigate on a PR, on no branch, the one it started at), or the one `--head` names, in a fresh worktree; a gate on the head its brief names, which `--head` cannot change; it refuses a lane that is not parked, a branch or a PR whose head moved, and a lane redispatched already (its vouch used, naming the new lane, as `lane start --resume` records `resumed_by`) |
| `resolve_lane.py`, `live_lanes.py`, `lane_sample.py`, `worker_status.py`, `worktree-free.sh` | `steward lane list\|show\|resolve\|free\|cpu`: one worker-list parser (the inventory found six that disagree) |
| `retire-worker.sh`, `sweep-retired.sh` | `steward lane retire <lane>` and `steward lane sweep [--no-release]`, using the union of both scripts' safety tests |
| `orca_inbox_monitor.py` | `steward watch inbox` (either backend) |
| `drain.py`, `show_msgs.py` | `steward inbox drain [--ack <delivery>]` |
| `lane_stall_monitor.py` (+ the unpushed-commit check from `lane_watch.py`) | `steward watch lanes` |
| `expect.sh`, `expect_watch.py`, `expectations.done` | `steward expect add\|close\|list`, `steward watch expectations` |
| `gh_snapshot.py` (the only poller) | `steward watch github` (below): one batched GraphQL request a tick for every `watch = true` repo, and one more for the checks it leaves out, so no REST and no ETag, writing the cache's `prs` mirror, with transitions written as events |
| `pr_monitor.py` | `steward watch prs`: the same SNAPSHOT/CHANGED/ALERT lines, including HOST-MEMORY |
| `ghs` | `steward pr is <N> merged\|green\|moved\|gated…` (0 for yes; each other answer has its own code, never a refusal's 1 or a usage error's 2) |
| `pregate_check.sh`, `gate_state.py`, `codex_state.py` | `steward pr ready <N>` (#359): one shared gate/Codex/CI classifier (the inventory found 3 to 4 copies that diverge) |
| the hand-typed `steward-merge` merge block | `steward pr merge <N> --record <file>` (#542): `pr ready`'s checks and the merge record's (an issue link, net lines, no attribution, no issue the merge closes (those GitHub links to the PR, and those a closing keyword in the record or the title links) that one of them only refs, each issue by repo and number, no control or format character in the record or the title, no secret), then `gh pr merge --squash --match-head-commit` at the head they read, the title and number the subject as one argument, refused when the base branch or its SHA, the head, the title, the body or the linked issues changed since |
| `pr-check-watch` | `steward pr wait <N> --head <sha> [--timeout <d>]` (below): reads the github watcher's events and the `prs` mirror, never GitHub, instead of polling privately every 15 s |
| `gate_ledger.py`, `ledger/` | `steward gate record\|dispose\|show` |
| `heavy` | `steward heavy -- <cmd>`, `steward heavy pause\|resume` (above, Heavy runs) |
| `locks/dev-stack*` mkdir protocol | `steward lock take\|drop dev-stack` (flock + holder event) |
| `sweep_orphan_processes.sh` | `steward sweep processes` (dry run by default; exact PIDs only) |
| STATE.md head and log | `steward now`, `note`, `pin`, `decide`, `ask-owner`, `case` |
| RECEIPTS.md | `steward release open\|receipt\|status\|rc\|tagged` |
| reports/*.md written by lanes | `steward report write\|append\|attach\|show\|list` (lanes bank sections as they go) |
| SECRETS.md, `secret-tool` calls in scripts, the BWS token on stdin | `steward secret run\|set\|get\|list\|show` (§6.5) |
| `prod_watch/pwlib.py` runner (ALERT/CLEAR/EVENT with state) | `steward watch checks <group>`: a generic check runner. The FreightClaims checks (health, api, signin, inbound, outbound, jobs, forms, takein, plus a new containers check) become project plugins declared in `project.toml`. |
| `prod-legacy.sh`, `zitadel-mail.sh`, `prod_ro.sh`, `launch-oneshot-*` | Stay FreightClaims-only, in the project skill. The finished one-offs (`identity_watch`, `smtp_flush_watch`, `watch-runs`, `report_window_check`, `pr_watch`, `lane_watch`) are archived, not ported. |
| `~/.codex/config.toml` `[mcp_servers]`, `~/.claude.json` `mcpServers` (global, inherited by every lane) | `steward mcp list\|render\|elevate`, `steward launch --role <r>`, `steward root`, `steward secret header NAME=<entry>[:field]…` (§7) |
| worker_done, ask and heartbeat through `orca orchestration` | `steward lane done\|ask\|heartbeat\|escalate\|check` (either backend) |
| — | `steward init`, `doctor`, `backup`, `search <text>` (FTS5), `view`, `import freightclaims`, `lease`, `handoff`, `resume` |

**Monitor protocol.** It is compatible with both the Claude Monitor and Codex `$monitors` (which, C1 found,
is the owner's plugin and does not exist under a Codex root's own flags, §1); a Codex root's watchers run
with `--wake` (below). Each
`steward watch …` is a long-running process that prints **one flushed line per event**, edge-triggered,
and never repeats an unchanged state:
- The line format is `<TAG> <subject> <short text>`, for example `DELIVERY d_123 2 worker_done,question`,
  `ALERT CI-FAILED #1979 …` or `OVERDUE exp_… "#1966 gate verdict"`. The subject is a stable id, so a reader
  skips one it has already handled: delivery is at least once.
- Every line is also an event: a tick first writes each change it finds as an event of the watcher
  (`monitor:<name>`), and then prints every such event of this host after the watcher's cursor, moving the
  cursor past each line as it prints it.
- Each watcher keeps a heartbeat and that cursor in a machine-local state file
  (`<root>/local/monitors/<watcher>.json`, written by temporary file and rename),
  not in the disposable cache, so a re-arm resumes where it stopped even after a cache rebuild; the cache's
  `monitors` table is read from these files. This is required because Codex monitors end at 30 minutes and
  Claude Monitors are re-armed on expiry. A watcher killed between printing a line and saving its cursor
  prints that one line again when re-armed, with the same subject; a SIGTERM or SIGINT stops it between
  ticks, so a stop repeats nothing, and ends the tick's Orca call at once, so a stop never waits for the
  inbox's pull.
- Stderr stays visible. A tick that fails, in its own work or in printing its lines, says so in one line and
  is retried on the next; a failure both meet (an unreadable log file) is one line. A tick waits silently
  for a cache another process has locked, and past the cache's bound (30 s) prints one line, `skipped a
  tick`. Ticks start an interval apart (`--interval`, 10 s), and a tick may wait for a change past its
  interval (the Orca inbox's pull).
- The first line on start is `START <watcher> <cursor>` (the id of the last line's event, or `-`), which
  proves the watcher emits. A watcher logs no event of its own start or stop, as no reader needs one (#765):
  whether a watcher runs is read from its lock alone, which the kernel releases however the watcher ends, a
  SIGHUP's default action and a kill -9 too (#174, #761). `steward now`, the viewer and the coordinator's
  `doctor` (`watchers`) say running or stopped by it; `now` and the viewer show its last beat, from its file.
- A second copy of a watcher for the project on the same host refuses to start. It retries the first's
  lock for a second before it refuses, since `inbox drain` probes that lock for an instant. One armed for a
  root (below) waits for the lock however long another holds it, as the one its root's predecessor armed may
  be ending a tick, an inbox pull of up to 120 s among them, but ends once its root ends meanwhile, never
  starting (#540). It refuses, after that second, only beside one armed for the same root, whose pid the
  lock's file names: a twin, armed while the first still started, would take over once a handoff stops that.
- Watchers that act on shared external state (`github`, `inbox`, `checks <group>`) refuse to start without the lease
  (§6.2): each reads it from origin as it starts and then again every 10 seconds at most, or every tick
  where its ticks are further apart (`github`'s minute), but once 10 minutes have passed since the read that last found it here, so a
  holder's last read never goes past them with none begun where its ticks hasten (the inbox's while its
  pulls log mail), each read in a thread of its own beside its ticks,
  which act on the last answer, so a slow or hung read delays no tick, nor a check's timeout or interval
  (#663); a tick it skips beside a read in flight is tried again once that read answers, so an interval
  longer than those 10 minutes acts on a fresh answer; on a host that does not hold it, it refuses with the LEASE line, or stops with it once a read
  finds that this host released the lease or lost it to a steal. A read that fails keeps what the last
  read found for 10 minutes at most, saying why once in its log: a watcher that read the lease here within
  them ticks on through the stall, and one that has not, or read it longer ago, skips the tick (#548), so
  one that lost the lease unseen (a steal or its own release while its reads fail, a change read and then a
  fetch or log that failed) polls beside the holder's for 10 minutes at most. One `steward root` arms
  (below) never stops for the lease: it holds its lock, so it reads as running, and skips each tick while
  this host does not hold the lease, which the root may take after it starts, saying why once (#540).
  **The phase 1 exception has ended (B9):** phase 1 had no lease and skipped every lease check, so only
  the lock refused a second inbox watcher, on its own host.
  Now dispatch, the merge check, both watchers and `doctor`'s lease flag check the lease, so a second
  host's watcher refuses too.
- **A Codex root's watchers (C5, #519).** A Codex root has no Monitor, and an idle one takes a turn only for
  Orca's nudge, which Orca types for a message to its Run that no waiter waits on (C1). So `steward root
  --agent codex`, in the root's Orca terminal, arms every watcher but `inbox` before it execs Codex
  (`arming.arm`): each runs `steward watch <name> --wake <pid>`, `<pid>` the root's, which Codex keeps
  through the exec, at the root in a session of its own, its stdout discarded and its stderr in
  `local/monitors/<name>.log`. In place of printing a line, such a watcher logs it once as an inbox entry,
  `inbox.line` (subject `line:<event id>`, or a fresh id for an owner request's OWNER or MET, which no event
  backs), then sends the Run the terminal coordinates (bound as `lane
  start` binds one, when none is) a `status` message naming that entry, its subject the line as a terminal
  shows it, cut as a lane message's subject, and marks the Run kept, so a drain pulls it. Its cursor moves
  past the line once the entry is logged, whether or not the wake is sent: the wake is best effort, sent up
  to 3 times, 1 s apart, then given up with a line in the watcher's log, so no line Orca cannot take holds
  the watcher before its later ones; the entry still reaches the root at its next drain, and one logged
  before the watcher stopped is not logged again. A pull takes the wake and logs nothing of it,
  as the log holds its entry: `inbox drain` delivers each line once, under `DELIVERY <id> <n> line`, however
  often its wake is sent. The entry carries the line, never the Orca message: once the root's agent quits,
  Orca types its nudge into the terminal's shell, whose command substitution runs the nudge's `orca
  orchestration check`, which takes the message and discards it (C5's spike, §7). Such a watcher ends once
  the process `<pid>` ends, whether the root exits or is killed, read through a pidfd (a kqueue off Linux)
  it opens as it starts, so a reused pid never passes for the root; each `steward root` start arms them
  again, and a new one waits for the lock of the one its predecessor armed, which ends within a tick. Its
  cursor persists, so no line is lost while no root runs: the root drains as it starts. `inbox` is never
  armed, as its waiter would keep Orca from nudging. One that stops while its root runs stays stopped
  until the root runs `steward adopt` (below) or starts again, and doctor's `watchers` line names it. Doctor tells the root's agent by the
  root on record, which the watchers were armed for last (`local/monitors/root.armed`, below), while it runs,
  else by `dispatch.agent`, the one `steward root` starts, never by its caller's: from a plain shell at a
  Codex root, its line names no `inbox` and no relay (#582).
- **A Claude root's watchers and its relay (#540).** A Claude Monitor ends at 30 minutes, so a watcher per
  Monitor cost the root a re-arm, and two wakes (the end, then `START`), every 30 minutes per watcher:
  the #538 audit counted 65% of the root's API calls for it. So `steward root` arms a Claude root's
  watchers too (`arming.arm`), every one, `inbox` among them, each `steward watch <name> --parent <pid>`:
  detached as above, so the end of the root's Monitor never reaches them, and ending with the root, but
  printing their lines to no one. The root's one Monitor runs `steward watch relay`, which prints each line
  of this host's watchers since its own cursor (`local/monitors/relay.cursor`), as each watcher prints it,
  and saves the cursor past it: no `START`, so the Monitor's end and its re-arm are one wake and one call.
  It holds no watcher's lock, only `relay.lock`, shared, so two relays at once (one ending, one re-armed)
  both run and only repeat a line, with its subject; doctor probes that lock to say whether one runs. A
  line counts as given once it is printed and flushed: a stop, which Claude Code sends after it posted the
  expiry notice and may land mid-read, ends the relay before its next line, never between a line and its
  cursor, so a re-arm neither repeats nor loses one; a watcher printing its own lines stops so too. With no
  cursor yet it starts at this host's last `root.started`, else at the log's end; with one, never before
  the start of the root that followed this host's last Codex root, whose watchers gave the lines until then
  as inbox entries. As the root starts it, the relay arms each watcher that does not run for the Claude root
  recorded last (`local/monitors/root.armed`: its pid, start time and agent), while that root runs: one that
  crashed, or a group of `[[checks]]` added since. It arms none while `arming.away` says why: this host's last
  `handoff`, which stopped them on purpose whatever it did with the lease (`--here` keeps it, and a project may
  have none), is followed by none of the explicit acts that take the project up here again: `run.started`, which
  `steward resume` logs, a `root.started` of `steward root`'s, or a `lease.taken` or `lease.stolen` of this host's;
  or the last lease this host's log holds is released or another machine's, in a project that still has one. One
  whose lock it cannot read it starts too, as `steward root` and `steward adopt` do (`arming.not_running`): that
  one fails alone and says why in its log. It starts each
  from a child that ends at once, so none is in the process tree the end of its Monitor ends, and each ends
  with the root (`--parent`). So the coordinator brings back a stopped watcher itself, by re-arming the relay,
  and doctor's `watchers` line says so. While the record names no live root (none runs yet, or a session
  `steward root` did not start, as `claude --resume` starts one), the relay arms none, so doctor's line names
  what does: `steward adopt`, run by the session that is to coordinate, or a start with `steward root`. An
  owner request's OWNER or MET line, which no event backs, such a watcher logs once as a `watch.line` (subject
  `line:<fresh id>`), as a Codex root's logs an `inbox.line`; the relay prints one only as the line this
  host's record holds under that id (below), so one a lane logs in that form prints nothing it did not give.
- **A session `steward root` did not start becomes the root by `steward adopt` (#593),** run in its own shell
  tool once the owner says that it coordinates. The root on record is in `root.armed` (`arming.claim`), for which
  `arming.arm` arms: there is one, or none, and no state between. `steward root` takes the record whoever holds
  it, as before, and now records a plain Codex root too, for which it arms nothing, so no second session adopts
  beside it. Adopt writes it once, as the last step that can refuse.
  - *Who.* The root is the agent's own process, never the command's shell: the nearest process above the command
    whose command line runs `claude` or `codex` (`environment.session`), by no variable, as a session inherits
    those; Claude by its versioned path too, which a session hands its tools. One directly above it counts as
    the same session only with the same arguments, as npm's `codex` hands the binary its own; with others it is a session whose tool started this one (`codex exec`), which is refused.
    Its start time is recorded with its pid, so a dead former root, its pid reused or not, holds nothing up, and
    the new watchers wait for the locks of those it left.
  - *One at a time.* An adoption holds `root.armed.lock` from its first check to its end, and the kernel frees it
    however that comes. Another waits a minute for it, then refuses; a session on record takes none.
    `steward root` waits for none of that. The two share one short lock, of the record's directory, round the
    logged start and the record alone, and round adopt's last look at the record before them (`launch._record`):
    an adoption that finds `steward root`'s record there refuses and logs no start, after which a relay would
    start, and one that wrote first is followed by `steward root`'s record, never written over it.
  - *Before the write,* in this order: it refuses in a lane or outside the root (the write gate); where no agent's
    process is above it, as in a sandbox that shows none; while another root on record lives; in a Claude session
    that does not run at the root, or whose folder steward cannot read, as it is not known to read the guard
    there; and in a Codex session that runs in the shared `codex app-server`, which outlives the session and
    serves others, so nothing could end with it, that does not run at the root either, or that started before
    its file there last changed, as Codex is only known to read it as it starts (`adopt._fit`). Its refusal
    names which of these it was, a hidden process too, then one step whatever the cause (`adopt._again`): quit
    it and start `codex --no-daemon` at the root, and trust the folder if it asks, once the root's file holds
    what that one needs; a key the owner set otherwise is named first.
    `--no-daemon`, as a plain `codex` joins a shared server that already runs, whatever the root's file says (0.177.4).
    Then what either agent's file lacks is written, and said; Claude's deny is one a running session takes up: a plain `claude` 2.1.346 in a directory with no `.claude/` asked through AskUserQuestion, and, once
    the deny was written there as it ran, told that a permission rule denied the tool (2026-12-14). A Claude whose
    own file cannot take its guard is refused; the other agent's file is a warning at most. Then it takes a
    lease no machine ever held. It refuses
    while another machine holds it or origin cannot say, never steals one, and leaves a released one, naming
    `steward resume`, as a plain take gives up the lanes a handoff parked. Last it logs `root.started` with
    `adopted`, from which a relay starts as from any root's.
  - *Refused or killed before the write,* the session is no root, the relay and doctor know none, and nothing is
    taken back: the guard, this machine's lease and a start logged once more are true of the next adoption too,
    which goes on from them. Only a kill or a failed write between the last two leaves that start. Where it was
    Codex's, the relay of the next Claude root starts at that root's own start, as after any Codex root, so a line
    an earlier Claude root's relay left unprinted stays in the log alone. The refusal says "you are not the coordinator" and names the lease when this machine
    holds it by then.
  - *After it* the session is the root, and what fails is a `warning:`. It starts each watcher that does not run
    for this root yet, by the root its lock's file names, so it also brings back a Codex root's, waits until each
    runs, and starts none while `arming.away` says why, which it prints with what ends that. One that cannot be
    started keeps no other from it. It names what the session keeps from its start: its MCP servers, and for
    Codex that no project notes were loaded. Run again in the root's session it says `ready`, writes nothing to
    the record, and does the same; only another machine's lease refuses it then,
    and all else is a warning: an origin, a `project.toml` or a guard's file that cannot be read.
  - Off Linux it reads the processes through `ps`, and the session's directory through `lsof`, as the rest of
    steward does; a real Claude and a real Codex adopted a scratch root so on a Mac (2026-12-14, #610).
- **The alarm outside the root (#545).** Every watcher lives in or under the root's session, so nothing in
  it notices the session stopping: the #538 audit counted seven such outages in 14.6 days, about 8.6 h, each
  ended only when the owner happened to look. `steward alarm on` places a user timer (systemd units
  `steward-alarm.service` and `.timer` on Linux, the launchd agent `steward-alarm` on macOS), which runs
  bare `steward alarm` every 5 minutes, by the Python `on` ran under, an argument of `/usr/bin/env`, as
  systemd runs no program whose own path holds a `$`, a quote or a backslash; `steward alarm off` removes it,
  `steward alarm status` says whether it is on, and `install` leaves it as it is (#594). They are the files
  `install --timer` placed before, so `on` replaces such a timer and `off` removes it, and one left alone runs
  on. `on` has the service manager run `steward alarm test`, which sends one notification, as it runs the
  timer's own, so in that environment and not the caller's shell: `systemd-run` on Linux, and on macOS an
  agent of its own, `steward-alarm-test`, which runs once at its load, so an `on` killed meanwhile leaves the
  timer whole and nothing that runs again; the next `on` or `off` removes it. Where the test fails, `on`
  leaves the timer, exits 1 and names the fix; where no service manager answers, it writes nothing. On Linux
  `on` writes where the user manager says it reads (`UnitPath`), and all judge the files it holds
  (`FragmentPath`), whatever `XDG_CONFIG_HOME` the caller has. A lane's `on` and `off` are refused: the timer
  is the host's. `off` stops the timer by its name, also without a file, and exits 1, keeping the files, while
  it is still loaded. `status` says `on` only while the timer runs and the programs it names are there, as a
  checkout moves and a Python is upgraded away. While the user manager holds the timer on Linux, doctor's
  `alarm` line, as `status`, WARNs when that does not hold, when `notify-send` is not on its `PATH` or when no
  notification service answers it (`GetServerInformation`, which shows nothing). On macOS, `osascript` succeeds
  even where macOS hides the notification, so only the owner's eyes prove it, and doctor has no such line. A
  run whose notification fails exits 1. The alarm reads each project the registry holds and raises a desktop
  notification (`notify-send`, or `osascript`'s `display notification`) naming the root of each whose
  lease this host holds (as origin says, or the log when origin cannot be read), or that has no arbiter,
  where for 10 minutes either no watcher has beaten (a monitor file's `last_beat`), which catches a root
  that ended (an Orca restart, a closed terminal or a crash) as its watchers end with it, or an inbox entry
  no acknowledged delivery holds has waited, delivered or not, which catches a root whose process lives but
  cannot act (a usage limit, a sign-in), as its watchers still beat. Every limit counts from when a live root
  could first act. An entry waits from the later of its logging and the start of the watchers beating now,
  which a restart resets, so a backlog that built while no root ran is the new root's to drain. The alarm
  notifies only once its runs have found the root down in a row across 10 minutes, so about 20 minutes after
  an outage starts, with the host awake and its clock unset between each two: ages are read by the wall
  clock, which runs on across a suspend, a reboot or a clock set while the monotonic clock does not, so a run
  whose wall clock moved over a minute more or less than the monotonic one since the last (launchd runs a
  missed interval at a wake) starts a new streak, which gives the root 10 minutes from it to beat and
  acknowledge. A run reads both clocks together, after the lease, the cache and the monitor files, so the
  length of its own reads moves neither an age nor the lead. A run that finds the root up, or does not check
  it (its lease elsewhere), ends the streak, and a time ahead of the clock, written before it was set back,
  counts as none. It repeats each run until the root runs or drains again, and writes nothing to GitHub; the
  sign-in or the usage limit itself stays the owner's.

**The phase 1 watchers.**
- `steward watch inbox` prints `DELIVERY <id> <count> <types>`, and `NOPULL <run> <why>` (`inbox.nopull`) once
  per Run and remedy, until a pull Orca answered leaves it out, when it cannot pull a Run of live Orca lanes
  or a kept Run (above): Orca's refusal names a new request each time, so a refusal alone says nothing new,
  but a Run whose last lane retires while the watcher runs is said again as kept, with its remedy (#153).
  A refusal that lasts is said once more, though a passing one was said before it, with a step that works
  while the watcher runs: once 30 ticks in a row (5 minutes at the default interval, past a restart of Orca's
  app) had their pull of the Run refused, and again only after a pull of it worked, or by a watcher started
  again, which says both lines anew. Ticks are counted and no time is compared, as time that passes with no
  tick, in a sleep or a restart, says nothing of a refusal; a pull that waited, or holds its batch, was
  answered and starts the count again, as does one Orca answered before it refused a later check of the same
  tick or gave it no answer, and one Orca did not answer at all does neither. A lone Run is pulled, so
  counted, whoever coordinates it; of several, one that Orca says another terminal coordinates is not. A
  watcher's renewal keeps the remedy it said, that step included, and starts the count again (#783).
  An inbox entry is a lane's `lane.done`, `lane.ask` or `lane.escalation`, or an `inbox.message`; under Orca
  the watcher first pulls the coordinator's mailbox into the log (above), so both backends deliver the same
  lines. A delivery
  (`inbox.delivery`) groups the entries no earlier one holds. `steward inbox drain [--ack <delivery>…]`
  acknowledges the given deliveries (`inbox.acked`) and then prints every one still pending with its
  entries: the coordinator drains, processes, then acknowledges only what it processed, so a delivery that
  arrived in between is drained again. The ack of a lane's `lane.done` then retires that lane, as `lane
  retire` does, when this host launched it and neither retired it nor parks it (`parking`, whose park
  retires it): so the retire the coordinator made by hand after every done is steward's (#544), and a tree
  that holds work is kept, the lane stopped, with the retire's refusal on stderr; one lane's refusal is said
  and the drain goes on. An ack may be ended at any point of this, by a tool's time limit, say, so before it
  logs `inbox.acked` it marks each of these lanes on this host's record of it (`acked`), and every drain, once
  it printed what is pending, retires each marked lane still done or failed (#825), by that mark alone, never
  the log's word (§2); `steward now` and doctor's `lane.retire` name each until then. An ack holds a lock
  shared (`local/monitors/inbox.ack.lock`) until its last retire, which the kernel frees however it ends, so
  none of its lanes is named or retired twice meanwhile. A lane whose tree was kept is `stopped`, so no later
  drain retires it, nor says so when the ack was cut off just before its line: `steward now` does. A retire
  refused before its stop (Orca did not answer, say) is tried and said again by each drain. The retire's line
  shows a kept tree, so the coordinator dispatches what follows a done after its ack, and resumes a paused
  round (`lane start --resume`) rather than replacing it. A long text is a blob, which syncs apart from its
  event, so a delivery naming a blob not here yet is held back (named on stderr) and printed by a later drain.
- `steward watch tool` keeps the tool's checkout at its branch's tip on origin (above, Updating), and prints
  `TOOL <checkout> <why>` once per state when it cannot. It needs no lease, as it changes this host alone.
- `steward watch sync` adds to steward's block of this machine's `~/Projects/.stignore` what a project new
  there needs (§6.3), and prints `SYNC .stignore <why>` once per cause when it cannot. It needs no lease, as it changes this host alone.
- `steward watch restart` restarts the coordinator's session and Orca's app onto the version installed
  (above, Restarts onto an installed update), and prints `RESTART <orca|claude|codex> <why>` once when it
  could not, and `PROVE <version> <step>` once when Orca runs a version steward was not proven on.
- `steward watch expectations` prints `OVERDUE` once when an open expectation passes its due time, and
  `MET` when its lane reports done or its check command (`steward expect add --check`) exits 0; a closed
  one prints nothing more. A check runs as the owner, outside any lane's sandbox, so the watcher runs only
  the copy `expect add` wrote to this host's machine-local monitor state, never a command it finds in the
  log or the cache, which a Codex lane may write.
- **Owner requests (#448): recorded, shown, reminded, resolved.** Root decides everything it can and never
  asks the owner interactively (above). What only the owner can give, a secret steward does not hold, a
  production write or money, root records with `steward owner request --need <what> --why <what it
  unblocks> --step <the owner's exact step>` (`owner.requested`, inline, so one too long for an event is
  refused), and works on meanwhile, on the safe interim path when there is one. An open request shows in
  `steward now` (Owner requests, with why and the step) and on doctor's `owner.requests` line (WARN while
  any is open). `steward watch expectations`, which root already arms, prints `OWNER <id> <need>: <step>`
  for each open request 1 h after it was recorded, 4 h after that reminder, then every 24 h
  (`owner.REMIND`, counted by the record's `reminders`), so root repeats it to the owner without polling
  and a request nobody answers for days wakes root daily, not hourly (#541). `steward owner resolve <id>
  --reason <how>` ends it, given or withdrawn (`owner.resolved`): it leaves `now` and doctor and is
  reminded of no more. A request given `--check <command>` is also ended by the watcher once that command
  exits 0 in the project root, which prints `MET <id> "<need>": its check passed` and logs `owner.resolved`
  as `monitor:expectations`, so root never polls the owner's step by hand. The check runs as the owner, so,
  as `expect add`'s, only this host's copy `owner request` wrote to machine-local monitor state runs; it is
  not logged and does not move with the lease, so a request taken over on another machine is reminded of
  there until root resolves it.
  Each request, its resolve and its last reminder live in this host's machine-local monitor state
  (`local/monitors/owner.requests`, written whole by rename under the expectations' lock), which no lane
  may write, as `expect add`'s check commands do; `now`, doctor and the watcher read that record alone, and
  check each entry's every field, skipping one of another shape, so no entry stops the watcher's MET and
  OVERDUE. The log's `owner.requested` and `owner.resolved` are information only, as a Codex lane may write
  the log and the cache in root's form: a lane that writes one there neither puts a step before the owner
  nor hides, resolves or silences a request, and the OWNER lines come from the record, never from the log.
  Each OWNER and MET line reaches root once, and each resolve logs `owner.resolved` once, whatever single
  step fails: the watcher stores a line it decides in the request's entry, with its new state, under a
  fresh key no lane can know (`pending`), gives it outside the expectations' lock, which every `owner` and
  `expect` command waits on (a delivery to a Codex root waits on Orca for minutes), and clears it under the
  lock again. A line whose giving failed is given at the next tick under the same key, which an inbox entry
  is logged under once, and one given whose clearing failed is not given again, as the watcher remembers
  its key. A resolve, by `owner resolve` or the watcher's MET, is stored with a fresh key of its own
  (`resolve`) and logged under it after that store, unless the log holds it already: a resolve whose log
  write or clearing failed is logged at the next try of either, never twice. Under `--wake` the watcher
  delivers each such line to the root as an inbox entry, as it does the lines of its events; under
  `--parent` it logs it as a `watch.line` (above), and the record keeps the line it gave last (`last`),
  which the relay prints from, under its key and with the record's need and step, never the event's text.
  The requests move with the lease (§6.6): every release (`lease release`, `handoff`) carries each request
  open on its host as `<id>:<digest>` (`requests`, the digest of what its `owner.requested` logged, §6.2),
  and `steward resume`'s step 3 takes over from the release it took over from each one its record lacks,
  from root's `owner.requested` in the synced log whose digest is the carried one, and resolves each open
  in its record from before that release that the release does not carry (resolved on another machine
  since). A run again finds each as the first left it. A steal carries none: root records again what the
  owner still has to give. `lease take` takes over none either, as it vouches for no parked lane.
- With `save_work = true` under `[lanes]` in project.toml, each lane saves what it has not pushed to one ref on
  GitHub, `refs/keep/<lane>` (`keep`, #827): at a heartbeat or an escalation once its last save, or try, is 10
  minutes old, and at each `lane done`. So a lost machine costs at most what a lane did since its last save.
  Without the setting nothing is sent. The ref is outside `refs/heads`, so no branch, pull request or workflow
  sees it. It holds one commit on the lane's HEAD with all that is uncommitted, and a clone takes it back with

      git fetch origin refs/keep/<lane> && git switch -C <branch> FETCH_HEAD
      git reset -N HEAD^

  after which HEAD is the lane's and the rest is uncommitted again, what was staged too. In a rebase the
  branch's own tip is the saved commit's second parent (`git rev-parse FETCH_HEAD^2` before the reset). Of a
  lane that took another's work over and saved nothing itself, the ref is that other lane's.
  - The lane's own process saves, in its own sandbox: what its own `git add -A` takes, by its own config, from
    the `GIT_CONFIG_*` of its environment too, and ignore rules, on a copy of its index, with new objects in a
    scratch store. Its tree, index, branch and stash stay as they are, no hook runs, and
    `status.showUntrackedFiles` off, in any spelling, saves no untracked file. While HEAD lacks commits of the
    lane's branch, as in a rebase, the branch's tip is the commit's second parent. A Codex lane in its sandbox
    pushes by https, as ssh does not start there.
  - Only a repository GitHub calls `private` is sent to, asked at each save that has something to send. The
    push goes to that repository by steward's own config (`owngit.own_common`), so no `url.<other>.insteadOf`
    of the repository's or the lane's leads it elsewhere; the owner's global config applies, as to each of
    steward's.
  - "On GitHub" is what the clone's remote-tracking refs of `origin` hold, never another remote's.
  - Nothing steward recognises as a secret (`scrub.found`) is sent, nor a token right after a JSON escape in a
    file or a message (`scrub.exposed`), so a harmless word shaped like one there counts too. An uncommitted
    file that holds one, or a new one whose name does, is left out. An unpushed commit that holds one, in a
    file or its message, stops the save, and the lane is told the commit and the file, so it can amend it. In
    a commit, what is on GitHub does not count; an uncommitted file is read whole, one only renamed or brought
    by a merge under way too. A file the lane changes counts anew, with the strings GitHub already has in it:
    once such a change is committed, nothing is saved until it is pushed. A name in a commit does not count.
    HEAD and the branch are resolved once, so the commits read are the commits sent.
  - Nothing is saved, and the lane is told so, where the text of anything git reads attributes from names a
    filter other than `lfs`, in a macro too: a `.gitattributes` of HEAD, of the branch's tip, of the index, of
    an `attr.tree` or the `GIT_ATTR_SOURCE` of the lane's environment, or anywhere in the tree, in an ignored
    folder such as `node_modules` too; `info/attributes`; the owner's and the system's attributes file, whose
    paths git tells from 2.41 on, so with an older git nothing is saved either. What such a filter did to a
    file, or did not, steward does not judge.
  - Left out: a file over 5 MB, and what `git add` refuses. Over 20 MB of uncommitted files, or of commits no
    save has read, stop the save. Of a repository inside the tree only its commit's id is saved, and of an
    uncommitted file in Git LFS only its pointer, or, where git-lfs is not set up in the clone, the file
    itself.
  - All that is not saved is told to the lane at each try, on stderr, each with why. The log has it as
    `lane.saved`, cut to a line, with the HEAD the save was made on. While `save_work` is on, `UNPUSHED` names
    no commit a save holds, and gives the reason for others.
  - The report is on record before its save begins, and no failure of the save is the report's: a full disk, a
    GitHub, a git or a filter that hangs. A save takes 90 seconds at most, and one of a lane at a time runs: a
    heartbeat or an escalation waits 20 seconds for the one under way, so it takes 110 at most, and `lane
    done` 90, so 180. One that still does not get its turn saves nothing, and the lane is told.
  - A save that was killed is tried again at the next report, and leaves a scratch directory of about 20 MB at
    most in TMPDIR. Where TMPDIR lies in the lane's tree nothing is saved, as the next save would send that.
  - `lane retire` deletes the ref, whether or not a save is on record, once it found that `origin` holds every
    commit of the lane's HEAD and its branch, no saved work counted, and that the tree held nothing else; and
    with it the refs of the lanes whose work the lane took over (`took` on its launch record). Else the ref
    stays: for a lane another one resumed, until that one's retire; for a tree lost before its retire; for a
    lane whose start launched no agent, as it may have been cut off before the work was in the tree; and when
    that push fails or a retire is cut off before it. `git ls-remote origin 'refs/keep/*'` lists them, and `git push origin --delete refs/keep/<lane>` deletes one. Delete them all
    before the repository is made public or `save_work` is given up, though GitHub may still serve a commit by
    its id.
  - Not covered: a secret steward does not recognise, such as a password, or a token in a UTF-16 file. Where a
    `.gitattributes` is in conflict, or a commit of the lane removed its rule, git names no filter for a file
    the rule was for, and the file is saved as it is; nor for a file whose rule stands in an attributes file
    the lane may not read. Neither saved nor told: work in the stash, on another
    branch, or only staged and since changed; a file marked assume-unchanged or skip-worktree; a directory git
    cannot list, and a rule in it; files in a submodule's folder that holds no repository; once committed, the
    content of a file in Git LFS, and the commits of a repository inside the tree. The ref holds the last save
    alone, so files deleted before it are gone there too.
  - `steward lane start --kind author --resume <lane>`, with `--pr <N>` or, without a PR, `--issue <N>`, goes
    on from the ref once the lane's worktree is gone (`keep.taken`). One that is there is resumed as it is
    (§2), and GitHub is not asked. With no worktree and no ref the start refuses, and so it does while
    `origin`'s branch has commits the taken ones lack.
    - The new lane works on the old one's branch, which holds the lane's commits and never the save's own.
      What the save holds beyond the lane's HEAD lies in the new worktree, uncommitted: changes, deletions,
      modes and new files. No content is staged, but git knows of each new file (`git reset -N`), so `git
      status` shows one that an ignore rule matches too. A file committed as it is under a Git LFS rule shows
      as changed though nobody touched it, as in any new checkout where git-lfs is set up, and may hold its
      pointer; its content is in HEAD.
    - Without a PR it keeps the base the old lane started from, unless `--base` names another.
    - The branch is at its tip as saved, or as the clone has it when the lane committed after its last save.
      Where the saved HEAD was another commit, as in a rebase or a bisect, the new worktree is detached there,
      as the old one was. The rebase or bisect itself is not brought back.
    - The brief says that the work was taken back, from which save, at which commits HEAD and the branch are
      when they differ, and what the lane's last save said was not saved.
    - The old lane's ref stays until the lane that took it retires with nothing left. That lane saves at its
      first report even when GitHub has all it has, so a resume of it takes nothing older; one that dies
      before its first save leaves only what it took, so a resume of it takes that again.
    - The clone's record of the lost worktree lets go of the branch: a rebase there is ended (`git rebase
      --quit`), a bisect's log deleted, its HEAD detached; its index and commits stay for that lane's retire
      to judge.
    - A lane retired on this host is resumed too, while it has a ref. One with no launch record here, as
      another machine's, is not: the refusal names the two git commands above, by which a new lane takes its
      work back once its agent is stopped.
- `steward watch lanes` prints `STALL` once when a starting or running lane shows no sign of life or work for
  25 minutes, `LONG` once for one that works without a word, or waits for one run of its own, for 90 minutes
  (both below), `DEAD` when its supervisor or its Orca worker no longer runs (by a read taken after the launch
  record named it, and for a lane still starting on two ticks in a row) or a plain lane is `exited`, naming
  the agent's exit code and error, `UNDELIVERED` once per message a plain lane's relaunches gave up
  or an Orca lane's agent has not read for 25 minutes, in a turn or not, unless a notice of Orca's that
  covers it (one up to its `latest`) reached the inbox (#823),
  `LOW` once per episode of low memory on the host (the host's memory limit, above),
  and `UNPUSHED` once per head when
  its oldest commit that neither a remote-tracking ref of `origin`'s nor a mirrored head holds is 30 minutes
  old. A mirrored head is the head of an open PR of the lane's own repo in a fresh snapshot (`stale_at`) of
  `watch github`'s `prs` mirror (§3): a lane that pushed by URL (its sandbox cannot use the owner's ssh) moves
  no remote-tracking ref, and the mirror says GitHub has that head, all without a network call or a change to
  any git config (#407). So a lane at a mirrored head is not `UNPUSHED`, and one past it counts and dates only
  its commits past it. Only such a row counts; every other lane keeps the comparison with its remote-tracking
  refs alone, so a lane pushed by URL reads as `UNPUSHED` until a fetch moves its ref when it has no PR yet,
  when its PR has merged or closed, when the mirror is empty, stale or lags the push (a rebuild empties it
  until `watch github`'s next tick, and nothing refreshes it while `watch github` does not run), when its
  repo is not watched, or when the mirrored head is one this clone does not hold. A retire asks origin
  itself, so it counts such a push as pushed. Neither counts the PR's head a lane on no branch started at,
  only commits made there since, wherever the PR has moved. It prints `PROMPT` when the agent of a lane not settled,
  one in `asked` too, waits on an input prompt (one bypass mode does not skip), once per wait, with what its
  terminal shows behind a fixed marker, as the agent wrote it (#332). Only Orca can tell: it reads the wait
  from the terminal's screen, title or the agent's hook (`agentWait` of `terminal show`), and stamps when it
  began (`since`) for most. The rule:
  - A read that finds no wait (`agentWait` null) ends the wait, stamped or not. One that cannot tell (no
    `agentWait`, a refusal, no answer, a terminal that no longer runs) says nothing and ends no wait.
  - A stamped wait is the one its stamp names. An unstamped one (read from the title, or from the screen
    before Orca stamps it) is the one since the last read that found no wait or a stamped one, or since the
    lane's last sign of life, whichever came later. The watcher keys it in memory when it first reads it, so
    a restart during one says it once more, never not at all.
  - One `PROMPT` per wait: its event records the wait's key, so a wait said is never said again, after a
    restart too, and a new one is said even when no tick saw the last one end.

  A lane was last seen at work at its last sign of life or its agent's last step, whichever is later
  (`lanewatch._silent`, #824), as a long turn sends no heartbeat; never by its processes, as an agent nearly
  always has new ones, a hung one too:

  | Lane | Its agent's last step |
  |---|---|
  | Claude on Orca | the last hook, by Orca's worker list, but for one of a prompt. While that names a `backgroundWait` (its turn ended over a background shell of its own; none over a subagent, orca-ide 1.4.317), now |
  | Codex on Orca, without its hooks | the last write to any session file in the lane's Codex home |
  | plain | the last write to Claude's transcript or a subagent's, or to Codex's log |

  - `STALL` comes 25 minutes after that, and again only once the lane was seen at work since. A tick that
    cannot read the step changes nothing, and a lane whose steps steward can never read has its events alone.
  - A wait is no `STALL` however long, as nothing tells a hung run from one that waits for the network: its
    `LONG` names the run, once per wait, by its start on record in the event.
  - A turn that ended without a report has no line of its own: a plain lane is then `DEAD`, and Orca itself
    escalates a Claude worker's within seconds (1.4.310, 1.4.317). It says nothing of one that ends again
    before it read another message, nor of a Codex worker: those are left to `STALL`.

  It prints `UNSENT` once for an Orca lane whose brief Orca left unsent: Orca 1.4.269 sometimes leaves the
  brief it types into the agent's prompt a draft, so the agent never starts a turn and nothing but `STALL`
  would say so, 25 minutes on (#562). It presses Enter only on Orca's own unsubmitted input, never on silence:
  the draft Orca reads in the prompt (`draft` of `terminal read --screen`, composer text, never output) must
  start with the line Orca types before the brief it pastes (`orcaterminals.LEAD`; Orca types it for Claude,
  not for Codex, and with no other input), so other text there, the owner's or an agent's that is slow to its
  first event, is never pressed. It looks for that draft from a minute (`UNSENT`) after the lane's
  `lane.dispatched`, while its worker runs and until its agent writes an event of its own. It presses Enter
  there once (`terminal send --enter`, a carriage return alone, never the brief again), and the line names
  its terminal and the remedy should no heartbeat follow: read that terminal, and retire the lane and start
  a new one. When Orca refuses the Enter, the line says why and names the terminal to press it in. Never
  twice: the lane's `lane.unsent` ends it. A terminal Orca forgot holds no draft; a read Orca refuses is said
  once while it lasts, as for `PROMPT`. A Codex lane's unsent brief, which Orca types with no such line, is
  left to `STALL`.

  A plain lane's agent runs headless with its stdin closed, so it shows no prompt. A plain lane in `asked`
  with no process waits for its reply and is neither `STALL` nor `DEAD`. It decides `STALL` and `DEAD` under the
  lane's lock on the lane's events read again there, never on the tick's first read: a heartbeat that lands
  meanwhile counts as the sign of life it is, and an ask, exit, reply, `lane send` or relaunch is judged as it
  left the lane, so a plain lane left with a reply or message to deliver is relaunched on the next tick,
  never judged `DEAD` first (#351); a lane whose lock another holds (a start making its checkout, a retire waiting for Orca's
  removal) it leaves to a later tick, never waiting for it. Every verdict but `STALL`, and
  the relaunch, needs the lane's launch record on this host; a lane without one is only judged `STALL`.
  On every tick it also
  relaunches a plain lane no supervisor runs that has an unread
  reply or message, after ending the process group of the supervisor that was killed, so an agent it
  orphaned never writes beside the relaunched one; while steward cannot end that group (Process identity,
  above), the relaunch refuses, counted as one whose agent could not start. A supervisor that recorded its
  exit runs the lane no more, though its process may not have ended yet: `DEAD` and the relaunch read it
  alike, so such a lane is relaunched, never judged `DEAD` first, and its process ends before the relaunch,
  as on `lane send`.
  While ps cannot tell whether a plain lane's supervisor runs (off Linux), or Orca refuses or does not answer
  whether a lane's worker runs or what its terminal shows, it says why once while that lasts and judges the
  lane's other checks all the same: a lane it cannot tell runs is taken to run, never `DEAD`, never
  relaunched, still judged `STALL`, `PROMPT`, `UNSENT` and `UNPUSHED`.
  A lane whose next message names a blob not here yet it holds
  back, as the inbox holds back a delivery: it starts nothing and counts no delivery, leaves the lane
  unjudged, says so once per message, and relaunches on the first tick that finds the blob. Nothing bounds
  the wait, as nothing bounds the inbox's: a blob may reach a host that was offline days later, and a message
  is never lost for arriving late. One that never arrives holds the lane until it is retired, which the line
  says.

**The GitHub watcher (phase 1b, #386).**
- `steward watch github` is the project's one GitHub poller, the coordinator's watcher (`watch` is a
  coordinator command), never a lane's. Its lock refuses a second one on this host; one per project across
  machines comes with the lease (B9). Every `--interval` (60 s by default for it) it polls, in one GraphQL
  request through `gh`, the first 100 open PRs of every repo whose `[[repos]]` entry in `project.toml` says
  `watch = true` (default false), and each PR its events leave open, by number, which is how it learns of a
  merge or a close. It uses no REST, so it needs no ETag. GitHub leaves the checks of some Actions runs out
  of the rollup that request reads: those a `workflow_dispatch` started, and those of events such as
  `dynamic`, `workflow_run`, `schedule` and `issue_comment`. The request also lists each head's check suites,
  so the tick reads the check runs of each Actions suite the rollup holds nothing of, whatever its event, in
  one more request for all heads together (one per 100 such suites, and one per 100 check runs of a suite with
  more than 100), and not again once the suite completed, until it changes; when that read fails, no PR that
  needs it is judged that tick (#868). Of each PR the request holds the first 100 checks, the last 50 check
  suites and the last 50 reviews; a PR with more of one has all of that one read apart, 100 at a time.
  GitHub's 500,000 nodes a request and 5,000 points an hour bound the poll; each watched repo and each known
  open PR adds to both. A rate-limited answer (gh's words `rate limit`, for the primary and the secondary
  limit), to the poll, to that read or to the read of a PR's checks or reviews past the first page, backs it
  off, twice as long each time in a row from twice the interval, up to an hour, said in one line on stderr,
  and the tick reads no more; the first tick with no such answer ends the run. A part of an answer GitHub
  gives an error for instead (a PR, a repo) is skipped and the error said once on stderr, while every other PR
  and repo is written as ever; a PR asked for by number that GitHub does not find is written `CLOSED` and
  asked for no more. A PR number past GraphQL's 32-bit `Int` is never asked.
- It prints `HEAD <repo>#<N> <sha>` for a PR seen open the first time, again, or at a new head; `REVIEW`
  for each review submitted on the head, with its state, author and first line; `CI` when CI on the head
  changes from pending to passed or failed, or back; `MERGED` and `CLOSED`. Each is an event of
  `monitor:github` (`github.head`, `.review`, `.ci`, `.merged`, `.closed`, subject `pr:<repo>#<N>`), and the
  watcher reads what it already wrote from those events, folded in the log's order, never from the mirror,
  so a restart or a cache rebuild writes no transition twice.
- Each tick also writes the cache's `prs` mirror (§3): per PR its title, state, head, every check on the head
  and the last gate verdict line on the head by the account it polls as, among all the PR's reviews, with the
  snapshot's time and the time it goes stale, two intervals later. `steward now` shows each open PR of the
  watched repos from it, with its head, CI and gate verdict (as `pr ready` reads verdicts: GitHub's and
  `gate record`'s), and its title, withheld when it holds a secret-shaped string, and calls no GitHub; a PR
  whose snapshot is no longer fresh says `stale, read <age> ago` beside them.
- **CI on a head**, one rule for the watcher, `now`, `pr wait` and `pr ready`, over the same checks, as the
  watcher and `pr ready` read them from GitHub with the same code (`ci`): of each check only the latest
  attempt counts, a check being a status's context, a GitHub Actions check run's name, workflow id and
  event, or any other check run's name and app. That key is at least as fine as the one `gh pr checks`
  keeps, which takes a workflow by its name and reads no app, so steward never merges two checks gh keeps
  apart. An attempt drops only for one of the same check that started later or has not started yet, so a
  re-run, or a run started again in a new check suite (a PR closed and reopened), replaces the run before
  it, and a namesake in another workflow, or the same workflow's run on another event, is judged too. CI
  has failed once any check seen completed otherwise than success, neutral or skipped. A repo's `checks = [...]` names the checks a
  head must pass, and CI has passed once every named check completed successfully, whatever other checks
  still run. A repo's `checks_app = "github-actions"` names the one app, by the slug GitHub gives it and shows
  on each check run it made, whose runs count for the checks `checks` names: a commit status of such a name,
  which whoever may write to the repository can set by hand, or another app's run of it is as if it were not
  there, and what waits for the check names who made it instead (#850). Without `checks` it is refused, as it
  would guard nothing. The limit: any workflow of the repository runs as `github-actions`.
  With no list, it has passed once every check seen completed successfully and none appeared or
  completed within the last `checks_settle` seconds (60 by default), by GitHub's own times (a check run's
  completion, a status's creation), so the gh read and the cache agree at the same clock. The limit: a check
  that starts after that window is missed; name the checks to close it. A head with no check is pending.
  The mirror is judged as of its snapshot, never the reader's clock, and only while the snapshot is fresh:
  `pr wait` waits for a fresh snapshot. `pr ready` reads CI from GitHub alone, never the mirror, which is
  in the cache a lane may write, so a forged row could turn a red head READY (#450). Its conflict check, too,
  takes the base's tip, the merge base and the paths each side changed from GitHub (the compare API), never
  the checkout's refs or objects, where a lane may forge a commit's parents or a commit-graph.
- `steward pr wait <N> --head <sha> [--timeout <d>]` (30m by default; `<sha>` all 40 hex digits, else a
  usage error) never calls GitHub: it reads the
  watcher's events and the mirror about once a second, and ends with one line and its own exit code: `0`
  CI passed, `4` CI failed, `5` the head moved (the events named `<sha>` as the head, and a later head
  since), `6` merged, `7` closed, `8` the timeout passed. A head the events never named is the watcher's to
  see yet, so it is waited for. It refuses (`1`) for a repo not watched and while no `watch github` runs on
  this host. None of these reuses another code of steward's: `1` is every refusal, the launcher's under a
  Python older than 3.11.5 and a traceback's, `2` a usage error, `3` `lane ask`'s no reply.
- It runs on macOS as on Linux: it needs `gh`, `flock` and nothing of `/proc`.

**The check runner (phase 1b, #397).**
- A project declares its own health checks in `project.toml`, one `[[checks]]` entry each: `name` (unique
  among the checks), `group`, `command` (an argv, never run through a shell), `interval` (seconds from one
  start to the next, 60 by default) and `timeout` (seconds a run may take, 30 by default). A duplicate name,
  two groups that differ in case alone (one runner's files on a case-folding filesystem, as macOS's) or a bad
  value refuses, and an unknown key warns in doctor, as in every other table.
- `steward watch checks <group>` runs the checks of one group, one runner per group per project, on the host
  that holds the lease alone (§6.2, #663): a host that cannot reach a target, as its ssh agent will not sign
  or its network times out, would else alert a check the holder finds healthy, and the two would flap, the
  holder's CLEAR waking the coordinator each time. As `github` and `inbox` do, it refuses to start, or one
  `steward root` armed skips its ticks, where this host does not hold the lease; as it skips a tick for a
  lease it knows it lost (its last read found it elsewhere, or failed past `HELD`), or stops for it, it ends
  each run in flight, unjudged, and forgets each outcome it has not written, and the first tick that finds
  the lease here again starts each check that is due. A tick skipped as the last read that found the lease
  here is older than `HELD`, while the next read is in flight, keeps both and is tried again once that read
  answers, so an `--interval` past `HELD` ticks on (#663). Its lock, monitor file
  and `START` line are named `checks <group>`, which is also how doctor, `now` and the viewer name it, and its startup refuses a group project.toml declares no check in. A tick (every
  second by default) looks at each run in flight without waiting on it, so a slow or hung check never delays
  another, writes the transition of each run that ended, and then starts each check whose interval has
  passed since its last start. A run starts in the project root, its stdin closed, as the leader of a
  process group of its own (`children.group`), with the limits and signal dispositions of the runner's parent
  (`SIGPIPE` and `SIGXFSZ` at their defaults, as for every child of Python's) and nothing of steward's: no
  limit, no file and no signal disposition of the runner's narrows what a check may do. Its stdout and
  stderr go to one pipe, which a reader thread of the run's own reads from the run's start to its end,
  whatever the runner does meanwhile, keeping the first 4 KB and dropping the rest; it never touches the
  cache. Past its timeout the whole group is killed (`os.killpg`), and so is whatever a run that exited left
  in it. The group is signalled only while its leader is unreaped, so its number is still its group's, never
  another's: the runner learns of a leader's exit from the kernel's own exit notice, which reaps nothing
  (`waitid` with `WNOHANG|WNOWAIT` on Linux, a kqueue's `NOTE_EXIT` on macOS), signals the group, and only
  then reaps it. It never takes a run for exited unless the kernel says so: when it cannot tell (no
  descriptor for a kqueue, a call that fails), the run still runs, with no kill and no verdict, and its
  timeout still governs; nothing about telling ends a tick or the runner. `/proc` and `ps` are not asked,
  as they cannot tell an exit from a read that failed (no descriptor left, a leader `hidepid` hides) or from
  a leader thread that ended while the others run.
- A check's verdict depends on the check alone, but for the unheard-kill gap below. A run that exited is
  judged by its exit status, however late the runner looks: nothing the runner does between two looks (a
  wait of up to 30 s on the cache's lock, the refresh of an emit, a tick longer than the interval) reaches a
  run, as its reader drains its output meanwhile. A run is timed out only when the runner takes it for its
  own kill: the kernel had not said it exited just before the runner's kill at a look past its timeout, and
  its status is SIGKILL's. So a late look gives a run more time, never less, and a run that exited unheard
  (a Mac with no kqueue to be had) is judged by its status unless that status is SIGKILL's (the unheard-kill
  gap). Exit 0 is ok. Exit 2 is unable to check (#663): the check itself could not tell, as its ssh timed
  out or its agent would not sign, which says nothing of the target's health (grep's and diff's trouble).
  A check is the project's own script, not a Nagios plugin: its exit 2 is unable to check, never a
  plugin's CRITICAL. A command that cannot start is unable to check too: every failure to start (no such program, a NUL byte in its argv, no
  pipe, process or thread to be had) is the check's, recorded `cannot run: <why>`, and never ends the
  runner. Any other exit, or a timeout, is failing: a target that hangs looks the same as a check that does. The summary is the first
  line of its output that is not blank, after `timed out after <timeout> s: ` for a timeout, or else
  steward's words (`exited with status <n>`, `cannot run: <why>`). Steward keeps only the first 4 KB of a
  run's output, for that line, so a check that floods its output costs the runner no more memory than that,
  and no disk. A line is what `str.splitlines` splits, for that bound as for the summary. No bound cuts a
  secret: what steward kept is scrubbed whole before the line is taken from it, and withheld whole when it
  holds a secret-shaped string anywhere; a last line the 4 KB bound cut short of its line break is not read,
  so a first line longer than that leaves steward's words, while one whose line break is the bound's last
  byte is whole. The summary is recorded as every outside text is (`log.fitted`): withheld when it holds a
  secret-shaped string, and cut to fit one event, with no blob.
- It prints `ALERT <check> <summary>` when a check goes from ok, never run or unable to check, to failing,
  `UNCHECKED <check> <summary>` when it goes from any other to unable to check, and `CLEAR <check>` when it
  is ok again; an outcome that repeats prints nothing. Each is an event of `monitor:checks`
  (`check.alert`, `check.unable`, `check.clear`, subject `check:<name>`, its `group` in its data, which
  the runner of that group alone prints, every other runner's cursor moving past it unprinted, so a tick
  reads only the lines logged since the last). What a check last was is read from those events, folded in the
  log's order, so a restart writes no transition twice.
- Every run that ends on its own is recorded exactly once, but for the three gaps below. An outcome the
  runner cannot write yet (a busy cache) is kept, and the ticks start no check until it is written. As the
  runner ends, it asks the kernel once more whether each run in flight has exited, kills it, then reaps it
  and judges it by its status. A run the kernel had not said exited, with a status of SIGKILL's (or none),
  is taken for the runner's own kill, never judged; one that had exited is judged by its status, its own
  SIGKILL (the OOM killer's) included, as a tick judges it. Every outcome kept is written, with the cache's
  usual wait. The gaps:
  - The stop gap: after a stop (`children.cancel`, which kills every group) a status of SIGKILL's (or none)
    is not judged, as the stop's kill and the run's own cannot be told apart; any other status is the
    run's own end, judged.
  - The unheard-kill gap: where the runner cannot tell a leader's exit (a Mac whose kqueue look fails), a
    run that SIGKILLs itself (the OOM killer, jetsam) cannot be told from the runner's own kill, so it is
    judged timed out at its timeout and goes unrecorded at the runner's end.
  - The busy-cache gap: when another process holds the cache's lock past that wait (30 s) at the runner's
    end, the runner names each outcome it leaves unwritten on stderr, and those are lost.
- `steward now` lists, under `Failing checks`, each declared check that is failing now, and under
  `Unchecked checks` each that is unable to check now, with its summary
  and since when, from the events alone, so with no runner running. Doctor's `watchers` line names each
  declared group whose runner does not run, beside the other watchers.
- It runs on macOS as on Linux: process groups end through `os.killpg`, a run's output is read through
  `poll` and FIONREAD, and a leader's exit is heard through `os.waitid` where Python has it (Linux) and
  through `select.kqueue` where it does not (macOS, whose Python lacks `waitid`). Its rows run on both: a
  row that needs `waitid` is skipped without it, and off macOS the kqueue route runs on a stand-in.

## 3. State: per-machine event logs as the truth, SQLite as a local cache

The owner's requirement is to keep the work state portable through a Syncthing sync of `~/Projects`.
Syncthing copies files, not transactions. A live SQLite database (main file + `-wal` + `-shm`) copied
mid-write is corrupt or stale, and edits on two machines produce conflict copies (`syncrules.CONFLICT`)
that cannot be merged. **So the database is never synced.**

**Adopted model (root's proposal, refined):**

```
<project>/state/
  log/<host-id>/<YYYY-MM-DD>.jsonl     # append-only events; ONLY <host-id> ever writes its directory
  blobs/<sha256[:2]>/<sha256>          # immutable content: briefs, report sections, screenshots, PR bodies
<project>/local/cache/steward.db       # derived cache, machine-local, never synced (local/ is ignored, §6.3)
```

- **Conflict-free by construction.** Each log file has exactly one writing machine. A blob's name is its
  hash, so two machines writing the same blob write identical bytes. Syncthing can therefore never
  produce a conflict copy in `state/`; any such copy is a bug, which `eventread` never reads and `resume`
  refuses to move the root past (§6.6, resume's step 2), and `doctor` FAILs on one in the log with resume's
  step to merge it.
- **One event per line:**
  `{"v":1,"id":"<ulid>","ts":"<UTC>","hlc":"<hybrid logical clock>","host":"<host-id>","epoch":<lease epoch>,"actor":"root|lane:<lane id>|monitor:<name>|owner|import","kind":"lane.started","subject":"pr:1979","data":{…,"spec":"blob:<sha>"}}`.
  `epoch` is the lease epoch current on the writing host: the highest the logs present there hold, read
  from the same last lines as the clock (below), or a lease event's own (§6.2).
  Large text always goes to a blob, and so does any other field, of any type and from any source, that would
  still take a line past 4 KB (as its JSON), so lines stay small and no field's size can make a write fail.
  The Orca pull keeps only the shapes steward reads (a heartbeat's `phase` as text, a question's `options` as
  a list's strings) and reads a payload it cannot decode as empty, so no lane's message can either.
  An id a line holds, an event's own or one it names (an Orca message, an expectation, a delivery, a pin), is
  read only in the shape steward and Orca make, of at most 31 characters: steward writes such ids back into
  its own events (a relaunch's `delivered`, a delivery's entries, `expect.closed`'s subject), which a
  forged one would take past 4 KB. A line whose own id is of another shape is invalid, and an id it names of
  another shape is none (a message then goes by its event's id).
- **Local writers.** Processes on one host (root, lanes, watchers) append under `flock` on the host's log
  directory, which covers both choosing the event's clock value and writing the line (a lease change's
  event takes its clock under one hold, writing it as a `log.reserved` floor, and is written under a later
  one, §6.2). The lock is held for local
  work alone, never across a network call. Readers ignore a final
  line without a newline, because a writer may be mid-append, and Syncthing delivers files by atomic rename.
  An appender that finds such a line while holding the lock knows its writer died: it ends the fragment in
  place with a newline, so readers skip it as one invalid line (or read it, a whole event that lacked only
  its newline, whose clock the appender counts), and logs a `log.fragment` event naming the file and the
  byte it ends at before its own, at the highest epoch the logs there hold, even before a reconciled lease
  event at an older one (§6.2), so the host's newest file never says an epoch below one its log already
  wrote. It reads only the file's last byte for this, and it never
  cuts a file or moves a fragment to a blob: it opens every file it writes first, so a refused append
  changes nothing, and it only appends, so a write that fails part-way leaves a fragment the next append
  ends in turn, and no file shrinks below what a reader has passed. A line past 1 MiB, far above any steward
  writes, is malformed: readers stream the log and skip it as they read it, passing a sparse file's holes
  unread. `put` refuses and a read refuses a blob past 64 MiB. A lane can write `state/`, so no file there
  exhausts or stalls a reader.
- **Ordering.** Events sort by (hybrid logical clock, host, ulid). The clock is `<13-digit UTC ms>-<4-digit
  counter>`, so its text sorts as its value does. An appender takes it above the highest clock in every
  host's logs (the last line with a clock in each host's newest day file, within its last 2 MiB, and the
  lease events after it, §6.2), so a host whose wall clock is behind still orders its new events after the
  ones it has read, and on `resume` the new host's clock starts above the highest clock it has seen; clock
  skew between machines cannot reorder history. A lane can write `state/`, so a clock more than a day past
  this host's wall clock, far past any skew between machines, makes its line invalid: the cache skips it with
  the warning below, and the clock never counts it, so no line can run the clock to the largest value it
  encodes and stop every write (#452). The cache notes each line it skips for its clock alone, and reads it
  at the first refresh once this host's clock is within a day of it. So a host whose clock runs more than a
  day behind the logs reads none of their newest lines until it is synced: `doctor` warns (`clock`) when the
  newest clock of a log is that far ahead, naming its file and line, the likely cause (this host's clock is
  behind) and the remedy (sync it, with NTP; or, when the clock is right, remove the line no host wrote).
  Only near 2286 can the clock still reach the largest value, and the refusal then names the file and line
  that hold it, or the lease commit on origin. The day file is the UTC date of the event's clock, not of
  its wall time, so a host's files follow its clock even when the wall clock steps back, with one exception:
  a reconciled lease event keeps the clock its push chose and goes into the host's newest day file when that
  is later than its clock's day (§6.2). The host id (`<hostname>-<8 hex>`) is in `<root>/local/host-id` (decision 24).
  Where that is missing, the first owner-side command makes it (`init`, an event the coordinator or a watcher
  appends, the coordinator's `doctor`): it writes and syncs the id to a new name, then links it in, as a link
  never replaces a name, so no command finds the file empty or partial, a create cut off before the link (a
  full disk, a kill) leaves none, and of two at once the loser reads the winner's file. So each name the file
  has holds the whole id, and every command reads it whatever its link count: one cut off before it removes
  its new name (`.host-id.<16 hex>`) leaves it, which nothing reads and the owner may remove. It adopts the id
  the host had beside the registry, `$XDG_CONFIG_HOME/steward/host-id` when that is set and
  `~/.config/steward/host-id` otherwise, so the host keeps its log directory, and generates one only without
  it. That old file is never deleted, as another root may still adopt it; `doctor` warns once none needs it. A
  lane never makes the file: without it, a lane reads the old id, writing nothing, and with neither, it
  refuses, naming the coordinator's `steward doctor`.
- **The cache.** The cache holds the tables below, at `<root>/local/cache/steward.db`. It is refreshed
  incrementally by remembering each file's byte offset and ingesting new lines, on start and on every CLI
  call and watcher tick, in a write transaction that waits on neither the disk (`synchronous=NORMAL`: the
  cache is disposable) nor a reader of its warnings. A command or tick that finds it locked waits up to 30 s,
  and past that says in one line that the cache was locked and how long it waited; a switch to WAL mode, which
  SQLite does not wait for, is tried again until then. It is rebuilt from scratch when its schema version or
  its schema is not the one steward makes, when a file shrank or vanished, when an event arrives that sorts
  before one already projected, or when `steward cache rebuild` runs; a cache SQLite cannot read, or one
  holding what steward cannot clear, refuses in one line with its path and the remedy of removing its four
  files while nothing runs. A rebuild is fast at this scale, since about 1,000 events a day is roughly 3 MB of
  JSONL; phase 1 measured 100,000 events (about 100 days) at under 4 s. The viewer and every query read the cache.
- **Every line is checked once, where it enters the cache.** A line is invalid when it is no JSON object,
  when its id, clock, host, kind, actor or subject is no text, its id is of a shape steward never makes, its
  clock is none or past the bound above, or a data field a reader uses as it finds it, rather than as text,
  has another shape than its kind's writers give it (`eventread.SHAPES`: a relaunch's `delivered` and a read's
  `ids` are lists of text, a start's backend and agent are text, a name this steward lacks refused where it
  is used). The cache skips an invalid line, naming its file and line in one warning, and the clock skips it
  too (`eventread.accepted`), so no line a lane writes stops a reader of the cache, a projection or every
  refresh with it.
- **Three kinds of data, treated differently:**
  1. *Authored facts* are logged: lanes, briefs, expectations, gates, findings, reports, receipts,
     decisions, questions, cases, pins, lease, secret access.
  2. *External mirrors* are cache-only and re-fetched, never logged in full: GitHub PR, check, thread and
     issue state, and the Orca worker list. Only their **transitions** are logged (new head, CI red,
     merged), for history. A new machine repopulates the mirror within one watcher cycle, as a rebuild,
     which empties the `prs` mirror, is refilled by the next tick of `watch github`.
  3. *Derived data* is cache-only: `now`, receipt status and search indexes.
- **The cache is the events and the blobs present, whatever order they arrived in.** A blob syncs apart from
  the event that names it, so a report section whose blob is not here when its event is projected waits in
  `unindexed`, and each refresh indexes those whose blob has arrived since: from then on the cache holds what
  a rebuild gives, without one.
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
repos(id PK, slug, role /*primary|submodule|ops|reference*/, path, remote, default_branch, watch)
runs(run_id PK, host, coordinator_handle, agent, started_at, ended_at)
lanes(id PK /*lane_<ulid>*/, dispatch_id /*Orca only*/, task_id, run_id, host, name, kind /*author|gate|accept|investigate|design|ops*/,
      repo_id, pr, issue, release, spec_blob, rules JSON, base_ref, branch, worktree_path, terminal_handle,
      backend /*orca|plain*/, agent, model, effort, session_id, pid, pid_start,
      status /*starting|running|asked|exited|done|failed|parked|stopped|retired*/, outcome, summary, report_id,
      started_at, done_at, retired_at, retire_receipt JSON, redispatched_as)
expectations(id PK, lane, what, check_cmd, created_at, due_at, msg_id, state /*open|met|overdue|closed*/,
             met_at, closed_reason)
prs(repo_id, number, title, state, head, checks JSON /*{name, source, app, state, started, at} each*/,
    gate /*last verdict line*/, updated_at, stale_at, PRIMARY KEY(repo_id, number))
    -- mirror, written by `watch github` each tick (§2), never logged
pr_heads(repo_id, pr, sha, first_seen, ci_final)
threads(id PK, repo_id, pr, author_kind /*gate|codex|human*/, path, line, head, resolved, outdated,
        classification /*REAL|THEORETICAL|withdrawn*/, reply_url)                -- mirror + classification events
gates(id PK, repo_id, pr, head, scope /*full|delta*/, since_head, depth, lane, model,
      verdict /*clean|changes-requested*/, body_blob, comment_url, report_id, round, created_at)  -- gate.recorded
findings(id PK, gate_id, severity, file, line, claim, scenario,
         status /*open|fixed|theoretical|withdrawn|deferred*/, disposition, fix_commit, thread_id)
reports(id PK, kind /*gate|acceptance|investigation|design|incident|support|release|record*/, title, repo_id,
        pr, issue, release, lane, sections JSON /*ordered blob refs*/, verdict, created_at, updated_at)
attachments(id PK, report_id, name, mime, blob, bytes, caption)
unindexed(report_id, section)  -- a report section whose blob was not here when its event was projected
releases(version PK, milestone, state /*open|rc|tagged|deployed*/, prev_tag, rc_sha, tagged_sha, tagged_at,
         deployed_at, scope_note)
receipts(release, repo_id, pr, merge_sha, what, gate_id, accepted_on, acceptance_report_id,
         verdict /*PENDING|PASS|FAIL|NOT_NEEDED*/, note, PRIMARY KEY(release, repo_id, pr))
issues(repo_id, number, title, state, milestone, labels JSON, updated_at, PRIMARY KEY(repo_id, number))  -- mirror
milestones(repo_id, number, title, state, due_on)                                                       -- mirror
decisions(id PK, at, source /*owner|root*/, scope /*generic|project*/, topic, quote, rule,
          status /*active|superseded|lifted|spent*/, supersedes, memory_slug, skill)
cases(id PK, customer, contact, opened_at, summary, status, next_step, issues JSON, prs JSON)
pins(id PK, text, until)
lease(epoch PK, host, taken_at, released_at, reason, event /*the take's event, its place in log order*/)
secret_access(at, host, actor, lane, entry, op /*read|write|list|reveal*/, ok)
events(id PK, v, ts, hlc, host, epoch, actor, kind, subject, text, data JSON, line) -- every log line; `line` re-encoded, ASCII
monitors(name PK, host, pid, started_at, last_beat, last_event, cursor JSON)   -- read from the machine-local monitor files (§2)
search USING fts5(kind, ref, text)   -- each text written and each query asked in one form, NFC (`cachesearch.searchable`)
```

**"Current state" (today's STATE.md head) is generated, never hand-edited.** `steward now` renders:
- the lease holder, the coordinator, the run and its armed monitors;
- live and parked lanes, with kind, PR, age and last phase, lanes whose agent exited before it reported
  done with its exit code and error, stopped lanes (agent stopped, worktree kept because it was dirty
  or unpushed) with the refusal reason, and starts left unfinished before `lane.started`, with their
  worktree;
- the heavy runs of the whole host (§2): whether they are paused, what runs, who waits and who has stopped,
  and since when;
- open PRs grouped by release, each with its next action (gate needed, CI red, threads open, merge
  candidate);
- release progress (receipts PASS vs pending);
- overdue expectations, open owner requests with why and the owner's step, active cases and active project
  decisions;
- root's pins.

Each entry is one line, whatever line breaks a lane put in its text. After a compaction or a resume, root
reads `steward now`, not a summary. Every line steward prints from the log, a launch record or a message
Orca or another lane wrote, to stdout or stderr (`steward now`, `log`, `lane show` and `list`, `expect list`,
`inbox drain`, `lane check`, `lane ask`, the watchers' lines and their errors), prints through one routine,
which also shows each other control character (Unicode Cc and Cf) as its escape (`\x1b`, `\u202e`), so no
CSI, OSC 8 link, C1 control, bidi or zero-width mark reaches the terminal; the log keeps the raw text.
`log --json` prints each event re-encoded as compact JSON, every control and non-ASCII character as its
escape and no whitespace between tokens, as `lane show --json` re-encodes the events it prints.
`inbox drain`, `lane check` and `lane ask` keep a text's own lines, each inert, with their indentation and a
tab raw (a tab only moves to a tab stop, and only an ESC sets one): `inbox drain` indents every line of a
text under its delivery, `lane check` starts a message with its id and a reply with its ask, and `lane ask`
prints a reply's first line as it is; both indent each line after the first.

**When state is recorded:**

| Automatic (tooling) | Manual (root, one command each) |
| --- | --- |
| `lane start` → lane event, brief blob, a default expectation "worker_done by due" | `note`: a judgement or owner statement worth keeping |
| inbox watcher → worker_done, question and escalation events; lane status | `decide`: an owner ruling (verbatim quote, scope, what it supersedes) |
| `lane retire` → retired with the receipt, or stopped with the reason the worktree was kept; either, and a retire of a lane already retired, closes the lane's expectations (as does the stop of `lane start --resume`) | `owner request` / `owner resolve`: what only the owner can give (§2) |
| github watcher → new head, CI change, merged or closed, issue and milestone transitions; a merge auto-creates a PENDING receipt in the PR's release | `case`: customer and support case updates |
| `gate record` (by the gate lane) and detection of a gate comment at the head | `pin` / `unpin`: current priorities |
| expectations met or overdue; every watcher ALERT; `pr ready` results; lock take/drop | `release tagged`, if the watcher has not yet seen the tag |
| `lease`, `handoff` and `resume` steps; every `secret` access (by name) | |

"Regularly" holds by construction. The watchers run continuously, and the coordinator loop runs the cheap
`steward doctor` on every wake. Doctor flags a dead watcher, an open owner request, a memory conflict
copy, a conflict copy of a log day file, whose events no command reads (resume refuses while one is there,
§6.6, its step 2), and a lease this host does not hold: missing, released or held elsewhere (§6.2).
`steward now` lists a settled lane not yet retired, with the step once its done is acknowledged, a stopped
lane whose kept worktree needs a decision, and an overdue expectation; it and doctor's `lanes` line show the
lane slots in use, the host's memory limit with where its floor comes from (§2), the other projects' live
lanes and the memory available, doctor warning while `lane start` refuses.

## 4. Viewer

`steward view [--port N] [--all]` is built on Python's `http.server`:
- It is bound to **127.0.0.1 only** and opens the local cache with `file:…?mode=ro`, so it is read-only
  by construction. It answers GET alone (405 for every other method), and only for a request addressed to
  `127.0.0.1` or `localhost` on its port, so a name a web page rebinds to 127.0.0.1 reads nothing.
- It refreshes the cache once at start; after that it follows the cache as steward's commands and watchers
  keep it current.
- Pages are rendered on the server with one inline stylesheet: no build step and no framework. Every piece
  of event, brief and snippet text is HTML-escaped, and a Content-Security-Policy admits only the viewer's
  own inline style and script.
- A vendored `marked.min.js` renders report Markdown, falling back to `<pre>` (v1 shows `<pre>` only).
- Pages refresh themselves when what they show changes, polling `/api/version`: the bytes of log the cache
  has ingested, every text the page's render reads from a blob or a field (a blob syncs apart from its
  event), and, for the pages that show them, the report sections still waiting for theirs (Reports), the
  checks project.toml declares, which pick the failing checks shown (Now), and the state of this host's
  watchers, each declared group's runner of checks among them (Now and Monitors). The version renders the
  page and keeps what it read, so no list of a page's blobs can drift from the page, and no version walks
  the blob store.

**Pages:**
- **Now:** the `steward now` content, with links.
- **Lanes:** live, parked, settled and retired, with the brief, report and events for each lane.
- **PRs:** per release; head, CI, threads, and gates with verdicts and findings.
- **Releases:** the receipt table per version, RC SHA and tag.
- **Decisions:** owner rules with quotes, active and superseded.
- **Owner requests:** the open ones, each with why and the owner's step.
- **Cases.**
- **Log:** filter by host, actor, kind, subject and date. Times are shown in the owner's time zone and
  stored in UTC.
- **Reports:** with full-text search.
- **Secrets access:** names, actor, lane and time only, never values.
- **Monitors and Lease.**

The viewer is started by hand (`steward view` prints the URL) or as an optional per-project user
service (a systemd user unit on Linux, a launchd agent on macOS). Each machine runs its own viewer on its own cache, so the viewer works on any synced machine,
including one that does not hold the lease. `--all` serves a project index from
`~/.config/steward/projects.toml`. A later, opt-in write mode could let the owner answer questions from
the page (decision 7: v2); its answers would be events written by the viewer's host.

## 5. Project layout under ~/Projects

**The project root is the Orca project and the coordinator's home.** The owner: *"The main entry point of a
project in orca is for the coordinator under our workflow. The coordinator doesn't need to be in a git repo
as working dir"*. Orca, though, starts agents and terminals only in a git checkout, so the owner decided
(2026-10-17) that steward gives the root a local git repository. And: *"the steward corrdinator for
freightclaims later runs in ~/Projects/freightclaims all files it needs will be in ~/Projects/freightclaims
also the C# source reference code. Everything. This way it stays synacble. It creates orca projects on
demand"*. So:
- The **Orca project** is the synced project root (`~/Projects/<project>`). The coordinator session runs
  there, reads `project.toml` and writes the state.
- **The root is self-contained.** It holds everything the coordinator needs: `project.toml`, `rules/`,
  `state/`, and every code and reference repo under `src/`, legacy reference code such as FreightClaims' C#
  sources included. Syncing that one folder is enough to resume on another machine (§6.3).
- **The root is a local git repository that holds no code.** `steward init` creates it when the root has no
  `.git` yet: it tracks only `project.toml`, `rules/` and its `.gitignore`, an allow-list that ignores
  everything else in the root: `src/` (the code repos are their own clones), `state/` (the log and blobs sync
  by Syncthing), `memory/`, `local/`, `archive/` and `drop/`. Its branch is `main` on every machine, whatever
  git's own default or the user's config says; a root an older `init` made on `master` keeps it, and `doctor`
  accepts either, as it reads `HEAD` (#465). It gets one commit so that Orca has a HEAD to
  check out: steward's own (its identity, unsigned, no hooks), and the `.git` appears only once that commit
  exists, so an `init` that stops part way leaves a root the next `init` completes. It never gets a remote and
  is never pushed, and its `.git` stays on each machine (§6.3). A second `init` changes nothing, and `init`
  refuses a root whose repository does not start at that commit (a code checkout, one with no commit, or one
  whose history git cannot give back readably); `doctor` warns about one. Every git call `init` and `doctor`
  make on the root depends only on the root's own `.git`: it sees no `GIT_*` variable, no system or global
  config file, and none of the machine's template, attributes or ignore file, so no setting of the user's
  changes what they make or decide there. The coordinator still never works in it as code: it reads and writes
  the project files, and every code change happens in a lane's worktree of a `src/<repo>` clone.
- **Orca projects on demand.** `steward init`, and the coordinator's `steward doctor` when it finds it
  missing, register the root as an Orca repo (`orca-ide repo add --path <root>`) whenever Orca answers and
  they run in the coordinator's Orca terminal at the root (§2), and never touch another Orca repo or project.
  Both also give the root an icon whose label is the primary repo's slug, cut where Orca's 80 characters need
  it, and ` coordinator`, from which Orca takes its project's id, so the coordinators of one project on every
  machine share one heading (#592). The root gets no remote, and the space keeps the name from ever being a
  GitHub repo's. An icon or identity of the owner's stays, and a second root of the same primary repo on one
  host keeps a heading of its own.
- **Every repo is cloned by `steward init`.** Each `[[repos]]` entry with nothing at `src/<repo>` yet is
  cloned there from GitHub at its slug, after steward's block of `.stignore` (§6.3) and before Orca
  registers the clones, by the one clone step resume's step 4 uses too (§6.6); a clone, or anything else,
  already there is left as it is. So a new project's first `init` with its repos listed, and a second
  machine's, leave every clone the lease and the lanes read, with none made by hand (#573). A command that
  reads a clone not here at all refuses with `steward init` as its remedy, doctor's `lease` line too.
- Each code repo under `src/<repo>` is registered as **its own Orca repo**, under which its lane worktrees
  show: steward makes each with `git worktree add` under `<root>/local/worktrees/`, and `worker-start
  --worktree path:<p>` dispatches the agent into it (§2). Steward registers the clone (`orca-ide repo add
  --path`) whenever Orca lacks it, on `steward init`, the coordinator's `steward doctor` and `lane start`,
  and sets a clone it adds to show worktrees Orca did not make (`orca-ide repo set
  --external-worktree-visibility show`, as Orca hides them by default). A clone Orca already had keeps the
  owner's setting: only `steward init`, the owner's setup step, sets it to show, and says so; the
  coordinator's `steward doctor` warns while it hides them.
- The coordinator never works in a git working directory as code, and the project root holds no code.

Steward's own project uses this layout now. FreightClaims moves to it only on the owner's go (the folder
change is ON HOLD):

```
~/Projects/                                  # Syncthing folder (its own .stignore, §6.3)
  .stignore
  steward/                                   # the steward project (Orca project; local git repository, no code)
    .git/, .gitignore                        #   the local repository: tracks project.toml and rules/ (.git NOT synced)
    project.toml, rules/, state/, memory/    #   synced, as below
    drop/                                    #   synced, mode 700, as below
    src/steward/                             #   the tool + skills repo, an Orca repo (git; NOT synced)
  CargoClaimSolutions/                       # org
    freightclaims/                           # one steward project = the Orca project; the coordinator runs here
      project.toml                           # static project config     (synced; edited only by the lease holder)
      rules/                                 # rule snippets for briefs  (synced, §1)
      state/log/<host-id>/*.jsonl            # event logs                (synced)
      state/blobs/                           # content-addressed blobs   (synced)
      memory/                                # Claude project memory     (synced; each machine's Claude path links here, §6.4)
      vault/agents.kdbx                      # agent-readable secrets, encrypted at rest (synced, §6.5)
      .git/, .gitignore                      # the local repository Orca hosts the coordinator in (.git NOT synced)
      src/                                   # every code and reference repo
        freightclaims-platform/              # primary checkout; auth is its submodule deps/freightclaims-auth  (git; NOT synced)
        freightclaims-auth/                  # standalone clone of the submodule repo, Orca-registered          (git; NOT synced)
        .github/                             # org .github repo (issue forms)                                    (git; NOT synced)
        ops/                                 # project skill (.agents/skills/freightclaims-ops), watch plugins, prod/legacy/identity scripts (git; NOT synced)
        legacy/fc-*-ms, fc-claimsUI, …       # the ~30 legacy repos, C# reference code, read-only (synced, without .git)
        knowledgebase/                       # the mkdocs knowledge base                           (synced, without .git)
      archive/                               # frozen ~/freightclaims text (read-only)  (synced)
      drop/                                  # the owner's files between machines, mode 700 (synced); for the owner alone by policy: no brief or rule points a lane at it and lanes do not read it, but nothing enforces that (lanes run as the owner, §2 Known limits); drop new files, never edit a shared one in place (Syncthing makes conflict copies); no secrets, they go in vault/agents.kdbx (§6.5)
      local/                                 # machine-local, never synced: steward's runtime data (§2), an old vault's key file (keys/agents.keyx) and, once `secret drop-key-files` changed that vault, the vault as it was (keys/agents.<time>.kdbx, §6.5), the agent's socket (secret/agent.sock, mode 600 in a mode-700 folder no Codex lane may write, which holds the files of `secret run --file` that the agent or an owner-side run makes, none with a name, §6.5), what doctor's secret scan found in each file (secret-scan.json, §6.5), each file a `secret get --to-file` of this host made, by its resolved path, the only ones doctor tells the owner to remove (secret-files.json, §6.5), dumps (legacy-prod-dump, mode 700), scratch
```

- **Worktrees.** Every lane worktree, Orca's too, is under `<root>/local/worktrees/`, machine-local and
  Syncthing-ignored with the rest of `local/`. Orca's `workspaceDir` is global (`~/orca/workspaces`) and
  `worktree create` takes no path, so steward makes the worktree itself and Orca shows it (decision 9).
- **Multi-repo projects.** Each repo has a `repos` entry in `project.toml`. The GitHub watcher polls every
  `watch=true` repo in one GraphQL batch, and PR keys are `(repo, number)`. Receipts may span repos: an
  auth fix ships in a platform release through the submodule bump. Each repo's `setup` command (for
  example `pnpm install --store-dir .pnpm-store`, the store a path the repo ignores) is the lane's first
  step, on lane start and on resume. A repo whose lanes need a submodule checks it out in that `setup`,
  with no key of `project.toml`: `git -c submodule.active=. submodule update -- <path>` (for FreightClaims'
  platform, `deps/freightclaims-auth`), which clones it by the URL `.gitmodules` names into the lane's own
  git directory and writes no shared `config`, which `--init` would and a Codex lane cannot (§2); an
  owner's `submodule.<name>.active = false` still keeps one out. `lane retire` removes a clean one with the
  tree and keeps a tree whose submodule holds work (§2, `lane retire`). The clone asks GitHub as the lane's
  own git does, so a Codex lane needs network access for it.
- **Customer data stays machine-local.** The legacy production dump's MANIFEST says the data must never
  leave the machine, so it goes under `local/`, which is never synced (decision 13).
- **Migration plan for FreightClaims, for when the owner says go:**
  1. Run `steward handoff` to reach a clean point: no live lanes, inbox empty, monitors stopped.
  2. Move the folders:
     - `~/Projects/CargoClaimSolutions/freightclaims-platform` → `…/freightclaims/src/`;
     - the auth clone → `src/`;
     - the legacy repos → `…/freightclaims/src/legacy/`;
     - `knowledgebase` and the ops repo → `…/freightclaims/src/`;
     - `~/legacy-prod-dump` → `local/dumps/`, keeping mode 700.
  3. Before any Claude session runs in `freightclaims/`, **rename the Claude memory directory** to the new
     path-derived slug in `~/.claude/projects/`. Then write its `project.toml`, listing each repo in `src/` that
     must not sync, and only then run plain `steward init` there, never `--new`, which refuses around checkouts
     (§6.3). It makes the root's local repository and its Orca project, moves the memory directory into
     `freightclaims/memory/` and links its path there (§6.4). Re-register each `src/` checkout as its own Orca repo, re-point the Codex project trust entries and verify recall.
  4. Keep `/Projects` excluded from the existing home folder so the two never overlap; `steward init`
     writes `~/Projects/.stignore` and makes `~/Projects` its own Syncthing folder (§6.3).
  5. Turn `~/freightclaims` into `archive/`: import its text, keep binaries as files, delete nothing.
     Leave a one-line README pointer.
  6. Run `steward resume`, `steward doctor` and one read-only lane end to end before work resumes.

## 6. Portability and multi-machine

The owner's requirement, verbatim: *"my idea behind that is to keep the workstate portable. I can set up a
sync of the ~/Projects folder via syncthing, install the tooling (git hosted) And then basically continue
the work on any machine"*. Addenda: *"honestly, we can make secrets shared... Is there a keepassxc cli?"*
and *"so we can add write and read secret tooling"*.

The owner's runbook for moving the coordinator to a second machine, a Mac first, is
[`docs/second-machine.md`](../second-machine.md).

### 6.1 What moves how

| Moves by | What |
| --- | --- |
| **Syncthing** (`~/Projects`) | Event logs, blobs, `project.toml`, `rules/`, project memory, reference code under `src/` that `project.toml` does not list as a repo (without its `.git`), archive, the owner's `drop/`, the encrypted agent vault |
| **git** (GitHub) | All code: the tool repo and every `src/<repo>` that `project.toml` lists (the ops repo among them). Lanes push branches; worktrees are recreated from branches; nothing unpushed survives a move. |
| **Re-fetched** | GitHub mirrors (PRs, CI, threads, issues), the Orca worker list |
| **Rebuilt** | The SQLite cache (`local/cache/`), `node_modules`, build outputs, dev stacks |
| **Machine-local, never moved** | The project root's local git repository (each machine's `init` makes its own), unlocked secret sessions and key files, Orca live state (`~/.config/orca`: runs, mailboxes, terminals), Docker and dev stacks, Claude and Codex session transcripts, `gh auth`, heavy slots and locks, `local/` (steward's runtime data: lane worktrees, lane locks and launch records, watcher state; customer dumps), monitor PIDs |

**Each machine's own paths (#568).** Steward runs under any user name and home, and one project works across
machines where they differ: a Linux `/home/<a>` beside a Linux `/home/<b>`, and a Mac's `/Users/<c>`. The root
is `~/Projects/<project>` on each, and steward reads no user name, so a user's only trace is the home. The
rule: **every path steward acts on is derived on the machine that acts on it, from that machine's home and
the project root as found there; a path another machine recorded in synced state is history to show, never
a path to open, link, compare or lock.**

- **What synced state holds of a path is history.** Steward writes an absolute path into `state/` only as a
  record: a `lane.started`'s `worktree`, and the composed brief and the agent's argv its `brief` and `argv`
  blobs hold, which name the root and the worktree as the starting machine had them; and the file a
  `secret.read` of `get --to-file` wrote. `steward log`, `lane show` and the viewer show them. `project.toml`,
  `rules/`, `memory/` and `vault/` hold none of steward's.
- **Every reader acts on this machine's own.** An action on a lane reads this host's launch record in
  `local/lanes/`, which names its worktree here; a lane another machine started has none here, so nothing
  acts on it from the log. A redispatch takes from the parked lane's `lane.started` its spec and the fields
  that hold no path (repo, branch, base, head, PR, issue, kind, agent, model and effort), never its composed
  brief: the new lane's preamble names this machine's root and worktree. Expectation and owner-request checks
  run only from this host's own copy (`local/monitors/checks/`), never from the log.
- **Derived on each machine.** Claude Code's project directory for the root is keyed by the root's physical
  path here, and each machine's `init` and `resume` link its own to `<root>/memory/` (§6.4), so doctor's
  `memory` line judges this machine's link. Codex's trust entries, Orca's registrations, lane worktrees,
  steward's registry, its block of `~/Projects/.stignore`, its Syncthing folder, an old vault's key file
  (`local/keys/`) and the lease's origin, a clone's, are each this machine's own.
- **The one path an owner writes.** `[secrets] secret_tool` and `keepassxc_cli` in `project.toml` may start
  with `~/`, the home the system lists for the user steward runs as on that machine, so one synced file names
  each machine's own tool (§6.5).
- Rules, notes and briefs are text: a path the owner or an agent writes into one is theirs to keep right.

`tests/test_resumehandoff.py` hands a project between two such machines, users `a` and `b`, homes of
different layout, over one root synced by its synced parts alone.

### 6.2 The lease: one coordinating machine at a time

- **What the lease guards.** One machine holds the project lease, and only the holder may:
  - dispatch;
  - merge;
  - release or tag;
  - run `steward watch github` (still one GitHub poller across all machines), `watch inbox` and
    `watch checks <group>` (one verdict on each check, #663);
  - change the lease;
  - write `project.toml` or the vault.

  Elsewhere, those commands refuse with `LEASE: held by <host> since <time> (epoch N)`, and where no machine
  holds it (no lease yet, or one released) with a LEASE line that says so and names `steward lease take`;
  a `watch github`, `watch inbox` or `watch checks <group>` that `steward root` arms skips its ticks instead,
  holding its lock (§2).
  Read-only commands, the viewer and `secret run` (reads) work everywhere. Since B9 the commands that check
  are `lane start`, `pr ready` (the merge check), `pr merge`, `watch github`, `watch inbox` and `watch checks`
  (as they run, §2), `lease take` without `--steal`, `lease release`, `handoff`, and the two that write the
  vault: `secret set` (#374), before it reads the value, and `secret drop-key-files` (#883, §6.5); release and
  tag commands take the check when they land. `init` is the only command that
  writes `project.toml`, and only into a root that has none, where no repo and so no lease can exist, so it
  holds by construction; a later command that writes it into a root that has one must take the check.
- **A hosted lane runs on a machine without the lease, for the one that holds it, its home (#779).** Home
  names the lane, its own host id, its epoch, the brief's sha256 and that of `project.toml` and the kind's
  rules (`steward lane start --hosted <lane> <home> <epoch> <sha256> <shared>`, `hostedstart`), and the other
  machine starts it as its own `lane start` does, on the plain backend, so it needs no Orca.
  - Who holds what: home holds the lease, the vault and every decision (dispatch, merge, release). The other
    machine holds the lane's worktree, launch record, lock and agent, and its events, in its own host's log;
    its own memory decides whether the lane starts.
  - It starts one only while origin says that home holds the lease at that epoch, read again just before the
    agent starts, and only with the whole brief, as a cut connection ends stdin like a brief's end does. The
    read raises its epoch to home's (`log.reserved`, below) before the lane's first event, so home applies them.
  - One agent per lane id: the start holds the lane's lock from before it looks for the lane's launch record,
    so a repeat, or one sent at once, answers "already here" and changes nothing, once that record holds the
    pid of the lane's supervisor or that one ran its agent (`ran`), whatever a relaunch left there since.
    With neither the id is used up, and says so with the step: its start ended before its agent, or while
    tmux gave no answer, so its agent may have started. So is a lane retired or stopped since, or whose start
    is logged failed (one that reported failed did start), and an id whose record cannot be read, or whose
    `lane.started` the log here already holds, from any machine; neither logs anything.
  - Both machines sync the root (§6.3), so home sends the brief alone and never a second copy of
    `project.toml` or a rule, which would have two writers. A root there whose own differ, as one that lags or
    is not the one home syncs, starts nothing, and the start may be sent again.
  - Its exit code tells home what happened, never more than is true there: 0, started, now or before; 5, the
    id starts nothing any more, as once a start refused after its launch record was written; 1 or 2, refused,
    and may be sent again. A `lane reply` or `lane send` is taken once under the id home gives it (`--given`),
    which starts with the text's sha256, so one cut off halfway is refused. Its 0 says that the message is on
    record there, once, and no more; any other answer says why it may not be, or why its relaunch was refused.
    As no `steward watch lanes` runs there, which would judge home's own lanes a second time, the tied login
    then does for that one lane what a tick of it does: it relaunches the lane for what it has not read,
    should its supervisor be gone, and says whether a supervisor runs it. Home's coordinator decides from that
    and from the lane's exit: it retires a lane that stays without one while a message is unread. `lane retire
    --hosted` also uses up an id that never started there, so a start still on its way when home retired the
    lane starts nothing.
  - Home's login key there is tied to `steward hosted` (sshd's forced command, `hostedlogin`): it takes the
    command the login asks for without a shell, runs `lane start --hosted`, `list`, `show`, `reply`, `send`
    and `retire`, and refuses all else. For each it drops the login's `SSH_*` variables, whose agent ends with
    the login, and takes `SSH_AUTH_SOCK` from that user's own manager (`systemctl --user`, on a Mac
    `launchctl`), for the lane's commits and its retire's reads of origin; and before a `reply`, `send` or
    `retire` it reads the lease, as a start does itself, so a lease home took since reaches this machine
    before it writes: while origin cannot say, it does nothing and answers 1. Whoever holds that key can still
    start an agent with that user's rights.
  - At home, `lane start --environment <name>` sends it to that machine of `project.toml`'s `[[machines]]` (a
    `name`, its `ssh` address and the project's `root` there) over ssh (`farlanes`), never with a forwarded
    agent. Home first writes a record of its own (`local/lanes/<lane>.far.json`) and `lane.sent`, so a lane it
    could not reach is listed too, as `sent`, until its `lane.started` arrives by the sync. A `lane start
    --pr` is refused while the log here, which may lag, shows another live lane, one only `sent` too, on that
    PR or, where home can read it from origin, on its branch; a PR reader is neither refused nor counted.
    A gate's circuit breaker (§8) is home's to check, by its own log and GitHub, before anything is on record or
    sent, and for one sent again until its start is in the log here; that machine, whose log may lag, does not.
    `lane send`, `reply` and `retire`, and the ack of its done, run there; none takes the lane's state from
    home's log, which is some seconds late, but a reply names the ask it answers, the latest open one home has seen, and
    its id is its text's sha256 and that ask. ssh's exit 255 says no whole answer came: the same command again
    finishes it (a reply's with the `--ask` home then names, as the lane may have asked since), found by the
    record, which keeps the start until it is answered 0 or 5 and each message until 0, also one home's log
    shows on record there: at that 0 home says it was the one sent before. Once retired there, or `--by-hand`,
    home logs `lane.retired` itself, after all of the lane it has seen, and drops the record; a retire there
    that kept the tree answers 6, which ends the mark of its ack (`acked`, §3). A lane home retired stays
    retired, whatever that machine's clock says. A machine that took the lease over has no such record, so it
    retires the lane, one still `sent` too, `--by-hand`.
  - The other machine never takes the lease for it, dispatches a lane of its own, merges, or writes the
    vault or `project.toml`: every command above still refuses there, a plain `lane start` too.
- **The arbiter is a git ref with compare-and-swap,** because Syncthing events alone cannot prevent split
  brain. While sync is delayed, two online machines could each believe the lease is free. The lease is
  `refs/steward/lease` on origin of the project's ops repo, or of its primary repo where it has no ops repo
  (the first of that role in `project.toml`). A project with neither has no lease and no arbiter: its lease
  checks pass, as it has nothing to dispatch, merge or poll on GitHub, and `doctor` says so in one line
  (`no lease arbiter`).
  - A lease is a commit, with the empty tree, whose message records host (the host id, §3), epoch, reason
    and `taken_at`, one `key: value` line each, and `hlc`, the clock of its event; a release is a commit
    after it that records `released_at` too, and a release by `handoff` `parked` too: each lane still parked,
    as `<lane id>:<digest of its start>`, which a redispatch on the next machine starts only from (§2). Every
    release records `requests` too: each owner request open on its host, as `<id>:<digest>`, which `resume`
    takes over (§2). They are unsigned, as no key prompt may stop a take.
  - Each take is a new lease, which empties this host's vouch record first (§2), one epoch above both origin's
    lease and the highest epoch the logs hold, so
    epochs only grow, through a ref deleted on origin or an arbiter moved to an ops repo added later; a
    first take creates the ref at epoch 1. Taking it
    pushes the new commit with the current one as its parent, without force: the ref update is atomic on
    GitHub and accepts only a fast-forward, so of two racing machines the second push is rejected and
    exactly one wins, and the loser refuses with the winner's LEASE line. A racing create is rejected the
    same way. No lease push is forced, so the owner's rule that pushes are never forced holds here too.
  - Every take, steal and release is also written to the log as an event (`lease.taken`, `lease.stolen`,
    `lease.released`), carrying its lease's epoch, and the cache's `lease` table is projected from them.
    Each change steward pushed is logged exactly once, replaced since or not: the event passes every check
    (its size, secrets, its file) and takes its clock under the log's lock before the push, and once the
    push lands it is written at that clock as a reconcile writes it (below), checked again under the lock,
    so whichever of the two comes first logs it. In its place before the push, under that same hold, a
    `log.reserved` event is written at that clock, at the higher of the epoch the logs hold and that of the
    lease on origin the change follows: the floor of this host's later clocks, so each event it writes while
    the push is in flight, or after its process died before the event was written, is above the change,
    whatever its own clock says (the same millisecond, a peer's clock ahead, a step back), and is never fenced
    by the lease before it. The floor itself sorts after that lease, whose epoch it carries, and before the
    next change, whose clock is above it, so nothing fences it on a change that lands. The push runs with the
    lock free: the lock is held for local work alone, so a writer bound by a deadline (the secret agent's,
    §6.5) never waits on a push, and this host's events written meanwhile are never fenced by its own change. A push that errors after origin took
    it has won, also when another change is already stacked on it. However else a landed change's event
    goes unwritten (a read-back that fails, a push that times out, a signal or a crash after the push, a
    write that fails), the next lease read reconciles it: `lease show`, `take` and `release`, and the
    holder check before each dispatch, merge check and guarded watcher's tick, log each change on origin's
    lease history that names this host and that this host's log lacks, oldest first, as its push would
    have written it: from its commit's own message, at the epoch and the clock (`hlc`) the commit records.
    So it sorts where the push's own event would have, and an event of the old holder's written after a
    reconciled steal is fenced as it would have been, while this host's own events written between its
    landed change and that read are applied, as they would have been (Fencing, below).
    - Whether a change is logged is read from the host's log itself, in its day files from the one of the
      change's clock on to the first that holds it, counting a last line that lacks only its newline (the
      next append ends it in place), never from the cache, which withholds that line. Only the host a change names logs it, and checks its log again
      under the lock first, so its own log is the one place the event can be and a lagging sync never makes
      a duplicate.
    - The walk reads this host's changes alone: git's own filter (`git log --basic-regexp --grep '^host: <id>$'
      --encoding=UTF-8`, whose syntax and encoding are named, and a push's commit names no `encoding`
      either, so neither the owner's `grep.patternType` nor an `i18n.*` changes what is matched or read) goes back
      from the tip, so no other host's commit reaches steward, and the walk stops at the first change of
      this host's that its log holds, or at one with no `hlc`. Every push reads first, so an unlogged change
      of this host only follows its newest logged one. Each unlogged change's kind is read from its parent's
      message, whoever made it. The changes come in pages of 1, 2, 4 and on, so a read parses this host's
      changes since its newest logged one, that one and each unlogged one's parent, never another host's
      change: only git's own walk, inside git, passes other hosts' commits, so a read's cost barely grows
      with them, and not with this host's changes before its newest logged one. A host that never logged a
      change parses its own changes only. A steady read is the ref's read, one `git log` that returns this host's
      newest change and the day files of this host's log from that change's clock's day to the one that
      holds its event, however long the lease's history and whoever made it: one file when its push logged
      it, and when a later read reconciled it, the files of the days in between, each one day's log.
    - A change that another host's change replaced before this host logged it (a take a steal followed, a
      release another host's take followed) is logged too, at its commit's clock, so it sorts before the
      change that replaced it. Its host's events written while it held the change are then under it and
      applied, as in the push world, and those written after the replacing change are fenced. Left unlogged,
      they would sort after the lease before it, which may be another host's whose epoch this host had not
      synced, and be fenced for good.
    - A lease commit with no `hlc` was not made by steward (every steward push records one), so it has no
      event to reconcile. `doctor`, which writes nothing, only reads the ref.
    - A change's event has a clock above the clock the lease commit before it records, and above every
      clock in the logs, so a change sorts after the one it replaced and after every event its host has
      seen, whatever the hosts' clocks say. A reconciled event keeps the clock its push chose, which may be
      below the host's events since. It is written into the host's newest day file (or its clock's, when
      that is newer), so the clock and epoch the next event starts from, on every host the log syncs to,
      and the epoch the next take counts from, are the highest of the host's last line with a clock in that
      file and the lease events after it, the reconciled one among them, whichever day its clock is on.
  - The holder re-reads the ref (`git ls-remote`, which is cheap and does not use the API rate limit)
    before each dispatch and merge check, and beside the ticks of a guarded watcher (§2). Every read asks GitHub
    by https first, as a lane's push reaches it (the owner's credential helper), and by origin's own URL
    only when that fails or gives no answer: an ssh origin whose identities are absent gave no answer for
    60 s (#548), while a host with no https credentials, or whose https asks hang (a credential helper
    waiting on a locked keyring), still reads by ssh; where both hang, a read refuses after 120 s. A guarded
    watcher whose reads fail ticks on the last read that found the lease here for 10 minutes (§2). Every
    change pushes by origin's own URL.
- **Stealing the lease from a dead machine** is `steward lease take --steal --reason "<why>"`. The skill
  requires the owner's explicit OK. It bumps the epoch like any take, and needs its reason.
- **Fencing.** Every event carries the epoch current on its host when it was written (§3). An event whose
  epoch is below the epoch of the latest lease taken before it in log order (`lease.taken` or
  `lease.stolen`) is *fenced* when another host took that lease: it was written by a host that had not yet
  seen it. An event of the host that took it is never fenced by it, as that host held the lease when it
  wrote it: its events written between its landed change and the read that logged it carry the epoch
  before (`cache.UNDER`). A host that reads on origin another host's lease whose epoch is above the one its
  logs hold (a push refused after a lost take, steal or release, or any lease read but doctor's) writes a
  `log.reserved` floor at that epoch, after the clock its commit records, before it writes another event.
  So its later events carry that epoch and sort after that change, and a lease it has seen never fences
  them, whether or not that change's own event has synced to it yet. Every event the
  taker has seen (origin's lease commit and the logs synced to it) sorts before the take, so is never
  fenced by it. An event of the old holder that the taker never saw is concurrent with the take, and its
  clock decides; fencing such an event is what a steal is for, by design: it is kept and shown fenced, never
  dropped. It stays in the log
  and in the cache's `events` table and its search rows, and `steward log`, `steward now` (under Lease) and
  the viewer mark it, but it is never applied as current state. Every projection ignores it, which is each
  table projected from events: `lanes` (`lane.started`, `.supervisor`, `.session`, `.dispatched`,
  `.heartbeat`, `.ask`, `.reply`, `.resumed`, `.done`, `.exited`, `.stopped`, `.retired`, `.refused`),
  `expectations` (`expect.added`, `.met`, `.overdue`, `.closed`), `pins` (`pin.added`, `.removed`), `gates`
  (`gate.recorded`), `reports` and `attachments` with their search rows (`report.opened`, `.appended`,
  `.attached`) and `lease` itself (`lease.taken`, `.stolen`, `.released`). So does every reader that folds
  current state from the events themselves: a lane's state (its phase, asks, replies and reads, which `now`,
  `lane check` and `watch lanes` read), the inbox's entries, deliveries and acknowledgements, the
  expectations a `lane.done` meets, the github watcher's transitions and the failing checks of `watch
  checks`. Only what shows the log as it is reads fenced events, each marked `(fenced)` (`steward log`, `lane
  show`, whose `--json` gives each event `fenced`, and the viewer's Log and lane pages), and the Orca pull, which logs a message only once whatever its epoch. The mirrors
  (`prs`, `monitors`) are not projected from events, so fencing does not touch them.
- Taking the lease needs GitHub to be reachable, which dispatch and merge need anyway.

### 6.3 Syncthing rules

`~/Projects` is its own Syncthing folder. Today `/Projects` is excluded from the home folder, and it stays
excluded there. `init` (which `install` runs) writes `~/Projects/.stignore` from a template, observing the ordering rule
already learned on this host: Syncthing stops skipping ignored directories once it meets a nested `!`
include, so **every whole-tree exclusion comes first and the nested `!` includes come last**.

```
// steward: its block begins; steward writes it anew from each project.toml under ~/Projects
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
**/.git
**/*.db-wal
**/*.db-shm
// one block per project.toml found under ~/Projects, the same scan that registers them (the tool's root's always)
/kulmin/steward/.git
/kulmin/steward/src/steward
/kulmin/steward/local
/CargoClaimSolutions/freightclaims/.git
/CargoClaimSolutions/freightclaims/src/freightclaims-platform
/CargoClaimSolutions/freightclaims/src/freightclaims-auth
/CargoClaimSolutions/freightclaims/src/.github
/CargoClaimSolutions/freightclaims/src/ops
/CargoClaimSolutions/freightclaims/local
// every git checkout under ~/Projects outside a project, at any depth, whole
/<other checkout>
// steward: its block ends; every line outside the block is the owner's, kept as it is
// 2. nested includes LAST: the owner's own lines, if any
```

Steward owns only its block, between its two marker lines, each found as a whole line, never where a comment
quotes it, and drops a line of it only in an `init` a person runs (below);
every other line of the file is the owner's, and stays byte for byte as it is. A file without the markers keeps all it holds,
after the block steward adds first, so the block's whole-tree exclusions come before any `!` line of the
owner's; only an `#escape=` line and those above it stay above the block, as Syncthing refuses the whole file
with one below a pattern. Marker lines out of their one pair (a begin without its end, an end before its begin, two of either)
refuse, naming the repair of those lines alone: remove a stray one, or put back a missing one, and keep every
line between them, as one may be all that keeps a file on this machine. Anything there but a file (a directory, a link) refuses with its kind, as steward writes
nothing over it.

The repos `project.toml` lists under `src/` (the tool's own checkout and the ops repo included) are not
synced, because code moves by git; syncing a live `.git` directory risks a torn index. The rest of `src/`,
the reference code with no repo entry (FreightClaims' legacy C# sources, the knowledge base), syncs without
its `.git`, so the project root stays self-contained (§5). The root's own `.git` is excluded too: its local
repository is per machine, and each machine's `init` makes its own. Each project's `local` is excluded
because it holds that machine's runtime data (§2): live lane worktrees with their git pointers, lane locks
and the SQLite cache, which a sync would tear or carry to a machine where they mean nothing. Projects sit at
different depths, so the exclusions are anchored per project rather than written as depth wildcards: a bare `**/src` would also
drop the `src` folders inside the synced reference code. The file is never synced and `projects.toml` is
machine-local, so `init` (which `install` runs) and `resume` register every `project.toml` found under
`~/Projects` and bring the block up to date before anything is cloned (below).

**Kept up to date (#669).** A project made on one machine syncs to the others, whose own `.stignore` does not
list it yet. So `steward watch sync` adds its lines within a minute, and those of a repo a project lists anew,
and writes nothing while none is missing. `lane start` does so before it makes a worktree, refused only for a
fault of its own root or a folder above it, or of a first block (below), and where the whole file does not
provably ignore what its own root keeps here (`syncblock.keeps`), naming the line, each decided before the
write, so a refusal leaves the file as it was (`syncplan.keep_out`), `handoff` the same before anything of the
project changes, as where the file does not prove it steward cannot tell which files of a delisted clone the
next machine needs (#690), and `resume` before it clones, so no lane and no clone waits on that minute.
`steward root` arms the watcher whether or not its host holds the lease; the relay and `steward adopt` start
no watcher, this one neither, while `arming.away` says why, as after
a handoff or once another host took the lease. A machine on which none runs has its block as the last `init`,
`resume` or `lane start` there left it.

**A write no person ran only inserts (`syncplan.added`).** The watcher, `lane start`, `resume` and the `init`
that `install` runs (`--unattended`) insert what steward's block lacks of the machine-local lines of each
project whose `project.toml` loads: its root's `.git` and `.git.partial`, each listed `src/<repo>` and
`src/.<repo>.clone`, and `local`. Every byte of the file stays. A `project.toml` that is away, cut or lists
fewer repos says nothing of what is still on this disk, and Syncthing deletes nothing it ignores, so a line
lost there would sync an `.env`. Such a write names no other checkout, so a `.git` above, in or below a project
changes nothing: its scan goes on past one, and passes by only the paths the block names. A project's own line
goes above the other checkouts' even where one of those is the same, as a person's `init` may drop that one.
The one exception is a file that holds neither marker line: it has nothing to lose, so it gets its first block
whole, the other checkouts too, as a second machine needs before it accepts the share. No later write of these
names a checkout the first block missed, so a first block waits, its cause told once, for each directory
steward cannot list, each name no line can hold, and a scan that ends before the root that runs it, as at a
`.git` around it, whose line would hide that root. One marker line alone is damage, never a first block, and a
root outside `~/Projects` adds to a block that is there and never starts one.

**A place at fault is left out alone.** A directory steward cannot list, a `project.toml` that does not load, a
project whose `src`, `local` or listed `src/<repo>` is a link, a name no line can hold, and the root that runs
it where a project around it ends the scan: such a write
leaves each out, inserts every other project's lines, and says why, once (`syncplan.added` returns each with
its cause): the watcher as a `SYNC` line, `resume` and `install`'s `init` as a `WARN`.

**A line of the owner's above the block that may let back in anything the block excludes** (a `!` line, an
`#include`, an `#escape=`, which changes how Syncthing reads each line after it) is told by the watcher once per line while it stands, by the one check a person's `init` refuses and doctor FAILs
by (`syncblock.unproven`), whatever else is at fault, whichever project it touches, and also where it happens
to let in nothing that is here. It stops no insertion, as a line more never hurts. Only what
concerns the file itself (its marker lines, a save that fails, a first block that waits) stops the whole. `init`, `resume`
and doctor still refuse, or FAIL, for the same faults where their own scan meets them, naming the cause and
the step.

**`steward init`, run by a person, plans the block anew (`syncplan.planned`)** and prints each line that drops.
It keeps a line of a project's own (one of the forms above) while its path is on this disk, whatever a
`project.toml` says now, and its
scan enters no such path, so a lane's worktree left in a gone project's `local/` is no project. It keeps none
that would hide what syncs: the root's own path or one above it, nor one in a project but as that project's own,
as of a `project.toml` in its reference code, which a write took for a project while the one around it was away. A
dropped line whose path is still on this disk and now syncs, as of a checkout around which a project that does not
list it synced in, says so, with the step that keeps it here; that of a checkout that became a project does not, as a
project is to sync. It alone
excludes a checkout made since, whole, and alone makes one excluded whole a project's: until then that
project's `resume` refuses and doctor's `sync` line FAILs, each naming `steward init`. It alone brings a
whole-tree line a newer steward adds.

**A line names one path, so what moves away from it syncs.** `steward init --new`, and plain `init` where it
waits for a `project.toml`, refuse around a project or a checkout, in the new root's `src/` too, before they
write anything: the step is a `project.toml` that lists each checkout, written first, then plain `init`. And
`handoff --here` refuses before a root moves on this machine (`move.stranded`, `docs/move-root.md`) for
each line of the file, the owner's too, that names a path in the root which is here and which
`syncrules.excluded` would not exclude at the new path: a delisted repo's clone, or what an owner's line keeps
here. It reads a line up to its first wildcard, as steward does not tell what one matches, and looks for each name
of the path in either Unicode form. A `**` among the names of the root's own path, a `(?i)` line for a path in
the root and an `#include` or `#escape=`, which steward does not follow, each count as naming the whole root, so each
refuses. A line that matches at any depth (`scratch`, `**/scratch`, `/**/scratch`) does at the new path too,
so it passes.

`syncplan.write` is the one writer of both, under one lock of this host's (`stignore.lock` beside the registry) from
the plan to the write, so no coordinator puts back a block another has just renewed. No lock of steward's binds
an editor or Syncthing's GUI, so it reads the file again right before the write, and plans anew where it
differs. Where the watcher leaves a place out, finds such a line of the owner's or cannot write at all, the log holds why (`sync.stuck`), said as
one `SYNC` line per cause while that cause stands. Each told cause that a tick does not find is logged too
(`sync.cleared`), so it is said again when it comes back, whatever else still stands. The one cost: a cause that
another fault hid for a while, as a missing marker line hides all others, is said once more when it is seen again.

The block of the root whose `src/` holds the checkout steward runs from,
`<root>/src/<repo>` strictly below `~/Projects`, is always written, even before that root's `project.toml`
syncs in, so the tool's clone never syncs wherever its root is (#471, #646); a lane's worktree or a checkout
outside `~/Projects` adds none. The scan that finds them
is one walk of `~/Projects` per run, bounded: it enters no project's root and no checkout, nor a `.git` or a
`node_modules` anywhere, but it does enter a `src/` outside a project, nor Syncthing's own (`.stfolder`, `.stversions`, a conflict copy, a
`.syncthing.*.tmp`: `syncrules.own`, the one definition the needed set reads too), so a `project.toml` inside a
project or a checkout is not another project, nor is the old copy Syncthing's versioning keeps of one
under `.stversions/`, and a directory it cannot list refuses, never read as empty. Each `project.toml` it
finds is read by `config.load`, so each of its values is checked for its type and form as that project's own
commands check it, and one that fails refuses, naming its file and key. A project or a checkout with a
line break in any name of its path under `~/Projects`, an ancestor's too, refuses, as no `.stignore` line can
hold it. A second machine clones the tool and runs `install` before it accepts the share, so its block,
which excludes that clone and each of its own checkouts, is there first (`docs/second-machine.md`, step 2,
#471). A git checkout under `~/Projects` that is not a registered project (another repo the owner
keeps there) gets its own exclusion too: the generator excludes every directory outside a registered project, at any depth and under a
`src/` too, that holds a `.git` and no `project.toml`. Inside a registered project, whose block excludes only its root `.git` and the `.git.partial` that `init`
makes it in, its listed `src/<repo>` clones, each with the dot-name `src/.<repo>.clone` it is cloned in, and `local`, the whole-tree `**/.git` excludes the `.git` of each other nested
checkout at any depth (`src/legacy/*/.git`, `src/knowledgebase/.git`), with no walk of the reference code,
so it still syncs without its `.git`, as `syncrules.excluded` has it. Each line excludes a path by its name
under `~/Projects`, and Syncthing follows no link: it syncs what a link leads to by that target's own path,
which no line excludes. So `resume` refuses, before the block is written, where any project's `src`, `local`
or listed `src/<repo>` is a link, by lstat, steward's own project too, and `handoff` refuses so for its
project (`syncplan.unlinked`), naming the link and the fix, a directory there in its place; neither follows a
link to exclude where it leads. What a project's root syncs is one definition in
steward (`syncrules.excluded`: the whole-tree exclusions and the project's block), which this generation
writes as lines and `handoff` checks Syncthing against (§6.6 step 6); a clone in `src/` that the block excludes
as the project's own though no `[[repos]]` entry names it now (a delisted repo's) does not sync either, so
`handoff` asks nothing of it (`syncblock.unlisted`) unless a line above the block lets it back in, but it does
ask for other code a line keeps here, as of a
checkout excluded whole before the project was. It compares each name as Syncthing's
matcher does (`ignorefile.folded`, which `synced`'s reading of a `.stignore` uses too): case-insensitively on
macOS, where Syncthing's patterns always are, else only for a `(?i)` pattern, so a reference code's `Dist/`
is excluded on a Mac and synced on Linux, as Syncthing does; lowered as Go's `strings.ToLower` lowers, each
character alone (U+0130 to `i`, no final sigma). No live `.git` syncs, including the
nested ones such as those under `CargoClaimSolutions/`. Until steward writes the ignore file (phase 4b),
`doctor`'s `root.repo` check warns when a Syncthing folder may sync the root's `.git`, and says to exclude it
there.
`doctor` checks that the ignore file holds the block a person's `init` would write now (`syncblock.current`):
it FAILs, naming `steward init`, for a line the block lacks, and for any more than that but a project's own line of a
path gone from this disk, as another may keep needed files here or let local ones out, and a gone checkout's
would keep a project made at its path since from coming here. It checks that the root syncs by the
predicate below and its folder is shared with another device, warns on a Syncthing conflict copy in
`memory/` and FAILs on one in the log, each by resume's test of a conflict copy (`syncrules.copied`). A file
is one exactly when its name is one Syncthing gives a copy (`syncrules.CONFLICT`, v2.1.7's `conflictName`):
`<stem>.sync-conflict-<8 digits>-<6 digits>-<7 characters of A-Z2-7><ext>`, `<ext>` empty or one dot and no
other. A note, a folder or Syncthing's `.syncthing.<name>.tmp` that only holds `.sync-conflict-` is none.

**The folder (#454).** After it writes the block, `init` makes `~/Projects` a Syncthing folder of its own
through the REST API (`syncshare.share`): ID `steward-projects`, labelled Projects, send and receive, with
this device alone. A folder already at `~/Projects`, matched by identity, is left as it is. Steward never
changes another folder.

Whether a root syncs correctly is one predicate (`syncshare.unsynced`), which `init`, `doctor` and `resume`
all decide by, each reason with the one fix that clears it, in the same words:
- no folder lies inside `~/Projects`, as one the owner made for a single project: it never reads
  `~/Projects/.stignore`, so the owner removes it in Syncthing's GUI, even beside a `~/Projects` folder;
- no folder around `~/Projects` (the home folder) may sync it, by `synced`'s proof: it would send what the
  block excludes to its own peers, so the owner adds `/Projects` to that folder's `.stignore` (or takes out its
  `#escape=` line), even beside a `~/Projects` folder;
- `~/Projects` is a folder, which `init` makes;
- no line of `~/Projects/.stignore`, the owner's below the block too, provably excludes the root or its
  `project.toml`, `rules/`, `state/`, `memory/` or `vault/`, as Syncthing's first matching line decides
  (`ignorefile.decides`), named by its number in the file as it is on disk. Such a line is always the
  owner's: `planned` refuses a block that excludes a root it registers (one under a directory a whole-tree
  line names, a `target`, say), naming the move, so steward never writes one, nor names its own line;
- no name on this disk under `~/Projects` differs only by case, folded as a macOS peer folds it
  (`ignorefile.folded`), from one the folder holds: each project here and each directory on its way, and each
  name at the top of the folder's index (`syncshare.indexed`, `/rest/db/browse`), which holds the names of
  every device that shares it, unless the folder is paused (#471). A browse walks the whole index (#530), so
  steward skips it while the index counts as many items as this device has, this device needs none
  (`/rest/db/status`, a read of Syncthing's counts) and no two names at the top of `~/Projects` on this
  disk fold alike: each name the browse would list is then this device's at its global version, on this
  disk as its last scan found it, so none can clash. Where two names here fold alike, steward browses, and
  Syncthing's own matcher decides which of them it carries, whatever the ignore patterns. Equal totals alone
  do not suffice, as Syncthing counts a name this device holds only as a deleted record on both sides while
  another device has it live. Until a scan ends, the index can hold a name this disk no longer has, as a
  resumed folder's holds the root's old one: the browse would list it, so `init` scans each folder it
  resumes before resume reads the index. A case-insensitive disk, as a Mac's,
  holds the two as one entry. Syncthing then brings neither beside the other: a remote file that would
  clash with a local one "cannot be synchronized to such a system and will be reported as a case conflict",
  in its GUI alone (Syncthing docs, Understanding Synchronization, case sensitivity). So a Mac's
  `FreightClaims/` beside the Linux root `freightclaims` keeps that root off the Mac, with nothing in steward
  to say so. The owner renames or moves the one that is no project here, on the machine that has it; the
  runbook does so before the share is accepted.

`init` makes the folder only where the root would then sync correctly; else it prints the first reason
(`todo:`). It prints the owner's steps instead where Syncthing cannot be asked, or another folder has the ID
already, as a POST of an ID Syncthing has replaces that folder (Syncthing 2.1.7).

The owner does the rest once per device: pairs the machines and shares the folder with the other one, which
accepts it at `~/Projects` (`docs/second-machine.md`). Doctor's `sync` line FAILs, naming why, until the
root syncs: `~/Projects/.stignore` does not hold steward's block as steward writes it now (above); a reason of the predicate;
the folder that holds the root (`handoffsync.folder_of`) is paused or sends nothing, cannot load `~/Projects/.stignore`
(a pattern that is not UTF-8 or that Syncthing cannot parse, an `#include` of a missing file, an `#escape=` line
below a pattern), in Syncthing's own words (`/rest/db/ignores`, which reads the file now, where the folder's
state says so only after its next scan), or is shared with no other device; Syncthing cannot be asked; or the
root is not under `~/Projects`.

### 6.4 Memory and agent state

- **Claude project memory moves into the project tree** (`<project>/memory/`), so it syncs (owner,
  2026-11-05: *"the idea is that project memories are shared between machines as well"*). Every machine's
  `steward init` (and `resume`, once it exists) makes that machine's Claude memory path for the root a symlink
  to it, so a note written on one machine is recalled on another once Syncthing has synced it (#371).
  - **The path is Claude Code's own** (2.1.316): `$CLAUDE_CONFIG_DIR`, else `~/.claude`, then
    `projects/<slug>/memory`. The slug is the physical path of the session's git root with each UTF-16 unit
    that is not an ASCII letter or digit made `-`; past 200 units it is cut there and ends in `-` and the
    path's 32-bit string hash in base 36.
  - **Only the root is linked.** A lane's session is keyed by its clone's main checkout (`src/<repo>`), the
    git root of its worktree, so it never reaches the root's memory; only the coordinator writes memory.
  - **Linking never loses a note, as it moves only whole directories.** Syncthing may write into `memory/` at
    any moment, so a note-by-note merge there would be check-then-act. A second machine whose `memory/`
    arrived by sync only links. A real directory at Claude's path moves into an empty `memory/` by one rename,
    which fails once sync has put anything there. When both hold notes, nothing merges: the directory moves
    intact to `memory/unmerged-<host>-<UTC date>/`, to be merged by hand, and the link is made, so sharing
    starts at once. An empty directory, which Claude makes at each session start, is only removed. Across
    filesystems nothing moves, as a copy would lose a note Claude writes meanwhile: init refuses, names both
    paths and says how to move the notes by hand, as it does for a link that leads elsewhere.
  - `doctor`'s `memory` check says whether the link leads to `memory/`, and WARNs instead of OK while the
    `sync` line FAILs, as the memory then syncs nowhere (§6.3, #454); it names any other state and its fix,
    and warns on each `unmerged-<host>-<UTC date>` folder init made, so a note whose name only shares a part
    with it, like `unmerged-prs.md`, gets no warning, and on each conflict copy there by resume's test
    (`syncrules.copied`, §6.3), so a note whose name only holds Syncthing's mark, like
    `howto.sync-conflict-resolution.md`, gets no warning either, and resume does not refuse it.
  - **Claude's own overrides are named, never followed.** While `autoMemoryDirectory` is set in a settings
    file Claude reads, or `CLAUDE_COWORK_MEMORY_PATH_OVERRIDE`, `CLAUDE_CODE_REMOTE_MEMORY_DIR` or
    `CLAUDE_CODE_PROJECT_DIR_NAME` with `CLAUDE_CONFIG_DIR` is set, Claude keeps its memory elsewhere and the
    link is unused: `init` and `doctor` warn, naming it, that memory is then not shared.

  The link is built (#376), and the coordinator's live check found this host's coordinator memory resolving
  through it into `<root>/memory/` (#506). What is left is recall on a second machine, in phase 4b. A bind
  mount is no fallback: it needs root, and macOS has none. Only the lease holder's root writes memory. Lanes on other machines never run, because handoff
  requires them to be finished.
- **A Codex root reads the same notes, by an export.** Codex has no memory directory to link, so
  `steward memory export` writes the notes into `AGENTS.md` of the root's Codex home,
  `<root>/local/codex/root` (§7 item 4), which codex-cli 0.167.2 loads whole at each start, ahead of the
  project's own `AGENTS.md` (Verified vs assumed, §7). The index `MEMORY.md` comes first, then each note,
  whole and as its bytes, under its name. A note is a file named `*.md` directly in `memory/`; a folder (init's
  `unmerged-<host>-<UTC date>/`), a link and a Syncthing conflict copy are none, and doctor names the
  folder and the copy. It reads the notes and writes the file below the root alone, through no link, so it
  never writes the owner's `~/.codex` or `$CODEX_HOME`. It refuses a home holding `AGENTS.override.md`,
  which Codex loads in place of `AGENTS.md`, naming it. `steward root --agent codex` runs it before each
  launch and does not start when it refuses or fails, so a Codex root starts on the notes as they are then
  or not at all. The export is a copy, never a store: a
  Codex coordinator saves a fact as a note in `memory/` (index line and note, as Claude's memory does),
  and reads it back from the export at its next start.
- Session transcripts and Codex's own memories stay machine-local. Anything worth keeping becomes a note,
  a decision or a memory fact.

### 6.5 Secrets: KeePassXC, shared and encrypted

**The KeePassXC CLI exists.** `keepassxc-cli` ships with KeePassXC and supports `show`, `ls`, `add`, `edit`,
`rm`, `merge`, `export`, key files (`-k`) and YubiKey challenge-response (`-y`). KeePassXC and its CLI
are installed on this host. The Secret Service provider stays `gnome-keyring-daemon` (#447, below).

- **Vaults.** There are two, so that personal secrets stay out of agents' reach by construction, not just
  by policy:
  - `<root>/vault/agents.kdbx` holds only what agents may use, in a group per project
    (`agents/freightclaims/...`). It is synced: KDBX is encrypted at rest. Like everything of steward's,
    it lives under the project root (the owner, 2026-10-19). Its password is its own, never the personal
    vault's or one reused elsewhere: a same-uid process can obtain it (below).
  - **No group or entry name in the agent vault holds a `/`.** `keepassxc-cli` resolves a path as one
    string, the group names and the title joined by `/`, first match winning, so `show agents/app/api` reads
    an entry titled `app/api` in the group `agents` as readily as `api` in `agents/app`; and its CSV export
    joins group names with `/` too, so it cannot tell a slash inside a name from a nested group. So a path
    is the entry's only where no name holds one. `secret list` leaves out an entry whose title holds a `/`;
    a group name that holds one, which the export cannot tell from a nested group, this rule alone covers, as
    it does every path `secret run` is given; the owner keeps it, and steward does not check it. `secret set`
    writes the entry that the tool finds at the path, never a mix of two.
  - The owner's personal vault is never exposed through Secret Service on an agent machine and never
    opened by steward.
- **The password alone opens a vault,** on every machine it syncs to (the owner, 2026-12-26, #883). A vault
  made before that needs its key file too, `<root>/local/keys/agents.keyx` (mode 600, never synced), until it
  is changed. Steward opens both kinds, and `KeePassXC.call` alone tells them apart: no byte of a vault says
  which it is, and `keepassxc-cli` exits 1 for the wrong kind as for a wrong password. So a call that exits
  so is tried once more the other way where a key file is here, first as the vault last opened. A sync that
  changes the kind under a running agent, either way, needs no new unlock. Where no key file is here (missing,
  empty or unreadable), a vault that does not open refuses saying that the password may be wrong, the
  vault missing, damaged or unreadable, or an old one that needs that file, and where to copy it; `ls`
  tells it from an entry the vault lacks.
- **Taking the key file off (#883).** `steward secret drop-key-files`, run by the owner on each machine,
  changes every vault of the projects registered there, from whichever of them it is started. It refuses as
  `unlock` does under agent markers or without a terminal on stdin. It names the vaults first. The present
  password comes from the OS keyring where that keeps one that opens the vault, else from a prompt.
  - **What the end says** of each vault comes from one record, noted as its turn goes (`secretkeyfiles.Turn`).
    Before the exchange stands: `stays as it was`, the first cause, with its own step, and that any new password
    shown for it is not in use. From then on: `done`, or `changed` where something failed after it, as an OS
    keyring that is locked, does not answer or does not keep the new password; for a change of this run
    alone, which password opens it, its new one or the one it had, and where the original is; and after
    `changed` the one step, to type this command there again, which does all that is left. Of a vault that an
    earlier run changed, whose end the owner may not have seen, or that no password opened, it says to keep any
    new password an earlier run gave it. A stop waits for the exchange's own step. A failure leaves the other
    vaults to go on and exits 1; a Ctrl-C stops the command, says the same of every vault and exits 130, and any
    after it is ignored, as is one while the end is said. An agent just forked takes no stop until it has left
    the terminal.
  - **The same command again,** here after whatever cut a run, a dropped connection or a SIGKILL included, or
    on another machine once the vault has synced, does what is left. A vault its password alone opens is
    changed already, so nothing is written to it and it needs no lease. The OS keyring is given the password
    where the one it keeps does not open the vault, asked for once. An agent that ran is started anew, as it
    may hold the old password, and one is started where the keyring starts none: that one ends with its
    terminal, and `steward secret remember` keeps the password. So the end tells the owner to type the command
    on each machine.
  - **The lease (§6.2).** A vault is changed only on the machine that holds its project's lease, as two that
    changed one would make two versions, of which Syncthing sets one aside. Origin is read before a new
    password is asked for and again right before the exchange, while steward holds the vault's lock. A handoff
    that comes to that lock meanwhile waits for it. One that passed it before may release the lease right
    after the second read, as a steal or a `lease release` may: unseen here, but that handoff ends, and so
    sends the owner to the next machine, only once the changed vault has synced. Elsewhere the vault stays as
    it was, and the end names the machine that holds the lease, to type the command there first and here again
    once the vault has synced. So it does where no machine holds it, never taken or released, naming the
    command that takes it. Where origin cannot be read, it says what git said. A typed password that does not
    open the vault there may be wrong, or the vault still the one from before the change, also one whose key
    file is not here, so the end says both causes and the holder. A project without a repo has no lease and
    passes, as for `secret set`: there the owner types the command on one machine and lets the vault sync
    before the next.
  - **A checked copy.** The vault's copy, in `local/keys/`, which never syncs, loses its key file by
    `keepassxc-cli db-edit --unset-key-file`, is opened by its password alone and compared with the vault.
    An XML export shows each group, entry, attribute, attachment and old version. Any difference leaves the
    vault as it was, but for the white space between an export's elements, the order of the vault's custom
    data, and the filler and the stamp KeePassXC sets anew in it. Of a KDBX 4 vault the export lacks the
    attachments' content, so steward leaves such a vault as it was and names the way in the KeePassXC app.
  - **No agent meanwhile.** An agent's write that opened the vault before the exchange and saved it after would
    bring the old vault back. So after the prompts steward ends the agent, which first answers the request it
    is at, and holds the vault's lock from before the copy until the OS keyring keeps a new password, so none
    starts. A lane's command waits for that lock, as it does while an agent starts; one queued at the ending
    agent is refused, as at `steward secret lock`. Then one is started at this terminal, with the password
    that opens the vault now, also where the vault stayed as it was: where one ran, and, as a run that was cut
    may have ended it, wherever the OS keyring starts none.
  - **One exchange.** The copy and the vault change places in one step of the system's (`renameat2` with
    `RENAME_EXCHANGE`, macOS's `renamex_np` with `RENAME_SWAP`), so the path never lacks a vault that opens,
    and the original is then in `local/keys/` as `agents.<time>.kdbx`, which steward never deletes, nor the
    key file. A run killed before the exchange leaves its copy there, under such a name too. A version a sync
    brought meanwhile is found by its bytes, right before the exchange or in what
    comes out of it, which then goes back. A file system without that step, or a `local/` on another one,
    leaves the vault as it was.
  - **The KeePassXC app** leaves no sign of which vaults it has open, so while it runs, steward asks the owner
    to quit it before the copy, and leaves the vault as it was where it still runs before the exchange.
  - **A new password,** offered for each vault, and by `create` too, is one steward makes (125 bits). It shows
    on the terminal's other screen, which has no scrollback and is wiped, until Enter, and is used only once
    the owner has typed or pasted it back after that, so one never saved locks nobody out. A terminal that
    cannot hide it refuses, and so does an Orca terminal, naming one outside Orca: Orca (1.4.305) appends all
    that its terminals show, the other screen too, to a file of each (`output.log`) every 5 seconds. Steward
    knows one by `TERM_PROGRAM` or `ORCA_PANE_KEY`, which an ssh session in one does not carry, so it shows one
    there, and `docs/second-machine.md` tells the owner to use neither. Then the OS keyring, where it may hold
    the old one, is given it and read back.
- **Making the vault (#466).** `steward secret create`, run once per project by the owner at their own
  terminal, from the root, makes `vault/agents.kdbx` with `keepassxc-cli db-create`, opened by a password
  typed twice, or a strong one steward makes (above), and nothing else; an old key file at its path is neither
  used nor changed. It then makes a
  group for each level of `secrets.agent_prefix` with `keepassxc-cli mkdir`, one call per level (`agents`, then
  `agents/freightclaims`), as `mkdir` needs the parent group to exist. It refuses as `unlock` does under agent
  markers or without a terminal on stdin. Then, before its prompt, it refuses a `keepassxc-cli` it does not
  find, an empty `agent_prefix`, and a vault already at its path, a link to nothing included, as is a `vault/`
  that is a link to nothing (a disk not mounted), behind which a vault may be.
  Two passwords that differ make nothing. The password goes onto the tool's stdin alone, twice for
  `db-create` (typed and repeated) and once for each `mkdir`, never argv, the environment or a log. All it
  makes is the owner's alone from the start (umask 077). It is a WRITE command, which no lane runs.
  - **It never touches a vault it did not make.** The prompt takes as long as the owner likes, and Syncthing
    may deliver a vault meanwhile, or a second `create` finish. So the tool never writes at the vault's path.
    The vault is made, groups included, in a folder of this run's own beside it
    (`vault/.agents.kdbx.<random>/`), then linked in with `link`, which never replaces a name. A name already
    there refuses
    (`refused: a vault was put at <path> meanwhile, and steward never replaces one; it kept nothing it
    made`) and stays as it was. A failure, or a SIGINT, SIGTERM or SIGHUP while the tool runs
    (the owner closing the terminal, an ssh session that drops), removes only this run's folder: a signal
    there ends the tool's group, and steward ends by that signal once the folder is gone. So no vault is
    made, and a rerun goes ahead. A signal after the last call lets it be linked in first. Only a signal
    steward does not catch (SIGKILL, SIGQUIT) or a power loss leaves this run's folder, under a dot-name no
    command reads, which syncs until the owner removes it.
  - **The next step is the backend's.** On `keepassxc`, the success line and the refusal for a vault already
    there name `steward secret remember` and `steward secret unlock`; on `secret-service`, where both refuse,
    they name none.
- **The OS keyring stays the desktop's own (the owner, #447).** KeePassXC never becomes the desktop's
  Secret Service provider: gnome-keyring keeps `org.freedesktop.secrets` on Linux, and the login Keychain
  stays macOS's. The OS keyring holds desktop apps' secrets and, where the owner keeps it there, the vault's
  unlock password (below). agents.kdbx is reached only through steward's own agent. So the `default` alias
  never sends a desktop app's secret into agents.kdbx, and the question of where those secrets would go is
  closed. The `secret-service` backend, which reads agents.kdbx through KeePassXC serving Secret Service, has
  no premise left, and its removal is a change of its own. What B6 found of that path stays below as the
  spike's record, not as a plan.
- **What B6 found of KeePassXC as Secret Service (a closed path).** KeePassXC runs as the freedesktop Secret
  Service provider, exposing only the `agents` group of the agent vault. Entries carry the same attributes as today, for example
  `service=freightclaims-e2e environment=staging purpose=legacy-canonical-comparison`. Existing
  `secret-tool lookup …` calls then keep working unchanged. Phase 1b checked this on that exact entry (B6,
  #390): on a private bus, with a scratch vault, KeePassXC 2.8.0 and libsecret 0.21.8. B6's report and its
  gate's review on #409 hold the evidence; a claim below that neither observed says so. As on gnome-keyring,
  matching is exact and case-sensitive in key and value, and a subset of an item's attributes matches it.
  No lookup or search returns an entry outside the exposed group.
  - **KeePassXC alone serves Secret Service.** Only one provider can own `org.freedesktop.secrets`, so
    while gnome-keyring owns it, or takes it when KeePassXC is down, lookups reach gnome-keyring's items.
    A switch would have had to hold this property: KeePassXC alone serves Secret Service for the owner's
    session, and nothing else starts or owns `org.freedesktop.secrets`. The spike tested no switch; the start
    paths seen so far, which are examples, not a complete list, are kept here. Read from the system's files and not run: D-Bus activation by three system service files,
    `org.freedesktop.secrets.service`, `org.freedesktop.impl.portal.Secret.service` and
    `org.gnome.keyring.service`; greetd's PAM session, which loads `pam_gnome_keyring` with `auto_start`;
    the systemd user unit `gnome-keyring-daemon.service` (`--components=pkcs11,secrets`) and its `.socket`,
    enabled for every user; and the XDG autostart entry `gnome-keyring-secrets.desktop`, shown only in
    GNOME, Unity, MATE and Cinnamon. From the owner's own user units, a review also read
    `keyring-recovery.service`, wanted by `graphical-session.target`; its script was not read.
  - **Where other apps' secrets would go: closed by the owner (#447), above.** With only `agents` exposed,
    the `default` alias is the agents collection. The gate's probe saw `secret-tool store` exit 0 with no dialog and save the
    item into agents.kdbx, where any lookup reads it. So after the switch any desktop app that stores a
    secret through Secret Service (a browser, NetworkManager) writes it into the synced vault agents read,
    and personal secrets are no longer out of their reach by construction. No remedy was observed, which is
    why the provider is never switched.
  - **Two items that match.** A lookup returns the first in KeePassXC's tree order: a group's own entries,
    in their place in the group, before its subgroups'. Creation time does not decide it. That order is
    stable across calls and restarts, but it changes when the owner moves or reorders an entry.
  - **Read by `Path`.** Steward reads an entry there by KeePassXC's `Path` attribute. KeePassXC writes
    `Path` from the exposed group down, `/` for that group itself, so the entry `agents/app/api` is
    `secret-tool lookup Path /app/api`. The allowlist checks the vault path, before that mapping. `Path`
    answers with one entry at most, the first with that path, even to `secret-tool search --all`. So of two
    entries with the same title in one group, which KeePassXC allows, `Path` reaches only the first, and no
    check over Secret Service can see the second. The owner keeps the agent vault free of such pairs, as of
    names that hold a `/`; steward does not check it.
  - **One item each.** A switch would have checked first that each attribute set a script looks up, and
    each vault path steward reads, matches exactly one item. The check calls `SearchItems` over D-Bus
    itself, as the spike did with `gdbus call`: that returns object paths only, so it reads no secret.
    Never `secret-tool search`, which prints each item's secret (`secret = …`).
  - **Which fields may hold a secret.** KeePassXC publishes Title, UserName, URL, Notes and every
    unprotected custom field as item attributes, which any `secret-tool search` prints and any lookup can
    match on. A protected custom field is not published. So a secret lives in the password field or a
    protected custom field, and `secret set --field` writes only those: the password, and the TOTP secret,
    which KeePassXC keeps in the protected attribute `otp` (#532). It also writes one field that holds no
    secret, the URL, which the MCP catalog reads (#661). Both backends read the same vault:
    `keepassxc` reads whatever field `[:field]` names (`keepassxc-cli show -a <field>`) but a TOTP secret,
    and `secret-service` reads the password alone, all that `secret-tool lookup` prints, and refuses another
    field by name.
  - **KeePassXC's settings.** `ConfirmAccessItem`, on by default, must be off: with it on, every lookup waits
    for KeePassXC's access dialog. The spike's lookups were still waiting when killed at its 20 s and 90 s
    bounds; whether the wait ever ends was not observed.
  - **Locked or missing.** The owner's desktop session unlocks it, never a prompt of steward's. A lookup on a
    locked vault returns nothing on stdout and fails with exit 1. With `UnlockBeforeSearch` (on by default),
    it first blocks while KeePassXC shows its unlock dialog on the desktop, and fails when libsecret's
    25-second D-Bus timeout ends the call. With it off, it fails at once, exactly as for a missing entry.
    `UnlockBeforeSearch` was never decided: on, a lane's lookup raises the dialog on the owner's
    desktop at a moment the lane picks; off, the failed lookup cannot tell locked from missing, so the
    refusal cannot say "locked". A database that names no exposed group, such as the personal vault, gives
    no collection, and a lookup then does not fail but blocks: with only such a database open, the spike's
    three lookups and one search were killed at its 20 s bound. KeePassXC with no database open was not
    probed. Each lookup is bounded at 60 seconds, as the agent's `keepassxc-cli` calls are (#410): one still
    unanswered then is ended with its whole process group, and `secret run` refuses, naming `secret-tool` and
    the entry and saying that it may be locked or waiting on a prompt; nothing the lookup printed reaches any
    output, the log or an event.
- **Headless fallback: `keepassxc-cli`, read only by the agent that `steward secret unlock` starts (#373).**
  - **No steward process a lane starts ever asks for the vault's password.** A lane chooses that process's
    PATH, so which `python3` runs `bin/steward` (`#!/usr/bin/env python3`), and its `LD_PRELOAD`: a prompt
    there could be the lane's own fake, and the password it captures opens the
    whole agent vault, outside `agent_prefix` too. An agent the OS keyring starts (below) reads the
    password without asking, as a lane could read that entry itself (§2 Known limits).
  - **The owner types the vault's password only into a `steward secret unlock` they started in their own
    terminal**, from the root, outside any agent (their own Orca terminal will do, #536, though not to show
    a new password, above). `unlock` refuses
    before any prompt when agent markers are set (`CLAUDECODE`, `CODEX_THREAD_ID`, `CODEX_SESSION_ID`), when
    stdin is not a terminal, when it leads its own session (as `ssh -t host steward secret unlock` runs it,
    whose session ends with it and would end the agent at once; run it from a shell instead), when
    `secrets.backend` is not `keepassxc`, when no `keepassxc-cli` is found where the caller has no say, and
    when another holds the vault's lock. The first two refusals, which `create`, `remember` and `show` share,
    lead with the fix (open a terminal outside any agent, `cd` to the root, run the same command), say why in
    one clause, then name the command as typed and only the first marker, never all of them (#534). That lock
    is an exclusive `flock` on `<root>/local/secret/agent.lock`, taken as every lock of steward's is
    (`locks.locked`), so a link or any other file planted at its name refuses. `unlock` takes it before its
    prompt and the agent holds it for its life: so one agent per root, and a second `unlock`,
    while one prompts or an agent runs, refuses without a prompt. It then opens the directory it runs in and
    enters `local/secret/`, each refusing as its step of the tables below. Its last refusals are its own, as
    those above, outside the tables, which cover the way to an agent and not its making. One is anything but
    a socket at `agent.sock`, found by `lstat` alone, never a bind, so a `lock` during the prompt still finds
    no socket or a killed agent's. It refuses as at every name steward makes (`safefiles.planted`, a link by
    its target) and removes nothing there; a killed agent's socket alone, steward's own, it removes after
    the prompt. The other is the vault, opened as any file a hand may have made
    (`safefiles.regular`: never blocking, a regular file alone), by its cause, which `keepassxc-cli` would
    show
    only after the prompt, whatever the password, as an exit 1 like a wrong password's: absent, unopenable or
    no regular file, or one whose first 8 bytes are not KDBX's signature (`03 d9 a2 9a
    67 fb 4b b5`, the same in every KDBX file, so public), as an empty file, another file or a KeePass 1
    database is (`refused: the vault at <path> is not a KeePass database`), steward reading those bytes and
    never more of the vault.
    So every check that needs no password and reads nothing secret comes before the prompt (#423). A vault
    damaged past its signature (a header cut short, a version `keepassxc-cli` does not read, a cipher it does
    not know: `Unsupported cipher`), and one whose key file is not here or does not load, still refuse after
    it, whatever the password, as only opening the vault tells them. It asks once, without echo, checks the
    password with `keepassxc-cli ls`, binds and listens on the socket, and only then forks the agent and says
    `unlocked`. The agent holds the password in memory only, with what `unlock` read of `project.toml`:
    `agent_prefix`, the tool's path and the vault's. So a later edit of `project.toml` neither widens the
    prefix nor swaps the tool. Neither process dumps core. On Linux both are not dumpable (`PR_SET_DUMPABLE`
    0), so no other process of the owner's uid can ptrace them or read their `/proc/<pid>/mem` or `environ`.
  - **The agent is the broker.** It listens on `<root>/local/secret/agent.sock`, a unix socket created with
    mode 600 in a folder of mode 700. It answers only a peer whose uid the kernel gives as the owner's
    (`SO_PEERCRED` on Linux, `LOCAL_PEERCRED` on macOS); it drops any other. It serves one request at a time
    in a select loop, and each request must arrive whole within 2 seconds, or it is dropped. One request's
    failure (too long, malformed, nested past the recursion limit) drops or refuses that request alone.
    A caller waits 60 seconds for the answer from just before it sends its request, and sends that deadline
    (on the system's monotonic clock, which the agent shares) with it. The agent works to that deadline less
    5 seconds, and never later than 55 seconds after its accept, so a caller cannot lengthen it (#410); a
    request without a deadline has that bound alone. `lock` sends none: its request is exactly
    `{"lock": true}`, the one an agent unlocked before #410, still running after an update, ends on. A
    `keepassxc-cli` call still unanswered then is ended with its whole process group, none starts after it,
    and the caller gets the agent's refusal while it still waits, naming `keepassxc-cli` and the entry or
    group and saying that it may be locked or waiting on a prompt. A request queued behind others until
    then, so that each caller ahead of it had its own whole time, is refused at once in words that name
    `keepassxc-cli`, say it was busy with an earlier request and that it may be locked or waiting on a
    prompt: it gets no event and no read, and its caller, too, has that refusal while it waits. For each
    request it runs `keepassxc-cli` itself, at the path it holds, in its own environment (the owner's, at
    unlock), never the caller's. The password goes on the tool's **stdin**, never in argv:
    `keepassxc-cli show -q -s -a <field> <vault> <entry>`, with `-k <key file>` for an old vault. The agent
    checks `agent_prefix`
    itself. It writes each request's `secret.read` or `secret.list` event by name before the read, with the
    lane the caller names (§2's role rule, from the caller's environment and cwd, so no stronger than the
    caller), and only for a request it takes up before that deadline, under the log's lock, which no writer
    holds across a network call (§3, a lease push included), so the event waits on local writes alone
    and never on a push: an event names reads the agent
    attempted within its caller's deadline, not only those it delivered, and a read it names that the
    deadline cut off, during its call or before its start, was refused with the whole request. It returns
    the values of allowed entries alone, never the password; a `run --file` value in a file
    it makes in its folder, whose open descriptor it sends with the answer and then closes.
  - **Its protocol (#664).** An agent runs the code it was started with, whatever an update installs
    later. Every request but a lock carries steward's request protocol, a number raised with every change to
    what a request or an answer holds, and every answer states the agent's. A request in another protocol,
    as from a steward older than the agent, refuses before anything else; a kind of request the agent does
    not serve, or a part its kind does not hold, refuses naming them; a part it lacks refuses naming it; none
    refuses in a bare KeyError's words. A caller whose request an agent of an older protocol refused (one
    from before #664 states none, and refuses an unknown request with a bare KeyError, as `'value'` for #661's
    `set --field url`) never shows that refusal. Ending the old agent and starting the next are one step,
    which only a caller that can do both takes: where the start's pre-flight passes (below: every step of a
    start from the OS keyring that can refuse before the next agent's own process, the keyring's look,
    `keepassxc-cli`, the folder and the open of the vault's lock for writing among them, never waiting on the
    flock the old agent holds), it ends the old one as `lock` does, starts one from the keyring and asks
    again; else the old agent runs on, serving every other caller, and the caller is refused: in one line
    naming `steward secret lock` without the keyring, else by the pre-flight's cause, as the open's under a
    Codex lane's Landlock, which governs no chmod, the folder's on a read-only mount, or
    `secrets.keepassxc_cli` where it names no executable since the old agent's unlock. After the lock only
    the next agent's own process remains: the password's read and its check by `keepassxc-cli ls`, which no
    process but that one may hold the password for, and the bind of its socket. The bind is the one step a
    pre-flight could try and does not: only a sandbox that lets a caller write files there but not make a
    socket refuses it alone, which Codex's does not, as its Landlock grants a writable folder all its rights
    together; a probe socket would be a second name in the folder, left behind by a kill between its bind and
    its unlink. A request such an agent answered, which it understood, stands.
    `steward watch tool`, while it runs this host's code, looks at the agent at each tick with a version
    request, which reads nothing, logs nothing and leaves the idle hour as it was: an agent whose code (its
    modules' and launcher's mtimes, `renewal._code`, as it loaded them) is not this host's now, as after an
    install, it ends and starts anew on this code by that same step; one only the owner's unlock starts
    again runs on, and doctor's `secret.agent` line warns of it, naming `steward secret lock`, as it warns
    when it cannot ask the agent.
  - **It ends** on `steward secret lock`, after an hour without an answered request, and when the session it
    was unlocked in ends. It watches that session's leader, the terminal's shell, so closing the terminal or
    logging out ends it. It checks both at least every 2 seconds while it waits, a connection open too, and
    again before it reads for a request, before each `keepassxc-cli` call for it, and before it answers: after
    the session's end, or the hour, no further call starts and no request is answered. A call already running
    is not cut short: it ends by its request's bound, so the agent may outlive the session or the hour by
    that one call. Only an answered request renews the hour; a connection that sends nothing, or a request a
    byte at a time, does not. The hour counts suspended time: `CLOCK_BOOTTIME` on Linux, the wall clock on
    macOS. Every end, a SIGINT, SIGTERM or SIGHUP's too, goes through one exit, which removes the socket the
    agent bound (never one put in its place, by its device and inode) and ends the process that holds the
    password. `lock` asks the agent to end, then waits for the vault's lock to be free, and refuses if it is
    not: it succeeds only once no agent holds the lock. On Linux an exiting agent frees its memory before it
    releases that lock, so a successful `lock` means the agent's own copy of the password is gone, though the
    process may still be exiting. Any other process that was handed the password, whether a `keepassxc-cli`
    call or an `unlock` process, keeps its copy until it ends, under the same-uid limit below. A killed agent
    leaves its socket behind, which then refuses every connection: the vault is locked then too, and the next
    `unlock` removes it under the lock.
  - `secret run` and `secret list` on `keepassxc` ask the agent and nothing else. With no agent they start
    one from the OS keyring where it holds the vault's password (below); otherwise they refuse, before any
    event and any prompt, in words that open ``refused: the vault is locked``, then the keyring's cause, the
    terminal's unlock and, where the keyring has one, its remedy. The second table's `LOCKED` lines are the
    agent's absence, which only then starts that step.
  - Every command that asks the agent (`run`, `get` and `show` on `keepassxc`, `list`, and `set` before it
    reads its value) looks for its socket in `local/secret/` and never prepares that folder; `lock` asks it
    too, before it prepares the folder, and `unlock` prepares it before any connect. **Every refusal on the
    way states only a cause and a fix that what the code checked shows** (#417). It opens with its step's
    words (the first table); then come the cause and fix of the first line of the second that holds for its
    step, its errno and the line's check, an `st_uid`, a link or a probe of the lock, then the system's
    words behind their marker where the line says so. An errno the code does not tell apart gets the step
    and the system's words, with no guessed cause or fix. Each fix is safe in every state that reaches it.
    A refusal imports no module and opens no file to word itself: all it needs is loaded with
    `secretsocket`, which every way to the agent imports, before the first step, so one at the open-file
    limit still names its own step
    (`test_at_the_open_file_limit_each_step_to_the_agent_and_back_refuses_as_its_own`). Both tables are
    `secretsocket.STEPS` and `secretsocket.CAUSES`, which every refusal on the way reads
    (`secretsocket.refusal`): `test_design_s_tables_of_the_way_to_the_agent_are_the_ones_the_code_reads` fails
    on a cell of the first three columns that differs, and
    `test_each_step_to_the_agent_refuses_by_only_the_cause_its_check_shows` has a case per line, named here
    after the step.

    | Step | Its words | What it does |
    | --- | --- | --- |
    | socket | ``refused: steward cannot make a socket to reach the agent`` | `socket(AF_UNIX)`, each try of a connect |
    | prepare | ``refused: steward cannot make <folder> a folder of mode 700`` | `mkdir -p`, `chmod 700`: `unlock`, `lock` after its ask, an owner-side `--file` run, the agent for a `--file` |
    | cwd | ``refused: steward cannot open the directory it runs in, to come back to it from the agent's folder`` | `open(".")`, to come back to it |
    | chdir | ``refused: steward cannot reach <folder>, the agent's folder`` | into the folder, as a socket's path holds about 100 bytes |
    | connect | ``refused: steward cannot connect to <socket>, the agent's socket`` | to the socket, by its name in the folder |
    | come back | ``refused: steward cannot come back from the agent's folder to the directory it runs in`` | `fchdir` to the opened working directory |
    | send | ``refused: steward cannot send its request to the agent`` | the request, then its end |
    | receive | ``refused: steward cannot receive the agent's answer`` | the answer, until the agent ends it |

    | Steps | Checked | Cause and fix | Why they hold | Case |
    | --- | --- | --- | --- | --- |
    | prepare; chdir | `readlink` finds a link there, which the step would read through | ``: it is a link, so steward does not use it: remove the link, not what it names, and steward makes the store, file or lock anew; steward never follows a link, so data the owner moved elsewhere on purpose must be moved back into place by hand`` | Steward never uses a link there: its lock's walk (`safefiles.beneath`) refuses one too. `readlink` follows no link, so no bits or owner of what a link leads to decide the line, on every Python: 3.11's `Path.is_dir` raises `EACCES` for a link into a folder it cannot search, where 3.14's gives `False`. Where the link leads follows behind its marker. | prepare: a link; prepare: a link, as Python 3.11 reads it; chdir: a link |
    | prepare | `EROFS` | ``: its file system is read-only here, as a Codex lane's sandbox makes it; run this where it can be written, as at the owner's own terminal`` | The errno is the cause. Running elsewhere changes nothing here. | prepare: read-only |
    | prepare; chdir | `EEXIST` or `ENOTDIR` | ``: it, or a folder above it, is not a directory; move that away, and steward makes the folder anew`` | `mkdir` and `chdir` give them only for a file on the path, as a link at the folder refuses before and one at `local/` is the owner's. Moving that away loses no folder of steward's. | prepare: a file in its place, a file above it (`unlock`); chdir: a file in its place |
    | prepare | `EACCES` or `EPERM`, and `lstat` shows a directory whose `st_uid` is not steward's | ``: another user owns it; give it back to yours (`chown`), or remove it, and steward makes it anew`` | Only its owner may `chmod` it, and its bits are its owner's. `lstat`, so never for a link, which `chown` would follow. | prepare: another user's |
    | chdir | `EACCES`, and `lstat` shows a directory whose `st_uid` is not steward's | ``: another user owns it; give it back to yours (`chown`), or remove it, and steward makes it anew`` | As for preparing. A chdir's `EPERM` is a rule's, as the next line says, whoever owns the folder. | chdir: another user's |
    | chdir; connect | `EPERM` | ``: the system does not permit it (EPERM), which no permission bit or flag gives here, as a sandbox such as a Codex lane's refuses it; run this outside one, as at the owner's own terminal``, then the system's words | Neither gives `EPERM` for a bit or a flag: Linux checks the immutable flag only for a write, XNU's `uchg` guards changes, and a bit gives `EACCES`. Only a rule of the system's own does. | chdir: EPERM; connect: EPERM |
    | prepare | `EPERM` | ``: the system does not permit it (EPERM)``, then the system's words | Its cause on one's own folder (a flag, a sandbox's rule, a file system without modes) is not checked: no cause, no fix. | prepare: EPERM on the owner's own |
    | prepare; chdir | `EACCES` | `locks.refused`'s form: the owner's bits back on `local/`, or the nearest directory of theirs above it, or, where another user owns that one, the permissions on the path to check, then the system's words | No link is there and the folder is no other user's, both checked above. Restoring one's own bits harms nothing. | prepare: a parent without the owner's bits; chdir: the folder without the owner's bits |
    | cwd; come back | `EACCES` | ``; run this from a directory it can read and search``, then the system's words | The open needs read and search permission on it, the `fchdir` search. | cwd: unreadable; come back: unsearchable |
    | chdir; connect | `ENOENT` | ``refused: the vault is locked; the owner unlocks it with `steward secret unlock` at their own terminal`` | An absent folder or socket holds no agent: `lock` succeeds. | chdir: absent; connect: absent |
    | connect | `ECONNREFUSED` or `EAGAIN` or `ENOTSOCK`, and the vault's lock is free | ``refused: the vault is locked; the owner unlocks it with `steward secret unlock` at their own terminal`` | A killed agent's socket: the agent holds the lock for its life. | `test_a_lock_a_logout_an_idle_agent_and_a_kill_each_clear_the_vault[killed]` |
    | connect | `ECONNREFUSED` or `EAGAIN`, and the vault's lock is held once 60 seconds of tries have passed | ``refused: the agent took no connection in 60 seconds, as other callers' requests fill its queue or an unlock is still at its prompt; try again once those are done, with fewer callers at once`` | A live agent, or an unlock at its prompt, holds the lock: until then the connect is tried again every 50 ms (below). | `test_a_caller_the_agent_s_full_queue_…`, `test_a_caller_refused_while_the_vault_s_lock_is_held_…` |
    | send; receive | `ECONNRESET` or `EPIPE` | ``refused: the agent gave no answer`` | The peer closed without reading, as for another uid. | `test_the_caller_refuses_by_its_cause_an_answer_…[closed unread]` |
    | every step | any other errno | the system's words | Not checked. | prepare: another errno; chdir: another errno; connect: another errno; come back: another errno; send: another errno; receive: another errno; `test_at_the_open_file_limit_each_step_…` (socket, cwd) |

    Three refusals on the way are not an errno's, and the table leaves them out. A send or a receive
    past the caller's 60 seconds, as for a stopped agent, refuses as ``refused: the agent gave no whole
    answer in time`` (`[silent]`); an agent that ends its answer before it sent any, as ``refused: the agent
    gave no answer``. Descriptors cut short with `--file` (`MSG_CTRUNC` on Linux; on macOS `EMFILE`, as 27.2.1
    answers, or `EMSGSIZE`, which the receive with `--file` takes before the table) refuse as ``refused: not
    every --file's descriptor reached steward, as its open-file limit (`ulimit -n`) leaves no room for them; raise that
    limit or run with fewer descriptors open`` only when `os.dup` of as many descriptors as were asked then
    meets `EMFILE`, which raising the limit harms nothing to fix
    (`test_descriptors_cut_short_name_the_open_file_limit_only_when_it_is_met[Linux]`,
    `[macOS, faked: EMFILE]`, `[macOS, faked: EMSGSIZE]`);
    otherwise as ``refused: not every --file's descriptor reached steward with the agent's answer (<flag
    or errno>), though its open-file limit leaves room for them``, since another cause (a security module
    refusing descriptors) is not checked: no fix (`[room, faked]`). The look at the vault's lock that a
    refused connect takes refuses in `locks.held`'s form, as a watcher's does.
  - **A connection the system refuses** while the vault's lock is held finds an agent that is busy, or an
    unlock at its prompt over a killed agent's socket, never a locked vault (#419). A full listen queue of
    callers refuses a connect with `EAGAIN` on Linux and, on macOS (XNU's `unp_connect`), with
    `ECONNREFUSED`, as a socket nothing listens on does, so only the lock (a probe that only reads) tells
    them apart, on both systems. The caller tries again every 50 ms until 60 seconds have passed, before
    its own 60 for the answer, then refuses as ``refused: the agent took no connection in 60 seconds, as
    other callers' requests fill its queue or an unlock is still at its prompt; try again once those are
    done, with fewer callers at once``, never with the system's error. A refused connection while the lock
    is free is a killed agent's socket: the vault is locked. The probe holds the lock for an instant, so
    `unlock` retries the lock for a second (`watch.PROBED`), as a starting watcher does, before it refuses.
    The macOS case is read in XNU's source; the suite runs the Linux queue and a refused socket while the
    lock is held, which is the path macOS takes.
  - **What a same-uid lane can still do.** A lane runs as the owner (§2 Known limits):
    - It can ask the agent for any entry under the prefix the agent was unlocked with, which is the intended
      use, and it can lock the agent.
    - It can start `unlock` itself, with the markers cleared and a terminal of its own, and show that prompt.
      This is why the owner types the password only into an `unlock` they started.
    - No request returns the password. But a process of the owner's uid **can obtain the vault's password
      while the
      agent reads**, or `unlock` checks it with `ls`. The password goes to each
      `keepassxc-cli` call on a pipe, and the call's values come back on one. `keepassxc-cli` is an ordinary,
      dumpable process of the owner's uid, so another such process can reopen those pipes through
      `/proc/<pid>/fd` (Yama restricts ptrace attach alone, not that), and at `ptrace_scope` 0 attach to it or
      read its memory. Same-uid
      lanes are steward's known limit (§2 Known limits), and no stdlib design closes this. The design contains
      it instead: the agent vault is per project, holds only entries agents may use, and has a password of its
      own, never reused for the personal vault, which steward never opens. So `agent_prefix` narrows what the
      agent hands out, but it is not a boundary against a same-uid process: one that takes the password
      reads the whole agent vault, outside the prefix too. A password taken so outlives `lock` and
      the session's end: the owner's remedy is a new password.
    - A lane can put a socket of its own in the agent's place. That socket can withhold or forge values, but
      it never learns the password. With a lock file of its own in place of `agent.lock` as well, it can also
      make the owner's `lock` report success while the real agent lives on, reachable through the name the
      lane moved its socket to. Steward's clients do not verify the agent: every check a client could make
      (the folder's mode, the socket's owner or inode) a lane of the same uid can satisfy with a folder and
      socket of its own, and a forged value gives that lane nothing it lacks. Ending the session the agent was
      unlocked in, or killing the agent, is the owner's sure stop.
    - A lane can send the agent a `write` itself, on `agent.sock`, past `secret set`'s WRITE access: the agent
      takes a request from any process of the owner's uid, so the lane overwrites any entry under the prefix,
      and the `secret.write` event names whatever lane the request gives, the root for none. No check outside
      the agent can be a boundary here, the lease's (B9) neither.
    - `show --reveal`'s marker and terminal checks are a guard like `unlock`'s, not a boundary: a lane that
      clears the markers (`env -i`) and opens a pseudo-terminal of its own passes them. That gains it nothing
      `get` and `run`, LANE commands, do not already give it.
  - **On macOS**, which CI does not run, the tests of `steward secret`, then all in `tests/test_secret.py`,
    passed on 27.2.1 with the fake `keepassxc-cli` (#614): `LOCAL_PEERCRED`, the session's leader read
    through `ps`, the wall-clock idle time and `flock` on the lock file. **Unverified there**: that a failing
    `ps` ends the agent, and the core limit.
    macOS has no `PR_SET_DUMPABLE`, so where the system lets a debugger of the
    owner's attach, another process of the owner's uid may read the agent's memory.
- **Unlock from the OS keyring (#447).** So that a coordinator runs autonomously, the owner may keep the
  vault's password in the OS keyring: Secret Service (gnome-keyring) on Linux, the login Keychain on macOS.
  There is no file and no plaintext fallback: a host with neither refuses, naming the terminal's unlock.
  - **Keep and forget.** `steward secret remember`, run once by the owner at their own terminal, refuses as
    `unlock` does under agent markers or without a terminal on stdin; then, before its prompt, the backend,
    `keepassxc-cli`, the keyring's tools and a look into the keyring (one that does not answer refuses), and
    the vault. It asks once without echo, checks the password with `keepassxc-cli ls`, so a wrong
    one is kept nowhere, stores it and looks again. `steward secret forget` removes it, and succeeds with none
    there; a locked keyring that keeps it refuses. Both are WRITE commands, which no lane runs.
  - **The entry.** On Linux, an item with the attributes `service steward` and `vault <the vault's path>`:
    `secret-tool store` reads the password from its stdin, and `secret-tool lookup` prints it to its stdout as
    it is, with no line break (both probed on a scratch gnome-keyring on a private bus). On macOS, a generic
    password item of service `steward` and account the vault's path, whose data is the password's hex:
    `security -i` takes `add-generic-password -U -s steward -a "<path>" -w <hex>` on its stdin, so the password
    is never in argv, and `find-generic-password -w` prints the hex back, since `security` prints data it
    cannot print as hex itself. That line takes no path with a `"`, a `\` or a control character, which
    `remember` refuses. The suite fakes `security`. A probe of these calls on macOS 27.2.1, over SSH and on a
    throwaway keychain file named in each (#614), gave the answers steward expects: 44 for no item, the hex
    read back, a second store in place of the first. **Unverified on macOS**: the exits of a locked keychain
    (36, 51), read in Apple's documentation, and `remember` itself, on the login Keychain in the owner's own
    session.
  - **The look reads no secret.** Whether the entry is there and its keyring unlocked comes from a look that
    reads no password and shows no prompt: on Linux, `gdbus call` of Secret Service's `SearchItems`, which
    returns object paths alone, unlocked and locked apart (probed: `(@ao [], @ao [])` for none, the item's
    path in the second list once its collection is locked, and exit 1 with `ServiceUnknown` where nothing
    provides Secret Service); on macOS, `find-generic-password` without `-w`, which exits 44 for no item and 36
    or 51 for a locked keychain. Never `secret-tool search`, which prints secrets. Each tool is found on the
    system's default path alone (`confstr(_CS_PATH)`), never on PATH, and each call is bounded at 60 seconds,
    ended with its process group, as every tool call is.
  - **Starting the agent.** Every command that needs the vault (`run`, `get` and `show` on `keepassxc`,
    `list`, `set`, and `resume`'s check) and finds no agent starts one from the keyring, with no prompt, from a
    coordinator, a watcher or a fresh shell alike; agent markers do not refuse it, and `lock` never starts one.
    In this order, each refusing as ``refused: the vault is locked, and <cause>; the owner unlocks it with
    `steward secret unlock` at their own terminal``, then, where the keyring has one, `, or <remedy>`: the
    owner's login the agent will end with (`steward sees no login of the owner's here to end an agent with`);
    the keyring's tools (`this host has no OS keyring steward reads`); the look (`the OS keyring holds no
    password for it`, whose remedy is `steward secret remember`; `the OS keyring that holds its password is
    locked`, whose remedy is to unlock it, as logging in does; or `steward cannot look into the OS keyring`
    with the tool and its exit, never what it said); then `keepassxc-cli`, the folder, the open of the vault's
    lock for writing, a socket made but never bound, and `unlock`'s checks of the socket's name and the
    vault, each as for `unlock`. These are the start's pre-flight, one step that ending an agent of
    older code shares (#664, above), all before the vault's lock is held. A command whose sandbox may not
    write `local/secret/`, as a Codex lane's, so refuses there, before any read. The hold, a pipe and two
    forks follow, which the system refuses only at a limit it has met. Only then is the password read, and
    only by the agent's own process: a grandchild of the command, so no
    command steward execs has it as a child to reap. It hardens itself as `unlock` does, reads the password
    from the keyring tool's stdout, checks it with `ls`, binds and listens, and only then tells the command
    over a pipe that it listens, or its refusal, which the command gives as its own. A password `ls` refuses,
    as when the owner changed the vault's on another machine and the vault synced, refuses as `the password
    the OS keyring holds does not open it`, whose remedies are `steward secret remember` again or `steward
    secret forget`. Any other failure of the start refuses too, never a traceback, so `resume` warns: a file
    planted at the lock's or the socket's name with its own remedy, a pipe or a fork the system refuses with
    the terminal's unlock. While another holds the vault's lock, an agent starting or an unlock at its
    prompt, a command waits up to 60 seconds for an agent to listen.
  - **Its descriptors.** A command that starts an agent, from the keyring or by `unlock`, first puts
    `/dev/null` on each of fds 0-2 that is closed, so the vault's lock, the socket and the pipe land above 2,
    where the agent's own `/dev/null` on 0-2 never closes them. The agent then closes every descriptor above
    2 it inherited but its socket, the vault's lock and its pipe to the command, so no lock or pipe the
    command's caller holds, a `flock(1)` wrapper's or a watcher's, stays held for the agent's life.
  - **Its life.** An agent the keyring started is tied to no terminal: it outlives the command that started
    it and that command's session. It ends on `steward secret lock`, after the idle hour, or at the owner's
    logout, whichever comes first, each through the agent's one exit as above. Logout is, on Linux, the
    owner's runtime directory (`XDG_RUNTIME_DIR`, which logind makes at their first login and removes at
    their last logout) gone or replaced; on macOS, `/dev/console` no longer theirs, as macOS gives it to the
    user logged in at the screen. The agent looks at it as an unlocked one looks at its session's leader, at
    least every 2 seconds. With logind's lingering on, that directory stays, and the agent with it until the
    idle hour. A command that sees no login starts no agent. A `lock` ends the agent but keeps the entry, so
    the next command that needs the vault starts one again; `forget` stops that.
  - **Never exposed.** The password goes from `remember`'s prompt onto the keyring tool's stdin, and from that
    tool's stdout into the agent and onto `keepassxc-cli`'s stdin: never argv, the environment, a log, an
    event or a report. The command that starts the agent never holds it.
  - **Doctor's `secret.keyring` line** shows whether this works here, by the login and the look alone, as
    a command decides: `on` with a login, the entry there and its keyring unlocked; `off` and why (no login,
    no keyring, no entry, one that does not answer); WARN for an entry in a locked keyring, and, before any of
    these, for a project with no vault yet, naming `steward secret create` (#584), or a vault's path steward
    cannot look at, its folder a link to nothing included; unused unless the backend is `keepassxc` and
    `agent_prefix` is set.
- **One writer and merging.** Only the lease holder writes the vault. If Syncthing still produces
  a conflict copy of `agents.kdbx` (`syncrules.CONFLICT`), `handoff` and `resume` stop and name the copy.
  They never merge it themselves, since only the owner's own process holds the vault password (#373): the
  owner runs `keepassxc-cli merge <vault> <conflict copy>` at their terminal, then archives the copy. Where
  the vault still needs its key file they add `-k <key file>`, and where the copy does,
  `--key-file-from <key file>`.
- **Existing secret sources** are mapped by name in `project.toml`:
  - the e2e keyring items and the Resend admin key move into the agent vault;
  - BWS stays the runtime store for the migration and deploys, with its access token as a vault entry;
  - repo `.env` files are machine-local and regenerated from vault entries by `steward secret run`
    rather than stored;
  - `gh` auth stays per machine;
  - the ZITADEL PAT stays in its server volume.

  SECRETS.md's location table becomes `steward secret list`, which shows names and modified times
  only.

**Which backend.** `project.toml` names it, and steward never guesses it from the host: a session bus and
`secret-tool` on PATH do not mean that KeePassXC serves the vault there (gnome-keyring may own the bus name,
or nothing does). `[secrets] backend` is `keepassxc` (`keepassxc-cli`, the default, on every OS, macOS
included; read by the agent of `secret unlock`) or `secret-service`. Steward finds each tool where the caller
has no say: at the absolute path `[secrets] secret_tool` or `keepassxc_cli` gives (one starting `~/` is under
the home the system lists for the user steward runs as, never `$HOME`, which a lane sets, so one synced
`project.toml` names each machine's own tool, §6.1), else on the system's default path (`confstr(_CS_PATH)`,
`/usr/bin:/bin:/usr/sbin:/sbin` on macOS), and for `keepassxc-cli` then in
KeePassXC.app (`/Applications/KeePassXC.app/Contents/MacOS`); never on PATH. A lane sets steward's PATH, so a
tool found there could be its own. This keeps the choice of tool from the caller, not the tool's file
from a lane, which runs as the owner (§2 Known limits). The `secret` line of `doctor` names the backend and
where it finds its tool (`secret-tool`, or the `keepassxc-cli` that `unlock` hands the agent). It fails for a
missing one while `agent_prefix` lets an agent read anything, naming the key that takes its path, or the path
that key gives when it names no executable.

**The `secret` command group.** Every command reads through the backend `secrets.backend` names. Values pass
only through pipes into steward's own process, for `keepassxc` the agent's and on over its socket.
`run --env` (#372), `list`, `unlock` and `lock` (#373), `set`, `get` and `show` (#374), `run --file` (#377),
`remember` and `forget` (#447), `create` (#466), `totp` with `set --field totp` (#532), and `set --field url`
(#661) are built. An agent unlocked before #374 still runs its old code: it refuses a `set` (`'reads'`), and logs a
`get` without its path and a `show` as a plain read, so the owner locks and unlocks again after the update. One
unlocked before #377 sends no file for a `run --file`, which the caller refuses, naming that remedy. One
unlocked before #532 refuses a `set --field totp` (`'value'`), never writing the secret as the password, reads
`totp` as an attribute of that name, which refuses, marks no entry in `list`, and still hands out the `otp`
attribute to a read that names it. One unlocked before #661 refuses a `set --field url` (`'value'`), never
writing the URL as the password.

| Command | Behaviour |
| --- | --- |
| `steward secret run [--env NAME=<entry>[:field]] … [--file NAME=<entry>[:field]] … -- <cmd>` | **The default way agents use secrets.** `<cmd>` follows the `--` that ends steward's options; a usage error requires that `--`, a non-empty command name and at least one `--env` or `--file`. `<cmd>` reaches the command unchanged, its own `--` included. Nothing is read until every refusal that needs no read and no exec has passed (its usage, the prefix, the field, the backend, the tool and the log's own checks; for `keepassxc`, an agent that answers and the agent's own prefix check): its one `secret.read` event, naming every entry, is written before the first read, by the agent for `keepassxc`. A failure of a read itself, or of the exec itself, can still refuse after a read, whatever its cause: a missing entry, PATH, the file, a NUL byte in a value or E2BIG, for example. Resolves the entries and execs `<cmd>` with them added to **its environment only**, or for `--file` to a file only it holds. `<cmd>` then runs as it would on its own: the same PID, terminal and process group, so ssh and sudo prompts work and every signal reaches it once; SIGPIPE and SIGXFSZ at their defaults, which CPython ignores; its exit status is steward's. Its environment is steward's as given plus the entries, with one difference: whenever `LC_ALL` is unset or empty and the C locale is in effect for `LC_CTYPE` at startup (as with no locale variable, `LANG=C`, `LC_CTYPE=C`, `LC_ALL=`, a locale the host does not have, or `LC_CTYPE=UTF-8` on Linux), CPython's PEP 538 coercion sets `LC_CTYPE` to its coercion target (`C.UTF-8` on Linux) before steward's first line runs, replacing any the caller gave, and the command gets that too. Steward cannot undo it: only the kernel's copy of the original environment still holds the caller's value. Steward execs it with Python's `os.execvpe`, which, unlike glibc's `execvp` and `execvpe`, never hands a file to `/bin/sh`: a script without a `#!` line, which a shell or `env` runs with `sh`, refuses with `(ENOEXEC)`; give it one, or run `sh <script>`. An exec that fails refuses in steward's words, naming the command and never the path it tried, which a binding of `PATH` would hold. `--file` (#377) puts the value instead in a file of mode 600 that no name on disk reaches, and `NAME` holds the path `<cmd>` reads it at, `/dev/fd/<n>`. Before any read, the process that reads the value makes the file. For `keepassxc` that is the agent, in `<root>/local/secret/` (mode 700, outside every root a lane may write, a Codex lane's included): it writes the value into it and sends its open descriptor with its answer over the socket (`SCM_RIGHTS`, on Linux and macOS), so a caller in a lane's sandbox never writes that folder. For `secret-service`, which has no agent, it is steward itself: in `<root>/local/secret/` for an owner-side run, so no lane can touch that run's file, and for a run a lane starts in the lane's own temp dir (`$TMPDIR` when it is set and not empty, else `/tmp`, and never another: steward writes no test file to pick one, as Python's `tempfile.gettempdir` does), which its sandbox lets it write, as a Codex lane's may not write `local/secret/`. Only a read that files a value prepares its folder: one without a `--file`, `run --env`, `get --to-file` or `show`, never makes or changes `local/secret/`, which `unlock` and `lock` alone prepare otherwise, for the agent's lock and socket. A run takes 64 `--file`s at most: one answer carries all their descriptors, and 64 is well below any system's limit for one message (Linux's `SCM_MAX_FD` is 253; macOS's is unverified). One more refuses by name before any event and any read. Every way the hand-off can fail refuses by its cause, on Linux and macOS alike. An answer the agent cannot send refuses with the system's reason (`refused: the agent could not send the files (<errno>)`), never as no answer: Linux's `EINVAL` past `SCM_MAX_FD`, for example, or macOS's `EMSGSIZE` where the message exceeds the socket's buffer. A peer that leaves: a caller gone before the send has no one to tell, though a lock it sent still ends the agent; an agent that closes without an answer, or with the request unread as for another uid, refuses as `the agent gave no answer`; one that ends, or whose send times out, between the answer's first bytes (which carry the descriptors) and the rest refuses as `the agent's answer ended before it was whole`; and one that gives no whole answer in the caller's 60 seconds, as one stopped, refuses as `the agent gave no whole answer in time`. Before the exec, the caller refuses a descriptor that is not a regular file no name on disk reaches, and an answer whose control message is missing or holds fewer descriptors than the run has `--file`s, as an agent unlocked before #377 gives, naming that remedy. Descriptors the system could not all hand it refuse, each one that came closed, naming its open-file limit (`ulimit -n`) only when steward then meets it, and otherwise the flag with no cause (§6.5's table): Linux hands over those that fit and sets `MSG_CTRUNC`; macOS (XNU's `unp_externalize`) closes them all and fails the receive with `EMSGSIZE`, never setting `MSG_CTRUNC`. The macOS cases are read in XNU's source and faked in the suite, not run on a macOS host. The folder, `local/secret/` or the temp dir, has its links resolved first (`realpath`), since `O_TMPFILE` refuses a link (CPython opens with `O_NOFOLLOW`). In the resolved folder the file is made with `O_TMPFILE` wherever the kernel and that folder's filesystem have it (Linux 3.11 and later, on tmpfs, ext4, xfs or btrfs, for example), so it never has a name; elsewhere, as on macOS or a filesystem without it, with `mkstemp`'s `O_EXCL` and random name, unlinked at once. So no leftover and no reused PID makes a run refuse or remove anything, and no lane can swap the file, since `<cmd>` holds it by descriptor, never by a name. The value is written, the file rewound, and `<cmd>` inherits it on a descriptor above 2, so a closed fd 0-2 stays closed. The file ends with the last process holding it, whatever ends that, a SIGKILL or a power loss included, so nothing is left to remove and `doctor` has nothing to flag. The one exception is where the resolved folder has no `O_TMPFILE`: any end of the process making the file, steward or the agent, between `mkstemp` and its unlink leaves an empty file under `mkstemp`'s random name, never a value. That is a SIGKILL or a power loss, a SIGINT, SIGTERM or SIGHUP (each ends the process there through its handler, Python's `KeyboardInterrupt` or steward's exit, before the unlink), and any other signal that ends a process. On Linux each open of `/dev/fd/<n>` opens the file anew at its start. **On macOS an open of `/dev/fd/<n>` is a `dup` that shares the inherited descriptor's offset, so the value reads once per run: a second read, at the path or the descriptor, starts where the first stopped.** That is a stated limit, as `--help` says, and unverified on a macOS host (none, and no macOS CI). **A program that closes the descriptors it inherits before it reads, or hands the path to a process that does not inherit them, finds nothing there**, and steward cannot tell: OpenSSH's `ssh` closes every one above 2 at its start, so `ssh -i "$K"` reports the identity file not accessible. Give ssh its key through `ssh-agent`. The value never appears in argv, steward's stdout or the transcript. |
| `steward secret set <entry> [--field password\|totp\|url]` | The value comes **only from stdin**: a no-echo prompt on a TTY, or a pipe, whose one line break at the end is dropped. A value given as an argument is a usage error, which repeats no argument it did not take. The value must be one line of 1 to 65536 bytes, in UTF-8, without a NUL: `keepassxc-cli` reads it as one line, and takes an empty one as an empty password. `--field` names the password, with `totp` (#532) the TOTP secret, or with `url` (#661) the URL, never another field: on the desktop path every other field but a protected custom one is published as an item attribute (§6.5), and `keepassxc-cli` 2.8 writes no custom field, so any other refuses by name. The URL holds no secret, and is published so; it is the one such field the MCP catalog reads (§7), so `set` writes it, stored as KeePassXC keeps it, in the unprotected attribute `URL`, which it replaces, by the same import as a TOTP secret below, so no value reaches argv as `keepassxc-cli edit --url` would put it. A TOTP secret is an `otpauth://totp/` URI, stored as given, or a bare base32 seed (spaces and case as a site shows it), stored as one labelled with the entry's title and RFC 6238's defaults; the agent refuses one `secret totp` could not read, saying why, before its event. It stores it as KeePassXC's own setup does, so KeePassXC shows the entry's code: in the protected attribute `otp`, dropping every other attribute that holds a secret (the legacy `TOTP Seed` and `TOTP Settings`, which KeePassXC reads first, and KeePass 2.x's `TimeOtp-Secret-Base32`), so no old secret stays beside the new one. As `keepassxc-cli` writes no attribute, the agent exports the vault as XML into its own memory, sets them on the entry, the one `keepassxc-cli` itself finds at the path, with a modified time past every version of the entry, and imports that entry alone (#885), without its history and with its attachments' contents, through `/dev/fd/<n>` on a pipe a thread fills, which ends however the import does (read to the end, refused, killed at its deadline, or never started as the session ended), never a file, whose blocks would keep the whole vault in plain text after its unlink, into a vault of its own in `local/secret/`, which the vault's password alone opens, and merges it in with `keepassxc-cli merge`, which keeps the vault's kind, takes the newer entry whole and keeps the one it replaces in the entry's history. **Nothing but that field changes (#885).** A merge rebuilds the history of each entry it is given, keeping one version for each second and the given one where two differ, so it is given no other entry and no history: the vault keeps its own. The export of a KDBX 4 vault holds no attachment's content, so the agent reads each of the entry's with `attachment-export` into a pipe (`/dev/stdout`, as its `--stdout` garbles what is not text). The merge would take that copy over a newer one, so where the vault is no longer, byte for byte, the one that was exported, as after a sync or a save in the app, `set` refuses right before the merge and says to run it again. What `keepassxc-cli` would lose and the KeePassXC app keeps, `set` refuses before anything is written, saying why and naming the app as the step: an entry with two versions saved in one second, of which the merge drops one; a vault that keeps 1 history item an entry, or any number, with which it drops every earlier version (with 0 the app keeps none either, so `set` goes on); and a control character in a protected value of the entry, which the export drops: one `show` of those values tells. So that steward's own writes never make two versions of one second, the agent notes the time of the version it last wrote of each entry, and each write of that entry, a password's too, first waits until that second has passed: 2 seconds at most, and not at all for a time further ahead, which another machine's clock set. The imported vault is removed after, and only an end the agent does not catch leaves it there, encrypted. An entry the export lacks refuses: `set` without `--field` makes it, with its password. `keepassxc` only, through the agent: it checks its prefix and a TOTP secret's form, writes the `secret.write` event (data the entry and the field) and then gives the value to `keepassxc-cli edit -p` on stdin, after the vault's password (a TOTP secret and a URL go as above). `edit` keeps the previous value in the entry's history; an entry it cannot edit, as there is none, `add -p` makes in its path's group, which must exist. On `secret-service` it refuses by name: B6 checked lookups, and its gate saw `secret-tool store` save a new item, but how KeePassXC's Secret Service store treats an existing entry's title, group and history was not observed, so writes through it are unverified. Every refusal that needs no value comes before stdin is read: the backend, the entry's prefix, the field, the lease (§6.2: a host that does not hold it refuses with the LEASE line, as origin says now), and a locked vault, as `set` connects to the agent first. Only the agent's own checks, of the prefix it was unlocked with and of a TOTP secret's form, come after. |
| `steward secret get <entry> --to-file <path>` | Creates `<path>` with O_EXCL and mode 600 and writes the value alone, no line break added. O_EXCL refuses a file or a link already at the path, a dangling one too, before any event and any read. Its `secret.read` event names the entry and the absolute path (`file`). After that event and before the read, the file is recorded by its path, resolved, in `<root>/local/secret-files.json` (written whole by rename under its lock, where no Codex lane writes), so `doctor` can flag a file left behind on this host (#451). For `keepassxc` the agent writes the record, and only for the file whose descriptor, open for writing, the caller sends with its request (`SCM_RIGHTS`) at that absolute path: a lane may send the agent any request, and a lane's sandbox opens a file for writing only where the lane writes anyway, never the vault, `project.toml` or the agent's lock. A request without one refuses, as from a caller older than #451; an agent unlocked before #451 records nothing, so lock and unlock again. For `secret-service`, steward records the file itself, so a run in a Codex lane, which cannot write `local/`, refuses before the read, and the file is removed; such a lane uses `secret run --file`. A read that refuses removes the file it made. The calling command must remove it. Prefer `secret run --file`. |
| `steward secret list <group>` | Entry names and modified times, one line each, through `log.recordable`, with `totp` after the name of an entry that holds a TOTP secret (#532). Never values. The agent reads them from `keepassxc-cli export -f csv`, values too, into its own process alone, and hands back names, times and the mark. `keepassxc` only, since Secret Service has no search by group: on `secret-service` it refuses. |
| `steward secret totp <entry>` | **How a lane gets a TOTP code (#532).** Prints the entry's current code and nothing else, for a sign-in that asks for one after the password. It reads as `run` does, after one `secret.read` event naming the entry and the field `totp`; for `keepassxc` the agent reckons the code (RFC 6238: HOTP of the count of whole periods since the epoch) from the secret the vault's CSV export shows for the entry, which is KeePassXC's own reading of whichever form it keeps the secret in (KeePassXC 2.8's `Entry::updateTotp`: the `otp` attribute; the legacy `TOTP Settings`, holding an otpauth URI, KeeOTP's form or a period beside `TOTP Seed`; or KeePass 2.x's `TimeOtp-Secret-Base32`) as an `otpauth://totp/` URI. It honours the URI's `digits` (6 to 10, as KeePassXC's setup offers), `period` (whole seconds from 1) and `algorithm` (SHA1, SHA256 or SHA512), with RFC 6238's defaults of 6, 30 and SHA1. The secret never leaves the agent: no read of any command hands out an attribute that holds it (`otp`, `TOTP Seed`, `TOTP Settings` or `TimeOtp-Secret-Base32`, matched regardless of case as `keepassxc-cli` matches them), refusing by name before any event; only the owner sees it, in KeePassXC. An entry the export lacks, one without a secret and one whose secret is malformed (another scheme or type, such as HOTP, Steam's `encoder`, digits, period or algorithm outside those above, or a secret that is not base32) each refuse, naming the entry and why, never quoting the secret. `totp`, in any case, is a field `run` and `header` read too, as the current code. `keepassxc` only: on `secret-service`, which reads the password alone, it refuses. A code is good until its period ends: a sign-in that refuses it gets a fresh one from a second call. |
| `steward secret unlock` | Run by the owner at their own terminal, from the root: asks once for the vault's password and starts the agent that holds it (the headless fallback above). Every check that needs no password comes before the prompt, so the owner never types it for a refusal (#423), in this order: agent markers, a terminal on stdin, a session of its own, `project.toml`, the backend, the tool, the folder, the vault's lock, then the directory it runs in, which it opens to come back to, and the chdir into the folder, each as its step of §6.5's table, then anything but a socket at `agent.sock`, found by `lstat` (never a bind, so a `lock` during the prompt refuses as before) and refused as at every name steward makes (`safefiles.planted`), then the vault, absent (`refused: there is no vault at <path>; put the vault there, then unlock again`), unopenable or no regular file (`refused: steward cannot open the vault at <path>`, then the system's words, `not a regular file` for a directory or a FIFO), or without KDBX's signature in its first 8 bytes (`refused: the vault at <path> is not a KeePass database; put the vault there`). After the prompt come only the password's check (`keepassxc-cli ls`: a wrong password, an old vault without its key file, or a vault damaged past its signature), the socket's bind and listen, and the agent's fork; these refuse there only for what no look before can foresee, a name planted at `agent.sock` during the prompt or a system's limit met (no space, no process), with the system's words. It prepares `<root>/local/secret/`, mode 700, as `lock` does, before any socket and any prompt, and refuses by only the cause and fix its checks show, never with the system's error alone, on Linux and macOS alike (#417): each line of the table in §6.5 for preparing, a link in its place, a read-only file system, a file on the path, another user's folder by its `st_uid`, any other `EPERM` named with no cause, and a permission bit in the one form of a lock's refusal. |
| `steward secret lock` | Ends the agent. With none, it does nothing and succeeds. It asks the agent to end first, and only then prepares `local/secret/` to wait for the agent's lock, refusing by its cause as `unlock` does: a live agent ends even where that folder cannot be made mode 700. It never starts one; where the OS keyring keeps the vault's password, the next command that needs the vault does. |
| `steward secret create` | Run by the owner at their own terminal, once per project: asks twice for a new password, or makes a strong one on Enter alone, and makes the vault, which that password alone opens, with `keepassxc-cli db-create`, and a group for each level of `secrets.agent_prefix`; it refuses before its prompt where a vault is already there (#466, above). |
| `steward secret remember` | Run by the owner at their own terminal: asks once for the vault's password, checks it with `keepassxc-cli ls` and keeps it in the OS keyring, so a command that needs the vault starts the agent from it with no prompt (#447, above). |
| `steward secret forget` | Removes the vault's password from the OS keyring; an agent it started keeps it until it ends. |
| `steward secret drop-key-files` | Run by the owner at their own terminal, on each machine: takes the key file off every vault there that still needs one and whose project's lease that machine holds, by a checked copy, keeps the original in `local/keys/` and offers each vault a new, strong password; where that was done already, here or on another machine, it replaces the password this machine's OS keyring has with the one that opens the vault now, and where the keyring has none, an agent runs until that terminal closes (#883, above). |
| `steward secret show <entry> --reveal` | Prints the password only with the explicit flag, which it requires, **and** an interactive TTY on stdin and stdout. It also refuses when agent markers are present in the environment, those `unlock` refuses under (`CLAUDECODE`, `CODEX_THREAD_ID`, `CODEX_SESSION_ID`). Both refusals come before any event and any read. Its `secret.reveal` event names the entry and field as a read's does (`reads`). This exists for the owner at a terminal. |

**Guardrails:**
- **Values are never in argv.** No subcommand accepts a value argument, and `keepassxc-cli` gets its
  password on stdin, from the agent alone. No usage error repeats an argument a command did not take, as one
  may be a value, and every other one prints through `log.recordable`, which withholds a secret-shaped
  argument it quotes.
- **Agents see only the agent vault.** An allowlist of entry prefixes per project in `project.toml`
  (`[secrets] agent_prefix = "agents/freightclaims/"`, a group path under `agents/` ending in `/`, since
  under Secret Service an entry outside the exposed group would read another entry than the one it names) is
  checked on every call, before any read, and an entry outside it refuses; with none set, every entry
  refuses. Steward never opens
  the personal vault. That binds steward's commands, not a lane's shell: a lane runs as the owner (§2 Known
  limits), so its `Bash` can still call `secret-tool` itself, and only a personal vault that Secret Service
  does not expose on an agent machine keeps that out of reach.
- **Every access is logged by name only:** a `secret.read|write|list|reveal` event with host, actor, lane
  (the one §2's role rule names) and time, written before the read or the write, so none goes unlogged: for
  `read`, one per `run`, `header`, `get` or `totp`, data every entry and field it reads (`reads`), `totp` for a
  code, and for `get` the file's path (`file`); for `reveal`, one per `show`, data as a read's; for `write`,
  data the entry and the field, `password` or `totp`; for `list`, data the group. For `keepassxc` the agent writes them. A refusal
  names the entry and the tool's exit code, never what the tool said. The viewer has a Secrets-access page.
- `doctor` scans the logs and blobs for strings matching secret patterns and for leftover `--to-file` files,
  on its `secret.scan` line. It FAILs for each day file of the event log, any host's, each blob and each
  lane's `<lane>.log` (its agent's output, where a command that prints a value leaves it) that holds a
  secret-shaped string, naming the file and the pattern, never the string. A file holds one when any view of
  it shows one, each through the write path's `scrub.found`, so the scan and the scrub cannot drift: the text
  as stored, and in JSON text the text with each JSON escape read as the character it stands for, as its
  writer's scrub read its strings. That view also reads a line cut short and every value of a duplicate key,
  and walks no parse, so no depth stops doctor. JSON text is a day file's, every lane's log, as any agent
  may print JSON (#852), and a blob whose first byte past JSON whitespace is `[` or `{`, as a moved field's
  that is no text does, told without building a parse; every other blob is text, where a backslash is just a
  backslash. No byte tells a moved list's blob from a text blob that is itself such JSON or only starts like it
  (JSON lines, a TOML table's `[name]`), so a token-shaped word right after an escape in that text, or in a
  lane's log of plain text, FAILs, and in a blob stays a FAIL, as a blob is never removed: a FAIL asks the
  owner to look, the cheaper error than a token unseen. `scrub.found` reads a text in three views, and finds a
  token any of them shows: as it is; as a terminal shows it, a color (SGR), the erase to
  its right that grep prints after one and an OSC (a hyperlink's included) as nothing, so a color's final
  letter right before a token hides it from no left guard, and a color or a link inside a word still reads as
  that word, every other string (a DCS, an SOS, a PM or an APC) as its payload between line breaks, so the
  letter or `_` that ends its opener hides no token at the payload's start, and any other control sequence, a
  cursor move, a line erase or a reset, as a line break, so text a terminal shows apart reads apart; and with
  every control sequence removed, so a token that a reset (`tput sgr0`'s `ESC ( B ESC [ m`), a mode
  (`ESC [ ? 25 l`), a cursor move or a string splits reads whole, as every character of it is stored. Each
  sequence is read by ESC or by its C1 character. A string's payload runs past no ESC, no C1 character and no
  line break, but a DCS's, an SOS's, a PM's or an APC's reads on past a doubled ESC, the one a tmux
  passthrough (`DCS tmux;`) wraps, and the second view reads that payload again, so a color or a string tmux
  wraps reads as one, and a token after it reads apart; an OSC ends at a doubled ESC, as a terminal ends it.
  No string starts right after an ESC or inside a payload, so the scrub reads each payload at most twice.
  Every repeated group of the scrub is possessive or one character class, so the scrub stays linear in its
  input. Each pattern starts with its prefix, whose left guard comes after it, and the control sequences'
  with the byte each starts with, as the regex engine skips to those but tries a pattern that leads with a
  guard at every byte: a first scan reads some 27 MB a second, where it read 2.4 (#839). Each view is built in
  one buffer, never from a list of its pieces, and is no longer than the text, so
  the scrub holds at most two copies of it: its traced peak is 0.2 to 2.25 bytes for each byte read on every
  shape measured, where a piece for each match took 9 bytes on a colored `git log -p` and 45 on sequences back
  to back. Doctor's scan of a file holds at most one more copy beside its text, its decoded view, built the
  same way: it tells a blob's kind by its first byte, so it peaks at 2 to 3.1 bytes for each byte read on every
  shape measured, where a parse to tell a blob's kind took 17 to 25. A row holds each worst shape under 4.
  Two gaps stay: a token glued to a word character right before a color change is not matched, as it is not
  without the color; and a token-shaped part of a word that another sequence than a color or an OSC splits off
  (a character set's `ESC ( B`, say) reads as a word of its own in the second view, so its write is refused.
  It WARNs for each file a `secret get --to-file` of this host made while its path, recorded resolved, still
  resolves to itself, so no part of it is a link, and names a regular file. That path is read from the record
  in `local/secret-files.json` alone, checked for its shape. A file's device and inode would not do: a lane
  may remove its file and swap a directory on that path for a link to `vault/`, and on ext4 the vault's next
  save may take the freed inode. Never from the log, whose day files and blobs a Codex lane may write in
  steward's form, so no line there makes doctor tell the owner to remove the vault or `project.toml` (#451).
  And it WARNs for each file or directory it cannot read, by its path. What it found in each file it keeps in
  `local/secret-scan.json`, whose entries it reads as untrusted, dropping one without every key and reading its
  file again, and it reads a file again only once its size, mtime or inode changed, the scrub's patterns or
  view did, or whether it is read as JSON text did: a whole scan of some 2 GB takes over a minute, and doctor
  runs at every wake of the coordinator.
  It writes that file every 2 seconds of a scan (`KEEP_EVERY`) and at its end, so a scan that a signal or a
  time limit cuts off, `SIGKILL` included, loses at most the last 2 seconds and the file it was reading, and the
  next one goes on from there (#839). An entry is the result for one exact state of a file: its path, size, mtime
  and inode, the patterns, and whether it was read as JSON text. So a write adds the scan's own entries to those
  it finds stored, another scan's included, and never weighs two of one file against each other. It drops only
  entries the scan had started from, once it is past their file and the file no longer matches them or is gone,
  so the file holds one entry for each file, and a further one only where scans that ran at once saw it in
  different states, until the next scan.
  Every event and report write path scrubs secret-shaped strings and refuses when it finds one.
- **No remedy of a lane command, a watcher or `inbox` holds a name steward did not write**, in any case
  (§2), so withholding one never breaks a remedy, and no secret-shaped name reaches a remedy the scrub cannot
  withhold. `doctor`'s remedy for the root repository's remote is words only, never a command: git writes a
  config through a link, a `.git` file or a `commondir`, which a lane may have made, and a name with a
  control character prints no runnable command (#169). It names the remote as git said it, which the scrub
  withholds with the rest of what git said.
- **Every refusal and detail steward prints goes through the same rule** (`log.recordable`), in every
  command: what git, Orca, tmux, a lane's environment or `project.toml` said is withheld when it holds a
  secret-shaped string, and shown inert, and a byte that is not UTF-8 in what a command said is decoded with
  a replacement, so it never escapes a refusal (#169, #186).

### 6.6 `steward handoff` and `steward resume`

`steward handoff [--to <device>] [--park]` runs on the machine giving up the lease, and refuses with the
LEASE line on any other (§6.2), so nothing of it runs on a non-holder. Every run, a run again after any
refusal or failure too, runs every check first, in this order, each against the truth at that moment (origin, Orca and Syncthing, each asked then, never a view kept
from before), and refuses at the first that fails, naming what fails and the remedy, before it changes
anything. A check that cannot reach its truth refuses too, with a remedy:
1. **Lanes.** Every lane must be finished: worker_done processed and retired, in the log and on this host's
   launch records. A live, stopped or unretired lane refuses, named with its status; a parked one passes.
   Alternatively, with `--park`, step 1 parks each live lane of this host's, the one step that changes
   anything before handoff's own, safe to make again, and nothing of it, no tell, stop or park, runs until
   every check has passed, steps 1 to 6, over every lane but those it parks (each live lane of this host's,
   and each one an earlier run told to park): for each live lane, by its launch record and the log, the
   start its record holds the digest of is in the log here with a brief that can be read (§2), which an
   older steward's record holds none of, and, but for a gate, it can be told (its backend's `deliverable`:
   on plain, its supervisor answered and its agent, if exited, had a session; on Orca, it was dispatched);
   and every other lane passes steps 1 and 4 as without `--park`, so a settled lane not retired, of this
   host or another, refuses before any lane is told. After the park, every check runs again, over every
   lane, on what the park changed: the parked lanes' own states, and the done reports they sent. Each
   live lane but a gate is recorded on its launch record as parking, then told once (`steward lane send`,
   unless the log holds root's park message to it already) to push its WIP to
   its branch, if it has one, write its report and finish; handoff waits, at most 600 s, until each lane told has settled,
   then parks each as `lane retire` retires it: its agent stopped, its tree clean and pushed, and its HEAD
   held by origin's branch, read then by its exact ref, it is recorded `parked` (`lane.parked`), with that
   branch's tip and its report, for `steward lane redispatch` on the next machine, and its tree is removed.
   A gate has nothing to push: it is never told, but stopped and parked as it is, for a fresh gate at the
   head its brief names. A lane whose brief cannot be read, one that cannot be told, one that has not
   settled in time and one whose park keeps its tree (its HEAD not on its branch, or work a retire keeps)
   refuse, named, and no step after this one runs; a run again tells only the lanes not told yet and parks
   each settled one, one cut off after any write of its park too: after its record says retired, before
   its `lane.retired`, it is still one to park. The lanes' done reports are
   the inbox's then, which step 3 refuses until they are drained, before a run again parks anything.
2. **Code.** Every checkout listed in `project.toml` that is cloned here, plus the tool repo, is clean (no
   change git has not committed, untracked files too) and origin holds its HEAD, a branch's or a detached
   one: HEAD is in the history of a branch that `git ls-remote` reads on origin then, never of a
   remote-tracking ref, which a branch deleted or moved on origin since the last fetch leaves behind. A tip
   the checkout lacks is fetched first, with no ref written, so a checkout only behind origin passes. A dirty
   checkout, a head no branch on origin holds or an origin that cannot be asked refuses, named, and so does
   one git cannot see all of (`git status` only warns of a directory it cannot open; the warning refuses,
   with what git said) or whose HEAD names no commit git can read (git reads a branch it cannot open as one
   with no commit yet): its cause, that HEAD's ref cannot be read, which may be a mode or permission problem,
   with the remedy to make the ref readable, or, if the repository has no commit yet, to make one and push it,
   never to remove it, which would lose the commits an unreadable branch hides. Each, the
   tool repo too, is read through steward's own git directory for it and asked of GitHub at its slug, never
   by what its own config, which a lane may write, names: the tool repo at the slug of the project that
   lists it, at `<project>/src/<name>` as that project's `[[repos]]` entry `<name>`, or
   steward's own, where no project lists it and it is a clone of that one (#902). Any other tool checkout
   refuses, named, with that layout as the remedy. A
   checkout with no git repository (no `.git`, as an archive copy has), the tool's in or out of that layout
   or a `[[repos]]` one, refuses, named, with the remedy to replace it with a clone (`steward init`, which
   clones it, where nothing is there), so git never reads the repository of a directory above it; the ops
   or primary repo's checkout the lease check, which reads it first, refuses so. A `.git` steward cannot look up, as in a checkout it cannot search, may be there, so
   it refuses with that cause instead, as every read of a checkout's git directory does.
3. **Inbox.** Every entry is in a delivery and every delivery is acknowledged, and no Orca Run is kept
   (`inbox.kept`), so none may hold a message no pull logged; else `steward inbox drain` and `--ack`.
4. **Local resources.** Nothing steward records of a lane on this host still runs: a plain lane's
   supervisor (`plainspawn.running`), an Orca lane's terminal, which one `terminal list` call shows, however many
   lanes are on record; an Orca that does not answer refuses. `lane retire` stops both, so this check finds
   what a retire with `--agent-stopped` left. A parked lane's supervisor or terminal is checked as every
   lane's, and its worktree, which its park removed once it was clean and pushed, refuses, named, while it
   is there again. Dev stacks, containers and browser pages, once steward starts them (the cleanup rules), are
   each then stopped or refused here the same way.
5. **Vault.** No Syncthing conflict copy of the agent vault `agents.kdbx` (`syncrules.CONFLICT`) exists
   (§6.5, one writer); the owner merges one at their own terminal.
6. **Syncthing.** First, the project's `src`, `local` and each listed `src/<repo>` is no link, by lstat, as
   §6.3's block excludes each by its path alone (`syncplan.unlinked`, resume's step 4 too); then Syncthing's
   REST API answers (`syncthing.rest`) and can carry the state: a folder holds the project, matched by
   identity (a case-insensitive filesystem or a bind mount names it otherwise), and the project's path in it
   is found here, before any change; the folder sends this host's changes (it is no receive-only or
   receive-encrypted one) and is not paused; the device `--to` names (by its name or ID), or with no `--to` at
   least one device that shares the folder, is connected, and each device the sync waits for shares the folder
   back (`/rest/db/completion`'s `remoteState` is `valid`); then, for a root under `~/Projects`, the block has
   every line of the project's, added as `lane start` adds them, and the whole `.stignore` provably ignores
   what they exclude, decided before the write, so a refusal leaves the file as it was (`syncplan.keep_out`, §6.3,
   #690); last, against the block as written, Syncthing itself says it syncs each file the next machine needs.
   That is each regular file of the root that steward's own sync rules leave to Syncthing, by the one
   definition §6.3's `.stignore` is generated from (`syncrules.excluded`), so a file steward starts to sync is
   checked with no change here: `project.toml`, `rules/`, the log, the blobs, the vault, memory, the reference
   code, `archive/` and `drop/` alike. Only what steward never reads is left out: a name that starts with a
   dot (a `.DS_Store`, steward's staging files, Syncthing's own; `init` writes the root's `.gitignore` anew)
   and a Syncthing conflict copy, which resume's step 2 refuses (this step 5 refuses the vault's). Once
   Syncthing has scanned the project (`/rest/db/scan`), one listing of each top-level area's index
   (`/rest/db/browse`, the root's own entries alone at `levels=0`), however many files it holds, holds each at
   its size and modification time here, else Syncthing ignores it or holds only another device's copy, as only
   its own matcher knows what its patterns, their order, `#include` and the filesystem's case ignore. A lane
   `--park` has yet to park may log between the listing and the look at the file, so this host's own day
   files, which no other host writes, are looked at before the scan too, and of one that grew from the one
   look to the other the index may hold any size between, whatever its time, as a clock may be set back
   (#618); every other file, a day file that did not grow too, it holds exactly as it is after the listing, as
   an ignored one saved meanwhile, or edited by hand at its length, would else pass on another device's copy.

**What steward cannot look at is never absent.** Every probe of the filesystem handoff makes decides from a
definite answer: nothing there is absent, and any other error refuses, naming the path and its cause, with
the remedy to make it readable where a permission bit refused it (`refusals.restorable`), else to clear
that, so no run skips what it could not see. The probes: whether a checkout is
cloned here (past its link), whether the tool's project lists it (its `project.toml`), Syncthing's own
`config.xml` in each place `syncthing.rest` looks for it, so an older one beyond is never asked in its
place, whether a path Syncthing names for a folder is a directory, the vault's conflict copies and
`local/monitors/`'s watcher locks (each a listing), the walk of the root for what the next machine needs, in
each directory it enters, and each file it finds there; git's own, as step 2 says. The helpers whose reads the checks rely on that
still read what steward cannot look at as absent (the launch records, the Runs kept, the log's host
directories) are checked first: `local/`, the log's directory and `local/lanes/` can be listed, and each
launch record and `local/monitors/inbox.kept` opened, else handoff refuses so; step 7 lists
`local/monitors/` before anything changes.

Only then does it act, each step safe to run again:
7. **Monitors.** Every `steward watch` on this host, found by the lock it holds in `local/monitors/`, not by
   `project.toml` (a `checks` group removed since it started still runs), is stopped, by the SIGTERM a
   Monitor's stop sends; handoff waits for its lock to be free, then reads its final cursor from its file
   (step 10). The inbox is checked again, as a watcher may have delivered an entry before it stopped.
8. **Vault.** The vault's agent is locked (`secret lock`), so no unlocked agent outlives the lease on this
   host.
9. **Run.** The coordinator's run is recorded as ended (`run.ended`, naming the Orca Run of this host's
   latest Orca lane, if any).
10. **Flush.** A `handoff` event is written, carrying the lease's epoch, `--to` and each stopped watcher's
    final cursor, then this host's log, each day file and its directory, is fsynced, so no power loss after
    the release loses it, and, still before the release, Syncthing is asked as in step 6, one scan and one
    listing of this host's log, whether its index holds each day file as it is now: one ignored since it
    synced, or written for the first time, as the first event of a new day is, refuses with the event
    logged, so a run again finishes.
11. **Lease.** The lease is released (CAS on the ref) by `lease release`'s own path, at the epoch of the
    `handoff` event, vouching for each lane the vouch record holds unused (`parked`, §6.2, §2): this host's
    parks, by the digest of each one's start, and those the lease's last release vouched for, as `resume`
    recorded them, until a redispatch uses one; never by the log's status, which a lane may write. It also
    carries each owner request open in this host's record (`requests`, §2), which the next machine's resume
    takes over. `run.ended` and `handoff` are each written once for the work this host did at the
    epoch before them, with no lease (epoch 0) too: a run again writes neither while this host has logged nothing else since, but the release and the clock
    floor its push reserves (`log.reserved`); once this host released the lease, so at the release: its own
    handoff released it only with nothing else of this host's between them, whatever it logged since (a
    `steward note` takes no lease).
12. **Sync.** Steward asks Syncthing to scan the project (`/rest/db/scan`), so what handoff wrote is in its
    index, then waits, at most 600 s, until `/rest/db/completion` reports the folder in sync toward each
    device: 100% complete with no item and no deletion left (`needItems`, `needDeletes`), as Syncthing
    reports 100% once the peer has the bytes, before it applied them. It prints the summary. A failure after
    the release (Syncthing gone, or the wait over) prints what is left. A run again makes every step anew,
    1–12, with a lease or none: it writes `run.ended` and `handoff` again only once this host logged
    something else at the epoch since (step 11), which a watcher's start alone is not, and a lease its own
    `handoff` released it does not release again, so a watcher or an unlocked agent that a command without
    the lease started after the release (`steward watch lanes`, `steward secret unlock`) is stopped again
    before it says handed off.

**Syncthing's REST API** is reached only through `syncthing.rest`. It reads the GUI address and API key from
Syncthing's own `config.xml`, found as Syncthing's `lib/locations` finds it by default (at v2.1.7, d6d0181,
as at v1.27.0 and main): on Linux in `$XDG_CONFIG_HOME/syncthing` when that is set, then
`~/.config/syncthing` (where an install before 1.27 keeps it), each only when it holds one, else in
`$XDG_STATE_HOME/syncthing` when that is an absolute path, else in `~/.local/state/syncthing`; on macOS in
`~/Library/Application Support/Syncthing`. Each is cleaned as Go's `filepath.Join` cleans it, lexically,
so a `..` drops the name before it whether that is there or a link, and looked at by lstat, as Syncthing
does, so a link to nothing is the one found and refuses; one steward cannot look at refuses, naming its path
and cause. It is read for each call alone, and the key is sent only to a loopback address (one that listens
on every address is asked at its loopback one); any other address refuses, naming it. The key is never
printed, logged or put in argv. Each call has a 5 s bound, but 120 s for one that walks the folder (a scan,
a browse, the need list or a completion: Syncthing v2 took 12 s to browse 66,000 entries on a busy host,
#530), so an offline or unreachable Syncthing refuses, never hangs.

`steward resume [--steal --reason …]` runs on the machine taking over. Every run makes every step, in this
order, each against the state at that moment and safe to make again, so a run again after any refusal checks
the state as it is then; there is no shortcut, as for handoff. A step refuses at the first fact it checked
that fails, naming it and a remedy safe in every state that reaches it, and what steward cannot look at is
never absent, by handoff's own probes. A write that fails names its step, never the system's words alone:
what is there instead when a look shows it (a link, a directory), which steward writes nothing over and
deletes nothing through, else the system's words with a step to correct them. No run mixes the tool's old
code and its new: when step 1 changes the tool's commit, resume runs again from the start with the same
arguments, in a fresh process on the new code, as every step is safe to make again. Each git that moves a
whole repository (a clone, a fetch, a submodule update) is bounded by its progress, never by a total, and
never by what git says, which it leaves silent for a quiet fetch, a small one or a submodule's: one whose
git directory has not changed at all for 120 s refuses, naming the step and the repo; any change starts that
span again, of the bytes of its objects and packs, a pack in progress too, up or down, as the owner's gc may
delete there meanwhile, or of its newest mtime, and a slow one that progresses runs to its end. A phase that
writes nothing there for that span refuses too, as a known limit: index-pack's delta resolution of a very
large clone, the connectivity check, the server's counting of objects, and a submodule's checkout of its
tree, which `submodule update` writes outside the git directory. Each
repository and submodule it makes is whole, with no filter, so the owner's git works in it as in any clone.
Nothing resume makes sits in the synced folder before its exclusion is in effect: step 4's registration and
`.stignore` block come first, before step 1, which writes `local/`, and the arbiter's clone in step 2. Before
anything is written, resume refuses unless the root syncs correctly through `~/Projects` (§6.1, §6.3's
predicate, `syncshare.unsynced`), as no other folder reads that `.stignore`; it refuses where the folder
that holds it (handoff's lookup) is paused or sends nothing, refuses a root its bounded scan does not reach (one inside another project, say), which no block would exclude, and reads the whole `.stignore` it is
about to write as Syncthing's first matching line reads it, against one probe of each exclusion §6.3
requires: each whole-tree name wherever it is, each suffix's class of names (`*.db-wal`), which only a
line that excludes every name of it proves, never one that names one of them, each project's block and each
other checkout, each with all below it. A probe it does not provably ignore refuses, naming the file, the line that decides it and
the fix: an owner's include above the block, which may reach a nested `.git` wherever it points, or an
`#include`, which steward does not follow, is moved below the block, where it loses nothing the block does
not exclude; an `#escape=` is taken out, as Syncthing refuses the whole file with one below a pattern; a checkout whose name ends in a space, which no line can hold as Syncthing trims each, is
renamed. A refusal once this host holds the lease, from the moment its take's push lands, says so, with its
epoch, and that the owner corrects the cause on this machine.
1. **Tool.** Update the tool repo and re-run `install` if it changed, the step `steward watch tool` makes
   again and again while a root runs, and a timer also without one (§2, Updating). The tool's checkout, where
   handoff's step 2 requires it, is fast-forwarded to its branch on origin, read through steward's own git
   directory and asked of GitHub at its slug, unless it holds that tip already; `install` runs when its
   commit is not the one this host last installed for the project (`local/installed`), so a run again after
   an install that failed installs again. No branch, a branch origin lacks, or one that cannot fast-forward
   refuses.
2. **Sync.** Syncthing reports the folder up to date from the previous holder (or warns when it is offline).
   There must be no conflict copies; a vault copy is named for the owner to merge (§6.5). The check is
   handoff's code: no conflict copy is in what syncs of the root (handoff's walk), the vault's named first;
   the folder that holds the root is found by identity, sends and is not paused; Syncthing's need list
   (`/rest/db/need`, page by page) holds no file of the root that `syncrules.needed`, the one needed set
   handoff checks, names; and when origin's lease is another host's release that steward pushed (its commit
   records a clock), that host's `lease.released` event is in the log here, the last it wrote before its
   handoff waited for the sync: else wait, or, if that host is gone for good, `--steal` with the owner's OK.
   Each device that shares the folder and is offline, the previous holder among them, is a warning. With
   `--steal` (the owner said the old machine is gone), a file the need list still holds is a warning too,
   naming each one Syncthing did not carry, and resume goes on; without it, the first refuses, naming both
   remedies.
3. **Lease.** Take it by CAS. A held lease refuses unless `--steal` is used with the owner's OK. It is taken
   by `lease take`'s own path (`leasechange.take`), through the arbiter's checkout, cloned first where it is not
   here, and kept when this host holds it already. The CAS expects exactly the lease commit step 2 checked,
   never one read again, so a change that lands on origin between the two refuses the take, naming that the
   lease changed after the check; a run again checks it again. A held lease refuses with its holder and epoch, naming
   `steward handoff` there and `--steal --reason "<the owner's words>"`. Then resume records, in the vouch
   record, which the take emptied, the parked lanes and starts that the lease change it took over from
   vouched for (§2), read from that commit, the one the CAS expected; none after a change that is no release
   of `handoff`'s. A run again adds each one the record lacks, from the same commit, never one a redispatch
   used since. Then, from a release (never a steal), it takes over the owner requests the release carries
   into this host's record of them (§2).
4. **Code.** Register every project found under `~/Projects` and add what steward's block of `.stignore` lacks
   (§6.3) first, before step 1, refused where a project's `src`, `local` or listed `src/<repo>` is a link
   (§6.3), then make the root's own local repository where it is not here, as
   Syncthing never carries it and Orca hosts the coordinator in it (`init`'s), then
   clone or fetch every repo at its recorded path, initialise submodules, and run each repo's `setup`. On a
   root that moved (`local/moved-from`, which `handoff --here` writes) from a path that is not the root
   itself, even one above or below it, each virtualenv in a clone or a lane's worktree, at any depth, at its
   top or inside another, that was made where that checkout was under the old path (a file in its `bin/`
   names `<old>/<the checkout's path in the root>` as a whole path or one under it: a `#!` line, pip's
   `#!/bin/sh` trampoline, `activate`), found following no link, is named by a `todo:` line that says its
   scripts fail and to make it again, with the repo's setup or by hand. It gives no command, and resume
   changes no virtualenv (#631). A setup that makes one again in place (`python3 -m venv .venv`) writes its
   `pyvenv.cfg` anew but leaves its scripts to fail on an interpreter that is gone (#626), so resume skips
   the setup of a clone that holds one, and says so, instead of ending in a bare exit 127. A
   clone goes into a dot-name beside `src/<name>`, which the block excludes, and becomes it whole by a rename
   in that one directory, so one cut off leaves no checkout, which the next run deletes; a link at that
   name, which steward never makes, refuses instead, and so does what the delete could not remove, naming
   the bits to restore; the clone names its remote `origin` (`--origin`), as every read after it does,
   whatever the owner's `clone.defaultRemoteName`. A checkout whose config names no URL for origin refuses,
   naming the `git config` command that sets GitHub's (`gitfetch.origin_url`), and one whose origin has
   several URLs, as the git there reads its config, refuses as ambiguous, since git resolves a submodule's
   relative URL against the last of them; one there already has its default branch fetched into its remote-tracking ref through steward's own git
   directory, by the SHA origin lists for exactly `refs/heads/<branch>` (a refspec's source would take a
   `refs/tags/refs/heads/<branch>` where origin lacks the branch); each submodule, and each of its own, is
   initialised and checked out at the commit it records by the owner's own `git submodule update --init` in
   that checkout, with no remote URL of steward's, so a relative URL resolves against the remote their git
   picks, whatever its name, and git registers it in their config by their settings and its own rules (their fork's url,
   their `submodule.active` pathspec, their includes), and steward copies no key, but for each the owner
   keeps as it is, given to that git by no path, as its init would turn one they turned off on again,
   which resume leaves alone and names, with why, by the owner's settings as their git reads them (every config file it reads, each include and conditional include
   too): one the owner turned off (`submodule.<name>.active = false`, or a `submodule.active`
   that does not match it), one whose update mode, as git's update takes it (their `submodule.<name>.update`,
   else the `.gitmodules` one), is anything but checkout, but for merge or rebase on one not yet checked out,
   which git checks out (`none`; resume runs no rebase, merge or command of theirs), one whose HEAD is on a branch, and one whose HEAD holds a commit
   that neither its recorded commit nor any remote-tracking branch there holds; and `setup` runs on every
   run, as each step does. An update mode it leaves is named by what git shows alone: the key, its value
   and the file git reads it from, `git config --show-origin`'s (the repository's config, an include's, the
   owner's global one), else the holding checkout's `.gitmodules` by its path; never who wrote it, the owner
   or git's `--init` copy, which git does not record.
5. **Memory and secrets.** Create the memory symlink, write each agent's guard at the root where it is
   missing (`init.guard_root`, §2), then check the backend `[secrets] backend` names
   (§6.5); resume never prompts. For `keepassxc`, a project with no vault yet (nothing at
   `vault/agents.kdbx`): warn and name `steward secret create` (#584). A
   vault's path steward cannot look at, or whose folder is a link to nothing, refuses. With a vault, check
   that the
   owner-started broker (#373) answers for the agent prefix, or warn and name `steward secret unlock`; a
   broker steward cannot ask, as its folder cannot be reached, is warned of with the cause and fix §6.5's
   table names for that step's errno, never read as no broker. For
   `secret-service`, check that a lookup through the owner's desktop keyring answers, with `secret-tool`
   found where the `secret` line of `doctor` finds it, or warn; that backend uses no broker.
   With `secrets.agent_prefix` empty no lane reads a secret, so there is nothing to check (doctor's rule).
   The broker is asked to list the prefix's group, and the keyring a lookup that matches no entry, its
   output read by nothing, so no value is read.
6. **Cache.** Rebuild it from the logs and advance the hybrid logical clock past the highest value seen.
   Every event this host writes takes a clock above the highest the logs hold (`events.append`), so step
   7's is above all the previous holder wrote, whatever this host's own clock says.
7. **Run.** Start a new coordinator run (under Orca, create and bind a new Orca run). The old run lived on the
   other machine; it is recorded as ended, never rebound. The run is this host's at the epoch it holds
   (`run.started`), under Orca only in the root's coordinator terminal, and kept by a run again while that
   terminal is still bound to it, unless a `run.ended` of it follows its start (its handoff's, whose release
   failed), when a new one starts. The old run is the previous holder's at its epoch, the lease change this
   host's take follows; it is recorded ended (`run.ended`) unless the log holds a `run.ended` of it already,
   its own handoff's or a resume's: the run a `run.ended` names in its data, as a resume's names the run it
   took over from, else the run of the host that writes it, as a handoff's. A run event of the synced logs
   whose data holds a key of a type steward never writes there counts as no run event, named in a warning
   (its host's log, its id and the key), so nothing of it reaches what resume writes.
8. **Report.** Print `steward now`, whose re-dispatch list (`Parked, to re-dispatch`) names each parked
   lane with its `steward lane redispatch` command, for a lane id alone (§2). Root then runs `steward lane redispatch <old lane>` for
   each parked lane (the stored brief, the resume preamble and the pushed branch, in a fresh worktree) and
   arms the monitors as the `steward-coordinator` skill says.

## 7. MCP servers: per project, per role, generated per launch

The owner, verbatim: *"I have something I really need ot discuss how to handle it wihc AI agents, and that is MCP
connections. Dependent on the context and project I might have different MCP server I am connected to.
How to handle it flexible?"*

**Today (read-only inventory, names only):**
- **Claude Code, user scope** (`~/.claude.json`): `cloudflare` (http, OAuth; no headers stored); by
  2026-11-13 also `atlassian` (B3's sessions listed both).
- **Claude Code, local and project scope:** no project carries `mcpServers` or `enabled/disabledMcpjsonServers`
  (0 of 1,235 project entries), and there is no `.mcp.json` under `~/Projects` or the Orca workspaces.
  `~/.claude/settings.json` has no MCP keys.
- **claude.ai account connectors ever connected:** `claude.ai Google Drive` and `claude.ai Claude Docs`.
- **Codex** (`~/.codex/config.toml`):
  - `[mcp_servers]` contains `twilio-docs`, `bluehost`, `aws-mcp` and `resend` (url), and `dokploy`
    (stdio `npx @dokploy/mcp`, whose `env` holds `DOKPLOY_API_KEY` and `DOKPLOY_URL` in plain text);
  - the `github@openai-curated` and `cloudflare@cloudflare` plugins add their own servers (`cloudflare`
    is enabled through the plugin, with no `[mcp_servers.*]` table);
  - there are no profiles.
- **Consequence:** every lane inherits the user-global set. Today a Codex *gate* lane can reach production
  Dokploy and AWS (which has been retired), and a Claude gate lane gets Cloudflare account access plus the
  claude.ai connectors. Nothing records which lane had what.

**Design:**
1. **One catalog** in the tool repo (`catalog/mcp.toml`, decision 17). A project extending it in
   `project.toml` waits for a project that needs a server it lacks (PHASE-1B, Later). Each server entry,
   a `[servers.<name>]` table, has:
   - `name`: lowercase letters and digits joined by single hyphens, so it is a TOML bare key for Codex's
     `-c mcp_servers.<name>` and `mcp__<name>` allows that server's tools and no other's;
   - `transport` (`stdio` with command and args, or `http` with url);
   - `auth`: `none`, `oauth` (the agent's own login flow), `env` (an env var filled from a secret
     entry, stdio only) or `header` (a header filled from a secret entry, http only), with `entries`
     naming each variable's or header's vault entry **by name only**, `<entry>[:field]` under the
     project's `secrets.agent_prefix`, so one catalog serves every project's vault group; a `field` is one
     `steward secret set --field` writes (the password, `totp` or `URL`), so moving a server into the
     vault never needs the KeePassXC app, and the catalog refuses any other by name (#661);
   - `access`: `docs`, `read`, `write` or `prod-write`;
   - `environments` (e.g. `prod`, `staging`);
   - `agents`: `claude`, `codex` or both.
2. **Each project selects its servers.** `[mcp] servers = ["cloudflare", "dokploy-staging", "resend", …]`.
3. **Each role gets a subset**, set in `project.toml` `[mcp.roles]` (`coordinator`, and the lane kinds
   `author`, `gate`, `investigate` and `accept`) and checked by the tool. A role it does not set gets
   the project's servers of its default accesses: the coordinator all; an author `docs` and `read`; a gate
   `docs`; an investigator `docs` and `read`; acceptance `docs` and `read`, none on prod. Steward refuses,
   naming the server and the rule, a project server the catalog lacks, a role's server the project does
   not select, and one past the role's hard limit; for acceptance, "no `prod-*`" bars every server whose
   `environments` hold `prod`, read ones too, as well as `prod-write`. The `ops` role waits for elevation
   (PHASE-1B, Later).

   | Role | Default set | Hard limit enforced by `steward` |
   | --- | --- | --- |
   | coordinator | the project set | none beyond the project set |
   | author | what the change codes against (e.g. docs servers, staging read) | no `prod-write` |
   | gate (reviewer) | docs only | nothing with `write` or `prod-write` |
   | investigator | read-only servers for the target environment | `access ∈ {docs, read}` only |
   | acceptance | staging read, plus the mail sandbox when needed | no `prod-*` |
   | ops | named per task | `prod-write` only through an elevation (item 6) |

4. **Agent configs are generated per launch** from catalog × project × role by
   `steward mcp render --agent claude|codex --role <r> --worktree <path>`, which prints the arguments it
   gives the agent, and `steward mcp list --role <r>` shows the role's set (name, access, environments,
   agents). `render` takes only a lane's worktree, in `<root>/local/worktrees/`, whose name is the lane; a
   server the catalog marks for the other agent alone is left out. Plain lanes launch on it (B4), and so do
   Claude Orca lanes and the root session (B5), and Codex Orca lanes (C2, #514). Lanes never inherit
   user-global servers:
   - **Claude Code**: it writes `<worktree>.mcp.json`, next to the worktree and outside the checkout, and
     launches with `--mcp-config <worktree>.mcp.json --strict-mcp-config`. It adds `--settings` carrying
     `disableClaudeAiConnectors: true` and an
     `allowedMcpServers` list equal to the role set, so nothing else can load: a stdio server by name
     (`{"serverName": "<name>"}`), an http one by its URL (`{"serverUrl": "<url>"}`), as Claude 2.1.322
     matches every remote server by URL alone once one entry is a URL. A plain lane keeps its fixed `--allowedTools` list and gains exactly `mcp__<server>`, that
     server's tools, for each server of the set, and nothing for any other (#388). `--strict-mcp-config` alone
     already keeps out every server not in `--mcp-config`: user, project and plugin servers and the
     claude.ai connectors (B3, claude 2.1.322); the `--settings` keys are a second guard. Two servers Claude
     adds itself sit outside that flag, as it keeps the session's dynamic config, `--mcp-config`'s and
     theirs, and the `allowedMcpServers` filter does not cover the IDE's (read in the 2.1.322 bundle). The
     IDE's (`ide`) is added only by the interactive interface, never under `-p`, so a plain lane never gets
     it; an interactive session that steward starts (a Claude Orca lane, the root) runs with
     `CLAUDE_CODE_AUTO_CONNECT_IDE=0`, which the bundle checks before `--ide`, `autoConnectIde` and the
     terminal it runs in, so the IDE's server is never added (`launch.NO_IDE`). Claude in Chrome's is added at start,
     under `-p` too, when `--chrome`, `CLAUDE_CODE_ENABLE_CFC=1` or `claudeInChromeDefaultEnabled` in
     `~/.claude.json` (which `--setting-sources ""` does not skip) turns it on, so a lane launches with
     `--no-chrome`, which wins over both.
   - **Codex**: it launches with `codex exec --ignore-user-config`, which skips `$CODEX_HOME/config.toml`
     and with it every `[mcp_servers.*]` table and every plugin that config enables, and passes the role's
     servers as `-c mcp_servers.<name>.<key>=…` overrides, their tools allowed (§2), plus the model and reasoning
     effort the skipped config would have set. That flag alone does not keep other servers out: Codex 0.167.2 turns
     on features by default that bring in servers of their own. Under a ChatGPT login, `apps` opens the ChatGPT
     apps server (`/backend-api/ps/mcp`) and offers its resource tools, and `plugins` fetches the account's
     installed plugins, whose servers come with them; `skill_mcp_dependency_install` offers to install the
     servers a skill names as dependencies into the user config. Each launch and relaunch passes
     `-c features.apps=false`, `-c features.plugins=false` and `-c features.skill_mcp_dependency_install=false`
     (`plainargv.NO_SERVERS_CODEX`). Disabling global servers by name does not work: a plugin's server has no
     `[mcp_servers.*]` table, and `-c mcp_servers.cloudflare.enabled=false` against the plugin's
     `cloudflare` server makes Codex refuse to start (`invalid transport`).
   - **The root session** starts through `steward root` (Claude) or `steward root --agent codex`, which
     uses the same generator with the coordinator role and execs the agent at the root, whatever the cwd it
     is called from, as a restart's `steward root --again` is too (#648). Claude's config is the root's own,
     `<root>/local/root.mcp.json`, never outside the root, and its servers read the vault as no lane (no
     `STEWARD_LANE`). Unlike a lane it takes no `claude_flags`: it gets every server and claude.ai connector
     a plain `claude` at the root would get, the root's `.mcp.json`, the owner's user and local servers and
     every connected connector, with the coordinator's set added by `--mcp-config` and no
     `--strict-mcp-config`, `allowedMcpServers` or `disableClaudeAiConnectors` (decision 18, #648). Claude
     loads every `.mcp.json` from its cwd up, so a root started in a `src/<repo>` checkout would also get the
     servers that repo's tracked `.mcp.json` names, which lanes change by PR, beside the vault-reading set
     and unrecorded; starting at the root keeps them out. It keeps `--no-chrome`,
     `CLAUDE_CODE_AUTO_CONNECT_IDE=0` and the deny of its question tool in its `--settings`, which also set
     `enableAllProjectMcpServers: true` (no lane's, nor the owner's user settings): Claude asks before it
     starts a server of a project's `.mcp.json` that the owner has not approved for that folder, with a
     dialog that holds the session before it takes its prompt, so an unattended `watch restart` would wait
     on the owner for a server added since to any `.mcp.json` it reads (gate on 1c09c12; probed on claude
     2.1.348, where the flag skips that dialog). The flag approves every project `.mcp.json` server Claude
     reads at the root, the root's own and those in any folder above it, as a plain `claude` there gets
     once the owner approves them (gate on 878e8d5). The owner's servers there are ones the owner set up.
     The root was bounded to its set (B5, #505) on the reasoning that bounds a lane, that what an agent reaches is what
     steward lists, with connectors let in one by one by URL from project.toml. For the coordinator that
     cost more than it bought: the owner's own servers (a project's `.mcp.json`) never loaded and each
     connector had to be listed twice, while the coordinator is the owner's own session, not a lane steward
     confines, and its servers are those the owner set up. So the bound now holds for lanes alone. Codex's interactive command takes no
     `--ignore-user-config`, so a Codex root session starts as a Codex Orca lane does (C3, #516,
     `orcaargv.codex_args`), at the root as a Claude root is: on `<root>/local/codex/root` as its
     `CODEX_HOME`, which holds none of the user config and whose `auth.json` links the owner's (a file
     there that is no such link refuses the start, as steward neither deletes a login nor runs on a copy)
     and whose `AGENTS.md` holds the project's notes, exported again at each start (§6.4), with
     `NO_SERVERS_CODEX`, the coordinator's `-c` overrides
     and no connector, its question tools off, the root trusted by `-c projects`, `plain.codex_model` and
     `plain.codex_effort`, which the skipped user config would have set, and
     `--dangerously-bypass-approvals-and-sandbox`, the mode the owner's skipped config sets
     (danger-full-access, approval never), stated on the launch and never read from that config. Unlike a
     lane's, its servers are those a plain `codex` at the root gets, with the coordinator's set on top
     (#649), as a Claude root's are: the servers of the root's own `.codex/config.toml`, which a lane's launch
     disables by name, are left on, and the owner's user servers come from the profile `-p owner`, the file
     `owner.config.toml` in its home (`codexhome.owner_servers`). Steward writes that file anew at each
     start, through no link, from the `[mcp_servers]` tables of the owner's `config.toml`
     (`dispatch.owner_codex_home`), as Codex reads them, so it holds what that config holds now, nothing
     reaches the owner's home (decision 24) and no table, which may hold a token, shows in argv. An owner's
     server named as one of the set is left out, so the set's wins, as `--mcp-config`'s does for a Claude root;
     Codex merges `-c` overrides into a table of the same name key by key, which would mix the two. An owner's
     `config.toml` steward cannot read as TOML, or whose `mcp_servers` is no table, gives an empty profile and
     never refuses the start: Codex reads forms of TOML 1.1 (an inline table over several lines or with a
     trailing comma) that Python 3.14's `tomllib` refuses, and the root, whose home that file is not in,
     starts without the owner's servers, as it did before #649, saying why on stderr, which Codex's TUI then
     covers, and on the coordinator's `steward doctor` as a `codex.owner` WARN while the root's agent is
     codex (the root on record while it runs, else `dispatch.agent`, as for its watchers), so none is
     dropped silently (#648). A root `.codex/config.toml` that names a server of the set still refuses the
     start, as a lane's checkout does, and so does one steward cannot read; the refusals a lane takes only so
     that a `-c` override can disable each server (a name that is no TOML bare key, keys of both transports)
     do not apply, as the root disables none.
     The rest of the owner's config (model, features, approvals) is still skipped, and a lane's home holds no
     profile, so no lane gets the owner's servers. Codex 0.177.4 asks nothing before it starts these servers,
     so an unattended restart takes its prompt (Verified, #649). Assumed, not probed: an HTTP server's OAuth
     tokens that Codex keeps in a file in its home (`.credentials.json`, where it uses no keyring) are the
     owner's home's, so the root reaches such a server unauthenticated until it logs in on its own home. On
     the Orca backend it runs no inbox waiter: Orca's nudge wakes it, and it drains
     (§1, the native no-waiter loop); in the root's Orca terminal `steward root` arms its other watchers,
     whose lines reach it as inbox entries with a wake (§2, the monitor protocol, C5); on plain it says, as
     it starts, that nothing will wake it (§2 Known limits). `root.started` records the agent, the set and a
     Codex root's `agent_mcp: ["codex_tui"]`; what the owner's own config adds to a Claude root is not
     recorded; nor are the owner's servers that a Codex root's profile adds. A Codex root has no claude.ai
     connectors, and `NO_SERVERS_CODEX` keeps ChatGPT's apps and plugins out of it, as of every lane.
   - **Where it plugs into Orca.** `orca-ide orchestration worker-start` takes no per-launch agent arguments
     or environment (verified in `--help`), so steward launches every Orca lane's agent and Orca dispatches
     into it (B3, #387, for Claude; C1, #512, for Codex). `steward lane start` renders the lane's set and records the launch
     (`orcaargv.launch_args`) with the lane, as it does a plain lane's argv, in the launch record no lane
     writes and in `lane.started` (`argv`, `mcp`); creates the worktree; opens a terminal there with
     `terminal create --command "exec steward --project <root> launch --role <kind>"`, which Orca types into
     the login shell it starts; and dispatches with `worker-start --task <id> --terminal <handle> --worktree
     path:<p>`, without `--from`, as `orcaworkers.start_worker` dispatches every Orca lane: Orca 1.4.256 takes
     the sender from root's `ORCA_TERMINAL_HANDLE`. `steward launch` runs in that terminal as its lane (Orca's
     `ORCA_WORKTREE_ID`) and execs the recorded argv, refusing a role other than the lane's kind, so a lane
     that runs it gets its own launch alone. Orca takes that terminal as it is: it starts no agent of its
     own (`launch.effective.agent: null`, the terminal `reused`), types its worker preamble and the task
     into the running agent as its next prompt, and sees the turn start; the agent keeps the flags it was
     launched with. What this asks of a Claude lane's launch:
     - **the permission mode Orca gives its agents, kept.** The lane launches with
       `--dangerously-skip-permissions`, as Orca launches Claude, and only the MCP isolation of a plain lane
       added (`mcp.claude_flags`: `--mcp-config`, `--strict-mcp-config`, `--settings` with
       `allowedMcpServers` and connectors off, `--no-chrome`), plus the deny of its question tool in the same
       `--settings`, so its tree needs no guard file. A plain lane's `--allowedTools` list and `dontAsk` do
       not apply: B5 changes which servers an Orca lane reaches, not its permission model, and under bypass
       the set is what bounds MCP, so `--allowedTools` would add nothing. Gates need `Agent` for
       `/code-review`, and lanes use `WebFetch` and `TodoWrite`;
     - **nothing in the checkout reaches the launch.** It takes `--setting-sources user`: the owner's user
       settings, which hold Orca's status hooks, and no project or local settings file of the worktree's.
       The branch a lane checks out is the lane's, or a PR's under a gate, and its `.claude/settings.json`
       could bring the IDE's server back through its `env` (Claude applies settings `env` after its launch
       environment, and neither `CLAUDE_CODE_AUTO_CONNECT_IDE` nor `CLAUDE_CODE_SSE_PORT` is on its list of
       keys a project may not set), put a permission prompt before a tool with `permissions.ask`, which
       bypass mode does not skip, or stop the hook below with `disableAllHooks`; steward's trust record
       makes those settings load with no dialog. The lane gives up with them the project's `CLAUDE.md`,
       `AGENTS.md`, `.claude/rules`, `.claude/skills` and `.claude/agents`, which Claude 2.1.322 reads only
       with project settings on (read in the bundle), as a plain lane, which loads no settings file at all
       (`--setting-sources ""`), does; the user's skills and `CLAUDE.md` stay. The steward repo tracks none
       of these files at its default branch (B5 fix round, 2026-11-13);
     - **the bypass warning accepted, by the owner.** `--dangerously-skip-permissions` makes Claude show its
       one-time "Bypass Permissions mode" warning, a dialog no one answers in a lane, unless a settings file
       it reads in every folder holds `"skipDangerousModePermissionPrompt": true` (any one of them: the
       managed `managed-settings.json` and its `managed-settings.d/*.json` drop-ins but for a hidden one, or
       the user's in the NFC form of `$CLAUDE_CONFIG_DIR` or `~/.claude`, `cowork_settings.json` instead of
       `settings.json` while `CLAUDE_CODE_USE_COWORK_PLUGINS` is true, which accepting it writes), or its
       config the older `"bypassPermissionsModeAccepted": true`, which Claude moves into the user's as it
       starts, so only while the user's is missing, holds nothing but what JavaScript's `trim()` strips
       (empty, whitespace, BOMs, such spaces as U+00A0: no settings to Claude), or parses as an object
       (#572). Claude's managed tier has sources steward does not read: server-managed settings, the macOS
       MDM profile and a policy helper, of which, by default, the first present (server-managed, then MDM,
       then `managed-settings.json`) is the tier alone. They are known from Claude's strings only, never run
       (no Mac, no organization with server-managed settings), so they are not mirrored: the key only there
       makes steward refuse a lane Claude would start, and the refusal's step covers it (accept the warning
       in a plain `claude --dangerously-skip-permissions`, or, where it shows none, add the key to the
       user's file by hand); the key only in `managed-settings.json` beside one of them counts for steward
       though Claude ignores it, and the lane stops at the warning. Steward reads the rest in
       `claudedialogs.bypass_unaccepted`, as init's memory check, `memory.claude_memory` and `trust` read them,
       through one reader in `environment`: the config directory in NFC (`claude_dir`), where Claude reads its
       settings and the older `.config.json`, while its `.claude.json` is at the path as given
       (`claude_config`); the one list of settings files (`claude_settings`); and one reader
       (`claude_json`), which returns a value or raises steward's own `ClaudeFileError`, naming the file and
       of a kind its callers decide by, whatever bytes or filesystem state the file has, and lets nothing
       else out: `missing`; `unreadable` for any other OSError, anything but a regular file (a FIFO, a
       device, a folder, read by one open that never blocks and checked on its descriptor, so a file swapped
       after a listing or a lookup is read as it then is) or one over 64 MiB; `no JSON`, also for `NaN` and
       `Infinity`, which Python takes and Claude refuses; `too deep` for a value nested past what Python's
       json reads. A number Python reads as infinite (`1e999`, `-1e999`), or an integer of over 4300
       digits, which Python's int refuses, reads as `null`, as Claude's own save writes the Infinity it
       read; a shorter integer stays as it was, so Claude reads it as before, past a double's range too. Its
       decoding never fails: UTF-8 with a UTF-8 BOM dropped and an invalid byte replaced, but UTF-16LE, an odd last byte dropped, for a settings file that starts
       with FF FE; a settings file that then holds only what `trim()` strips is `{}`. That decoding and
       parsing of the bytes is one function (`claude_value`), through which the root guard
       (`noask.guarded`) reads `.claude/settings.local.json` too. The check skips
       a file it finds no value in, as Claude does, but refuses by name where Claude stops at a dialog first:
       "Settings Error" for a managed file or drop-in folder that cannot be read, "Settings Warning" for a
       settings file nested too deep, "Configuration error" for a config that is no JSON (as one in UTF-16LE).
       Init's memory check skips such a file, and `trust` refuses naming it and why. Steward never writes
       one, nor puts the key in the lane's `--settings`, which would skip the warning too:
       accepting it is the owner's one-time step. A Claude lane's `lane start` refuses with that step before
       it binds a Run or makes anything, and the coordinator's doctor fails its `claude.bypass` line on an
       Orca project whose lanes start Claude. Steward does not mirror Claude's settings schema: a file Claude
       skips for another field of the wrong type (`"model": 5`) still counts as accepting, and there the lane
       stops at the warning, refused by `lane start`'s prompt wait as before #572;
     - **the folder trusted.** Claude in a folder it has not trusted first shows its trust dialog, and typed
       input reaches the dialog, not the agent. Claude 2.1.322 looks for a trust record from the cwd up to
       its git root only (read in the bundle), and a lane's worktree is its own git root, so the project
       root's trust does not reach it; Orca writes `projects[<folder>].hasTrustDialogAccepted` into Claude's
       config for every agent it launches (its `claude-folder-trust-file`), which is why every Orca lane's
       worktree on the owner's host has a record of its own, but not for `terminal create`. So steward
       writes that one record before the launch (`claudedialogs.trust`), the one write of steward's into
       another tool's file (§2): in the file Orca picks (`$CLAUDE_CONFIG_DIR/.config.json` if there, else
       `$CLAUDE_CONFIG_DIR` or `$HOME`'s `.claude.json`), keyed by the folder's path and its real path,
       NFC, as Orca keys it, under the lock Claude and Orca take on that file (proper-lockfile's
       `<file>.lock` directory, read in the claude 2.1.322 bundle and Orca's source), a read-modify-write
       of that record alone, the file replaced whole in its directory with its mode, nothing written when a
       key is trusted already. The rest is written as Claude's own save writes it, so whatever Claude read
       before the write it reads after (#578): `1e999` or an integer of over 4300 digits as `null`, never
       the `Infinity` that would stop Claude at its "Configuration error" dialog, and a lone surrogate as
       its `\ud800` escape (`environment.claude_dumps`, which `steward init`'s guard write-back shares). A
       folder whose path is not UTF-8 is refused by name, as steward cannot key it as Claude does, and so
       is a file nested deeper than Python's json writes, which it reads on Python 3.12 and 3.14. Steward
       takes that lock by Claude's own rule (claude 2.1.330's config save:
       proper-lockfile's defaults, its writer touching the lock every 5 s, #564): a lock whose mtime is
       more than 10 s old (`CLAUDE_STALE`) is a dead writer's, removed and taken, and a fresh one is waited
       for. **The bound is 20.4 s** (`TRUST_WAIT`), the longest Claude's own config save waits for a held
       lock (a backoff of 0.2, 0.4, 0.8, 1.6, 3.2 and 4 s, each up to doubled by its jitter): a lock kept
       fresh longer fails Claude's saves too, so it is no ordinary contention. A file it cannot read, parse
       as an object of projects, write or lock within that bound refuses the start by name, before any
       terminal is opened, and nothing is written without the lock;
     - **the agent at its prompt before the dispatch.** The launch's `--settings` holds a `SessionStart`
       hook (matcher `startup`) that makes `<lane>.ready` beside the worktree, which Claude runs only past
       its trust dialog; `lane start` waits for it up to 60 s (`PROMPT_WAIT`) and dispatches only then. A
       terminal that ends first, a prompt that does not come or a failed `terminal show` refuses the start
       by name, a missing mark naming both causes it may have, a dialog or a user or managed setting that
       keeps the hook from running (`disableAllHooks`, `allowManagedHooksOnly`): steward closes the terminal, fails the task, and the start's refusal removes the tree; a
       terminal it cannot close stays on record for `lane retire` to close. Nothing is typed into a dialog.
       A start Orca fails at its agent-readiness stage is tried once more in a fresh terminal (#461);
     - `worker-start` refuses `--model` and `--effort` with `--terminal`, so they go on the launch;
     - Orca keeps a reused terminal after the worker settles (`releaseState: not_requested`; it records a
       terminal it did not create as `external`, which its auto-release never closes), so `lane retire`
       closes the terminal steward opened (`terminal close`, the record's `opened`), whatever the release
       answers, once Orca shows it at the lane's worktree, as it closes one Orca kept (#241).
     The fallback this replaces, writing `.claude/settings.local.json` and `.mcp.json` into the worktree, is
     not needed. A Codex lane's launch (C2, #514) does in place of Claude's points above what C1 found it
     must (the rows below hold the evidence):
     - **no user config, the login kept.** Interactive `codex` skips no user config by flag, and a `-c
       mcp_servers={}` empties nothing, as `-c` tables merge into the user config's. So the lane runs on a
       `CODEX_HOME` of its own, `<root>/local/codex/<lane>` (`codexhome.codex_home`, mode 700), which
       `steward launch` gives it: the start makes it once the worktree is made, its `auth.json` a symlink to
       the owner's (`auth.json` in the owner's Codex home, below), never a copy, so it has no user
       config to skip, and Codex rotated a fake login through the link, in the one file (C1; the owner's own
       login was not run). The home does not stay the link alone: at its first launch Codex writes its own
       `config.toml` there, with its interface's keys (`[tui] screen_reader_detection_done`,
       `[tui.model_availability_nux]`), dialog or not, beside its runtime files. The home is on the launch
       record as the agent's own directory (`tmp`), at `local/` as it resolves, the owner's link there
       followed and no other, so every removal of the tree, a refused start's and a retire's, deletes it
       whole (`filesystem.delete`) where `local/` is a link too, the link alone, never the owner's file it
       leads to, and `doctor`'s `lane.tmp` names one a retire left. It still needs `NO_SERVERS_CODEX`, as the login's
       `apps` and `plugins` bring servers of their own. It loses what the user config set (model, effort,
       sandbox and approval mode), so the launch passes the model and effort itself, `--model` and
       `--effort`, else `plain.codex_model` and `plain.codex_effort` (a lane that either is missing for is
       refused), and Orca's permission flag, `--dangerously-bypass-approvals-and-sandbox`, as Orca launches Codex;
     - **one owner's home, wherever steward runs.** The owner's Codex home is `$CODEX_HOME`, else
       `~/.codex` (`dispatch.owner_codex_home`), but a Codex steward runs on a home of its own, a lane's or
       the root's, has steward's in `$CODEX_HOME`. So steward hands that Codex the owner's as well, in
       `STEWARD_OWNER_CODEX_HOME` (`codexhome.codex_env`), which the steward commands it runs read first
       (#517): a lane it starts links the owner's `auth.json`, never the root's link, a plain lane runs on
       the owner's home (`dispatch.lane_env`), and a root started inside it finds its home's link the
       owner's. That home comes from the command that starts a lane alone: the tmux server a Codex root
       starts keeps neither name in the global environment its sessions inherit (`plaintmux.run_tmux`), so a
       later lane runs on the home its own start gives. A login link is made only to a file that, its links
       followed, lies outside steward's homes in `<root>/local/codex/` (`codexhome.link_login`): one that
       would chain through a home of steward's, or dangle at a stale or wrong home, refuses the start;
     - **the folder trusted by flag.** A home with no trust record for the folder shows Codex's trust
       dialog, `--dangerously-bypass-approvals-and-sandbox` or not; typed text there is lost and its Enter
       trusts the folder, written into that home's `config.toml`. Orca refuses to type into it: `worker-start`
       fails at `agent_readiness` with "Agent startup blocked: agent-trust-workspace". So the launch passes
       `-c 'projects={"<worktree>"={trust_level="trusted"}}'`, keyed by the worktree's path and its real
       path, which skips the dialog and writes no trust record (the dotted form `projects."<p>".trust_level`
       does not);
     - **the question tools off**, by `-c tools.experimental_request_user_input={enabled=false}`
       (`NO_ASK_CODEX`), so its tree holds no guard file (§2);
     - **the prompt reached, read from Orca.** Codex has no hook that marks its prompt: a `SessionStart` hook
       runs only once the first prompt is submitted, and only past a hook-trust dialog or with
       `--dangerously-bypass-hook-trust`. Orca names the terminal `agentIdentity: codex` at the prompt (none
       while the trust dialog shows), so `lane start` reads `terminal show` until it does, up to
       `PROMPT_WAIT`, and dispatches only then: a terminal that ends first, a prompt that does not come
       (naming a dialog, such as Codex's sign-in) or a failed `terminal show` refuses the start by name, as
       for Claude, and `worker-start`'s own readiness stage refuses a dialog after;
     - **a tracked `.codex/config.toml`'s servers start**, the folder being trusted, unless the launch
       disables each by name (`-c mcp_servers.<name>.enabled=false`, which also works on the user config's
       `[mcp_servers]` tables). So the start reads the checkout's `.codex/config.toml`, which Codex loads
       from the project root down to the cwd, both the worktree, and disables each server its `mcp_servers`
       names, beside a transport of the server's own kind in the same `-c` table, never reached:
       `command="false"` for a table with a key only stdio takes (`command`, `args`, `env`, `env_vars`,
       `cwd`), else `url="http://127.0.0.1:9/"`. On a ChatGPT login Codex reads the `-c` layer's table alone
       as a server, and `enabled=false` alone fails its start ("failed to load workspace requirements:
       invalid data", #515), while a transport beside a key it does not take fails on every login
       ("bearer_token_env_var is not supported for stdio", "args is not supported for streamable_http"). A
       `.codex` the checkout tracks as a link or no directory, or a
       `config.toml` as a link or no regular file, which steward never follows nor reads, one it cannot read
       as TOML, as steward could not tell what Codex reads, one that names a server no `-c
       mcp_servers.<name>` reaches (a name that is no TOML bare key, such as `"a.b"`, or that holds no
       table), one with keys of both stdio and HTTP (`url`, `bearer_token_env_var`, `http_headers`,
       `env_http_headers`, `http_headers_helper`, `oauth`, `oauth_resource`), which Codex rejects, and one
       that names a server of the role's set, whose keys Codex would merge into the role's, refuse the start
       by name before any terminal opens;
     - **one server of Codex's own:** the interactive interface adds `codex_tui` (its thread and worktree
       tools: `create_thread`, `send_message_to_thread`, `create_worktree` and nine more), offered to the
       model, as Claude adds its IDE's, which nothing turns off: `lane.started` names it beside the set
       (item 6; §2 Known limits);
     - **the rest as Claude's:** Orca refuses `--model` and `--effort` with `--terminal`, and `lane retire`
       closes the terminal steward opened, as above. It clears no `ORCA_*`: the lane's terminal has its own
       alone (C1).
     - **a gate as any lane:** a Codex gate starts as every Codex lane of its backend, on the gate role's set,
       and reviews in its own turn, starting no `codex` of its own, which on Orca would run on the lane's
       home without these flags, and on plain fails in its sandbox (§1; C6, #521).
5. **Tokens are never in config files.**
   - A stdio server is wrapped: `command` is steward's own launcher (`<checkout>/bin/steward`),
     `args = ["secret","run","--env","DOKPLOY_API_KEY=agents/<project>/dokploy-staging","--","npx","-y","@dokploy/mcp"]`,
     run through `/bin/sh -c 'cd / && exec "$@"' sh …` (below), and `env` names the project and the lane (`STEWARD_PROJECT`, `STEWARD_LANE`), which `secret run`
     needs to read as that lane and Codex would not pass on from its own environment. The secret reaches
     only the server process, not the agent and not the transcript. `render` refuses such a server while
     `secrets.agent_prefix` is empty.
   - **A server never runs code from a directory a lane writes.** The agent starts each stdio server outside
     the lane's sandbox (Codex too: its profile does not bind the server), in the agent's own cwd, the
     lane's worktree, where `npx -y @dokploy/mcp` would run a package the lane put in its `node_modules` with
     the server's vault entries. So every stdio server steward renders, for either agent and whether or not
     it reads the vault, starts as `/bin/sh -c 'cd / && exec "$@"' sh <command> …` (`mcp.IN_ROOT`): in `/`,
     which no lane writes and which holds no `package.json` or `node_modules`. Claude's stdio config has no
     `cwd` key, so the wrapper serves both agents rather than Codex's `mcp_servers.<n>.cwd`.
   - An HTTP server uses a header helper, Claude `headersHelper` or Codex `http_headers_helper` (a string in
     codex-cli 0.167.2, which refuses an array or a table there), that runs
     `steward secret header <Header>=<entry>[:field]…` in `/` with the project and lane named, as `secret
     run` is. It reads each value through the broker the owner started (#373), so no lane holds the vault
     password, logs one `secret.read` naming the entries, and prints `{"<Header>": "<value>", …}` on stdout
     alone, at each connection; no value reaches a rendered file, an argument, the log or `steward mcp
     list`. It refuses before any read a name no header takes or one named twice, and after it a value
     holding a line break or a NUL, naming the header, so no header the server never sent rides on one.
     `render` refuses a `header` server only where `secrets.agent_prefix` is empty, as an `env` one. Claude
     runs a `headersHelper` only in a workspace with a persisted trust record (bundle), which a Claude Orca
     lane's worktree gets above.
   - OAuth servers keep their per-machine login, which is machine-local (§6.1).
   - `.mcp.json` `${VAR}` expansion is used only for non-secret values such as URLs and environment names.
   - The plain-text Dokploy key in `~/.codex/config.toml` moves to the agent vault when this ships.
6. **Logging and elevation.**
   - A lane's `lane.started` records `mcp: [names]`, its rendered set, beside its `kind`, the role, so
     `steward lane show` answers what the lane could reach, on either backend, of either agent; a Codex Orca
     lane's also records `agent_mcp: ["codex_tui"]`, the server interactive Codex adds of its own (item 4).
     Connectors are off for every lane (decision 18), so it records none; `root.started` records the root
     session's set and a Codex root's `agent_mcp`. No config hash is recorded: nothing would read it, and the set's
     names are what a reader asks.
   - The MCP set is fixed for the life of a lane. Temporary elevation, such as production read during an
     incident, is an explicit project switch:
     `steward mcp elevate --role investigator --add prod-db-read --reason "<incident>" --until <time>`.
   - Following decision 19, root may grant a read-only production elevation (`access` `read` or `docs`) for
     at most one hour during an incident, logged with its reason. Any elevation that adds `write` or
     `prod-write` needs the owner's explicit OK; the `steward-dispatch` skill encodes both rules.
   - Elevation logs an event and applies only to lanes dispatched while it is active, and those lanes are
     labelled *elevated*. It expires automatically, and `doctor` flags any lane still running after expiry.

**Verified vs assumed:**

| Claim | Status |
| --- | --- |
| Claude scopes local/project/user (local and user in `~/.claude.json`, project in `.mcp.json`); precedence local > project > user > plugin > claude.ai connectors; `${VAR}` / `${VAR:-default}` in command, args, env, url, headers | Verified in docs (code.claude.com/docs/en/mcp) |
| `--mcp-config`, `--strict-mcp-config`, `--settings <file-or-json>`, `--setting-sources`, `--plugin-dir-no-mcp` exist in 2.1.296 | Verified in the installed `claude --help` and binary |
| `disableClaudeAiConnectors` setting and `ENABLE_CLAUDEAI_MCP_SERVERS=false` turn off claude.ai connectors | Verified in docs and in the installed binary's strings; on claude 2.1.322 (2026-11-13, Linux) each drops the connector from a session's MCP list and tools, and neither drops a user-scope server |
| `enabledMcpjsonServers`, `disabledMcpjsonServers`, `enableAllProjectMcpServers`, `allowedMcpServers`, `deniedMcpServers` are accepted in any settings file; `--settings` overrides project and user values for one session | Verified in docs (settings reference); names present in the binary. On claude 2.1.322 (2026-11-13), `--settings` with `allowedMcpServers` naming only the `--mcp-config` server left that server alone in the session: user-scope servers and the claude.ai connector were gone too |
| `headersHelper` for HTTP servers (shell command printing a JSON header object, 10 s limit, not cached) | Verified in docs; present in the binary |
| `--strict-mcp-config` also excludes claude.ai connectors and plugin MCP servers | **Verified** (B3, #387: claude 2.1.322, 2026-11-13, Linux, the owner's login). One `claude -p` session per case listed its MCP servers and `mcp__*` tools. Without the flag: user servers `cloudflare` and `atlassian` plus the connector `claude.ai Claude Docs` (21 tools), with or without an empty `--mcp-config`. With `--strict-mcp-config` and an empty `--mcp-config`: no server and no `mcp__*` tool; with a one-server config, that server alone; with steward's lane flags (`plainargv.launch_args`): none; and a `--plugin-dir` plugin's server, listed without the flag, is gone with it. Not run on a Mac |
| Codex `[mcp_servers.<n>]` keys: command, args, env, env_vars, url, bearer_token_env_var, http_headers, env_http_headers, http_headers_helper, enabled, enabled_tools, disabled_tools, startup_timeout_sec | Verified in docs (learn.chatgpt.com config reference); key names present in the 0.162.1 binary |
| Codex `--profile <name>` layers `$CODEX_HOME/<name>.config.toml` over the user config; legacy `[profiles.*]` tables are no longer read | Verified in the installed `codex --help` and the docs; not used, because it keeps the user config's servers |
| Codex `-c mcp_servers.<n>.enabled=false` disables a server per launch | Verified in docs (that exact example), but only for `[mcp_servers.*]` entries: with all five on this host disabled, `codex mcp list` still showed the plugin server `cloudflare` enabled, and disabling it by name made Codex refuse to start (2026-10-15) |
| `codex exec --ignore-user-config` skips `$CODEX_HOME/config.toml` while auth still uses `CODEX_HOME` | Verified in the installed 0.162.1 `codex exec --help`. On this host a run without it started the config's MCP servers (OAuth refresh errors for `aws-mcp`, `resend`, `bluehost`) and a run with it started none (2026-10-15) |
| A `-c mcp_servers.<n>.command=…` server still starts under `--ignore-user-config` | Verified 2026-10-15 (a stdio server that creates a marker file) |
| Codex 0.167.2's default features `apps` and `plugins` bring in servers past `--ignore-user-config`, and `-c features.apps=false -c features.plugins=false` stops both | **Verified** (fix round 2 of #504, 2026-11-13, Linux): `codex exec` with a lane's flags, a private HOME and CODEX_HOME, a fake ChatGPT login, a local fake Responses API and backend. Without the switches it fetched the installed plugins and opened `/backend-api/ps/mcp` (`initialize`), and offered `list_mcp_resources`, `list_mcp_resource_templates` and `read_mcp_resource`; with `apps` off the apps server and the resource tools were gone but the plugin fetches stayed; with both off, neither. A repo skill naming a stdio server in its `agents/openai.yaml`, mentioned in the prompt, installed and started nothing under `exec` with `skill_mcp_dependency_install` on (the probe's file may not match Codex's format); it is off for what Codex says the feature does, "Install and enable the missing MCP servers in your global config" |
| An agent starts a stdio server in its own cwd, outside the lane's sandbox | **Verified for Codex** by the gate of #504 on d084b13 (a probe server wrote its `pwd`, the worktree, and wrote outside the profile's roots; `npx -y @dokploy/mcp` ran a package planted in `./node_modules`). Claude's stdio schema has `command`, `args` and `env`, no `cwd` (2.1.322 bundle) |
| Claude adds the IDE server only from its interactive interface, and Claude in Chrome's from `--chrome`, `CLAUDE_CODE_ENABLE_CFC` or `claudeInChromeDefaultEnabled`, `--no-chrome` overriding both, outside `--strict-mcp-config` | Read in the claude 2.1.322 bundle (2026-11-13); not run |
| `mcp__<server>` in `--allowedTools` allows every tool of that server and no other's; `allowedMcpServers` takes `{"serverName": "<name>"}` entries | Per the Claude Code docs (permissions; managed MCP settings); not run in B4. B5's live check ran a stdio server by name in a lane |
| A rendered set's servers start under each agent, a `secret run`-wrapped one with its vault entries | **Assumed.** B4's rows check the rendered config, the overrides and the launch flags; nothing ran against a real MCP server, and nothing on a Mac |
| `codex mcp list` accepts `--ignore-user-config` | **No** (0.162.1 rejects it), so the S4 live check uses a marker server instead |
| Codex loads `.codex/config.toml` from the project root down to the cwd, only for trusted projects | Verified in docs |
| Codex's equivalent of `--strict-mcp-config` is `--ignore-user-config` | Only with the default features that add servers off (above) |
| Orca `worker-start --terminal` dispatches into a terminal where steward pre-launched the agent | **Verified for Claude** (B3, #387: a scratch `orca-ide serve` 1.4.256 with its own HOME and data, claude 2.1.322, 2026-11-13, Linux). A terminal ran interactive `claude` with steward's lane flags; Orca named it `agentIdentity: claude`. `worker-start --terminal <it> --worktree path:<repo> --from <coordinator terminal>` reused it, launched no agent, and the running session's next prompt was Orca's worker preamble with the task; its `worker_done` reached the coordinator, and no second claude process started. Item 4 lists what the launch must do. **Verified for Codex** (C1, #512: a scratch `orca-ide serve` 1.4.256 with its own HOME and data, codex-cli 0.167.2 on a private `CODEX_HOME` and a local fake Responses API, 2026-11-14, Linux): interactive `codex` with a lane's flags, at its prompt, was `agentIdentity: codex`; `worker-start --terminal` reused it (`launch.effective.agent: null`, `turnStart: observed`, `prompt.provider: codex`), its next user message was the preamble with the task, and the `worker_done` its shell tool sent reached the coordinator, one codex process in the terminal. macOS not tested |
| `CLAUDE_CODE_AUTO_CONNECT_IDE` set falsy (`0`) keeps the IDE's server out of an interactive session, ahead of `--ide`, `autoConnectIde` and the terminal it runs in | Read in the claude 2.1.322 bundle (B5, 2026-11-13: both places that add the `ide` server ask `_ft`, whose first test is that variable); not run |
| Claude looks for a folder's trust record from the cwd up to its git root only, so a lane's worktree, its own git root, does not take the project root's; Orca writes `projects[<folder>].hasTrustDialogAccepted` for every agent it launches, not for `terminal create` | Read in the claude 2.1.322 bundle (`Wy`, `jy`) and orca-ide 1.4.256's source (`claude-folder-trust-file`); the owner's `~/.claude.json` held a record for each of its 1273 Orca lane worktrees (read-only, 2026-11-13). B5's live check on #505 confirmed it: three steward-launched lanes showed no dialog |
| Claude saves its global config under proper-lockfile's `<file>.lock` directory, as Orca's trust write does, with proper-lockfile's defaults: stale past 10 s of mtime, touched every 5 s, and its save gives up after at most 20.4 s of a held lock | Read in the claude 2.1.322 bundle (`Gi` passes the config's path plus `.lock` as `lockfilePath`) and Orca's source; the defaults and the save's backoff in the claude 2.1.330 bundle (`vo` and the exit-time `Fc` pass no `stale` or `update`; the bundled proper-lockfile's stale is 10 s unless given, its touch every `min(update, stale/2)`; `vo` retries a held lock after 200, 400, 800, 1600, 3200 and 4000 ms, each times 1 to 2, #564); not run against a live session |
| Claude shows its Bypass Permissions warning under `--dangerously-skip-permissions` unless its managed or user settings hold `"skipDangerousModePermissionPrompt": true` or its config `"bypassPermissionsModeAccepted": true` | **Verified** (#572, claude 2.1.346, Linux, 2026-12-12; its app code is Bun bytecode, so only its strings were readable). Run as an Orca lane runs it (`--setting-sources user`), the folder trusted, in a private tmux on a scratch HOME: no settings showed the warning; the key `true` in `~/.claude/settings.json`, or in `$CLAUDE_CONFIG_DIR/settings.json`, reached the prompt, as did the older key `true` in the config, even beside the new key `false`, which Claude then rewrote to `true` in settings.json; the key in `~/.claude` with `CLAUDE_CONFIG_DIR` elsewhere, the string `"true"`, the number `1`, a settings file that is no JSON, or one holding `NaN` showed it. With `CLAUDE_CODE_USE_COWORK_PLUGINS=1` the key in `cowork_settings.json` reached the prompt, in `settings.json` alone it did not, and accepting wrote `cowork_settings.json`. In a private overlay of /etc (a user namespace, Claude unprivileged), the key `true` in `/etc/claude-code/managed-settings.json` or in a `managed-settings.d/*.json` drop-in reached the prompt, another managed key alone did not, and a managed `false` beside a user `true` reached it: the sources combine by OR. A managed file that is no JSON object (`NaN`) made Claude exit at start, naming it. A file holding another field of the wrong type (`"model": 5`, `"permissions": "nope"`) showed the warning (#576's round-1 gate). The key in `--settings` skipped it too, which steward never sets. Round 3 of #576, the same way: with `CLAUDE_CONFIG_DIR` not in NFC (`e` and U+0301), the key in `settings.json` and the older key in `.config.json` counted at its NFC form only (at the form as given, Claude showed the warning, or its onboarding for `.config.json`), and the older key in `.claude.json` at the form as given only (at the NFC form, onboarding). A hidden drop-in, `managed-settings.d/.hidden.json`, showed the warning; a visible one reached the prompt. Settings with the key in UTF-16LE with its BOM, UTF-8 with its BOM, or UTF-8 with an invalid byte in another string reached the prompt; UTF-16LE without a BOM, UTF-16BE with its BOM, or `NaN` showed the warning. A `.claude.json` or `.config.json` holding the older key in UTF-16LE with its BOM stopped Claude at its "Configuration error" dialog; in UTF-8 with its BOM, or with an invalid byte, it reached the prompt, and Claude's save wrote the byte back as U+FFFD. The older key reached the prompt beside a read-only `settings.json` and showed the warning beside one that is unreadable, no JSON or UTF-16LE without a BOM, or in a `~/.claude` no one can search. An unreadable managed file or drop-in, or a drop-in folder or `/etc/claude-code` no one can search, stopped Claude at its "Settings Error" dialog. Run so by #576's round-3 gate, settings holding the key and a value nested 1100 or 100000 deep stopped Claude at its "Settings Warning" dialog (nested more than 64 levels, so ignored); for a managed file nested so, and a managed file, drop-in or folder that is a FIFO, a device, over 64 MiB, a link loop or under a file, that dialog is assumed, not run, as is the "Configuration error" dialog for a config that is no JSON in UTF-8 (as with `NaN` or a trailing comma) An unreadable `.config.json` was still Claude's config, read as empty: Claude showed its onboarding. Round 5 of #576, the same way, with the older key in `.claude.json`: beside a `settings.json` that is empty, or holds only whitespace, a UTF-8 BOM, U+FEFF, U+00A0, VT, FF, U+1680, U+2005, U+2028, U+2029, U+202F, U+205F or U+3000, or FF FE alone or before UTF-16LE spaces or an odd byte, Claude reached the prompt and moved the key into it; beside one holding only U+0085, U+001C, U+200B, U+180E, NUL or an invalid byte, or U+00A0 or VT around `{}`, it showed the warning: a file whose text JavaScript's `trim()` empties is no settings, anything else is parsed untrimmed. FF FE then `{}` and an odd byte reached the prompt too: the odd byte is dropped |
| A `SessionStart` hook (matcher `startup`) in `--settings` runs in an interactive session, past the trust dialog and before the prompt takes input | **Verified** (B5's live check on #505: a scratch Orca 1.4.256, claude 2.1.322, Linux). In each of three lanes the mark appeared about 3 s after `lane.started`, and Orca's preamble was the session's first user message |
| Codex's `http_headers_helper` is a string | Verified with `codex mcp get` under a private `CODEX_HOME` (codex-cli 0.167.2, 2026-11-13): a string is taken, an array or a table refused. That Codex runs it as a shell command, as Claude does `headersHelper`, is assumed |
| Interactive `codex` takes `--ignore-user-config` | **No** (codex-cli 0.167.2 refuses it; only `codex exec` takes it), so a Codex root session runs on a home that holds no user config (C3, #516; item 4) |
| The C1 rows below (#512) ran codex-cli 0.167.2 on Linux, 2026-11-14, in a private tmux or a scratch `orca-ide serve` 1.4.256, each Codex on a private `CODEX_HOME` and HOME with a local fake Responses API that logged each request, and stdio marker servers that record their start; the owner's `~/.codex` was only read (its `config.toml` and plugin list hashed the same before and after) | — |
| Interactive `codex -c 'mcp_servers={}'` starts none of the user config's servers | **No** (C1): the stand-in user config's marker server started, and a tracked `.codex/config.toml`'s too; `-c` tables merge into the config they override |
| `-c mcp_servers.<name>.enabled=false` keeps a server out of interactive `codex` | **Verified** (C1) for a user config's `[mcp_servers]` table and a tracked `.codex/config.toml`'s: neither marker started, and `/mcp` listed both "disabled (0 tools)" |
| `-c mcp_servers.<name>.enabled=false` alone starts `codex` on every login | **No** (#515's live check, then probed in a private tmux on a fake ChatGPT login: unsigned tokens, `chatgpt_base_url` at a local fake answering `wham/accounts/check`, every proxy at a dead port). For a server a tracked `.codex/config.toml` defines, codex 0.167.2 on a ChatGPT login exits at bootstrap, "failed to load workspace requirements: invalid data"; an API-key login starts. With the server's own transport beside it in the same `-c` table (`command="false"` for a stdio server, `url="http://127.0.0.1:9/"` for a `url` one), both logins reached the prompt, steward's other flags given, and the stdio marker never started (it did without the disable). A `command` beside a tracked `url` fails on both: "url is not supported for stdio"; so does one beside a tracked HTTP-only key without a `url` ("bearer_token_env_var is not supported for stdio", the gate's probe on #515), and a `url` beside a tracked `args`, `env`, `env_vars` or `cwd` without a `command` ("args is not supported for streamable_http", `codex mcp list`) |
| A `CODEX_HOME` whose `auth.json` is a symlink to the owner's keeps one login | **Partial** (C1). With a fake stale ChatGPT login and `CODEX_REFRESH_TOKEN_URL_OVERRIDE` at the fake, interactive `codex` refreshed through the link: it locked `<home>/auth.lock` and `<target>.lock`, wrote a temporary file beside the target and renamed it onto the target, so the link stayed a link and the one file held the new refresh token. In the one trace, the token request came before both locks. The owner's own login was not run: its refresh had already failed on its own (HTTP 401, 2026-11-12, in the owner's Codex log), and the linked probe got "Your access token could not be refreshed" and wrote nothing (an owner request: `codex login`) |
| Interactive `codex` shows a trust dialog for a folder its home has no trust record for, and Orca dispatches past it | **Dialog yes, dispatch no** (C1). The dialog showed with and without `--dangerously-bypass-approvals-and-sandbox`; text typed into it was lost and its Enter wrote `trust_level = "trusted"` into that home's `config.toml`; a `trust_level="untrusted"` override showed a second dialog ("Open restricted"). `worker-start --terminal` into it failed at `agent_readiness`, "Agent startup blocked: agent-trust-workspace", typing nothing. `-c 'projects={"<folder>"={trust_level="trusted"}}'` skipped the dialog and wrote no trust record; `-c 'projects."<folder>".trust_level="trusted"'` did not skip it. A fresh home still gets a `config.toml` at the first launch, holding only Codex's `[tui]` keys (`screen_reader_detection_done`, `model_availability_nux`), as the gate on #513 found and its round 2 rechecked |
| A Codex `SessionStart` hook marks the prompt reached, as Claude's does | **No** (C1). A `-c hooks.SessionStart=[…]` hook brought a hook-trust dialog; with `--dangerously-bypass-hook-trust` none, but the hook ran 0.13 s after the first prompt's Enter, not at the idle prompt. Orca reads the prompt itself: `terminal show` named the terminal `agentIdentity: codex` at the prompt and none at the trust dialog |
| A tracked `.codex/config.toml`'s `[mcp_servers]` start under interactive `codex` | **Verified** (C1), once the folder is trusted, which every launch that skips the trust dialog needs, the login-only home's too; only a `-c mcp_servers.<name>.enabled=false` per server kept one out |
| Interactive `codex` adds an MCP server of its own | **Verified** (C1): `codex_tui` (12 tools: `create_thread`, `create_worktree`, `fork_thread`, `get_worktree_creation_status`, `list_archived_threads`, `list_threads`, `list_worktrees`, `read_thread`, `send_message_to_thread`, `set_thread_archived`, `set_thread_title`, `wait_threads`), offered to the model as `mcp__codex_tui`, with `NO_SERVERS_CODEX` on too |
| Interactive `codex` with a `-c` runs on the shared app-server daemon | **No** (C1): it warns "Running without the shared background server: command-line configuration overrides (-c, --enable, --disable, or --search) requires embedded mode", and made no `app-server-control` socket in its home |
| A Codex worker on Orca has only its own terminal's `ORCA_*`, and its shell tool passes them on | **Verified** (C1): the terminal's shell, the codex process, and the command its shell tool ran had the same `ORCA_*`, the lane terminal's (`ORCA_TERMINAL_HANDLE` its own handle, `ORCA_PANE_KEY`, `ORCA_WORKTREE_ID`, `ORCA_AGENT_HOOK_TOKEN` …), none naming the coordinator; the command also had `CODEX_THREAD_ID`, `CODEX_SESSION_ID`, `CODEX_CI=1` and `CODEX_HOME` |
| Codex reads skills from `~/.agents/skills`, links included | **Verified** (C1): links to the checkout's `skills/<name>`, as `install` makes them, and a plain folder were all listed under the root `<HOME>/.agents/skills`; `$CODEX_HOME/skills` is read too, folders and links |
| `$code-review` names a review Codex ships | **No** (C1): it is the owner's skill in `~/.codex/skills/code-review`, with `allow_implicit_invocation: false`, so it is never listed and only a `$code-review` mention loads it. In a private home without it the mention went as plain text; with `<home>/skills/code-review` a symlink to it, the mention loaded its body, under `codex exec --ignore-user-config` too. It reviews a PR by number (`gh pr view` in its `resolve-target.sh`) through `codex exec review`, whose own options are `--base`, `--commit` and `--uncommitted`, no PR number |
| `$monitors` exists in a Codex root on its own flags | **No** (C1): a copy of the owner's `codex-monitors` plugin registered in a private home (which writes `[marketplaces.*]` and `[plugins.*]` into its `config.toml`) listed `codex-monitors:monitors`; with `-c features.plugins=false` it was gone. Neither launch had the daemon socket its helper attaches to (above) |
| `steward watch inbox` runs in a Codex root launched by `steward root --agent codex` | **Partial** (C1, a scratch project on the scratch Orca, its lease taken; the stand-in user config set `danger-full-access` and approval `never`, as the owner's does). The root's argv was steward's own, and Codex first showed its trust dialog for the root. Its shell tool ran the watcher as a background terminal and handed the model `START inbox -` at its 10 s yield; an entry logged later was delivered 0.65 s on (`inbox.delivery`), but the idle root sent no request in 45 s. The `DELIVERY` line came to the model only when a later turn polled the session (`write_stdin`), so no line was lost and none woke the root |
| `codex exec review`, run from a plain Codex gate's shell tool, reviews | **No** (the gate on #513, rechecked in its round 2, codex-cli 0.167.2): under `codex sandbox` with steward's lane profile (`:root` read, the workspace and `/tmp` write, network on) and a `CODEX_HOME` outside every writable root, as the owner's `~/.codex` is to a plain gate, it printed "failed to initialize in-process app-server client: Read-only file system (os error 30)" and sent no request; without the sandbox it ran. On Orca (C2) it would start on the lane's home without the gate's `-c` flags (`NO_SERVERS_CODEX`, the role's set), not run. No Codex gate ran in C1; C6's did (below) |
| A Codex gate, launched as steward launches it, reviews a PR in its own turn and posts its verdict, on each backend | **Verified** (C6, #521, codex-cli 0.167.2, gh 2.103.3, Linux, 2026-11-15): a scratch project with a local bare origin and PR #1 on it, its root's verdict on the head recorded first; HOME, the Codex login (fake ChatGPT tokens) and gh's token scratch ones; a local proxy that terminated TLS for the OpenAI hosts and `api.github.com` with a scratch CA (`CODEX_CA_CERTIFICATE`, `SSL_CERT_FILE`) served a fake ChatGPT backend, a Responses API that scripted the model's commands, and a fake GitHub for the PR. `steward lane start --kind gate --agent codex` started each gate; the script ran the gate skill's Codex steps through Codex's `exec_command`. **Plain:** `codex exec` with the lane profile, `CODEX_HOME` the owner's home; a write to HOME and to the root's `rules/` failed ("Read-only file system"), and the rest ran: `git fetch` in the worktree, the real `gh api` reads of the PR and the issue, the PR's tests, a probe in its `$TMPDIR` (`<root>/local/t/<lane>`), a mutant the tests killed and `git checkout` restored, the verdict review (`POST …/pulls/1/reviews`, `commit_id` the head, `event` `COMMENT`), `steward gate record` (the head held a recorded verdict) and `steward lane done`; the retire found the tree clean. **Orca:** a scratch `orca-ide serve` 1.4.256, the gate started from a coordinator terminal there, on its own home (`auth.json` a link to the owner's) with no sandbox, as Orca's bypass mode runs it; the same steps passed, and `lane done` reached Orca (`lane.done` carries its message id). The plain gate was offered no MCP tool, the Orca one `mcp__codex_tui` alone (`lane.started`: `mcp: []`, `agent_mcp: ["codex_tui"]`). Not run against a real Codex login, a real GitHub PR, a model that chose its own steps, or a Mac |
| Orca's nudge wakes an idle Codex coordinator with no waiter (the native no-waiter loop) | **Verified** (C1): on a worker's `worker_done`, headless orca-ide 1.4.256 typed "You have 1 orchestration message. Run `orca orchestration check --run <run>`." into the idle Codex coordinator, which took it as a new turn; a plain-shell coordinator got nothing typed. A plain-backend root gets no nudge, and nothing else woke an idle Codex root (above) |
| A message the coordinator's own terminal sends to its Run wakes an idle Codex root there | **Verified** (C5's spike, #519: a scratch orca-ide 1.4.256 serve, codex-cli 0.167.2 on a fake API in the root's Orca terminal): `orchestration send --to run:<run> --type status` from a child carrying that terminal's `ORCA_*`, a `setsid` one with no tty too, was nudged ("You have 1 orchestration message …") and the idle root drained it, its payload whole; `merge_ready` was nudged as well; a `heartbeat` was neither nudged nor returned by a later take. One sent while the root was in a turn was nudged as that turn's tool returned |
| Codex loads `$CODEX_HOME/AGENTS.md` whole at each start, which `steward memory export` writes for a Codex root (§6.4) | **Verified** (C7, #524, codex-cli 0.167.2, Linux, 2026-11-15; a private HOME and `CODEX_HOME`, mode 700, a local fake Responses API that logged each request, the provider given by `-c`). `codex exec` in a git repo with an `AGENTS.md` of its own, the home's file 102,405 bytes: the first request's user item was `# AGENTS.md instructions for <cwd>`, then `<INSTRUCTIONS>` holding the home's file whole, its first and last line included (not cut at the 32 KiB `project_doc_max_bytes`, which binds project files only), then `--- project-doc ---` and the repo's file. An `AGENTS.override.md` in the home replaced its `AGENTS.md` whole (steward writes none, and the export refuses a home holding one). Interactive `codex` launched as the root launches (`--dangerously-bypass-approvals-and-sandbox`, `-c features.plugins=false`, the `-c projects` trust override) on a home holding only `AGENTS.md`, in a private tmux: both requests of its first turn carried the file. Not run on a Mac |
| A message Orca nudges for survives the root's agent quitting | **No** (C5's spike): with Codex quit and the terminal's bash at its prompt, Orca still typed its nudge there; bash ran its backticked `orca orchestration check --run <run>` as a command substitution, which took the message (read, its delivery acknowledged) and discarded it ("bash: You: command not found"), and the restarted root never saw it. So a watcher's line is carried by its inbox entry, and the Orca message only wakes |
| `--retry-request` with a UUID of the caller's own makes a send idempotent | **Yes, not relied on** (C5's spike): a first send with a fresh uuid5 went through, and the same again answered the same message id, one message and one nudge. Its help documents it only for reissuing a request Orca reported, so steward's no-double rests on the entry instead |
| `allowedMcpServers` keeps a claude.ai connector the root lists by its name (`claude.ai Google Drive`) | **No** (B5's live check, claude 2.1.322, 2026-11-13): an entry by name, display name or tool prefix printed "blocked by enterprise policy"; `{"serverUrl": "https://*.anthropic.com/*"}` admitted the Claude Docs connector and kept the user's servers out. Read in the bundle: once one entry is a `serverUrl`, every remote server is matched by URL alone. So the root listed each connector by its URL, until #648 dropped the root's allowlist. The live recheck on #505 admitted the one exact URL listed, beside the root's servers, and kept the user's other servers out; a server at a URL of the set under another name came in too |
| A Claude root started by `steward root` loads the root's `.mcp.json` and the owner's user servers, and a lane's flags load neither | **Verified** (#648, claude 2.1.348, Linux, 2026-12-16; a scratch project, HOME and XDG dirs under a temporary directory, `env -i`, no Orca reachable, a stdio probe server as both the root's `.mcp.json` server and a user server, the project servers approved in the user settings). `claude -p --output-format stream-json` with the exact argv `steward root` built listed both servers connected, from the root and from a folder below it. Started from a `src/<repo>` checkout holding its own `.mcp.json`, with every project server approved, `steward root` ran claude at the root, which listed the same two and not the checkout's; the same argv run in the checkout added it. With the root's old flags and with an author lane's (`orcaargv.launch_args`, run in a worktree holding the same `.mcp.json`) it listed none. claude.ai connectors were not shown: they need the owner's login, which no isolated run has. Not run on a Mac |
| A Codex root started by `steward root` gets the owner's user servers and its root's `.codex/config.toml` servers with the set on top, a Codex lane neither, and an unattended restart of it stops at no trust or approval prompt | **Verified** (#649, codex-cli 0.177.4, Linux, 2026-12-16; `env -i`, a scratch HOME, owner Codex home and project, fake `orca`/`orca-ide` that refuse and were never called, a stdio probe server as an owner's user server and as a root `.codex/config.toml` server, and an owner's server named as the set's `dokploy-staging`). `codex mcp list` with `steward root`'s options at the root listed `user-probe`, `project-probe` and the set's `dokploy-staging` (the owner's same-named one left out); with an author lane's options in a worktree whose checkout tracks the same `.codex/config.toml`, only `project-probe`, disabled; with the root options of a8f7955, `project-probe` disabled and no `user-probe`. Typed into a tmux pane as `watch restart` types it, `steward root --again ""` and then `--again <id>` each took the restart prompt straight into the session, which stopped only at the dummy login's 401, and both probes started; no dialog showed, and the owner's home was not written |

## 8. Rules carry-over

Generic rules become skill text: one line, its reason, and the owner's quote where one exists. They are
also seeded as `decision` events with scope `generic`, so the viewer shows them with their dates. The
full classification of all 166 notes is in the memory inventory.

**Superseded rules do not carry over.** The old gate rule that every surviving mutant must be killed by a
pinning test (every arm, bound and specificity level, with a silent arm read as compensation) is replaced
by the test-worth rule below (owner, 2026-10-15). Any memory note or script text that still says it is
imported as a superseded `decision`, never as skill text.

**Test worth (authors and gates).** A test is needed only when all six hold:
1. it protects behaviour that a user, an integration or an owner or security rule depends on, not an
   implementation detail (private structure, call order, free wording); guard tests for owner and security
   rules count. **Absence guards fail this criterion and are deleted** (owner addendum, 2026-10-15): a test
   whose only job is to prove that deleted code, routes, names or features do *not* exist protects no
   behaviour. "That shouldn't exist in the first place honestly, this is a perfect example of a cleanup
   candiate. SOmething that proves a negative as that..." This does not cover architecture and security
   ratchets that bound what new code may do (for example an authorization-in-controller ratchet, a pre-body
   audit, tenant-access mints, contract or OpenAPI checks), which stay;
2. it fails when that behaviour breaks, verified by mutation;
3. no cheaper layer (types, lint, a faster unit test) already catches it: one end-to-end path per user
   journey, with edge cases tested lower down;
4. its catch value outweighs its CPU, flake and upkeep cost;
5. it tests our code, not a mock or the framework;
6. it is deterministic.

"i wouldnt be surprised if so many of our tests are garbage"; "what are the correct rules to judge a test
by if a specific test is even needed?"

**steward-entry / steward-coordinator**
- Sort every need before filing (owner, 2026-11-22): `steward-entry` › Where a need goes.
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
- File the issue, with a milestone, before a fix lane, in the repository whose PR closes it (`steward-entry` ›
  Where a need goes). "Always file an issue first"
- Simplify rather than file: fix or delete, and never file against code with no future. "move towards simplification always."
- A new task is a new dispatch; terminal send only steers a live dispatch. "after worker_done you start new ones, never reuse lanes / workers"
- Before dispatching, check for a LIVE lane on the PR.
- Every author and gate brief carries the project's rule snippets; `steward lane start` appends them and
  gates verify them. "yes adopt this rule now" (the owner, adopting "touch it, move it")
- Brief the property, not the mechanism. Verify a relayed finding before amplifying it.
- Every instruction gets an outcome check with a deadline. "not read and acknowledged, but they actually do what you expect them to do in a reasonable time."
- The coordinator picks each lane's model family and effort by its task, from the skill's table; a gate always
  runs on the latest Opus at high effort. `lane start` refuses a start without both (a Codex lane may have them
  from `project.toml`), and Fable for every lane, with no exception (#890). A Claude lane takes `opus`,
  `sonnet`, `haiku` or a full id of one, and nothing else. "Fable gets a hard block, remove it everywhere",
  "never fable"
- An inbox check is never chained with a push.

**steward-lane**
- Verify the worktree head is the PR head; resolve to the SHA; check PR state before every push.
- Publish immediately. Commits are signed, pushes are never forced, and `--no-verify` is never used.
- Check the inbox at every checkpoint. Send one truthful worker_done. Stop every process you start. Bank
  evidence as you go.
- Revalidate every finding; never report an outcome more definite than what is known.
- Add only tests that meet all six test-worth criteria, and delete tests that fail them in code you touch,
  absence guards included.
- Run only the test files for the code you changed, with at most 2 workers, once per change; never the whole
  suite, a mutation batch or a repeat loop locally. CI runs the full suite; cite its run on your head. A
  check that needs more runs goes in the report as a request. "the host is pegged" (owner rule, relayed
  2026-10-20; today carried as the steward project's `cpu-tests` rule snippet)
- Every PR links an issue; `Closes` only when fully resolved, otherwise `Refs`. "btw every PR needs to have a linked Issue"
- No local paths on GitHub; attach files with `gh --attach`. "never mention files on local disk, if the file doesn't exist, attach the file"
- No AI attribution anywhere, whatever a harness reminder says. "that is a big no no. Never have this! No AI attribution anywhere ever."
- Secrets only through `steward secret run`; never in argv.

**steward-gate**
- A gate is a fresh independent worker running `/code-review high <PR>` (Codex: the same review in its own
  turn) on the exact head, posting its findings and verdict as one pull-request review (GitHub writes are
  paced: one per lane per 60 s).
- Gates verify, not redo. "Why is pr1847-gate lane retesting the same shit the other idiot passed before"
- Gates mutate, not read: delete each fix and name the test that fails. A surviving mutant needs a new
  test only when it changes behaviour under test-worth criterion 1, and the demanded test is the one at the
  cheapest layer that meets all six criteria; when no such test exists (for example, only a costly
  end-to-end test would kill it), the survivor gets a one-line note instead. A detail-level or equivalent
  survivor gets a one-line note in the gate summary, never a pinning test and never a REAL finding.
  Each mutant runs once, on its rows alone, under the lane rule on local test runs; a batch or a loop is a
  request in the verdict, not a local run.
- Fix every new REAL finding at any severity; a pre-existing one (`steward-gate` step 7: the same input fails the same way on the base branch, and the PR neither makes it worse nor relies on it) gets its own issue and PR instead (owner, 2026-12-19). A THEORETICAL finding gets a reply and is resolved. Only the owner defers. "every valid finding from now on, we have no time pressure anymore"
- Reply, then resolve, every thread; recount with pagination before merging. "comment on ALL review threads and always keep them resolved"
- Read a verdict's evidence and the diff, not its severity. "gate it up to the point where you can merge it theoretically. but don't merge even if ready."
- Circuit breaker: after 3 gated heads in a row with changes requested, `lane start --kind gate` refuses until a consolidated audit (an investigate lane on the PR) started after them reports done.
- Never change live behaviour by backfill; new settings default to today's behaviour. "nothing about confirmation should change."
- Record a verdict with `steward gate record` when GitHub refuses the review twice, and, as well as posting the review, on a head that already holds a recorded verdict, since only a later recorded `clean` lifts a recorded `changes-requested`. "migrate back to github for code-review ... and restore the old workflow"

**steward-merge**
- Merge readiness means all of these:
  - the latest gate verdict at the current head is CLEAN;
  - CI green per the latest check run;
  - 0 unresolved threads;
  - up to date or proven disjoint;
  - signed;
  - not a draft.
- Default to no stacks. "what did i tell you about stacks?"
- When one check goes red, cancel the rest of the run, and never rerun a superseded head. "when 1 CI check goes red in a PR you do not finish the workflow to the end ... that PR can never complete anyways"
- Predict overlap from the paths each side changed since the merge base, recompute pinned path lists, and verify that pushed SHAs did not reverse decisions.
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
ever.". The 19 mixed notes split as the memory inventory lists.

Memory defects found (to fix during the switch, not now):
- `state-audit-after-compaction` is unreachable from the index and every hub.
- MEMORY.md is 23.5 KB, over its own limit of about 21 KB.
- The `root-monitor-set` hook still says "arm THREE".
- Several hubs miss notes.

## 9. Migration and rollout

| Phase | What | Exit condition |
| --- | --- | --- |
| 0 | This design; the owner decides §10. | Done 2026-10-15: accepted with the recommended defaults. |
| 1. Core loop | The slices in [`docs/plan/PHASE-1.md`](../plan/PHASE-1.md), smallest useful first: repo skeleton and CI; `doctor` with environment detection; event log, blobs and cache; `lane start/done/ask` on both backends; the inbox, expectations and stall watchers; the first skills (coordinator loop, briefing, gate, merge); the read-only viewer v1. Tests run against fixtures (a fake `orca-ide`, a fake headless agent). Lanes build it in their own worktrees; it is light on RAM. Steward's own state lives in its own root's `state/` from the first slice that writes events. | Tests green; `doctor` passes on an empty project; a steward slice ships through `steward lane start` → gate → merge with its worker_done read by `steward watch inbox`, on each backend. |
| 1b. Portability and safety | The slices in [`docs/plan/PHASE-1B.md`](../plan/PHASE-1B.md): the lease, `handoff` and `resume`, the `secret` group, `steward report`, MCP rendering and `steward launch`, the GitHub watcher, `gate record` (`pregate` is `steward pr ready`, #359), the generic check runner. The FreightClaims check plugins are out of this repository's scope (the owner's rule: never touch FreightClaims), and phase 1b writes no FreightClaims state; where its logs live before its folder change is decided at phase 2, inside a project root, never under `~/.local/share/steward/`. Spikes:<br>• Claude memory through a symlink (answered: linked, #376, and the coordinator's live check found this host's memory resolving through the link into the root; recall on a second machine is phase 4b's)<br>• KeePassXC Secret Service with the existing `secret-tool` attributes (answered by B6, #390: they keep working, given the settings and checks in §6.5)<br>• cache rebuild time on 100k events (answered in phase 1: under 4 s, §3)<br>• `--strict-mcp-config` vs claude.ai connectors (answered by B3, #387: it keeps them out, §7)<br>• Orca dispatch into a pre-launched agent terminal (answered by B3, #387, for Claude: Orca dispatches into it, §7 item 4) | Done 2026-11-12 (#506): every slice merged, B5 last (#505), with tests green and every spike answered. |
| 2. Import | `steward import freightclaims` reads `~/freightclaims` **read-only**. It is idempotent, keyed by source path + hash, and writes `import` events + blobs:<br>• STATE logs → events<br>• RECEIPTS.md → receipts<br>• reports → reports + blobs<br>• ledger/ → gates and findings<br>• expectations → expectations<br>• worker-specs → lane briefs (matched to dispatch ids through Orca)<br>• the email tracker and support files → cases<br>• owner rulings from memory → decisions | The viewer shows the v1.1.0–v1.1.6 receipts identical to the Markdown; 20 events spot-checked. |
| 3. Shadow | Watchers run beside today's monitors.<br>• **No second GitHub poller:** in shadow, `watch github` ingests the existing `gh-snapshot.json` instead of calling GitHub.<br>• The inbox stays with today's monitor (one waiter per run). Steward reads with `--peek` and never ACKs.<br>• STATE.md stays authoritative; `steward now` is compared with the STATE head daily. | One release cycle with no drift that matters to root. |
| 4. Switch | Between releases:<br>• root restarts with the steward skills and takes the lease;<br>• `watch github` takes over polling and `gh_snapshot.py` stops;<br>• `watch inbox` replaces the inbox monitor;<br>• STATE.md gets a frozen pointer line;<br>• bin/ stays untouched for one release as a fallback. | One release shipped with receipts only in steward. |
| 4b. Second machine | Install on a second machine. The KeePassXC vault goes there, and the Syncthing `~/Projects` folder is set up with its `.stignore` (a scratch project only until phase 6). Rehearse `handoff` → `resume` → dispatch → `handoff` back. | Round trip with no lost lane, receipt or secret. |
| 5. Codex parity | The slices in [`docs/plan/PHASE-5.md`](../plan/PHASE-5.md). It runs after phase 1b and before phases 2 to 4 and 4b, which keep their numbers and content: phases 2 to 4 concern only the FreightClaims run, which this repository never touches (the owner's rule), and 4b waits on the owner's Mac (#510). A Codex root on a small project:<br>• skills from `~/.agents/skills`;<br>• watchers on C5's route: `steward root` arms them with `--wake` (§2). Workers clear the `ORCA_*` identity variables they inherit, as the 2026-10-14 test found.<br>• Codex gates, reviewing in their own turn (C6) | Dispatch → gate → merge → receipt on Codex, on steward's own repository and the owner's existing Codex login: steward writes nothing to the owner's Codex config and links skills only into `~/.agents/skills`; Codex itself keeps its own runtime files in its home, as in any run the owner starts. Until phase 2 and the release skill bring receipts, the receipt is the squash's merge record and the lane's logged report.<br>**Met 2026-11-18 (C9, #526):** a Codex root and its Codex lanes on a scratch Orca, on the owner's login, ran #527 from dispatch through two Codex gates to the squash of #528 (`bb698e7`), each step carried by a watcher line on C5's route, with the owner's Codex config unchanged. PHASE-5.md's C9 has the evidence and the limits kept. |
| 6. Folder change | Owner go only; the §5 plan; then the FreightClaims project joins the `~/Projects` sync. | `doctor` is clean in the new tree; memory recall verified on both machines. |
| 7. Second project | Adopt ensombl-auth (decision 12). | No FreightClaims strings needed. |

**Must keep working during the v1.1.5 and v1.1.6 releases:**
- every file and script under `~/freightclaims`;
- the current run and its monitors;
- worker-specs;
- STATE.md as the only current record;
- the single GitHub poller;
- HEAVY slots and dev-stack locks;
- host RAM (building steward runs no heavy suites);
- the gnome-keyring Secret Service, which is never replaced (#447).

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
- *Path-derived identities* (Claude memory, Codex trust, Orca repo path) → the same `~/Projects/...` paths
  on every machine (the home differs on macOS, §6.1), the memory symlink each machine makes, and the explicit
  steps in §5.
- *Version drift in Orca or Codex* → `orca.py` and the four modules of Orca's commands (§2), plus a `doctor`
  contract test (`worker-list`, `check --peek`).
- *Rules lost in the rewrite* → the §8 list is generated from the classification and reviewed by the owner
  before the skills ship.
- *MCP drift* (a new user-global server silently reaching lanes) → strict launch flags for Claude, `--ignore-user-config` for Codex, and a `doctor` diff of the global configs against the catalog.

## 10. Decisions

The owner, 2026-10-15: *"kulmin/steward are right and you decide the rest with start now"*. Questions 1 to 19
each took the recommended default; decisions 2, 3 and 11 restate theirs for the project-root model and the
phase 1 / 1b split. Decisions 20 to 23 come from the owner's feedback the same day, and decision 24 from the
owner's ruling of 2026-10-19.

1. **Name:** `steward` (`steward lane start`, `steward-gate`).
2. **Where the tool lives:** the private repo `kulmin/steward`, checked out at `<root>/src/steward` under its
   own project root (decision 22), wherever that root is (`~/Projects/kulmin/steward` since #646).
3. **Lease arbiter:** a `refs/steward/lease` ref in each project's ops repo, or its primary repo where it
   has no ops repo, taken by CAS as a fast-forward push, never forced (§6.2). Steward's own project keeps its
   lease ref in `kulmin/steward`.
4. **Attachments:** content-addressed blobs, synced, never inside a database.
5. **Project facts:** Claude's auto-memory stays the store, moved into the project tree and symlinked, with
   an export for Codex: `steward memory export`, which a Codex root's start runs, writes the notes into its
   home's `AGENTS.md` (§6.4; C7, #524). Owner rulings are also `decision` events.
6. **Switch timing:** shadow during v1.1.6 and switch at the start of v1.1.7; never mid-release.
7. **Viewer writes:** read-only in v1; an answer form for owner questions in v2.
8. **Import depth:** all text from `~/freightclaims` is imported; its binaries, runtime and archive (8+ GB)
   stay as a read-only archive.
9. **Worktree location:** `<root>/local/worktrees/` on both backends (decision 24); an Orca lane's worktree
   is made by steward and shown in Orca, never placed in Orca's global `~/orca/workspaces` (#61).
10. **Codex monitors:** steward runs a Codex root's watchers itself (C5, #519): `steward root` arms them
    with `--wake`, whose lines reach the root as inbox entries and wake it through Orca's nudge (§2, the
    monitor protocol). No `codex-monitors` plugin, which steward never registers in the owner's Codex home
    and which a root with plugins off lacks. A plain-backend Codex root has no wake (§2 Known limits). The
    native-monitors fork later.
11. **FreightClaims production watchers:** phase 1b builds the generic check runner; porting `prod_watch`
    into it as FreightClaims plugins is out of this repository's scope (the owner's rule: never touch
    FreightClaims) and happens in that project when the owner allows it.
12. **Second project:** ensombl-auth. Steward's own project is the first user, from phase 1.
13. **Customer data dumps:** machine-local (`local/`, never synced), as the dump's MANIFEST says. Each machine
    that needs one fetches it again under the same rules.
14. **Vault unlock:** the password alone, with no key file (the owner, 2026-12-26, #883).
15. **Replacing gnome-keyring** with KeePassXC as the Secret Service provider: no, as the owner decided on
    #447. The OS keyring stays the desktop's own, holds desktop apps' secrets and the vault's unlock password,
    and agents.kdbx is reached only through steward's own agent (§6.5).
16. **Secrets agents may read:** the agent vault starts with the e2e staging login, the Resend admin key and
    the BWS access token only. The owner adds anything else with `secret set`.
17. **MCP catalog's first contents:** `cloudflare`, `resend` and `dokploy` (split into staging and production
    entries, production as `prod-write`). `aws-mcp` is dropped because AWS has been retired, and `bluehost` is
    dropped unless the owner says it is still used.
18. **claude.ai connectors in lanes:** off for every lane. The coordinator (root) session gets every
    connector and server a plain `claude` at the root gets, the role's servers on top, and starts at the root
    whatever the cwd it is called from, so a `src/<repo>` checkout's `.mcp.json` never loads into it (#648).
    Steward approves every project `.mcp.json` server Claude reads at the root itself, the root's own and
    those in any folder above it (`enableAllProjectMcpServers` in the root's `--settings` alone), so no
    restart stops at Claude's dialog for a new one (§7 item 4). A Codex root likewise gets the servers a plain
    `codex` at the root gets, the owner's user servers and those of the root's `.codex/config.toml`, with the
    role's on top (#649).
19. **Production elevation:** root may grant a read-only production elevation for at most one hour during an
    incident, and it is logged. Anything that writes needs the owner's explicit OK.
20. **Orca or not:** steward detects its environment (`steward doctor`: Orca present and reachable, Claude or
    Codex, coordinator or lane) and dispatches through one `DispatchBackend` interface with two
    implementations, Orca and plain. Skills and commands are identical in both modes (§2).
21. **Project rules in briefs:** project rule snippets are appended to every author and gate brief, with
    FreightClaims' "touch it, move it" authorization rule as the first one (§1).
22. **Project root model:** the Orca project is the synced project root where the coordinator runs. It is
    self-contained (every code and reference repo under `src/`), and it is a local, unsynced git repository
    that holds no code: it tracks `project.toml` and `rules/`, has one commit and no remote, so Orca can
    host the coordinator there (owner, 2026-10-17), and the coordinator still never works in it as code.
    Steward registers it in Orca on demand. Each code repo under `src/<repo>` is registered as its own Orca
    repo, only as the source of lane worktrees. The same model applies to FreightClaims when its folder
    hold lifts (§5).
23. **Secrets backend:** the owner asked whether secrets could live in the state database instead, and kept
    KeePassXC (§6.5). The state database is a cache rebuilt from the logs, so it cannot be the store of
    anything; the logs sync and are append-only, so a secret written there could never be removed; the
    standard library has no encryption; and agents read state freely, while secrets must reach them only
    through `steward secret run`.
24. **Runtime data stays in the project root:** the owner, 2026-10-19: *"yes i deleted that folder that is not
    to be steward's home"*. Everything steward keeps for a project lives under `<root>/local/` (§2), never
    in the XDG data, state or cache homes, and steward neither reads `XDG_*` for it nor sets them for its
    lanes (a global override leaks into every tool a lane runs). Data under the old homes is not migrated:
    the cache is rebuilt from the logs and watcher state starts fresh. `steward doctor` reports `local/`, and
    the coordinator's fails on a lane this host launched and has not retired whose worktree is missing.
    Nothing of steward lives outside the root: the host id is at `<root>/local/host-id` (§3), whose old file
    beside the registry is read only to adopt it. The named exceptions are the registry
    (`~/.config/steward/projects.toml`, a machine's index of roots that holds no project data) with the
    `init.lock` beside it that guards it and the `stignore.lock` that guards steward's block (§6.3), whose directory lane starts lock (§2), and the files other tools read where they look for them
    (`~/.local/bin/steward`, the skill links, Claude's memory link, `~/Projects/.stignore`, a user service
    unit, the update's timer, which `steward update off` removes (#902), the alarm's launchd agent and, while `steward alarm on` runs, its test's (#594), the tmux socket `steward-<hash>` in tmux's directory of a lane started before #449, §2), and the one
    record steward writes into another tool's own file: a Claude Orca lane's worktree marked trusted in
    Claude's config, as Orca marks the folder of every agent it launches (§7 item 4). The owner's Codex home
    (`~/.codex`, or `$CODEX_HOME`) gets no such record (the coordinator's ruling for phase 5, #510): steward
    writes nothing to the owner's Codex config (`config.toml`, plugins, marketplaces), so it registers no
    Codex plugin marketplace or plugin, and links skills only into `~/.agents/skills`, outside that home.
    Codex itself keeps its own runtime files in its home (session rollouts, its state and log databases,
    `skills/.system`), as in any run the owner starts, the lanes and gates steward launches there included.
    Heavy runs keep to the roots too; where dev-stack locks live is open (§2).

Side findings for the owner (no action taken):
- `~/.codex/config.toml` stores a Dokploy API key in plain text, and every Codex lane inherits that
  server, gate lanes included. The value was not copied into any report, and it is a candidate for the
  agent vault.
- The tooling has six worker-list parsers that disagree and three or four gate/CI classifiers that
  diverge, which explains past disagreements over whether a gate was present.
- `pr-check-watch` polls GitHub every 15 s per PR, outside the single-poller budget.
