# ruff: noqa
"""Temporary #416 diagnostic: profiles each steward process and dumps it at exit, by subcommand."""

import atexit
import cProfile
import time
import os
import sys

_profile = cProfile.Profile(time.process_time)
_profile.enable()


def _dump():
    try:
        _profile.disable()
        if sys.argv and sys.argv[0].endswith("/steward"):
            words = [word for word in sys.argv[1:3] if not word.startswith("-")]
            name = "_".join(words) or "none"
            _profile.dump_stats(f"/tmp/prof416/{name}.{os.getpid()}.prof")
    except BaseException:
        pass


atexit.register(_dump)
