# Moving the coordinator to a second machine

A steward project moves between machines in three ways (DESIGN §6): its state syncs through the Syncthing
folder `~/Projects`, its code moves through GitHub, and the project lease decides which machine coordinates.
This runbook moves the steward project's coordinator from the Linux host to a Mac. The same steps serve any
second machine; only step 1 is Mac-specific. The user name and the home may differ between the machines, as
`/home/<a>` beside `/home/<b>` or the Mac's `/Users/<c>`: steward derives every path it acts on from the
home of the machine it runs on, and treats a path another machine recorded as history (DESIGN §6.1). Only the
project's place under the home is the same, `~/Projects/<project>` on each. Steward's own project root is
wherever its project is under `~/Projects`; this runbook uses `~/Projects/kulmin/steward`, its root on the
owner's hosts (#646), so put yours in its place.

Each command here is checked against steward's code, and `tests/test_skills.py` parses every `steward`
command line in this file against the CLI, so a renamed command or flag fails the suite. A step marked
**(unverified on a Mac)** has not yet been run on a real Mac; the end of this file says what was, and what is
still open in the other steps.

## 0. On the Linux host: steward's part of the sync

`install`, and `steward init` of any project under `~/Projects`, does steward's part of the setup:

1. It writes steward's block of `~/Projects/.stignore` (DESIGN §6.3) before anything is shared, so the root's
   `.git`, each project's `local/` and each listed `src/<repo>` clone never sync. Every line outside the block
   is the owner's and stays as it is.
2. It makes `~/Projects` a Syncthing folder of its own through Syncthing's REST API: ID `steward-projects`,
   label `Projects`, send and receive, shared with this device alone.

It changes no other Syncthing folder. Where the root would not sync correctly, or it cannot make the folder,
it prints a `todo:` line with the cause and the owner's step instead, and makes no folder. Doctor's `sync`
line and `steward resume` name the same causes in the same words, even once `~/Projects` is a folder:

- A folder around `~/Projects` (the home folder) may sync it. Its `.stignore` must ignore `/Projects`, as it
  does on this host.
- A folder lies inside `~/Projects`, such as one made for a single project. Remove it in Syncthing's GUI; its
  files stay on disk.
- A line of yours in `~/Projects/.stignore` excludes the root, or its `project.toml`, `rules/`, `state/`,
  `memory/` or `vault/`. Remove that line.
- A name under `~/Projects` differs only by case from a project's, or from a name another device has in the
  folder, such as `FreightClaims/` beside the root `freightclaims`. A case-insensitive disk, as a Mac's,
  holds the two as one entry, where Syncthing brings neither beside the other and reports a case
  conflict in its GUI alone. Rename or move the one that is no project, on the machine that has it.
- Syncthing does not answer, or another folder already has the ID `steward-projects`.

Init refuses before it writes the block for a project under a directory the block excludes everywhere, such
as `target` or `dist`, as that project would never sync. Move it out of that directory.

```sh
steward init ~/Projects/kulmin/steward
steward doctor --project ~/Projects/kulmin/steward
```

A project that exists on no machine yet starts with `steward init --new`, which writes its skeleton
`project.toml` and then does all that `steward init` does:

```sh
steward init --new ~/Projects/acme
```

In a folder that holds git checkouts already, `--new` refuses, as a checkout syncs whole once a project that
does not list it is around it. Have each checkout that must not sync at `src/<name>`, write `project.toml`
yourself with a `[[repos]]` entry (its `name` and `slug`) for each, then run `steward init` there without
`--new`. A checkout in the folder that `project.toml` does not list syncs as reference code, without its `.git`.

Then list its repos in `project.toml`, a `[[repos]]` entry each; the origin of its ops repo, else of its
primary one (`role = "ops"` or `"primary"`), holds the project's lease. Run init again: it clones each listed
repo that has no clone yet into `src/<repo>`, from GitHub at its slug, and leaves one already there as it is,
so no clone is made by hand; a repo listed later is cloned by the next init, on any machine. While a clone is
missing, doctor's `lease` line and each command that reads it name `steward init`. Then, on this first
machine, take the project's first lease:

```sh
steward init ~/Projects/acme
cd ~/Projects/acme
steward lease take
```

Plain `steward init` of a root under `~/Projects` with no `project.toml` writes steward's block of
`~/Projects/.stignore` and then refuses: on a second machine that project is still to sync in, so wait for
the first sync. Its refusal names the `--new` step for the other case. Never run `--new` on a machine
waiting for a project another machine has: it would write a second `project.toml`. `--new` refuses a root
that has one already.

Doctor's `sync` line FAILs, naming why, until `~/Projects` is shared with another device. Its `memory` line
says WARN instead of OK while that is so: the memory it links to syncs nowhere.

A new project has no vault yet. Once `secrets.agent_prefix` in its `project.toml` names its group, such as
`agents/<project>/`, make the vault once, on this host, in a terminal of your own outside any agent, as
`create` refuses in an agent's. Orca keeps in a file what its terminals show, that of an ssh session typed in
one too, so ask for a new password in neither: an Orca terminal shows none, but steward cannot tell such an
ssh session, and shows it there:

```sh
cd ~/Projects/kulmin/steward
steward secret create
```

It asks twice for the vault's new password (its own, never one used elsewhere), or makes a strong one where
you press Enter alone. It alone opens the vault on every machine. Then it makes `vault/agents.kdbx` and a
group for each level of the prefix. It refuses where a vault is already there, and never replaces one. Then,
with `secrets.backend = "keepassxc"` (the default), keep the password in the OS keyring with `steward secret
remember`, or run `steward secret unlock` after each restart instead.

Until then, doctor's `secret.keyring` line and `steward resume` on any machine warn that the vault is still
to be made, and resume goes on.

## 1. Install on the Mac

- **Homebrew**, then `brew install python git gh syncthing`. Steward needs Python 3.11.5 or later as
  `python3` (the launcher runs `/usr/bin/env python3`): Homebrew's `/opt/homebrew/bin` must come before
  `/usr/bin` on `PATH`, as the Xcode tools' `python3` is older. It also needs git 2.32 or newer, which doctor
  checks.
- **gh**: `gh auth login`, then `gh auth setup-git`, so git reaches GitHub over HTTPS with gh's token.
- **Syncthing**: `brew services start syncthing`. Its GUI is at http://127.0.0.1:8384. Steward reads its API
  key from `~/Library/Application Support/Syncthing/config.xml`, its default place on macOS.
- **Claude Code** and **Orca**, as on the Linux host. Orca's CLI is named `orca` on a Mac, and steward finds it
  inside `/Applications/Orca.app` with nothing to link or set. In an Orca terminal it finds it wherever the app
  is.
- **KeePassXC**: `brew install --cask keepassxc`. Steward finds `keepassxc-cli` inside
  `/Applications/KeePassXC.app`. The vault (`vault/agents.kdbx`) syncs, and needs its password and nothing
  else. A vault made before #883 needs its key file until `steward secret drop-key-files`, run in a terminal
  of your own outside Orca, nor over ssh from an Orca terminal, takes it off. It changes each vault only on
  the machine that holds its project's lease and has the key file. On another one it leaves the vault as it was
  and says which machine holds the lease. Type it there first, then on each other machine once the vaults have
  synced. There it replaces the password the OS keyring has, where that no longer opens the vault: it asks for
  the new one once. Where the keyring has none, an agent runs until that terminal closes, and `steward secret
  remember` keeps the password. If anything cuts it, type it again: it does what is left. A vault of the format
  KDBX 4 it leaves as it was, and says how to take the key file off in the KeePassXC app. Where `unlock` says
  so before that, copy `local/keys/agents.keyx` from the Linux host by hand to the same path, mode 600.
- `~/.local/bin` on `PATH` (for zsh, in `~/.zprofile`), where `install` links `steward`.

## 2. Clear the Mac's `~/Projects`, then give it steward

Syncthing never syncs `.stignore`: each machine has its own. Until steward has written the Mac's block, the
Mac's `~/Projects` ignores nothing, and would send each checkout of its own whole, `.git` and all, and keep
nothing out of the roots it receives. So the Mac gets steward, and its block, before it accepts the share.
The block names each checkout outside a project root, at any depth (`TheBannonReport/src/app` too), where it
stands when init runs, so `~/Projects` is settled first.

1. On the Linux host, list the project roots:

   ```sh
   sed -n '/^\/\/ 2\. /,/^\/\/ 3\. /s,/local$,,p' ~/Projects/.stignore
   ```

   This reads steward's block, which names every root steward found, at any depth, each by its path under
   `~/Projects`, such as `/kulmin/steward` and `/clients/acme`. Count too the path a root is about to take.
2. On the Mac, move out of `~/Projects` every entry at one of those paths, exactly or by case only, whatever
   it is, a `kulmin/steward` from before this runbook too:
   - A git checkout of that name is excluded by the Mac's block, whole, so the root never arrives.
   - A plain folder of that name merges into the root, and its files sync to the Linux host.
   - By case only, the Mac's disk holds the two as one entry, where Syncthing brings neither beside the
     other. Doctor's `sync` line, `steward init` and `steward resume` name such a pair on the Mac once the
     share is accepted, but nothing names an exact match.

   A git checkout on the way to one of those paths, exactly or by case only, such as a `clients/` for the root
   `clients/acme`, moves out first too, as the block excludes it whole and the root below it never arrives.

   A checkout you want to keep in `~/Projects` may instead take a name no root has.

   For example, a Mac `FreightClaims/` that holds only a `.mcp.json`, beside the Linux root `freightclaims`
   that is to be renamed `FreightClaims`, moves out with `mv ~/Projects/FreightClaims ~/FreightClaims-mac`.
   Its files stay on the Mac at that new place, and none reaches the root or the Linux host. After the first
   sync (step 3), copy into the root what the project should have and the root lacks: a file copied there
   syncs to the Linux host with the rest of the root, so a `.mcp.json` holding a key for this Mac alone stays
   where it is.
3. Check what else the Mac will send: what is in `~/Projects` and no git checkout, such as a folder of notes,
   syncs to the Linux host. A git checkout at any depth, under a `src/` too, is excluded whole. Move what must
   not leave the Mac out of `~/Projects`.
4. The tool's checkout (`kulmin/steward/src/steward`) never syncs, so the Mac clones it:

   ```sh
   git clone https://github.com/kulmin/steward.git ~/Projects/kulmin/steward/src/steward
   ~/Projects/kulmin/steward/src/steward/install
   ```

   `install` links `steward` and the skills, runs `steward init` on the root its checkout is in,
   `~/Projects/kulmin/steward`, and places the timer that keeps steward up to date. The root has no
   `project.toml` yet, so init writes steward's block of `~/Projects/.stignore` (`written: steward's block of
   …`), which excludes the tool's clone, the root's `local/` and `.git`, and every other git checkout now in the
   Mac's `~/Projects`, at any depth, whole. Where the Mac has a block already, as from an earlier try, it adds
   only the projects' own lines, and step 3.4 excludes the checkouts made since. Where the root's `src/` on the
   Mac holds another checkout, it writes no block and names the step: move that checkout out, then run
   `install` again. Once the block is written, it refuses, saying to
   wait for the first sync: never run `steward init --new` here. The doctor run that ends `install` FAILs, as the project has not arrived. These are a report:
   `install` exits 0 once its links are made.

## 3. Pair the machines in Syncthing (the owner, once)

1. On the Linux host, check what the share will send: everything under `~/Projects` that steward's block
   does not exclude. That is every directory that is neither a git checkout nor an excluded part of a
   project, such as a migration folder or scratch data, and it syncs whole. Inside a registered project, a
   checkout its `project.toml` does not list is reference code, and syncs without its `.git`. Move what must
   not leave this machine out of `~/Projects`, or exclude it with lines of your own below steward's block in
   `~/Projects/.stignore`.
2. In the Mac's GUI: Actions, Show ID. Copy the device ID.
3. In the Linux host's GUI: Add Remote Device, paste the Mac's ID and name it (`mac` below). On its Sharing
   tab, tick the `Projects` folder. Save.
4. On the Mac, always run `~/.local/bin/steward init ~/Projects/kulmin/steward` now, not `install`, which only
   adds the projects' own lines to a block that is there. The block names each checkout as it stood when it was
   written, so a checkout made or renamed since would be sent whole, and an old line would still keep a root of
   that name off the Mac. Init writes the block anew, prints each line it drops, then refuses, saying to wait
   for the first sync, as in step 2.
5. In the Mac's GUI: accept the Linux device, then accept the `Projects` share, with `~/Projects` as its folder
   path. Syncthing reads the `.stignore` that `install` wrote there.
6. Wait until both GUIs show the folder Up to Date. On the Linux host, doctor's `sync` line now says OK.
7. On the Mac, in Terminal.app, give the root its local git repository, which Orca needs in step 5 and which
   never syncs:

   ```sh
   steward init ~/Projects/kulmin/steward
   ```

   Init finds the synced `project.toml`, so it writes no new one. It makes `state/log`, `state/blobs` and
   `rules/` where the sync has not brought them yet, the root's own git repository on branch `main` and the
   link from Claude's memory path for the root to `memory/`; it writes steward's block of
   `~/Projects/.stignore` anew from the projects now there and says `ok: … is Syncthing folder
   steward-projects`; and it clones each repo `project.toml` lists that has no clone here yet, as clones never
   sync. If it still refuses for want of a `project.toml`, wait for the sync and run it again.
8. If the project has a vault, keep its password in the Mac's login Keychain, so that after a restart or a
   logout the coordinator unlocks the vault with no prompt. A keyring entry is the machine's own and never
   syncs, so the Linux host's does not carry over. Run this once, in a terminal of your own outside any
   agent (Terminal.app or an Orca terminal), as `remember` refuses in an agent's:

   ```sh
   cd ~/Projects/kulmin/steward
   steward secret remember
   ```

   It asks for the vault's password, checks it with `keepassxc-cli`, and keeps it under service `steward`.
   Without it, run `steward secret unlock` at such a terminal after each restart instead.

## 4. Hand off on the Linux host

In the coordinator's terminal at the root:

```sh
cd ~/Projects/kulmin/steward
steward handoff --park --to mac
```

Handoff runs every check before it changes anything, and refuses at the first that fails, naming the fix.
Running it again is always safe. It needs:

- every checkout `project.toml` lists, and the tool's, clean and pushed;
- the inbox drained and acknowledged (`steward inbox drain`, then `--ack` each delivery processed);
- no conflict copy of the vault;
- the `Projects` folder sending and not paused, indexing every file the Mac needs, with `mac` connected and
  sharing it back.

With `--park`, a live lane need not finish first. Each one is told to push its work and report done, then
parked with its branch, head, brief and report. A gate is stopped and parked as it is.

Handoff then stops this host's watchers, locks the vault's agent, releases the lease and waits, at most 600
s, until Syncthing reports the folder in sync toward `mac`.

## 5. Resume on the Mac (unverified on a Mac)

Open Orca and add `~/Projects/kulmin/steward` as a repository. It is a git repository, since init made one
in step 3. In an Orca terminal there:

```sh
cd ~/Projects/kulmin/steward
steward init
steward resume
```

`steward init`, now in Orca's terminal at the root, registers the root and each clone in Orca. What it made
in step 3 it leaves as it is.
Then `steward resume`, in order:

1. fast-forwards the tool's checkout, and reinstalls when it changed;
2. checks that Syncthing has brought everything the Linux host wrote, with no conflict copies, and that its
   release of the lease is in the log;
3. takes the lease, by a compare-and-swap push;
4. clones or fetches every repo, initialises its submodules and runs its `setup`;
5. links Claude's memory, and, if the project has a vault, checks its agent, which it
   starts from the Keychain (it warns while neither `steward secret remember` nor `steward secret unlock` has
   run on this Mac);
6. rebuilds the cache;
7. starts this machine's coordinator run;
8. prints `steward now`.

A refusal names its fix, and `steward resume` again is safe.

Then turn on the alarm, which notifies this Mac's desktop when the coordinator looks down. It is the same
command on Linux, and a timer belongs to its machine, so each needs its own:

```sh
steward alarm on
```

It sends one test notification. If none appears, allow notifications for Script Editor in System Settings >
Notifications, then run it again: macOS does not tell steward that it hid one. `steward alarm status` says
whether the alarm is on, and `steward alarm off` removes it.

## 6. Start the parked lanes again

`steward now` lists each parked lane under `Parked, to re-dispatch`, with its command:

```sh
steward lane redispatch <lane>
```

Each starts a fresh lane from the parked one's brief, on its pushed branch, in a new worktree. When a lane's
branch moved since the park, pass its new head with `--head <sha>`. Then start the coordinator's Claude Code
session at the root and arm the monitors, as the `steward-coordinator` skill says.

## Or let the second machine only run lanes

The coordinator stays where it is, and starts single lanes on the second machine over ssh. That machine needs
steps 1 to 3, tmux, and `claude`, `gh` and git's signing set up for its own user, `gh` with the GitHub account
used here, as no other account's review counts as a gate's verdict; it needs neither Orca nor the lease. Make
a login key for this alone on the coordinator's machine, and put its public half in `~/.ssh/authorized_keys`
on the second one, on one line, tied to steward:

```
restrict,command="PATH=$HOME/.local/bin:$PATH steward hosted" ssh-ed25519 <the public key> <a name>
```

`PATH` there must reach `steward`, `claude`, `gh`, `git` and `tmux`, as sshd reads no login shell's. The key then
runs steward's lane commands and nothing else; but whoever holds it can start an agent there with that user's
rights, so keep it as you keep that user's own keys.

Name the machine in `project.toml`, `ssh` being an address or a name of your ssh config, with its key:

```toml
[[machines]]
name = "far"
ssh = "far"
root = "~/Projects/<project>"
```

Then `steward lane start --environment far --model <family> --effort <effort>`, with the lane's other options,
starts a lane there, a gate too, and `lane send`, `reply` and `retire` act there.
When a connection was cut, run again the command home names: it finishes the first, and never does it twice.
Once that machine has answered 0, the same `lane start` is a new lane and the same `lane send` a new message.
Each start sent there also updates steward there, once it is answered and without holding it up; what cannot be
updated stays as it is, and `steward log --kind tool.stuck` at home says why, once per cause, with the step.
If that machine is gone for good, `steward lane retire <lane> --by-hand` records the lane retired at home alone;
never use it for one that is only cut off, as the lane's agent would run on there.

## If the Linux host is gone

Without a handoff, the lease stays the Linux host's. Take it over only with the owner's explicit OK, in
their own words (the `steward-portability` skill):

```sh
steward resume --steal --reason "<the owner's words>"
```

## What a real Mac showed, and what is still open

Steward's code and its tests cover each step against a fake Syncthing and local git origins. On 2026-12-14
these ran on a real Mac (macOS 27.2.1, arm64, Orca 1.4.310):

- `python3` from Homebrew;
- Syncthing's configuration read from `~/Library/Application Support/Syncthing`, and its API answering;
- the share accepted at `~/Projects`, with the `.stignore` steward wrote there before it;
- Claude Code's memory link for a root under `/Users/<user>`;
- `steward init` of four projects, with their clones, and, from an Orca terminal, its registering each root and
  clone in Orca and setting the coordinators' shared heading, through a link `orca-ide` made by hand, which
  steward no longer needs (#610);
- with no such link and no `ORCA_CLI_COMMAND`, `steward doctor` finding the app's `orca`, in an Orca terminal and
  outside one, and, in one, reaching Orca, and `steward init` finding the root and its clone in Orca;
- `keepassxc-cli` found in `KeePassXC.app`;
- `steward alarm on`, twice, with its notification seen;
- `steward adopt` by a real Claude and a real Codex in a scratch root, and its refusal by the lease in a root
  another machine holds.

These have not yet been run on a Mac:

- a lane;
- Syncthing's case-conflict report for a name that differs only by case;
- recall through Claude's memory link;
- `steward secret unlock`;
- `steward secret remember` keeping the password in the login Keychain through `security`, and the agent
  starting from it with no prompt after a restart;
- `steward alarm status` and `off`;
- a whole handoff, resume and redispatch between two real machines.
