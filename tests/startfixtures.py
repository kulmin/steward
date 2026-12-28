"""What the tests of a lane's start and retire share: the memory a start leaves free (`DEFAULT`,
`ONE_STARTED`), a retired lane's open expectation closed by retiring it again (`assert_retired_again_closes`),
a skill a brief carries (`skill`), and what a start refuses to give an agent (`UNCARRIED`)."""

from helpers import CHECKOUT, steward
from lanefixtures import RULE

DEFAULT = "a lane starts with {} MiB of memory available: a floor of {} MiB (1/8 of this host's {} MiB, no "
DEFAULT += "[lanes] min_available_mb), 2048 for the lane"
ONE_STARTED = f"{DEFAULT.format(6144, 2048, 16384)} and 2048 for 1 started on this host in the last 30m"


def assert_retired_again_closes(lab, lane):
    # An open expectation of a lane already retired (before retire closed them, or by a retire cut off after
    # its event) is closed by retiring it again.
    steward("expect", "add", "--lane", lane, "--what", "worker_done by due", "--due", "1h", cwd=lab.root)
    again = steward("lane", "retire", lane, cwd=lab.root)
    assert again.returncode == 0 and "already retired" in again.stdout
    assert steward("expect", "list", cwd=lab.root).stdout == ""


def skill(name):
    """A skill's SKILL.md as the checkout holds it."""
    return (CHECKOUT / "skills" / name / "SKILL.md").read_text()


# What `lane start` refuses to give an agent (#193), as a brief, a rule snippet and a setup, and its refusal:
# a lone CR in a brief whose other line breaks are CRLF, a bidi override in the snippet, a C0 in the setup.
UNCARRIED = {
    "brief": ("Do the\r\nbig\rthing.\r\n", RULE, "", "the brief (--spec) holds U+000D at line 2, column 4"),
    "snippet": (
        "Do the thing.\n",
        "A " + chr(0x202E) + "rule.\n",
        "",
        "the author rule snippet checks-in-services holds U+202E at line 1, column 3",
    ),
    "setup": (
        "Do the thing.\n",
        RULE,
        "make" + chr(0x7),
        "repo app's setup holds U+0007 at line 1, column 5",
    ),
}
