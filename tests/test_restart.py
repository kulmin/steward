"""What a restart shares (`restart`): which version is newer, and the lock that keeps a restart and a lane
start or retire apart, which a lane's own report never takes (#631)."""

import ctypes
import shlex
import subprocess
import sys

import pytest
from helpers import CHECKOUT
from lanefixtures import CHOSEN, plain_lab

from steward import lanerecord, restart


@pytest.mark.parametrize(
    ("installed", "running", "newer"),
    [
        ("1.4.10", "1.4.9", True),  # in numbers, not as text
        ("2.0", "1.9.9", True),
        ("1.4.9", "1.4.10", False),  # a downgrade
        ("1.4.10", "1.4.10", False),
        ("1.4.310-rc1", "1.4.309", False),  # of another shape
        ("abc", "1.4.309", False),
        ("1.4.310", None, False),
    ],
)
def test_only_a_newer_version_in_numbers_is_restarted_onto(installed, running, newer):
    assert restart.newer(installed, running) is newer


@pytest.fixture
def lab(project, tmp_path, fake_bin, monkeypatch, made):
    yield from plain_lab(project, tmp_path, fake_bin, monkeypatch, made)


def test_a_lane_start_and_retire_wait_while_a_restart_runs(lab):
    # A restart holds the lock alone, which each holds shared from its first step that a restart would break,
    # so none runs then; the restarts of `restartwatch` wait for each in turn (`held_off`).
    lane = []

    def started():
        return list(lanerecord.state_dir(lab.root).glob("*.launch.json"))

    def retired():
        return lanerecord.record(lab.root, lane[0]).get("retired")

    for argv, done in [
        (["lane", "start", *CHOSEN, "--kind", "author", "--issue", "1", "--spec", "-"], started),
        (["lane", "retire"], retired),
    ]:
        with restart.holding([lab.root]) as alone:
            assert alone
            command = subprocess.Popen(
                [CHECKOUT / "bin" / "steward", *argv, *lane],
                cwd=lab.root,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            command.stdin.write("Do the thing.")
            command.stdin.close()
            with pytest.raises(subprocess.TimeoutExpired):
                command.wait(timeout=2)
            assert not done()
        assert command.wait(timeout=60) == 0, command.stderr.read()
        assert done()
        lane = lane or [command.stdout.read().split()[-1]]


# A Codex lane's sandbox on Linux, as the permission profile of its launch (`plainargv.launch_args`) has Codex
# grant it, by Landlock, as Codex's own: what follows the lab's calls and the call number runs where it writes
# only what the profile grants, and /dev/null. /tmp, which holds the lab's root as it holds no real root, is
# not granted, as in the live probe of #633's gate (codex-cli 0.177.4, a root outside /tmp).
SANDBOX = r"""
import ctypes, json, os, sys, tomllib

calls, number, *command = sys.argv[1:]
argv = json.load(open(os.path.join(calls, number + ".json")))["argv"]
(table,) = (arg.split("=", 1)[1] for arg in argv if arg.startswith("permissions.steward.filesystem="))
named = {":workspace_roots": os.getcwd(), ":tmpdir": os.environ.get("TMPDIR"), ":slash_tmp": None}
granted = [
    named.get(path, path)
    for path, access in tomllib.loads(f"table = {table}")["table"].items()
    if access == "write" and named.get(path, path)
]


class Ruleset(ctypes.Structure):
    _fields_ = [("handled_access_fs", ctypes.c_uint64)]


class Beneath(ctypes.Structure):  # packed in the kernel: its 12 bytes at these offsets
    _fields_ = [("allowed_access", ctypes.c_uint64), ("parent_fd", ctypes.c_int32)]


libc = ctypes.CDLL(None, use_errno=True)
abi = libc.syscall(444, None, 0, 1)  # landlock_create_ruleset's version query
# Every write: a file's, a removal, a making of each kind, a rename across directories, a truncation
writes = sum(1 << bit for bit in (1, 4, 5, 6, 7, 8, 9, 10, 11, 12, *[13][: abi >= 2], *[14][: abi >= 3]))
ruleset = libc.syscall(444, ctypes.byref(Ruleset(writes)), ctypes.sizeof(Ruleset), 0)
for path, allowed in [*((path, writes) for path in granted), ("/dev/null", writes & (1 << 1 | 1 << 14))]:
    if os.path.exists(path):
        descriptor = os.open(path, os.O_PATH)
        assert libc.syscall(445, ruleset, 1, ctypes.byref(Beneath(allowed, descriptor)), 0) == 0, path
assert libc.prctl(38, 1, 0, 0, 0) == 0 and libc.syscall(446, ruleset, 0) == 0  # no new privileges; restrict
os.execvp(command[0], command)
"""


def test_a_plain_codex_lane_reports_from_its_sandbox_while_a_restart_runs(lab):
    # A lane's report holds nothing a restart takes: a plain Codex lane's sandbox cannot write
    # `local/monitors`, where the restart lock is, and its report only appends to the log, which no restart
    # breaks, so it reports from its sandbox, while a restart runs too (#631, #633's gate round 2).
    if not sys.platform.startswith("linux") or ctypes.CDLL(None).syscall(444, None, 0, 1) < 1:
        pytest.skip("this kernel has no Landlock, the sandbox Codex runs a lane in on Linux")
    lab.configure(backend="plain", agent="codex")
    go, sandbox = lab.tmp / "go", lab.tmp / "sandbox.py"
    sandbox.write_text(SANDBOX)
    sandboxed = f"{shlex.quote(sys.executable)} {sandbox} {lab.calls} $1 steward"
    lab.set_behaviour(
        f"""
        while [ ! -e {go} ]; do sleep 0.05; done
        {sandboxed} lane heartbeat --phase testing
        {sandboxed} lane ask --question "ok?" --wait 0
        {sandboxed} lane done --outcome succeeded --body done
        """
    )
    lane = lab.started("--kind", "author")
    with restart.holding([lab.root]) as alone:
        assert alone
        go.touch()
        lab.wait_kind(lane, "lane.done")
    assert [kind for kind in lab.kinds(lane) if kind in ("lane.heartbeat", "lane.ask", "lane.done")] == [
        "lane.heartbeat",
        "lane.ask",
        "lane.done",
    ]
