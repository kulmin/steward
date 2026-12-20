"""`steward resume [--steal --reason <why>]`: the machine taking over continues from the synced state (DESIGN
§6.6).

Every run makes every step, in DESIGN's order, each against the state at that moment and each safe to make
again, so a run again after any refusal checks the state as it is then; there is no shortcut: the tool, the
sync, the lease, the code, memory and secrets, the cache, the run and the report. A step refuses at the first
fact it checked that fails, naming it and a remedy that is safe in every state that reaches it, and what
steward cannot look at is never read as absent: every probe is steward's (`filesystem.probe`, `unlooked` and
`handoffchecks.names_in`), and so is the sync check's code, its one lookup of the Syncthing folder
(`handoffsync.folder_of`) and of the devices sharing it (`handoffsync.peers_of`), with `syncthing`'s one
needed set (`needed`) and matcher. No run mixes the tool's old code and its new: when step 1 changes the tool,
resume runs again from the start, in a fresh process on the new code (`_again`), as every step is safe to make
again. Nothing resume makes sits in the synced folder before its exclusion is in effect: step 4's registration
and `.stignore` block come before step 1 (`resumesync.register_projects`), and a clone is made under a name
that block excludes (`syncrules.STAGING`). A refusal once this host holds the lease says so, and how to go on.

Step 1 is `toolupdate`'s; the synced folder's checks, step 2's and step 4's first part, are `resumesync`'s;
each read of origin's lease and step 3 are `resumelease`'s; step 4's code is `resumecode`'s; this module runs
them in order and makes steps 5 to 8 itself.
"""

from __future__ import annotations

import argparse
import os
import stat
import subprocess
import sys
import zoneinfo
from pathlib import Path
from typing import NoReturn

from steward import (
    cache,
    children,
    config,
    dispatch,
    environment,
    eventread,
    events,
    filesystem,
    handoffchecks,
    init,
    keepassxc,
    lanes,
    lease,
    log,
    memory,
    now,
    orca,
    orcabackend,
    orcacoordinator,
    orcaworkers,
    repositories,
    resumecode,
    resumelease,
    resumesync,
    samefile,
    secretclient,
    secretsocket,
    secrettool,
    toolupdate,
    watch,
)
from steward.project import resolve, working_dir
from steward.refusals import Marked, Refusal, Refused, Written, parts

AGAIN = "; `steward resume` again is safe"
_say = log.say


def configure(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--steal",
        action="store_true",
        help="take over from a machine that did not hand off: only with the owner's explicit OK, in their "
        "own words in --reason (the steward-portability skill)",
    )
    parser.add_argument("--reason", default="", metavar="<why>", help="the owner's words; --steal needs them")


def run(args: argparse.Namespace) -> int:
    environ = dict(os.environ)
    if args.steal and not args.reason.strip():
        print("steward resume: usage error: --steal needs --reason <the owner's words>", file=sys.stderr)
        return 2
    try:
        root = resolve(args.project, environ, working_dir()).root
        _resume(root, args, environ)
    except watch.ERRORS as error:  # a refusal may quote what git, Orca or Syncthing said
        refusal = Marked(parts(error)).then(AGAIN)
        print(log.inert(f"steward resume: {log.recordable(*refusal)}"), file=sys.stderr)
        return 1
    return 0


def _resume(root: Path, args: argparse.Namespace, environ: dict[str, str]) -> None:
    project = config.load(root)
    handoffchecks.readable(root)  # first, as the cache, the lanes and every check read what it covers
    zone = zoneinfo.ZoneInfo(project.timezone)
    # Before step 1, which writes `local/`, and the arbiter's clone in step 2
    resumesync.register_projects(root, environ)
    said, changed, _ = toolupdate.update(root)
    _say(said)
    if changed:
        _again(args)
    checked = resumesync.synced(root, project, args.steal, environ)
    epoch, previous = resumelease.take(root, project, args, environ, zone, checked)
    try:
        resumelease.record_vouched(root, previous)
        # This machine's own repository, which Syncthing never carries: Orca hosts the root in it
        with repositories.locked(environ, resumecode.LOCKED):
            repositories.make_root(root)
        ran = [resumecode.set_up(root, repo, environ) for repo in project.repos]
        for tree in dispatch.worktrees_dir(root).glob("*"):  # a lane's, where resume runs no setup
            resumecode.stale_virtualenvs(root, tree)
        skipped = "" if all(ran) else ", but for each setup skipped above"
        _say(f"code: every repo is cloned or fetched, its submodules initialised and its setup run{skipped}")
        repositories.written(
            memory.claude_memory(root, environ), stat.S_IFLNK, lambda: memory.link_memory(root, environ)
        )
        for warning in memory.memory_overrides(root, environ):
            _say(f"WARN: {warning}")
        # Each agent's guard at the root: Syncthing carries no dot name, and a root made before #448 has none
        for guarded, said in init.guard_root(root).values():
            _say(said if guarded else f"WARN: {said}")
        _secrets(root, project, environ)
        cache.refresh(root, rebuild=True).close()
        above = eventread.latest(root, environ)[0]
        _say(f"cache: rebuilt from the logs; this host's events take clocks above {above}")
        _run(root, project, previous, environ)
        _report(root, zone, environ)
    except watch.ERRORS as error:
        if epoch is None:
            raise
        raise resumelease.held_refusal(error, epoch) from None


def _again(args: argparse.Namespace) -> NoReturn:
    """Resume again from the start, with the same arguments, in a fresh process on the tool's new code (its
    launcher, `bin/steward`, under this interpreter), once step 1 has changed the tool, as this process runs
    the old code, which it loaded whole. Every step is safe to make again, and step 1 then finds the tool at
    origin's commit, installed, and goes on."""
    argv = ["resume", "--project", args.project, *(["--steal"] if args.steal else [])]
    argv += ["--reason", args.reason] if args.reason else []
    _say("tool: changed, so resume runs again on the new code")
    launcher = str(dispatch.CHECKOUT / "bin" / "steward")
    os.execv(sys.executable, [sys.executable, launcher, *argv])


def _secrets(root: Path, project: config.Config, environ: dict[str, str]) -> None:
    """Step 5's check of the backend `[secrets] backend` names, which never prompts: none is used while
    `secrets.agent_prefix` is empty (doctor's rule). For keepassxc a project with no vault yet is warned of
    (`keepassxc.unmade`, #584); with one, the key file must be here, as it never syncs, and the agent the
    owner unlocks (#373), or one the OS keyring starts (#447), answer for the prefix, else a warning names why
    none does and both remedies, or, for an agent steward cannot ask, as its folder cannot be reached, the
    cause and fix `secretsocket.CAUSES` names for that step's errno; for secret-service, a
    lookup through the owner's desktop keyring, by `secret-tool` where doctor finds it, answer, else a
    warning. The lookup matches no entry and its output goes nowhere, so no value is read."""
    prefix = project.agent_prefix
    if not prefix:
        _say("secrets: none used, as secrets.agent_prefix is empty")
        return
    if project.secret_backend == "keepassxc":
        if keepassxc.unmade(root):
            _say(f"WARN: secrets: {keepassxc.UNMADE}")
            return
        key = root / "local" / "keys" / "agents.keyx"
        if not filesystem.probe(stat.S_ISREG, key):
            raise Refused(
                f"the vault's key file {key} is not here, as it never syncs; copy it from a machine that has "
                "it, out of band, mode 600"
            )
        # Each step that reaches the agent refuses by its errno, its cause and fix (`secretsocket.CAUSES`)
        try:
            secretclient.asked(root, {"list": prefix.rstrip("/"), "lane": None}, environ)
        except Refusal as error:
            unlock = "the owner unlocks the vault with `steward secret unlock` at their own terminal"
            if isinstance(error, secretsocket.NoAgent):
                none = "WARN: secrets: no agent holds the vault unlocked, so no lane reads a secret: "
                _say(log.recordable(none, *parts(error)))
            else:
                said = Marked((f"WARN: secrets: the agent does not answer for {prefix}: ", *parts(error)))
                _say(log.recordable(*said.then(f"; {unlock}")))
            return
        _say(f"secrets: keepassxc: the key file is here and the agent answers for {prefix}")
        return
    tool = secrettool.located("secret-tool", project.secret_tool)
    if tool is None:
        _say("WARN: secrets: secret-tool is not found, so no secret reaches a lane; set secrets.secret_tool")
        return
    argv = [tool, "lookup", "steward-resume", "probe"]  # no entry has it: an answer is no match
    pipes = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.PIPE}
    try:
        with children.group(argv, **pipes) as child:
            _, err = child.communicate(timeout=secretsocket.WAIT)
        said = err.decode(errors="replace").strip() or (None if child.returncode in (0, 1) else "nothing")
    except subprocess.TimeoutExpired:  # its group is killed as the block is left
        said = f"nothing in {secretsocket.WAIT} s: it may be locked or waiting on a prompt"
    except OSError as error:
        said = error.strerror or str(error)
    if said is not None:
        unanswered = Marked(("WARN: secrets: the desktop keyring gave secret-tool no answer",))
        _say(log.recordable(*unanswered.marked("It said", Written(said))))
        return
    _say(f"secrets: secret-service: the desktop keyring answers, through {tool}")


def _run(root: Path, project: config.Config, previous: lease.Lease | None, environ: dict[str, str]) -> None:
    """Step 7: a coordinator run of this host's own at the epoch it holds: under Orca a new Orca Run, made and
    bound to its coordinator terminal (`orcaworkers.fresh_run`), never the one the old machine coordinated;
    kept by a run again while that terminal is still bound to it. The old run, the previous holder's at its
    epoch, is recorded ended (`run.ended`), unless a `run.ended` of it is in the log: its own handoff's, or a
    resume's of it. A run of this host's that a `run.ended` after its start ended is never kept: a new one
    starts. A run event whose data holds a key of a type steward never writes there, which the synced logs may
    hold, is an invalid line the cache skips with a warning (`eventread.SHAPES`), so nothing of it reaches
    what resume writes."""
    here, epoch = events.host_id(root, environ, create=True), eventread.latest(root, environ)[1]
    connection = cache.refresh(root)
    try:
        rows = connection.execute(
            f"SELECT id, host, epoch, kind, data FROM events WHERE kind IN ('run.started', 'run.ended') AND "
            f"NOT ({cache.FENCED}) ORDER BY hlc, host, id"
        ).fetchall()
    finally:
        connection.close()
    runs = [(row["host"], row["epoch"], row["kind"], lanes.event_data(row)) for row in rows]

    def ends(event: tuple, of: tuple) -> bool:  # a `run.ended` of the run at `of`, (host, epoch)
        # The run its data names, as a resume's names the one it took over from; else its own host's, as a
        # handoff's ends the run of the host that writes it
        host, at, kind, data = event
        named = (data["host"], data.get("epoch")) if "host" in data else (host, at)
        return kind == "run.ended" and named == of

    if previous is not None:
        of = (previous.host, previous.epoch)
        if not any(ends(event, of) for event in runs):
            old = [
                data.get("run") for host, at, kind, data in runs if kind == "run.started" and (host, at) == of
            ]
            data = {"run": old[-1] if old else None, "host": previous.host, "epoch": previous.epoch}
            events.append(root, "run.ended", actor="root", data=data, environ=environ)
        _say(f"run: {previous.host}'s run at epoch {previous.epoch} is recorded as ended")
    kept = None  # this host's last start at its epoch, while no `run.ended` of that run follows it
    for event in runs:
        if event[2] == "run.started" and event[:2] == (here, epoch):
            kept = event[3]
        elif ends(event, (here, epoch)):
            kept = None
    chosen, reason = environment.backend(project.backend, orcacoordinator.in_terminal(environ, root))
    if chosen == "orca":  # only with the evidence that this is the root's coordinator terminal (#124)
        at, why = orcacoordinator.coordinator(environ)
        if at is None or not samefile.same(at, root):
            elsewhere = "the orca backend is chosen, but this is no Orca terminal of the root's coordinator ("
            raise Refusal(elsewhere, *why, f"); run `steward resume` in one at {root}")
        orcabackend.require(environ, reason)
        try:
            run = orcaworkers.fresh_run(environ, root, f"steward {root.name}", kept and kept.get("run"))
        except orca.OrcaError as error:
            raise Refusal("Orca: ", *orca.said(error)) from None
    else:
        run = None
    if kept is None or kept.get("run") != run or kept.get("backend") != chosen:
        events.append(
            root, "run.started", actor="root", data={"run": run, "backend": chosen}, environ=environ
        )
        _say(f"run: started a coordinator run here ({chosen}{f', Orca Run {run}' if run else ''})")
    else:
        _say(f"run: this host's coordinator run goes on ({chosen}{f', Orca Run {run}' if run else ''})")


def _report(root: Path, zone: zoneinfo.ZoneInfo, environ: dict[str, str]) -> None:
    """Step 8: `steward now`, whose re-dispatch list names each lane `handoff --park` parked, with its
    `steward lane redispatch` command."""
    connection = cache.refresh(root)
    try:
        found = now.sections(root, connection, zone, environ)
    finally:
        connection.close()
    now.show(found)
    _say("resumed: this machine coordinates the project now")
