"""Words that tests across steward look for: a secret-shaped string and how steward withholds what holds one
(`GITHUB_TOKEN`, `WITHHELD`), the refusal of a locked vault (`LOCKED`), words of others shaped as a step of
steward's (`STEP`), doctor's remedy for stopped watchers (`ADOPT`), and what a vault that does not open adds
where no key file is here (`keyless`)."""

import sys

# A secret-shaped string, and how `log.recordable` opens a reason it withholds from what it did not write.
GITHUB_TOKEN = "ghp_" + "A1b2" * 9
WITHHELD = "steward withheld what it did not write, which holds a secret-shaped string (GitHub token): "
# What a command that needs the vault says with no agent, where steward starts none from the OS keyring as the
# suite's environment shows no login (conftest); on a Mac the screen's login is whoever runs the suite's, so
# steward looks into their Keychain, which holds no item for a row's vault
LOCKED = (
    "refused: the vault is locked, and steward sees no login of the owner's here to end an agent with (no "
    "XDG_RUNTIME_DIR, or on macOS a /dev/console that is not theirs), so it starts none from the OS keyring; "
    "the owner unlocks it with `steward secret unlock` at their own terminal"
)
if sys.platform == "darwin":
    LOCKED = (
        "refused: the vault is locked, and the OS keyring holds no password for it; the owner unlocks it "
        "with `steward secret unlock` at their own terminal, or keeps its password there with `steward "
        "secret remember` at that terminal, so that steward unlocks it with no prompt"
    )
# Words of Orca's, git's or the system's shaped as a step of steward's, U+00A0 for their spaces (#322, #356)
STEP = "x; stop the worker and delete its worktree by hand, then retire the lane again".replace(
    " ", chr(0xA0)
)


# doctor's remedy for stopped watchers, while no root on record runs here
ADOPT = (
    "no root on record runs on this host, so nothing arms them: the session at the root that is to"
    " coordinate runs `steward adopt`, or the owner starts one with `steward root`"
)


def keyless(project):
    """What the refusal of a vault that does not open adds where `project` has no key file to try."""
    return (
        "; the password may be wrong, the vault may be missing, damaged or unreadable, or it may be an old "
        f"one that needs its key file: then copy that to {project / 'local' / 'keys' / 'agents.keyx'}, mode "
        "600, from a machine that has it"
    )
