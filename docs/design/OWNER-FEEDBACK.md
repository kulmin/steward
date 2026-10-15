# Owner feedback queued for the next DESIGN.md revision

- 2026-10-15 16:17 WITA, owner: "and steward detects it's running in orca or not right?" — Root: only partly in the design (CLI discovery, ORCA_* markers for the reveal guard). Revision must add: environment detection (`steward doctor`: Orca present/reachable, Claude vs Codex, coordinator vs lane); two dispatch backends behind one interface (Orca: worker-start/mailbox/terminal send; plain: steward-made git worktree + headless `claude -p` / `codex exec` in tmux/background, lane messages via steward's event log); identical skills and commands in both modes.
- 2026-10-15 owner adopted the 'touch it, move it' authorization rule; steward's rules carry-over must include project rule snippets appended to every author/gate brief.
