# ruff: noqa
"""Temporary #416 diagnostic: own CPU of a steward process inside chosen functions, logged at exit."""

import atexit
import os
import subprocess
import sys
import time

TARGETS = [
    ("dispatch", "planted"),
    ("dispatch", "git"),
    ("dispatch", "linked"),
    ("dispatch", "walked"),
    ("dispatch", "source_git"),
    ("events", "_identity"),
    ("events", "real"),
    ("events", "append"),
    ("lease", "hold"),
    ("lease", "current"),
    ("cache", "refresh"),
    ("config", "load"),
    ("scrub", "found"),
    ("cli", "build_parser"),
    ("orca", "call"),
    ("lanecmd", "_check_names"),
    ("events", "contents"),
]
spent, calls = {}, {}


def _wrap(key, original):
    def wrapped(*args, **kwargs):
        began = time.process_time()
        try:
            return original(*args, **kwargs)
        finally:
            spent[key] = spent.get(key, 0.0) + time.process_time() - began
            calls[key] = calls.get(key, 0) + 1

    return wrapped


def install(started, imported):
    import importlib

    for module_name, name in TARGETS:
        module = importlib.import_module(f"steward.{module_name}")
        original = getattr(module, name)
        wrapped = _wrap(f"{module_name}.{name}", original)
        for loaded in list(sys.modules.values()):
            if getattr(loaded, "__name__", "").startswith("steward"):
                for attr, value in list(vars(loaded).items()):
                    if value is original:
                        setattr(loaded, attr, wrapped)
    child = subprocess.Popen._execute_child
    subprocess.Popen._execute_child = _wrap("spawn", child)
    setup = time.process_time()

    def dump():
        try:
            words = [word for word in sys.argv[1:3] if not word.startswith("-")]
            fields = [
                " ".join(words),
                f"{time.process_time():.4f}",
                f"{imported - started:.4f}",
                f"{setup:.4f}",
            ]
            fields += [f"{key}={spent[key]:.4f}/{calls[key]}" for key in spent]
            fd = os.open("/tmp/diag416.log", os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o666)
            os.write(fd, ("\t".join(fields) + "\n").encode())
            os.close(fd)
        except BaseException:
            pass

    atexit.register(dump)
