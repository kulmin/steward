# ruff: noqa
"""Temporary #416 diagnostic: per row wall, own CPU, children's CPU, sleep and cache.refresh cost."""

import json
import os
import resource
import sys
import time

import pytest

OUT = os.environ["DIAG_OUT"]
rows = []
now = {"sleep": 0.0, "refresh_calls": 0, "refresh_cpu": 0.0, "refresh_wall": 0.0, "wait_wall": 0.0}
_sleep = time.sleep


def sleep(seconds):
    began = time.monotonic()
    try:
        return _sleep(seconds)
    finally:
        now["sleep"] += time.monotonic() - began


time.sleep = sleep


def pytest_sessionstart(session):
    from steward import cache

    original = cache.refresh

    def refresh(*args, **kwargs):
        cpu, wall = time.thread_time(), time.monotonic()
        try:
            return original(*args, **kwargs)
        finally:
            now["refresh_calls"] += 1
            now["refresh_cpu"] += time.thread_time() - cpu
            now["refresh_wall"] += time.monotonic() - wall

    cache.refresh = refresh


def _cpu(who):
    usage = resource.getrusage(who)
    return usage.ru_utime + usage.ru_stime


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_protocol(item, nextitem):
    lab = sys.modules.get("lanefixtures")
    if lab and not getattr(lab.Lab.wait, "probed", False):
        original = lab.Lab.wait

        def wait(self, *args, **kwargs):
            began = time.monotonic()
            try:
                return original(self, *args, **kwargs)
            finally:
                now["wait_wall"] += time.monotonic() - began

        wait.probed = True
        lab.Lab.wait = wait
    before = dict(now)
    me, kids, wall = _cpu(resource.RUSAGE_SELF), _cpu(resource.RUSAGE_CHILDREN), time.monotonic()
    yield
    row = {
        "id": item.nodeid,
        "wall": time.monotonic() - wall,
        "self": _cpu(resource.RUSAGE_SELF) - me,
        "kids": _cpu(resource.RUSAGE_CHILDREN) - kids,
    }
    row.update({key: now[key] - before[key] for key in now})
    rows.append(row)


def pytest_sessionfinish(session):
    worker = os.environ.get("PYTEST_XDIST_WORKER")
    if worker:
        with open(os.path.join(OUT, f"{worker}.json"), "w") as file:
            json.dump(rows, file)
