"""The plain dispatch backend (DESIGN §2): git worktrees and headless `claude -p` or `codex exec`, each run by
a steward supervisor in a tmux session `steward-<lane>` on steward's own tmux server for the project
(`socket`), or as a background process when tmux is absent.

Lane messages are events. The supervisor tees the agent's output to `<lane>.log` next to the worktree,
records the agent's session, and when the agent exits it relaunches the agent resumed in that session with
every unread reply and message on stdin, or writes `lane.exited`. `lane reply` and `lane send` take the same
lane lock, so a reply is never lost between the two; after `lane.exited` they start a new supervisor.

The supervisor runs as the owner, outside the agent's sandbox, so it launches only this host's launch record
of the lane (`lanes.record`), which no lane may write: its argv, worktree, brief and session. `spawn` adds the
supervisor it started, and the supervisor adds a Codex session and its own exit, so every stop, relaunch and
resume acts on what steward itself recorded here. The log says the same, but a Codex lane may write it.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import os
import re
import select
import shutil
import subprocess
import sys
import threading
import time
import traceback
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import BinaryIO

from steward import agenttmp, blobs, cache, events, lanes, noask, process, project, refusals
from steward.config import Config
from steward.dispatch import (
    CHECKOUT,
    OWNER_CODEX_HOME,
    TMP_NAMES,
    DispatchBackend,
    Target,
    lane_env,
    new_tree,
    worktrees_dir,
)
from steward.lanes import Lane
from steward.lanetree import add_worktree, remove_worktree
from steward.log import ERRORS, trimmed, withheld
from steward.mcp import Server, claude_flags
from steward.refusals import Marked, Refusal, Refused, Written, escaped

SESSION_RETRY = 5.0  # seconds a relaunch waits for its exiting supervisor's tmux session to close
TMUX_WAIT = 30  # seconds a tmux call of steward's may take (`_run_tmux`)
SOCKET_NAME = 16  # hex digits of the root's hash in the name of an earlier steward's tmux socket (`socket`)
SOCKET_MOST = 104 - 1  # the most bytes of a socket's path: macOS's AF_UNIX path, with its NUL (Linux's, 108)
# The most bytes of a plain lane's agent's own temporary directory (`own_tmp`), so the longest socket path
# found under one fits SOCKET_MOST. The socket makers, each with the bytes it binds past the directory:
# Chromium's ProcessSingleton (Playwright's and Puppeteer's full Chromium, which aborts on a longer path),
# `/org.chromium.Chromium.XXXXXX/SingletonSocket`, 45; Claude Code 2.1.316's sandbox,
# `/claude-socks-<16 hex>.sock`, 35; Python's multiprocessing, `/pymp-XXXXXXXX/listener-XXXXXXXX`, 32. tmux
# and ssh-agent bind elsewhere (`server`, `~/.ssh/agent/`).
TMP_MOST = SOCKET_MOST - 45
# And its remedy, in words, which acts only on steward's own server (`socket`): that server may be stopped or
# busy, or a lane outside a sandbox may plant a socket at its path that accepts and never answers, or hold its
# lock while no socket is there (#231).
TMUX_FIX = (
    ": nothing answered at {path}, the socket of steward's own tmux server for this project, never yours. "
    "If a tmux server listens there, it is that one, stopped or busy: resume it or wait for it, or end it, "
    "which ends this project's lane sessions. If another process listens there, or nothing does and a "
    "process holds {path}.lock, a lane may have planted it: stop that process, delete the socket and its "
    "lock: the next tmux call starts steward's server anew"
)
# How the remedy ends: a new-session's outcome is unknown, so asking again could start a second (#231).
TMUX_AGAIN = {
    "new-session": "; do not try again: the session it asked for may still start once a server answers, so "
    "steward takes it to run until tmux names it or answers without it",
}
# The Codex features on by default (0.167.2) that bring in MCP servers past `-c mcp_servers.*`: a ChatGPT
# login's apps server, its plugins' servers, and the servers a skill names as dependencies, which Codex offers
# to install into the user config
NO_SERVERS_CODEX = [
    argument
    for feature in ("apps", "plugins", "skill_mcp_dependency_install")
    for argument in ("-c", f"features.{feature}=false")
]
# A session id (a UUID, as Claude and Codex make them), never an option, and bounded: the lane may write it,
# and a relaunch's `lane.resumed` holds it
SESSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
# Of an event's outside text as its line holds it (`fitted`), so the line, with a `lane.exited`'s BATCH
# delivered ids or a `lane.refused`'s refs and Orca dispatch id (a `lane.stopped` has no other field), fits
# MAX_LINE
ERROR_BYTES = 2000
CUT = "…"  # where `fitted` cut a part's middle out


def launch_args(
    agent: str,
    *,
    executable: str,
    config: Config,
    kind: str,
    session: str,
    servers: tuple[Server, ...],
    mcp: list[str],
    model: str | None,
    effort: str | None,
    git_dirs: list[Path],
) -> list[str]:
    """The agent's launch arguments: the narrowest permissions that still run headless (DESIGN §2). A Codex
    lane's are a permission profile of Codex's own (`default_permissions`), as its legacy `-s
    workspace-write`, with `--add-dir`, can deny nothing: it reads everything, writes what that sandbox
    wrote (its worktree, /tmp, its TMPDIR) and the roots steward grants, and reaches the network, but never
    the directory of steward's own tmux server's socket (`server`), so it cannot connect to that server, which
    would run its commands outside the sandbox (#449). Either agent reaches the MCP servers `servers`
    alone, which `mcp` gives it (`mcp.arguments`), and no other (DESIGN §7 item 4): Claude takes only
    `--mcp-config`'s (`mcp.claude_flags`), with each one's tools allowed; Codex skips its user config and with
    it every server that config holds, and runs without the features that bring in servers of their own
    (`NO_SERVERS_CODEX`)."""
    if agent == "claude":
        argv = [
            executable,
            "-p",
            "--permission-mode",
            "dontAsk",
            "--allowedTools",
            ",".join([*config.allowed_tools[kind], *(f"mcp__{server.name}" for server in servers)]),
            "--session-id",
            session,
            "--setting-sources",
            "",  # no user, project or local settings: a checkout's .claude/ cannot widen the lane
            *claude_flags(servers, mcp, **noask.NO_ASK_CLAUDE),
        ]
        argv += ["--model", model] if model else []
        argv += ["--effort", effort] if effort else []
        return argv + list(config.claude_args)
    model = model or config.codex_model
    writable = [":slash_tmp", ":tmpdir", config.root / "state", cache.path(config.root).parent, *git_dirs]
    paths = [*((directory, "write") for directory in writable), (server(config.root).parent, "deny")]
    entries = ['":root"={"."="read"}', '":workspace_roots"={"."="write"}']
    entries += [f'{_toml(path)}="{access}"' for path, access in paths]
    argv = [executable, "exec", "--json", "--ignore-user-config", *NO_SERVERS_CODEX, *mcp]
    argv += ["-m", model] if model else []
    argv += [
        "-c",
        f"model_reasoning_effort={effort or config.codex_effort}",
        "-c",
        'default_permissions="steward"',
        "-c",
        f"permissions.steward.filesystem={{{', '.join(entries)}}}",
        "-c",
        "permissions.steward.network.enabled=true",
        "-c",
        noask.NO_ASK_CODEX,
    ]
    return argv + list(config.codex_args)


def _toml(path: object) -> str:
    """`path` as a TOML basic string (`project._string`), refused for one Codex cannot read as that exact
    path, so no lane starts with a profile Codex refuses or a deny that misses: one that is not UTF-8
    (surrogate escapes), which no TOML string names, or one holding a character Codex reads as a glob, which
    it has no escape for (#449)."""
    text = str(path)
    if any("\ud800" <= char <= "\udfff" for char in text):
        why = "it is not UTF-8, and Codex reads its permission profile as TOML, which names only UTF-8 paths"
    elif not set(text).isdisjoint("*?[]"):
        why = "Codex reads *, ?, [ and ] in a permission profile's path as a glob, and has no escape for them"
    else:
        return project._string(text)
    raise Refused(f"a Codex lane's sandbox cannot grant or deny {text}: {why}; rename it")


def resumable(session: object) -> bool:
    """Whether `session` (from a `lane.session` the lane may have written) can name the session to resume."""
    return isinstance(session, str) and SESSION.fullmatch(session) is not None


def supervisor(lane: str) -> tuple[str, ...]:
    """What a lane's supervisor's command line holds, checked before any signal to it."""
    return ("lane supervise", lane)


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


def relaunch_args(agent: str, argv: list[str], session: str) -> list[str]:
    """The launch arguments resumed in `session`: claude refuses `--session-id` with `--resume`, and
    `codex exec resume` takes its options before `resume`, its profile's (`launch_args`) too."""
    if agent == "claude":
        index = argv.index("--session-id")
        return [*argv[:index], *argv[index + 2 :], "--resume", session]
    return [*argv, "resume", session, "-"]


def open_log(root: Path, lane: str) -> BinaryIO:
    """The lane's log, open to append; refused (OSError) for a FIFO, a link or anything but a regular file
    that the lane planted at its name, or for a file with a second name, so it neither hangs a launch nor
    sends steward's output elsewhere."""
    log = worktrees_dir(root) / f"{lane}.log"
    return os.fdopen(events.own_file(log, "data", top=events.local_dir(root)), "ab")


def agent_env(root: Path, lane: str, environ: Mapping[str, str]) -> dict[str, str]:
    """The agent's environment: `lane_env`, naming its project and lane, with this steward first on PATH."""
    path = os.pathsep.join(filter(None, [str(CHECKOUT / "bin"), environ.get("PATH")]))
    return {**lane_env(environ), "STEWARD_PROJECT": str(root), "STEWARD_LANE": lane, "PATH": path}


def own_tmp(root: Path, lane: str) -> Path:
    """The plain lane's agent's own temporary directory, inside the root, short enough at most roots
    (`TMP_MOST`): `<root>/local/t/` and the lane id's last 8 characters, 40 of its random bits."""
    return events.local_dir(root) / "t" / lane[-8:]


def tmux(environ: Mapping[str, str]) -> str | None:
    """tmux's path, or None to run lanes in the background. `STEWARD_TMUX` names another command (tests)."""
    return shutil.which(environ.get("STEWARD_TMUX") or "tmux", path=environ.get("PATH"))


def server(root: Path) -> Path:
    """The socket of steward's own tmux server for the project at `root`, so no lane session runs on the
    owner's server, nor a remedy of steward's acts on it: `local/tmux/steward` under the root's real path,
    which no other project shares and no caller's TMUX_TMPDIR moves, so every tmux call of steward's reaches
    the one server whose directory every Codex lane's profile denies (#449). `lane start` records it
    (`server`), and `steward lane show <lane>` prints it, for `tmux -S <server> attach -t steward-<lane>`."""
    return Path(os.path.realpath(root), "local", "tmux", "steward")


def unlistenable(path: Path) -> str | None:
    """Why steward's tmux server cannot listen at `path` (`server`), which `spawn` refuses before tmux would
    and `doctor` names: a path longer than a socket's may be (SOCKET_MOST). None when it can."""
    size = len(os.fsencode(path))
    if size <= SOCKET_MOST:
        return None
    most = SOCKET_MOST - size + len(os.fsencode(path.parents[2]))
    return (
        f"steward's tmux server for this project cannot listen at {path}: a socket's path takes at most "
        f"{SOCKET_MOST} bytes, and that one is {size}; move the project to a root of at most {most} bytes"
    )


def socket(record: dict, environ: Mapping[str, str]) -> Path:
    """The socket of steward's tmux server for the lane of the launch `record`: the one its start recorded
    (`server`). A record from before #449 names none: its lane's server is `steward-` and the first
    SOCKET_NAME hex digits of the SHA-256 of the root's real path, in tmux's directory as `environ`'s
    TMUX_TMPDIR names it, where `_run_tmux` keeps reaching it (`-L`) until no such lane is live (#228)."""
    if record.get("server"):
        return Path(record["server"])
    root = Path(record["worktree"]).parents[2]
    digest = hashlib.sha256(os.fsencode(os.path.realpath(root))).hexdigest()
    directory = Path(
        os.path.realpath(project.working_dir() / (environ.get("TMUX_TMPDIR") or "/tmp")),
        f"tmux-{os.getuid()}",
    )
    return directory / ("steward-" + digest[:SOCKET_NAME])


class Unanswered(Refusal):
    """A refusal after which what was asked for may still happen or run: a tmux call cut off at its bound, as
    the server goes on with a command it was sent once it answers again (#231), or a spawn's supervisor that
    its launch record could not name and steward could not end (#489)."""


def _run_tmux(record: dict, environ: Mapping[str, str], *command: str) -> tuple[int, bytes, bytes]:
    """Run the tmux `command` on steward's server for the lane (`socket`) as `gitrun.git` runs git: in a
    process group of its own that ends with the call (`process.group`), refused in one line once TMUX_WAIT
    seconds pass (`Unanswered`) or when it cannot run. Returns its exit code, stdout and stderr. A server it
    starts keeps its environment as the global one every session inherits, but never the owner's Codex home
    in either name: a session's comes from the command that starts it (`spawn`'s `-e`, #517)."""
    path = socket(record, environ)
    argv = [tmux(environ) or "tmux", *(("-S", str(path)) if record.get("server") else ("-L", path.name))]
    argv += command
    env = {name: value for name, value in environ.items() if name not in ("CODEX_HOME", OWNER_CODEX_HOME)}
    try:
        with process.group(
            argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env
        ) as child:
            try:
                out, err = child.communicate(timeout=TMUX_WAIT)
            except subprocess.TimeoutExpired:
                again = TMUX_AGAIN.get(command[0], "; then try again")
                said = f"tmux {command[0]} gave no answer in {TMUX_WAIT} s{TMUX_FIX.format(path=path)}{again}"
                raise Unanswered(said) from None
    except OSError as error:  # tmux cannot run, so nothing started
        refusal = Marked((f"tmux {command[0]} could not run",))
        raise Refusal(*refusal.marked("The system said", *refusals.parts(error))) from None
    return child.returncode, out, err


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
    that ended before it recorded anything (`lanewatch._relaunch`). Refused, leaving it unresolved, while the
    server gives no answer, none answers at its socket, or the one that answers started since: an earlier one
    whose socket was deleted may still run the session."""
    record = lanes.owned(root, lane)
    if not unresolved(record):
        return
    session, sent = record["supervisor"]["tmux"], record["supervisor"].get("sent", 0)
    code, out, err = _run_tmux(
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
    lanes.update_record(root, lane, supervisor={"via": "tmux", **found})
    # As spawn's: a relaunch's counts should its supervisor have ended before it recorded anything (#251), so
    # not once it recorded its resume after the lane's last event at the send (one that recorded its exit is
    # not unresolved).
    after = record["supervisor"].get("after")
    rows = itertools.dropwhile(lambda row: row["id"] != after, lanes.history(root, lane))
    resumed = any(row["kind"] == "lane.resumed" for row in itertools.islice(rows, 1, None))
    relaunch = {"relaunch": record["supervisor"].get("relaunch") is True and not resumed}
    lanes.append(root, lane, "lane.supervisor", {"via": "tmux", **found, **relaunch}, environ, by="root")


def text_of(root: Path, value: object) -> str:
    """A message's text; long text was moved to a blob when its event was written."""
    text = value if isinstance(value, str) else ""
    if text.startswith(blobs.PREFIX) and blobs.SHA256.fullmatch(text.removeprefix(blobs.PREFIX)):
        return blobs.get(root, text).decode(errors="replace")
    return text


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
        lanes.update_record(self.root, lane, worktree=str(worktree), resolved=os.path.realpath(worktree))
        add_worktree(source, worktree, target)
        return worktree

    def remove(self, lane: str, source: Path, launch: dict) -> list[tuple[str, ...]]:
        return remove_worktree(launch)

    def start(self, lane: str) -> Exception | None:
        lanes.update_record(self.root, lane, launched=True)
        try:
            return spawn(self.root, lane, self.environ, relaunch=False)
        except Unanswered:  # a supervisor may still run, or its new-session start one: launched, as on record
            raise
        except Refused:  # any other refusal of spawn's comes while nothing started
            lanes.update_record(self.root, lane, launched=False)
            raise

    def deliverable(self, lane: str, kind: str) -> Lane:
        state = self._lane(lane)
        if state.status in lanes.TERMINAL:
            raise Refused(f"lane {lane} is {state.status}; nothing reads a {kind.removeprefix('lane.')} now")
        record = lanes.owned(self.root, lane)
        if unresolved(record):  # what a send that timed out recorded may still reach it: never twice
            raise Refused(
                f"lane {lane}'s supervisor, whose tmux new-session gave no answer, may still start, so "
                "nothing is sent: what is recorded for it reaches its agent once it runs; wait for "
                "`steward watch lanes`, which finds out whether it does"
            )
        if record.get("exited") and not resumable(record.get("session")):
            raise Refused(f"lane {lane} exited before its agent had a session, so nothing can resume it")
        return state

    def _deliver(self, lane: str, kind: str, data: dict) -> str:
        """Append a reply or message under the lane lock, and relaunch a lane whose supervisor exited."""
        with lanes.locked(self.root, lane):
            state = self.deliverable(lane, kind)
            if kind == "lane.reply" and state.reply_to(data["ask"]) is not None:
                raise Refused(f"ask {data['ask']} of lane {lane} already has a reply")
            record = lanes.owned(self.root, lane)
            event = lanes.append(self.root, lane, kind, data, self.environ, by="root")
            if record.get("exited"):
                try:
                    spawn(self.root, lane, self.environ, relaunch=True)
                except BaseException as error:  # any: recorded all the same, said, or a resend doubles it
                    recorded = (
                        f"{kind.removeprefix('lane.')} {event['id']} is recorded, and its agent reads it "
                        "once the lane runs again: do not send it again"
                    )
                    if isinstance(error, (*ERRORS, ValueError)):  # what `lanecmd.run` refuses with
                        raise Refusal(*Marked(refusals.parts(error)).then(f"; {recorded}")) from None
                    error.add_note(recorded)  # any other, a bug among them, keeps its type and traceback
                    raise
        return event["id"]

    def send(self, lane: str, text: str) -> str:
        return self._deliver(lane, "lane.message", {"text": text})

    def reply(self, lane: str, ask: str, text: str) -> str:
        return self._deliver(lane, "lane.reply", {"ask": ask, "text": text})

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
            return {**message, "text": text_of(self.root, message["data"].get("text"))}
        except blobs.Missing as error:
            return {**message, "held": str(error)}

    def mark_read(self, lane: str, ids: list[str], via: str) -> None:
        lanes.mark_read(self.root, self._lane(lane), ids, via, self.environ)

    def alive(self, lane: str) -> bool:
        return running(lanes.owned(self.root, lane))

    def prompt(self, lane: str) -> bool:
        """False: the agent runs headless (`launch_args`), its stdin a pipe closed once its input is written,
        so it never shows an input prompt to wait on."""
        return False

    def stop(self, lane: str, agent_stopped: bool) -> tuple[str, ...] | None:
        """Stop the supervisor's group (`end_supervisor`), an `unresolved` one's once tmux names it, then end
        its tmux session. A group steward cannot end, or a tmux call that refuses, is why the agent may still
        write, so the retire or resume that asked still records the lane stopped, and the watcher leaves it
        (#231), unless the owner stopped the agent (`agent_stopped`)."""
        said = None
        try:
            resolve(self.root, lane, self.environ)
            record = lanes.owned(self.root, lane)
            try:
                end_supervisor(lane, record)
            except Refused as error:
                said = refusals.parts(error)
            started = record.get("supervisor") or {}
            if started.get("tmux") and tmux(self.environ):
                _run_tmux(record, self.environ, "kill-session", "-t", f"={started['tmux']}")
        except Refused as error:
            said = (f"its tmux session steward-{lane} may still run: ", *refusals.parts(error))
        return None if agent_stopped else said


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
        process.stop_group(
            pid, started.get("pid_start"), runs=supervisor(lane), marker=f"STEWARD_LANE={lane}"
        )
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
    are (`tmp_env`), which every run of it gets (`_run`), whoever relaunches it. A supervisor whose record
    cannot be written starts no agent (`_supervise`) and is ended, so a spawn refused leaves nothing running;
    while steward cannot end it, the refusal says it may still run (`Unanswered`). Returns why a first spawn's
    `lane.supervisor` is not logged, if it is not (`DispatchBackend.start`). The caller holds the lane lock,
    which the supervisor waits for."""
    supervise = [
        sys.executable,
        str(CHECKOUT / "bin" / "steward"),
        "--project",
        str(root),
        "lane",
        "supervise",
    ]
    supervise += [lane, "--relaunch"] if relaunch else [lane]
    record = lanes.owned(root, lane)
    if relaunch:  # a session it leaves closes as it ends, which new-session waits for (SESSION_RETRY)
        end_supervisor(lane, record)
    if any("\0" in part for part in record.get("argv") or ()):  # project.toml escapes one; Popen takes none
        raise Refused(f"lane {lane}'s agent cannot start: an argument in its argv holds a NUL")
    worktree = Path(record["worktree"])
    command = tmux(environ)
    # Where its server listens, which tmux -S does not make: made for a lane in the background too, before its
    # agent starts, as a Codex sandbox denies only a path that exists at its start, and a later lane on tmux
    # starts the server there while this agent still runs (#449)
    if record.get("server"):
        path = Path(record["server"])
        if command and (why := unlistenable(path)):
            raise Refused(why)
        try:
            path.parent.mkdir(mode=0o700, exist_ok=True)  # a socket there is the owner's alone
        except OSError as error:
            raise Refusal(
                "steward's tmux server's directory could not be made: ", *refusals.parts(error)
            ) from None
    if record.get("tmp_env") is None:  # its first spawn, the start's, or a relaunch's of a record before #427
        # What its agent gets, set or unset, which every run of it gets again (`_run`): its own directory,
        # which the start made, else what `environ` names; and so what a retire deletes (DESIGN §2, #427)
        pinned = {name: environ.get(name) for name in TMP_NAMES}
        if own := record.get("tmp"):
            pinned |= dict.fromkeys(("CLAUDE_CODE_TMPDIR", "TMPDIR"), own[0])
        tmp = own or list(map(str, agenttmp.agent_tmp(record, pinned)))
        lanes.update_record(root, lane, tmp_env=pinned, tmp=tmp)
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
        lanes.update_record(root, lane, supervisor=sent, exited=False)
        # Only a relaunch meets a session still closing: a first start's is named after its new lane.
        deadline = time.monotonic() + (SESSION_RETRY if relaunch else 0)
        try:
            while True:
                code, out, err = _run_tmux(record, environ, *argv)
                if code == 0 or time.monotonic() > deadline:
                    break
                time.sleep(0.1)  # the session of a supervisor that is just exiting has not closed yet
            if code != 0:
                # Decoded with replacements, as git's refusals are: tmux's stderr may be any bytes.
                failed = Marked(("tmux new-session failed",))
                raise Refusal(*failed.marked("Tmux said", Written(err.strip().decode(errors="replace"))))
        except Unanswered:  # it may still make the session: unresolved, as on record
            raise
        except Refused:  # tmux refused, or could not run: nothing started
            lanes.update_record(root, lane, **before)
            raise
        pid, via = int(out.split()[0]), {"via": "tmux", "tmux": session}
    else:
        pid, via = child.pid, {"via": "background"}
    data = {**_identified(pid), **via}
    try:
        lanes.update_record(root, lane, supervisor=data, exited=False)  # what a stop may end
    except BaseException as error:  # off its record, it would run on unseen (#489): ended
        unended = ()
        try:
            end_supervisor(lane, {"supervisor": data})
        except Refused as refusal:  # it may run, though it starts no agent (`_supervise`): kept as live
            unended = refusals.parts(refusal)
        if not isinstance(error, (OSError, Refused)):
            raise
        if not unended:
            said = "the lane's supervisor is stopped, as its launch record could not be written: "
            raise Refusal(said, *refusals.parts(error)) from None
        said = f"the lane's supervisor {pid} may still run, as its launch record could not be written: "
        raise Unanswered(*Marked((said,)).then(*refusals.parts(error), "; ", *unended)) from None
    # A relaunch's, which the watcher counts should its supervisor end before it records anything (#251).
    try:
        lanes.append(root, lane, "lane.supervisor", data | {"relaunch": relaunch}, environ, by="root")
    except ERRORS as error:
        if relaunch:
            raise
        return error
    return None


def supervise(root: Path, lane: str, environ: Mapping[str, str], *, relaunch: bool) -> int:
    """Run the lane's agent until nothing unread is left for it (DESIGN §2): `steward lane supervise`."""
    try:
        output = open_log(root, lane)
    except OSError as error:  # a lane replaced it since spawn opened it (#234), so nothing else says why
        with lanes.locked(root, lane):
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
    # `unresolved`): one the record does not name, as its spawn could not write it (#489), starts no agent,
    # which nothing on record could stop and a relaunch would double.
    with lanes.locked(root, lane):
        record = lanes.owned(root, lane)
        if (record.get("supervisor") or {}).get("pid") != os.getpid() and not unresolved(record):
            output.write(
                f"lane {lane}'s launch record does not name this supervisor: no agent starts\n".encode()
            )
            return 1
        if relaunch:
            stdin, session = _resume(root, lanes.read(root, lane), environ, code=None)
    agent, argv, worktree = record["agent"], record["argv"], record["worktree"]
    if relaunch:
        if stdin is None:
            return 0
        argv = relaunch_args(agent, argv, session)
    else:
        try:
            stdin = blobs.get(root, record["brief"])
        except (blobs.BlobError, OSError) as error:  # a lane may rewrite the store after `lane start` (#245)
            with lanes.locked(root, lane):
                said = ("the agent could not start: its brief cannot be read: ", *refusals.parts(error))
                unstarted(root, lane, said, environ, by=by, delivered=[])
            return 1
        if agent == "claude":
            lanes.append(root, lane, "lane.session", {"session": record["session"]}, environ, by=by)
    while True:
        code, error = _run(root, lane, agent, argv, worktree, stdin, environ, output)
        with lanes.locked(root, lane):
            if code is None:  # `lane.resumed` counted its delivery: the watcher relaunches while one is left
                unstarted(root, lane, error, environ, by=by, delivered=[])
                return 1
            stdin, session = _resume(root, lanes.read(root, lane), environ, code=code, error=error)
        if stdin is None:
            return 0
        argv = relaunch_args(agent, record["argv"], session)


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
    its spawn's, or a supervisor's that ended before it recorded anything (#251), both `lanewatch._relaunch`;
    a relaunch's counts the `delivered` ids toward MAX_DELIVERIES. Its `error` with no `code` is what the
    watcher says once (`Lane.unstarted`), as `fitted` records its parts."""
    lanes.update_record(root, lane, exited=True)  # so a reply starts a new supervisor
    data = {"code": None, "error": fitted(*error), "delivered": delivered}
    lanes.append(root, lane, "lane.exited", data, environ, by=by)


def _resume(
    root: Path, state: Lane, environ: Mapping[str, str], *, code: int | None, error: tuple[str, ...] = ()
) -> tuple[bytes | None, str | None]:
    """Under the lane lock: write `lane.resumed` and return the stdin of the relaunch and the session it
    resumes (the launch record's), or write `lane.exited` and return None when there is nothing to deliver
    (or the lane is settled), or `plain.unstarted`'s when a message it delivers cannot be read. A message
    whose blob is not here yet ends the batch before it: one syncs apart from its event (DESIGN §2), so it
    counts no delivery. The exit of an agent that failed carries its `error` (`fitted`)."""
    by = lanes.actor(state.id)
    session = lanes.owned(root, state.id).get("session")
    unread, deliverable = state.unread(), state.deliverable()
    batch, parts = deliverable[: lanes.BATCH], []  # the rest follow on the next relaunch
    reason = None
    if state.status in lanes.TERMINAL:
        reason = f"the lane is {state.status}"
    elif not unread:
        reason = "nothing unread"
    elif not deliverable:
        reason = f"the agent did not act on its unread messages after {lanes.MAX_DELIVERIES} relaunches"
    elif not resumable(session):
        reason = "no session to resume"
    else:
        try:
            for message in batch:
                text = text_of(root, message["data"].get("text"))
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
        if not batch:  # `lanewatch._relaunch` relaunches the lane once that blob is here
            reason = "its next message's blob has not synced here yet"
    if reason:
        lanes.update_record(root, state.id, exited=True)  # so a reply starts a new supervisor
        said = fitted(*error) if code else None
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
    2026-10-19), that line already `fitted`: it may be tens of MB, and its scan must not hold the lane lock,
    which `lane reply` and `lane send` wait for. An agent that could not start has no code, only the
    error."""
    env = agent_env(root, lane, environ)
    if (pinned := lanes.owned(root, lane).get("tmp_env")) is not None:  # as its first spawn recorded (#427)
        env = {name: value for name, value in env.items() if name not in TMP_NAMES}
        env |= {name: pinned[name] for name in TMP_NAMES if pinned.get(name) is not None}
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
            if session and session != lanes.owned(root, lane).get("session"):
                lanes.update_record(root, lane, session=session)  # the one a relaunch resumes
                lanes.append(root, lane, "lane.session", {"session": session}, environ, by=lanes.actor(lane))
    writer.join()
    code = child.wait()  # only a failure records the line, so only a failure scans it
    return code, (fitted(Written(last.decode(errors="replace").strip())),) if code else ()


def _lines(child: subprocess.Popen) -> Iterator[bytes]:
    """The agent's output line by line, as `for line in child.stdout` gives it, but ending once the agent has
    exited, with what its pipe holds then (`process.held`), never at the pipe's end: a child the agent left
    that still holds its output (`server &`, a `nohup` job) keeps it open as long as it lives (#330). No one
    reads that child's output after, so a lane must not rely on it; DESIGN §2, where the supervisor tees the
    agent's output, says what ends such a child."""
    fd, rest, ended = child.stdout.fileno(), bytearray(), False
    while not ended:
        if ended := child.poll() is not None:
            said = process.held(fd)
        elif select.select([fd], [], [], process.TICK)[0]:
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


def fitted(*parts: str) -> str:
    """The text `parts` make as an event records it (`log.recordable`), a `lane.exited`'s error and a
    `lane.refused`'s or `lane.stopped`'s reason: only what steward did not write (`Written`) withheld, should
    the whole hold a secret, so the path and the remedy still show (#264). Cut to ERROR_BYTES, so the event
    needs no blob, whose store a lane may have planted (#274), while the command prints it whole: each part
    longer than an even share of what the shorter parts leave keeps that share, its start and its end around
    CUT, so a lane's long or wide text and steward's own (a long project's path) both show their ends, and
    steward's cause and remedy, each shorter, show whole. Withheld before the cut, which could split a secret.
    A cut's joint never makes one either: a token shape the parts lack can only start right after a CUT or end
    right before it (the scrub's guards read one character), so each text between two CUTs gives up a
    character at its cut ends until the scrub reads none (`log.trimmed`). An unbounded part is cut outside the
    lane lock (`_run`)."""

    def fit(chars, room: int) -> int:  # how many of `chars`, from the first, fit `room` bytes
        return sum(1 for _ in itertools.takewhile(room.__ge__, itertools.accumulate(map(_size, chars))))

    parts = withheld(*parts)
    sizes = [_size(part) for part in parts]
    budget, long = ERROR_BYTES, len(parts)
    for size in sorted(sizes):  # the parts that fit an even share of what the shorter ones leave
        if size > budget // long:
            break
        budget, long = budget - size, long - 1
    room = budget // long - _size(CUT) if long else 0
    texts, text = [], ""  # the texts between the CUTs
    for part, size in zip(parts, sizes, strict=True):
        if long and size > budget // long:
            texts.append(text + part[: fit(part, room // 2)])
            text = part[len(part) - fit(reversed(part), room - room // 2) :]
        else:
            text += part
    texts.append(text)
    last = len(texts) - 1  # a CUT is before each text but the first, after each but the last
    return escaped(CUT.join(trimmed(text, index > 0, index < last) for index, text in enumerate(texts)))


def _size(text: str) -> int:
    """The bytes `text` takes in an event line, escaped (`log.recordable`), as JSON holds it."""
    return len(json.dumps(escaped(text), ensure_ascii=False).encode()) - 2


def _thread_started(line: bytes) -> str | None:
    event = events.parsed(line)
    if isinstance(event, dict) and event.get("type") == "thread.started":
        thread = event.get("thread_id")
        return thread if resumable(thread) else None
    return None
