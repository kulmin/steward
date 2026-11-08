"""DIAGNOSTIC (#441), removed before merge: summarise per-process CPU and pytest durations."""

import collections
import re
import sys

diag, durations = sys.argv[1], sys.argv[2]
kinds = collections.defaultdict(lambda: [0, 0.0, 0.0, 0.0, 0.0])
commands = collections.defaultdict(lambda: [0, 0.0, 0.0])
with open(diag) as file:
    lines = file.readlines()
for line in lines:
    parts = line.split()
    if len(parts) < 5:
        continue
    kind, start, imported, own, children = parts[0], *map(float, parts[1:5])
    command = parts[5] if len(parts) > 5 else ""
    entry = kinds[kind]
    entry[0] += 1
    if kind == "worker":
        entry[1] += start + imported
        entry[3] += own + children
        continue
    entry[1] += start
    entry[2] += imported
    entry[3] += own
    entry[4] += children
    c = commands[f"{kind} {command}"]
    c[0] += 1
    c[1] += own
    c[2] += imported
print("kind count start imported own children")
for kind, (n, s, i, o, ch) in kinds.items():
    print(f"{kind:10} {n:7} {s:9.1f} {i:9.1f} {o:9.1f} {ch:9.1f}")
print("\ntop commands: count own-cpu imported-at")
for name, (n, o, i) in sorted(commands.items(), key=lambda kv: -kv[1][1])[:40]:
    print(f"{n:6} {o:8.1f} {i:8.1f} {o / n * 1000:7.1f} ms/each  {name}")

files = collections.defaultdict(lambda: collections.Counter())
tests = collections.Counter()
pattern = re.compile(r"^([0-9.]+)s (setup|call|teardown)\s+(tests/[^:]+)::(\S+)")
with open(durations) as file:
    lines = file.readlines()
for line in lines:
    line = re.sub(r"^\S+Z ", "", line.strip())
    m = pattern.match(line)
    if m:
        seconds, phase, path, test = float(m[1]), m[2], m[3], m[4]
        files[path][phase] += seconds
        files[path]["n_" + phase] += 1
        function = re.sub(r"\[.*", "", test)
        tests[f"{path}::{function}"] += seconds
print("\nper file: setup call teardown total (rows)")
total = collections.Counter()
for path, c in sorted(
    files.items(), key=lambda kv: -sum(v for k, v in kv[1].items() if not k.startswith("n_"))
):
    t = c["setup"] + c["call"] + c["teardown"]
    total.update({"setup": c["setup"], "call": c["call"], "teardown": c["teardown"]})
    print(f"{c['setup']:8.1f} {c['call']:8.1f} {c['teardown']:8.1f} {t:8.1f} ({c['n_call']}) {path}")
print(f"{total['setup']:8.1f} {total['call']:8.1f} {total['teardown']:8.1f} all")
print("\ntop 60 test functions (all params summed)")
for name, s in tests.most_common(60):
    print(f"{s:8.1f} {name}")
