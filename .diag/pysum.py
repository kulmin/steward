# ruff: noqa
"""Temporary #416 diagnostic: sums the sitecustomize records by script and steward subcommand."""

import collections
import sys

by = collections.defaultdict(lambda: [0, 0.0])
for line in open(sys.argv[1], errors="replace"):
    try:
        cpu, _, head = line.rstrip("\n").split("\t", 2)
    except ValueError:
        continue
    parts = head.split(" ")
    script = parts[0].rsplit("/", 1)[-1]
    if script == "steward":
        key = "steward " + " ".join(p for p in parts[1:3] if not p.startswith("-"))
    elif "xdist" in head or "pytest" in script:
        key = "pytest " + script
    else:
        key = script
    by[key][0] += 1
    by[key][1] += float(cpu)
total = sum(value[1] for value in by.values())
print(f"python processes {sum(v[0] for v in by.values())} cpu {total:.1f} s")
steward = [v for k, v in by.items() if k.startswith("steward")]
print(f"steward: {sum(v[0] for v in steward)} processes, {sum(v[1] for v in steward):.1f} s")
for key, (count, cpu) in sorted(by.items(), key=lambda item: -item[1][1])[:45]:
    print(f"{cpu:8.1f} s {count:6d} {1000 * cpu / count:7.1f} ms  {key}")
