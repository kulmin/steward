---
name: steward-portability
description: Moving a steward project between machines - the project lease that lets one machine at a time coordinate, what a LEASE line means, and when a steal is allowed (only with the owner's explicit OK). Use on a LEASE refusal, before taking or releasing the lease, and when moving the coordinator to another machine.
---

# Steward portability

One machine at a time coordinates a project: it holds the project lease, `refs/steward/lease` on origin of
the project's ops repo (or its primary repo), which steward takes and releases by a compare-and-swap push,
never forced. Code moves by git and state by the synced logs; the lease decides who acts on them.
The owner's step-by-step runbook for a move, a Mac first, is `docs/second-machine.md` in steward's own
repo: install, Syncthing pairing, `steward handoff --park`, then `steward resume` and `steward lane redispatch`.

## The lease

- **Only the holder** starts lanes, checks and merges PRs (`steward pr ready`, `steward pr merge`) and runs
  `steward watch github`, `steward watch inbox` and `steward watch checks <group>`, so one host alone judges
  each check. On any other machine they refuse with `LEASE: held by <host> since <time> (epoch N)`, but for
  the `github`, `inbox` and `checks <group>` watchers `steward root` or `steward adopt` arms: those hold
  their locks and skip each tick until this machine holds the lease. Read-only commands (`steward now`,
  `steward log`, the viewer) and `steward secret run` work everywhere.
- `steward lease show` prints who holds it, as origin has it now; doctor's `lease` line says whether this
  machine does.
- **No machine holds it:** take it with `steward resume` after a handoff, which takes over the lanes it
  parked, else (a new project, say) with `steward lease take`.
- **You are done here**, moving to another machine: `steward handoff --to <device>` (the Syncthing device
  taking over). It refuses at the first check that fails, naming it and the remedy, before it changes
  anything: settle and retire every lane, commit and push every checkout, drain and acknowledge the inbox,
  and have the owner merge any conflict copy of the vault. Then it stops this machine's watchers, locks the
  vault's agent, releases the lease and waits for Syncthing to sync. A handoff that fails says what is left;
  run it again, which is safe. With `--park`, live lanes need not finish first: each is told to push its
  work and report done, then parked (a gate is stopped and parked as it is), and the next machine starts
  each again with `steward lane redispatch <lane>`, which `steward resume` lists: only the lanes handoff's
  release of the lease vouched for, each once. Bare `steward lease release` gives the lease up without any
  of this, and vouches for no parked lane; a lease taken by `steward lease take` vouches for none either.
- **Another machine holds it:** this machine coordinates nothing. Tell the owner which machine holds it and
  since when, and stop.

## A steal needs the owner's explicit OK

`steward lease take --steal --reason "<why>"` takes the lease from a machine that still holds it. Run it
only once the owner has said, in their own words, that the holding machine is dead or that you may take it
over, and put what they said in `--reason`. A steal starts a new epoch: whatever the old machine writes
later, under the old epoch, is fenced, marked in `steward log` and `steward now` and never applied as
current state, so work that machine still does is lost to the project. Never steal to get past a refusal.
