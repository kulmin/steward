# ruff: noqa
"""Temporary #416 diagnostic: merged profiles per steward subcommand, top functions by own and total time."""

import collections
import pathlib
import pstats
import sys

groups = collections.defaultdict(list)
for path in pathlib.Path(sys.argv[1]).glob("*.prof"):
    groups[path.name.split(".")[0]].append(str(path))
for name in ["lane_start", "lane_retire", "lane_done", "lane_show"]:
    files = groups.get(name, [])
    if not files:
        continue
    print(f"===== {name}: {len(files)} processes")
    stats = pstats.Stats(*files)
    stats.sort_stats("cumulative").print_stats(45)
    stats.sort_stats("tottime").print_stats(30)
