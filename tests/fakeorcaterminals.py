"""The fake Orca's terminals (`fakeorca.py`).

`terminal show` answers a terminal as live until `terminal close` closes it, and then as exited, as Orca
shows one the operator closed; with FAKE_ORCA_FORGETS_CLOSED, `terminal_handle_stale`, as Orca answers a
handle it forgot. FAKE_ORCA_CLOSE_FAILS fails `terminal close` as Orca does one that cannot confirm the
process stopped, and leaves the terminal; FAKE_ORCA_CLOSE_LEAVES answers it closed and leaves it live, as Orca
does when it did not kill the PTY.
`terminal list` lists the terminal of each dispatch not closed, as many as its `--limit` (200 by default),
`truncated` when there are more, as orca-ide 1.4.245 does: the runtime's listing answers `terminals` (a
summary of each, as `terminal show` answers one), `hostScope`, `topologyRevisions`, `totalCount` and
`truncated`, as orca-ide 1.4.305 and 1.4.310 still do (recorded), a terminal's `worktreePath` blank once Orca
no longer has its worktree, as 1.4.322's source leaves it. `terminal show` shows a live terminal's last
lines as `preview`, and an `agentWait` while the last of them is Claude Code's question to proceed, as Orca
shows one it reads from the screen, stamped with when it began.
FAKE_ORCA_UNSENT has `worker-start` leave the task a draft in the agent's prompt, as orca-ide 1.4.269 did
(#562): typed as Orca types a brief, its LEAD and then the task as a bracketed paste, which `terminal read
--screen` shows as `draft`, the paste folded as Claude Code shows one, and `terminal send --enter` submits to
the agent.
"""

import contextlib
import os
import re
import signal

from fakeorcastate import STATE, emit, fixture, lane_dispatch, new_id, ok, refuse, state

# What Orca types before a brief it then pastes into Claude, and how (orca-ide 1.4.305's source)
LEAD = "Please carry out this task from my Orca coordinator by following the brief I pasted below."
PASTE = re.compile("\x1b\\[200~(.*?)\x1b\\[201~", re.S)


def stop(dispatch):
    with contextlib.suppress(ProcessLookupError, PermissionError):  # macOS: a group of zombies is EPERM
        os.killpg(dispatch["pid"], signal.SIGKILL)


def close(dispatch):
    stop(dispatch)
    dispatch["closed"] = True


def terminal_env(terminal, worktree):
    """The environment Orca gives a terminal it opens at `worktree`: the caller's, but steward's and Orca's
    own variables, which it sets anew."""
    env = {key: value for key, value in os.environ.items() if not key.startswith(("STEWARD_", "ORCA_"))}
    env |= {"ORCA_TERMINAL_HANDLE": terminal, "ORCA_PANE_KEY": f"pane_{terminal}"}
    env["ORCA_WORKTREE_ID"] = f"repo_fake::{worktree}"  # as Orca sets it in each terminal
    if app := os.environ.get("ORCA_CLI_BIN_DIR"):  # which Orca sets there too, to its CLI's directory (#610)
        env["ORCA_CLI_BIN_DIR"] = app
    env["PATH"] = f"{os.environ['FAKE_ORCA_PATH']}{os.pathsep}{env['PATH']}"
    return env


def opened(argv, terminal, worktree, env):
    """The process of a terminal at `worktree`, its output the terminal's log, which `terminal show`
    previews."""
    import subprocess

    log = open(STATE / f"{terminal}.log", "wb")  # noqa: SIM115 - the terminal owns it
    return subprocess.Popen(
        argv,
        cwd=worktree,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=log,
        stderr=log,  # never this command's own pipes, which its caller reads to the end
        start_new_session=True,
    )


def terminal_create(args):
    """A terminal at the worktree that runs `--command` as the login shell it starts would (`sh -c`); it ends
    when that command does, as one that execs its program, and `terminal show` then shows it exited."""
    worktree = args["worktree"].removeprefix("path:")
    with state() as data:
        terminal = new_id(data, "term_opened_")
        process = opened(["sh", "-c", args["command"]], terminal, worktree, terminal_env(terminal, worktree))
        data["terminals"][terminal] = {"worktree": worktree, "pid": process.pid, "title": args.get("title")}
    ok({"terminal": {"handle": terminal, "worktreeId": f"repo_fake::{worktree}", "title": args.get("title")}})


def held_terminal(data, handle):
    """The record of the terminal: one `terminal create` opened, which ends with its process too, else its
    worker's."""
    if handle not in data["terminals"]:
        return data["dispatches"].get(lane_dispatch(data, handle))
    found = data["terminals"][handle]
    try:
        os.getpgid(found["pid"])
    except ProcessLookupError:
        found["closed"] = True
    return found


def terminal_show(args):
    with state() as data:
        dispatch = held_terminal(data, args["terminal"])
    if dispatch is None or (dispatch.get("closed") and os.environ.get("FAKE_ORCA_FORGETS_CLOSED")):
        emit(fixture("terminal-show-stale"), 1)
    if dispatch.get("closed"):
        result = fixture("terminal-show-exited")["result"]
    else:
        result = fixture("terminal-show")["result"]
        result["terminal"]["worktreePath"] = dispatch["worktree"]
        # As Orca's `preview`, the last six lines with text, at most 300 characters; and a wait while the
        # last asks Claude Code's question to proceed, as Orca reads it from the screen.
        screen = (STATE / f"{args['terminal']}.log").read_text(errors="replace").splitlines()
        lines = [line.strip() for line in screen if line.strip()]
        result["terminal"]["preview"] = "\n".join(lines[-6:])[-300:]
        named = STATE / f"{args['terminal']}.agent"  # what the fake agent marks once at its prompt
        result["terminal"]["agentIdentity"] = named.read_text() if named.exists() else None
        if lines and lines[-1] == "Do you want to proceed?":  # stamped, as Orca does, when the wait began
            wait = {"source": "prompt-text", "reason": "agent-approval-prompt", "since": len(screen)}
            result["terminal"]["agentWait"] = wait
    result["terminal"]["handle"] = args["terminal"]
    ok(result)


def terminal_read(args):
    """`terminal read --screen`, as orca-ide 1.4.305's source answers it: the draft its agent's prompt holds
    unsubmitted, each bracketed paste folded as Claude Code shows one, and no output, which steward does not
    read."""
    with state() as data:
        if held_terminal(data, args["terminal"]) is None:
            emit(fixture("terminal-show-stale"), 1)
    typed = STATE / f"{args['terminal']}.draft"
    held = typed.read_text() if typed.exists() else ""
    draft = PASTE.sub(lambda paste: f"[Pasted text #1 +{len(paste[1].splitlines()) - 1} lines]", held)
    shown = {
        "handle": args["terminal"],
        "status": "running",
        "tail": [],
        "truncated": False,
        "nextCursor": None,
    }
    ok({"terminal": shown | {"source": "screen"} | ({"draft": draft} if draft else {})})


def terminal_send(args):
    """`terminal send --enter` with no text, as orca-ide 1.4.305's source answers it: a carriage return,
    which submits the draft the agent's prompt holds, so the agent reads it."""
    typed = STATE / f"{args['terminal']}.draft"
    if typed.exists():
        typed.write_text(PASTE.sub(r"\1", typed.read_text()))  # what the agent reads: the paste's text
        os.replace(typed, STATE / f"{args['terminal']}.input")
    ok({"send": {"handle": args["terminal"], "accepted": True, "bytesWritten": 1}})


def terminal_list(args):
    with state() as data:
        handles = dict.fromkeys(
            [*(value["terminal"] for value in data["dispatches"].values()), *data["terminals"]]
        )
        live = [(handle, held_terminal(data, handle)) for handle in handles]
        known = data["worktrees"]
    template = fixture("terminal-list")["result"]
    row, limit = template["terminals"][0], int(args.get("limit", 200))
    rows = [
        row
        | {
            "handle": handle,
            "worktreeId": f"repo_fake::{value['worktree']}",
            "worktreePath": value["worktree"] if value["worktree"] in known else "",
        }
        for handle, value in live
        if not value.get("closed")
    ]
    ok(template | {"terminals": rows[:limit], "totalCount": len(rows), "truncated": len(rows) > limit})


def terminal_close(args):
    if os.environ.get("FAKE_ORCA_CLOSE_FAILS"):
        said = f"Terminal {args['terminal']} close failed to confirm the PTY stopped (live). The PTY is live."
        refuse("terminal_stop_live", said)
    if os.environ.get("FAKE_ORCA_CLOSE_LEAVES"):
        ok({"close": {"handle": args["terminal"], "ptyKilled": False}})
    with state() as data:
        close(held_terminal(data, args["terminal"]))
    ok({"close": {"handle": args["terminal"], "ptyKilled": True}})  # steward reads no field of this
