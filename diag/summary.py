# ruff: noqa
import collections
import glob
import sys

out = sys.argv[1]
rows = []
for path in glob.glob(f"{out}/rows-*.tsv"):
    for line in open(path):
        wall, mine, kids, node = line.rstrip("\n").split("\t")
        rows.append((float(wall), float(mine), float(kids), node))
wall, mine, kids = (sum(r[i] for r in rows) for i in range(3))
print(
    f"rows {len(rows)} wall {wall:.0f} s, pytest's own cpu {mine:.0f} s, its waited children's {kids:.0f} s"
)
phases = collections.defaultdict(float)
slow_teardown = []
for path in glob.glob(f"{out}/phases-*.tsv"):
    for line in open(path):
        when, duration, node = line.rstrip("\n").split("\t")
        phases[when] += float(duration)
        if when == "teardown":
            slow_teardown.append((float(duration), node))
print("phases:", {k: round(v, 1) for k, v in phases.items()})
slow_teardown.sort(reverse=True)
print("== slowest teardowns")
for d, node in slow_teardown[:15]:
    print(f"{d:6.2f} {node}")
print(
    "teardowns over 0.5 s:",
    sum(1 for d, _ in slow_teardown if d > 0.5),
    "total",
    round(sum(d for d, _ in slow_teardown if d > 0.5), 1),
)
files = collections.defaultdict(lambda: [0.0, 0.0, 0.0, 0])
for w, m, k, node in rows:
    f = files[node.split("::")[0]]
    f[0] += w
    f[1] += m
    f[2] += k
    f[3] += 1
for name, (w, m, k, n) in sorted(files.items(), key=lambda x: -x[1][0]):
    print(f"{w:7.1f} wall {m:6.1f} own {k:6.1f} kids {n:5d} rows  {name}")
families = collections.defaultdict(lambda: [0.0, 0.0, 0.0, 0])
for w, m, k, node in rows:
    f = families[node.split("[")[0]]
    f[0] += w
    f[1] += m
    f[2] += k
    f[3] += 1
print("== families by wall minus cpu")
for name, (w, m, k, n) in sorted(families.items(), key=lambda x: -(x[1][0] - x[1][1] - x[1][2]))[:40]:
    print(f"{w - m - k:6.1f} idle {w:6.1f} wall {m:5.1f} own {k:5.1f} kids {n:3d}  {name}")
