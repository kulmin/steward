import subprocess
from pathlib import Path

CHECKOUT = Path(__file__).resolve().parent.parent

# The fake Orca CLI's behaviours: answer the worker-list probe, fail it, or hang until killed.
ORCA_FAKES = {"answers": 'echo "[]"', "fails": "exit 1", "hangs": "exec sleep 60"}


def write_script(path, body):
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)
    return path


def steward(*args, cwd=None):
    """Run the launcher, as a user does."""
    return subprocess.run([CHECKOUT / "bin" / "steward", *args], capture_output=True, text=True, cwd=cwd)
