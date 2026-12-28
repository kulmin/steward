"""`steward launch` and `steward root` (DESIGN §7 item 4): the interactive agents steward starts, an Orca
lane's in its terminal on its role's MCP servers alone, rather than the user-global set, and the root session
on the coordinator's servers beside the owner's own.

Each start execs its agent, so the agent runs as it would on its own: the same process and terminal, every
signal reaching it, and its exit status the command's."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Mapping
from pathlib import Path

from steward import (
    agenttmp,
    arming,
    cache,
    codexhome,
    config,
    environment,
    events,
    init,
    lanerecord,
    locks,
    log,
    mcp,
    memory,
    orcaargv,
    orcacoordinator,
    restart,
    safefiles,
)
from steward.config import AGENTS, LANE_KINDS
from steward.noask import NO_ASK_CLAUDE
from steward.project import resolve, working_dir
from steward.refusals import Refused, parts

# Interactive Claude adds the IDE's MCP server past --strict-mcp-config and allowedMcpServers unless this is
# falsy, which wins over `--ide`, `autoConnectIde` and the terminal it runs in (claude 2.1.322 bundle)
NO_IDE = {"CLAUDE_CODE_AUTO_CONNECT_IDE": "0"}
# The prompt of a root `steward watch restart` started again (`--again`), which carries on without the owner
AGAIN = (
    "Steward restarted the coordinator of this project onto the {agent} installed since it started, between "
    "two of its turns. You are the coordinator: follow the steward-coordinator skill from its Start "
    "(`steward adopt`, which says what to arm again, then doctor, drain and process), and ask the owner "
    "nothing."
)


def configure(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--role", required=True, choices=LANE_KINDS, help="the lane's kind, as recorded")


def configure_root(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--agent", choices=AGENTS, help="the root session's agent (default: dispatch.agent)")
    parser.add_argument(
        "--again",
        nargs="?",
        const="",
        metavar="<session>",
        help="what `steward watch restart` types: resume <session>, or start afresh without one, and carry "
        "on as coordinator without the owner",
    )


def run(args: argparse.Namespace) -> int:
    """Run the lane's recorded launch (`orcaargv.launch_args`) in its worktree: what `lane start` typed
    into the terminal it opened there, as its lane by Orca's `ORCA_WORKTREE_ID`, Codex on the lane's own
    home (`codexhome.codex_home`), and either agent's temporary files in the lane's own folder
    (`agenttmp.own_env`). Only this host's launch record, which no lane writes, says what runs, so a lane that
    runs this gets its own launch and role."""
    try:
        cwd = working_dir()
        root = resolve(args.project, os.environ, cwd).root
        lane = environment.role(os.environ, cwd, root, lanerecord.records(root))[1]
        record = lanerecord.record(root, lane) if lane else None
        if not (record and record.get("backend") == "orca" and record.get("argv")):
            raise Refused("steward launch runs an Orca lane's recorded launch, in the lane's terminal")
        if record["kind"] != args.role:
            raise Refused(f"lane {lane} launches as its kind, {record['kind']}, never as {args.role}")
        os.chdir(record["worktree"])
        argv = record["argv"]
        home = codexhome.codex_home(root, lane)
        given = NO_IDE if record["agent"] == "claude" else codexhome.codex_env(os.environ, home)
        os.execvpe(argv[0], argv, {**os.environ, **given, **agenttmp.own_env(record, os.environ)})
    except log.ERRORS as error:
        print(log.inert(f"steward launch: {log.recordable(*parts(error))}"), file=sys.stderr)
        return 1


def run_root(args: argparse.Namespace) -> int:
    """Start the root session on the coordinator's servers, with the deny of its question tool on its own
    launch, whatever guard file the root has (#448), at the root whatever the caller's cwd: Claude, with its
    config in the root's `local/` added to every server and claude.ai connector a plain `claude` at the root
    would get, so never the `.mcp.json` of a `src/<repo>` checkout it was called from, and every project
    `.mcp.json` server it reads there approved, the root's own and those in any folder above it, so no restart
    waits on the owner at Claude's dialog (decision 18); or
    Codex, as a Codex Orca lane starts (`orcaargv.codex_args`), on a home of its own in the root
    (`codexhome.codex_home`) that holds the project's notes as they are now (`memory.export`), but with the
    servers a plain `codex` at the root would get, the owner's user servers (`codexhome.owner_servers`)
    and the root's own `.codex/config.toml`'s (#649), saying on stderr why it gets none of the owner's.
    `root.started` records the set and the server Codex adds of its own. It then arms the root's watchers
    (`_arm`)."""
    try:
        root = resolve(args.project, os.environ, working_dir()).root
        project = config.load(root)
        agent = args.agent or project.agent
        servers = mcp.rendered(project, "coordinator", agent)
        rendered = mcp.arguments(project, servers, agent, None)
        data = {"agent": agent, "mcp": [server.name for server in servers]}
        prompt = [AGAIN.format(agent=agent)] if args.again is not None else []
        if agent == "claude":
            # No --strict-mcp-config, allowedMcpServers or disableClaudeAiConnectors: unlike a lane's
            # (`mcp.claude_flags`), the root keeps the owner's own servers and connectors, and approves every
            # project .mcp.json server it reads, the root's own and those in any folder above it, itself, so
            # no restart stops at Claude's dialog for a new one (#648)
            settings = {**NO_ASK_CLAUDE, "enableAllProjectMcpServers": True}
            argv = ["claude", *rendered, "--no-chrome", "--settings", json.dumps(settings)]
            argv += ["--resume", args.again, *prompt] if args.again else prompt
            if args.again is not None and (home := (arming.recorded(root) or {}).get("home")):
                # On the home its conversation is in, which the shell it is typed into may not name: as
                # `CLAUDE_CONFIG_DIR` but for the default one, where that would move its `.claude.json`
                os.environ.pop("CLAUDE_CONFIG_DIR", None)
                if Path(home) != environment.claude_dir(os.environ):
                    os.environ["CLAUDE_CONFIG_DIR"] = home
            given, known = NO_IDE, {"home": str(environment.claude_dir(os.environ))}
        else:
            effort = project.codex_effort or config.DEFAULT_CODEX_EFFORT
            argv = orcaargv.codex_args(
                project, root, servers, rendered, project.codex_model, effort, root=True
            )
            argv += ["resume", args.again, *prompt] if args.again else prompt
            home = codexhome.codex_home(root, "root")
            codexhome.link_login(os.environ, home)
            if unread := codexhome.owner_servers(os.environ, home, set(data["mcp"])):
                print(log.inert(f"steward root: {log.recordable(*unread)}"), file=sys.stderr)
            memory.export(root)
            # The version it runs, which no rollout names (`restartwatch._session`): only such a root is
            # restarted
            version = restart.installed("codex", os.environ)
            known = {"session": args.again or None, "home": str(home), "version": version}
            given, data["agent_mcp"] = codexhome.codex_env(os.environ, home), orcaargv.CODEX_OWN
        os.chdir(root)
        _guards(root)  # for a session started there without steward's flags
        _arm("root", project, agent, _record(root, data, os.environ, known=known)["pid"])
        os.execvpe(argv[0], argv, {**os.environ, **given})
    except log.ERRORS as error:
        print(log.inert(f"steward root: {log.recordable(*parts(error))}"), file=sys.stderr)
        return 1


def _record(
    root: Path,
    data: dict,
    environ: Mapping[str, str],
    session: list[int] | None = None,
    known: dict | None = None,
) -> dict:
    """Log the start of a root, `data`, and put it on record (`arming.claim`): this process, or the `session`
    adopted, refused first while another root is on record, with what is `known` of its conversation. One
    step, under a lock of the record's directory alone, so `steward root` waits for no adoption's lease and no
    adoption writes over its record."""
    with locks.flocked(safefiles.beneath(safefiles.local_dir(root), cache.monitors_dir(root), make=True)):
        if session:
            arming.claimed(root, session)
        events.append(root, "root.started", actor="root", data=data, environ=environ)
        return arming.claim(root, data["agent"], session[0] if session else None, **(known or {}))


def _arm(command: str, project: config.Config, agent: str, pid: int) -> list[str]:
    """Arm the watchers of the root `pid` (`arming.arm`), for `steward root` and `steward adopt`, and return
    their names: a Claude root's on either backend, whose lines its relay prints (#540), and a Codex root's
    in its Orca terminal, where their lines wake it (C5). Elsewhere nothing wakes an idle Codex root (DESIGN
    §2, Known limits), so none is armed, which it says on the plain backend, and `steward adopt` anywhere."""
    terminal = orcacoordinator.in_terminal(os.environ, project.root)
    chosen, reason = environment.backend(project.backend, terminal)
    if agent == "claude" or (chosen == "orca" and terminal[0]):
        return arming.arm(project.root, dict(os.environ), agent, pid)
    if chosen != "plain" and command != "adopt":
        return []
    runs = (
        f"the plain backend runs this root ({log.recordable(*reason)})"
        if chosen == "plain"
        else f"this root is not in its Orca terminal ({log.recordable(*terminal[1])})"
    )
    print(
        log.inert(
            f"steward {command}: {runs}, where nothing wakes an idle Codex: it drains only when a turn starts"
            " (DESIGN §2, Known limits). To be woken, start it in the root's Orca terminal with"
            " dispatch.backend auto or orca, and arm no `steward watch inbox` there: Orca's nudge wakes it."
        ),
        file=sys.stderr,
    )
    return []


def _guards(root: Path) -> None:
    """Write what the agents' files at the root lack (`init.guard_root`), and say at once what was written, as
    it may give full access, or why not."""
    for guarded, said in init.guard_root(root).values():
        if not said.startswith("ok: "):
            print(log.inert(f"{'guard' if guarded else 'warning'}: {said}"), file=sys.stderr, flush=True)
