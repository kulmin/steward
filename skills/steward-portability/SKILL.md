---
name: steward-portability
description: Moving a steward project between machines - the project lease that lets one machine at a time coordinate, what a LEASE line means, and when a steal is allowed (only with the owner's explicit OK). Use on a LEASE refusal, before taking or releasing the lease, and when moving the coordinator to another machine.
---

# Steward portability

One machine at a time coordinates a project: it holds the project lease, `refs/steward/lease` on origin of
the project's ops repo (or its primary repo), which steward takes and releases by a compare-and-swap push,
never forced. Code moves by git and state by the synced logs; the lease decides who acts on them.

## The lease

- **Only the holder** starts lanes, runs the merge check (`steward pr ready`) and runs `steward watch github`
  and `steward watch inbox`. On any other machine they refuse with
  `LEASE: held by <host> since <time> (epoch N)`. Read-only commands (`steward now`, `steward log`, the
  viewer) and `steward secret run` work everywhere.
- `steward lease show` prints who holds it, as origin has it now; doctor's `lease` line says whether this
  machine does.
- **No machine holds it** (a new project, or one released): take it with `steward lease take`.
- **You are done here**, moving to another machine: `steward lease release`; this machine's `watch github`
  and `watch inbox` stop with the LEASE line before their next tick. Once `steward now` shows them stopped,
  the other machine takes the lease and starts its own.
- **Another machine holds it:** this machine coordinates nothing. Tell the owner which machine holds it and
  since when, and stop.

## A steal needs the owner's explicit OK

`steward lease take --steal --reason "<why>"` takes the lease from a machine that still holds it. Run it
only once the owner has said, in their own words, that the holding machine is dead or that you may take it
over, and put what they said in `--reason`. A steal starts a new epoch: whatever the old machine writes
later, under the old epoch, is fenced, marked in `steward log` and `steward now` and never applied as
current state, so work that machine still does is lost to the project. Never steal to get past a refusal.
