"""A lane on another machine, from its home, the machine that holds the lease (DESIGN §6.2): `lane start
--environment`, and `lane send`, `reply` and `retire` of such a lane, each run there over ssh (`hostedlogin`),
or said that it may not have been. Home's own record of the lane (`record`), written before anything is sent,
keeps the start (`request`) until it is answered 0 or 5 and each message (`pending`) until 0, so that the same
command again is the same one, and whether its done is `acked` (`inboxack`); its retire drops it."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import shlex
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

from steward import (
    children,
    cli,
    config,
    events,
    expect,
    gate,
    gitfetch,
    hostedstart,
    laneaction,
    lanelock,
    lanemodel,
    lanerecord,
    laneretire,
    lanes,
    lease,
    locks,
    log,
    safefiles,
    scrub,
    shapes,
    startchecks,
)
from steward.refusals import Refused, escaped

# -a: a forwarded agent would lend home's keys to the machine; a link that is down ends the call in 45 s
SSH = ("ssh", "-a", "-x", "-T", "-o", "ClearAllForwardings=yes", "-o", "BatchMode=yes")
SSH += ("-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3")
CUT = 255  # ssh's own exit: it never connected, or the connection ended before the command did
RECORD = {"machine": str, "request": str, "pending": [str], "acked": bool}
# The options of `lane start` the machine is given as they are
OPTIONS = ("kind", "repo", "issue", "pr", "head", "base", "branch", "due", "agent", "model", "effort")


def record(root: Path, lane: str) -> dict | None:
    """Home's record of a lane it sent to another machine, or None for any other."""
    if not lanes.ID.fullmatch(lane):  # in another case, a disk that folds case opens it all the same (#482)
        return None
    path = lanerecord.local_file(root, lane, lanerecord.FAR)
    return shapes.stored(path, RECORD, top=safefiles.local_dir(root))


def rewrite(root: Path, lane: str, changes: dict | None, read: Callable = record) -> None:
    """Change home's record of the lane, or drop it for None (`lanerecord.rewrite`)."""
    path = lanerecord.local_file(root, lane, lanerecord.FAR)
    lanerecord.rewrite(root, lane, path, "record of the machine it is on", read, changes)


def _kept(root: Path, lane: str) -> dict:
    """`record`, under the lane's lock: a retire may have dropped it while the caller waited for that."""
    if found := record(root, lane):
        return found
    raise Refused(f"lane {lane} was retired meanwhile, so nothing is sent")


def _machine(root: Path, name: str) -> config.Machine:
    for machine in config.load(root).machines:
        if machine.name == name:
            return machine
    raise Refused(f"project.toml's [[machines]] names no {name}, so nothing is sent there until it does")


def _ask(root: Path, name: str, *words: str, stdin: bytes = b"") -> int:
    """Run `steward lane <words>` on the machine `name`, print what it says, and return its exit code, or 1
    when no whole answer came."""
    machine = _machine(root, name)
    command = shlex.join(["steward", "lane", "--project", machine.root, *words])
    pipes = dict.fromkeys(("stdin", "stdout", "stderr"), subprocess.PIPE)
    with children.group([*SSH, machine.ssh, command], **pipes) as child:
        out, err = child.communicate(stdin)
    for line in err.decode(errors="replace").splitlines():
        print(log.inert(f"{name}: {line}"), file=sys.stderr)
    for line in out.decode(errors="replace").splitlines():
        # A retire's line on the lane's folder (`laneremove.folder`): its path and command are that machine's
        print(log.inert(f"{name}: {line}" if ", its folder " in line else line))
    if child.returncode == CUT:
        again, gone = "the same command", ""
        if words[0] == "retire":  # maybe an ack's (`inboxack`), which names no command to run again
            again = f"`steward lane {' '.join(word for word in words if word != '--hosted')}`"
            # Never for one only cut off: its agent would run on there
            gone = f"; if {name} is gone for good, `steward lane retire {words[1]} --by-hand`"
        elif words[0] == "reply":  # the lane may ask again, which the same command would then answer
            again += f" with --ask {words[-1]}"
        said = f"{name} gave no whole answer, so it may or may not have done this: once it can be reached, "
        laneaction.say(words[0], f"{said}run {again} again, which finishes it and never does it twice{gone}")
        return 1
    return child.returncode


def start(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    """The same command and brief again is the same lane until answered 0 or 5, or the lane is retired."""
    resumed = args.resume is not None or args.agent_stopped
    if resumed or args.hosted:
        raise laneaction.UsageError("--environment takes no --resume or --hosted")
    startchecks.check_head(args)
    project = config.load(root)
    name, brief = args.environment, cli.read(args.spec, "--spec")
    laneaction.check_utf8(args, *OPTIONS)
    given = ((option, getattr(args, option)) for option in OPTIONS)
    words = [f"--{option}={value}" for option, value in given if value is not None]
    scrub.check(b"\n".join([*(word.encode() for word in words), brief]))
    request = hashlib.sha256(json.dumps([name, *words]).encode() + brief).hexdigest()
    repo = laneaction.repo(project, args.repo)
    refs = {"kind": args.kind, "repo": repo.name, "pr": args.pr, "issue": args.issue, "machine": name}
    held = lease.hold(root, environ)
    if held is None:
        raise lease.Unheld("LEASE: this project has none, so no other machine starts a lane for it")
    _machine(root, name)  # and the rules read, before anything is on record
    shared = hostedstart.shared(root, args.kind)
    pr, branch = None if args.kind in config.PR_READERS else args.pr, None  # the PR whose branch it works on
    if pr is not None:
        with contextlib.suppress(*log.ERRORS):  # with no clone or access here, the PR's number tells
            url = gitfetch.origin_url(root / "src" / repo.name, repo.slug)
            branch = escaped(gitfetch.pr_branch(root / "src" / repo.name, url, pr))
    lock, cause = lanerecord.state_dir(root) / "sent.lock", "steward cannot take the lock of sent lanes"
    with locks.locked(lock, top=safefiles.local_dir(root), cause=cause):  # so the same at once is one lane
        sent = lanerecord.sent(root)
        same = (each for each in sent if (record(root, each) or {}).get("request") == request)
        # Another home may have retired it by hand, and nothing would list its agent
        lane = next((each for each in same if lanes.status(root, each) != "retired"), None)
        # A new one, or one cut off before its `lane.sent`, so before anything was sent. Any other goes on as
        # it was sent, maybe before a start needed a model and an effort (#890)
        new = lane is None or not lanes.history(root, lane)
        if new:
            _, model, effort = lanemodel.chosen(project, args)  # as there, before anything is on record
            refs |= {"model": model, "effort": effort}
        if pr is not None:  # one sent again too: another may have taken the PR since
            lanes.untaken(root, repo.name, pr, branch, own=lane)
        # One sent again too, until the log here shows its start: its own verdict must not refuse it
        if args.kind == "gate" and not (lane and lanes.read(root, lane)):
            gate.breaker(root, repo, args.pr)
        if lane is None:
            lane = lanes.new_id(environ)
            rewrite(root, lane, {"machine": name, "request": request}, lambda *_: {})  # a new one
        if new:
            lanes.append(root, lane, "lane.sent", refs, environ, by="root")
    with lanelock.locked(root, lane):
        _kept(root, lane)
        hosted = (lane, held.host, str(held.epoch), hashlib.sha256(brief).hexdigest(), shared)
        code = _ask(root, name, "start", *words, "--spec", "-", "--hosted", *hosted, stdin=brief)
        if code in (0, hostedstart.USED_UP):
            rewrite(root, lane, {"request": None})
        if code:
            again, retire = "run the same command again", f"`steward lane retire {lane}`"
            steps = f"{again}, or, to change the command, run {retire} first, which drops this one"
            if code == hostedstart.USED_UP:  # home's log may show it live, which refuses a new one on its PR
                steps = f"{retire} drops this one; then {again}, which makes a new id"
            said = f"listed as sent to {name}: once the above is done, {steps}"
            laneaction.say(args.action, said, lane=lane)
    return code


def tell(root: Path, lane: str, args: argparse.Namespace, body: str, environ: dict[str, str]) -> int:
    """`lane send` or `reply` there, on record there once however often it is sent. A reply names its ask, the
    latest open one in home's log, which its coordinator saw, as the lane may have asked since; else the
    latest, which that machine knows the same reply to. Its id is made of its text and that ask; a message's
    is new, and on record from before it is sent until that machine answers 0 for it, so the same one again
    goes under it, and home then says that it was the one sent before."""
    content = body.encode(errors="surrogateescape")
    scrub.check(content)
    text = hashlib.sha256(content).hexdigest()  # by which that machine knows a whole one (`lanerun._body`)
    with lanelock.locked(root, lane):
        found, ask = _kept(root, lane), None
        pending = found.get("pending") or []
        if args.action == "reply":
            state = lanes.read(root, lane)
            ask = args.ask or (state and (state.open_ask() or next(reversed(state.asks), None)))
            if not ask:
                raise Refused(f"lane {lane} has no ask in the log here yet; --ask names one")
            given = f"{text}-{ask}"
        else:
            given = next((each for each in pending if each.startswith(text)), f"{text}-{events.uuid4()}")
            rewrite(root, lane, {"pending": sorted({*pending, given})})
        words = (args.action, lane, "--given", given, "--body", "-", *(("--ask", ask) if ask else ()))
        code = _ask(root, found["machine"], *words, stdin=content)
        if code == 0:  # any other answer may leave it on record there, undelivered
            said = f"on record on {found['machine']}{f', to ask {ask}' if ask else ''}; the line above says "
            said += "whether a supervisor runs the lane"
            if given in pending:
                said += "; this is the message sent before, so the same command again sends a new one"
            laneaction.say(args.action, said, lane=lane)
            rewrite(root, lane, {"pending": [each for each in pending if each != given]})
    return code


def retire(root: Path, lane: str, environ: dict[str, str], *, agent_stopped: bool, by_hand: bool) -> int:
    """`lane retire` there, also of a lane that never started there, whose id then never does; or,
    `--by-hand`, of one whose machine is gone. Then home logs it itself, after all of the lane it has seen,
    whatever that machine's clock says, and drops its record, so nothing connects for the lane again."""
    with lanelock.locked(root, lane):
        machine, stopped = _kept(root, lane)["machine"], ("--agent-stopped",) if agent_stopped else ()
        code = 0 if by_hand else _ask(root, machine, "retire", lane, "--hosted", *stopped)
        if code == 0:
            if by_hand:
                print(laneretire.by_hand_alone(root, lane, environ))
            else:
                lanes.append(root, lane, "lane.retired", {"machine": machine}, environ, by="root")
            expect.close_lane(root, environ, lane)
            rewrite(root, lane, None)
        elif code == hostedstart.KEPT:  # so no drain retires it again before that machine's log is here
            rewrite(root, lane, {"acked": False})
            code = 1
    return code
