"""The fake Orca's messages: those sent, asked and answered, and the mailboxes they are taken from
(`fakeorca.py`).

A mailbox's messages are taken as orca-ide 1.4.256 takes them: a `check` answers the oldest 50 unread at most
and marks them read as it answers (`takeMailboxDelivery`), and `check --wait` waits for one; `check --peek`
answers the unread messages and marks none read, and with `--wait` it waits, a waiter as any other, until one
is unread or one arrives; `check --all` answers the 100 newest, read or not, newest first (recorded:
`check-all.json`; a Run's in orca-ide 1.4.310's `getRunMailboxHistory`), and marks none read. A
`worker_done` marks its dispatch's unread heartbeats read. A message to the Run is marked `nudged` when no
live waiter waits on the Run's mailbox, as Orca then wakes the coordinator's terminal for it, and, with
FAKE_ORCA_REPOINT, when a take that began after it landed takes it that many seconds after it landed
(`repointed`). FAKE_ORCA_CHECK_DELAY is the seconds a `check` takes to start, as the CLI's start-up, before
it reads or waits. A `check --retry-request <id>` keeps its answer under its caller and id, as orca-ide
1.4.269 does: the same check again answers it again, waits with the first while that one waits, and answers
`cancelled` with no message once the first was killed first; one with other arguments is refused
`request_mismatch`, as is one from another CLI (FAKE_ORCA_CLI names the CLI: Orca's fingerprint covers the
params a CLI sends, which another's differ in), and, with FAKE_ORCA_DIED, one whose first call is gone is
refused `operation_unknown`, as orca-ide 1.4.310 to 1.4.317 do for ever once Orca died under that call (live,
#772); and one whose id is no UUID is refused, as Orca refuses it (the code is the fake's own).

Like the real CLI, it refuses a `worker_done` without `--outcome`.
A `send --to run:<id>`, the coordinator's to its own Run, stores the message there with its `--payload` as
sent, as orca-ide 1.4.256 did in C5's spike (#519).
A `send --to dispatch:<id>` to a settled dispatch does what orca-ide 1.4.256's runtime does (its follow-up
planner, then its `dispatch_inactive` check): a `status`, `dispatch` or `handoff` starts a follow-up worker,
recorded in the state's `followUps` and answered as a worker-start receipt with no `message`, and any other
type is refused `dispatch_inactive`, nothing stored. Its report hook too: a `worker_done` with such a message
still unread in its dispatch's mailbox (a reply is stored as `status`) records a follow-up worker for it.

A lane's messages go to its task's Run. `check` reads the caller's mailbox: a worker's dispatch's, else the
Run its terminal coordinates, else its own, which steward never sends to; `check --run` reads that Run's, and
refuses `consumer_fenced` before anything else unless the caller coordinates it, as Orca does. With
FAKE_ORCA_TELLS, a question taken from a Run's mailbox gets Orca's notice that no one is running to answer it
(`told`).
"""

import contextlib
import json
import os
import re
import time

from fakeorcastate import RUN, awaited, bound, caller, emit, fixture, lane_dispatch, new_id, ok, refuse, state
from fakeorcaworkers import ACTIVE, closed

BATCH = 50  # messages in one batch, at most
HISTORY = 100  # messages `check --all` answers, at most


def message(data, *, sender, to, kind, subject, body, thread=None, payload=None):
    template = fixture("send")["result"]["message"]
    entry = template | {
        "id": new_id(data, "msg_"),
        "run_id": to.removeprefix("run:")
        if to.startswith("run:")
        else run_of(data, to.removeprefix("dispatch:")),
        "from_handle": sender,
        "to_handle": to,
        "subject": subject,
        "body": body,
        "type": kind,
        "thread_id": thread,
        "payload": json.dumps(payload) if isinstance(payload, dict) else payload,
        "read": False,
        "at": time.time(),  # when it landed
    }
    if to.startswith("run:"):
        entry["nudged"] = not held(data, to)
    data["messages"][entry["id"]] = entry
    return entry


def run_of(data, dispatch):
    return data["dispatches"].get(dispatch, {}).get("run", RUN)


def held(data, mailbox):
    return any(live(waiter["pid"]) for waiter in data["waiters"].get(mailbox, []))  # a killed one, nothing


def live(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def public(entry):
    return {key: value for key, value in entry.items() if key not in ("read", "nudged", "at")}


CONTINUES = ("status", "dispatch", "handoff")  # the types for which Orca continues a settled dispatch


def follow(data, dispatch):
    """A new worker that continues the settled `dispatch`, as Orca starts one: its id."""
    follow_up = new_id(data, "ctx_")
    data["followUps"] = {**data.get("followUps", {}), follow_up: dispatch}
    return follow_up


def send(args):
    if args["type"] == "worker_done" and args.get("outcome") not in ("succeeded", "failed"):
        refuse("invalid_argument", "worker_done requires --outcome succeeded or failed")
    with state() as data:
        if args.get("to", "").startswith("run:"):  # the coordinator to its own Run: a watcher line's wake
            entry = message(
                data,
                sender=caller(args),
                to=args["to"],
                kind=args["type"],
                subject=args["subject"],
                body=args.get("body", ""),
                payload=args.get("payload"),
            )
            ok(fixture("send")["result"] | {"message": public(entry)})
        if "to" in args:  # the coordinator to one dispatch
            to = args["to"].removeprefix("dispatch:")
            status = data["dispatches"].get(to, {}).get("status", "dispatched")
            if status != "dispatched" and args["type"] in CONTINUES:
                follow_up = follow(data, to)  # a new worker continues the settled one, no message stored
                start = fixture("worker-start")["result"] | {"dispatchId": follow_up}
                ok(start | {"delivery": "started_fresh", "followUpOf": to})
            if status != "dispatched":
                said = f"Dispatch {to} is {status}; its worker will never read that mailbox."
                refuse("dispatch_inactive", said)
            entry = message(
                data,
                sender=caller(args),
                to=args["to"],
                kind=args["type"],
                subject=args["subject"],
                body=args.get("body", ""),
            )
            lifecycle = None
        else:  # a worker to its Run, as `--from` the dispatched terminal; Orca stores a raw --payload as sent
            payload = {"taskId": args.get("task-id"), "dispatchId": args.get("dispatch-id")}
            payload |= {key: args[key] for key in ("outcome", "phase") if key in args}
            payload = args.get("payload", payload)
            if args["type"] == "worker_done":  # Orca coalesces the dispatch's heartbeats into its completion
                for earlier in data["messages"].values():
                    sent = {}
                    with contextlib.suppress(TypeError, ValueError, RecursionError):  # none, or a raw one
                        sent = json.loads(earlier["payload"]) if earlier["type"] == "heartbeat" else {}
                    if isinstance(sent, dict) and sent.get("dispatchId") == args.get("dispatch-id"):
                        earlier["read"] = True
            entry = message(
                data,
                sender=caller(args),
                to=f"run:{run_of(data, args.get('dispatch-id'))}",
                kind=args["type"],
                subject=args["subject"],
                body=args.get("body", ""),
                payload=payload,
            )
            lifecycle = None
            if args["type"] == "worker_done":  # as orca-ide 1.4.305 settles it, a `stop_unknown` worker's too
                succeeded = args["outcome"] == "succeeded"
                data["dispatches"][args["dispatch-id"]] |= {
                    "status": "completed" if succeeded else "failed",
                    "worker": "succeeded" if succeeded else "failed",
                }
                closed(data, args["dispatch-id"])
                mailbox = f"dispatch:{args['dispatch-id']}"
                unread = [entry for entry in data["messages"].values() if entry["to_handle"] == mailbox]
                if any(entry["type"] in CONTINUES for entry in unread if not entry["read"]):  # report hook
                    follow(data, args["dispatch-id"])
                lifecycle = {
                    "action": "completed",
                    "taskId": args["task-id"],
                    "dispatchId": args["dispatch-id"],
                }
    result = {"message": public(entry), **({"lifecycle": lifecycle} if lifecycle else {})}
    ok(fixture("send")["result"] | result)


def ask(args):
    with state() as data:
        if "resume" in args:
            question = args["resume"]
        else:
            dispatch = lane_dispatch(data, caller(args))
            task = data["dispatches"][dispatch]["task"]
            options = args["options"].split(",") if "options" in args else []
            payload = {
                "taskId": task,
                "dispatchId": dispatch,
                "question": args["question"],
                "options": options,
            }
            entry = message(
                data,
                sender=f"dispatch:{dispatch}",
                to=f"run:{run_of(data, dispatch)}",
                kind="question",
                subject="Question",
                body=args["question"],
                payload=payload,
            )
            question = entry["id"]
            entry["thread_id"] = question
            data["questions"][question] = {"dispatch": dispatch, "answer": None}
    deadline = time.monotonic() + int(args["timeout-ms"]) / 1000
    while True:
        with state() as data:
            asked = data["questions"][question]
            if asked.get("closed"):  # as orca-ide 1.4.305's resume loop (`_An`) refuses a closed question
                said = f"Question {question} closed because its Dispatch is inactive."
                refuse("dispatch_inactive", said)
            if asked["answer"] is not None:
                data["messages"][asked["answer_id"]]["read"] = True  # as Orca: the answer was delivered
                result = fixture("ask-answered")["result"]
                ok(result | {"messageId": question, "threadId": question} | asked["result"])
            notice = data["messages"].get(asked.get("notice"), {"read": True})
            if not notice["read"]:  # as orca-ide 1.4.305 answers its unread notice, and marks it read
                notice["read"] = True
                result = fixture("ask-timed-out")["result"] | {"messageId": question, "threadId": question}
                ok(result | {"timedOut": False, "notice": notice["body"], "told": asked["told"]})
        # orca-ide 1.4.305 and 1.4.310 both answer a new ask from a working worker at once, pending, where
        # this fake waits out its deadline first; only a resume waits in Orca, and times out
        if time.monotonic() >= deadline:
            name, code = ("ask-timed-out", 1) if "resume" in args else ("ask-pending", 0)
            result = fixture(name)["result"] | {"messageId": question, "threadId": question}
            emit({"id": "fake", "ok": True, "result": result}, code)
        time.sleep(0.05)


def reply(args):
    """As orca-ide 1.4.305's `answerQuestion`: a closed question refused `dispatch_inactive`; an answered one
    answered again, its first answer kept, for the same body, and refused `answer_conflict` for another; else
    the answer; the question marked read in the Run's mailbox."""
    with state() as data:
        asked = data["questions"][args["id"]]
        if asked.get("closed"):
            said = f"Question {args['id']} is closed because its Dispatch is inactive."
            refuse("dispatch_inactive", said)
        data["messages"][args["id"]]["read"] = True
        if asked["answer"] is not None and asked["answer"] != args["body"]:
            said = f"Question {args['id']} already has a different answer."
            refuse("answer_conflict", said)
        if asked["answer"] is not None:  # Orca keeps the first answer and returns it
            earlier = public(data["messages"][asked["answer_id"]])
            ok(fixture("reply")["result"] | {"message": earlier, "duplicate": True})
        entry = message(
            data,
            sender=f"run:{run_of(data, asked['dispatch'])}",
            to=f"dispatch:{asked['dispatch']}",
            kind="status",
            subject="Re: Question",
            body=args["body"],
            thread=args["id"],
        )
        asked |= {
            "answer": args["body"],
            "answer_id": entry["id"],
            "result": {"answer": args["body"], "answerMessageId": entry["id"]},
        }
    ok(fixture("reply")["result"] | {"message": public(entry)})


def check(args):
    time.sleep(float(os.environ.get("FAKE_ORCA_CHECK_DELAY", 0)))
    deadline = time.monotonic() + int(args.get("timeout-ms", 0)) / 1000
    peek, since, begun = "peek" in args, None, None
    asked = {key: value for key, value in args.items() if key not in ("retry-request", "json", "full")}
    asked["cli"] = os.environ.get("FAKE_ORCA_CLI", "")
    while True:
        with state() as data:
            handle = caller(args)
            dispatch = None if "run" in args else lane_dispatch(data, handle)
            # As orca-ide 1.4.305: only an active dispatch's mailbox, else the terminal's own, and no take
            # once the terminal's last dispatch failed
            status = data["dispatches"][dispatch]["status"] if dispatch else None
            if status == "failed" and not {"peek", "all"} & args.keys():
                said = (
                    "This process no longer owns its Dispatch: the Attempt was re-attached to another worker"
                )
                refuse(
                    "consumer_fenced",
                    f"{said} or settled. Stop; do not send worker_done and do not retry the check.",
                )
            dispatch = dispatch if status in ACTIVE else None
            run = args.get("run") or bound(data, handle)
            if "run" in args and bound(data, handle) != run:
                if run not in data["runs"]:
                    error = {"code": "run_not_found", "message": f"Run {run} was not found."}
                elif bound(data, handle):
                    error = {
                        "code": "consumer_fenced",
                        "message": f"This coordinator terminal is bound to {bound(data, handle)}, not {run}.",
                    }
                else:
                    error = {
                        "code": "consumer_fenced",
                        "message": f"This coordinator terminal is no longer bound to Run {run}.",
                    }
                import uuid  # only here: the suite starts the fake thousands of times; uuid imports platform

                error["message"] += f" Orchestration mutation request ID: {uuid.uuid4()}."  # as Orca's
                refuse(**error)
            receipt = None
            if "retry-request" in args:  # Orca's receipt, by its caller and id; none of a refusal
                uuid_form = r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}"
                if not re.fullmatch(uuid_form, args["retry-request"], re.I):
                    refuse("invalid_argument", "--retry-request must be a UUID.")
                receipt = data.setdefault("receipts", {}).setdefault(f"{handle} {args['retry-request']}", {})
                if receipt.setdefault("args", asked) != asked:
                    said = f"Mutation request {args['retry-request']} was already used with other input."
                    refuse("request_mismatch", said)
                if "result" in receipt:  # the same answer again
                    ok(receipt["result"])
                if receipt.setdefault("pid", os.getpid()) != os.getpid():
                    if live(receipt["pid"]):  # its first call waits still: this one waits with it
                        time.sleep(0.02)
                        continue
                    if "FAKE_ORCA_DIED" in os.environ:
                        said = f"Mutation {args['retry-request']} may have been accepted before restart."
                        refuse("operation_unknown", said)
                    cut = {"messages": [], "count": 0, "cancelled": True, "connectionLost": True}
                    receipt["result"] = fixture("check-empty")["result"] | {"acknowledged": None} | cut
                    ok(receipt["result"])  # cut off: Orca took nothing under it, and says so
            if not (dispatch or run):  # the terminal's own mailbox, which steward never sends to
                ok(fixture("check-empty")["result"] | {"acknowledged": None, "timedOut": False})
            mailbox = f"dispatch:{dispatch}" if dispatch else f"run:{run}"
            unread = [key for key, entry in data["messages"].items() if entry["to_handle"] == mailbox]
            if "all" in args:  # the newest messages, read or not, and it marks none read
                messages = [public(data["messages"][key]) for key in unread[::-1][:HISTORY]]
                ok({"runId": run, "messages": messages, "count": len(messages), "acknowledged": None})
            unread = [key for key in unread if not data["messages"][key]["read"]][:BATCH]
            waiters = data["waiters"].setdefault(mailbox, [])
            due = time.monotonic() >= deadline and awaited("wait", os.getpid())
            since = data["seq"] if since is None else since
            begun = time.time() if begun is None else begun
            if unread or "wait" not in args or due or (peek and data["seq"] > since):
                waiters[:] = [waiter for waiter in waiters if waiter["pid"] != os.getpid()]
                messages = [public(data["messages"][key]) for key in unread]
                if peek:  # it marks nothing
                    ok({"runId": run, "messages": messages, "count": len(messages), "acknowledged": None})
                if not unread:
                    timed_out = "wait" in args
                    result = fixture("check-empty")["result"] | {"acknowledged": None, "timedOut": timed_out}
                else:
                    for key in unread:  # as orca-ide 1.4.256 marks a batch read as it returns it
                        data["messages"][key]["read"] = True
                        repointed(data["messages"][key], begun)
                        told(data, data["messages"][key])
                    template = fixture("check-lane" if dispatch else "check")["result"]
                    delivery = new_id(data, "delivery_")
                    result = template | {"deliveryId": delivery, "messages": messages, "replayed": False}
                if receipt is not None:
                    receipt["result"] = result
                ok(result)
            if os.getpid() not in [waiter["pid"] for waiter in waiters]:
                # When it times out, in wall-clock time, so a test can send while it surely waits.
                until = time.time() + deadline - time.monotonic()
                waiters.append({"pid": os.getpid(), "until": until})
        time.sleep(0.02)


def told(data, entry):
    """Tell the asker of a question taken from a Run's mailbox that no one is running to answer it, as
    orca-ide 1.4.305 does when the taker's agent is not running and has no unread mail (FAKE_ORCA_TELLS: the
    suite runs no coordinator agent): its notice, threaded on the question in a reply's shape (recorded:
    `check-told.json`), once, the question left open, so a later reply still answers it; `ask --resume`
    answers it while it is unread."""
    asked = data["questions"].get(entry["id"]) if entry["type"] == "question" else None
    if (
        not os.environ.get("FAKE_ORCA_TELLS")
        or asked is None
        or asked["answer"] is not None
        or "told" in asked
    ):
        return
    asked["told"] = "unanswered"
    notice = fixture("check-told")["result"]["messages"][0]
    asked["notice"] = message(
        data,
        sender=f"run:{run_of(data, asked['dispatch'])}",
        to=f"dispatch:{asked['dispatch']}",
        kind=notice["type"],
        subject=notice["subject"],
        body=notice["body"],
        thread=entry["id"],
    )["id"]


def repointed(entry, begun):
    """Mark a Run message nudged as orca-ide 1.4.269 on re-points one (FAKE_ORCA_REPOINT): a take that began
    after it landed is no wait that took it at its arrival, and one that takes it that many seconds after it
    landed finds it unread with no waiter. Never a heartbeat's, which Orca never nudges for."""
    repoint = os.environ.get("FAKE_ORCA_REPOINT")
    if repoint is None or not entry["to_handle"].startswith("run:") or entry["type"] == "heartbeat":
        return
    if entry["at"] <= begun and time.time() - entry["at"] >= float(repoint):
        entry["nudged"] = True
