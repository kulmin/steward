# Phase 1: the core loop

Phase 1 builds the smallest steward that can run its own development: a coordinator dispatches a lane, the
lane reports back, watchers notice what happened, and the owner can see it in a browser. The design is
[`docs/design/DESIGN.md`](../design/DESIGN.md); this file is the build order. The lease, handoff and resume,
secrets, MCP rendering, the GitHub watcher and the check runner follow in phase 1b (DESIGN §9).

**How every slice is built.** Each slice has one issue in the `phase-1` milestone and ships as one PR that
`Closes` it. An author lane writes it, a fresh gate lane runs `/code-review high <PR> --comment` on the exact
head, and the coordinator merges once the gate is clean and CI is green. Once S4 has merged, later
slices' lanes are dispatched with `steward lane start` rather than by hand.

**Conventions for all slices:**
- Python 3.11 or later, **standard library only at runtime**. `ruff` and `pytest` are development tools only.
- Layout: the package in `steward/`, the launcher in `bin/steward`, tests in `tests/`, skills in `skills/`,
  and `install` at the repo root.
- Tests never touch the real home directory, network, Orca or GitHub. Fixtures point `HOME`, `XDG_*` and
  `STEWARD_*` at temporary directories and put fakes (`orca-ide`, `claude`, `codex`) first on `PATH`.
- Time is injectable (`STEWARD_CLOCK` in tests), so stall and overdue logic is tested without sleeping.
- Every change to a command updates its `--help` text and, when behaviour differs from DESIGN.md, the design.

| Slice | Delivers | Depends on | Issue |
| --- | --- | --- | --- |
| [S1](#s1-repo-skeleton-and-ci) | Repo skeleton, `install`, CI | — | #1 |
| [S2](#s2-project-config-and-doctor) | `steward init`, project resolution, `steward doctor` with environment detection | S1 | #2 |
| [S3](#s3-event-log-blob-store-and-cache) | Per-host per-day event log, blob store, SQLite cache and rebuild | S2 | #3 |
| [S4](#s4-lanes-on-the-plain-backend) | `DispatchBackend`, `steward lane …` on the plain backend, rule snippets in briefs | S3 | #4 |
| [S5](#s5-lanes-on-the-orca-backend) | The Orca backend behind the same interface | S4 | #5 |
| [S6](#s6-watchers-and-steward-now) | `steward watch inbox\|expectations\|lanes`, `steward expect`, `steward now` | S4 (S5 for the Orca inbox) | #6 |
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
- `install`: idempotent, links `~/.local/bin/steward`. Later slices add their steps to it.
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
  setup), `dispatch.backend`, `[rules]` per lane kind, the owner's time zone.
- `~/.config/steward/projects.toml` and the resolution order of DESIGN §2 (`--project`,
  `$STEWARD_PROJECT`, walking up to `project.toml`, git remote lookup).
- `steward init [<dir>]`: writes a `project.toml` skeleton, `state/log/`, `state/blobs/` and `rules/`, and
  registers the project. It refuses inside a git working tree, because a project root is never a repo
  (decision 22).
- `steward doctor [--json]` with environment detection:
  - Orca: CLI found (`$ORCA_CLI_COMMAND`, else `orca-ide`; never bare `orca`), reachable (a read-only
    `worker-list` with a 5 s timeout), running in an Orca terminal (`ORCA_TERMINAL_HANDLE`, `ORCA_PANE_KEY`);
  - agent: Claude Code, Codex or none;
  - role: lane (`$STEWARD_LANE`; S4 adds matching against lane records), coordinator (cwd is the project
    root) or unknown;
  - backend: the one `auto` would choose, and why;
  - basics: Python version, `git`, project resolution and how it resolved.
  Each check prints `OK`, `WARN` or `FAIL`; the exit code is 1 only when a check fails.

**Acceptance criteria:**
- `steward init` in an empty non-git directory creates the layout and registers it; a second run changes
  nothing; inside a git working tree it refuses with exit 1.
- Each resolution source works alone, and the precedence holds when several are present.
- `doctor --json` has the keys `orca.cli`, `orca.reachable`, `orca.in_terminal`, `agent`, `role`, and
  `backend.chosen`/`backend.reason`.
- With `ORCA_*` variables set but no `STEWARD_LANE` and the cwd at the project root, the role is
  `coordinator`, so inherited Orca variables never make a lane.
- A hanging Orca CLI makes `doctor` report `orca.reachable = false` within the timeout, not hang.
- `doctor` passes on a freshly initialised project.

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
  - the worktree: `git worktree add ~/.local/share/steward/worktrees/<project>/<lane>` on a new branch from the
    repo's default branch (or `--base`);
  - the agent: headless `claude -p` or `codex exec` with the brief on stdin, in a tmux session
    `steward-<lane>` when tmux exists, else a background process logging to a file next to the worktree,
    with `STEWARD_PROJECT` and `STEWARD_LANE` in its environment;
  - the messages: events in steward's log.
- Coordinator commands: `steward lane start --kind author|gate|accept|investigate --repo <name>
  [--issue N] [--pr N] [--agent claude|codex] [--model M] --spec -`, `lane list|show`, `lane send`,
  `lane reply`, `lane retire`.
- Lane commands, run from inside the lane: `steward lane done --outcome succeeded|failed --body …`,
  `lane ask --question … [--options …] [--timeout …]`, `lane heartbeat --phase …`, `lane escalate`,
  `lane check`.
- The brief: the project preamble, the brief, an interim lane contract (replaced by the `steward-lane`
  skill in S7), and the rule snippets listed for the lane kind in `project.toml`, appended verbatim
  in order. The snippets' hashes are recorded on `lane.started`.
- `lane start` also opens the default expectation "worker_done by due".
- `doctor` learns to recognise a lane by its recorded worktree.

**Acceptance criteria:**
- With a fake `claude` that runs `steward lane heartbeat`, `steward lane ask` and `steward lane done`, one
  round trip writes `lane.started`, `lane.heartbeat`, `lane.ask`, `lane.reply` and `lane.done` in order, and
  the lane's status moves through starting, running, asked and done.
- The agent receives exactly the preamble, brief, contract and the snippets for its kind, in that order.
  A missing snippet refuses the start before any worktree, process or event exists.
- `lane ask` blocks until `lane reply` and prints the answer. On timeout it exits with a distinct code and
  writes `lane.ask_timeout`.
- Both launch paths work: tmux, and background when tmux is not on `PATH`.
- `lane retire` refuses a dirty worktree or one with unpushed commits, and otherwise stops the agent, removes
  the worktree and writes `lane.retired`.
- Lane commands need no flags inside the worktree: the project and lane resolve from the environment.

**Tests:** a temporary repo with a bare remote as `origin`; the fake agent script; the tmux path is
skipped only when tmux is missing; refusal cases for snippets and retirement.

## S5. Lanes on the Orca backend

**Goal:** the same lane commands through Orca, with the owner's current setup as the main path.

**Scope:**
- One Orca wrapper module, the only code that runs the Orca CLI (`$ORCA_CLI_COMMAND`, else `orca-ide`).
- The Orca `DispatchBackend`: task creation and `worker-start --repo name:<orca_repo>`; send, check and ACK;
  `worker_done`, `ask`, `heartbeat` and `escalation` messages carrying both task id and dispatch id; reply;
  liveness from the worker list. The lane id is the Orca dispatch id.
- Every Orca message a lane sends or the coordinator reads is also written as the same steward event as
  under the plain backend, so the log and the viewer do not depend on the backend.
- `auto` selection: Orca when the coordinator runs in an Orca terminal and Orca is reachable.
- A `doctor` contract check that parses real `worker-list` and `check` output.
- The exact commands, flags and JSON shapes come from the installed `orca-ide --help` and real output,
  recorded as fixtures that the fake `orca-ide` replays.

**Acceptance criteria:**
- The S4 round-trip scenario passes against the fake `orca-ide`, and steward's event sequence matches S4's
  except for backend fields.
- The fake records every invocation: none uses bare `orca`, and every lane message carries both ids.
- `doctor` explains the backend choice in each case of the matrix (Orca terminal or not, Orca reachable or
  not, `dispatch.backend` forced).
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
  per change, edge-triggered; a cursor and heartbeat in the cache's `monitors` table, so a re-armed watcher
  resumes where it stopped; every emitted line is also an event.
- `steward watch inbox`: lane messages on either backend as `DELIVERY` lines, with
  `steward inbox drain [--ack]`. Until the lease lands (phase 1b), a second inbox watcher for the same
  project on the same host refuses to start.
- `steward expect add|close|list` and `steward watch expectations`: `OVERDUE` once when an expectation
  passes its due time, and `MET` when its check command succeeds or its lane reports done.
- `steward watch lanes`: `STALL` when a live lane has no heartbeat or phase change within the threshold,
  `DEAD` when its process or Orca worker is gone, and `UNPUSHED` for commits older than the threshold
  that were never pushed.
- `steward now`: live lanes with kind, PR, age and last phase; open lane questions; overdue expectations;
  watchers and their last beat; pins. `steward pin|unpin`.

**Acceptance criteria:**
- Every watcher's first line is `START …`, and each later line is readable immediately through a pipe.
- An unchanged state prints nothing on later ticks.
- Killing and re-arming a watcher neither repeats nor loses a line.
- `watch inbox` delivers the same lines for the S4 and S5 round trips.
- An overdue expectation prints `OVERDUE` once; after `expect close` it prints nothing more.
- A lane with no heartbeat for the threshold prints `STALL` once; a killed lane process prints `DEAD`.
- `steward now` from a freshly rebuilt cache matches `steward now` before the rebuild.

**Tests:** watchers as subprocesses read line by line with timeouts, the injected clock, short tick
intervals, kill and re-arm.

## S7. First skills

**Goal:** the skills a coordinator and its lanes need to run phase 1 with steward (DESIGN §1 and §8).

**Scope:**
- `skills/steward` (entry point and owner-rules digest), `steward-coordinator` (the loop: arm the watchers,
  wake → drain → process → ACK → end turn, `doctor` on every wake, `steward now` after compaction, retire
  in the same turn), `steward-dispatch` (briefing: issue first, check for a live lane, brief the property,
  an outcome check per instruction, model choice, rule snippets, the brief template), `steward-lane` (the
  worker contract, which replaces S4's interim text), `steward-gate` (a fresh independent worker,
  `/code-review high <PR> --comment` on the exact head, Codex `$code-review`, REAL vs THEORETICAL, reply and
  resolve every thread, the circuit breaker) and `steward-merge` (the merge-readiness list, squash with
  `--match-head-commit`, no stacks, cancel red runs).
- The generic rule text of DESIGN §8 for these skills, each rule with its reason and the owner's quote.
- Codex differences only in paragraphs labelled "Codex:"; Orca specifics only in paragraphs labelled
  "Orca:".
- `install` links `skills/*` into `~/.agents/skills` and `~/.claude/skills`.

**Acceptance criteria:**
- Every skill has frontmatter with `name` and a `description` that states its trigger. A `SKILL.md`
  stays under 300 lines, and longer material goes to `references/`.
- Every `steward …` command a skill names exists, checked by running `steward <command> --help`.
- No skill names `orca` or `orca-ide` outside an "Orca:" paragraph, and no skill contains a FreightClaims
  term, so the skills are identical in both modes and across projects.
- `install` links the skills idempotently into both directories.
- The PR lists every §8 rule for these skills and where it landed, for the owner to check.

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
