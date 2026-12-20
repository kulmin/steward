"""What the tests of the check runner share: a check declared in project.toml (`declare`), a tick of it in
this process (`ticks`), the wait for a run's leader to exit (`exited`), the check transitions the log holds
(`transitions`), and a runner that keeps nothing of another test's (`own_process`)."""

import contextlib

import pytest
from helpers import soon

from steward import cache, checks, renewal


def ticks(root, runs, until, what):
    """Tick the runner in this process, as `steward watch checks` would, until `until()` holds after one."""

    def ticked():
        checks._tick(root, runs.environ, 0.05, runs)
        return until()

    soon(ticked, what)


def exited(child):
    """Wait until the runner's own look sees `child`, a run's leader, exited, which leaves it unreaped."""
    soon(lambda: checks._exited(child), "exit of the run's leader")


@pytest.fixture(autouse=True)
def own_process(monkeypatch):
    """Each test's runner keeps nothing of another's, as each has a process of its own."""
    monkeypatch.setattr(renewal, "KEPT", {})


def declare(root, *entries):
    """Append a `[[checks]]` entry to project.toml for each (name, group, script, interval, timeout)."""
    with (root / "project.toml").open("a") as file:
        for name, group, script, interval, timeout in entries:
            file.write(
                f'\n[[checks]]\nname = "{name}"\ngroup = "{group}"\ncommand = ["./{script}"]\n'
                f"interval = {interval}\ntimeout = {timeout}\n"
            )


def transitions(root):
    """Every check transition the log at `root` holds, in its order: what a relay would print of them."""
    with contextlib.closing(cache.refresh(root)) as connection:
        rows = connection.execute(
            "SELECT subject, kind, text FROM events WHERE kind LIKE 'check.%' ORDER BY hlc, host, id"
        )
        return [tuple(row) for row in rows]
