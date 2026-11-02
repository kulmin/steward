# ruff: noqa
import os
import resource
import time

import pytest

OUT = os.environ.get("PROBE_OUT")


def cpu():
    mine, kids = resource.getrusage(resource.RUSAGE_SELF), resource.getrusage(resource.RUSAGE_CHILDREN)
    return mine.ru_utime + mine.ru_stime, kids.ru_utime + kids.ru_stime


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_protocol(item, nextitem):
    began, (mine, kids) = time.monotonic(), cpu()
    yield
    wall, (mine2, kids2) = time.monotonic() - began, cpu()
    if OUT:
        with open(os.path.join(OUT, f"rows-{os.getpid()}.tsv"), "a") as out:
            out.write(f"{wall:.3f}\t{mine2 - mine:.3f}\t{kids2 - kids:.3f}\t{item.nodeid}\n")


def pytest_runtest_logreport(report):
    if OUT and os.environ.get("PYTEST_XDIST_WORKER"):
        with open(os.path.join(OUT, f"phases-{os.getpid()}.tsv"), "a") as out:
            out.write(f"{report.when}\t{report.duration:.3f}\t{report.nodeid}\n")
