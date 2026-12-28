# Moving a project root on the same machine

A project root's absolute path is kept outside the root: in steward's registry, in the names of Claude Code's
project directories (the root's, which holds the memory link, and each `src/<repo>` clone's, which holds the
lanes' memory), in Orca's repos, in steward's block of `~/Projects/.stignore`, and in each running terminal. A
plain `mv` leaves all of these at the old path. This runbook moves a root and leaves none behind. It reuses
the steps of a move to another machine (`second-machine.md`), with `steward handoff --here` in place of a
handoff to another device.

The example renames `~/Projects/my-app` to `~/Projects/My-App`. A case-only rename is a move on
Linux and macOS alike: init knows it by the same directory answering to both names where the filesystem folds
case. `tests/test_skills.py` parses every `steward` command line in this file against the CLI, and
`tests/test_resumemoved.py` runs these steps on a temporary root.

Move one root at a time: run every step below for one before you start the next. A second `steward handoff
--here` refuses while another root's move holds Syncthing paused, as the init that ends that move resumes every
folder it paused.

## 1. Hand off to stay on this machine

In the coordinator's terminal at the root:

```sh
cd ~/Projects/my-app
steward handoff --here --park
```

It runs the same checks as a handoff to another machine and parks each live lane the same way: told to push
its work and report done, then recorded parked with its branch, head, brief and report. It refuses, naming
the lane, on one that has settled but is not retired (`steward lane retire <lane>`), and it refuses when this
machine does not hold the lease. When the inbox holds the
done reports of the lanes it parked, it refuses until you drain it (`steward inbox drain`, then `--ack` each
delivery), and then runs again safely. Unlike a handoff to another machine, it needs no Syncthing device and
waits for none, and this machine keeps the lease. It also refuses, before it changes anything, while a line of
`~/Projects/.stignore` keeps files in the root here that nothing would exclude at the new path: the clone of a
repo you took off `project.toml`, or a path in the root that a line of yours names. The line stays at the old
path, so after the move the files would sync. It names each such line. Steward does not tell all that a line
matches, so some refuse whatever is here: an `#include`, an `#escape=`, a `(?i)` line for a path in the root,
and one with `**` among the names of the root's own path (`/clients/**/scratch`). Take out an `#escape=` line
and escape with a backslash in its place. For an `#include`, put the lines of its
file in its place, in one save, then run the handoff again: it reads each of them. For any other line, move what
it names in the root out of `~/Projects`, or list the repo again, and take out the line if it is yours; files
you put back in the root at its new path sync unless you first write a line for that path. The line may keep
other files under `~/Projects` too, in other projects or in none, at any depth (`/clients/**/scratch` does in
all of `clients`): before you take it out, write lines for all of those, such as `/clients/beta/scratch` and
`/clients/beta/**/scratch`, or they sync at the next scan. A line that matches at any depth (`scratch`,
`**/scratch`) does so at the new path too, and stays. Once every check passes, it stops the watchers, locks the
vault's agent, and records the root's path in `local/moved-from`, so that init at the new path finds what still
leads to the old one.

It also pauses every Syncthing folder on this machine and notes which, so that `steward init` resumes those
alone; one you paused stays paused. Steward's block of `.stignore` names the old path, so while a folder runs,
a scan after the move would send `local/` and the clones' working trees to every peer, and a later exclusion
does not recall them; the new path may be in any folder. If Syncthing is configured here but cannot be asked,
the handoff refuses: start Syncthing and run it again. Until init, `steward doctor`'s `moved` line names the
paused folders. Do the `mv` before any init, as init resumes them and, before the `mv`, the block still names
the old path. Only to abandon the move, run `steward init` at the root while it is still there, which forgets
the handoff, so a later move starts at this step again. Then run `steward resume`, which takes the project up
again: until then nothing arms the watchers the handoff stopped. Then run `steward adopt` in the coordinator's
session.

Then end the coordinator's Claude Code session, and close every terminal whose directory is in the root,
Orca's too. A Claude session started at the old path keeps writing to the old path's project directory, so
init refuses to move that directory while any process still works in the root, a Claude session running init
itself included. Only the shell that runs init is exempt, so run it from a plain terminal.

## 2. Move the root

```sh
mv ~/Projects/my-app ~/Projects/My-App
```

Run it from a directory outside the root, such as your home. A root under `~/Projects` stays under it: at a
path outside, or anywhere else steward's sync cannot reach it, `steward init` refuses before it changes
anything, and you move the root again.

## 3. At the new path

Open Orca, add `~/Projects/My-App` as a repository, and in an Orca terminal there run:

```sh
cd ~/Projects/My-App
steward init
steward resume
```

Init finds the old path in `local/moved-from` and, before anything else:

- renames Claude's project directory of the old path to the new path's, for the root and for each clone, with
  its sessions and memory, and links the root's memory again. Where the two paths share a key (`my_project` and
  `my-project`) or a filesystem that folds case opens one directory by both names, there is nothing to rename.
  It refuses when another directory is at the new path's name already (merge what you need of it by hand and
  delete it first), while another process works in the root, and when it cannot tell (on macOS it needs `lsof`
  on the PATH);
- removes the old path from steward's registry, and registers the new one;
- removes steward's own git directories of the clones (`local/git/`), whose links lead into the old path;
  steward makes them again the next time it uses them;
- writes steward's block of `~/Projects/.stignore` from the roots on disk, which names the new path only, and
  only then resumes the Syncthing folders the handoff paused, and waits up to two minutes on a scan of each,
  as until a scan ends Syncthing's index holds the old name, which `steward resume` would refuse on as another
  device's. A scan that does not end prints a `todo:` line: once Syncthing's GUI shows the folder Up to Date,
  run `steward resume`. A folder other than `~/Projects` that holds the
  new path reads no block of steward's, so it stays paused until a line in its own `.stignore` excludes the
  root or the root moves out of it; init prints that step, and doctor's `moved` line names the folder;
- registers the new root and its clones in Orca, and prints a `todo:` line for each Orca repo still at the old
  path, or one saying Orca was not asked.

Orca's CLI cannot remove a repo, so remove each one the `todo:` lines name in Orca's window (Remove Project).
Resume then keeps the lease and fetches every repo. A virtualenv the move carried, in a clone or a lane's
worktree, still names its interpreter at the old path, which is gone, so its scripts fail; a setup that makes
it again in place (`python3 -m venv .venv`) leaves those scripts as they are. Resume changes no virtualenv and
gives no command for one. It prints a `todo:` line for each one made where its clone or worktree was under the
old path, and skips the setup of a clone that holds one, saying so. Make each again, with the repo's setup or
by hand. Where the old path still leads to the root, as a link left there, every script made under the root
still runs, and resume names none. Where the old path is above or below the root, it still names only those
made before the move, as those made here name the root's own paths. Then it rebuilds the cache, starts a
coordinator run and prints `steward now`.

A vault password remembered in the OS keyring is keyed by the root's absolute path, so at the new path it no
longer starts the vault's agent, and lanes read no secret. If this machine had one remembered, remember it
again at the new path, in a terminal outside any agent, as the command refuses in an agent's:

```sh
cd ~/Projects/My-App
steward secret remember
```

## 4. Check, and start the lanes again

```sh
steward doctor
```

Its `moved` line names anything that still leads to the old path, with the step that clears it: the old
registration, a Claude project directory or a `local/git` directory (run `steward init` again), or an Orca repo
(remove it in Orca's window). It warns when Orca does not answer, as the old repos may still be there. Once
nothing is left, it says OK.

The alarm's timer names steward's checkout and its Python by their paths. If this machine has the alarm on and
the root you moved holds either, `steward alarm status` names the path that is gone; place the timer again:

```sh
steward alarm on
```

The timer that keeps steward up to date names steward's checkout too. If the root you moved holds it, run its
`install` at the new path, which also links `steward` there again.

`steward now` lists each parked lane under `Parked, to re-dispatch`. Start each one again:

```sh
steward lane redispatch <lane>
```

Each starts a fresh lane on its pushed branch, in a new worktree under the new path. Then start the
coordinator's Claude Code session at the new root and arm its monitors, as the `steward-coordinator` skill
says.

## What stays at the old path

The project's history keeps the old path: the log, the parked lanes' launch records and briefs, and the cache
built from them. Steward reads none of these as a place to work, and a redispatched lane's brief names the new
path only.
