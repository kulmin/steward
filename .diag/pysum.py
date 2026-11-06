# ruff: noqa
"""Temporary #416 diagnostic: mean own CPU per steward subcommand and inside each wrapped function."""

import collections
import sys

rows = collections.defaultdict(list)
for line in open(sys.argv[1], errors="replace"):
    fields = line.rstrip("\n").split("\t")
    if len(fields) >= 4:
        rows[fields[0]].append(fields[1:])
total_all = 0.0
for name, items in sorted(rows.items(), key=lambda item: -sum(float(f[0]) for f in item[1])):
    n = len(items)
    total = sum(float(f[0]) for f in items)
    total_all += total
    imports = sum(float(f[1]) for f in items)
    keys = collections.Counter()
    counts = collections.Counter()
    for f in items:
        for part in f[3:]:
            key, _, value = part.partition("=")
            cpu, _, count = value.partition("/")
            keys[key] += float(cpu)
            counts[key] += int(count)
    detail = "  ".join(
        f"{key} {1000 * cpu / n:.1f}ms/{counts[key] / n:.0f}" for key, cpu in keys.most_common(12)
    )
    print(
        f"{name:24} n={n:4d} total {1000 * total / n:6.1f} ms  start+imports {1000 * imports / n:5.1f} ms  {detail}"
    )
print(f"all steward own CPU {total_all:.1f} s")
