"""`steward init`: make a directory a project root, or register one that already has a `project.toml`."""

from __future__ import annotations

import argparse
import functools
import itertools
import json
import os
import shlex
import sys
from collections.abc import Mapping
from pathlib import Path

from steward import (
    config,
    events,
    ignorefile,
    log,
    memory,
    move,
    noask,
    orca,
    orcacoordinator,
    orcarepos,
    refusals,
    repositories,
    safefiles,
    samefile,
    syncblock,
    syncplan,
    syncrules,
    syncshare,
)
from steward.config import ConfigError
from steward.project import ProjectError, register, registered, utf8
from steward.refusals import Marked, Written

LAYOUT = ("state/log", "state/blobs", "rules")
LEFT_OUT = "WARN: left out of steward's block of .stignore: "  # before why, as `init` and `resume` say it
# Where to remove a repo from Orca, whose CLI removes none (orca-ide 1.4.245)
ORCA_REMOVE = "remove it in Orca's window (Remove Project), as Orca's CLI removes no repo"


def configure(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("dir", nargs="?", help="the project root (default: --project, else the cwd)")
    parser.add_argument(
        "--new",
        action="store_true",
        help="start a project that exists on no other machine yet: write its skeleton project.toml, even in a"
        " Syncthing folder",
    )
    parser.add_argument(
        "--unattended",
        action="store_true",
        help="as install runs it: only add to steward's block of ~/Projects/.stignore the projects' own lines"
        " it lacks, where a person's init writes the block anew",
    )


def run(args: argparse.Namespace) -> int:
    try:
        root = utf8(Path(args.project))  # as `cli` resolved it
        return init(root, dict(os.environ), new=args.new, unattended=args.unattended)
    except (ConfigError, ProjectError, OSError, events.EventError, refusals.Refused, orca.OrcaError) as error:
        print(log.inert(f"steward init: {log.recordable(*refusals.parts(error))}"), file=sys.stderr)
        return 1


def init(root: Path, environ: dict[str, str], *, new: bool = False, unattended: bool = False) -> int:
    # One at a time on this host: two inits of any roots would each write the registry without the other's
    # root, and a resume's clone waits for it (`repositories.locked`).
    with repositories.locked(environ, "steward cannot take its init lock, so it initialises no project"):
        return _init(root, environ, new, unattended)


def _init(root: Path, environ: dict[str, str], new: bool, unattended: bool) -> int:
    registered(environ)  # a registry it cannot read refuses the init before anything is written
    # A project root holds no code (decision 22): its code lives in src/<repo> checkouts, and its own
    # repository is the local one below, never a code checkout around it or in it.
    for directory in root.parents:
        if (directory / ".git").exists():
            raise ProjectError(f"{root} is inside the git working tree at {directory}")
    if (root / ".git").exists() and not repositories.made_by_steward(root):
        raise ProjectError(
            f"{root} is a git working tree with no `{repositories.COMMIT}` commit git can read"
        )
    toml = root / "project.toml"
    if toml.exists() and new:
        raise ProjectError(f"{root} has a project.toml already, so it is no new project; {init_step(root)}")
    if not toml.exists():
        # Only `--new` writes one under ~/Projects or in a Syncthing folder: a second machine waits for the
        # one that syncs in, with steward's block of ~/Projects/.stignore written before it accepts the
        # share, as Syncthing never syncs that file (#471). Each refusal of the root's sync comes first.
        projects = syncrules.projects(environ)
        if under := samefile.within(root, projects):
            syncplan.planned(projects, root, new=True)
        if under and not new:
            _blocked(projects, root, environ, unattended, new=True)
        wait = "wait for the first sync instead of writing a second one"
        if not new and (
            step := wait if under else ignorefile.synced(root, below=True, step=wait, keeps_out=False)
        ):
            raise ProjectError(
                f"{root} has no project.toml yet; {step}, or, for a project on no other machine yet, "
                f"{init_step(root, new=True)}"
            )
        root.mkdir(parents=True, exist_ok=True)
        with toml.open("x", encoding="utf-8") as file:
            file.write(skeleton())
        print(log.inert(f"created: {toml}"))
    # Every directory steward writes to, on a new root and on one that synced in, where nothing is: a link
    # there, `rules` one to shared rules too, is left as it is, and one on the way refuses (#208, #227).
    made = [path for path in LAYOUT if not os.path.lexists(root / path)]
    for path in made:
        os.close(safefiles.beneath(root, root / path, make=True))
    if made:
        print(log.inert(f"created: {', '.join(f'{root / path}/' for path in made)}"))
    try:  # the owner's own folder for files between machines; one there already is left as it is
        (root / "drop").mkdir(mode=0o700)
        print(log.inert(f"created: {root / 'drop'}/"))
    except FileExistsError:
        pass
    project = config.load(root)
    if old := move.moved_from(root):  # before the registration and the memory link, made at the root's path
        move.finish(root, old, project, environ)
    # before `repositories.make_root`, whose `.git.partial` the block excludes
    _synced(root, environ, unattended)
    move.resume_sync(root, environ)  # only now, as the block names the root's new path
    repositories.make_root(root)
    if register(root, environ):
        print(log.inert(f"registered: {root}"))
    else:
        print(log.inert(f"ok: {root} is registered"))
    events.host_id(root, environ, create=True)  # made here, with the old one beside the registry if any
    memory.link_memory(root, environ)
    for warning in memory.memory_overrides(root, environ):
        print(log.inert(f"WARN: {warning}"))
    for guarded, said in guard_root(root).values():  # at once, before a clone, as it may give full access
        print(log.inert(said if guarded else f"WARN: {said}"), flush=True)
    # Each repo's clone, where none is here yet, as on a new project's machine, so a lease and a lane find it;
    # after the block that excludes it, and before Orca registers it below (#573)
    for repo in project.repos:
        repositories.clone(root, repo)
    # Wherever Orca runs, the root is the coordinator's Orca project and each clone a lane-source Orca repo,
    # which only the coordinator registers, from its Orca terminal at the root (#124).
    at, why = orcacoordinator.coordinator(environ)
    if at is None or not samefile.same(at, root):
        if orca.cli(environ):  # Orca may run here
            if at is not None:  # the root ORCA_WORKTREE_ID names
                why = ("this is the Orca terminal of ", Written(str(at)))
            said = Marked((f"not registered in Orca: {root}; run `steward init` in an Orca terminal there",))
            print(log.inert(log.recordable(*said.marked("Why", *why))))
    elif orca.probe(environ) is not None:
        for path in (root, *repositories.clones(project)):
            outcome = orcarepos.ensure_repo(environ, root, path, show=True, slug=project.primary_slug)
            said = {
                "added": f"registered in Orca: {path}",
                "shown": f"set to show its lane worktrees in Orca: {path}",
            }.get(outcome, f"ok: {path} is in Orca")
            print(log.inert(said))
        for path in orcarepos.repos_under(environ, old) if old else []:
            print(log.inert(f"todo: Orca still has {path}, of {old}, where the root was; {ORCA_REMOVE}"))
        return 0
    if old and orca.cli(environ):
        unasked = f"todo: Orca was not asked, so it may still have a repo of {old}"
        print(log.inert(f"{unasked}; run `steward init` in an Orca terminal at {root}, which names each"))
    return 0


def local_timezone() -> str:
    """The host's IANA zone from `/etc/localtime`, else UTC: the skeleton's guess at the owner's zone."""
    target = os.path.realpath("/etc/localtime")
    _, marker, name = target.partition("zoneinfo/")
    return name if marker and name else "UTC"


def skeleton() -> str:
    """The `project.toml` that `steward init` writes; every value is the default spelled out."""
    tools = {
        kind: ", ".join(f'"{tool}"' for tool in config.DEFAULT_ALLOWED_TOOLS[kind])
        for kind in config.LANE_KINDS
    }
    per_kind = {
        "allowed_tools": "".join(f"{kind} = [{tools[kind]}]\n" for kind in config.LANE_KINDS),
        "rules": "".join(f"{kind} = []\n" for kind in config.LANE_KINDS),
        "due": "".join(f'{kind} = "{config.DEFAULT_DUE[kind]}"\n' for kind in config.LANE_KINDS),
    }
    return f"""\
# Steward project config (DESIGN §2). The project root holds no code; each repo is checked out at src/<name>.

# The owner's time zone (an IANA name), for times shown to the owner.
timezone = "{local_timezone()}"

# One [[repos]] entry per code repo:
# [[repos]]
# name = "steward"              # the checkout at src/<name>, and the name `--repo` takes
# slug = "kulmin/steward"       # the GitHub owner/name
# role = "primary"              # primary, submodule, ops or reference
# default_branch = "main"
# setup = ""                    # the lane runs it first in its new worktree (a Codex lane in its sandbox,
#                               # which writes neither HOME nor the repo's shared git config: DESIGN §2)
# watch = false                 # true: `steward watch github` polls its open PRs
# checks = []                   # the checks CI on a head must pass; none: every check seen must, once none
# checks_settle = {config.DEFAULT_CHECKS_SETTLE}            # has appeared or completed for this many seconds
# checks_app = ""               # github-actions: a check `checks` names counts only as that app's run,
#                               # never as a commit status or another app's; empty: whoever made it.
#                               # Every workflow of the repo runs as that same app, on any branch, so one
#                               # that may write checks can still make a run of that name

# One [[checks]] entry per health check of the project's own, which `steward watch checks <group>` runs:
# [[checks]]
# name = "api"                  # the line's subject: ALERT api <the first line of its output>, CLEAR api
#                               # exit 0: ok; 2: unable to check (UNCHECKED api <that line>); else failing
# group = "prod"                # the runner that runs it
# command = ["sh", "checks/api.sh"]  # an argv, run in the project root with stdin closed, never by a shell
# interval = {config.DEFAULT_CHECK_INTERVAL}                 # seconds from one start to the next
# timeout = {config.DEFAULT_CHECK_TIMEOUT}                  # seconds a run may take, then its group is killed

[dispatch]
backend = "{config.DEFAULT_BACKEND}"  # auto (orca in an Orca terminal, else plain), orca or plain
agent = "{config.DEFAULT_AGENT}"  # claude or codex, for lanes started without --agent

# The plain backend's agents. The *_args are appended to steward's own arguments for every lane.
# They set no model or effort: each lane's start does.
[plain]
claude_args = []
codex_args = []
codex_model = ""  # Codex skips ~/.codex/config.toml; empty: each lane's start names its model
codex_effort = ""  # empty: each lane's start names its effort; a root runs on {config.DEFAULT_CODEX_EFFORT}

[plain.ask_wait]  # seconds `steward lane ask` waits for a reply before it exits 3
claude = {config.DEFAULT_ASK_WAIT["claude"]}
codex = {config.DEFAULT_ASK_WAIT["codex"]}

[plain.allowed_tools]  # Claude's --allowedTools per lane kind
{per_kind["allowed_tools"]}
# Rule snippets (rules/<name>.md) appended to every brief of a lane kind, in order.
[rules]
{per_kind["rules"]}
# How long a lane of each kind has before its worker_done is overdue.
[due]
{per_kind["due"]}
# `max`: the most lanes live or starting per machine (unset: no cap). `steward lane start` refuses past it, or
# when the new lane and those every project started on this host in the last 30 minutes, 2 GiB (2048 MiB) for
# each, could take its available memory in MiB (the available column of `free -m` on Linux; vm_stat's pages
# free, inactive and speculative on macOS) below `min_available_mb` (unset: an eighth of each host's own
# memory). A new lane's branch is `branch_prefix`, lowercase words ending in /, and its id, and a `--branch`
# must start with it. `save_work`: whether each lane saves what it has not pushed, untracked files too, to
# refs/keep/<lane> on GitHub as it reports, in private repositories alone (unset: false).
[lanes]
# max = 4
# min_available_mb = 15000
# branch_prefix = "steward/"
# save_work = true

# `steward heavy -- <command>`: how many builds, test suites and renders, of all projects, run at once on one
# host (unset: one for every 6 of its CPUs, at least 1), and how long one may run once it has its place.
[heavy]
# places = 2
time_limit = "{config.DEFAULT_HEAVY_TIME_LIMIT}"

# The vault group agents may read through `steward secret`, for example "agents/<project>/"; empty: none.
# backend: keepassxc (keepassxc-cli, on every OS, read by the agent `steward secret unlock` starts) or
# secret-service (secret-tool, KeePassXC serving it). secret_tool, keepassxc_cli: the tool's absolute path,
# or "~/…" under each machine's own home, when the system's default path lacks it (never PATH).
[secrets]
agent_prefix = ""
backend = "{config.DEFAULT_SECRET_BACKEND}"

# The MCP servers of steward's catalog (catalog/mcp.toml) the project's agents may reach. A role [mcp.roles]
# does not set gets those of them it would by default: the coordinator all; an author docs and read; a gate
# docs; an investigator docs and read; acceptance docs and read, none on prod. The coordinator's come on top
# of the servers and claude.ai connectors a plain `claude` gets at the root; a lane gets its role's alone.
[mcp]
servers = []

[mcp.roles]  # coordinator, author, gate, accept, investigate: each a list of servers, within its hard limit
"""


def _synced(root: Path, environ: Mapping[str, str], unattended: bool) -> None:
    """Steward's part of the root's sync (DESIGN §6.3), for a root under ~/Projects: every other project there
    registered, and steward's block of `~/Projects/.stignore` brought up to date
    (`_blocked`), before any share, then ~/Projects made a Syncthing folder of its own where it is
    none and the root then syncs correctly (`syncshare.share`), against the file as written. A root elsewhere
    is synced by nothing of steward's, as doctor's `sync` line says."""
    projects = syncrules.projects(environ)
    if not samefile.within(root, projects):
        return
    roots, *_ = syncplan.planned(projects, root)
    for found in roots:
        if not samefile.same(found, root) and register(found, environ):
            print(log.inert(f"registered: {found}"))
    text = _blocked(projects, root, environ, unattended)
    shared = syncshare.share(projects, root, (roots, text, text), environ, init_step(root))
    print(log.inert(log.recordable(*shared)))


def _blocked(
    projects: Path, root: Path, environ: Mapping[str, str], unattended: bool, *, new: bool = False
) -> bytes:
    """Write steward's block of `projects/.stignore` (`syncplan.write`), `unattended` what it lacks, each
    place left out said with why, else anew, each line that drops said, and return what the file then
    holds."""
    plan = syncplan.added if unattended else syncplan.planned
    path = projects / ".stignore"
    found, kept, text = syncplan.write(projects, environ, functools.partial(plan, projects, root, new=new))
    if kept != text:
        print(log.inert(f"written: steward's block of {path}"))
    elif unattended:  # which checked the projects' own lines alone
        own = f"ok: no project's line to add to steward's block of {path}"
        print(log.inert(f"{own}; {init_step(root)}, which adds each other checkout made since"))
    else:
        print(log.inert(f"ok: steward's block of {path} is as steward writes it"))
    for line, syncs in syncblock.dropped(path, kept, text):
        keep = f"move it out of {projects}, or, where it is a project's src/<name>, list it there as a repo"
        now = f", which is still on this disk and syncs from now on; to keep it here, {keep}" if syncs else ""
        print(log.inert(f"dropped from steward's block: {line}{now}"))
    for fault in found.values() if unattended else ():
        print(log.inert(log.recordable(LEFT_OUT, *refusals.parts(fault))))
    return text


def init_step(root: Path, *, new: bool = False) -> str:
    """The step that sends the owner to `steward init` at `root`, worded once for every message naming it."""
    return f"run `steward init {'--new ' if new else ''}{quoted(root)}`"


def quoted(root: Path) -> str:
    """`root` as one shell word that any POSIX shell reads back as that directory and a terminal shows as it
    is, so a command naming it runs as printed (#175): single-quoted, with each run of characters that do not
    print as themselves (a tab, a control or zero-width character, a byte that is not UTF-8) written by
    printf in octal. A command substitution drops the newlines that end it, so the character after a newline
    joins its run, and a root that ends in one gets a slash, which names the same directory. A root whose
    own text holds a secret stays as it is, so `log.recordable` withholds the line, as it does the
    `project` line: an octal run could split the secret out of the scrub's sight."""
    if log.unrecordable(str(root)):
        return str(root)
    path = str(root) + ("/" if str(root).endswith("\n") else "")
    words = []
    after = itertools.pairwise(" " + path)  # each character of path, with the one before it
    for printf, pairs in itertools.groupby(after, lambda pair: pair[0] == "\n" or not pair[1].isprintable()):
        run = "".join(char for _, char in pairs)
        if printf:
            octal = "".join(f"\\{byte:03o}" for byte in os.fsencode(run))
            words.append(f"\"$(printf '{octal}')\"")
        else:
            words.append(shlex.quote(run))
    return "".join(words)


def guard_root(root: Path, *, write: bool = True) -> dict[str, tuple[bool, str]]:
    """Each agent's guard against interactive questions at the root (`noask.NO_ASK_FILES`), which a
    coordinator session there reads from its working directory, and what else Codex's needs to coordinate
    (`noask.CODEX_ROOT`): whether the file holds it all, and a line that says so, or what was written and
    gives the agent, then each step that mends the rest. What nothing sets is written, beside what the file
    holds (`noask.guarded`), unless the caller only looks (`write`); all else in it stays as it is."""
    found, init = {}, f"{init_step(root)} from a normal shell"
    for agent, name in noask.NO_ASK_FILES.items():
        path, text, did, steps = root / name, None, [], []
        lacks: dict[str, str | None] = {}  # none named of a file steward cannot read
        try:
            try:
                held = safefiles.contents(path, whose="owner", top=root)
            except FileNotFoundError:
                held = None
            text = noask.guarded(agent, held)
            lacks = noask.codex_lacks(held) if agent == "codex" else {}
        # a link, no JSON or TOML as the agent reads it, of another shape, or too deep for Python's json
        except (OSError, ValueError, RecursionError) as error:
            steps.append(f"{path} cannot be read as {agent}'s settings ({error}): mend it, then {init}")
        if text is not None:
            unset = [key for key, by in lacks.items() if by is None]
            lacks = {key: by for key, by in lacks.items() if by}
            why = f"does not set {', '.join(unset)}" if unset else "lets Claude ask the owner interactively"
            try:
                if write:
                    safefiles.replace(path, text, top=root)
                    means = [noask.CODEX_ROOT[key][1] for key in unset]
                    gives = ", ".join(means) or "asks the owner nothing interactively"
                    done = "wrote" if held is None else f"added {', '.join(unset) or 'the guard'} to"
                    did.append(f"{done}: {path}, so a {agent} session at the root {gives}")
            except OSError as error:
                why += f", and cannot be written ({error})"
            if not did:
                steps.append(f"{path} {why}: {init}, which adds that")
        owners = "stays, and only the owner changes it, if a Codex is to coordinate here"
        for step, owned in (
            (f"what the owner set in {path} {owners}", True),
            (f"set by hand in {path}", False),  # steward cannot add to the file
        ):
            needs = [
                f"{key} = {json.dumps(noask.CODEX_ROOT[key][0])}{f' in place of its {by}' if by else ''}"
                for key, by in lacks.items()
                if bool(by) is owned
            ]
            if needs:
                steps.append(f"{step}: {', '.join(needs)}")
        said = "; ".join(did + steps) or f"ok: {path} holds what a {agent} coordinator needs"
        found[agent] = not steps, said
    return found
