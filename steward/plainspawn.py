"""A plain lane's supervisor as its launch record holds it (DESIGN §2): started in tmux or in the background
(`spawn`), with its environment and its log (`agent_env`, `open_log`); whether it still runs (`running`); one
whose tmux new-session gave no answer, settled (`unresolved`, `resolve`); and its process group ended
(`end_supervisor`)."""

from __future__ import annotations

import itertools
import os
import subprocess
import sys
import time
from collections.abc import Mapping
from pathlib import Path
from typing import BinaryIO

from steward import agenttmp, lanerecord, lanes, plaintmux, process, refusals, safefiles
from steward.dispatch import CHECKOUT, TMP_NAMES, lane_env, worktrees_dir
from steward.log import ERRORS
from steward.refusals import Marked, Refusal, Refused, Written

SESSION_RETRY = 5.0  # seconds a relaunch waits for its exiting supervisor's tmux session to close


def supervisor(lane: str) -> tuple[str, ...]:
    """What a lane's supervisor's command line holds, checked before any signal to it."""
    return ("lane supervise", lane)


def marker(lane: str) -> str:
    """The environment entry a lane's supervisor, its agent and all they start have (`agent_env`)."""
    return f"STEWARD_LANE={lane}"


def running(record: dict) -> bool:
    """Whether the launch record's supervisor still runs the lane. One that recorded its exit runs it no
    more, though its process may not have ended yet: DEAD and the relaunch read it alike, so such a lane with
    an unread reply or message is relaunched, never judged DEAD first. An `unresolved` one may run, and so may
    an `unlisted` one, whose start time ps could not tell (`_identified`), while a process holds its pid."""
    started = record.get("supervisor") or {}
    return not record.get("exited") and (
        unresolved(record)
        or (bool(started.get("unlisted")) and process.start_time(started["pid"]) is not None)
        or process.alive(started.get("pid"), started.get("pid_start"))
    )


def _identified(pid: int) -> dict:
    """A started supervisor as its launch record holds it: its pid and start time. Off Linux, one whose start
    time ps cannot tell is on record all the same, `unlisted`: it may run, never DEAD, while a process holds
    its pid (`running`), and a stop refuses while its group holds a process, which it cannot identify as the
    supervisor's (`process.stop_group`) (#339). Left off its record, the supervisor would run on unseen, and a
    stop or relaunch would end the last one's group instead, then read "nothing left"."""
    try:
        return {"pid": pid, "pid_start": process.start_time(pid)}
    except process.Unlisted:
        return {"pid": pid, "pid_start": None, "unlisted": True}


def open_log(root: Path, lane: str) -> BinaryIO:
    """The lane's log, open to append; refused (OSError) for a FIFO, a link or anything but a regular file
    that the lane planted at its name, or for a file with a second name, so it neither hangs a launch nor
    sends steward's output elsewhere."""
    log = worktrees_dir(root) / f"{lane}.log"
    return os.fdopen(safefiles.own_file(log, "data", top=safefiles.local_dir(root)), "ab")


def agent_env(root: Path, lane: str, environ: Mapping[str, str]) -> dict[str, str]:
    """The agent's environment: `lane_env`, naming its project and lane, with this steward first on PATH."""
    path = os.pathsep.join(filter(None, [str(CHECKOUT / "bin"), environ.get("PATH")]))
    return {**lane_env(environ), "STEWARD_PROJECT": str(root), "STEWARD_LANE": lane, "PATH": path}


def unresolved(record: dict) -> bool:
    """Whether the launch record's supervisor is one whose `new-session` was sent and gave no answer
    (`spawn`), which may run though no pid of it is on record: taken to run (`running`), so it is neither
    relaunched nor judged dead, until `resolve` finds out."""
    started = record.get("supervisor") or {}
    return not record.get("exited") and bool(started.get("tmux")) and not started.get("pid")


def resolve(root: Path, lane: str, environ: Mapping[str, str]) -> None:
    """Under the lane lock: settle an `unresolved` supervisor once steward's tmux server answers. Its
    session's pane is the supervisor, recorded as `spawn` records one; a server that started before the call
    was sent and has no such session runs none, and a relaunch's that recorded no resume then counts as one
    that ended before it recorded anything (`plainrelaunch.relaunch`). Refused, leaving it unresolved, while
    the server gives no answer, none answers at its socket, or the one that answers started since: an earlier
    one whose socket was deleted may still run the session."""
    record = lanerecord.owned(root, lane)
    if not unresolved(record):
        return
    session, sent = record["supervisor"]["tmux"], record["supervisor"].get("sent", 0)
    code, out, err = plaintmux.run_tmux(
        record, environ, "list-panes", "-a", "-F", "#{start_time} #{pane_pid} #{session_name}"
    )
    if code != 0:  # it lists every pane of a server that answers, so none did
        refusal = Marked(
            (
                f"no tmux server of steward's answered for lane {lane}'s session {session}, which a "
                "new-session that gave no answer may have started; if steward's tmux server for this project "
                "still runs, its socket was deleted: send that server SIGUSR1, which makes the socket anew; "
                "once none runs, stop the lane's agent and whatever it left yourself, then retire or resume "
                f"{lane} with `--agent-stopped`",
            )
        )
        raise Refusal(*refusal.marked("Tmux said", Written(err.strip().decode(errors="replace"))))
    panes = [line.split(" ", 2) for line in out.decode(errors="replace").splitlines()]
    pid = next((int(pid) for _, pid, name in panes if name == session), None)
    if pid is None and any(int(start) >= sent for start, _, _ in panes):  # a server another start made there
        raise Refused(
            f"the tmux server at steward's socket started after lane {lane}'s new-session was sent, so "
            f"its session {session} may still run on an earlier server whose socket was deleted: stop the "
            f"lane's agent and whatever it left yourself, then retire or resume {lane} with `--agent-stopped`"
        )
    found = {**_identified(pid), "tmux": session} if pid else {}
    lanerecord.update_record(root, lane, supervisor={"via": "tmux", **found})
    # As spawn's: a relaunch's counts should its supervisor have ended before it recorded anything (#251), so
    # not once it recorded its resume after the lane's last event at the send (one that recorded its exit is
    # not unresolved).
    after = record["supervisor"].get("after")
    rows = itertools.dropwhile(lambda row: row["id"] != after, lanes.history(root, lane))
    resumed = any(row["kind"] == "lane.resumed" for row in itertools.islice(rows, 1, None))
    relaunch = {"relaunch": record["supervisor"].get("relaunch") is True and not resumed}
    lanes.append(root, lane, "lane.supervisor", {"via": "tmux", **found, **relaunch}, environ, by="root")


def end_supervisor(lane: str, record: dict) -> None:
    """End the process group of the lane's last supervisor on its launch record (`process.stop_group`), or
    refuse, saying why steward cannot (#337): no pid of a supervisor that may have run is on record (a tmux
    one whose new-session gave no answer and that recorded its exit, or one a start that was cut off never
    recorded), a group of its number is left that steward cannot identify as its, the group still holds
    processes after steward's signals, or ps cannot list its processes (#339). A tmux server older than the
    send that answers without the session ran none (`resolve`), so nothing is left to end."""
    started = record.get("supervisor") or {}
    remedy = f"then retire or resume {lane} with `--agent-stopped`"
    if not started.get("pid"):
        if started.get("tmux") or (not started and record.get("launched", True)):
            raise Refusal(
                f"steward cannot identify lane {lane}'s supervisor's process group, as no pid of it is on "
                f"record; stop the lane's agent and whatever it left yourself, {remedy}"
            )
        return
    pid, step = started["pid"], f"stop the lane's agent and whatever it left yourself, {remedy}"
    group = f"lane {lane}'s supervisor's process group {pid}"
    try:
        process.stop_group(pid, started.get("pid_start"), runs=supervisor(lane), marker=marker(lane))
    except process.Unidentified:
        why = (
            "neither that supervisor nor a process it started is found in it"
            if started.get("pid_start")
            else "the supervisor's start time is not on record, so steward cannot tell whether a process in "
            "it is that supervisor or one it started"
        )
        raise Refusal(
            f"steward cannot identify {group}: {why}, so nothing of it is signalled; {step}"
        ) from None
    except process.Remains as error:
        said = Marked((f"{group} still holds processes after steward's SIGKILL; {step}",))
        raise Refusal(*said.marked("The processes left", Written(" ".join(map(str, *error.args))))) from None
    except PermissionError as error:
        said = Marked((f"{group} holds a process steward may not signal; {step}",))
        raise Refusal(*said.marked("The system said", Written(str(error)))) from None
    except process.Unlisted as error:
        said = Marked((f"steward cannot list the processes in {group}, so cannot tell what is left; {step}",))
        raise Refusal(*said.marked("The system said", Written(*error.args))) from None


def spawn(root: Path, lane: str, environ: Mapping[str, str], *, relaunch: bool) -> Exception | None:
    """Start `steward lane supervise` for the lane, in tmux or in the background, and record its PID with
    its start time, whatever ps says (`_identified`). A relaunch first ends the last supervisor's group,
    which may run though it recorded its exit, or hold the agent it orphaned, and refuses while it cannot
    (`end_supervisor`): never two writers in one tree. Its first records what its agent's temporary roots
    are (`tmp_env`), which every run of it gets (`plainsupervise._run`), whoever relaunches it. A supervisor
    whose record cannot be written starts no agent (`plainsupervise._supervise`) and is ended, so a spawn
    refused leaves nothing running; while steward cannot end it, the refusal says it may still run
    (`plaintmux.Unanswered`). Returns why a first spawn's `lane.supervisor` is not logged, if it is not
    (`DispatchBackend.start`). The caller holds the lane lock, which the supervisor waits for."""
    supervise = [
        sys.executable,
        str(CHECKOUT / "bin" / "steward"),
        "--project",
        str(root),
        "lane",
        "supervise",
    ]
    supervise += [lane, "--relaunch"] if relaunch else [lane]
    record = lanerecord.owned(root, lane)
    if relaunch:  # a session it leaves closes as it ends, which new-session waits for (SESSION_RETRY)
        end_supervisor(lane, record)
    if any("\0" in part for part in record.get("argv") or ()):  # project.toml escapes one; Popen takes none
        raise Refused(f"lane {lane}'s agent cannot start: an argument in its argv holds a NUL")
    worktree = Path(record["worktree"])
    command = plaintmux.tmux(environ)
    # Where its server listens, which tmux -S does not make: made for a lane in the background too, before its
    # agent starts, as a Codex sandbox denies only a path that exists at its start, and a later lane on tmux
    # starts the server there while this agent still runs (#449)
    if record.get("server"):
        path = Path(record["server"])
        if command and (why := plaintmux.unlistenable(path)):
            raise Refused(why)
        try:
            path.parent.mkdir(mode=0o700, exist_ok=True)  # a socket there is the owner's alone
        except OSError as error:
            raise Refusal(
                "steward's tmux server's directory could not be made: ", *refusals.parts(error)
            ) from None
    if record.get("tmp_env") is None:  # its first spawn, the start's, or a relaunch's of a record before #427
        # What its agent gets, set or unset, which every run of it gets again (`plainsupervise._run`): its own
        # directory, which the start made, else what `environ` names; and so what a retire deletes (DESIGN §2,
        # #427)
        pinned = {name: environ.get(name) for name in TMP_NAMES}
        if own := record.get("tmp"):
            pinned |= dict.fromkeys(("CLAUDE_CODE_TMPDIR", "TMPDIR"), own[0])
        tmp = own or list(map(str, agenttmp.agent_tmp(record, pinned)))
        lanerecord.update_record(root, lane, tmp_env=pinned, tmp=tmp)
    try:
        # Opened here on both backends, so a log the supervisor could not open is a refusal while nothing
        # started (#234): a supervisor in tmux opens it again itself, where its failure would record nothing.
        with open_log(root, lane) as stderr:
            if not command:
                child = subprocess.Popen(
                    supervise,
                    cwd=worktree,
                    env=agent_env(root, lane, environ),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=stderr,
                    start_new_session=True,  # its own group: stopping it never reaches the coordinator
                )
    except OSError as error:  # nothing started: a refusal, so the lane is never left starting
        raise Refusal("the lane's supervisor could not start: ", *refusals.parts(error)) from None
    if command:
        session = f"steward-{lane}"
        # The session inherits the tmux server's global environment, which may predate this shell's HOME,
        # XDG_* or agent auth, and may hold ORCA_* from the terminal that started the server. So it gets the
        # background path's environment with -e (the supervisor scrubs the agent's environment again).
        argv = ["new-session", "-d", "-P", "-F", "#{pane_pid}", "-s", session, "-c", str(worktree)]
        for name, value in agent_env(root, lane, environ).items():
            argv += [] if name == "TERM" else ["-e", f"{name}={value}"]  # tmux sets its panes' own
        argv += ["--", *supervise]
        # Written ahead (#231): cut off by its bound or however steward ends, the new-session may still start
        # the supervisor (`unresolved`) until tmux answers, but on no server started since `sent` (`resolve`).
        before = {"supervisor": record.get("supervisor"), "exited": record.get("exited")}
        sent = {"via": "tmux", "tmux": session, "sent": int(time.time()), "relaunch": relaunch}
        if relaunch:  # the lane's last event: what its supervisor records follows it (`resolve`)
            sent["after"] = lanes.history(root, lane)[-1]["id"]
        lanerecord.update_record(root, lane, supervisor=sent, exited=False)
        # Only a relaunch meets a session still closing: a first start's is named after its new lane.
        deadline = time.monotonic() + (SESSION_RETRY if relaunch else 0)
        try:
            while True:
                code, out, err = plaintmux.run_tmux(record, environ, *argv)
                if code == 0 or time.monotonic() > deadline:
                    break
                time.sleep(0.1)  # the session of a supervisor that is just exiting has not closed yet
            if code != 0:
                # Decoded with replacements, as git's refusals are: tmux's stderr may be any bytes.
                failed = Marked(("tmux new-session failed",))
                raise Refusal(*failed.marked("Tmux said", Written(err.strip().decode(errors="replace"))))
        except plaintmux.Unanswered:  # it may still make the session: unresolved, as on record
            raise
        except Refused:  # tmux refused, or could not run: nothing started
            lanerecord.update_record(root, lane, **before)
            raise
        pid, via = int(out.split()[0]), {"via": "tmux", "tmux": session}
    else:
        pid, via = child.pid, {"via": "background"}
    data = {**_identified(pid), **via}
    try:
        lanerecord.update_record(root, lane, supervisor=data, exited=False)  # what a stop may end
    except BaseException as error:  # off its record, it would run on unseen (#489): ended
        unended = ()
        try:
            end_supervisor(lane, {"supervisor": data})
        except (
            Refused
        ) as refusal:  # it may run, though it starts no agent (`plainsupervise._supervise`): kept as live
            unended = refusals.parts(refusal)
        if not isinstance(error, (OSError, Refused)):
            raise
        if not unended:
            said = "the lane's supervisor is stopped, as its launch record could not be written: "
            raise Refusal(said, *refusals.parts(error)) from None
        said = f"the lane's supervisor {pid} may still run, as its launch record could not be written: "
        raise plaintmux.Unanswered(*Marked((said,)).then(*refusals.parts(error), "; ", *unended)) from None
    # A relaunch's, which the watcher counts should its supervisor end before it records anything (#251).
    try:
        lanes.append(root, lane, "lane.supervisor", data | {"relaunch": relaunch}, environ, by="root")
    except ERRORS as error:
        if relaunch:
            raise
        return error
    return None
