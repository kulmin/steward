# Moving the coordinator to a second machine

A steward project moves between machines in three ways (DESIGN §6): its state syncs through the Syncthing
folder `~/Projects`, its code moves through GitHub, and the project lease decides which machine coordinates.
This runbook moves the steward project's coordinator from the Linux host to a Mac. The same steps serve any
second machine; only step 1 is Mac-specific.

Each command here is checked against steward's code, and `tests/test_skills.py` parses every `steward`
command line in this file against the CLI, so a renamed command or flag fails the suite. A step marked
**(unverified on a Mac)** has not yet been run on a real Mac; the list at the end names each one.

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
- Syncthing does not answer, or another folder already has the ID `steward-projects`.

Init refuses before it writes the block for a project under a directory the block excludes everywhere, such
as `target` or `dist`, as that project would never sync. Move it out of that directory.

```sh
steward init ~/Projects/steward
steward doctor --project ~/Projects/steward
```

A project that exists on no machine yet starts with `steward init --new`, which writes its skeleton
`project.toml` and then does all that `steward init` does:

```sh
steward init --new ~/Projects/acme
```

Plain `steward init` of a root under `~/Projects` with no `project.toml` refuses: on a second machine that
project is still syncing in, so wait for the first sync. Its refusal names the `--new` step for the other
case. Never run `--new` on a machine waiting for a project another machine has: it would write a second
`project.toml`. `--new` refuses a root that has one already.

Doctor's `sync` line FAILs, naming why, until `~/Projects` is shared with another device. Its `memory` line
says WARN instead of OK while that is so: the memory it links to syncs nowhere.

A new project has no vault yet. Once `secrets.agent_prefix` in its `project.toml` names its group, such as
`agents/<project>/`, make the vault once, on this host, in a terminal of your own outside Orca, as `create`
refuses in Orca's or an agent's:

```sh
cd ~/Projects/steward
steward secret create
```

It asks twice for the vault's new password (its own, never one used elsewhere), then makes
`vault/agents.kdbx`, its key file `local/keys/agents.keyx` (mode 600, never synced) and a group for each level
of the prefix. It refuses where a vault or a key file is already there, and replaces neither. Then, with
`secrets.backend = "keepassxc"` (the default), keep the password in the OS keyring with
`steward secret remember`, or run `steward secret unlock` after each restart instead.

## 1. Install on the Mac (unverified on a Mac)

- **Homebrew**, then `brew install python git gh syncthing`. Steward needs Python 3.11.5 or later as
  `python3` (the launcher runs `/usr/bin/env python3`): Homebrew's `/opt/homebrew/bin` must come before
  `/usr/bin` on `PATH`, as the Xcode tools' `python3` is older. It also needs git 2.32 or newer, which doctor
  checks.
- **gh**: `gh auth login`, then `gh auth setup-git`, so git reaches GitHub over HTTPS with gh's token.
- **Syncthing**: `brew services start syncthing`. Its GUI is at http://127.0.0.1:8384. Steward reads its API
  key from `~/Library/Application Support/Syncthing/config.xml`, its default place on macOS.
- **Claude Code** and **Orca** (with its `orca-ide` CLI), as on the Linux host.
- **KeePassXC**: `brew install --cask keepassxc`. Steward finds `keepassxc-cli` inside
  `/Applications/KeePassXC.app`. The vault (`vault/agents.kdbx`) syncs, but its key file never does: copy
  `~/Projects/steward/local/keys/agents.keyx` from the Linux host by hand, after step 3, to the same path,
  mode 600.
- `~/.local/bin` on `PATH` (for zsh, in `~/.zprofile`), where `install` links `steward`.

## 2. Pair the machines in Syncthing (the owner, once)

1. On the Linux host, check what the share will send: everything under `~/Projects` that steward's block
   does not exclude. That is every directory that is neither a git checkout nor an excluded part of a
   project, such as a migration folder or scratch data, and it syncs whole. Move what must not leave this
   machine out of `~/Projects`, or exclude it with lines of your own below steward's block in
   `~/Projects/.stignore`.
2. On the Mac, make sure `~/Projects` does not exist or is empty: the share lands there, and anything already
   in it would sync to the Linux host.
3. In the Mac's GUI: Actions, Show ID. Copy the device ID.
4. In the Linux host's GUI: Add Remote Device, paste the Mac's ID and name it (`mac` below). On its Sharing
   tab, tick the `Projects` folder. Save.
5. In the Mac's GUI: accept the Linux device, then accept the `Projects` share, with `~/Projects` as its folder
   path.
6. Wait until both GUIs show the folder Up to Date. On the Linux host, doctor's `sync` line now says OK.

## 3. Give the Mac steward, the first time (unverified on a Mac)

The tool's checkout (`steward/src/steward`) never syncs, so the Mac clones it. The Mac has no `.stignore`
until `install` writes one, so pause the folder while the checkout is made:

1. In the Mac's GUI: pause the `Projects` folder.
2. Clone and install:

   ```sh
   git clone https://github.com/kulmin/steward.git ~/Projects/steward/src/steward
   ~/Projects/steward/src/steward/install
   ```

   `install` links `steward` and the skills, then runs `steward init ~/Projects/steward`. Init finds the
   synced `project.toml`, so it writes no new one. If it has not arrived yet, init refuses and says to wait
   for the first sync: wait, then run `install` again, never `steward init --new`. It then:
   - makes `state/log`, `state/blobs` and `rules/` where the sync has not brought them yet;
   - makes the root's own local git repository, on branch `main`, which never syncs;
   - links Claude's memory path for the root to `memory/`;
   - writes steward's block of `~/Projects/.stignore`;
   - says `ok: … is Syncthing folder steward-projects`.

   The doctor run that ends `install` FAILs on the `lease` line: the Linux host holds the lease until step 4,
   and `steward resume` takes it in step 5. While the folder is paused, its `sync` line FAILs too (`is
   paused, so it syncs nothing`) and its `memory` line WARNs. These are a report: `install` exits 0 once its
   links are made, so `steward resume`, which runs `install` again on this machine, goes on past them.
3. Resume the `Projects` folder in the Mac's GUI.
4. If the project has a vault, copy its key file now (step 1).
5. If the project has a vault, keep its password in the Mac's login Keychain, so that after a restart or a
   logout the coordinator unlocks the vault with no prompt. A keyring entry is the machine's own and never
   syncs, so the Linux host's does not carry over. Run this once, in a terminal of your own outside Orca
   (Terminal.app), as `remember` refuses in Orca's or an agent's:

   ```sh
   cd ~/Projects/steward
   steward secret remember
   ```

   It asks for the vault's password, checks it with `keepassxc-cli`, and keeps it under service `steward`.
   Without it, run `steward secret unlock` at such a terminal after each restart instead.

## 4. Hand off on the Linux host

In the coordinator's terminal at the root:

```sh
cd ~/Projects/steward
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

Open Orca and add `~/Projects/steward` as a repository. It is a git repository, since init made one. In an
Orca terminal there:

```sh
cd ~/Projects/steward
steward init
steward resume
```

`steward init` in Orca's terminal at the root registers the root and each clone in Orca. Then
`steward resume`, in order:

1. fast-forwards the tool's checkout, and reinstalls when it changed;
2. checks that Syncthing has brought everything the Linux host wrote, with no conflict copies, and that its
   release of the lease is in the log;
3. takes the lease, by a compare-and-swap push;
4. clones or fetches every repo, initialises its submodules and runs its `setup`;
5. links Claude's memory, and checks the vault's key file and its agent, which it starts from the Keychain
   (it warns while neither `steward secret remember` nor `steward secret unlock` has run on this Mac);
6. rebuilds the cache;
7. starts this machine's coordinator run;
8. prints `steward now`.

A refusal names its fix, and `steward resume` again is safe.

## 6. Start the parked lanes again

`steward now` lists each parked lane under `Parked, to re-dispatch`, with its command:

```sh
steward lane redispatch <lane>
```

Each starts a fresh lane from the parked one's brief, on its pushed branch, in a new worktree. When a lane's
branch moved since the park, pass its new head with `--head <sha>`. Then start the coordinator's Claude Code
session at the root and arm the monitors, as the `steward-coordinator` skill says.

## If the Linux host is gone

Without a handoff, the lease stays the Linux host's. Take it over only with the owner's explicit OK, in
their own words (the `steward-portability` skill):

```sh
steward resume --steal --reason "<the owner's words>"
```

## What only a real Mac can verify

Steward's code and its tests cover each step against a fake Syncthing and local git origins. These have not
yet been run on a Mac:

- the Homebrew packages, and `python3` resolving to Homebrew's Python;
- Syncthing reading and answering from `~/Library/Application Support/Syncthing`;
- the share accepted at `~/Projects`, and a paused folder while the tool is cloned;
- Claude Code's memory path for a `/Users/<user>/Projects/steward` root, and recall through the link;
- Orca on macOS: adding the root, and `steward init` registering it from an Orca terminal;
- `keepassxc-cli` from `KeePassXC.app`, and `steward secret unlock` with the copied key file;
- `steward secret remember` keeping the password in the login Keychain through `security`, and the agent
  starting from it with no prompt after a restart;
- a whole handoff, resume and redispatch between two real machines.
