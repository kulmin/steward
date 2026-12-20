"""`steward watch restart`: what runs on an older version than the one installed is restarted onto it, at a
safe point, and carries on (DESIGN §2, "Restarts onto an installed update", #631). Steward installs nothing:
the OS, a package manager or the tool's own updater does that.

Two targets. This root's own session, when `<agent> --version` names a newer harness than the session that
runs now shows: between two of its turns, and while the coordinator starts or retires no lane, it ends the
session and what it started, its watchers aside, then types `steward root --again <session>` into the same
terminal, or opens a new one when that one is gone, which resumes the conversation in the root on the
installed harness; once that has ended without running, a fresh start follows. And Orca's app, for the whole
host, when `--version` names a newer Orca than the app that runs: while every coordinator on the host is
between turns and starts or retires no lane, it ends the app and starts it as it was started, in the desktop
session's environment, never as a child of its own. Orca's terminals run in its daemons and outlive the app,
so lanes and coordinators run on; one with a process among the app's own is waited for until it ended, and a
lane's report in the gap waits for the app (`orca.GAP`). Each counts as done once it is seen running on the
installed version. Each target is tried once per installed version (`TRIED`); one that fails is said once,
as a RESTART line.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import NamedTuple

from steward import (
    arming,
    cache,
    children,
    dispatch,
    events,
    lanes,
    locks,
    log,
    orca,
    orcacoordinator,
    orcaterminals,
    process,
    safefiles,
    shapes,
    watch,
)
from steward.project import ProjectError
from steward.refusals import Refusal, Refused, Written, parts

VERSION = re.compile(r"\d+(?:\.\d+)+")
TRIED = "restart.tried"  # in `local/monitors/`: the installed version each target was last tried for
HOLD = "restarting.lock"  # in `local/monitors/`: a lane start or retire holds it shared, a restart alone
HELD_WAIT = 300.0  # seconds a lane start or retire waits for a restart
TAIL = 4 << 20  # bytes of a transcript's end read for its last turn
ENDS = ((signal.SIGTERM, 30.0), (signal.SIGKILL, 10.0))  # how a session or the app ends, and each one's wait
ROOT_WAIT = 120.0  # seconds a session started again may take to be seen running on the installed version
RUN_WAIT = 30.0  # seconds a call of tmux, systemctl, systemd-run or open may take
READY_WAIT = 120.0  # seconds a started Orca may take to answer as running
DISPLAYS = ("DISPLAY", "WAYLAND_DISPLAY")  # one shows the user manager's environment has a desktop session
APP = re.compile(r"(.+?\.app)/Contents/")  # a Mac app's bundle, from the path of a file in it


@contextlib.contextmanager
def held_off(root: Path) -> Iterator[None]:
    """Where the coordinator starts or retires a lane, which a restart would break: no restart begins
    meanwhile, and one under way is waited for, HELD_WAIT at most. A lane's own command holds nothing, as a
    Codex lane's sandbox cannot open the lock: its report waits for Orca instead (`orca.GAP`)."""
    with _hold(root, timeout=HELD_WAIT, shared=True) as free:
        if not free:
            raise Refused(f"steward still restarts Orca or the coordinator after {HELD_WAIT:g} s: try again")
        yield


@contextlib.contextmanager
def _holding(roots: list[Path]) -> Iterator[bool]:
    """Whether this process holds the restart lock of each of `roots`, none of which a lane start or retire
    holds then; at once."""
    with contextlib.ExitStack() as stack:
        yield all(stack.enter_context(_hold(root, timeout=0)) for root in roots)


def _hold(root: Path, **how) -> contextlib.AbstractContextManager[int]:
    cause = "steward cannot take the lock a restart takes, so it cannot tell whether one runs"
    return locks.locked(cache.monitors_dir(root) / HOLD, top=safefiles.local_dir(root), cause=cause, **how)


def _tried(root: Path) -> dict:
    path = cache.monitors_dir(root) / TRIED
    return shapes.stored(path, {"session": str, "orca": str}, top=safefiles.local_dir(root)) or {}


def _try(root: Path, target: str, version: str) -> None:
    """Record that `target` is tried for `version`, before anything is ended, so it is never tried again."""
    text = json.dumps({**_tried(root), target: version})
    safefiles.replace(cache.monitors_dir(root) / TRIED, text, top=safefiles.local_dir(root))


def _newer(installed: str | None, running: str | None) -> bool:
    if not (installed and running and VERSION.fullmatch(installed) and VERSION.fullmatch(running)):
        return False
    return tuple(map(int, installed.split("."))) > tuple(map(int, running.split(".")))


def installed(agent: str, environ: Mapping[str, str]) -> str | None:
    """The version `<agent> --version` names, as the next start runs it, or None when it names none. It reads
    nothing of the terminal `steward root` runs in."""
    pipes = {"stdin": subprocess.DEVNULL, "stdout": subprocess.PIPE}
    try:
        with children.group([agent, "--version"], env=dict(environ), **pipes) as child:
            said = child.communicate(timeout=30)[0].decode(errors="replace")
    except (OSError, subprocess.TimeoutExpired):
        return None
    return (found := VERSION.search(said)) and found[0]


# A session, as its agent's files show it.


class Session(NamedTuple):
    id: str  # what resumes it
    version: str | None  # the harness it runs on
    idle: bool  # its last turn ended
    written: float  # when its transcript was last written


def _session(record: dict) -> Session | None:
    """The session that runs now as the root on record (`arming.recorded`), by its agent's files in its
    `home`; None while they do not tie one to it. Claude names it for its process in `sessions/<pid>.json`,
    with the version that runs, and names the next one there after a /clear (`sessionId`, `version`; claude
    2.1.347); its transcript is `projects/*/<session>.jsonl`, whose turn ends with a `turn_duration`. Codex
    names it to its tools alone, so it is the one on record (`steward adopt` records it), while its rollout is
    the one its home wrote last: after a /new, the next one is, until adopt records that. Its version is the
    one `steward root` recorded as it started the process, or none for one adopted: a rollout names the
    version it began on, a resumed one too, never the one that runs; its turns are a `task_started` and a
    `task_complete` or `turn_aborted` (codex-cli 0.177.4)."""
    if not (home := record.get("home")):
        return None
    home = Path(home)
    try:
        if record["agent"] == "claude":
            live = json.loads((home / "sessions" / f"{record['pid']}.json").read_text())
            named, version = (
                (live.get("sessionId"), live.get("version")) if isinstance(live, dict) else ("", "")
            )
            path = (
                sorted(home.glob(f"projects/*/{_escaped(named)}.jsonl"))[-1]
                if isinstance(named, str)
                else None
            )
        else:
            named, version = record.get("session"), record.get("version")
            path = max(home.glob("sessions/*/*/*/rollout-*.jsonl"), key=lambda each: each.stat().st_mtime)
        if not (named and path and path.name.endswith(f"{named}.jsonl")):
            return None
        rows, written = _rows(path), path.stat().st_mtime
    except (IndexError, OSError, ValueError):  # no such file, or none that holds JSON
        return None
    idle = None
    for row in reversed(rows):
        if record["agent"] == "claude":
            ends, begins = row.get("subtype") == "turn_duration", row.get("type") in ("user", "assistant")
        else:
            payload = row.get("payload") if isinstance(row.get("payload"), dict) else {}
            kind = payload.get("type") if row.get("type") == "event_msg" else None
            ends, begins = kind in ("task_complete", "turn_aborted"), kind == "task_started"
        if idle is None and (ends or begins):
            idle = ends
    return Session(named, version if isinstance(version, str) else None, bool(idle), written)


def _escaped(text: str) -> str:
    """`text` as a glob matches it alone."""
    return re.sub(r"([*?\[])", r"[\1]", text)


def _rows(path: Path) -> list[dict]:
    """The JSON objects of a transcript's last TAIL bytes, in order."""
    with path.open("rb") as file:
        size = file.seek(0, os.SEEK_END)
        file.seek(max(0, size - TAIL))
        lines = file.read().split(b"\n")
    rows = []
    for line in lines[1:] if size > TAIL else lines:  # the first one cut in the middle
        with contextlib.suppress(ValueError, RecursionError):  # a line cut short, or nested past the decoder
            if isinstance(row := json.loads(line), dict):
                rows.append(row)
    return rows


# The watcher.


def _tick(root: Path, environ: dict[str, str], *_) -> None:
    """Restart this root's session, then Orca's app, each once it is due and safe."""
    _restart_session(root, environ)
    _restart_orca(root, environ)


def _restart_session(root: Path, environ: dict[str, str]) -> None:
    if (record := arming.armed(root)) is None or not (found := _session(record)) or not found.idle:
        return
    agent, version = record["agent"], installed(record["agent"], environ)
    if not _newer(version, found.version) or _tried(root).get("session") == version:
        return
    what = f"the coordinator's {agent} from {found.version} onto {version}"
    with _holding([root]) as alone:
        if not alone:
            return
        try:
            if (where := _again(root, record, version, environ)) is None:
                return
        except watch.ERRORS as error:
            _try(root, "session", version)
            runs = f"the coordinator runs as pid {now['pid']}" if (now := arming.armed(root)) else "none runs"
            _failed(root, environ, agent, f"the restart of {what} failed, and {runs}", error)
            return
    text = f"steward restarted {what}, in {where}"
    _log(root, environ, "restart.done", f"restart:{agent}", text, found.version, version)


def _again(root: Path, record: dict, version: str, environ: dict[str, str]) -> str | None:
    """End the session and all it started but its watchers, each of which ends by itself with its root
    (`--parent`, a Codex root's `--wake`), and what it relaunched runs on; then start the session again in the
    root, by `steward root --again` in its terminal, or in a new one when that is gone; where it runs on
    `version` then, and what of the session runs on, as steward could not end it. Once that start ended
    without, one that starts afresh follows. None, with nothing ended, when a turn began by the last step
    before the end. Refused before the session ends when nothing could start it again, with the session
    running when its root did not end, and after when no session is seen running on `version`."""
    terminal = _terminal(root, environ)
    watcher = re.compile(rf" --(?:parent|wake) {record['pid']}(?: |$)")  # as `arming.arm` binds them
    below = process.below(record["pid"], lambda pid: bool(watcher.search(process.command(pid) or "")))
    ending = [(record["pid"], record["started"]), *((pid, process.start_time(pid)) for pid in below)]
    if not ((found := _session(record)) and found.idle):  # judged again, as the last step before the end
        return None
    _try(root, "session", version)
    if record["pid"] in (left := _end(ending)):
        raise Refused(f"session {record['pid']} did not end, even killed")
    kept = (
        f"; its processes {', '.join(map(str, left))} run on, as steward could not end them" if left else ""
    )
    launcher = [str(dispatch.CHECKOUT / "bin" / "steward"), "--project", str(root), "root"]
    launcher += ["--agent", record["agent"], "--again"]
    gone = record
    for again in (found.id, ""):
        since = time.time()
        command = f"cd -- {shlex.quote(str(root))} && {shlex.join([*launcher, again])}"
        terminal, given = _type(root, environ, terminal, command), terminal
        kind = "Orca terminal" if _in_orca(terminal) else "tmux pane"
        where = f"{'its' if terminal == given else 'a new'} {kind} {terminal}"
        deadline = time.monotonic() + ROOT_WAIT
        while True:
            last = arming.recorded(root)
            if last and (last["pid"], last["started"]) != (gone["pid"], gone["started"]):
                if not process.alive(last["pid"], last["started"]):
                    break  # it ended: the next start follows in its shell
                if (now := _session(last)) and now.version == version and now.written >= since:
                    return (where if again else f"{where}, afresh, as the resumed session ended") + kept
            if time.monotonic() >= deadline:
                raise Refused(f"no session started again was seen running on {version} in {ROOT_WAIT:g} s")
            time.sleep(0.2)
        gone = last
    raise Refused(f"neither the resumed session nor a fresh one ran on {version}")


def _terminal(root: Path, environ: Mapping[str, str]) -> str:
    """The terminal the root runs in, by what its environment names, while it runs: its Orca terminal's
    handle, its tmux pane; else "" when tmux can start one; refused when nothing can."""
    if orcacoordinator.in_terminal(environ, root)[0]:
        handle = environ["ORCA_TERMINAL_HANDLE"]
        try:
            if orcaterminals.terminal_worktree(environ, handle) is not None:
                return handle
        except orca.OrcaError as error:
            raise Refusal("Orca does not show the coordinator's terminal: ", *parts(error)) from None
        raise Refused(f"Orca no longer runs the coordinator's terminal {handle}")
    if environ.get("TMUX") and environ.get("TMUX_PANE"):
        return environ["TMUX_PANE"]
    if shutil.which("tmux", path=environ.get("PATH")):
        return ""
    raise Refused("the coordinator runs in no Orca terminal or tmux pane, and there is no tmux to start one")


def _type(root: Path, environ: Mapping[str, str], terminal: str, command: str) -> str:
    """Run `command` in `terminal` (`_terminal`) by typing it there, or in a new terminal of the same kind
    when that one is gone, refuses the keys or there is none; the terminal it runs in, an Orca handle or a
    tmux pane. A pane whose process ended, which tmux keeps with `remain-on-exit`, takes keys and loses them,
    so keys go only to a live one; one in copy mode, which the owner scrolled back, takes keys as its own
    commands, so it leaves that mode, and any other, first."""
    if _in_orca(terminal):
        with contextlib.suppress(orca.OrcaError):
            # its shell, once the agent ended
            if orcaterminals.terminal_worktree(environ, terminal) is not None:
                orcaterminals.press_enter(environ, terminal, command)
                return terminal
        try:
            return orcaterminals.create_terminal(environ, root, f"{root.name} coordinator", command)
        except orca.OrcaError as error:
            raise Refusal("Orca did not open a terminal for the coordinator: ", *parts(error)) from None
    steps = (["copy-mode", "-q"], ["send-keys", "-l", command], ["send-keys", "Enter"])
    if (
        terminal
        and _tmux(environ, "display-message", "-p", "-t", terminal, "#{pane_dead}").stdout.strip() == "0"
        and all(_tmux(environ, verb, "-t", terminal, *keys).returncode == 0 for verb, *keys in steps)
    ):
        return terminal
    started = _tmux(environ, "new-session", "-d", "-P", "-F", "#{pane_id}", "-c", str(root), command)
    if started.returncode:
        raise Refusal("tmux did not start a session for the coordinator: ", Written(started.stderr.strip()))
    return started.stdout.strip()


def _in_orca(terminal: str) -> bool:
    return terminal.startswith("term_")


def _tmux(environ: Mapping[str, str], *args: str) -> subprocess.CompletedProcess:
    return _run(["tmux", *args], environ)


def _run(argv: list[str], environ: Mapping[str, str]) -> subprocess.CompletedProcess:
    """What `argv` did, its output as text; refused when it did not end in RUN_WAIT."""
    try:
        return subprocess.run(
            argv, env=dict(environ), capture_output=True, text=True, errors="replace", timeout=RUN_WAIT
        )
    except subprocess.TimeoutExpired:
        raise Refusal(Written(shlex.join(argv)), f" did not end in {RUN_WAIT:g} s") from None


def _end(processes: list[tuple[int, str | None]]) -> list[int]:
    """Ask each process to end, then kill each that has not; those that still run, by PID, one steward may
    not signal too. A process whose start time is no longer the one given ended already, and is never
    signalled."""
    left = processes
    for number, wait in ENDS:
        for pid, started in left:
            if process.alive(pid, started):
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.kill(pid, number)
        deadline = time.monotonic() + wait
        while (left := [each for each in left if process.alive(*each)]) and time.monotonic() < deadline:
            time.sleep(0.1)
        if not left:
            return []
    return [pid for pid, _ in left]


def _restart_orca(root: Path, environ: dict[str, str]) -> None:
    version, app = orca.version(environ), orca.running(environ)
    if app is None or not _newer(version, app[1]):
        return
    try:  # a root that moved or was removed, whose lock would make its path again, runs no coordinator
        roots = [each for each in lanes.host_roots(root, environ) if os.path.isdir(each)]
    except ProjectError:  # it cannot tell which coordinators share the app
        return
    if any(_tried(each).get("orca") == version for each in roots):
        return
    what = f"Orca's app from {app[1]} onto {version}"
    with _holding(sorted(roots)) as alone:  # each in one order, as the watcher of each root takes them
        if not alone:
            return
        try:
            started, argv = process.start_time(app[0]), _starter(app[0], environ)
            if not _quiet(roots, environ, app[0]):  # judged as the last step before the end
                return
            _try(root, "orca", version)
            _relaunch((app[0], started), argv, version, environ)
        except watch.ERRORS as error:
            _try(root, "orca", version)
            runs = orca.running(environ)
            now = f"Orca {runs[1]} runs" if runs else "no Orca runs: start it"
            _failed(root, environ, "orca", f"the restart of {what} failed; {now}", error)
            return
    _log(root, environ, "restart.done", "restart:orca", f"steward restarted {what}", app[1], version)
    if version != orca.PROVEN:
        text = (
            f"Orca {version} runs since steward restarted it, and steward was proven on {orca.PROVEN}: "
            "brief a lane to re-prove it (steward-coordinator, Orca: re-prove an upgrade)"
        )
        _log(root, environ, "restart.unproven", f"orca:{version}", text, app[1], version)


def _quiet(roots: list[Path], environ: Mapping[str, str], app: int) -> bool:
    """Whether Orca's app may be restarted now: every coordinator of `roots` (`lanes.host_roots`, the
    caller's first) between turns, and none, nor any live lane of the host, with a process among the app's
    own, which the app's end would end: below the app, but not below Orca's terminal host, which outlives it
    (`orca.TERMINAL_HOST`); no while it cannot tell, but for a root with no directory at its path, where no
    coordinator or lane runs."""
    try:
        inside = set(
            process.below(app, lambda pid: bool(orca.TERMINAL_HOST.search(process.command(pid) or "")))
        )
        for root in roots:
            if (record := arming.armed(root)) and (
                record["pid"] in inside or not ((found := _session(record)) and found.idle)
            ):
                return False
        told = lanes.on_host(roots[0], environ)
        if told.unread or set(told.untold.values()) - {lanes.GONE}:
            return False
        for root, lane in told.live:
            tree = (lanes.record(root, lane) or {}).get("worktree")
            if not tree or inside & {pid for pid, _ in process.inside(tree)[0]}:
                return False
    except (OSError, Refused):
        return False
    return True


def _starter(pid: int, environ: Mapping[str, str]) -> list[str]:
    """What starts Orca's app, process `pid`, again as the OS starts it, refused when nothing would. On Linux
    its own command line in a user unit of its own (`systemd-run --user`), which runs it in the user
    manager's environment, the desktop session's display in it, and in no process tree of steward's, whose
    end would end it; with KillMode=process, so its end ends none of what it started, Orca's terminal host
    among them. On macOS `open`, in the background, as Orca's own `orca open` starts it."""
    if sys.platform == "darwin":  # the installed app, which holds the CLI, as Orca's own `orca open` finds it
        bundle = APP.match(cli := orca.cli(environ) or "")
        if bundle is None:
            raise Refusal("the Orca CLI is in no .app bundle, which macOS would start: ", Written(cli))
        return ["open", "-g", bundle[1]]
    shown = _run(["systemctl", "--user", "show-environment"], environ)
    if shown.returncode or not re.search(r"^(?:WAYLAND_)?DISPLAY=.", shown.stdout, re.MULTILINE):
        raise Refused(
            "the user manager's environment (`systemctl --user show-environment`) names no DISPLAY or "
            "WAYLAND_DISPLAY, so steward does not start Orca there blind: import the session's display "
            "into it (`systemctl --user import-environment DISPLAY WAYLAND_DISPLAY`)"
        )
    argv = [os.fsdecode(each) for each in Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")[:-1]]
    return ["systemd-run", "--user", "--collect", "--quiet", "--property=KillMode=process", "--", *argv]


def _relaunch(app: tuple[int, str | None], argv: list[str], version: str, environ: Mapping[str, str]) -> None:
    """End Orca's app, then start it by `argv` (`_starter`); once `version` answers as running."""
    if _end([app]):
        raise Refused(f"process {app[0]}, Orca's app, did not end, even killed")
    if (started := _run(argv, environ)).returncode:
        raise Refusal("Orca's app did not start: ", Written(started.stderr.strip()))
    deadline = time.monotonic() + READY_WAIT
    while (runs := orca.running(environ)) is None or runs[1] != version:
        if time.monotonic() >= deadline:
            raise Refusal("the Orca started is not running ", Written(version), f" after {READY_WAIT:g} s")
        time.sleep(0.5)


# What steward says of it.


def _failed(root: Path, environ: Mapping[str, str], what: str, said: str, error: Exception) -> None:
    text = log.fitted(f"{said}; steward tries again only for a newer version. The cause: ", *parts(error))
    _log(root, environ, "restart.failed", f"restart:{what}", text)


def _log(
    root: Path, environ: Mapping[str, str], kind: str, subject: str, text: str, *versions: str | None
) -> None:
    data = {"text": text, **dict(zip(("from", "to"), versions, strict=False))}
    try:
        events.append(root, kind, actor="monitor:restart", subject=subject, data=data, environ=environ)
    except watch.ERRORS as error:
        watch.say(subject, error, "restart")


watch.WATCHERS["restart"] = watch.Watcher(
    "RESTART once when steward could not restart Orca's app or this root's session onto the version "
    "installed, PROVE once when Orca runs a version steward was not proven on; else it restarts each at a "
    "safe point",
    {"restart.failed": "RESTART", "restart.unproven": "PROVE"},
    _tick,
    interval=60.0,
)
