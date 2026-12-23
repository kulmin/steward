"""The plain dispatch backend (DESIGN §2): git worktrees and headless `claude -p` or `codex exec`, each run by
a steward supervisor in a tmux session `steward-<lane>` on steward's own tmux server for the project
(`plaintmux.socket`), or as a background process when tmux is absent.

Lane messages are events. The supervisor tees the agent's output to `<lane>.log` next to the worktree,
records the agent's session, and when the agent exits it relaunches the agent resumed in that session with
every unread reply and message on stdin, or writes `lane.exited`. `lane reply` and `lane send` take the same
lane lock, so a reply is never lost between the two; after `lane.exited` they start a new supervisor.

The supervisor runs as the owner, outside the agent's sandbox, so it launches only this host's launch record
of the lane (`lanerecord.record`), which no lane may write: its argv, worktree, brief and session.
`plainspawn.spawn` adds the supervisor it started, and the supervisor adds a Codex session and its own exit,
so every stop, relaunch and resume acts on what steward itself recorded here. The log says the same, but a
Codex lane may write it.

Each other job has its own file: the agent's argv in `plainargv`, steward's tmux server in `plaintmux`, the
supervisor's start, state and stop in `plainspawn`, and its runs of the agent, `steward lane supervise`, in
`plainsupervise`.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path

from steward import (
    agentsession,
    blobs,
    environment,
    lanelock,
    lanerecord,
    lanes,
    plainargv,
    plainspawn,
    plaintmux,
    refusals,
)
from steward.dispatch import DispatchBackend, Target, Turn, new_tree, worktrees_dir
from steward.lanes import Lane
from steward.lanetree import add_worktree, remove_worktree
from steward.log import ERRORS
from steward.refusals import Marked, Refusal, Refused


class PlainBackend(DispatchBackend):
    name = "plain"

    def __init__(self, root: Path, environ: Mapping[str, str]):
        self.root, self.environ = root, environ

    def _lane(self, lane: str) -> Lane:
        found = lanes.read(self.root, lane)
        if found is None:
            raise Refused(f"no lane {lane} in {self.root}")
        return found

    def prepare(self, lane: str, source: Path, target: Target) -> Path:
        worktree = new_tree(self.root, lane)
        # Recorded first: a failed `worktree add` may leave part of it. With its real path, before any agent
        # runs, which every removal checks it still leads to (`linkcheck.followed`).
        lanerecord.update_record(self.root, lane, worktree=str(worktree), resolved=os.path.realpath(worktree))
        add_worktree(source, worktree, target)
        return worktree

    def remove(self, lane: str, source: Path, launch: dict) -> list[tuple[str, ...]]:
        return remove_worktree(launch)

    def start(self, lane: str) -> Exception | None:
        lanerecord.update_record(self.root, lane, launched=True)
        try:
            return plainspawn.spawn(self.root, lane, self.environ, relaunch=False)
        except (
            plaintmux.Unanswered
        ):  # a supervisor may still run, or its new-session start one: launched, as on record
            raise
        except Refused:  # any other refusal of spawn's comes while nothing started
            lanerecord.update_record(self.root, lane, launched=False)
            raise

    def deliverable(self, lane: str, kind: str) -> Lane:
        state = self._lane(lane)
        if state.status in lanes.TERMINAL:
            raise Refused(f"lane {lane} is {state.status}; nothing reads a {kind.removeprefix('lane.')} now")
        record = lanerecord.owned(self.root, lane)
        if plainspawn.unresolved(
            record
        ):  # what a send that timed out recorded may still reach it: never twice
            raise Refused(
                f"lane {lane}'s supervisor, whose tmux new-session gave no answer, may still start, so "
                "nothing is sent: what is recorded for it reaches its agent once it runs; wait for "
                "`steward watch lanes`, which finds out whether it does"
            )
        if record.get("exited") and not plainargv.resumable(record.get("session")):
            raise Refused(f"lane {lane} exited before its agent had a session, so nothing can resume it")
        return state

    def _deliver(self, lane: str, kind: str, data: dict, given: str | None) -> str:
        """Append a reply or message under the lane lock, and relaunch a lane whose supervisor exited. One its
        home gave an id (`given`) is appended once, however often it comes."""
        with lanelock.locked(self.root, lane):
            if given:  # no `steward watch lanes`, which `deliverable` waits for, runs beside a hosted lane
                plainspawn.resolve(self.root, lane, self.environ)
            if known := self._lane(lane).given(given):
                return known
            data |= {"given": given} if given else {}
            state = self.deliverable(lane, kind)
            if kind == "lane.reply" and state.reply_to(data["ask"]) is not None:
                raise Refused(f"ask {data['ask']} of lane {lane} already has a reply")
            record = lanerecord.owned(self.root, lane)
            event = lanes.append(self.root, lane, kind, data, self.environ, by="root")
            if record.get("exited"):
                try:
                    plainspawn.spawn(self.root, lane, self.environ, relaunch=True)
                except BaseException as error:  # any: recorded all the same, said, or a resend doubles it
                    again = "send it again under its id" if given else "do not send it again"
                    recorded = (
                        f"{kind.removeprefix('lane.')} {event['id']} is recorded, and its agent reads it "
                        f"once the lane runs again: {again}"
                    )
                    if isinstance(error, (*ERRORS, ValueError)):  # what `lanecmd.run` refuses with
                        raise Refusal(*Marked(refusals.parts(error)).then(f"; {recorded}")) from None
                    error.add_note(recorded)  # any other, a bug among them, keeps its type and traceback
                    raise
        return event["id"]

    def send(self, lane: str, text: str, given: str | None = None) -> str:
        return self._deliver(lane, "lane.message", {"text": text}, given)

    def reply(self, lane: str, ask: str, text: str, given: str | None = None) -> str:
        return self._deliver(lane, "lane.reply", {"ask": ask, "text": text}, given)

    def report(self, lane: str, kind: str, data: dict) -> str:
        state = self._lane(lane)
        if state.status in lanes.TERMINAL:
            raise Refused(f"lane {lane} is already {state.status}")
        return lanes.append(self.root, lane, kind, data, self.environ, by=lanes.actor(lane))["id"]

    def ask(self, lane: str, question: str, options: list[str]) -> str:
        return self.report(lane, "lane.ask", {"question": question, "options": options})

    def answer(self, lane: str, ask: str, wait: float) -> dict | None:
        reply = self._lane(lane).reply_to(ask)
        return None if reply is None else self._read(reply)

    def check(self, lane: str) -> list[dict]:
        found = []
        for message in self._lane(lane).unread():
            found.append(read := self._read(message))
            if "held" in read:  # as a relaunch's batch, the ones after it wait too: read in order
                break
        return found

    def _read(self, message: dict) -> dict:
        """A reply or message with its `text`, or with `held`, why not, while its blob has not synced here
        yet: one syncs apart from its event (DESIGN §2). A blob that is here but refused still refuses."""
        try:
            return {**message, "text": blobs.text_of(self.root, message["data"].get("text"))}
        except blobs.Missing as error:
            return {**message, "held": str(error)}

    def mark_read(self, lane: str, ids: list[str], via: str) -> None:
        lanes.mark_read(self.root, self._lane(lane), ids, via, self.environ)

    def alive(self, lane: str) -> bool:
        return plainspawn.running(lanerecord.owned(self.root, lane))

    def prompt(self, lane: str) -> bool:
        """False: the agent runs headless (`plainargv.launch_args`), its stdin a pipe closed once its input is
        written, so it never shows an input prompt to wait on."""
        return False

    def turn(self, lane: str) -> Turn | None:
        """A headless agent runs one turn and exits, so while it runs its turn does. Its last step is what
        Claude last wrote to its transcript, as its log holds only its last words, and Codex to its log."""
        record = lanerecord.owned(self.root, lane)
        if record.get("agent") == "codex":
            try:
                return Turn(True, (worktrees_dir(self.root) / f"{lane}.log").stat().st_mtime)
            except FileNotFoundError:
                return None
        session = record.get("session")
        home = environment.claude_dir(self.environ)
        return agentsession.claude_turn(home, session) if plainargv.resumable(session) else None

    def stop(self, lane: str, agent_stopped: bool) -> tuple[str, ...] | None:
        """Stop the supervisor's group (`plainspawn.end_supervisor`), a `plainspawn.unresolved` one's once
        tmux names it, then end its tmux session. A group steward cannot end, or a tmux call that refuses, is
        why the agent may still write, so the retire or resume that asked still records the lane stopped, and
        the watcher leaves it (#231), unless the owner stopped the agent (`agent_stopped`)."""
        said = None
        try:
            plainspawn.resolve(self.root, lane, self.environ)
            record = lanerecord.owned(self.root, lane)
            try:
                plainspawn.end_supervisor(lane, record)
            except Refused as error:
                said = refusals.parts(error)
            started = record.get("supervisor") or {}
            if started.get("tmux") and plaintmux.tmux(self.environ):
                plaintmux.run_tmux(record, self.environ, "kill-session", "-t", f"={started['tmux']}")
        except Refused as error:
            said = (f"its tmux session steward-{lane} may still run: ", *refusals.parts(error))
        return None if agent_stopped else said
