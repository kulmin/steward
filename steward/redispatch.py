"""`steward lane redispatch`: a fresh lane started in place of one `handoff --park` parked."""

from __future__ import annotations

import argparse
import shlex
from pathlib import Path

from steward import (
    config,
    eventread,
    gitrun,
    laneaction,
    lanelock,
    lanerecord,
    lanes,
    lanestart,
    park,
    shapes,
)
from steward.refusals import Marked, Refusal, Refused, Written

# What a `lane.parked` holds, each also None, as `laneretire._parked` writes it: the commit origin's branch of
# the lane was at, which its park checked holds its HEAD, and its report. All else a redispatch starts the
# lane from is its root `lane.started`'s (`park.briefed`).
PARKED = {"head": str, "report": str}


def redispatch(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    """Start a fresh lane in place of a parked one, on this machine, from what root recorded of it in the log
    (DESIGN §2): its kind, repo, PR, issue, agent, model, effort and brief, from its `lane.started`, the model
    and effort unless `--model` and `--effort` name others; after the redispatch preamble, which names the
    report its `lane.parked` records; on its branch, from its base, a PR's read from origin (`pr_branch`), at
    exactly the head that event records, or, on no branch, the one it started at, or the one `--head` names;
    a gate on the head its brief names, which `--head` cannot change; in a fresh worktree
    (`lanestart.start`). Only a lane the vouch record vouches for
    (`park.vouched`), from the start whose digest it carries, as a lane may write the log, and only once:
    the start uses the vouch up before it starts the agent, recording the new lane on it; a start cut off
    before that refuses, by the new lane's record (`redispatching`), until that lane is retired. Under its
    lock, so one redispatch of it runs at a time here; the lease lets one machine at a time start lanes."""
    if args.head is not None and not gitrun.SHA.fullmatch(args.head):
        raise laneaction.UsageError(f"--head must be a full commit SHA, not {args.head!r}")
    old = lanerecord.resolve(root, args.lane, owner=False)
    if not lanerecord.NAME.fullmatch(old):  # before its lock, a file of its name, and any line that names it
        lists = "; name one that `steward now` lists"
        named = Marked((f"steward redispatches only a lane id it writes, which this is not{lists}",))
        raise Refusal(*named.marked("The id", Written(shlex.quote(old))))
    with lanelock.locked(root, old):
        state, (digest, used) = laneaction.state(root, old), park.vouched(root).get(old, (None, None))
        if used:  # its start, which holds this lock, launched an agent or never will (`launched`)
            launched = (lanerecord.record(root, used) or {}).get("launched", True)
            if launched and not any(  # a start cut off before its `lane.redispatched`: logged now
                row["kind"] == "lane.redispatched"
                and row["actor"] == "root"
                and lanes.event_data(row).get("as") == used
                for row in lanes.history(root, old)
            ):
                lanes.append(root, old, "lane.redispatched", {"as": used}, environ, by="root")
            follow = (
                f"it carries the work, so follow it with `steward lane show {used}`"
                if launched
                else f"its start launched no agent, so retire it with `steward lane retire {used}`, then "
                "start a lane for its work with `steward lane start`"
            )
            raise Refused(f"lane {old} is redispatched already, as lane {used}; {follow}")
        # A start of its redispatch cut off before it used the vouch, so before it launched an agent
        if left := sorted(
            (lane, launch["launched"])
            for lane, launch in lanerecord.records(root).items()
            if launch.get("redispatching") == old and not launch.get("retired")
        ):
            (new, launched), *_ = left
            raise Refused(
                f"lane {old}'s redispatch as lane {new} was cut off before it used the vouch, so before its "
                f"agent could start (its launch record: launched {str(launched).lower()}); retire that lane "
                f"with `steward lane retire {new}`, then redispatch lane {old} again"
            )
        if state.status != "parked":
            follow = (
                f"its park was cut off before it recorded it parked; `steward lane retire {old}` records "
                "that, then redispatch it again"
                if park.unrecorded(root, old, lanerecord.record(root, old))
                else f"follow it with `steward lane show {old}`, which shows the lane redispatched in its "
                "place too, and, for a lane parked on another machine, its park once Syncthing has brought it"
            )
            raise Refused(
                f"lane {old} is {state.status}, not parked, so nothing of it waits for a redispatch; {follow}"
            )
        if digest is None:  # `steward resume` records it from the release it takes the lease over from
            raise Refused(
                f"lane {old} is no lane this host's vouch record holds, which `steward resume` fills from "
                "the release it takes the lease over from, so steward starts nothing from it; run `steward "
                "resume` here until it finishes, which is safe again, then redispatch the lane again; if "
                "that still refuses, no release vouched for it: start a lane for its work with `steward lane "
                "start`"
            )
        started, spec = park.briefed(
            root, old, digest, "; once Syncthing has brought it, redispatch the lane again"
        )
        parked, kind = state.parked, started.get("kind")
        # As steward writes each: the agent, which a plain start runs, one of steward's own. The vouch
        # carries the start, so one this steward cannot run waits for one that can, never a `lane start`
        # while a release may carry the vouch on to a redispatch elsewhere
        if not (
            shapes.fits(started, park.STARTED)
            and kind in config.LANE_KINDS
            and started.get("agent") in config.AGENTS
        ):
            raise Refused(
                f"lane {old}'s start in the log names what this steward does not start, so steward starts "
                "nothing from it; redispatch it with a steward that starts that kind and agent"
            )
        gate, pr = kind == "gate", started.get("pr")
        if gate and args.head is not None:
            raise laneaction.UsageError(
                f"--head is not for a gate: lane {old}'s brief names the head it gates; to gate another "
                "head, start a gate with a brief of its own (`steward lane start --kind gate`)"
            )
        # A park steward never writes is a lane's, in root's form: no head or report is taken from it
        if not (
            shapes.fits(parked, PARKED)
            and gitrun.SHA.fullmatch(parked.get("head") or "")
            and (parked.get("report") is None or eventread.ID.fullmatch(parked["report"]))
        ):
            if started.get("branch") and args.head is None:
                raise Refused(
                    f"lane {old}'s park in the log is not one steward writes, so steward takes no head "
                    "from it; redispatch it with `--head <its branch's head>` once you have checked what "
                    "that holds"
                )
            parked = {}
        # On no branch, the PR's head it started at: its worktree may have been at any commit as it parked
        head = args.head or (parked["head"] if started.get("branch") else started.get("head"))
        report = parked.get("report")
        read = f"its report first (`steward report show {report}`)" if report else "what it found (no report)"
        resumed = (
            f"# Redispatch of lane {old}\n\nThis lane carries on with the work of lane {old}, which `steward "
            "handoff --park` parked once origin held its commits, so the project could move to "
            f"another machine. Your worktree is at {head}, where it stopped. Read {read} and its done report "
            f"(`steward lane show {old}`); then go on from there with its brief, below, in a report of your "
            "own."
        )
        options = {"kind": kind, "repo": started.get("repo"), "issue": started.get("issue"), "pr": pr}
        options |= {"head": head if gate else None, "branch": None if gate or pr else started.get("branch")}
        options |= {
            "action": args.action,
            "agent": started["agent"],
            "model": args.model or started.get("model"),
            "effort": args.effort or started.get("effort"),
        }
        options |= {
            "base": started.get("base"),
            "resume": None,
            "agent_stopped": False,
            "due": None,
            "spec": None,
        }
        return lanestart.start(
            root, argparse.Namespace(**options), environ, park.Redispatch(old, digest, spec, resumed, head)
        )
