# steward

A portable workflow for running software projects with AI agents (Claude Code first, Codex next): skills, one CLI, and per-project work state that syncs between machines.

Status: phase 1 (the core loop). The accepted design is `docs/design/DESIGN.md`; the build order is `docs/plan/PHASE-1.md`, tracked in the `phase-1` milestone.

## Install

Steward needs Python 3.11 or later and nothing else at runtime.

```sh
git clone git@github.com:kulmin/steward ~/Projects/steward/src/steward && ~/Projects/steward/src/steward/install
```

`install` is idempotent: it links `~/.local/bin/steward` to `bin/steward` in this checkout, links each skill in
`skills/` into `~/.agents/skills` (which Codex reads) and from `~/.claude/skills` into that, and refuses,
changing nothing more, when one of those paths exists and is not a symlink. It then runs
`steward init ~/Projects/steward`, which creates or registers the project root, and ends with `steward doctor --project ~/Projects/steward`, whose
exit code it returns. Update with `git pull` followed by `install`.

## Development

```sh
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/ruff check && .venv/bin/ruff format --check && .venv/bin/pytest
```

CI runs the same three checks in one job on Python 3.11.
