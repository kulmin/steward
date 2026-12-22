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


# Imports the standard library's modules its first line names, then each module of steward its second line
# names in a fork of its own, and fails naming those that did not import, each one's traceback before it
IMPORTS = """
import importlib, os, sys
standard, ours = (line.split() for line in sys.stdin)
for name in standard:
    importlib.import_module(name)
failed = []
for name in ours:
    if os.fork() == 0:
        importlib.import_module(name)
        os._exit(0)
    if os.wait()[1]:
        failed.append(name)
if failed:
    sys.exit(f"not imported on their own: {failed}")
"""


def test_every_module_imports_on_its_own():
    """Each module imported first, in a fork of a Python without steward: a cycle that `cli`'s order hides
    breaks any command or new module that imports in another order."""
    imported = {name for path in shipped_sources() for name in imported_names(path)}
    standard = sorted(name for name in imported if name.partition(".")[0] != "steward")
    ours = [
        f"steward.{path.stem}"
        for path in sorted((CHECKOUT / "steward").glob("*.py"))
        if not path.stem.endswith("__")  # the package itself, and __main__, which runs steward
    ]
    run = subprocess.run(
        [sys.executable, "-c", IMPORTS],
        input=f"{' '.join(standard)}\n{' '.join(ours)}",
        cwd=CHECKOUT,
        capture_output=True,
        text=True,
        timeout=TIMEOUT,
    )
    assert run.returncode == 0, run.stderr
