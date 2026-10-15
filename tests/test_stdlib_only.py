"""Ratchet: steward runs on a bare Python 3.11+, so nothing it ships imports outside the standard library."""

import ast
import sys
from pathlib import Path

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
