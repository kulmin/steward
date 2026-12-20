"""An Orca lane's start (DESIGN §2): its agent launched in a terminal of steward's own at its worktree
(`OrcaStart._launch`), then its task dispatched to a worker in the coordinator's Run (`OrcaStart.start`); on a
refusal, the worker `worker-start` left fenced (`OrcaStart._fence`), and what the start leaves in Orca named
(`_left`)."""

from __future__ import annotations

import shlex
import time
from pathlib import Path

from steward import (
    blobs,
    claudedialogs,
    lanerecord,
    lanes,
    log,
    orca,
    orcaargv,
    orcarepos,
    orcastop,
    orcaterminals,
    orcaworkers,
)
from steward.dispatch import worktrees_dir
from steward.mcp import STEWARD
from steward.refusals import Marked, Refusal, Written, parts

RESTART_WAIT = 5.0  # seconds before the one retry of a start Orca failed at its agent-readiness stage
PROMPT_WAIT = 60.0  # seconds from a Claude lane's terminal's start to its agent's prompt (`_launch`)


class OrcaStart:
    """The start's part of `orcabackend.OrcaBackend`, which gives it `root`, `environ` and `_orca`, and
    `_shut` (`orcastop.OrcaStop`)."""

    def start(self, lane: str) -> None:
        """Dispatch the lane's task to its agent, which steward starts first in a terminal of its own at the
        worktree, on the lane's recorded launch (`_launch`), so it runs on its role's MCP servers alone
        (DESIGN §7 item 4)."""
        record = lanerecord.owned(self.root, lane)
        brief = blobs.get(self.root, record["brief"]).decode()
        title = f"{lane} {record['kind']} {record['repo']}"
        self._orca(
            orcarepos.await_worktree, Path(record["worktree"])
        )  # before the task, so a refusal leaves none
        orcarepos.label_worktree(self.environ, record)
        tasks: dict[str, bool] = {}  # each task the start made and no worker took, and whether Orca failed it
        run: str | None = None  # the coordinator's Run
        bound: bool | None = False  # whether this start bound that Run; None: Orca may have (`Unbound`)
        unread = False  # whether Orca may hold a task this start made that its answer did not name
        unnamed: str | None = None  # a dispatch Orca reported, whose worker may run, no refusal names yet
        try:
            try:
                for retry in (False, True):
                    terminal = self._launch(lane, record)
                    # The Run and the task only once the agent sits at its prompt, so a start refused before
                    # makes neither: no command of Orca's unbinds a Run (#580). The task's Run is recorded
                    # first: the inbox pulls a Run only once a live lane records it (`lanerecord.orca_runs`),
                    # and the worker may report before `worker-start` returns.
                    try:
                        run, made = orcaworkers.ensure_run(
                            self.environ, self.root, f"steward {self.root.name}"
                        )
                        bound = bound or made
                        try:
                            task, run = orcaworkers.create_task(self.environ, brief, title)
                        except orca.Unanswered:  # Orca may have made it all the same
                            unread = True
                            raise
                        tasks[task] = False
                        lanerecord.update_record(self.root, lane, run=run)
                        record = lanerecord.owned(self.root, lane)
                    except (orca.OrcaError, *log.ERRORS) as error:
                        if isinstance(error, orcaworkers.Unbound):  # Orca may have bound a Run all the same
                            bound = bound or None
                        # What the start refuses with closes the agent's terminal first, as `_launch`'s does
                        orcas = isinstance(error, orca.OrcaError)
                        failed = Marked(("Orca: ", *orca.said(error))) if orcas else parts(error)
                        raise self._withdraw(lane, terminal, failed) from None
                    try:
                        worker = orcaworkers.start_worker(
                            self.environ, task, Path(record["worktree"]), terminal
                        )
                        del tasks[task]  # the worker's
                        unnamed = worker.dispatch
                        # Recorded before any other step, a cleanup's Orca call too: so no error and no
                        # interrupt past `worker-start` leaves a worker no record names (#582).
                        data = {
                            "task": worker.task,
                            "dispatch": worker.dispatch,
                            "run": worker.run,
                            "terminal": worker.terminal or terminal,
                        }
                        # first: what the coordinator acts on
                        lanerecord.update_record(self.root, lane, **data)
                        break
                    except orca.OrcaError as error:
                        dispatch = error.dispatch if isinstance(error, orcaworkers.StartFailed) else None
                        running = self._fence(lane, record, error, dispatch)
                        failed = Marked(("Orca: ", *orca.said(error)))
                        if running is None:
                            lanerecord.update_record(self.root, lane, launched=False)
                            # An agent that load kept from becoming ready in time starts on a second try
                            # (#461), a fresh one, as nothing of the first runs now: steward's own terminal is
                            # closed too.
                            ready = (
                                isinstance(error, orcaworkers.StartFailed)
                                and error.stage == orcaworkers.READINESS
                            )
                            if not retry and ready:
                                time.sleep(RESTART_WAIT)
                                continue
                            raise Refusal(*failed) from None
                        # Under the lock: `lane retire` stops that dispatch, or refuses while none names one.
                        if dispatch:
                            unnamed = dispatch
                            lanerecord.update_record(
                                self.root, lane, dispatch=dispatch, terminal=error.terminal or terminal
                            )
                            unnamed = None  # `running` names it
                        raise Refusal(*failed.then(", and ", *running)) from None
            finally:  # every exit, an interrupt or steward's own error too: no task is left ready (#582)
                for task in tasks:
                    tasks[task] = self._failed(task)
        except log.ERRORS as error:  # what the start's refusal catches, Orca's or not
            if not (tasks or bound is not False or unread or unnamed):
                raise
            left = _left(tasks, unread, run, bound, unnamed)
            raise Refusal(*Marked(parts(error)).then(*left)) from None
        lanes.append(self.root, lane, "lane.dispatched", data, self.environ, by="root")

    def _launch(self, lane: str, record: dict) -> str:
        """Start the lane's agent in a terminal of steward's own at its worktree, `steward launch` running
        its recorded argv there, and return that terminal once the agent sits at its prompt: Orca types the
        worker's preamble and task into the agent as it finds it, and a dialog takes typed input as its
        answer, or makes Orca refuse to type (B3, #387; C1, #512). Claude's SessionStart hook marks its
        prompt (`orcaargv.READY`), and steward records the folder trusted in Claude's config first
        (`claudedialogs.trust`), as Orca
        does for every agent it launches; Codex has no hook that runs there, and Orca names the terminal's
        agent codex only at its prompt (`orcaterminals.terminal_agent`). Refused, its terminal closed, when
        the terminal ends first or the prompt does not come in PROMPT_WAIT; one that steward could not close
        stays on record, for `lane retire` to close."""
        worktree, ready = (
            Path(record["worktree"]),
            worktrees_dir(self.root) / orcaargv.READY.format(lane=lane),
        )
        claude, name = record["agent"] == "claude", record["agent"].capitalize()
        if claude:
            claudedialogs.trust(self.environ, worktree)
            ready.unlink(missing_ok=True)  # an earlier launch's, as on a second try
        launch = [str(STEWARD), "--project", str(self.root), "launch"]
        command = shlex.join(["exec", *launch, "--role", record["kind"]])
        lanerecord.update_record(self.root, lane, launched=True)  # first: an agent may run there from now on
        terminal = self._orca(orcaterminals.create_terminal, worktree, lane, command)
        lanerecord.update_record(self.root, lane, terminal=terminal, opened=True)
        deadline = time.monotonic() + PROMPT_WAIT
        while not (claude and ready.exists()):
            try:
                agent = orcaterminals.terminal_agent(self.environ, terminal)
            except orca.OrcaError as error:
                failed: tuple[str, ...] = Marked(("Orca: ", *orca.said(error)))
                break
            if agent is None:
                failed = (
                    f"its terminal ended before {name} reached its prompt; `steward launch` or {name} said "
                    "why there",
                )
                break
            if agent == "codex" and not claude:
                return terminal
            if time.monotonic() > deadline:
                failed = (
                    (
                        f"Claude's SessionStart hook did not mark its prompt reached within {PROMPT_WAIT:g} "
                        "s: it may wait at a dialog, which steward never answers, or a setting "
                        "(`disableAllHooks`, `allowManagedHooksOnly`) may keep the hook from running",
                    )
                    if claude
                    else (
                        f"Orca did not name the terminal's agent codex at its prompt within {PROMPT_WAIT:g} "
                        "s: it may wait at a dialog, such as its sign-in, which steward never answers",
                    )
                )
                break
            time.sleep(0.5)
        else:
            ready.unlink()
            return terminal
        ready.unlink(missing_ok=True)
        raise self._withdraw(lane, terminal, failed)

    def _failed(self, task: str) -> bool:
        """Whether Orca marked the start's `task` failed, so no worker takes it."""
        try:
            orcaworkers.fail_task(self.environ, task)
        except orca.OrcaError:
            return False
        return True

    def _withdraw(self, lane: str, terminal: str, failed: tuple[str, ...]) -> Refusal:
        """The start's refusal `failed`, once it closed the terminal its agent runs in (`_launch`), before any
        dispatch: one that steward could not close stays on record, for `lane retire` to close."""
        try:
            orcaterminals.close_terminal(self.environ, terminal)
            closed = orcaterminals.terminal_worktree(self.environ, terminal) is None
        except orca.OrcaError:
            closed = False
        if closed:  # nothing runs there now: the start's refusal removes the worktree
            lanerecord.update_record(self.root, lane, launched=False, terminal=None, opened=None)
            return Refusal(*failed)
        kept = Marked(("; and steward could not close its terminal, which `steward lane retire` closes",))
        return Refusal(*Marked(failed).then(*kept).marked("The terminal", Written(terminal)))

    def _fence(
        self, lane: str, record: dict, error: orca.OrcaError, dispatch: str | None
    ) -> tuple[str, ...] | None:
        """After a failed `worker-start`: stop the dispatch it left and close the agent's terminal, steward's
        own, which no release closes (`orcastop.OrcaStop.stop`). None when nothing can still write to the
        worktree, else why not and the remedy, as a refusal's parts. A dispatch Orca answers
        `dispatch_not_found` (it restarted, or forgot it) leaves no worker to release, but its agent's
        terminal may still run, which goes as on a retire (`_shut`, #305), as does one whose release Orca
        refuses as `dispatch_inactive` (`orcastop.release`). A start Orca answered STARTING may have its brief
        typed once its agent is ready, which only the stop rules out (`orcaworkers.stop_worker`): unless it
        answers that it stopped one still waiting for its agent, the worker may run, and steward leaves it to
        a retire, as it would run the task twice (#574)."""
        stays = ", so the worktree stays: stop the worker first"
        if dispatch is None:
            unknown = isinstance(error, orca.Unanswered)
            return ("no dispatch names a worker it may have started", stays) if unknown else None
        try:
            try:
                stopped = orcaworkers.stop_worker(self.environ, dispatch)
            except orca.OrcaError as failure:
                if failure.code != orca.NO_DISPATCH:
                    raise
                answer = orca.said(failure)
            else:
                starting = isinstance(error, orcaworkers.StartFailed) and error.state == orcaworkers.STARTING
                if starting and stopped != "stopped":
                    typed = Marked(("Orca may have typed the task in once its agent was ready", stays))
                    typed = typed.marked("Its stop said", Written(stopped))
                    return typed.marked("The dispatch", Written(dispatch))
                answer = orcastop.release(self.environ, dispatch)[1]
                return self._shut(lane, record, dispatch, record["terminal"], answer)
        except orca.OrcaError as failure:
            stopping = Marked(("stopping its dispatch failed (", *orca.said(failure))).then(")", stays)
            return stopping.marked("The dispatch", Written(dispatch))
        # A StartFailed, the one failure that names a dispatch, names its terminal too.
        return self._shut(lane, record, dispatch, error.terminal, answer)


def _left(
    tasks: dict[str, bool], unread: bool, run: str | None, bound: bool | None, dispatch: str | None
) -> Marked:
    """What a refused start leaves in Orca, as words its refusal adds (#582): no command of Orca's removes a
    task or unbinds a Run (orca-ide 1.4.305). Each task it made (`tasks`), failed unless Orca refused that, in
    the coordinator's Run, and that Run when this start `bound` it, which the next start dispatches into. What
    Orca may hold that its answer did not name: a task, when `unread`, and a Run, when `bound` is None. The
    `dispatch` Orca reported and steward could not record, whose worker may still run."""
    where = "the Run this start bound to the coordinator's terminal" if bound else "the coordinator's Run"
    keeps = f"the task{'s' * (len(tasks) > 1)} it made in {where}" if tasks else where if bound else ""
    maybe = f"a task it made {'there' if keeps else 'in ' + where}" if unread else ""
    if bound is None:
        maybe = "a Run bound to the coordinator's terminal"
    held = " and may keep ".join(filter(None, (keeps, maybe and f"{maybe} that steward could not name")))
    commands = (("removes a task", tasks or unread), ("unbinds a Run", bound is not False))
    cannot = " or ".join(what for what, needed in commands if needed)
    kept = f"; Orca {'keeps' if keeps else 'may keep'} {held}, as no command of Orca's {cannot}"
    left = Marked((kept,) if held else ())
    if bound is not False:
        left = left.then(": the next lane start dispatches into that Run")
    if dispatch:
        worker = Marked(("; the worker Orca started may still run, though no record names it",))
        left = left.then(*worker.marked("The dispatch", Written(dispatch)))
    for marker, failed in (("The failed task{}", True), ("The task{} Orca would not mark failed", False)):
        if named := [task for task, ok in tasks.items() if ok is failed]:
            left = left.marked(marker.format("s" * (len(named) > 1)), Written(", ".join(named)))
    return left if run is None else left.marked("The Run", Written(run))
