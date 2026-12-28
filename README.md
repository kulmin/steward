# steward

A portable workflow for running software projects with AI agents (Claude Code first, Codex next): skills, one CLI, and per-project work state that syncs between machines.

Status: phase 1 (the core loop). The accepted design is `docs/design/DESIGN.md`; the build order is `docs/plan/PHASE-1.md`, tracked in the `phase-1` milestone.

## Install

Steward needs Python 3.11.5 or later and nothing else at runtime.

```sh
git clone https://github.com/kulmin/steward.git ~/Projects/kulmin/steward/src/steward && ~/Projects/kulmin/steward/src/steward/install
```

`install` is idempotent: it links `~/.local/bin/steward` to `bin/steward` in this checkout, links each skill in
`skills/` into `~/.agents/skills` (which Codex reads) and from `~/.claude/skills` into that, and refuses,
changing nothing more, when one of those paths exists and is not a symlink. It then runs
`steward init` on the project root the checkout is in, `<root>/src/<repo>` (here `~/Projects/kulmin/steward`, steward's own root on the owner's hosts; yours is wherever you clone it), which registers the root and does steward's part of its Syncthing setup (a root with no `project.toml` gets steward's `.stignore` block and waits for the first sync; `steward init --new` starts a new project), and ends with `steward doctor --project` on that root, as a
report: it exits non-zero only when a link is refused. A checkout in no project root's `src/` (a root has a `project.toml`, or is under `~/Projects`) gets its links and one `note:` line instead of an init and a doctor. To move the coordinator to a second
machine, a Mac first, follow `docs/second-machine.md`.

Steward then keeps itself up to date: `install` places a user timer (systemd on Linux, launchd on macOS) that
fetches the branch this checkout is on every 5 minutes while you are logged in, and runs `install` when it
moved. It needs no GitHub login and no key. A commit or a change of yours in the checkout stays. A commit, or a
change in a file the update changes too, stops the update, and `steward doctor` warns on its `tool` line, with
the step. `steward update` updates it now, or says why it cannot. `steward update off` removes the timer, and
only `steward update on` brings it back; a coordinator that runs here still updates steward. To push your
changes over SSH, set that once: `git remote set-url --push origin git@github.com:kulmin/steward.git`.

`steward alarm on`, from any directory, places a user timer (systemd on Linux, launchd on macOS) that raises a
desktop notification when a project whose lease this machine holds has looked uncoordinated for 10 minutes on
each of its runs across 10 minutes more. It sends one test notification through that timer's environment, and
says what to do when it cannot. `steward alarm off` removes the timer, `steward alarm status` says whether it is
on and can notify, and `steward alarm test` sends a test notification from where you are.

## Where steward keeps its data

Everything steward keeps for a project lives inside the project root. `state/` (the event logs and blobs)
syncs between machines. `local/` is machine-local and never synced: it holds every lane's worktree, on
both backends, and plain lanes' logs (`local/worktrees/`), each lane's own folder for what it makes outside its
worktree (`local/t/`), the lane locks and launch records (`local/lanes/`), the watcher state
(`local/monitors/`) and the cache (`local/cache/`), which is rebuilt from the logs. Steward creates no
directory under `~/.local/share`, `~/.local/state` or `~/.cache`, and `XDG_*` never moves a project's data.

## Development

```sh
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/ruff check && .venv/bin/ruff format --check && .venv/bin/pytest
```

CI runs these three checks in one job on Python 3.11, and two more that the local command does not: its
`ruff check` step also fails when a tracked text file holds a raw control character other than a tab or a
line break, LF or CRLF (a Unicode Cc or Cf, a lone CR among them, a lone surrogate, or a line or paragraph
separator, as `lane start` refuses in a brief), and the `folding` tests, which skip on a filesystem that
folds no case, run on a casefold ext4.
