"""`steward lane …`: start, steer and retire lanes (the coordinator), and report from inside one (a lane)."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections.abc import Mapping
from pathlib import Path

from steward import (
    cache,
    cli,
    config,
    dispatch,
    environment,
    expect,
    laneaction,
    lanerecord,
    laneretire,
    lanes,
    lanestart,
    log,
    plainsupervise,
    plaintmux,
    redispatch,
    refusals,
    shapes,
)
from steward.log import ERRORS, recordable
from steward.project import resolve, working_dir
from steward.refusals import Refusal, Refused, Written

LANE_HELP = "the lane id, or its Orca dispatch id"
NO_REPLY = 3  # `lane ask` waited and no reply came: resume with `lane ask --resume <id>` later


def configure(parser: argparse.ArgumentParser) -> None:
    from steward.cli import global_options

    actions = parser.add_subparsers(title="actions", dest="action", metavar="<action>", required=True)

    def action(name: str, help: str, description: str | None = None) -> argparse.ArgumentParser:
        return actions.add_parser(
            name, parents=[global_options()], help=help, description=description or help[0].upper() + help[1:]
        )

    start = action(
        "start",
        "start a lane: worktree, then the agent with the brief (coordinator)",
        "Start a lane. Steward makes the lane id, prepares the worktree (a gate checks out exactly --head of "
        "PR --pr; any other lane with --pr checks out the PR's branch, an author with --resume the commits a "
        "stopped lane left on it; a lane without --pr gets --branch, new at the fetched --base, or the local "
        "branch of that name when --base has all its commits) and launches the agent with the project "
        "preamble (which has it run the repo's setup first), the lane contract, the brief from --spec, and "
        "the rule snippets of the lane kind. The worktree is under local/worktrees/ of the project root, and "
        "dispatch.backend picks where the agent runs: Orca (an Orca worker, the worktree shown in Orca; "
        "`auto` in an Orca terminal) or plain (a headless agent under a steward supervisor). A chosen "
        "backend that does not answer refuses the start. It prints the lane id.",
    )
    start.add_argument("--kind", required=True, choices=config.LANE_KINDS)
    start.add_argument("--repo", help="the repo, as named in project.toml (default: the only one)")
    start.add_argument("--issue", type=int, help="the issue the lane works on")
    start.add_argument(
        "--pr", type=int, help="the PR: a gate reviews its --head, any other lane works on its branch"
    )
    start.add_argument("--head", help="a gate's exact PR head SHA (required with --kind gate)")
    start.add_argument("--base", help="the remote branch a new branch starts from (default: the repo's)")
    start.add_argument(
        "--branch",
        help=f"the branch of a lane without --pr: the project's [lanes] branch_prefix "
        f"({config.DEFAULT_BRANCH_PREFIX} unless set) and {config.lane_branch('')[1]} "
        "(default: the prefix and the lane id)",
    )
    start.add_argument(
        "--resume",
        metavar="<lane>",
        help="an author lane on --pr whose agent stopped with unpushed commits: the new lane takes them over",
    )
    start.add_argument(
        "--agent-stopped",
        action="store_true",
        help="with --resume: you stopped its agent, which steward could not stop or nothing here names",
    )
    start.add_argument(
        "--due", help="when the lane's worker_done is due, as a duration (default: the kind's)"
    )
    start.add_argument("--agent", choices=config.AGENTS, help="default: dispatch.agent in project.toml")
    start.add_argument("--model", help="the agent's model")
    start.add_argument("--effort", help="the agent's reasoning effort")
    start.add_argument("--spec", required=True, metavar="<file>|-", help="the brief, from a file or stdin")

    listing = action("list", "list lanes that are not retired")
    listing.add_argument("--all", action="store_true", help="retired lanes too")
    listing.add_argument("--json", action="store_true", help="print one JSON array")
    show = action("show", "show a lane and its events")
    show.add_argument("lane", help=LANE_HELP)
    show.add_argument("--json", action="store_true", help="print one JSON object")
    send = action("send", "send a lane a message it reads at its next check, or on relaunch (coordinator)")
    send.add_argument("lane", help=LANE_HELP)
    send.add_argument("--body", required=True, metavar="<text>|-", help="the message, or - for stdin")
    reply = action("reply", "answer a lane's ask (coordinator)")
    reply.add_argument("lane", help=LANE_HELP)
    reply.add_argument("--ask", help="the ask id (default: the lane's latest unanswered ask)")
    reply.add_argument("--body", required=True, metavar="<text>|-", help="the reply, or - for stdin")
    retire = action(
        "retire",
        "stop a lane's agent, then remove its worktree unless it is dirty or unpushed (coordinator)",
        "Stop the lane's agent first, so nothing writes after the check. A worktree with uncommitted "
        "changes or unpushed commits, in a checked-out submodule too, is kept, launched or not, with what it "
        "takes on disk, and the lane is stopped (exit 1) until that work is pushed; one that holds "
        "a submodule steward cannot check (one git did not check out, or whose URL names no GitHub repo), "
        "until you remove it "
        "yourself; otherwise the worktree is removed, its clean submodules with it, and the lane retired. "
        "A lane whose "
        "start may have launched an agent that nothing on record here names is refused, and one whose "
        "agent steward could not stop (tmux or Orca failed, or Orca kept its terminal with none on record "
        "here) is stopped, until you stop that agent yourself and pass --agent-stopped. A lane with no "
        "launch record on this host (started elsewhere, or by an older steward) is refused: steward never "
        "acts on a lane from its events alone. Stop its agent and remove its worktree yourself, then pass "
        "--by-hand.",
    )
    retire.add_argument("lane", help=LANE_HELP)
    retire.add_argument(
        "--agent-stopped",
        action="store_true",
        help="you stopped the lane's agent, which steward could not stop or nothing here names",
    )
    retire.add_argument(
        "--by-hand",
        action="store_true",
        help="for a lane with no launch record here: you stopped it and removed its worktree; only record it",
    )

    redispatch = action(
        "redispatch",
        "start a lane parked by `handoff --park` again, here (coordinator)",
        "Start a fresh lane in place of one `steward handoff --park` parked, on this machine: from the "
        "brief, kind, repo, PR, agent, model and effort its start recorded, after a preamble that has it "
        "read the parked lane's report, on its pushed branch at the head its park recorded, in a fresh "
        "worktree, as `lane start` starts one; a gate on the head its brief names. It refuses a lane that is "
        "not parked or is redispatched already, and a branch whose head moved since, unless --head names the "
        "new one. It prints the new lane's id.",
    )
    redispatch.add_argument("lane", help=LANE_HELP)
    redispatch.add_argument(
        "--head", help="the branch's head now, when it moved since the park (not for a gate)"
    )
    redispatch.add_argument("--model", help="the agent's model (default: the parked lane's)")
    redispatch.add_argument("--effort", help="the agent's reasoning effort (default: the parked lane's)")

    done = action("done", "report the lane's outcome, once, at the end (lane)")
    done.add_argument("--outcome", required=True, choices=("succeeded", "failed"))
    done.add_argument("--body", required=True, metavar="<text>|-", help="what you did, found, and left")
    ask = action(
        "ask",
        "ask the coordinator; prints the ask id, then the reply if it comes within --wait (lane)",
        "Ask the coordinator. The ask id is printed first, at once; then the reply, if one arrives within "
        "--wait seconds. Without a reply it exits 3: get it later with `lane ask --resume <id>` or "
        "`lane check`, never by asking again.",
    )
    question = ask.add_mutually_exclusive_group(required=True)
    question.add_argument("--question", help="the question")
    question.add_argument("--resume", metavar="<id>", help="wait again for the reply to an earlier ask")
    ask.add_argument("--options", help="comma-separated answers to choose from")
    ask.add_argument(
        "--wait", type=float, metavar="<s>", help="seconds to wait (default: 90 for Claude, 5 for Codex)"
    )
    heartbeat = action("heartbeat", "report that the lane is alive, and its phase (lane)")
    heartbeat.add_argument("--phase", required=True, help="for example investigating, implementing, testing")
    escalate = action("escalate", "tell the coordinator the lane is blocked and needs it to act (lane)")
    escalate.add_argument("--body", required=True, metavar="<text>|-", help="what you need")
    action("check", "print the coordinator's unread replies and messages (lane)")

    supervise = actions.add_parser("supervise", parents=[global_options()])  # internal: no help, so unlisted
    supervise.add_argument("lane")
    supervise.add_argument("--relaunch", action="store_true")


def run(args: argparse.Namespace) -> int:
    environ = dict(os.environ)
    try:
        root = resolve(args.project, environ, working_dir()).root
        return ACTIONS[args.action](root, args, environ)
    except (*ERRORS, ValueError) as error:  # it may name what a lane, git, Orca or the owner wrote
        laneaction.say(args.action, *refusals.parts(error))
        return 2 if isinstance(error, laneaction.UsageError) else 1


def _body(text: str) -> str:
    """The body, refused when empty or only whitespace (`cli.filled`). Read from stdin for -, as UTF-8 under
    any locale, as the brief is (`startchecks.checked`), and a byte that is not stays a surrogate escape."""
    if text == "-":
        return cli.stdin("give --body the text itself").decode(errors="surrogateescape")
    return cli.filled(text, "--body")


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


def list_lanes(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    connection = cache.refresh(root)
    try:
        where = "" if args.all else "WHERE status != 'retired'"
        rows = [
            dict(row) for row in connection.execute(f"SELECT * FROM lanes {where} ORDER BY started_at, id")
        ]
    finally:
        connection.close()
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    for row in rows:  # a lane.started may lack any of these (#483)
        where = f"PR #{row['pr']}" if row["pr"] else row["branch"] or "-"
        kind, repo, agent = (row[key] or "-" for key in ("kind", "repo_id", "agent"))
        line = f"{row['id']}  {kind:<11}  {row['status']:<8}  {repo}  {where}  {agent}"
        print(log.shown(line))
    return 0


def show(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    ident = lanerecord.resolve(root, args.lane, owner=False)
    connection = cache.refresh(root)
    try:
        row = connection.execute("SELECT * FROM lanes WHERE id = ?", (ident,)).fetchone()
        history = [
            dict(event) for event in cache.query(connection, subject=lanes.subject(ident), fenced=True)
        ]
    finally:
        connection.close()
    if row is None and not history:
        raise Refused(f"no lane {args.lane} in {root}")
    lane = dict(row) if row else {"id": ident}
    launch = lanerecord.record(root, ident) or {}
    if (launch.get("supervisor") or {}).get("tmux"):  # its server, an earlier steward's lane's too (#228)
        lane["server"] = str(plaintmux.socket(launch, environ))
    # Each fenced event marked (`cache.FENCED`), as `steward log` and the viewer mark it: never applied
    if args.json:
        shown = [{**shapes.parsed(event["line"]), "fenced": bool(event["fenced"])} for event in history]
        print(json.dumps({"lane": lane, "events": shown}, indent=2))
        return 0
    for key, value in lane.items():
        if value is not None:
            print(log.shown(f"{key}: {value}"))
    for event in history:
        kind = f"{event['kind']} (fenced)" if event["fenced"] else event["kind"]
        print(log.shown(f"{event['ts']}  {event['actor']}  {kind}  {event['data']}"))
    return 0


def send(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    # a blank body is refused whatever the lane
    body, lane = _body(args.body), lanerecord.resolve(root, args.lane)
    print(log.inert(laneaction.owner_backend(root, lane, environ).send(lane, body)))  # Orca's message id
    return 0


def reply(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    body, lane = _body(args.body), lanerecord.resolve(root, args.lane)
    state = laneaction.state(root, lane)
    ask = args.ask or state.open_ask()
    if ask is None:
        raise Refused(f"lane {args.lane} has no unanswered ask")
    if ask not in state.asks:
        raise Refused(f"lane {args.lane} has no ask {ask}")
    print(log.inert(laneaction.owner_backend(root, lane, environ).reply(lane, ask, body)))
    return 0


def retire(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    lane = lanerecord.resolve(root, args.lane)
    try:
        print(laneretire.retire(root, lane, args.agent_stopped, environ, by_hand=args.by_hand))
        code = 0
    except laneretire.Kept as kept:
        said = recordable(*refusals.parts(kept))
        print(
            log.inert(f"steward lane retire: stopped {lane}, not retired{kept.held}: {said}"), file=sys.stderr
        )
        code = 1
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
    print(log.inert(_backend(root, lane, environ).report(lane, kind, data)))  # Orca's message id
    return 0


def ask(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> int:
    lane = _own_lane(root, environ)
    backend = _backend(root, lane, environ)
    state = laneaction.state(root, lane)
    if args.resume:
        if args.resume not in state.asks:
            raise Refused(f"lane {lane} has no ask {args.resume}")
        ask_id = args.resume
    else:
        options = [option.strip() for option in (args.options or "").split(",") if option.strip()]
        ask_id = backend.ask(lane, args.question, options)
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
    "start": lanestart.start,
    "list": list_lanes,
    "show": show,
    "send": send,
    "reply": reply,
    "retire": retire,
    "redispatch": redispatch.redispatch,
    "done": done,
    "heartbeat": heartbeat,
    "escalate": escalate,
    "ask": ask,
    "check": check,
    "supervise": supervise,
}
