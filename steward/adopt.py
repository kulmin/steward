"""`steward adopt` (DESIGN §2): make an agent session that `steward root` did not start the project's root,
once it may be, with the steps of `steward root` (`launch`) that record a root and arm its watchers."""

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
    arming,
    cache,
    config,
    dispatch,
    environment,
    events,
    init,
    launch,
    lease,
    leasechange,
    locks,
    log,
    mcp,
    noask,
    process,
    refusals,
    safefiles,
    samefile,
    watch,
)
from steward.project import resolve, working_dir
from steward.refusals import Refused, parts

ARMED = 10.0  # seconds `steward adopt` gives the watchers it started to take their locks
WAITED = 60.0  # seconds it waits for another one to end


def run(args: argparse.Namespace) -> int:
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
        if arming.claimed(root, found[2]):
            _adopt(root, environ, found, True, lines)
        else:
            lock, cause = cache.monitors_dir(root) / f"{arming.ROOT}.lock", "steward cannot take adopt's lock"
            with locks.locked(lock, top=safefiles.local_dir(root), cause=cause, timeout=WAITED) as alone:
                _adopt(root, environ, found, bool(alone), lines)
    except watch.ERRORS as error:
        said = log.recordable("you are not the coordinator: ", *parts(error))
        lines.append(f"steward adopt: {said}")
        code = 1
    for line in lines:
        print(log.inert(line), file=sys.stderr if code else sys.stdout)
    return code


def _resumes(agent: str, environ: Mapping[str, str]) -> dict:
    """What a restart reads of the session whose tool runs this (`restartwatch.Session`): the agent's home,
    where its files are, and for Codex the conversation it resumes, as Codex names it to its tools; Claude
    names the one that runs in its home itself."""
    if agent == "claude":
        return {"home": str(environment.claude_dir(environ))}
    return {"session": environ.get("CODEX_THREAD_ID"), "home": dispatch.codex_dir(environ)}


def _adopt(
    root: Path, environ: dict[str, str], found: tuple[str, str, list[int]], alone: bool, lines: list[str]
) -> None:
    """Adopt the session `found` and add to `lines` what that did. One write makes it the root
    (`arming.claim`), once all that can refuse has passed: whether it may be (`_fit`), its guard, the lease
    (`_lease`) and the log of its start, from which a relay starts as at any root's. Cut off or refused before
    it, the session is no root, and what an earlier step left is true of the next adoption too. After it, and
    for a session on record already, `alone` or not, only another machine's lease refuses, and all else that
    fails is a warning, as its watchers (`launch._arm`), bound to the agent's process and none while
    `arming.away` says why."""
    agent, given, session = found
    last, held, released = arming.claimed(root, session), None, False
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
    launch._guards(root)
    if new and not init.guard_root(root, write=False)[agent][0]:
        raise Refused("no guard keeps this session off the owner, as the warning above says")
    with warned("the lease was not read"):
        held, released = _lease(root, config.load(root), environ)
    if new:
        try:
            data = {"agent": agent, "adopted": True}
            last = launch._record(root, data, environ, session, _resumes(agent, environ))
        except watch.ERRORS as error:
            raise refusals.Refusal(
                *parts(error), f"; lease: {held}" if held and not released else ""
            ) from None
    elif all((resumes := _resumes(agent, environ)).values()) and resumes != {
        key: last.get(key) for key in resumes
    }:
        # Another conversation since, as after Codex's /new, or a root on record before #631
        with warned("the conversation a restart resumes is not on record"):
            last |= resumes
            local = safefiles.local_dir(root)
            with locks.flocked(safefiles.beneath(local, cache.monitors_dir(root), make=True)):
                safefiles.replace(cache.monitors_dir(root) / arming.ROOT, json.dumps(last), top=local)
    pid = last["pid"]
    lines.insert(0, f"{'adopted' if new else 'ready'}: this {agent} session (pid {pid}) coordinates {root}")
    with warned("not every watcher runs; `steward adopt` starts what does not"):
        if why := arming.away(root, environ) or (released and arming.UNHELD):
            lines.append(f"watchers: none started: {why}")
        elif names := launch._arm("adopt", config.load(root), agent, pid):
            deadline = time.monotonic() + ARMED
            while stopped := arming.not_running(root, names):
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
    at, file = process.cwds().get(pid), root / noask.NO_ASK_FILES[agent]
    here = at is not None and samefile.same(at, root)
    where = (
        ("this shell cannot read which folder it runs in, as in a sandbox",)
        if at is None
        else ("it runs in ", refusals.Written(at), ", not at the root")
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
        raise refusals.Refusal(
            f"this claude session is not known to read {file}, whose guard keeps it off the owner: ",
            *where,
            ". Start it again at the root, or with `steward root`",
        )


def _again(root: Path, *why: str) -> refusals.Refusal:
    """The refusal of a Codex session, which says `why` it cannot coordinate, then the one step whatever the
    cause, once its file holds what steward can add (`launch._guards`): first each step that mends what the
    next one's still lacks."""
    launch._guards(root)
    guarded, said = init.guard_root(root, write=False)["codex"]
    return refusals.Refusal(
        "this codex session cannot coordinate: ",
        *why,
        "; ",
        refusals.Written("" if guarded else f"{said}. Then "),
        "quit this Codex and start `codex --no-daemon` at the root, and trust the folder if it asks",
    )


def _lease(root: Path, project: config.Config, environ: dict[str, str]) -> tuple[str | None, bool]:
    """Take the lease no machine ever held, and say who holds it (None for a project without one) and whether
    it is released. Refused while another machine holds it, never a steal, and where origin cannot say. One a
    machine released stays: `steward resume` takes over what a handoff parked, which a plain take gives up
    (`leasechange.take`)."""
    if (repo := lease.arbiter(project)) is None:
        return None, False
    zone, here = zoneinfo.ZoneInfo(project.timezone), events.host_id(root, environ, create=True)
    try:
        source, url = lease.origin(root, repo)
        last = lease.current(root, source, url, here, environ)
        if last and last.released_at:
            return f"{last.line(zone)}: {lease.RESUME}", True
        return leasechange.take(root, source, url, last, "", steal=False, environ=environ, zone=zone)[
            0
        ], False
    except leasechange.Landed as error:  # it is this machine's, and the next read of it logs that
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
