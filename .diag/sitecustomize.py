# ruff: noqa
"""Temporary #416 diagnostic: each Python process appends its own CPU seconds and argv head at exit."""

import atexit
import os
import sys


def _record():
    try:
        times = os.times()
        head = " ".join(str(part).replace("\t", " ").replace("\n", " ") for part in sys.argv[:4])
        line = f"{times.user + times.system:.4f}\t{os.getpid()}\t{head}\n".encode()
        fd = os.open("/tmp/pyacct.log", os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o666)
        os.write(fd, line)
        os.close(fd)
    except BaseException:
        pass


atexit.register(_record)
