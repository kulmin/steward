"""What the tests of a lane's start and retire share: the memory a start leaves free (`DEFAULT`,
`ONE_STARTED`), and a retired lane's open expectation closed by retiring it again
(`assert_retired_again_closes`)."""

from helpers import steward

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
