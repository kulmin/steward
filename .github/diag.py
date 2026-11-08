"""DIAGNOSTIC (#441), removed before merge: summarise per-process and per-row CPU, and lane start profiles."""

import collections
import glob
import io
import pstats
import sys

diag, profiles = sys.argv[1], sys.argv[2]
with open(diag) as file:
    lines = [line.split() for line in file]
kinds = collections.defaultdict(lambda: [0, 0.0, 0.0, 0.0])
commands = collections.defaultdict(lambda: [0, 0.0, 0.0, 0.0, collections.Counter()])
rows, files = [], collections.defaultdict(lambda: [0, 0.0, 0.0, 0.0])
for parts in lines:
    if len(parts) < 5:
        continue
    kind = parts[0]
    if kind == "row":
        wall, own, children = map(float, parts[1:4])
        rows.append((wall, own, children, parts[5]))
        entry = files[parts[5].split("::")[0]]
        entry[0] += 1
        entry[1] += wall
        entry[2] += own
        entry[3] += children
        continue
    if kind == "worker":
        continue
    start, imported, own, children = map(float, parts[1:5])
    command = f"{kind} {parts[5] if len(parts) > 5 else ''}"
    kinds[kind][0] += 1
    kinds[kind][1] += imported
    kinds[kind][2] += own
    kinds[kind][3] += children
    entry = commands[command]
    entry[0] += 1
    entry[1] += imported
    entry[2] += own
    entry[3] += children
    if len(parts) > 6:
        for pair in parts[6].split(","):
            name, _, count = pair.rpartition("=")
            entry[4][name] += int(count)
print("kind count imported own children")
for kind, (n, i, o, c) in kinds.items():
    print(f"{kind:10} {n:7} {i:9.1f} {o:9.1f} {c:9.1f}")
print("\ncommands: count own imported children, per process: spawned")
for name, (n, i, o, c, spawned) in sorted(commands.items(), key=lambda kv: -kv[1][2] - kv[1][3])[:25]:
    top = ", ".join(f"{k} {v / n:.1f}" for k, v in spawned.most_common(14))
    print(f"{n:6} {o:7.1f} {i:7.1f} {c:7.1f}  {name}\n        {top}")
total = [sum(r[i] for r in rows) for i in range(3)]
print(f"\nrows {len(rows)}: wall {total[0]:.1f} own {total[1]:.1f} children {total[2]:.1f}")
print("\nper file: rows wall own children cpu/wall")
for path, (n, w, o, c) in sorted(files.items(), key=lambda kv: -kv[1][2] - kv[1][3]):
    print(f"{n:5} {w:8.1f} {o:8.1f} {c:8.1f} {(o + c) / w if w else 0:5.2f}  {path}")
print("\ntop 50 rows by cpu (own + waited children): wall own children")
for wall, own, children, name in sorted(rows, key=lambda r: -r[1] - r[2])[:50]:
    print(f"{wall:7.2f} {own:7.2f} {children:7.2f}  {name}")
print("\ntop 30 rows by wall minus cpu")
for wall, own, children, name in sorted(rows, key=lambda r: -(r[0] - r[1] - r[2]))[:30]:
    print(f"{wall:7.2f} {own:7.2f} {children:7.2f}  {name}")
dumps = glob.glob(f"{profiles}/*.prof")
if dumps:
    stats = pstats.Stats(dumps[0])
    for dump in dumps[1:]:
        stats.add(dump)
    stats.files = []
    for order in ("tottime", "cumulative"):
        out = io.StringIO()
        stats.stream = out
        stats.sort_stats(order).print_stats(60)
        print(f"\nprofile of {len(dumps)} lane start/retire, by {order}\n{out.getvalue()}")
