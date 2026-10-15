# Phase 1: the core loop

Phase 1 builds the smallest steward that can run its own development: a coordinator dispatches a lane, the
lane reports back, watchers notice what happened, and the owner can see it in a browser. The design is
[`docs/design/DESIGN.md`](../design/DESIGN.md); this file is the build order. The lease, handoff and resume,
secrets, MCP rendering, the GitHub watcher and the check runner follow in phase 1b (DESIGN §9).

**How every slice is built.** Each slice has one issue in the `phase-1` milestone and ships as one PR that
`Closes` it. An author lane writes it, a fresh gate lane runs `/code-review high <PR> --comment` on the exact
head, and the coordinator merges once the gate is clean and CI is green. Lanes are dispatched by hand
through Orca until S6 has merged, because before then nothing delivers a plain lane's worker_done to the
coordinator; from S7 on they are dispatched with `steward lane start` and read with `steward watch inbox`.
Until the GitHub watcher lands (phase 1b), the coordinator reads PR, CI and gate state with one `gh` read per
wake for the PRs it owns, never a per-PR polling loop, so there is still one GitHub poller.

**Conventions for all slices:**
- Python 3.11 or later, **standard library only at runtime**. `ruff` and `pytest` are development tools only.
- Layout: the package in `steward/`, the launcher in `bin/steward`, tests in `tests/`, skills in `skills/`,
  and `install` at the repo root.
- Tests never touch the real home directory, network, Orca or GitHub. Fixtures point `HOME`, `XDG_*` and
  `STEWARD_*` at temporary directories and put fakes (`orca-ide`, `claude`, `codex`) first on `PATH`.
- Time is injectable (`STEWARD_CLOCK` in tests), so stall and overdue logic is tested without sleeping.
- Tests meet the test-worth rule (DESIGN §8): each listed test protects behaviour a user, an integration or
  an owner rule depends on. A lane adds no test that fails the six criteria, and a gate asks for a new test
  only when a surviving mutant changes such behaviour and a test at the cheapest layer meets all six.
  Absence guards (a test whose only job is to prove that deleted code, names or features do not exist) fail
  criterion 1 and are never added; ratchets that bound what new code may do, such as the stdlib-only test,
  the "no bare `orca`" test and the skills' forbidden-term lint, are not absence guards and stay.
- Every change to a command updates its `--help` text and, when behaviour differs from DESIGN.md, the design.

| Slice | Delivers | Depends on | Issue |
| --- | --- | --- | --- |
| [S1](#s1-repo-skeleton-and-ci) | Repo skeleton, `install`, CI | — | #1 |
| [S2](#s2-project-config-and-doctor) | `steward init`, project resolution, `steward doctor` with environment detection | S1 | #2 |
| [S3](#s3-event-log-blob-store-and-cache) | Per-host per-day event log, blob store, SQLite cache and rebuild | S2 | #3 |
| [S4](#s4-lanes-on-the-plain-backend) | `DispatchBackend`, `steward lane …` on the plain backend, rule snippets in briefs | S3 | #4 |
| [S5](#s5-lanes-on-the-orca-backend) | The Orca backend behind the same interface | S4 | #5 |
| [S6](#s6-watchers-and-steward-now) | `steward watch inbox\|expectations\|lanes`, `steward expect`, `steward now` | S4, S5 | #6 |
| [S7](#s7-first-skills) | Skills: entry, coordinator loop, dispatch and briefing, lane contract, gate, merge | S6 | #7 |
| [S8](#s8-viewer-v1-read-only) | `steward view`: Now, Lanes, Log, Monitors, read-only | S6 | #8 |

S7 and S8 can run in parallel once S6 has merged.

**Phase 1 is done when:** CI is green on `main`; `steward doctor` passes on an empty project; and one
steward slice has shipped end to end through steward on each backend (`steward lane start` → worker_done
read by `steward watch inbox` → gate → merge), visible in `steward view`.

---

## S1. Repo skeleton and CI

**Goal:** a stdlib-only Python CLI that installs with one command and is checked by one fast CI job.

**Scope:**
- `pyproject.toml`: `requires-python = ">=3.11"`, `dependencies = []`, and the ruff and pytest configuration.
- `steward/__init__.py` (version), `steward/__main__.py`, and `steward/cli.py`: an argparse entry point with
  a subcommand registry, `--version` and the global `--project`.
- `bin/steward`: a launcher that resolves its own symlink and runs the package from the checkout.
- `install`: idempotent, links `~/.local/bin/steward`. Later slices add their steps to it. Registering the
  Codex plugin marketplace (DESIGN §2, install step 3) waits for the phase that ships a Codex plugin;
  phase 1's `install` prints that it skipped the step.
- `.github/workflows/ci.yml`: **one job** on Python 3.11 running `ruff check`, `ruff format --check` and
  `pytest` (the owner wants fewer, faster CI jobs).
- `.gitignore` additions: `.pytest_cache/`, `.ruff_cache/`.

**Acceptance criteria:**
- `steward --version` prints the version; `steward --help` lists the subcommands; an unknown subcommand
  exits 2 with usage on stderr.
- Running `./install` twice leaves one correct symlink and exits 0 both times. It refuses, without
  changing anything, when the target exists and is not a symlink.
- No runtime dependency outside the standard library.
- CI is green on the PR and finishes in under 2 minutes.

**Tests:** `test_cli.py` (version, help, exit codes, through `bin/steward` as a subprocess);
`test_install.py` (temporary `HOME`, run twice, refusal on a conflicting file); `test_stdlib_only.py` (parses
every module's imports and fails on any name outside `sys.stdlib_module_names` and `steward`).

## S2. Project config and doctor

**Goal:** steward knows which project it is in and what environment it runs in (DESIGN §2, decision 20).

**Scope:**
- `project.toml` loading with `tomllib` and validation: repos (slug, role, `orca_repo`, default branch,
  setup), `dispatch.backend`, the plain backend's agent arguments, `[rules]` per lane kind, the default
  `due` per lane kind, the owner's time zone.
- `~/.config/steward/projects.toml` and the resolution order of DESIGN §2 (`--project`,
  `$STEWARD_PROJECT`, walking up to `project.toml`, git remote lookup).
- `steward init [<dir>]`: writes a `project.toml` skeleton, `state/log/`, `state/blobs/` and `rules/`, and
  registers the project; on a directory that already has a `project.toml` it only registers it. It refuses
  inside a git working tree, because a project root is never a repo (decision 22), and it refuses to write a
  skeleton inside a Syncthing folder (a `.stfolder` marker in the directory or an ancestor), so a machine
  waiting for its first sync never creates a competing `project.toml` (DESIGN §2, install step 5). `install` gains the
  `steward init ~/Projects/steward` and `steward doctor --project ~/Projects/steward` steps, so a fresh
  clone passes `doctor`. Running `./install` on this host waits for the `.stfolder` item in Later, because
  `init` refuses there today; the acceptance below uses a fresh `HOME` and does not depend on it.
- `steward doctor [--json]` with environment detection:
  - Orca: CLI found (`$ORCA_CLI_COMMAND`, else `orca-ide`; never bare `orca`), reachable (a read-only
    `worker-list` with a 5 s timeout), running in an Orca terminal (`ORCA_TERMINAL_HANDLE`, `ORCA_PANE_KEY`);
  - agent: Claude Code, Codex or none;
  - role: lane (`$STEWARD_LANE`; S4 adds matching against lane records), coordinator (cwd at or below the
    project root, not a lane) or unknown;
  - backend: the one `auto` would choose, and why;
  - basics: Python version, `git`, project resolution and how it resolved.
  Each check prints `OK`, `WARN` or `FAIL`; the exit code is 1 only when a check fails.

**Acceptance criteria:**
- `steward init` in an empty non-git directory creates the layout and registers it; a second run changes
  nothing; inside a git working tree it refuses with exit 1; in a directory under a `.stfolder` marker with
  no `project.toml` it refuses with exit 1 and writes nothing.
- Each resolution source works alone, and the precedence holds when several are present.
- `doctor --json` has the keys `orca.cli`, `orca.reachable`, `orca.in_terminal`, `agent`, `role`, and
  `backend.chosen`/`backend.reason`.
- With `ORCA_*` variables set but no `STEWARD_LANE` and the cwd at the project root or in `src/<repo>`, the
  role is `coordinator`, so inherited Orca variables never make a lane.
- A hanging Orca CLI makes `doctor` report `orca.reachable = false` within the timeout, not hang.
- `doctor` passes on a freshly initialised project, and `./install` on a fresh `HOME` ends with a passing
  `doctor`.

**Tests:** a fake `orca-ide` that answers, fails, or hangs; environment matrices for agent and role
detection; temporary projects for init and resolution. A test asserts that no code path invokes `orca`.

## S3. Event log, blob store and cache

**Goal:** the state model of DESIGN §3: append-only per-host per-day JSONL logs as the truth, and a
disposable SQLite cache.

**Scope:**
- Events: schema v1 (`v`, `id` ULID, `ts` UTC, `hlc`, `host`, `epoch` = 0 until the lease exists, `actor`,
  `kind`, `subject`, `data`), appended under `flock` to `state/log/<host-id>/<YYYY-MM-DD>.jsonl`. The host id
  is generated once into `~/.config/steward/host-id`. Large fields move to blobs so lines stay under 4 KB.
- A hybrid logical clock that never goes below the highest value seen in the logs.
- Blobs: `state/blobs/<sha[:2]>/<sha256>`, written through a temporary file and a rename.
- A secret scrubber on every write path: a write containing a secret-shaped string (a private key header or
  a known token prefix) is refused, and the error names the pattern, never the value.
- The cache at `~/.cache/steward/<project-id>.db`: incremental ingest by byte offset per file; a full rebuild
  when the schema version changes, a file shrank, or on `steward cache rebuild`. Phase 1 tables: `events`,
  `lanes`, `expectations`, `monitors`, `pins`, plus FTS5 `search` when the SQLite build has it.
- Commands: `steward log [--kind --subject --host --actor --since] [--json]`, `steward note <text>`,
  `steward cache rebuild`, `steward blob put|cat`.

**Acceptance criteria:**
- 8 processes appending 200 events each produce 1,600 valid lines with nothing interleaved.
- A last line without a newline is skipped by readers and ingested once it is complete.
- An appender that finds an unterminated last line while holding the lock (its writer died) moves the
  fragment to a blob, truncates the file to the last newline and writes a `log.fragment` event before its
  own; the cache treats the shrink as a rebuild. Test: partial line, then a new event, then rebuild.
- The same blob written from two hosts yields one file with identical bytes.
- Events sort by (hlc, host, id). A host whose wall clock is an hour behind still orders its new events
  after the events it has already read.
- An incremental refresh parses only the new bytes; deleting the cache rebuilds to identical query results.
- Unknown event kinds are kept in `events` and ignored by the projections.
- The rebuild time for 100,000 synthetic events is measured by a benchmark marked `slow` (not run in CI),
  and the number is recorded in the PR.

**Tests:** concurrency with `multiprocessing`, partial-line and shrink cases, two fake host directories, a
skewed injected clock, scrubber positives and negatives, rebuild equivalence, and the slow benchmark.

## S4. Lanes on the plain backend

**Goal:** dispatch and talk to lanes without Orca, through the interface the Orca backend will share
(DESIGN §2, decisions 20 and 21).

**Scope:**
- `DispatchBackend` with `start`, `send`, `inbox`, `ack`, `report`, `ask`, `reply`, `alive` and `stop`, and
  the plain implementation:
  - the lane id: `lane start` makes `lane_<ulid>` first, before any worktree, on both backends (DESIGN §2),
    and every event of the lane, refusals included, names it;
  - the worktree: `git worktree add ~/.local/share/steward/worktrees/<project>/<lane>`. The checkout step is
    backend-independent (DESIGN §2), so S5 reuses it: a gate (`--kind gate --pr N --head <sha>`; a gate
    without both refuses) fetches `refs/pull/N/head`, refuses when it is not `<sha>`, and checks out exactly
    that SHA; an author with `--pr N` (a fix round after a gate) checks out that PR's head branch, so its
    signed pushes update the same PR without forcing (when a kept worktree still holds that branch, the
    start refuses and names that worktree); any other author fetches the remote's default branch
    (or `--base <ref>`) and puts the worktree on a new `<branch>` at the fetched SHA, never at the local
    checkout's branch: plain with `git worktree add -b <branch> <path> <sha>`, Orca (S5) with
    `git checkout -b <branch> <sha>` inside the worktree it already created; both refuse an existing
    `<branch>`, never resetting it;
  - setup, also backend-independent: the repo's `setup` command runs in the new worktree before the agent
    starts, with the agent's scrubbed environment (no `ORCA_*`). A failure refuses the start, writes
    `lane.setup_failed` with the output as a blob, and removes the worktree;
  - the agent, with the narrowest permissions that still run headless: `claude -p --permission-mode dontAsk
    --allowedTools <the lane kind's list> --session-id <uuid> --mcp-config <worktree>/.steward/mcp.json
    --strict-mcp-config --settings '{"disableClaudeAiConnectors":true}'` or `codex exec --json
    --ignore-user-config -m <model> -c model_reasoning_effort=<effort> -s workspace-write --add-dir
    <project>/state --add-dir ~/.cache/steward --add-dir <repo git dir>
    -c sandbox_workspace_write.network_access=true` (`--ignore-user-config` skips `~/.codex/config.toml`,
    so neither its `[mcp_servers.*]` nor the MCP servers of the plugins it enables reach the lane; auth still
    comes from `CODEX_HOME`), with the brief on stdin, so the lane can run steward, git, the tests
    and `git push` unattended. `dontAsk` denies any tool outside the list instead of prompting; the default
    list (`Bash Read Edit Write Glob Grep`) lives in `project.toml` per lane kind. `lane start` generates the
    per-role MCP config (`.steward/` goes into `.git/info/exclude`); in phase 1 it is empty for every role,
    and §7's renderer fills it in phase 1b without changing the flags (for Codex as `-c mcp_servers.…`
    overrides). The arguments are defaults that `project.toml` may override. `--agent` defaults to
    `dispatch.agent` in `project.toml` (default `claude`), never to the agent the coordinator runs in;
  - the process: `steward lane supervise <lane>` (internal) runs the agent, in a tmux session
    `steward-<lane>` when tmux exists, else as a background process; either way it tees the agent's stdout to
    `<lane>.log` next to the worktree. Steward records the supervisor's PID with its start time and checks
    both before every liveness check or signal, so a reused PID is never taken for the lane.
    `STEWARD_PROJECT` and `STEWARD_LANE` are passed to tmux with `-e`. Because
    `-e` can only add variables and a new tmux session inherits the tmux server's global environment
    (which holds `ORCA_*` when the first lane was started from an Orca terminal), the agent command itself
    is wrapped in `env -u <name> …` for every `ORCA_*` name in steward's and the tmux server's environment;
  - the messages: events in steward's log;
  - the session: the supervisor writes `lane.session` with Claude's `--session-id` at launch, or with the
    `thread.started` id it reads from Codex's `--json` output on the tee, which `lane.started` cannot carry;
  - late replies and messages (DESIGN §2): when the agent exits, the supervisor takes the lane's lock and
    either relaunches it resumed in its session (`claude -p --resume <id>` with the launch flags minus
    `--session-id`, which claude refuses with `--resume`, or `codex exec <launch flags> resume <id> -`, with
    the flags before `resume`, which accepts no `-s` or `--add-dir`; DESIGN §2) with every unread
    `lane.reply` and `lane.message` on stdin, writing `lane.resumed`, or writes
    `lane.exited`. `lane reply` and `lane send` take the same lock and, after `lane.exited`, start a new
    supervisor that relaunches the lane the same way. A message is read once `lane ask`, `lane check` or a
    relaunch delivered it.
- Coordinator commands: `steward lane start --kind author|gate|accept|investigate --repo <name>
  [--issue N] [--pr N] [--head <sha>] [--base <ref>] [--due <duration>] [--agent claude|codex] [--model M]
  --spec -` (`--pr` and `--head` are required with `--kind gate`), `lane list|show`, `lane send`, `lane reply`, `lane retire`.
- Lane commands, run from inside the lane: `steward lane done --outcome succeeded|failed --body …`,
  `lane ask --question … [--options …] [--wait <s>]`, `lane ask --resume <id> [--wait <s>]`,
  `lane heartbeat --phase …`, `lane escalate`, `lane check`. `lane ask` prints the ask id first, flushed,
  then waits; the default `--wait` is per agent (90 s for Claude Code, 5 s for Codex, DESIGN §2).
- The brief, in the one order of DESIGN §1 and §2: the project preamble, an interim lane contract (replaced
  by the `steward-lane` skill in S7), the brief, and then the rule snippets listed for the lane kind in
  `project.toml`, appended verbatim in order. Each snippet is stored as a blob, and its `blob:<sha>` ref is
  recorded on `lane.started`.
- `lane start` also opens the default expectation "worker_done by due" for the lane id once the agent is
  launched, where due is `--due` or else the lane kind's default from `project.toml`.
- `lanes.status` gains `stopped`: `lane retire` stopped the agent but kept a dirty or unpushed worktree.
- Until S5 lands, an `auto` choice of Orca refuses with a message naming `dispatch.backend = "plain"`.
- `doctor` learns to recognise a lane by its recorded worktree.

**Acceptance criteria:**
- With a fake `claude` that runs `steward lane heartbeat`, `steward lane ask` and `steward lane done`, one
  round trip writes `lane.started`, `lane.heartbeat`, `lane.ask`, `lane.reply` and `lane.done` in order, and
  the lane's status moves through starting, running, asked and done.
- The agent receives exactly the preamble, contract, brief and the snippets for its kind, in that order.
  A missing snippet refuses the start before any worktree, process or event exists.
- `lane ask` prints the ask id before it waits, so a fake agent killed during the wait still has it; it
  prints the reply when one arrives within `--wait`, and otherwise exits 3. `lane ask --resume <id>` or
  `lane check` returns the reply once it lands, without writing a second `lane.ask`. The default `--wait`
  differs for `--agent claude` and `--agent codex`.
- A fake agent that exits after `lane ask` exits 3 is relaunched by `lane reply` with its session id from
  `lane.session` and the reply on stdin; the log has one `lane.ask`, then `lane.exited`, `lane.reply` and
  `lane.resumed`. The same holds for both orders at the boundary: a `lane reply` written while the fake
  agent is still exiting is delivered by the supervisor's relaunch, and `lane send` to an exited lane
  relaunches it with the message on stdin. A fake `codex` that prints `thread.started` on the tmux path is
  resumed with that thread id. The fakes' recorded relaunch arguments are compared in full with the
  launch arguments: the `claude` relaunch equals the launch arguments minus `--session-id <uuid>` plus
  `--resume <id>`, and the `codex` relaunch equals the launch arguments followed by `resume <id> -`, with
  nothing after it.
- A failing `setup` refuses the start and leaves no worktree or process, and its `lane.setup_failed` names
  the lane id; a gate whose PR head is not `--head` refuses, and so does a gate without `--head`; an author
  without `--pr` branches from the remote's default branch even when the source checkout is stale and on
  another branch; an author started with `--pr N` is on that PR's head branch and its push is a
  fast-forward of it; an author without `--pr` whose `<branch>` already exists with a local-only commit
  refuses, and the branch still holds that commit. The agent's environment has no `ORCA_*` variable on
  both launch paths, including when the fixture starts the tmux server with `ORCA_*` set.
- The fake agent's recorded arguments show `--strict-mcp-config` with the generated (empty) MCP config and
  `--permission-mode dontAsk`, never `bypassPermissions`; the fake `codex` gets `--ignore-user-config`
  and no `-c mcp_servers` override in phase 1.
- Without `--agent`, the lane uses `dispatch.agent`, also when `doctor` detects no agent.
- A recorded PID whose start time differs from the live process's is treated as gone and never signalled.
- The expectation's due time comes from `--due` or the kind's default, checked with `STEWARD_CLOCK`.
- Both launch paths work: tmux, and background when tmux is not on `PATH`.
- `lane retire` first stops the agent (so nothing can write after the check), then refuses a dirty worktree
  or one with unpushed commits, keeping the worktree and writing `lane.stopped` (status `stopped`, with the
  reason); otherwise it removes the worktree and writes `lane.retired`.
- Lane commands need no flags inside the worktree: the project and lane resolve from the environment.

- One live smoke test per agent, run by hand and recorded in the PR: a real `claude -p` and a real `codex exec`
  lane heartbeats, commits, pushes and reports done with the default arguments, which proves `dontAsk` with
  the default tool list still runs headless. The Codex run uses a temporary `CODEX_HOME` holding the real
  `auth.json` and a `config.toml` that declares a stdio MCP server whose command creates a marker file; the
  marker never appears. Plugins are enabled in that same file, so skipping it also drops their servers
  (verified on the real config, DESIGN §7). `codex mcp list` rejects `--ignore-user-config`, so it cannot
  show this.

**Tests:** a temporary repo with a bare remote as `origin` (with a `refs/pull/N/head` ref for gates and a PR
head branch for fix rounds); the fake agent script; a `touch-it-move-it` snippet (the DESIGN §1 example) as
the rule fixture, a project-rule fixture that lives only in the tests and never in a skill; the tmux path
is skipped only when tmux is missing; refusal cases for snippets, setup,
gate heads and retirement.

## S5. Lanes on the Orca backend

**Goal:** the same lane commands through Orca, with the owner's current setup as the main path.

**Scope:**
- One Orca wrapper module, the only code that runs the Orca CLI (`$ORCA_CLI_COMMAND`, else `orca-ide`).
- The Orca `DispatchBackend`: task creation; the worktree made first with `orca-ide worktree create --repo
  name:<orca_repo> --setup skip` (no agent), then S4's backend-independent checkout and setup run in it
  (the exact-head gate checkout of `refs/pull/N/head` with its refusal, the PR head branch for an author
  `--pr N` fix round, a new author branch put on the fetched base with `git checkout -b <branch> <sha>`
  inside the created worktree (refusing an existing `<branch>`), and the repo's `setup` with
  `lane.setup_failed` and removal on failure), and only then `worker-start --task <id> --worktree path:<p>`
  dispatches the agent into it; send, check and ACK;
  `worker_done`, `ask`, `heartbeat` and `escalation` messages carrying both task id and dispatch id; reply;
  liveness from the worker list. The lane keeps the steward lane id made before the worktree (S4); the task
  id and dispatch id that `worker-start` returns are recorded on `lane.dispatched`, and incoming messages map
  back to the lane by them. Orca lanes keep today's inherited MCP set until §7's launch path lands in phase
  1b (a known limit, DESIGN §2).
- Every Orca message a lane sends or the coordinator reads is also written as the same steward event as
  under the plain backend, so the log and the viewer do not depend on the backend.
- `auto` selection: Orca when the coordinator runs in an Orca terminal; an unreachable Orca makes
  `lane start` refuse with the reason, never fall back to plain.
- `lane retire` and `stop` through Orca, in S4's order: the worker is stopped first, then the same
  refusals as S4 (a dirty worktree, unpushed commits) keep the worktree; otherwise it is removed through
  Orca and `lane.retired` is written, so a lane is retired in the same turn as its worker_done.
- A `doctor` contract check that parses real `worker-list` and `check` output.
- The exact commands, flags and JSON shapes come from the installed `orca-ide --help` and real output,
  recorded as fixtures that the fake `orca-ide` replays.

**Acceptance criteria:**
- The S4 round-trip scenario passes against the fake `orca-ide`, and steward's event sequence matches S4's
  except for backend fields, plus `lane.dispatched` after `worker-start` returns.
- The fake records every invocation: none uses bare `orca`, and every lane message carries both ids.
- An Orca gate refused before `worker-start` (head mismatch or failed setup) still has its refusal event
  under its lane id; a dispatched lane's `lane.dispatched` carries the task id and dispatch id, and
  `lane show` and `lane retire` accept either the lane id or the dispatch id.
- An Orca gate started with `--pr N --head <sha>` refuses, before any `worker-start`, when the fixture's
  `refs/pull/N/head` is not `<sha>`, and otherwise dispatches into a worktree whose HEAD is exactly `<sha>`;
  an author `--pr N` lane is on the PR's head branch; an author without `--pr` is on its new branch at the
  remote default branch's fetched SHA, not on Orca's branch, even when the source checkout is stale and on
  another branch; an author without `--pr` whose `<branch>` already exists with a local-only commit
  refuses before any `worker-start`, and the branch still holds that commit; a failing `setup` refuses
  before any `worker-start` and the worktree is removed. The fake `orca-ide` records the order:
  `worktree create`, then `worker-start --worktree path:<p>`.
- `doctor` explains the backend choice in each case of the matrix (Orca terminal or not, Orca reachable or
  not, `dispatch.backend` forced), and `lane start` refuses when the chosen backend is unreachable.
- `lane retire` on an Orca lane stops the worker first, then refuses a dirty or unpushed worktree and keeps
  it, and otherwise removes the worktree and writes `lane.retired`; the fake `orca-ide` records both calls
  in that order.
- When the recorded output shape changes, the contract check fails with a message naming the field.
- One live smoke test, run by hand and recorded in the PR: a trivial investigate lane started with
  `steward lane start` in the steward project returns its worker_done.

**Tests:** fixture replay through the fake `orca-ide`, backend selection, the contract check against good
and broken fixtures.

## S6. Watchers and steward now

**Goal:** the coordinator learns about lane events, missed deadlines and stalls without polling by hand
(DESIGN §2 monitor protocol).

**Scope:**
- A watcher framework: `START <watcher> <cursor>` first, then one flushed `<TAG> <subject> <text>` line
  per change, edge-triggered; a cursor and heartbeat in a machine-local monitor file outside the disposable
  cache (DESIGN §2), which the cache's `monitors` table reads, so a re-armed watcher resumes where it
  stopped even after `steward cache rebuild`; every emitted line is also an event. Delivery is at-least-once: each line's
  subject is a stable id, and `inbox drain --ack <delivery>` and the coordinator skip an id they have already
  handled.
- `steward watch inbox`: lane messages on either backend as `DELIVERY` lines, with
  `steward inbox drain [--ack <delivery>]`: the coordinator drains, processes, then ACKs the delivery ids it
  processed, never all, so a delivery that arrives between the drain and the ACK stays unacknowledged. This is the phase 1 exception in DESIGN §2: until the lease lands (phase
  1b), the watcher runs without it, and refuses when another inbox watcher for the project runs on this
  host (a lock) or the log shows an unstopped one on another host.
- `steward expect add|close|list` and `steward watch expectations`: `OVERDUE` once when an expectation
  passes its due time, and `MET` when its check command succeeds or its lane reports done.
- `steward watch lanes`: `STALL` when a running lane has no heartbeat or phase change within the threshold,
  `DEAD` when a `starting` or `running` lane's process or Orca worker is gone, and `UNPUSHED` for commits
  older than the threshold that were never pushed. A plain lane in `asked` (or `parked`, `stopped`) with no
  process is waiting, not dead, and gets neither `DEAD` nor `STALL`. On every tick it also relaunches any
  plain lane with no supervisor and an unread reply or message (DESIGN §2), so a killed supervisor loses
  nothing.
- `steward now`: live lanes with kind, PR, age and last phase; lanes waiting for a reply; stopped lanes with
  the reason their worktree was kept; open lane questions; overdue expectations;
  watchers and their last beat; pins. `steward pin|unpin`.

**Acceptance criteria:**
- Every watcher's first line is `START …`, and each later line is readable immediately through a pipe.
- An unchanged state prints nothing on later ticks.
- Killing and re-arming a watcher never loses a line, and repeats at most the line in flight, with the same
  id.
- `watch inbox` delivers the same lines for the S4 and S5 round trips.
- An overdue expectation prints `OVERDUE` once; after `expect close` it prints nothing more.
- A lane with no heartbeat for the threshold prints `STALL` once; a killed lane process prints `DEAD`. A
  plain lane whose agent exited after `lane ask` exits 3 prints neither, and is relaunched once its reply
  lands, also when its supervisor was killed.
- A delivery arriving between `inbox drain` and `--ack <delivery>` of an earlier one is drained again.
- `steward now` from a freshly rebuilt cache matches `steward now` before the rebuild, watchers' last
  beats included, and a watcher re-armed after the rebuild resumes from its cursor.

**Tests:** watchers as subprocesses read line by line with timeouts, the injected clock, short tick
intervals, kill and re-arm.

## S7. First skills

**Goal:** the skills a coordinator and its lanes need to run phase 1 with steward (DESIGN §1 and §8).

**Scope:**
- `skills/steward` (entry point and owner-rules digest), `steward-coordinator` (the loop: arm the watchers,
  wake → drain → process → ACK → end turn, `doctor` on every wake, `steward now` after compaction, retire
  in the same turn, one `gh` read per wake until the GitHub watcher lands), `steward-dispatch` (briefing:
  issue first, check for a live lane, brief the property, an outcome check per instruction, model choice,
  production elevation per decision 19, rule snippets described only as the generic mechanism, "follow the
  project rules appended to your brief", with no project's rule as an example (the worked example stays in
  DESIGN §1 and the S4 test fixture), the brief template), `steward-lane` (the worker contract, which replaces S4's interim text, including the six
  test-worth criteria for every test an author adds or touches), `steward-gate` (a fresh independent worker,
  `/code-review high <PR> --comment` on the exact head, Codex `$code-review`, mutation that asks for a new
  test only when a surviving mutant changes behaviour that matters and notes detail-level or equivalent
  survivors in one line, REAL vs THEORETICAL, reply and resolve every thread, the circuit breaker) and
  `steward-merge` (the merge-readiness list, squash with `--match-head-commit`, no stacks, cancel red runs).
- The generic rule text of DESIGN §8 for these skills, each rule with its reason and the owner's quote.
- Codex differences only in paragraphs labelled "Codex:"; Orca specifics only in paragraphs labelled
  "Orca:".
- `install` links `skills/*` into `~/.agents/skills` and `~/.claude/skills`.

**Acceptance criteria:**
- Every skill has frontmatter with `name` and a `description` that states its trigger. A `SKILL.md`
  stays under 300 lines, and longer material goes to `references/`.
- Every `steward …` command a skill names exists, checked by running `steward <command> --help`. Commands
  that arrive in phase 1b (`rules`, `pregate`, `secret`, `lease`, `handoff`, `report`) are not named until they
  land, and the phase 1 `steward-lane` skill has lanes report through `lane done --body` and the PR;
  the PR lists each such omission so the 1b slice adds it back.
- No skill names `orca` or `orca-ide` outside an "Orca:" paragraph, and no skill contains a FreightClaims
  term, so the skills are identical in both modes and across projects.
- `install` links the skills idempotently into both directories.
- The PR lists every §8 rule for these skills and where it landed, for the owner to check. The gate checks by
  reading the PR that no skill carries the superseded rule that every surviving mutant needs a pinning
  test; this is not a lint, because a test that proves a retired rule is absent is itself an absence guard
  (DESIGN §8).

**Tests:** a skills lint (frontmatter, size, command existence, forbidden terms) and an install test with
a temporary `HOME`.

## S8. Viewer v1 (read-only)

**Goal:** the owner watches the project in a browser (DESIGN §4, decision 7: read-only in v1).

**Scope:**
- `steward view [--port N]`: `http.server` bound to 127.0.0.1, reading the cache through `file:…?mode=ro`;
  server-rendered HTML with one inline stylesheet; no build step and no framework.
- Pages: **Now** (the `steward now` content), **Lanes** (live, settled and retired, each with its brief,
  rule snippets and events), **Log** (filters by host, actor, kind, subject and date) and **Monitors**.
  The other pages in DESIGN §4 arrive with their data in later phases.
- Times are shown in the owner's time zone from `project.toml` and stored in UTC.
- Pages refresh when `/api/version` changes.

**Acceptance criteria:**
- The server listens on 127.0.0.1 only and answers only GET; other methods get 405.
- A write through the viewer's database connection fails, so it is read-only by construction.
- All event, brief and snippet text is HTML-escaped; a brief containing `<script>` renders as text.
- Every page renders on an empty project and on a 1,000-event fixture.
- An event stored at 00:30 UTC appears as 08:30 for `Asia/Makassar`.
- `/api/version` changes after a new event is ingested.

**Tests:** the server on an ephemeral port in a thread, requests through `urllib`, the escaping and
read-only cases, rendering against fixtures.

## Later

Gate-4 notes outside this plan's delta, recorded here and not yet scheduled:
- `steward init` refuses under any `.stfolder` ancestor, which blocks `~/Projects/steward` on this host (`~/.stfolder` exists, `~/.stignore` excludes `/Projects`); check whether the path is actually synced. S2's live `./install` on this host waits for this (S2 scope).
- No phase 1 slice generates `.stignore`; defer it explicitly to phase 4b or add it to S2.
- A fix-round author checks out the local PR branch, which may be stale after an earlier lane's push; use `git worktree add -B <b> <path> origin/<b>` after the fetch.
- The environment scrub covers only `ORCA_*`; also unset `CLAUDECODE` and the Codex thread variables.
- Codex writable roots lack `~/.local/state/steward` (heavy slots, possibly the lane lock); add it when `heavy` lands, and say where the lane lock lives.
- The scans of `~/Projects` for `project.toml` are unbounded; stop at `.git`, `node_modules` and `src/`, and scan once.
- A gate refused before dispatch can leave its Orca task and worktree behind; the worktree is removed only on a setup failure, so define the order of task creation and refusal cleanup.
- DESIGN §6.5 says the personal vault is "not reachable at all", but a lane's unrestricted `Bash` can still call `secret-tool`; qualify the claim when the `secret` group lands in 1b.
- S4: the background (no tmux) supervisor inherits the coordinator's process group, so signalling its group on retire can kill the coordinator; start it in its own session and assert a different PGID.
- S4: a reply or message piped to a relaunched agent is marked read on delivery and is lost if the agent crashes before acting on it; keep it unread until the agent acknowledges it, accepting duplicate delivery.
- S4: a gate's `setup` that exits 0 after changing a tracked file leaves the agent reviewing a tree that differs from `<sha>`; refuse a gate whose worktree is dirty after setup.
- S6: a killed supervisor can orphan a still-running agent, and the tick's relaunch then starts a second writer in the same worktree; end the whole process group or verify the agent is gone before relaunching.
- S6: `STALL` applies only to `running` lanes, so a live agent that hangs before its first heartbeat stays `starting` forever; apply the threshold to `starting` lanes too.
- S4: `--ignore-user-config` skips only `$CODEX_HOME/config.toml`, so a checkout's `.codex/config.toml` can still add MCP servers to a Codex lane; disable or isolate project config too, and test with a marker server declared in the repo.
- S7: `dontAsk` denies `Skill`, which the default tool list omits, so after S7 a Claude lane cannot load `steward-lane` and a gate cannot run `/code-review`; add `Skill` to those lane kinds' lists (or inject the skill content) and cover the post-S7 gate path.
- S4: a relaunch after `lane.exited` is unconditional, so a late `lane send` or unread message can resume a lane that already reported done; check the lane's status first and refuse terminal states (done, failed, stopped, retired).
