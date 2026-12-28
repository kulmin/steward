"""`steward lane …`: start, steer and retire lanes (the coordinator), and report from inside one (a lane)."""

from __future__ import annotations

import argparse
import os

from steward import config, expect, laneaction, lanerun, refusals
from steward.log import ERRORS
from steward.project import resolve, working_dir

LANE_HELP = "the lane id, or its Orca dispatch id"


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
        "PR --pr, an investigate lane with --pr that PR's head, both on no branch; any other lane with --pr "
        "checks out the PR's branch, an author with --resume the commits a stopped lane left on it; a lane "
        "without --pr gets --branch, new at the fetched --base, or the local branch of that name when "
        "--base has all its commits) and launches the agent with the project "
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
        "--pr",
        type=int,
        help="the PR: a gate reviews its --head, an investigate lane its head, others work on its branch",
    )
    start.add_argument("--head", help="a gate's exact PR head SHA (required with --kind gate)")
    start.add_argument("--base", help="the remote branch a new branch starts from (default: the repo's)")
    start.add_argument(
        "--branch",
        help=f"the branch of a lane without --pr: the project's [lanes] branch_prefix "
        f"({config.DEFAULT_BRANCH_PREFIX} unless set) and {config.LANE_BRANCH_RULES} "
        "(default: the prefix and the lane id)",
    )
    start.add_argument(
        "--resume",
        metavar="<lane>",
        help="an author lane on --pr, or --issue, whose agent stopped with unpushed commits: the new lane "
        "takes them over, or, once its worktree is gone, what it saved on GitHub ([lanes] save_work)",
    )
    start.add_argument(
        "--agent-stopped",
        action="store_true",
        help="with --resume: you stopped its agent, which steward could not stop or nothing here names",
    )
    start.add_argument(
        "--due",
        type=lambda text: expect.duration(text) and text,  # checked here, and sent to a machine as given
        help="when the lane's worker_done is due, as a duration (default: the kind's)",
    )
    start.add_argument("--agent", choices=config.AGENTS, help="default: dispatch.agent in project.toml")
    start.add_argument(
        "--model",
        help="the model family the task needs, by steward-dispatch's Model choice, never "
        "Fable (required, unless a Codex lane has project.toml's plain.codex_model)",
    )
    start.add_argument(
        "--effort",
        help="the reasoning effort the task needs, by the same table (required, unless a "
        "Codex lane has project.toml's plain.codex_effort)",
    )
    start.add_argument("--spec", required=True, metavar="<file>|-", help="the brief, from a file or stdin")
    start.add_argument(
        "--environment",
        metavar="<machine>",
        help="put the lane on this machine of project.toml's [[machines]], over ssh (no --resume)",
    )
    start.add_argument(
        "--hosted",
        nargs=5,
        metavar=("<lane>", "<home>", "<epoch>", "<sha256>", "<shared>"),
        help="on a machine without the lease: start this lane, once, for the host that holds it at that "
        "epoch, with the brief of that sha256, on the plain backend, where project.toml and the kind's rules "
        "have the sha256 <shared>. Exit 0: started, or here already; 5: this id starts nothing any more; "
        "1 or 2: refused, and may be sent again",
    )

    listing = action("list", "list lanes that are not retired")
    listing.add_argument("--all", action="store_true", help="retired lanes too")
    listing.add_argument("--json", action="store_true", help="print one JSON array")
    show = action("show", "show a lane and its events")
    show.add_argument("lane", help=LANE_HELP)
    show.add_argument("--json", action="store_true", help="print one JSON object")
    send = action("send", "send a lane a message it reads at its next check, or on relaunch (coordinator)")
    send.add_argument("lane", help=LANE_HELP)
    send.add_argument("--body", required=True, metavar="<text>|-", help="the message, or - for stdin")
    given = "of a hosted lane: the sender's id for this message, under which it is taken once, and only whole"
    send.add_argument("--given", metavar="<sha256 of the text>-<id>", help=given)
    reply = action("reply", "answer a lane's ask (coordinator)")
    reply.add_argument("lane", help=LANE_HELP)
    reply.add_argument("--ask", help="the ask id (default: the lane's latest unanswered ask)")
    reply.add_argument("--body", required=True, metavar="<text>|-", help="the reply, or - for stdin")
    reply.add_argument("--given", metavar="<sha256 of the text>-<id>", help=given)
    retire = action(
        "retire",
        "stop a lane's agent, then remove its worktree unless it is dirty or unpushed (coordinator)",
        "Stop the lane's agent first, so nothing writes after the check. A worktree with uncommitted "
        "changes or unpushed commits, in a checked-out submodule too, is kept, launched or not, with what it "
        "takes on disk, and the lane is stopped (exit 1) until that work is pushed; one that holds "
        "a submodule steward cannot check (one git did not check out, or whose URL names no GitHub repo), "
        "until you remove it "
        "yourself; otherwise the worktree is removed, its clean submodules with it, and the lane retired. "
        "The lane's scratch folder is deleted too, unless this or an earlier retire was told --keep-scratch. "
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
        help="only record it: for a lane with no launch record here, once you stopped it and removed its "
        "worktree, or one on another machine that is gone for good",
    )
    scratch = retire.add_mutually_exclusive_group()
    scratch.add_argument(
        "--keep-scratch",
        action="store_true",
        default=None,
        help="leave the lane's scratch folder for whoever goes on with its work, and say where it is; only "
        "--drop-scratch deletes it then",
    )
    scratch.add_argument(
        "--drop-scratch",
        action="store_false",
        dest="keep_scratch",
        default=None,
        help="delete the scratch folder --keep-scratch left, once nothing in it is needed, on the machine "
        "that ran the lane, as any other refuses; a lane not retired yet is retired as without it",
    )
    retire.add_argument(
        "--hosted",
        action="store_true",
        help="as its home asks: also a lane that never started here, whose id then never does",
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
        return lanerun.ACTIONS[args.action](root, args, environ)
    except (*ERRORS, ValueError) as error:  # it may name what a lane, git, Orca or the owner wrote
        laneaction.say(args.action, *refusals.parts(error))
        return 2 if isinstance(error, laneaction.UsageError) else 1
