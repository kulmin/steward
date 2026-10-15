"""The cache rebuild time on 100,000 events (DESIGN §3 expects a rebuild to be fast at this scale).

Marked slow, so CI skips it; run it with `pytest -m slow -s` and record the number in the PR.
"""

import json
import os
import time

import pytest

from steward import cache, events
from steward.clock import Hlc

EVENTS, HOSTS, DAYS = 100_000, 2, 50


@pytest.mark.slow
def test_rebuild_of_100k_events(project):
    start = 1_792_000_000_000
    per_file = EVENTS // (HOSTS * DAYS)
    for host in range(HOSTS):
        directory = events.log_dir(project) / f"host{host}-0000"
        directory.mkdir()
        for day in range(DAYS):
            lines = []
            for number in range(per_file):
                wall = start + day * 86_400_000 + number * 800 + host
                event = {
                    "v": 1,
                    "id": f"{host}{day:03d}{number:06d}",
                    "ts": "2026-10-16T00:00:00.000Z",
                    "hlc": str(Hlc(wall, 0)),
                    "host": directory.name,
                    "epoch": 0,
                    "actor": "lane:lane_01J",
                    "kind": "lane.heartbeat",
                    "subject": f"pr:{number % 40}",
                    "data": {"text": f"phase implementing, step {number}", "spec": "blob:" + "0" * 64},
                }
                lines.append(json.dumps(event, separators=(",", ":")))
            (directory / f"{Hlc(start + day * 86_400_000, 0).date()}.jsonl").write_text(
                "\n".join(lines) + "\n"
            )

    started = time.perf_counter()
    connection = cache.refresh(project, os.environ, rebuild=True)
    elapsed = time.perf_counter() - started
    assert connection.execute("SELECT count(*) FROM events").fetchone()[0] == EVENTS
    print(f"\nrebuild of {EVENTS} events: {elapsed:.2f}s")
