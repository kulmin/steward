"""`steward lane supervise` (DESIGN §2): the supervisor's runs of a plain lane's agent, each teeing its
output to the lane's log (`_run`), relaunched resumed in its session with what is unread for it until
nothing is left (`supervise`, `_resume`), and the `lane.exited` of a launch whose agent could not start
(`unstarted`)."""

from __future__ import annotations

import os
import select
import subprocess
import sys
import threading
import traceback
from collections.abc import Iterator, Mapping
from pathlib import Path

from steward import blobs, children, lanelock, lanerecord, lanes, log, plainargv, plainspawn, refusals, shapes
from steward.dispatch import TMP_NAMES
from steward.lanes import Lane
from steward.refusals import Written
from steward.scrub import exposed


def supervise(root: Path, lane: str, environ: Mapping[str, str], *, relaunch: bool) -> int:
    """Run the lane's agent until nothing unread is left for it (DESIGN §2): `steward lane supervise`."""
    try:
        output = plainspawn.open_log(root, lane)
    except OSError as error:  # a lane replaced it since spawn opened it (#234), so nothing else says why
        with lanelock.locked(root, lane):
            unread = lanes.read(root, lane).deliverable()[: lanes.BATCH] if relaunch else []
            delivered = [message["id"] for message in unread]
            said = ("the lane's supervisor could not start: ", *refusals.parts(error))
            unstarted(root, lane, said, environ, by=lanes.actor(lane), delivered=delivered)
        return 1
    with output:
        try:
            return _supervise(root, lane, environ, relaunch, output)
        except BaseException:
            output.write(traceback.format_exc().encode())
            raise


def _supervise(root: Path, lane: str, environ: Mapping[str, str], relaunch: bool, output) -> int:
    by = lanes.actor(lane)
    # Its spawn holds the lane's lock until the launch record names it (or a new-session that gave no answer,
    # `plainspawn.unresolved`): one the record does not name, as its spawn could not write it (#489), starts
    # no agent, which nothing on record could stop and a relaunch would double.
    with lanelock.locked(root, lane):
        record = lanerecord.owned(root, lane)
        if (record.get("supervisor") or {}).get("pid") != os.getpid() and not plainspawn.unresolved(record):
            output.write(
                f"lane {lane}'s launch record does not name this supervisor: no agent starts\n".encode()
            )
            return 1
        lanerecord.update_record(root, lane, ran=True)
        if relaunch:
            stdin, session = _resume(root, lanes.read(root, lane), environ, code=None)
    agent, argv, worktree = record["agent"], record["argv"], record["worktree"]
    if relaunch:
        if stdin is None:
            return 0
        argv = plainargv.relaunch_args(agent, argv, session)
    else:
        try:
            stdin = blobs.get(root, record["brief"])
        except (blobs.BlobError, OSError) as error:  # a lane may rewrite the store after `lane start` (#245)
            with lanelock.locked(root, lane):
                said = ("the agent could not start: its brief cannot be read: ", *refusals.parts(error))
                unstarted(root, lane, said, environ, by=by, delivered=[])
            return 1
        if agent == "claude":
            lanes.append(root, lane, "lane.session", {"session": record["session"]}, environ, by=by)
    while True:
        code, error = _run(root, lane, agent, argv, worktree, stdin, environ, output)
        with lanelock.locked(root, lane):
            if code is None:  # `lane.resumed` counted its delivery: the watcher relaunches while one is left
                unstarted(root, lane, error, environ, by=by, delivered=[])
                return 1
            stdin, session = _resume(root, lanes.read(root, lane), environ, code=code, error=error)
        if stdin is None:
            return 0
        argv = plainargv.relaunch_args(agent, record["argv"], session)


def unstarted(
    root: Path,
    lane: str,
    error: tuple[str, ...],
    environ: Mapping[str, str],
    *,
    by: str,
    delivered: list[str],
) -> None:
    """Under the lane lock: write the `lane.exited` of a launch whose agent could not start, on either backend
    (#237): its supervisor's, which could not read its log, brief or a message (#245) or `_run` the agent, or
    its spawn's, or a supervisor's that ended before it recorded anything (#251), both
    `plainrelaunch.relaunch`; a relaunch's counts the `delivered` ids toward MAX_DELIVERIES. Its `error` with
    no `code` is what the watcher says once (`Lane.unstarted`), as `log.fitted` records its parts."""
    lanerecord.update_record(root, lane, exited=True)  # so a reply starts a new supervisor
    data = {"code": None, "error": log.fitted(*error), "delivered": delivered}
    lanes.append(root, lane, "lane.exited", data, environ, by=by)


def _resume(
    root: Path, state: Lane, environ: Mapping[str, str], *, code: int | None, error: tuple[str, ...] = ()
) -> tuple[bytes | None, str | None]:
    """Under the lane lock: write `lane.resumed` and return the stdin of the relaunch and the session it
    resumes (the launch record's), or write `lane.exited` and return None when there is nothing to deliver
    (or the lane is settled), or `unstarted`'s when a message it delivers cannot be read. A message
    whose blob is not here yet ends the batch before it: one syncs apart from its event (DESIGN §2), so it
    counts no delivery. The exit of an agent that failed carries its `error` (`log.fitted`)."""
    by = lanes.actor(state.id)
    session = lanerecord.owned(root, state.id).get("session")
    unread, deliverable = state.unread(), state.deliverable()
    batch, parts = deliverable[: lanes.BATCH], []  # the rest follow on the next relaunch
    reason = None
    if state.status in lanes.TERMINAL:
        reason = f"the lane is {state.status}"
    elif not unread:
        reason = "nothing unread"
    elif not deliverable:
        reason = f"the agent did not act on its unread messages after {lanes.MAX_DELIVERIES} relaunches"
    elif not plainargv.resumable(session):
        reason = "no session to resume"
    else:
        try:
            for message in batch:
                text = blobs.text_of(root, message["data"].get("text"))
                if message["kind"] == "lane.reply":
                    parts.append(f"The coordinator's reply to your ask {message['data'].get('ask')}:\n{text}")
                else:
                    parts.append(f"A message from the coordinator ({message['id']}):\n{text}")
        except blobs.Missing:
            batch = batch[: len(parts)]
        except (blobs.BlobError, OSError) as error:  # a lane may rewrite the store (#245): a failed relaunch
            said = ("the agent could not start: a message to it cannot be read: ", *refusals.parts(error))
            unstarted(root, state.id, said, environ, by=by, delivered=[message["id"] for message in batch])
            return None, None
        if not batch:  # `plainrelaunch.relaunch` relaunches the lane once that blob is here
            reason = "its next message's blob has not synced here yet"
    if reason:
        lanerecord.update_record(root, state.id, exited=True)  # so a reply starts a new supervisor
        said = log.fitted(*error) if code else None
        data = {"code": code, "reason": reason} | ({"error": said} if said else {})
        lanes.append(root, state.id, "lane.exited", data, environ, by=by)
        return None, None
    delivered = [message["id"] for message in batch]
    lanes.append(root, state.id, "lane.resumed", {"session": session, "delivered": delivered}, environ, by=by)
    return ("\n\n".join(parts) + "\n").encode(), session


def _run(
    root, lane, agent, argv, worktree: str, stdin: bytes, environ, output
) -> tuple[int | None, tuple[str, ...]]:
    """Run the agent once with `stdin`, teeing its output to the lane's log (and the tmux pane), and record
    a Codex session from its `thread.started` line, until the agent exits (`_lines`). Returns its exit code
    and, should it have failed, its last line of output, the error, as parts: `claude -p`'s final result's
    message (`Not logged in · Please run /login`) or `codex exec --json`'s `turn.failed` event (both verified
    2026-10-19), that line already `log.fitted`: it may be tens of MB, and its scan must not hold the lane
    lock, which `lane reply` and `lane send` wait for. An agent that could not start has no code, only the
    error."""
    env = plainspawn.agent_env(root, lane, environ)
    if (
        pinned := lanerecord.owned(root, lane).get("tmp_env")
    ) is not None:  # as its first spawn recorded (#427)
        env = {name: value for name, value in env.items() if name not in TMP_NAMES}
        env |= {name: value for name, value in pinned.items() if value is not None}
    try:
        child = subprocess.Popen(
            argv,
            cwd=worktree,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
    except OSError as error:  # its executable is gone, or its worktree: in tmux, which then starts the
        # supervisor in HOME, or since a background spawn, whose Popen refuses a worktree already gone
        return None, ("the agent could not start: ", *refusals.parts(error))

    def feed() -> None:
        try:
            child.stdin.write(stdin)
        except BrokenPipeError:
            pass
        finally:
            child.stdin.close()

    writer = threading.Thread(target=feed, daemon=True)
    writer.start()
    pane = sys.stdout.buffer if sys.stdout.isatty() else None
    session, last = None, b""
    for line in _lines(child):
        output.write(line)
        output.flush()
        if pane:
            pane.write(line)
            pane.flush()
        last = line if line.strip() else last
        if agent == "codex" and session is None:
            session = _thread_started(line)
            if session and session != lanerecord.owned(root, lane).get("session"):
                lanerecord.update_record(root, lane, session=session)  # the one a relaunch resumes
                lanes.append(root, lane, "lane.session", {"session": session}, environ, by=lanes.actor(lane))
    writer.join()
    code = child.wait()  # only a failure records the line, so only a failure scans it
    return code, (log.fitted(Written(exposed(last).decode(errors="replace").strip())),) if code else ()


def _lines(child: subprocess.Popen) -> Iterator[bytes]:
    """The agent's output line by line, as `for line in child.stdout` gives it, but ending once the agent has
    exited, with what its pipe holds then (`children.held`), never at the pipe's end: a child the agent left
    that still holds its output (`server &`, a `nohup` job) keeps it open as long as it lives (#330). No one
    reads that child's output after, so a lane must not rely on it; DESIGN §2, where the supervisor tees the
    agent's output, says what ends such a child."""
    fd, rest, ended = child.stdout.fileno(), bytearray(), False
    while not ended:
        if ended := child.poll() is not None:
            said = children.held(fd)
        elif select.select([fd], [], [], children.TICK)[0]:
            said = os.read(fd, 32768)
            ended = not said
        else:
            continue
        *lines, tail = said.split(b"\n")
        for line in lines:
            yield bytes(rest) + line + b"\n"
            rest.clear()
        rest += tail
    if rest:
        yield bytes(rest)


def _thread_started(line: bytes) -> str | None:
    event = shapes.parsed(line)
    if isinstance(event, dict) and event.get("type") == "thread.started":
        thread = event.get("thread_id")
        return thread if plainargv.resumable(thread) else None
    return None
