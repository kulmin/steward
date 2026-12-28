"""What each action of `steward lane` runs (`ACTIONS`): the function of its own module, or the one here. Its
options are `lanecmd`'s, and what the actions share is `laneaction`'s."""

from __future__ import annotations

import argparse
import hashlib
import sys
import time
from collections.abc import Mapping
from pathlib import Path

from steward import (
    cli,
    config,
    dispatch,
    environment,
    expect,
    farlanes,
    hostedstart,
    keep,
    laneaction,
    lanerecord,
    laneremove,
    laneretire,
    laneshow,
    lanestart,
    log,
    plainsupervise,
    redispatch,
    refusals,
)
from steward.log import recordable
from steward.project import working_dir
from steward.refusals import Refusal, Refused, Written

NO_REPLY = 3  # `lane ask` waited and no reply came: resume with `lane ask --resume <id>` later


def _body(text: str, given: str | None = None) -> str:
    """The body, refused when empty or only whitespace (`cli.filled`). Read from stdin for -, as UTF-8 under
    any locale, as the brief is (`startchecks.checked`), and a byte that is not stays a surrogate escape. One
    `given` an id has the sha256 the id starts with: a connection cut halfway through it ends stdin as its
    end does, and the rest would then never be taken."""
    if text == "-":
        body = cli.stdin("give --body the text itself").decode(errors="surrogateescape")
    else:
        body = cli.filled(text, "--body")
    if given and given.partition("-")[0] != hashlib.sha256(body.encode(errors="surrogateescape")).hexdigest():
        raise Refused(
            "the text is not the one --given names, so it may be cut off and is not taken: send it again"
        )
    return body


def _backend(root: Path, lane: str, environ: Mapping[str, str]) -> dispatch.DispatchBackend:
    """The lane's own side: the backend recorded on its `lane.started`, which it keeps for its whole life."""
    name = laneaction.state(root, lane).started.get("backend") or "plain"
    if name not in laneaction.BACKENDS:  # a newer steward's, or a forged start's
        raise Refusal(f"lane {lane}'s start names a backend this steward does not have: ", Written(name))
    return laneaction.BACKENDS[name](root, environ)


def _own_lane(root: Path, environ: Mapping[str, str]) -> str:
    """Inside a lane: the lane `environment.role` names."""
    lane = environment.role(environ, working_dir(), root, lanerecord.records(root))[1]
    if not lane:
        raise Refused("not in a lane: STEWARD_LANE is unset and the cwd is in no lane's worktree")
    return lane


def send(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    # a blank body is refused whatever the lane
    body, lane = _body(args.body, args.given), lanerecord.resolve(root, args.lane)
    if farlanes.record(root, lane):
        return farlanes.tell(root, lane, args, body, environ)
    # Orca's message id
    print(log.inert(laneaction.owner_backend(root, lane, environ).send(lane, body, args.given)))
    return 0


def reply(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    body, lane = _body(args.body, args.given), lanerecord.resolve(root, args.lane)
    if args.ask is not None:
        cli.filled(args.ask, "--ask")
    if farlanes.record(root, lane):
        return farlanes.tell(root, lane, args, body, environ)
    state = laneaction.state(root, lane)
    known = state.given(args.given)  # whose ask it answered, so none may be open
    ask = args.ask or (state.messages[known]["data"].get("ask") if known else state.open_ask())
    if ask is None:
        raise Refused(f"lane {args.lane} has no unanswered ask")
    if ask not in state.asks:
        raise Refused(f"lane {args.lane} has no ask {ask}")
    print(log.inert(laneaction.owner_backend(root, lane, environ).reply(lane, ask, body, args.given)))
    return 0


def retire(
    root: Path,
    lane: str,
    environ: dict[str, str],
    *,
    agent_stopped: bool = False,
    by_hand: bool = False,
    keep_scratch: bool | None = None,
    hosted: bool = False,
) -> int:
    """`lane retire` of `lane`, as its options say; the ack of its done too (`inboxack`)."""
    lane = lanerecord.resolve(root, lane)
    if far := farlanes.record(root, lane):
        if keep_scratch is False:
            raise Refused(laneremove.ELSEWHERE.format(lane=lane, machine=far["machine"]))
        if keep_scratch:
            raise Refused(
                f"lane {lane} runs on another machine, where nothing would name a folder kept there: have it "
                "push or report what must outlive it, then retire it without --keep-scratch"
            )
        return farlanes.retire(root, lane, environ, agent_stopped=agent_stopped, by_hand=by_hand)
    if hosted:
        hostedstart.use_up(root, lane)
    try:
        said = laneretire.retire(
            root, lane, agent_stopped, environ, by_hand=by_hand, keep_scratch=keep_scratch
        )
        print(log.inert(said))
        code = 0
    except laneretire.Kept as kept:
        said = recordable(*refusals.parts(kept))
        print(
            log.inert(f"steward lane retire: stopped {lane}, not retired{kept.held}: {said}"), file=sys.stderr
        )
        code = hostedstart.KEPT if hosted else 1
    # On every return, "already retired" too: a lane retired before retire closed them, or a retire cut off
    # after its event, would otherwise keep its expectations open and OVERDUE for good.
    expect.close_lane(root, environ, lane)
    return code


def done(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    return _report(root, environ, "lane.done", {"outcome": args.outcome, "body": _body(args.body)})


def heartbeat(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    return _report(root, environ, "lane.heartbeat", {"phase": args.phase})


def escalate(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    return _report(root, environ, "lane.escalation", {"body": _body(args.body)})


def _report(root: Path, environ: dict[str, str], kind: str, data: dict) -> int:
    lane = _own_lane(root, environ)
    print(log.inert(_backend(root, lane, environ).report(lane, kind, data)), flush=True)  # Orca's message id
    keep.save(root, environ, lane, kind)  # last, as it may be cut off
    return 0


def ask(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    lane = _own_lane(root, environ)
    backend = _backend(root, lane, environ)
    state = laneaction.state(root, lane)
    if args.resume is not None:
        if args.resume not in state.asks:
            raise Refused(f"lane {lane} has no ask {args.resume}")
        ask_id = args.resume
    else:
        options = [option.strip() for option in (args.options or "").split(",") if option.strip()]
        ask_id = backend.ask(lane, cli.filled(args.question, "--question"), options)
        print(log.inert(ask_id), flush=True)  # before any wait: a kill during the wait never loses the id
    # An agent this steward has no wait for, a newer steward's or a forged start's, waits for no reply here
    agent = state.started.get("agent")
    wait = args.wait if args.wait is not None else config.load(root).ask_wait.get(agent, 0)
    deadline = time.monotonic() + wait
    while True:
        reply = backend.answer(lane, ask_id, max(0.0, deadline - time.monotonic()))
        if reply is not None and "held" not in reply:
            print(_said(reply["text"]), flush=True)
            backend.mark_read(lane, [reply["id"]], "ask")  # only once printed: a kill before keeps it unread
            return 0
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            get = f"get it with `steward lane ask --resume {ask_id}` or `steward lane check`"
            said = f"no reply yet; {get}"
            if reply is not None:  # here, but its text is in a blob that syncs apart from it (DESIGN §2)
                said = f"{_named(reply)} waits for its blob to sync here; {get}: {reply['held']}"
            print(log.inert(f"steward lane ask: {recordable(said)}"), file=sys.stderr)
            return NO_REPLY
        time.sleep(min(0.2, remaining))


def check(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    lane = _own_lane(root, environ)
    backend = _backend(root, lane, environ)
    unread = backend.check(lane)
    shown = [message for message in unread if "held" not in message]
    for message in shown:  # what Orca or another lane wrote
        print(_said(f"{_named(message)}: {message['text']}"))
    sys.stdout.flush()
    backend.mark_read(lane, [message["id"] for message in shown], "check")  # only once printed
    if held := unread[len(shown) :]:
        waits = f"{_named(held[0])} waits for its blob to sync here"
        said = f"{waits}, and every later one with it (check again): {held[0]['held']}"
        print(log.inert(f"steward lane check: {recordable(said)}"), file=sys.stderr)
    return 0


def _named(message: dict) -> str:
    """A message as the lane acts on it: a reply by its ask, the id `lane ask --resume` takes."""
    if message["kind"] == "lane.reply":
        return f"reply to {message['data'].get('ask')}"
    return f"message {message['id']}"


def _said(text: str) -> str:
    """What Orca or another lane wrote, as `lane ask` and `lane check` print it: each line inert, and each
    after the first indented, as `inbox` shows a delivery, so no line of it reads as one steward printed."""
    return "\n  ".join(map(log.inert, text.splitlines()))


def supervise(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    return plainsupervise.supervise(root, args.lane, environ, relaunch=args.relaunch)


ACTIONS = {
    "start": lambda root, args, environ: (
        farlanes if args.environment is not None else hostedstart if args.hosted else lanestart
    ).start(root, args, environ),
    "list": laneshow.list_lanes,
    "show": laneshow.show,
    "send": send,
    "reply": reply,
    "retire": lambda root, args, environ: retire(
        root,
        args.lane,
        environ,
        agent_stopped=args.agent_stopped,
        by_hand=args.by_hand,
        keep_scratch=args.keep_scratch,
        hosted=args.hosted,
    ),
    "redispatch": redispatch.redispatch,
    "done": done,
    "heartbeat": heartbeat,
    "escalate": escalate,
    "ask": ask,
    "check": check,
    "supervise": supervise,
}
