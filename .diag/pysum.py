# ruff: noqa
"""Temporary #416 diagnostic: py-spy raw samples by process kind, and top functions per kind."""

import collections
import re
import sys

kinds = collections.Counter()
inclusive = collections.defaultdict(collections.Counter)
leaf = collections.defaultdict(collections.Counter)


def kind(root):
    text = root.split(":", 1)[-1]
    if "bin/steward" in text:
        words = [w for w in text.split("bin/steward", 1)[1].strip(' "').split()[:2] if not w.startswith("-")]
        return "steward " + " ".join(words)
    for name in ("fakeorca", "xdist", "execnet", "pytest", "claude", "codex", "gh"):
        if name in text:
            return name
    return text[:60]


for line in open(sys.argv[1], errors="replace"):
    stack, _, count = line.rstrip("\n").rpartition(" ")
    if not count.isdigit():
        continue
    frames = stack.split(";")
    name = kind(frames[0])
    n = int(count)
    kinds[name] += n
    clean = [re.sub(r":\d+\)", ")", frame) for frame in frames[1:]]
    for frame in set(clean):
        inclusive[name][frame] += n
    if clean:
        leaf[name][clean[-1]] += n
total = sum(kinds.values())
print(f"samples {total}")
for name, n in kinds.most_common(40):
    print(f"{n:8d} {100 * n / total:5.1f}% {name}")
for name in ["steward lane start", "steward lane retire", "steward lane show", "xdist", "fakeorca"]:
    n = kinds.get(name)
    if not n:
        continue
    print(f"===== {name}: {n} samples; inclusive")
    for frame, m in inclusive[name].most_common(70):
        print(f"{100 * m / n:5.1f}% {frame}")
    print(f"----- {name}: leaf")
    for frame, m in leaf[name].most_common(30):
        print(f"{100 * m / n:5.1f}% {frame}")
