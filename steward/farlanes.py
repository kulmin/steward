"""A lane on another machine, from its home, the machine that holds the lease (DESIGN §6.2): `lane start
--environment`, and `lane send`, `reply` and `retire` of such a lane, each run there over ssh (`hostedlogin`),
or said that it may not have been. Home's own record of the lane (`record`), written before anything is sent,
keeps the start (`request`) not answered yet and the messages (`pending`) not taken yet."""

from __future__ import annotations

import argparse
import hashlib
import json
import shlex
import subprocess
import sys
from pathlib import Path

from steward import (
    children,
    cli,
    config,
    events,
    expect,
    hostedstart,
    laneaction,
    lanelock,
    lanerecord,
    lanes,
    lease,
    log,
    safefiles,
    scrub,
    shapes,
)
from steward.refusals import Refused

# -a: a forwarded agent would lend home's keys to the machine; a link that is down ends the call in 45 s
SSH = ("ssh", "-a", "-x", "-T", "-o", "ClearAllForwardings=yes", "-o", "BatchMode=yes")
SSH += ("-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3")
CUT = 255  # ssh's own exit: it never connected, or the connection ended before the command did
RECORD = {"machine": str, "request": str, "pending": [str]}
# The options of `lane start` the machine is given as they are
OPTIONS = ("kind", "repo", "issue", "pr", "base", "branch", "due", "agent", "model", "effort")


def record(root: Path, lane: str) -> dict | None:
    """Home's record of a lane it sent to another machine, or None for any other."""
    if not lanes.ID.fullmatch(lane):  # in another case, a disk that folds case opens it all the same (#482)
        return None
    path = lanerecord.local_file(root, lane, lanerecord.FAR)
    return shapes.stored(path, RECORD, top=safefiles.local_dir(root))


def _update(root: Path, lane: str, **changes) -> None:
    updated = json.dumps({**(record(root, lane) or {}), **changes})
    safefiles.replace(
        lanerecord.local_file(root, lane, lanerecord.FAR), updated, top=safefiles.local_dir(root)
    )


def _machine(root: Path, name: str) -> config.Machine:
    for machine in config.load(root).machines:
        if machine.name == name:
            return machine
    raise Refused(f"project.toml's [[machines]] names no {name}, so nothing is sent there")


def _ask(root: Path, name: str, *words: str, stdin: bytes = b"") -> tuple[int, str]:
    """Run `steward lane <words>` on the machine `name`, print what it says on stderr, and return its exit
    code, CUT when no whole answer came, and its stdout."""
    machine = _machine(root, name)
    command = shlex.join(["steward", "lane", "--project", machine.root, *words])
    pipes = dict.fromkeys(("stdin", "stdout", "stderr"), subprocess.PIPE)
    with children.group([*SSH, machine.ssh, command], **pipes) as child:
        out, err = child.communicate(stdin)
    for line in err.decode(errors="replace").splitlines():
        print(log.inert(f"{name}: {line}"), file=sys.stderr)
    if child.returncode == CUT:
        # A retire may be an ack's (`inboxcmd`), which names no command to run again
        retire = " ".join(word for word in words if word != "--hosted")
        again = f"`steward lane {retire}`" if words[0] == "retire" else "the same command"
        said = f"{name} gave no whole answer, so it may or may not have done this: once it can be reached, "
        laneaction.say(words[0], f"{said}run {again} again, which finishes it and never does it twice")
    return child.returncode, out.decode(errors="replace")


def _answered(code: int, out: str) -> int:
    for line in out.splitlines():
        print(log.inert(line))
    return 1 if code == CUT else code


def start(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    """The same command and brief again, while no answer to it came, is the same lane, never a second."""
    if args.kind == "gate" or args.head or args.resume or args.agent_stopped or args.hosted:
        raise laneaction.UsageError("--environment takes no gate, --resume or --hosted")
    name, brief = args.environment, cli.read(args.spec, "--spec")
    given = ((option, getattr(args, option)) for option in OPTIONS)
    words = [f"--{option}={value}" for option, value in given if value is not None]
    scrub.check(b"\n".join([*(word.encode() for word in words), brief]))
    refs = {"kind": args.kind, "repo": laneaction.repo(config.load(root), args.repo).name}
    refs |= {"pr": args.pr, "issue": args.issue, "machine": name}
    held = lease.hold(root, environ)
    if held is None:
        raise lease.Unheld("LEASE: this project has none, so no other machine starts a lane for it")
    _machine(root, name)  # and the rules read, before anything is on record
    shared = hostedstart.shared(root, args.kind)
    request = hashlib.sha256(json.dumps([name, *words]).encode() + brief).hexdigest()
    sent = lanerecord.sent(root)
    lane = next((each for each in sent if (record(root, each) or {}).get("request") == request), None)
    if lane is None:
        lane = lanes.new_id(environ)
        _update(root, lane, machine=name, request=request)
    with lanelock.locked(root, lane):
        if not lanes.history(root, lane):  # a start cut off between the two too
            lanes.append(root, lane, "lane.sent", refs, environ, by="root")
        hosted = (lane, held.host, str(held.epoch), hashlib.sha256(brief).hexdigest(), shared)
        code, out = _ask(root, name, "start", *words, "--spec", "-", "--hosted", *hosted, stdin=brief)
        here = code == hostedstart.HERE
        if here:  # its start may be logged failed though its agent runs (tmux answered too late)
            code, shown = _ask(root, name, "show", lane, "--json")
        if here and code == 0:
            status = ((shapes.parsed(shown) or {}).get("lane") or {}).get("status")
            said = f"started on {name} before; its log there says {status}"
            if status == "failed":
                said += (
                    f", though its agent may run: `steward lane retire {lane}`, then run the same command "
                )
                laneaction.say(args.action, f"{said}again, which makes a new id", lane=lane)
                return _answered(1, out)
            laneaction.say(args.action, said, lane=lane)
        if code in (0, hostedstart.USED_UP):
            _update(root, lane, request=None)
        if code == hostedstart.USED_UP:
            said = f"this id starts nothing on {name} any more: do what it says above, then run the same "
            laneaction.say(args.action, f"{said}command again, which makes a new id", lane=lane)
        elif code not in (0, CUT):
            said = f"listed as sent to {name}: run the same command again once the cause above is put right, "
            laneaction.say(args.action, f"{said}or `steward lane retire {lane}`", lane=lane)
    return _answered(code, out)


def tell(root: Path, lane: str, args: argparse.Namespace, body: str, environ: dict[str, str]) -> int:
    """`lane send` or `reply` there. The id a message is given is on record from before it is sent until it
    is taken, so the same one again until then goes under the same id, and is on record there once. A reply
    names its ask, the latest in home's log, which its coordinator saw, as the lane may have asked since."""
    ask = getattr(args, "ask", None)
    content = body.encode(errors="surrogateescape")
    # The text's own sha256 first, by which that machine knows a whole one (`lanecmd._body`)
    same = f"{hashlib.sha256(content).hexdigest()}-{args.action}."
    with lanelock.locked(root, lane):
        found = record(root, lane)
        pending = found.get("pending") or []
        given = next((each for each in pending if each.startswith(f"{same}{ask}." if ask else same)), None)
        if given:
            ask = given.split(".")[1]
        else:
            if args.action == "reply" and not ask:
                state = lanes.read(root, lane)
                if not (ask := state and state.open_ask()):
                    raise Refused(f"lane {lane} has no unanswered ask in the log here yet; --ask names one")
            given = f"{same}{ask or ''}.{events.uuid4()}"
            _update(root, lane, pending=[*pending, given])
        words = (args.action, lane, "--given", given, "--body", "-", *(("--ask", ask) if ask else ()))
        code, out = _ask(root, found["machine"], *words, stdin=content)
        if code == 0:  # any other answer may leave it on record there, undelivered
            said = f"on record on {found['machine']}{f', to ask {ask}' if ask else ''}; the line above says "
            laneaction.say(args.action, f"{said}whether a supervisor runs the lane", lane=lane)
            _update(root, lane, pending=[each for each in pending if each != given])
    return _answered(code, out)


def retire(root: Path, lane: str, environ: dict[str, str], *, agent_stopped: bool, by_hand: bool) -> int:
    """`lane retire` there, also of a lane that never started there, whose id then never does; or,
    `--by-hand`, of one whose machine is gone, recorded here alone."""
    with lanelock.locked(root, lane):
        if by_hand:
            lanes.append(root, lane, "lane.retired", {"by_hand": True}, environ, by="root")
            expect.close_lane(root, environ, lane)
            code, out = 0, f"retired {lane} (by hand: nothing stopped or removed)"
        else:
            stopped = ("--agent-stopped",) if agent_stopped else ()
            code, out = _ask(root, record(root, lane)["machine"], "retire", lane, "--hosted", *stopped)
        if code == 0:
            _update(root, lane, request=None)
    return _answered(code, out)
