import os
import subprocess
import sys
from pathlib import Path

CHECKOUT = Path(__file__).resolve().parent.parent

FIXTURES = CHECKOUT / "tests" / "fixtures"
# The fake Orca CLI's behaviours: answer the worker-list probe with recorded output, fail it, or hang; or
# be `fakeorca.py`, which keeps state in $FAKE_ORCA_STATE.
ORCA_FAKES = {
    "answers": f'case "$*" in *run-current*) cat "{FIXTURES}/orca/run-current.json";; '
    f'*check*) cat "{FIXTURES}/orca/check-all.json";; *) cat "{FIXTURES}/orca/worker-list.json";; esac',
    "fails": "exit 1",
    "hangs": "exec sleep 60",
    "stateful": f'exec "{sys.executable}" "{CHECKOUT / "tests" / "fakeorca.py"}" "$@"',
}


def skill(name):
    """A skill's SKILL.md as the checkout holds it."""
    return (CHECKOUT / "skills" / name / "SKILL.md").read_text()


def write_script(path, body):
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)
    return path


def steward(*args, cwd=None, env=None, stdin=None, text=True, timeout=None):
    """Run the launcher, as a user does; `env` adds to (or overrides) the test's environment."""
    return subprocess.run(
        [CHECKOUT / "bin" / "steward", *args],
        capture_output=True,
        text=text,
        cwd=cwd,
        env={**os.environ, **(env or {})},
        input=stdin,
        timeout=timeout,
    )
