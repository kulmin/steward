# ruff: noqa
"""Temporary #416 diagnostic: puts the diag416 hook into the launcher of the tree given."""

import pathlib
import sys

path = pathlib.Path(sys.argv[1], "bin", "steward")
text = path.read_text()
hook = (
    "from steward.cli import main\n\nimport time as _diag_time\n\n"
    'sys.path.insert(0, os.path.join(sys.path[0], ".diag"))\nimport diag416\n\n'
    "diag416.install(0.0, _diag_time.process_time())\n"
)
assert text.count("from steward.cli import main\n") == 1
path.write_text(text.replace("from steward.cli import main\n", hook))
