"""An Orca lane's stop (DESIGN §2): its worker stopped and released, then its agent's terminal closed while it
still runs at the lane's worktree (`OrcaStop.stop`), so nothing writes to the worktree after it; else why its
agent may still run, with the remedy."""

from __future__ import annotations

from collections.abc import Mapping

from steward import lanerecord, orca, orcaterminals, orcaworkers, samefile
from steward.refusals import Marked, Refusal, Written, parts

RELEASED = ("released", "already_released")  # worker-release states in which the agent's terminal is closed


class OrcaStop:
    """The stop's part of `orcabackend.OrcaBackend`, which gives it `root` and `environ`."""

    def stop(self, lane: str, agent_stopped: bool) -> tuple[str, ...] | None:
        """Stop the worker, then close its terminal, so its agent cannot write to the worktree any more. It
        goes on only once Orca shows the agent gone: the release closed its terminal, or the terminal on
        record is gone or closed here. An Orca call that fails (`worker-stop`, `worker-release`, `terminal
        show`), a terminal still running that steward cannot close, or none on record is why the agent may
        still write: the retire keeps the tree, and the retire or resume that asked records the lane stopped
        (#115), unless the owner stopped the agent (`agent_stopped`), as on plain (#231). A `worker-stop` that
        never ran (`orca.Uncalled`) refuses, as nothing stopped; once it ran, any later failure is recorded,
        `Uncalled` too. One that Orca answers `dispatch_not_found` (Orca restarted, or forgot it) leaves no
        worker to release, but its agent's terminal may still run (#298), as does a release Orca refuses as
        `dispatch_inactive` (`release`, #544), and a stop it refuses so: orca-ide 1.4.305 stops a worker
        once, and refuses a second stop of one it could not confirm stopped (`stop_unknown`), as every retire
        after one that kept the tree sends (#574). That refusal names none of the worker's helpers, one of
        which may be why the tree was kept (`orcaworkers.stop_worker`), so once the terminal is gone, which
        settles the worker in Orca, steward asks for the stop again and goes on only on its answer (#920)."""
        record = lanerecord.owned(self.root, lane)
        dispatch, terminal = record.get("dispatch"), record.get("terminal")
        # a start refused before its dispatch may leave the terminal it opened (`orcastart.OrcaStart._launch`)
        if not dispatch:
            if not (terminal and record.get("opened")):
                return None
            kept = self._shut(lane, record, None, terminal, Marked(("no worker was dispatched to it",)))
            return None if agent_stopped else kept
        kept: tuple[str, ...] | None = None
        refused = False  # whether Orca refused the stop as `dispatch_inactive`
        try:
            try:
                orcaworkers.stop_worker(self.environ, dispatch)
            except orca.Uncalled as error:  # no Orca call ran, so nothing stopped: the lane stays as it is
                raise Refusal("Orca: ", *parts(error)) from None
            except orca.OrcaError as error:
                if error.code not in (orca.NO_DISPATCH, orca.INACTIVE):
                    raise
                refused = error.code == orca.INACTIVE
                answer = orca.said(error)  # no worker to release: only its agent's terminal may still run
            else:
                # A settled worker's agent still idles in its terminal, which only the release closes, one
                # Orca started (a Codex lane's, before #514). Orca keeps one it does not close (retained,
                # pending) as such even once it is gone, so the retire closes that terminal itself while it
                # still runs (`_close`). Orca never closes a terminal steward opened (`opened`), released or
                # not (B3, #387).
                released, answer = release(self.environ, dispatch)
                if released in RELEASED and not record.get("opened"):
                    return None
            kept = self._shut(lane, record, dispatch, terminal, answer)
            if kept is None and refused:
                orcaworkers.stop_worker(self.environ, dispatch)
        except orca.OrcaError as error:
            kept = _unstopped(lane, error)
        return None if agent_stopped else kept

    def _shut(
        self, lane: str, record: dict, dispatch: str | None, terminal: str | None, answer: tuple[str, ...]
    ) -> tuple[str, ...] | None:
        """After a stop that left the worker's agent terminal to steward (`answer`: what Orca answered the
        release that kept it, the release of a dispatch it took as inactive, or the stop of a dispatch it
        forgot, `Marked`): None once Orca shows `terminal` gone, closed here while it runs at the lane's
        worktree (`_close`), else why it may still run, as a refusal's parts with the remedy, and only then,
        behind their markers, Orca's words and the dispatch it named (#322)."""
        if terminal is None:  # an older failed start's, or one Orca's answer did not name: none to show
            refusal = Marked((f"Orca did not close the terminal of lane {lane}'s worker (", *answer)).then(
                "), and no terminal of it is on record here; close it yourself, then retire or resume "
                f"{lane} again with `--agent-stopped`"
            )
            return refusal.marked("The dispatch", Written(dispatch or ""))
        try:
            at = orcaterminals.terminal_worktree(self.environ, terminal)
        except orca.OrcaError as error:
            return _unstopped(lane, error)
        return None if at is None else self._close(lane, record, terminal, answer, at)

    def _close(
        self, lane: str, record: dict, terminal: str, answer: tuple[str, ...], at: str
    ) -> tuple[str, ...] | None:
        """Close the worker's terminal that Orca kept and that still runs `at` a worktree (#241), as its owner
        would: only the one on the lane's launch record, and only while Orca shows it at the lane's recorded
        worktree, so a retire never closes another terminal. None once it is gone, else why it stays, as a
        refusal's parts, Orca's words, the terminal and where it runs behind their markers; `answer` is what
        Orca answered the release (one it kept, or one of a dispatch it took as inactive), or the stop of a
        dispatch it forgot (`Marked`)."""
        kept = Marked((f"Orca did not close the terminal of lane {lane}'s worker (", *answer)).then(")")
        kept = kept.marked("The terminal", Written(terminal))
        remedy = f"; close it, then retire or resume {lane} again, with `--agent-stopped` once it is stopped"
        recorded = (record.get("worktree"), record.get("resolved"))  # by identity: Orca may name it otherwise
        if not at or not any(path and samefile.same(at, path) for path in recorded):
            where = "elsewhere than at the lane's worktree" if at else "at no worktree"
            refusal = kept.then(f", and it runs {where}, so steward leaves it", remedy)
            return refusal.marked("It runs at", *((Written(at),) if at else ()))
        try:
            orcaterminals.close_terminal(self.environ, terminal)
            if orcaterminals.terminal_worktree(self.environ, terminal) is None:
                return None
            why = Marked(("it still runs after `terminal close`",))
        except orca.OrcaError as error:
            why = orca.said(error)
        return kept.then(", and closing it failed (", *why).then(")", remedy)


def release(environ: Mapping[str, str], dispatch: str) -> tuple[str | None, Marked]:
    """Release the stopped worker of `dispatch`: Orca's release state, and its answer as `orca.said` gives a
    failed call, Orca's state last, for a release that kept the agent's terminal. Orca refuses to release a
    dispatch whose stop it could not confirm (`dispatch_inactive`: `stop_unknown`), which leaves no worker to
    release, as one it forgot does, only its agent's terminal: so no state, and Orca's refusal as the answer
    (#544)."""
    try:
        released = orcaworkers.release_worker(environ, dispatch)
    except orca.OrcaError as error:
        if error.code != orca.INACTIVE:
            raise
        return None, orca.said(error)
    return released, Marked(("worker-release",)).marked("Orca said", Written(released))


def _unstopped(lane: str, error: orca.OrcaError) -> Marked:
    """Why an Orca call that failed while it stopped the lane's worker leaves its agent maybe running, with
    the remedy, as a refusal's parts, Orca's words last (`orca.said`)."""
    stopped = Marked((f"Orca could not stop lane {lane}'s worker (", *orca.said(error)))
    return stopped.then(
        f"); retire or resume {lane} again, with `--agent-stopped` once you stopped its agent"
    )
