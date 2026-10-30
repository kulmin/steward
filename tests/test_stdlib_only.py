"""Ratchets on what steward imports: it runs on a bare Python 3.11+, so nothing it ships imports outside the
standard library, and each module imports on its own, in no cycle that one import order hides."""

import ast
import subprocess
import sys
from pathlib import Path

from helpers import TIMEOUT

CHECKOUT = Path(__file__).resolve().parent.parent
ALLOWED = sys.stdlib_module_names | {"steward"}


def shipped_sources():
    yield from sorted((CHECKOUT / "steward").rglob("*.py"))
    yield CHECKOUT / "bin" / "steward"
    yield CHECKOUT / "install"


def imported_names(path):
    for node in ast.walk(ast.parse(path.read_text(), filename=str(path))):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            yield node.module


def test_runtime_imports_only_the_standard_library():
    outside = {
        f"{path.relative_to(CHECKOUT)}: {name}"
        for path in shipped_sources()
        for name in imported_names(path)
        if name.partition(".")[0] not in ALLOWED
    }
    assert not outside


def test_every_module_imports_on_its_own():
    """Each module imported first in a fresh interpreter: a cycle that `cli`'s order hides breaks any command
    or new module that imports in another order."""
    names = [f"steward.{path.stem}" for path in sorted((CHECKOUT / "steward").glob("*.py"))]
    runs = {
        name: subprocess.Popen([sys.executable, "-c", f"import {name}"], cwd=CHECKOUT, stderr=subprocess.PIPE)
        for name in names
        if not name.endswith("__")  # the package itself, and __main__, which runs steward
    }
    errors = {
        name: run.communicate(timeout=TIMEOUT)[1].decode().splitlines()[-1:] for name, run in runs.items()
    }
    assert {name: errors[name] for name, run in runs.items() if run.returncode} == {}
