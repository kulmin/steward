"""`steward watch lanes`: STALL, PROMPT, UNSENT, DEAD, UNDELIVERED, UNPUSHED and LOW, and the relaunch of a
plain lane nothing runs."""

from __future__ import annotations

import datetime
from collections.abc import Callable
from pathlib import Path

from steward import (
    blobs,
    cache,
    clock,
    config,
    dispatch,
    events,
    laneaction,
    lanelive,
    lanelock,
    lanerecord,
    lanes,
    log,
    owngit,
    plainargv,
    plainspawn,
    plainsupervise,
    plaintmux,
    process,
    refusals,
    renewal,
    safefiles,
    shapes,
    watch,
)
from steward.lanes import Lane
from steward.refusals import Refusal, Refused, Written

STALL = 25 * 60  # seconds a starting or running lane may show no sign of life
UNSENT = 60  # seconds after its dispatch from which the watcher looks for an Orca lane's unsent brief
UNPUSHED = 30 * 60  # seconds a commit may stay unpushed
LOW = "lanes.low"  # whether `watch lanes` said LOW and no lane may start since (`_memory`); no `.json` either
_GONE: set[str] = set()  # the lanes `watch lanes` last found gone
_UNCHECKED: set[str] = set()  # and those whose git it last could not run, which it said once
_UNSTARTED: dict[str, str] = {}  # and the failed launch of each whose agent it last said could not start
_HELD: dict[str, str] = {}  # and the message whose blob each one's relaunch last waited for, which it said
_UNRESOLVED: dict[str, str] = {}  # and why tmux last could not say whether each one's supervisor runs, said
_UNTOLD: set[str] = set()  # and those whose agent it last could not tell runs (ps or Orca), which it said
_UNSHOWN: set[str] = set()  # and those whose terminal Orca last could not show, which it said once
_UNREAD: set[str] = set()  # and those whose prompt's draft Orca last could not read, which it said once
# The unstamped wait of each lane `watch lanes` said PROMPT for: its sign of life, its key
_UNSTAMPED: dict[str, tuple[str, str]] = renewal.KEPT.setdefault("unstamped", {})


@lanerecord.once()  # the coordinator check of each Orca call reads the launch records once a tick (#490)
def _tick_lanes(root: Path, environ: dict[str, str]) -> None:
    # First, as the calls to Orca below may take minutes
    _told("memory", lambda: _memory(root, environ), None, _UNTOLD)
    now = clock.now(environ)
    connection = cache.refresh(root)
    try:
        ids = [row["id"] for row in connection.execute("SELECT id FROM lanes WHERE status != 'retired'")]
        histories = {lane: cache.query(connection, subject=lanes.subject(lane)) for lane in ids}
        # the heads of the open PRs `watch github` mirrors, of a snapshot still fresh (`stale_at`), by repo
        fresh = "SELECT repo_id, head FROM prs WHERE state = 'OPEN' AND stale_at > ?"
        pushed = {(row["repo_id"], row["head"]) for row in connection.execute(fresh, (clock.iso(now),))}
    finally:
        connection.close()
    backends: dict[str, dispatch.DispatchBackend] = {}  # one per tick, so Orca's worker list is read once
    for lane, rows in histories.items():
        # Any error is the lane's alone: a synced line is foreign input, and one malformed lane must not stop
        # the watcher judging the others.
        try:
            state = lanes.fold(rows)
            if state is None or not lanerecord.NAME.fullmatch(lane):  # a lane id of a forged lane.started
                continue
            record = lanerecord.record(root, lane)  # a lane's own backend may be a forged one too
            name = record["backend"] if record else state.started.get("backend") or "plain"
            if name not in backends:
                backends[name] = laneaction.BACKENDS[name](root, environ)
            _check_lane(root, environ, now.timestamp(), backends[name], state, rows, pushed)
        except cache.Busy:
            raise  # the cache's, not the lane's: every other lane would wait for it too
        except Exception as error:
            watch.say(lane, error)


def _memory(root: Path, environ: dict[str, str]) -> None:
    """LOW once per episode: the host's available memory fell below the floor lane starts leave free
    (`now.floor`), as running lanes grew or anything else did, before the kernel kills something for it. It
    names the lanes of every project that hold most; steward stops none, and says nothing while none runs. The
    episode ends only once a lane may start again, so memory that stays around the floor says it once, and it
    is on file, so a watcher armed again meanwhile does not say it again."""
    from steward import now  # here: `now` is a tick's time in the functions below

    project = config.load(root)
    available, total = now.host_memory(environ)
    least, source = now.floor(project, total)
    said, local = cache.monitors_dir(root) / LOW, safefiles.local_dir(root)
    if shapes.stored(said, bool, top=local):
        if now.memory(project, environ)[1] is None:
            safefiles.replace(said, "false", top=local)
    elif available < least and (host := lanelive.on_host(root, environ)).live:
        text = f"{available} MiB available on this host, below the floor of {least} MiB ({source}), so no "
        data = {"text": log.fitted(f"{text}lane starts; {_largest(host)}")}
        events.append(
            root, "host.low", actor="monitor:lanes", subject="host:memory", data=data, environ=environ
        )
        safefiles.replace(said, "true", top=local)


def _largest(host: lanelive.OnHost) -> str:
    """The three lanes live on this host, of any project, whose processes hold the most memory."""
    trees = {}
    for root, lane in host.live:
        if tree := (lanerecord.record(root, lane) or {}).get("worktree"):
            trees[tree] = f"{lane} of {root}"
    try:
        used = process.resident(trees)
    except OSError as error:
        return f"which lanes hold most cannot be told: {log.recordable(*refusals.parts(error))}"
    most = [f"{trees[tree]} {used[tree]} MiB" for tree in sorted(used, key=used.get, reverse=True)[:3]]
    others = f" (other projects' cannot be told: {host.unread})" if host.unread else ""
    return f"the lanes that hold most: {', '.join(most) or 'none'}{others}"


def _check_lane(
    root, environ, now: float, backend, state: Lane, rows: list, pushed: set[tuple[str, str]]
) -> None:
    def write(kind: str, text: str, **data) -> None:
        lanes.append(root, state.id, kind, {"text": text, **data}, environ, by="monitor:lanes")

    # Every verdict but STALL, and the relaunch, acts on what steward launched here: a lane with no launch
    # record on this host is only judged STALL, from its events.
    record = lanerecord.record(root, state.id)
    relaunched = record is not None and state.status not in lanes.TERMINAL and _relaunch(root, environ, state)
    if state.status not in lanes.TERMINAL and not relaunched:
        # Decided and written under the lane's lock, on the lane's events as they are now, never as the
        # snapshot had them: an ask, exit, reply, `lane send` or relaunch since is judged as it left the lane
        # (#351), `lane retire` settles the lane under the lock, and a heartbeat the lane wrote since the
        # snapshot (without the lock) is a sign of life, not a STALL. The watcher never waits for that lock: a
        # lane another holds it for, a retire while Orca removes its tree among them, is checked on a later
        # tick (#127).
        with lanelock.locked(root, state.id, wait=0) as free:
            if not free:
                return
            rows = lanes.history(root, state.id)
            current = lanes.fold(rows) or state
            life, since = _life(rows)
            last = str(rows[life]["ts"])  # a synced line's may be missing: a ValueError, reported per lane
            quiet = now - datetime.datetime.fromisoformat(last).timestamp()
            record = lanerecord.record(root, state.id)
            launched = record and record.get("dispatch" if backend.name == "orca" else "supervisor")
            live = current.status in ("starting", "running", "exited")
            # The unread messages no relaunch delivers any more, as each is said once (UNDELIVERED, below).
            told = {
                key
                for row in rows
                if row["kind"] == "lane.undelivered"
                for key in lanes.event_data(row).get("messages") or []  # a list of strs (`eventread.SHAPES`)
            }
            spent = [
                key
                for message in current.unread()
                if current.deliveries.get(key := message["id"], 0) >= lanes.MAX_DELIVERIES and key not in told
            ][: lanes.BATCH]
            # Whether nothing runs the agent, by the backend's read, never the status: an `asked` lane's agent
            # may run on, and a `running` one's supervisor may have been killed.
            stopped = (
                (live or spent)
                and launched
                and not _told(state.id, lambda: backend.alive(state.id), True, _UNTOLD)
            )
            gone = live and stopped
            # A lane still starting is DEAD only once a later tick finds it gone again (#27).
            judged = gone and (current.status != "starting" or state.id in _GONE)
            (_GONE.add if gone else _GONE.discard)(state.id)
            # A lane may forge its exit's error, or its phase, a few KB long: cut to fit, with no blob, whose
            # store a lane may have planted (#291).
            what = "its Orca worker no longer runs" if backend.name == "orca" else "no process runs it"
            # A plain lane left a reply or message to deliver is relaunched on the next tick, not DEAD first.
            if judged and not _due(record, current) and "lane.dead" not in since:
                write("lane.dead", log.fitted(f"{what} (", Written(current.exited or current.status), ")"))
            elif not gone and live and quiet >= STALL and "lane.stall" not in since:
                stalled = f"no heartbeat or phase change for {clock.span(quiet)} (phase "
                write("lane.stall", log.fitted(stalled, Written(current.phase or "-"), ")"))
            # UNDELIVERED once per unread message past MAX_DELIVERIES while nothing runs the agent: no
            # relaunch delivers it any more, refused or unread, so the coordinator is told what to do (#488),
            # and why: the last launch's exit, or that nothing runs it, for one that recorded none.
            if spent and stopped:
                given = f"no relaunch is left to deliver message {', '.join(spent)} ("
                step = f"): fix the cause, then `steward lane send {state.id}` it again, or retire the lane"
                why = Written(current.exited or what)
                write("lane.undelivered", log.fitted(given, why, step), messages=spent)
            # PROMPT once per wait on an input prompt: an agent that waits sends no sign of life, so STALL
            # alone would say only that, 25 minutes on, and a lane that asked may wait on one too (#332).
            # - A read that finds no wait (False) ends the wait, stamped or not. One that cannot tell (None:
            #   no `agentWait`, a refusal, no answer, a terminal that no longer runs) ends none.
            # - A wait Orca stamps is the one its stamp (`since`) names. One it stamps none for is the one
            #   since the last read that found no wait or a stamped one, or since the lane's last sign of
            #   life. Its key is minted in memory at the first read of it, so a restart during it says it
            #   once more, never not at all.
            # - One PROMPT per wait: the lane's events hold each said wait's key, after a restart too.
            if current.status not in lanes.TERMINAL and launched and not gone:
                shown = _told(state.id, lambda: backend.prompt(state.id), None, _UNSHOWN)
                if shown is False or (shown and shown[0] is not None):
                    _UNSTAMPED.pop(state.id, None)
                if shown:
                    stamp, screen = shown
                    wait = stamp
                    if stamp is None:
                        if _UNSTAMPED.get(state.id, (None,))[0] != rows[life]["id"]:
                            _UNSTAMPED[state.id] = (rows[life]["id"], events.ulid(int(now * 1000)))
                        wait = _UNSTAMPED[state.id][1]
                    said = [lanes.event_data(row).get("wait") for row in rows if row["kind"] == "lane.prompt"]
                    if wait not in said:
                        waits = "its agent waits on an input prompt; its terminal shows: "
                        write("lane.prompt", log.fitted(waits, screen), wait=wait)
            # UNSENT once: an Orca lane whose prompt holds the brief Orca typed there and never submitted,
            # which only STALL would say, 25 minutes on (#562). Steward presses Enter there once, and only on
            # that draft, never on silence: other text there (an agent slow to its first event, the owner
            # typing) is never pressed. It looks UNSENT seconds after the dispatch, while Orca may still
            # submit it, and until the agent writes, which shows its turn started.
            dispatched = [row["ts"] for row in rows if row["kind"] == "lane.dispatched"][-1:]
            waited = (
                now - datetime.datetime.fromisoformat(str(dispatched[0])).timestamp() if dispatched else 0
            )
            if (
                backend.name == "orca"
                and launched
                and not gone
                and waited >= UNSENT
                and not {row["kind"] for row in rows} & {*lanes.AGENT_KINDS, "lane.unsent"}
                and (draft := _told(state.id, lambda: backend.unsent(state.id), None, _UNREAD))
            ):
                stayed = f"its brief sat unsent in its prompt {clock.span(waited)} after dispatch; steward "
                try:
                    backend.submit(state.id)
                    did, then = ("pressed Enter there once; should no heartbeat follow, read",), "and"
                except Refused as error:
                    did = ("could not press Enter there (", *refusals.parts(error), "): press it in")
                    then = "or"
                retire = f" {then} retire it (`steward lane retire {state.id}`), then start a new lane. "
                terminal = Written(record["terminal"])
                write(
                    "lane.unsent",
                    log.fitted(stayed, *did, " terminal ", terminal, retire, "It held: ", draft),
                )
    if record is not None:
        # A git directory git cannot read, a lane's link or one past the walk's bounds (`followed`), which
        # `lane retire` names: said once while it lasts, by the tick, which goes on to the other lanes.
        try:
            _unpushed(root, now, record, rows, write, pushed)
        except Refused:
            if state.id in _UNCHECKED:
                return
            _UNCHECKED.add(state.id)
            raise
        _UNCHECKED.discard(state.id)


def _life(rows: list) -> tuple[int, set[str]]:
    """The index of the lane's last sign of life (the last event of the lane, its supervisor or root, but a
    message to it), and the kinds this watcher wrote since then."""
    life = max(
        (
            index
            for index, row in enumerate(rows)
            if not (row["actor"] or "").startswith("monitor:") and row["kind"] != "lane.message"
        ),
        default=0,
    )
    return life, {row["kind"] for row in rows[life + 1 :]}


def _due(record: dict, state: Lane) -> bool:
    """Whether the watcher relaunches the lane once nothing runs it: it has a reply or message to deliver and
    a session to resume, which only a plain lane's launch record holds."""
    return plainargv.resumable(record.get("session")) and bool(state.deliverable())


def _relaunch(root: Path, environ: dict[str, str], state: Lane) -> bool:
    """Relaunch a plain lane no supervisor runs that has an unread reply or message (DESIGN §2), so a killed
    supervisor loses nothing. The agent it may have orphaned is ended first: never two writers in one tree.
    What runs, what is stopped and which session resumes are this host's launch record's, never the log's.
    True also while another holds the lane's lock, while the first message to deliver names a blob not here
    yet, or while a supervisor whose new-session timed out may run, until a tick finds out
    (`plainspawn.resolve`), so the lane is left, unjudged, to a later tick. Why it cannot find out is said
    once while it lasts."""
    record = lanerecord.record(root, state.id)
    if record is None or record.get("backend") != "plain":
        return False
    if plainspawn.unresolved(record):  # a timed-out new-session's supervisor may run: found out first (#231)
        with lanelock.locked(root, state.id, wait=0) as free:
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
    if not state.deliverable() or _told(state.id, lambda: plainspawn.running(record), True, _UNTOLD):
        return False
    with lanelock.locked(root, state.id, wait=0) as free:  # as `lane reply`: decided under the lock
        if not free:
            return True
        state, record = lanes.read(root, state.id), lanerecord.owned(root, state.id)
        if (
            state.status in lanes.TERMINAL
            or not _due(record, state)
            or _told(state.id, lambda: plainspawn.running(record), True, _UNTOLD)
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


def _told(lane: str, check: Callable, unknown, failing: set[str]):
    """`check()`, what one of the lane's checks tells, or `unknown` while it cannot tell: ps fails (#339), or
    Orca refuses, times out or answers what steward does not read (`OrcaBackend._orca`). That is said once
    while it lasts, never on its text, which Orca makes new for each refusal, and the lane's other judgements
    go on: a lane whose agent cannot be told to run is taken to run, neither DEAD nor relaunched, and still
    judged STALL, PROMPT, UNSENT and UNPUSHED."""
    try:
        told = check()
    except (process.Unlisted, Refused, config.ConfigError) as error:
        if lane not in failing:
            failing.add(lane)
            watch.say(lane, error)
        return unknown
    failing.discard(lane)
    return told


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


def _unpushed(root: Path, now: float, record: dict, rows: list, write, pushed: set[tuple[str, str]]) -> None:
    """UNPUSHED once per head: the lane's commits no remote has (`owngit.unpushed`), nor a head of an open
    PR of its repo in a fresh snapshot of `watch github`'s mirror (`pushed`), the oldest past UNPUSHED: a lane
    that pushed by URL leaves its remote-tracking ref behind (#407). Read from those refs and the mirror,
    which a tick can afford, never asking origin: a lane that forges a ref, or points its `commondir` at refs
    of its own (`lane_git`), hides only this alert, never work from a retire, which asks origin, refuses a
    `commondir` that leads elsewhere and counts a ref planted in the git directory."""
    worktree = Path(record["worktree"])
    if not worktree.is_dir():
        return
    # ended with `--`, so a top-level entry named HEAD (`head` where names fold) is never ambiguous (#369)
    revisions = [*owngit.unpushed(record), "--not", "--remotes", "--"]
    # The mirrored heads go on stdin, each one revision; one this clone does not hold is left out
    # (`--ignore-missing`), never fetched (`lane_git`), so its commits count as not pushed.
    heads = "\n".join(f"^{head}" for repo, head in pushed if repo == record["repo"])
    log = owngit.lane_git(
        root / "src" / record["repo"],
        record,
        *("log", "--format=%H %ct", "--ignore-missing", "--stdin", *revisions),
        stdin=heads,
    )
    commits = [line.split() for line in log.splitlines()]
    if not commits:
        return
    head, oldest = commits[0][0], min(int(seconds) for _, seconds in commits)
    flagged = {lanes.event_data(row).get("head") for row in rows if row["kind"] == "lane.unpushed"}
    if now - oldest >= UNPUSHED and head not in flagged:
        write(
            "lane.unpushed",
            f"{len(commits)} commits not pushed, the oldest for {clock.span(now - oldest)}",
            head=head,
        )


watch.WATCHERS["lanes"] = watch.Watcher(
    "STALL, PROMPT, UNSENT, DEAD, UNDELIVERED and UNPUSHED lanes, and LOW memory on the host; relaunches a "
    "plain lane with an unread reply that nothing runs",
    {
        "lane.stall": "STALL",
        "lane.prompt": "PROMPT",
        "lane.unsent": "UNSENT",
        "lane.dead": "DEAD",
        "lane.undelivered": "UNDELIVERED",
        "lane.unpushed": "UNPUSHED",
        "host.low": "LOW",
    },
    lambda root, environ, *_: _tick_lanes(root, environ),
)
