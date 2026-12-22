"""`steward lane start --hosted`: a lane started here for the machine that holds the lease, its home, which
names it (DESIGN §6.2). It is `lane start` (`lanestart.start`), given the lane's id, whose lease to ask origin
for, and a brief proven whole."""

from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path

from steward import (
    cli,
    events,
    laneaction,
    lanelock,
    lanerecord,
    lanes,
    lanestart,
    lease,
    plainspawn,
    startchecks,
)
from steward.refusals import Refused


def start(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    """One agent per lane id, however often or at once its home sends the start: under the lane's lock from
    before the look at its launch record until the start's end, so a repeat finds the record and changes
    nothing, whatever the lease or the memory says by then. Any later and a repeat would be refused as a start
    is, which logs the live lane failed. The brief is read before the lock, so a connection that hangs halfway
    through it holds nothing."""
    lane, home, epoch, digest = args.hosted
    for name, value, form in (
        ("lane", lane, lanes.ID),
        ("home", home, events.HOST_ID),
        ("epoch", epoch, lease.EPOCH),
        ("sha256", digest, lease.DIGEST),
    ):
        if not form.fullmatch(value):
            raise laneaction.UsageError(f"--hosted: <{name}> is not one steward writes: {value!r}")
    content = cli.read(args.spec, "--spec")
    if hashlib.sha256(content).hexdigest() != digest:
        raise Refused(
            f"the brief (--spec) is not whole: the {len(content)} bytes that came do not have the sha256 "
            "--hosted names, so nothing is started; send the start again"
        )
    hosted = startchecks.Hosted(lane, (home, int(epoch)), content.decode(errors="surrogateescape"))
    with lanelock.locked(root, lane):
        record = lanerecord.record(root, lane)
        if record is None and os.path.lexists(path := lanerecord.record_path(root, lane)):
            raise Refused(
                f"lane {lane} was started here before and its launch record ({path}) cannot be read, so its "
                "agent may run and nothing is started or changed: once none of it runs here, start its work "
                "under a new lane id"
            )
        # Started on another machine, whose log is here, or here on Orca, as no hosted start is
        if (record and record["backend"] != "plain") or (record is None and lanes.read(root, lane)):
            raise Refused(
                f"lane {lane} was started before, not by a hosted start here, and an id starts once, so "
                "nothing is started: start this work under a new lane id"
            )
        if record is None:
            return lanestart.start(root, args, environ, hosted=hosted)
    # Never by `launched`, which is set before anything starts, nor by the pid alone, which a relaunch that
    # tmux did not answer takes off the record of a lane that `ran`
    if not (record.get("supervisor") or {}).get("pid") and not record.get("ran"):
        ended, stopped = "before its agent ran", " --agent-stopped"  # which its retire may ask
        if plainspawn.unresolved(record):
            ended, stopped = "while tmux gave no answer, so its agent may have started", ""
        retire = f"retire it here (`steward lane retire {lane}{stopped}`), then "
        raise Refused(
            f"lane {lane}'s start ended here {ended}, and an id starts once: "
            f"{'' if record.get('retired') else retire}start its work under a new lane id"
        )
    laneaction.say(args.action, "already here, so nothing is started or changed", lane=lane)
    print(lane)
    return 0
