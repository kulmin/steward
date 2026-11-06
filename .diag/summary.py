# ruff: noqa
"""Temporary #416 diagnostic: totals, per file and the top rows of the probe's records."""

import collections
import json
import pathlib
import sys

rows = [row for path in pathlib.Path(sys.argv[1]).glob("*.json") for row in json.loads(path.read_text())]
keys = ["wall", "self", "kids", "sleep", "refresh_calls", "refresh_cpu", "refresh_wall", "wait_wall"]
print("rows", len(rows))
print("totals", {key: round(sum(row[key] for row in rows), 1) for key in keys})
files = collections.defaultdict(lambda: collections.Counter())
for row in rows:
    files[row["id"].split("::")[0]].update({key: row[key] for key in keys} | {"n": 1})
print(f"{'file':32} {'n':>5} " + " ".join(f"{key[:11]:>11}" for key in keys))
for name, total in sorted(files.items(), key=lambda item: -item[1]["wall"]):
    print(f"{name:32} {total['n']:5d} " + " ".join(f"{total[key]:11.1f}" for key in keys))
families = collections.defaultdict(lambda: collections.Counter())
for row in rows:
    families[row["id"].split("[")[0]].update({key: row[key] for key in keys} | {"n": 1})
for key in ["wall", "self", "kids", "sleep", "refresh_cpu"]:
    print(f"== top 25 families by {key}")
    for name, total in sorted(families.items(), key=lambda item: -item[1][key])[:25]:
        print(
            f"{total[key]:7.1f} n={total['n']:3d} wall={total['wall']:6.1f} self={total['self']:6.1f} "
            f"kids={total['kids']:6.1f} sleep={total['sleep']:6.1f} refresh={total['refresh_cpu']:5.1f} {name}"
        )
