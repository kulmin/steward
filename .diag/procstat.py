# ruff: noqa
"""Temporary #416 diagnostic: /proc/stat cpu seconds and forks; `procstat.py <before.json>` prints the delta."""

import json
import os
import sys

tick = os.sysconf("SC_CLK_TCK")
fields = {}
for line in open("/proc/stat"):
    parts = line.split()
    if parts[0] == "cpu":
        names = ["user", "nice", "system", "idle", "iowait", "irq", "softirq", "steal"]
        fields.update({name: int(value) / tick for name, value in zip(names, parts[1:])})
    elif parts[0] == "processes":
        fields["forks"] = int(parts[1])
if len(sys.argv) > 1:
    before = json.load(open(sys.argv[1]))
    print("procstat delta:", {key: round(fields[key] - before[key], 1) for key in fields})
else:
    print(json.dumps(fields))
