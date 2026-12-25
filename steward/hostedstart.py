"""`steward lane start --hosted`: a lane started here for the machine that holds the lease, its home, which
names it (DESIGN §6.2). It is `lane start` (`lanestart.start`), given the lane's id, whose lease to ask origin
for, and a brief proven whole."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path

from steward import (
    cli,
    config,
    events,
    laneaction,
    lanebrief,
    lanelock,
    lanerecord,
    lanes,
    lanestart,
    lease,
    plainspawn,
    refusals,
    safefiles,
    startchecks,
)
from steward.log import ERRORS
from steward.refusals import Refused

# What a start's home reads in its exit code, beside 0, started, now or before, and 1 or 2, refused, which may
# be sent again
USED_UP = 5  # its id starts nothing any more
KEPT = 6  # what a retire's home reads: the lane is stopped, its worktree kept


class UsedUp(Refused):
    """The start's lane id starts nothing any more."""


def shared(root: Path, kind: str) -> str:
    """The sha256 of what a start reads of the root both machines sync, `project.toml` and the rules of the
    lane's `kind`: the start's home names its own, so a root that lags or is another's starts nothing."""
    toml = safefiles.contents(root / "project.toml", whose="owner").decode()
    return hashlib.sha256(
        json.dumps([toml, *lanebrief.snippets(config.load(root), kind)]).encode()
    ).hexdigest()


def use_up(root: Path, lane: str) -> None:
    """Before its home retires a lane that never started here: its id then starts nothing here, should a start
    sent before a cut connection still arrive."""
    if not lanes.ID.fullmatch(lane):
        raise laneaction.UsageError(f"--hosted: the lane is not one steward writes: {lane!r}")
    with lanelock.locked(root, lane):
        if path := _unreadable(root, lane):
            raise Refused(
                f"lane {lane}'s launch record ({path}) cannot be read, so nothing is stopped or retired: "
                "stop its agent, unmount whatever is mounted in its worktree, remove that and the record "
                "yourself, then retire it with --by-hand"
            )
        if lanerecord.record(root, lane) is None and lanes.read(root, lane) is None:
            lanerecord.write_record(root, lane, {"backend": "plain", "launched": False, "retired": True})


def _unreadable(root: Path, lane: str) -> Path | None:
    """Where the lane's launch record is, when it is there and cannot be read."""
    path = lanerecord.record_path(root, lane)
    return path if lanerecord.record(root, lane) is None and os.path.lexists(path) else None


def start(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    try:
        return _start(root, args, environ)
    except UsedUp as error:
        laneaction.say(args.action, *refusals.parts(error))
        return USED_UP


def _start(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    """One agent per lane id, however often or at once its home sends the start: under the lane's lock from
    before the look at its launch record until the start's end, so a repeat finds the record and changes
    nothing, whatever the lease or the memory says by then. Any later and a repeat would be refused as a start
    is, which logs the live lane failed. The brief is read before the lock, so a connection that hangs halfway
    through it holds nothing."""
    lane, home, epoch, digest, synced = args.hosted
    for name, value, form in (
        ("lane", lane, lanes.ID),
        ("home", home, events.HOST_ID),
        ("epoch", epoch, lease.EPOCH),
        ("sha256", digest, lease.DIGEST),
        ("shared", synced, lease.DIGEST),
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
        if path := _unreadable(root, lane):
            raise UsedUp(
                f"lane {lane} was started here before and its launch record ({path}) cannot be read, so its "
                "agent may run and nothing is started or changed: once none of it runs here, start its work "
                "under a new lane id"
            )
        # Started on another machine, whose log is here, or here on Orca, as no hosted start is
        if (record and record["backend"] != "plain") or (record is None and lanes.read(root, lane)):
            raise UsedUp(
                f"lane {lane} was started before, not by a hosted start here, and an id starts once, so "
                "nothing is started: start this work under a new lane id"
            )
        if record is None:
            try:
                same, why = shared(root, args.kind) == synced, ("they differ",)
            except ERRORS as error:  # a rule not here yet, say
                same, why = False, refusals.parts(error)
            if not same:
                raise refusals.Refusal(
                    f"project.toml and the {args.kind} rules in {root} are not its home's, so nothing is "
                    "started: the folder has not synced here yet, or this root is not the one its home "
                    "syncs; send the start again once it has: ",
                    *why,
                )
            try:
                code = lanestart.start(root, args, environ, hosted=hosted)
            except (*ERRORS, ValueError) as error:
                if not os.path.lexists(lanerecord.record_path(root, lane)):
                    raise
                laneaction.say(args.action, *refusals.parts(error), lane=lane)
                code = 1
            if not code or not os.path.lexists(lanerecord.record_path(root, lane)):
                return code
            record = lanerecord.record(root, lane) or {}  # refused once on record, its id is used up: below
    # Never by `launched`, which is set before anything starts, nor by the pid alone, which a relaunch that
    # tmux did not answer takes off the record of a lane that `ran`
    ended, stopped, state = "", "", lanes.read(root, lane)
    status = "retired" if record.get("retired") else state and state.status
    if not (record.get("supervisor") or {}).get("pid") and not record.get("ran"):
        silent = plainspawn.unresolved(record)
        ended = (
            "while tmux gave no answer, so its agent may have started" if silent else "before its agent ran"
        )
        ended, stopped = f"'s start ended here {ended}", "" if silent else " --agent-stopped"  # may be asked
    elif status in ("retired", "stopped") or (status == "failed" and not state.outcome):  # its start's
        ended = f" is logged {status} here, its outcome {(state and state.outcome) or '-'}"
    if ended:
        retire = f"retire it here (`steward lane retire {lane}{stopped}`), then "
        raise UsedUp(
            f"lane {lane}{ended}, and an id starts once: "
            f"{'' if record.get('retired') else retire}start its work under a new lane id"
        )
    laneaction.say(args.action, "already here, so nothing is started or changed", lane=lane)
    print(lane)
    return 0
