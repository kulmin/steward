"""`steward launch` and `steward root` (DESIGN §7 item 4): the interactive agents steward starts, an Orca
lane's in its terminal on its role's MCP servers alone, rather than the user-global set, and the root session
on the coordinator's servers beside the owner's own; and `steward adopt` (DESIGN §2), by which a session
started some other way becomes the root.

Each start execs its agent, so the agent runs as it would on its own: the same process and terminal, every
signal reaching it, and its exit status the command's."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
import time
import zoneinfo
from collections.abc import Iterator, Mapping
from pathlib import Path

from steward import (
    cache,
    config,
    dispatch,
    environment,
    events,
    init,
    lanes,
    lease,
    log,
    mcp,
    orca,
    orcabackend,
    process,
    restart,
    syncthing,
    watch,
)
from steward.config import AGENTS, LANE_KINDS
from steward.dispatch import NO_ASK_CLAUDE, Refused, parts
from steward.project import resolve, working_dir

# Interactive Claude adds the IDE's MCP server past --strict-mcp-config and allowedMcpServers unless this is
# falsy, which wins over `--ide`, `autoConnectIde` and the terminal it runs in (claude 2.1.322 bundle)
NO_IDE = {"CLAUDE_CODE_AUTO_CONNECT_IDE": "0"}
ARMED = 10.0  # seconds `steward adopt` gives the watchers it started to take their locks
# The prompt of a root `steward watch restart` started again (`--again`), which carries on without the owner
AGAIN = (
    "Steward restarted the coordinator of this project onto the {agent} installed since it started, between "
    "two of its turns. You are the coordinator: follow the steward-coordinator skill from its Start "
    "(`steward adopt`, which says what to arm again, then doctor, drain and process), and ask the owner "
    "nothing."
)
WAITED = 60.0  # seconds it waits for another one to end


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


def configure_memory(parser: argparse.ArgumentParser) -> None:
    from steward.cli import global_options

    actions = parser.add_subparsers(title="actions", dest="action", metavar="<action>", required=True)
    actions.add_parser(
        "export",
        parents=[global_options()],
        help="write the notes in <root>/memory/ where a Codex root loads them",
        description="Write the index and every note in <root>/memory/, whole, into the AGENTS.md of the "
        "Codex root's own home, which Codex loads at its start. `steward root --agent codex` runs it before "
        "each launch.",
    )


def run(args: argparse.Namespace) -> int:
    """Run the lane's recorded launch (`orcabackend.launch_args`) in its worktree: what `lane start` typed
    into the terminal it opened there, as its lane by Orca's `ORCA_WORKTREE_ID`, Codex on the lane's own
    home (`orcabackend.codex_home`). Only this host's launch record, which no lane writes, says what runs,
    so a lane that runs this gets its own launch and role."""
    try:
        cwd = working_dir()
        root = resolve(args.project, os.environ, cwd).root
        lane = environment.role(os.environ, cwd, root, lanes.records(root))[1]
        record = lanes.record(root, lane) if lane else None
        if not (record and record.get("backend") == "orca" and record.get("argv")):
            raise Refused("steward launch runs an Orca lane's recorded launch, in the lane's terminal")
        if record["kind"] != args.role:
            raise Refused(f"lane {lane} launches as its kind, {record['kind']}, never as {args.role}")
        os.chdir(record["worktree"])
        argv = record["argv"]
        home = orcabackend.codex_home(root, lane)
        given = NO_IDE if record["agent"] == "claude" else orcabackend.codex_env(os.environ, home)
        os.execvpe(argv[0], argv, {**os.environ, **given})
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
    Codex, as a Codex Orca lane starts (`orcabackend.codex_args`), on a home of its own in the root
    (`orcabackend.codex_home`) that holds the project's notes as they are now (`export_memory`), but with the
    servers a plain `codex` at the root would get, the owner's user servers (`orcabackend.owner_servers`)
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
            if args.again is not None and (home := (watch.recorded(root) or {}).get("home")):
                # On the home its conversation is in, which the shell it is typed into may not name: as
                # `CLAUDE_CONFIG_DIR` but for the default one, where that would move its `.claude.json`
                os.environ.pop("CLAUDE_CONFIG_DIR", None)
                if Path(home) != environment.claude_dir(os.environ):
                    os.environ["CLAUDE_CONFIG_DIR"] = home
            given, known = NO_IDE, {"home": str(environment.claude_dir(os.environ))}
        else:
            argv = orcabackend.codex_args(project, root, servers, rendered, None, None, root=True)
            argv += ["resume", args.again, *prompt] if args.again else prompt
            home = orcabackend.codex_home(root, "root")
            orcabackend.link_login(os.environ, home)
            if unread := orcabackend.owner_servers(os.environ, home, set(data["mcp"])):
                print(log.inert(f"steward root: {log.recordable(*unread)}"), file=sys.stderr)
            export_memory(root)
            # The version it runs, which no rollout names (`restart._session`): only such a root is restarted
            version = restart.installed("codex", os.environ)
            known = {"session": args.again or None, "home": str(home), "version": version}
            given, data["agent_mcp"] = orcabackend.codex_env(os.environ, home), orcabackend.CODEX_OWN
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
    """Log the start of a root, `data`, and put it on record (`watch.claim`): this process, or the `session`
    adopted, refused first while another root is on record, with what is `known` of its conversation. One
    step, under a lock of the record's directory alone, so `steward root` waits for no adoption's lease and no
    adoption writes over its record."""
    with watch.flocked(events.beneath(events.local_dir(root), cache.monitors_dir(root), make=True)):
        if session:
            watch.claimed(root, session)
        events.append(root, "root.started", actor="root", data=data, environ=environ)
        return watch.claim(root, data["agent"], session[0] if session else None, **(known or {}))


def _resumes(agent: str, environ: Mapping[str, str]) -> dict:
    """What a restart reads of the session whose tool runs this (`restart.Session`): the agent's home, where
    its files are, and for Codex the conversation it resumes, as Codex names it to its tools; Claude names the
    one that runs in its home itself."""
    if agent == "claude":
        return {"home": str(environment.claude_dir(environ))}
    return {"session": environ.get("CODEX_THREAD_ID"), "home": dispatch.codex_dir(environ)}


def _arm(command: str, project: config.Config, agent: str, pid: int) -> list[str]:
    """Arm the watchers of the root `pid` (`watch.arm`), for `steward root` and `steward adopt`, and return
    their names: a Claude root's on either backend, whose lines its relay prints (#540), and a Codex root's
    in its Orca terminal, where their lines wake it (C5). Elsewhere nothing wakes an idle Codex root (DESIGN
    §2, Known limits), so none is armed, which it says on the plain backend, and `steward adopt` anywhere."""
    terminal = orca.in_terminal(os.environ, project.root)
    chosen, reason = environment.backend(project.backend, terminal)
    if agent == "claude" or (chosen == "orca" and terminal[0]):
        return watch.arm(project.root, dict(os.environ), agent, pid)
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


def run_adopt(args: argparse.Namespace) -> int:
    """Make the agent session that runs this, which `steward root` did not start, the project's root (#593),
    one adoption at a time (`_adopt`), under a lock the kernel frees however this ends, which a session on
    record needs no more."""
    environ, lines = dict(os.environ), []
    code = 0
    try:
        root = resolve(args.project, environ, working_dir()).root
        if (found := environment.session()) is None:
            if environment.agent(environ) == "codex":  # its sandbox hides it: this says so, never who it is
                raise _again(root, "this shell sees no Codex process above it, as in a sandbox that hides it")
            raise Refused(
                "no Claude or Codex process runs this command, as far as this shell sees, so there is no"
                " session to adopt: the session that is to coordinate runs it itself, outside any sandbox"
            )
        if watch.claimed(root, found[2]):
            _adopt(root, environ, found, True, lines)
        else:
            lock, cause = cache.monitors_dir(root) / f"{watch.ROOT}.lock", "steward cannot take adopt's lock"
            with watch.locked(lock, top=events.local_dir(root), cause=cause, timeout=WAITED) as alone:
                _adopt(root, environ, found, bool(alone), lines)
    except watch.ERRORS as error:
        said = log.recordable("you are not the coordinator: ", *parts(error))
        lines.append(f"steward adopt: {said}")
        code = 1
    for line in lines:
        print(log.inert(line), file=sys.stderr if code else sys.stdout)
    return code


def _adopt(
    root: Path, environ: dict[str, str], found: tuple[str, str, list[int]], alone: bool, lines: list[str]
) -> None:
    """Adopt the session `found` and add to `lines` what that did. One write makes it the root
    (`watch.claim`), once all that can refuse has passed: whether it may be (`_fit`), its guard, the lease
    (`_lease`) and the log of its start, from which a relay starts as at any root's. Cut off or refused before
    it, the session is no root, and what an earlier step left is true of the next adoption too. After it, and
    for a session on record already, `alone` or not, only another machine's lease refuses, and all else that
    fails is a warning, as its watchers (`_arm`), bound to the agent's process and none while `watch.away`
    says why."""
    agent, given, session = found
    last, held, released = watch.claimed(root, session), None, False
    new = last is None

    @contextlib.contextmanager
    def warned(what: str) -> Iterator[None]:
        try:
            yield
        except watch.ERRORS as error:
            if last is None or isinstance(error, lease.Unheld):
                raise
            lines.append(f"warning: {what}: {log.recordable(*parts(error))}")

    if new:
        if not alone:
            raise Refused(
                f"another `steward adopt` still runs here after {WAITED:g} s: run this again once it ended"
            )
        _fit(root, agent, given, session[0])
    _guards(root)
    if new and not init.guard_root(root, write=False)[agent][0]:
        raise Refused("no guard keeps this session off the owner, as the warning above says")
    with warned("the lease was not read"):
        held, released = _lease(root, config.load(root), environ)
    if new:
        try:
            data = {"agent": agent, "adopted": True}
            last = _record(root, data, environ, session, _resumes(agent, environ))
        except watch.ERRORS as error:
            raise dispatch.Refusal(
                *parts(error), f"; lease: {held}" if held and not released else ""
            ) from None
    elif all((resumes := _resumes(agent, environ)).values()) and resumes != {
        key: last.get(key) for key in resumes
    }:
        # Another conversation since, as after Codex's /new, or a root on record before #631
        with warned("the conversation a restart resumes is not on record"):
            last |= resumes
            local = events.local_dir(root)
            with watch.flocked(events.beneath(local, cache.monitors_dir(root), make=True)):
                events.replace(cache.monitors_dir(root) / watch.ROOT, json.dumps(last), top=local)
    pid = last["pid"]
    lines.insert(0, f"{'adopted' if new else 'ready'}: this {agent} session (pid {pid}) coordinates {root}")
    with warned("not every watcher runs; `steward adopt` starts what does not"):
        if why := watch.away(root, environ) or (released and watch.UNHELD):
            lines.append(f"watchers: none started: {why}")
        elif names := _arm("adopt", config.load(root), agent, pid):
            deadline = time.monotonic() + ARMED
            while stopped := watch.not_running(root, names):
                if time.monotonic() >= deadline:
                    raise Refused(
                        f"not running {ARMED:g} s after their start: {', '.join(stopped)}; each one's log in"
                        f" {root / 'local' / 'monitors'} says why"
                    )
                time.sleep(0.05)
            lines.append(f"watchers: {', '.join(names)} run for as long as it lives")
    if held:
        lines.append(f"lease: {held}")
    if last.get("adopted"):
        with warned("which MCP servers the coordinator's set holds is not known"):
            lines += _kept(root, config.load(root), agent)
    with warned("whether a relay runs is not known"):
        if agent == "claude" and not watch.relaying(root):
            lines.append("next: arm `steward watch relay` as your one Monitor, which prints their lines")


def _fit(root: Path, agent: str, given: str, pid: int) -> None:
    """Refuse the `agent` session of process `pid`, with the arguments `given`, unless it can be the root of
    `root`: one not started there reads no guard of the root's. Codex reads its file only as it starts, so one
    that started before what it needs was there is refused too, and one whose tools run in a shared server,
    which outlives it and serves others, so no watcher could end with it. Each refusal names what did not
    hold."""
    at, file = process.cwds().get(pid), root / dispatch.NO_ASK_FILES[agent]
    here = at is not None and events.same(at, root)
    where = (
        ("this shell cannot read which folder it runs in, as in a sandbox",)
        if at is None
        else ("it runs in ", dispatch.Written(at), ", not at the root")
    )
    if agent == "codex":
        if given.split()[:1] == ["app-server"]:  # first, as `pid`, so `at` too, is then the server's
            raise _again(root, "its tools run in a shared `codex app-server`, which outlives it")
        if not here:
            raise _again(root, *where)
        if not init.guard_root(root, write=False)["codex"][0]:
            raise _again(root, f"steward did not find in {file} all that a Codex coordinator reads there")
        if (late := file.stat().st_ctime - process.begun(pid)) > 0:
            raise _again(
                root,
                f"by this machine's clock, the last change of {file} is {late:.2f} s or more later than this"
                " Codex's start, and Codex is only known to read it as it starts",
            )
    elif not here:
        raise dispatch.Refusal(
            f"this claude session is not known to read {file}, whose guard keeps it off the owner: ",
            *where,
            ". Start it again at the root, or with `steward root`",
        )


def _again(root: Path, *why: str) -> dispatch.Refusal:
    """The refusal of a Codex session, which says `why` it cannot coordinate, then the one step whatever the
    cause, once its file holds what steward can add (`_guards`): first each step that mends what the next
    one's still lacks."""
    _guards(root)
    guarded, said = init.guard_root(root, write=False)["codex"]
    return dispatch.Refusal(
        "this codex session cannot coordinate: ",
        *why,
        "; ",
        dispatch.Written("" if guarded else f"{said}. Then "),
        "quit this Codex and start `codex --no-daemon` at the root, and trust the folder if it asks",
    )


def _guards(root: Path) -> None:
    """Write what the agents' files at the root lack (`init.guard_root`), and say at once what was written, as
    it may give full access, or why not."""
    for guarded, said in init.guard_root(root).values():
        if not said.startswith("ok: "):
            print(log.inert(f"{'guard' if guarded else 'warning'}: {said}"), file=sys.stderr, flush=True)


def _lease(root: Path, project: config.Config, environ: dict[str, str]) -> tuple[str | None, bool]:
    """Take the lease no machine ever held, and say who holds it (None for a project without one) and whether
    it is released. Refused while another machine holds it, never a steal, and where origin cannot say. One a
    machine released stays: `steward resume` takes over what a handoff parked, which a plain take gives up
    (`lease.take`)."""
    if (repo := lease.arbiter(project)) is None:
        return None, False
    zone, here = zoneinfo.ZoneInfo(project.timezone), events.host_id(root, environ, create=True)
    try:
        source, url = lease.origin(root, repo)
        last = lease.current(root, source, url, here, environ)
        if last and last.released_at:
            return f"{last.line(zone)}: {lease.RESUME}", True
        return lease.take(root, source, url, last, "", steal=False, environ=environ, zone=zone)[0], False
    except lease.Landed as error:  # it is this machine's, and the next read of it logs that
        return f"taken (epoch {error.epoch}), not logged here yet: {log.recordable(*parts(error))}", False


def _kept(root: Path, project: config.Config, agent: str) -> list[str]:
    """What an adopted session keeps from its start, which `steward root` would have set, and its effect."""
    names = [server.name for server in mcp.sets(project)["coordinator"] if agent in server.agents]
    lines = [
        "kept: the MCP servers this session started with, so a tool of the coordinator's set"
        f" ({', '.join(names) or 'empty'}) may be missing here"
    ]
    if agent == "codex":
        lines.append(f"kept: no project notes were loaded: read {root / 'memory' / 'MEMORY.md'} now")
    return lines


def run_memory(args: argparse.Namespace) -> int:
    try:
        root = resolve(args.project, os.environ, working_dir()).root
        path, count = export_memory(root)
    except log.ERRORS as error:
        print(log.inert(f"steward memory export: {log.recordable(*parts(error))}"), file=sys.stderr)
        return 1
    print(log.inert(f"exported: {count} notes from {root / 'memory'} to {path}"))
    return 0


def export_memory(root: Path) -> tuple[Path, int]:
    """Write the project's facts where a Codex root loads them, returning the file and how many notes it
    holds: each note in `<root>/memory/`, the store a Claude coordinator's memory links to (DESIGN §6.4),
    whole and as its bytes, under its name, the index `MEMORY.md` first, into `AGENTS.md` of the root's Codex
    home (`orcabackend.codex_home`), which codex-cli 0.167.2 loads whole at each start, ahead of the
    project's own (C7, #524). A note is a file named `*.md` there; a folder (init's `unmerged-<host>-<UTC
    date>/`), a link and a Syncthing conflict copy, which doctor names, are none. It reads the notes and
    writes the file below the root alone, through no link (`events.contents`, `events.replace`), so nothing
    else is read or written. A home holding `AGENTS.override.md`, which Codex loads in place of `AGENTS.md`,
    is refused, as a root started there would run without the notes."""
    shared, home = root / "memory", orcabackend.codex_home(root, "root")
    descriptor = events.beneath(home.parents[1], home, make=True)
    try:
        os.stat("AGENTS.override.md", dir_fd=descriptor, follow_symlinks=False)
        overridden = True
    except FileNotFoundError:
        overridden = False
    finally:
        os.close(descriptor)
    if overridden:
        raise Refused(
            f"{home / 'AGENTS.override.md'} is there, which Codex loads in place of the notes this export"
            f" writes to {home / 'AGENTS.md'}: move what it says into a note in {shared}, remove it, then"
            " start again"
        )
    with os.scandir(shared) as entries:
        names = [
            entry.name
            for entry in entries
            if entry.name.endswith(".md")
            and entry.is_file(follow_symlinks=False)
            and syncthing.original(entry.name) is None
        ]
    names.sort(key=lambda name: (name != "MEMORY.md", name))
    text = [
        b"# Project memory\n\nThe project's notes in ",
        os.fsencode(shared),
        b", written here by `steward memory export`, which each start of this root runs: the index,"
        b" MEMORY.md, first, then each note, whole. Save or change a fact in a note there, never here: the"
        b" next start writes this file again.\n",
    ]
    for name in names:
        body = events.contents(shared / name, top=root)
        text += [b"\n## ", os.fsencode(name), b"\n\n", body, b"" if body.endswith(b"\n") else b"\n"]
    events.replace(home / "AGENTS.md", b"".join(text), top=home.parents[1])
    return home / "AGENTS.md", len(names)
