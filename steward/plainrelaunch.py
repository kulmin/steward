"""The relaunch of a plain lane nothing runs that has an unread reply or message to deliver (`due`,
`relaunch`), which `steward watch lanes` tries first on each tick, before it judges the lane, and its agent
that could not start, said once per failed launch (`_unstarted`, `_say_unstarted`)."""

from __future__ import annotations

from pathlib import Path

from steward import (
    blobs,
    lanelock,
    lanerecord,
    lanes,
    plainargv,
    plainspawn,
    plainsupervise,
    plaintmux,
    refusals,
    untold,
    watch,
)
from steward.lanes import Lane
from steward.refusals import Refusal, Refused

# The failed launch of each lane whose agent `watch lanes` last said could not start
_UNSTARTED: dict[str, str] = {}
_HELD: dict[str, str] = {}  # the message whose blob each lane's relaunch last waited for, which it said
_UNRESOLVED: dict[str, str] = {}  # why tmux last could not say whether each lane's supervisor runs, said


def due(record: dict, state: Lane) -> bool:
    """Whether the watcher relaunches the lane once nothing runs it: it has a reply or message to deliver and
    a session to resume, which only a plain lane's launch record holds."""
    return plainargv.resumable(record.get("session")) and bool(state.deliverable())


def relaunch(root: Path, environ: dict[str, str], state: Lane, *, wait: float | None = 0) -> bool:
    """Relaunch a plain lane no supervisor runs that has an unread reply or message (DESIGN §2), so a killed
    supervisor loses nothing. The agent it may have orphaned is ended first: never two writers in one tree.
    What runs, what is stopped and which session resumes are this host's launch record's, never the log's.
    True also while another holds the lane's lock (longer than `wait`, as `lanelock.locked` takes it), while
    the first message to deliver names a blob not here yet, or while a supervisor whose new-session timed out
    may run, until a tick finds out (`plainspawn.resolve`), so the lane is left, unjudged, to a later tick.
    Why it cannot find out is said once while it lasts."""
    record = lanerecord.record(root, state.id)
    if record is None or record.get("backend") != "plain":
        return False
    if plainspawn.unresolved(record):  # a timed-out new-session's supervisor may run: found out first (#231)
        with lanelock.locked(root, state.id, wait=wait) as free:
            if free:
                try:
                    plainspawn.resolve(root, state.id, environ)
                except Refused as error:
                    if _UNRESOLVED.get(state.id) != (said := str(error)):
                        _UNRESOLVED[state.id] = said
                        watch.say(state.id, error)
                else:
                    _UNRESOLVED.pop(state.id, None)
        return True
    _say_unstarted(state)
    if not state.deliverable() or untold.told(
        state.id, lambda: plainspawn.running(record), True, untold.UNTOLD
    ):
        return False
    with lanelock.locked(root, state.id, wait=wait) as free:  # as `lane reply`: decided under the lock
        if not free:
            return True
        state, record = lanes.read(root, state.id), lanerecord.owned(root, state.id)
        if (
            state.status in lanes.TERMINAL
            or not due(record, state)
            or untold.told(state.id, lambda: plainspawn.running(record), True, untold.UNTOLD)
        ):
            return False
        if state.relaunching:
            # The last relaunch's supervisor ended before it recorded anything (#251): a tmux pane that could
            # not exec it, as for a steward venv or checkout that moved, or a steward that exited or raised
            # first, on either backend. It counts as a relaunch whose spawn refused.
            said = ("the lane's supervisor ended before it recorded anything; the lane's log may say why",)
            if not (state := _unstarted(root, environ, state, said)).deliverable():
                return False
        first = state.deliverable()[0]
        try:
            blobs.text_of(root, first["data"].get("text"))
        except blobs.Missing as error:  # it syncs apart from its event (DESIGN §2): held, counting nothing
            if _HELD.get(state.id) != first["id"]:
                _HELD[state.id] = first["id"]
                waits = "its relaunch waits, however long, for message "
                remedy = "'s blob to sync here (retire the lane should it never arrive): "
                watch.say(
                    state.id, Refusal(waits, refusals.Written(first["id"]), remedy, *refusals.parts(error))
                )
            return True
        except (blobs.BlobError, OSError):  # refused: a failed relaunch, which its supervisor counts
            pass
        try:
            plainspawn.spawn(root, state.id, environ, relaunch=True)
        except plaintmux.Unanswered as error:  # a supervisor may still start or run: counted as nothing,
            watch.say(state.id, error)  # found out next tick, and the lane's other checks go on
        except Refused as error:
            # What spawn refuses (on both backends a NUL in the argv of a record main wrote or a log it cannot
            # open; a last supervisor's group it cannot end; in tmux a failed new-session; in the background
            # a supervisor Popen cannot start, as in a worktree that is gone) is a relaunch whose agent could
            # not start, as one whose supervisor could not start it.
            return bool(_unstarted(root, environ, state, refusals.parts(error)).deliverable())
    return True


def _unstarted(root: Path, environ: dict[str, str], state: Lane, said: tuple[str, ...]) -> Lane:
    """Under the lane lock: write the exit of a relaunch whose agent could not start, which counts toward
    MAX_DELIVERIES, the lane being judged once none is left, and say it once. The lane as it is then."""
    delivered = [message["id"] for message in state.deliverable()[: lanes.BATCH]]
    plainsupervise.unstarted(root, state.id, said, environ, by="monitor:lanes", delivered=delivered)
    state = lanes.read(root, state.id)
    _say_unstarted(state)
    return state


def _say_unstarted(state: Lane) -> None:
    """Say once per failed launch, until the lane's next launch, that its agent could not start: on a spawn
    the watcher's relaunch refused, or in a supervisor either backend started (`plainsupervise.unstarted`)."""
    if state.unstarted and _UNSTARTED.get(state.id) != state.unstarted[0]:
        _UNSTARTED[state.id], error = state.unstarted
        watch.say(state.id, Refused(error))  # as the lane's events hold it: `Written`
