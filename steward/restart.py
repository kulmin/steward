"""`steward watch restart`: what runs on an older version than the one installed is restarted onto it, at a
safe point, and carries on (DESIGN §2, "Restarts onto an installed update", #631). Steward installs nothing:
the OS, a package manager or the tool's own updater does that.

Two targets. This root's own session, when `<agent> --version` names a newer harness than the session's
transcript shows it runs: between two of its turns, and while no lane of the project starts or retires, it
ends the session and what it started, then types `steward root --again <session>` into the same terminal, or
opens a new one when that one is gone, which resumes the conversation on the installed harness. And Orca's
app, for the whole host, when `--version` names a newer Orca than the app that runs: while every coordinator
on the host is between turns and no lane starts or retires in any project, it ends the app and starts it as it
was started, in the desktop session's environment. Orca's terminals run in its daemons and outlive the app, so
lanes and coordinators run on; a lane with a process among the app's own is waited for until it ended. Each
target is tried once per installed version (`TRIED`); one that fails is said once, as a RESTART line.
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

from steward import cache, dispatch, events, lanes, orca, plain, process, watch
from steward.dispatch import Refusal, Refused, Written, parts
from steward.project import ProjectError, registered

VERSION = re.compile(r"\d+(?:\.\d+)+")
TRIED = "restart.tried"  # in `local/monitors/`: the installed version each target was last tried for
HOLD = "restarting.lock"  # in `local/monitors/`: a lane start or retire holds it shared, a restart alone
HELD_WAIT = 300.0  # seconds a lane start or retire waits for a restart
TAIL = 4 << 20  # bytes of a transcript's end read for its last turn
ENDS = ((signal.SIGTERM, 30.0), (signal.SIGKILL, 10.0))  # how a session or the app ends, and each one's wait
ROOT_WAIT = 120.0  # seconds a session started again may take to be the root on record
READY_WAIT = 120.0  # seconds a started Orca may take to answer as running
DISPLAYS = ("DISPLAY", "WAYLAND_DISPLAY")  # one shows the user manager's environment has a desktop session
APP = re.compile(r"(.+?\.app)/Contents/")  # a Mac app's bundle, from the path of a file in it


@contextlib.contextmanager
def held_off(root: Path) -> Iterator[None]:
    """Where a lane starts or retires, which Orca's restart would break: no restart begins meanwhile, and one
    under way is waited for, HELD_WAIT at most."""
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
    return watch.locked(cache.monitors_dir(root) / HOLD, top=events.local_dir(root), cause=cause, **how)


def _tried(root: Path) -> dict:
    path = cache.monitors_dir(root) / TRIED
    return events.stored(path, {"session": str, "orca": str}, top=events.local_dir(root)) or {}


def _try(root: Path, target: str, version: str) -> None:
    """Record that `target` is tried for `version`, before anything is ended, so it is never tried again."""
    text = json.dumps({**_tried(root), target: version})
    events.replace(cache.monitors_dir(root) / TRIED, text, top=events.local_dir(root))


def _newer(installed: str | None, running: str | None) -> bool:
    if not (installed and running and VERSION.fullmatch(installed) and VERSION.fullmatch(running)):
        return False
    return tuple(map(int, installed.split("."))) > tuple(map(int, running.split(".")))


def _installed(agent: str, environ: Mapping[str, str]) -> str | None:
    """The version `<agent> --version` names, as the next start runs it, or None when it names none."""
    try:
        with process.group([agent, "--version"], env=dict(environ), stdout=subprocess.PIPE) as child:
            said = child.communicate(timeout=30)[0].decode(errors="replace")
    except (OSError, subprocess.TimeoutExpired):
        return None
    return (found := VERSION.search(said)) and found[0]


# A session, as its transcript shows it.


class Session(NamedTuple):
    id: str  # what resumes it
    version: str | None  # the harness it runs on, as its last entries name it
    idle: bool  # its last turn ended
    cwd: str | None


def _session(record: dict) -> Session | None:
    """The session of a root on record (`watch.armed`), by its transcript in the agent's `home`: Claude's
    `projects/*/<session>.jsonl`, whose entries name the version and whose turn ends with a `turn_duration`
    (claude 2.1.347), or Codex's rollout of the session, its newest when none is named, whose `session_meta`
    names the version and whose turns are a `task_started` and a `task_complete` or `turn_aborted` (codex-cli
    0.177.4). None while there is no such file."""
    if not (home := record.get("home")):
        return None
    home, named = Path(home), record.get("session") or ""
    if record["agent"] == "claude":
        found = sorted(home.glob(f"projects/*/{_escaped(named)}.jsonl")) if named else []
    else:
        found = sorted(home.glob(f"sessions/*/*/*/rollout-*{_escaped(named)}.jsonl"), key=_mtime)
    if not found:
        return None
    try:
        rows = _rows(found[-1])
    except OSError:
        return None
    version = cwd = idle = None
    ident = named
    for row in reversed(rows):
        if record["agent"] == "claude":
            version, cwd = version or row.get("version"), cwd or row.get("cwd")
            ends, begins = row.get("subtype") == "turn_duration", row.get("type") in ("user", "assistant")
        else:
            payload = row.get("payload") if isinstance(row.get("payload"), dict) else {}
            if row.get("type") == "session_meta":
                version, cwd = version or payload.get("cli_version"), cwd or payload.get("cwd")
                ident = ident or payload.get("id")
            kind = payload.get("type") if row.get("type") == "event_msg" else None
            ends, begins = kind in ("task_complete", "turn_aborted"), kind == "task_started"
        if idle is None and (ends or begins):
            idle = ends
    texts = [value if isinstance(value, str) else None for value in (ident, version, cwd)]
    return Session(texts[0], texts[1], bool(idle), texts[2]) if texts[0] else None


def _escaped(text: str) -> str:
    """`text` as a glob matches it alone."""
    return re.sub(r"([*?\[])", r"[\1]", text)


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _rows(path: Path) -> list[dict]:
    """The JSON objects of a transcript's first line and of its last TAIL bytes, in order."""
    with path.open("rb") as file:
        first = file.readline()
        size = file.seek(0, os.SEEK_END)
        file.seek(max(len(first), size - TAIL))
        rest = file.read().split(b"\n")
    if size - TAIL > len(first):
        rest = rest[1:]  # cut in the middle
    rows = []
    for line in [first, *rest]:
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
    if (record := watch.armed(root)) is None or not (found := _session(record)) or not found.idle:
        return
    agent = record["agent"]
    installed = _installed(agent, environ)
    if not _newer(installed, found.version) or _tried(root).get("session") == installed:
        return
    with _holding([root]) as alone:
        if not alone or not (_session(record) or found).idle:  # a turn began since
            return
        _try(root, "session", installed)
        what = f"the coordinator's {agent} from {found.version} onto {installed}"
        try:
            where = _again(root, record, found, environ)
        except watch.ERRORS as error:
            runs = "the old session runs on" if watch.armed(root) else "no coordinator runs"
            _failed(root, environ, agent, f"the restart of {what} failed, and {runs}", error)
            return
    text = f"steward restarted {what}, in {where}"
    _log(root, environ, "restart.done", f"restart:{agent}", text, found.version, installed)


def _again(root: Path, record: dict, found: Session, environ: dict[str, str]) -> str:
    """End the session and all it started, this watcher aside, then start it again by `steward root --again`
    in its terminal, or in a new one when that is gone; where it runs then. A start that resumes no
    conversation is followed by one that starts afresh. Refused before the session ends when nothing could
    start it again, and after when no root comes on record."""
    terminal = _terminal(root, environ)
    launcher = [str(dispatch.CHECKOUT / "bin" / "steward"), "--project", str(root), "root"]
    launcher += ["--agent", record["agent"], "--again"]
    cwd = found.cwd if found.cwd and os.path.isdir(found.cwd) else str(root)
    mine = {os.getpid()}
    below = [(pid, process.start_time(pid)) for pid in process.below(record["pid"]) if pid not in mine]
    if _end([(record["pid"], record["started"]), *below]):
        raise Refused(f"session {record['pid']} did not end, even killed")
    for again in (found.id, ""):
        command = f"cd -- {shlex.quote(cwd)} && {shlex.join([*launcher, again])}"
        terminal, given = _type(root, environ, terminal, command), terminal
        kind = "Orca terminal" if _in_orca(terminal) else "tmux pane"
        where = f"{'its' if terminal == given else 'a new'} {kind} {terminal}"
        deadline = time.monotonic() + ROOT_WAIT
        while time.monotonic() < deadline:
            if (now := watch.armed(root)) and now["pid"] != record["pid"]:
                return where if again else f"{where}, afresh, as no session resumed"
            time.sleep(0.2)
    raise Refused(f"no coordinator started again in {ROOT_WAIT:g} s")


def _terminal(root: Path, environ: Mapping[str, str]) -> str:
    """The terminal the root runs in, by what its environment names, while it runs: its Orca terminal's
    handle, its tmux pane; else "" when tmux can start one; refused when nothing can."""
    if orca.in_terminal(environ, root)[0]:
        handle = environ["ORCA_TERMINAL_HANDLE"]
        try:
            if orca.terminal_worktree(environ, handle) is not None:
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
    when that one is gone or there is none; the terminal it runs in, an Orca handle or a tmux pane."""
    if _in_orca(terminal):
        with contextlib.suppress(orca.OrcaError):
            if orca.terminal_worktree(environ, terminal) is not None:  # its shell, once the agent ended
                orca.press_enter(environ, terminal, command)
                return terminal
        return orca.create_terminal(environ, root, f"{root.name} coordinator", command)
    if terminal and _tmux(environ, "display-message", "-p", "-t", terminal, "#{pane_id}").returncode == 0:
        for keys in (["-l", command], ["Enter"]):
            _tmux(environ, "send-keys", "-t", terminal, *keys)
        return terminal
    started = _tmux(environ, "new-session", "-d", "-P", "-F", "#{pane_id}", "-c", str(root), command)
    if started.returncode:
        raise Refusal("tmux did not start a session for the coordinator: ", Written(started.stderr.strip()))
    return started.stdout.strip()


def _in_orca(terminal: str) -> bool:
    return terminal.startswith("term_")


def _tmux(environ: Mapping[str, str], *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["tmux", *args], env=dict(environ), capture_output=True, text=True, timeout=30)


def _end(processes: list[tuple[int, str | None]]) -> list[int]:
    """Ask each process to end, then kill each that has not; those that still run, by PID. A process whose
    start time is no longer the one given ended already, and is never signalled."""
    left = processes
    for number, wait in ENDS:
        for pid, started in left:
            if process.alive(pid, started):
                with contextlib.suppress(ProcessLookupError):
                    os.kill(pid, number)
        deadline = time.monotonic() + wait
        while (left := [each for each in left if process.alive(*each)]) and time.monotonic() < deadline:
            time.sleep(0.1)
        if not left:
            return []
    return [pid for pid, _ in left]


def _restart_orca(root: Path, environ: dict[str, str]) -> None:
    installed, app = orca.version(environ), orca.running(environ)
    if app is None or not _newer(installed, app[1]):
        return
    try:  # each in one order, as the watcher of each root takes their locks
        roots = sorted({root, *(each for each in registered(environ) if not events.same(each, root))})
    except ProjectError:  # it cannot tell which coordinators share the app
        return
    if any(_tried(each).get("orca") == installed for each in roots) or not _quiet(roots, environ, app[0]):
        return
    with _holding(roots) as alone:
        if not alone or not _quiet(roots, environ, app[0]):
            return
        _try(root, "orca", installed)
        what = f"Orca's app from {app[1]} onto {installed}"
        try:
            _relaunch(app[0], installed, environ)
        except watch.ERRORS as error:
            runs = orca.running(environ)
            now = f"Orca {runs[1]} runs" if runs else "no Orca runs: start it"
            _failed(root, environ, "orca", f"the restart of {what} failed; {now}", error)
            return
    _log(root, environ, "restart.done", "restart:orca", f"steward restarted {what}", app[1], installed)
    if installed != orca.PROVEN:
        text = (
            f"Orca {installed} runs since steward restarted it, and steward was proven on {orca.PROVEN}: "
            "brief a lane to re-prove it (steward-coordinator, Orca: re-prove an upgrade)"
        )
        _log(root, environ, "restart.unproven", f"orca:{installed}", text, app[1], installed)


def _quiet(roots: list[Path], environ: Mapping[str, str], app: int) -> bool:
    """Whether Orca's app may be restarted now: every coordinator of `roots` between turns, and no live lane
    of the host with a process among the app's own, which the app's end would end: below the app, but not
    below Orca's terminal host, which outlives it (`orca.TERMINAL_HOST`); no while it cannot tell."""
    for root in roots:
        if (record := watch.armed(root)) and not ((found := _session(record)) and found.idle):
            return False
    try:
        inside = set(
            process.below(app, lambda pid: bool(orca.TERMINAL_HOST.search(process.command(pid) or "")))
        )
        for root, lane in lanes.on_host(roots[0], environ).live:
            tree = (lanes.record(root, lane) or {}).get("worktree")
            if not tree or inside & {pid for pid, _ in process.inside(tree)[0]}:
                return False
    except (OSError, Refused):
        return False
    return True


def _relaunch(pid: int, installed: str, environ: Mapping[str, str]) -> None:
    """End Orca's app, process `pid`, and start it again as the OS starts it; once the installed version
    answers as running. On Linux by the command line it was started with, in the user manager's
    environment, which holds the desktop session's display; on macOS by `open`, in the background, as Orca's
    own `orca open` starts it. Whatever can refuse refuses before the app ends."""
    started = process.start_time(pid)
    if sys.platform == "darwin":  # the installed app, which holds the CLI, as Orca's own `orca open` finds it
        bundle = APP.match(cli := orca.cli(environ) or "")
        if bundle is None:
            raise Refusal("the Orca CLI is in no .app bundle, which macOS would start: ", Written(cli))
        argv, given = ["open", "-g", bundle[1]], dict(environ)
    else:
        argv = [os.fsdecode(each) for each in Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")[:-1]]
        shown = subprocess.run(
            ["systemctl", "--user", "show-environment"], capture_output=True, text=True, timeout=30
        )
        given = dict(line.split("=", 1) for line in shown.stdout.splitlines() if "=" in line)
        if shown.returncode or not any(given.get(name) for name in DISPLAYS):
            raise Refused(
                "the user manager's environment (`systemctl --user show-environment`) names no DISPLAY or "
                "WAYLAND_DISPLAY, so steward does not start Orca there blind: import the session's display "
                "into it (`systemctl --user import-environment DISPLAY WAYLAND_DISPLAY`)"
            )
    if _end([(pid, started)]):
        raise Refused(f"process {pid}, Orca's app, did not end, even killed")
    quiet = dict.fromkeys(("stdin", "stdout", "stderr"), subprocess.DEVNULL)
    subprocess.Popen(argv, env=given, cwd=given.get("HOME", "/"), start_new_session=True, **quiet)
    deadline = time.monotonic() + READY_WAIT
    while (runs := orca.running(environ)) is None or runs[1] != installed:
        if time.monotonic() >= deadline:
            raise Refusal("the Orca started is not running ", Written(installed), f" after {READY_WAIT:g} s")
        time.sleep(0.5)


# What steward says of it.


def _failed(root: Path, environ: Mapping[str, str], what: str, said: str, error: Exception) -> None:
    text = plain.fitted(f"{said}; steward tries again only for a newer version. The cause: ", *parts(error))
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
