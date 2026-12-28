"""What `steward handoff` checks before it changes anything (DESIGN §6.6), in its order: every lane settled
and retired, or parked (`_lanes`); every checkout clean and its head on origin (`_code`), the tool's own
among them (`tool_checkout`); the inbox drained and acknowledged (`inbox_drained`); nothing of a lane left
running here (`_resources`); no conflict copy of the vault (`vault_unconflicted`); then the sync's
(`handoffsync.syncing`), or, for a root that stays on this machine, the move's (`move`). First of all, what
those checks read can be looked at (`readable`). With `--park`, the checks run around the park (`checked`)."""

from __future__ import annotations

import functools
import os
import stat
from pathlib import Path

from steward import (
    cache,
    config,
    dispatch,
    eventread,
    filesystem,
    gitfetch,
    gitrun,
    handoffpark,
    handoffsync,
    inbox,
    inboxlog,
    lanerecord,
    log,
    move,
    orca,
    orcaterminals,
    owngit,
    plainspawn,
    safefiles,
    samefile,
    syncplan,
    syncrules,
)
from steward.orca import said
from steward.park import unrecorded
from steward.project import remote_slug
from steward.refusals import Marked, Refusal, Refused, Written, parts

_say = log.say


def checked(
    root: Path, project: config.Config, to: str | None, park: bool, environ: dict[str, str], staying: bool
) -> tuple[dict[str, str], dict[str, str]]:
    """Every check, in DESIGN §6.6's order, before anything changes: each refuses at once, naming what fails
    and the remedy; returns what `handoffsync.syncing` does. To `park`, every check passes first, over every
    lane but those to park, each live lane of this host's, whose own checks `handoffpark.live_lanes` makes,
    and each an earlier run told to park; only then does the park act (`handoffpark.park_lanes`), the one step
    that changes anything before handoff's own, and every check runs again, over every lane, on what it
    changed: the parked lanes' own states, and the done reports they sent."""
    if not park:
        return _checks(root, project, to, environ, set(), staying)
    live = handoffpark.live_lanes(root, environ)
    # Each an earlier run told to park and did not park yet: not retired, or retired by a park cut off before
    # its `lane.retired` or its `lane.parked`, which `handoffpark.park_lanes` records (`park.unrecorded`)
    told = {
        lane
        for lane, launch in lanerecord.records(root).items()
        if launch.get("parking") and (not launch.get("retired") or unrecorded(root, lane, launch))
    }
    _checks(root, project, to, environ, {*live, *told}, staying)
    handoffpark.park_lanes(root, live, environ)
    return _checks(root, project, to, environ, set(), staying)


def _checks(
    root: Path,
    project: config.Config,
    to: str | None,
    environ: dict[str, str],
    parking: set[str],
    staying: bool,
) -> tuple[dict[str, str], dict[str, str]]:
    """Every check, in DESIGN §6.6's order, of every lane but those `parking`; but the sync's, when the
    project is `staying` on this machine, as nothing need reach another: then only that no line of
    `.stignore` keeps files of the root here by its old path alone (`move.stranded`), and that
    Syncthing can be paused for the move (`move.pause`)."""
    _lanes(root, parking)
    _code(root, project)
    inbox_drained(root)
    _resources(root, environ, parking)
    vault_unconflicted(root)
    if not staying:
        return handoffsync.syncing(root, project, to, environ)
    move.stranded(root, {repo.name for repo in project.repos}, environ)
    move.pause(root, environ, check=True)
    return {}, {}


def readable(root: Path) -> None:
    """What the helpers handoff relies on read as absent when steward cannot look at it (#421) can be listed
    or opened: the log's host directories (`eventread.host_dirs`), and this host's launch records
    (`lanerecord.records`), each one, and the Runs kept (`inbox.kept`), which `shapes.stored` reads through
    each directory from `local/` on, each opened for reading; `local/monitors/` is listed by
    `handoff._stop_watchers`, before anything changes. Else refused, naming the path and its cause."""
    records = lanerecord.state_dir(root)
    names_in(eventread.log_dir(root))
    names_in(safefiles.local_dir(root))
    launches = [records / name for name in names_in(records) if name.endswith(".launch.json")]
    for path in [*launches, cache.monitors_dir(root) / inbox.KEPT]:
        try:
            os.close(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK))
        except OSError as error:
            filesystem.unlooked(error)


def names_in(directory: Path) -> list[str]:
    """The names in `directory`, none when it is not there; one steward cannot list refuses
    (`filesystem.unlooked`)."""
    try:
        return os.listdir(directory)
    except OSError as error:
        filesystem.unlooked(error)
        return []


def _lanes(root: Path, parking: set[str]) -> None:
    """Every lane but those `parking` is settled and retired, or parked: in the log, and on this host's launch
    records."""
    connection = cache.refresh(root)
    try:
        rows = connection.execute("SELECT id, status FROM lanes WHERE status NOT IN ('retired', 'parked')")
        unretired = {row["id"]: row["status"] for row in rows if row["id"] not in parking}
    finally:
        connection.close()
    for lane, launch in lanerecord.records(root).items():
        if not launch.get("retired") and lane not in parking:
            unretired.setdefault(lane, "not retired on this host")
    if unretired:
        named = ", ".join(f"{lane} ({status})" for lane, status in sorted(unretired.items()))
        step = (
            "lanes are not retired; let each settle, process its worker_done and retire it with `steward "
            "lane retire <lane>`, then hand off"
        )
        raise Refusal(*Marked((step,)).marked("The lanes", Written(named)))
    _say("lanes: every lane is settled and retired, or parked")


def _code(root: Path, project: config.Config) -> None:
    """Every `[[repos]]` checkout cloned here, and the tool's own, is clean, and origin holds its HEAD now:
    HEAD is in the history of a branch `git ls-remote` reads on origin, never of a remote-tracking ref, which
    a branch deleted or moved on origin since the last fetch leaves behind. A checkout whose origin cannot be
    asked refuses."""
    # Each, the tool's own too, is read through steward's own git directory for it (`source_git`), as a lane
    # may write the config of the repository it shares, and asked of GitHub at its slug's URL (`origin_url`)
    checkouts = [(root / "src" / repo.name, repo.slug) for repo in project.repos]
    if not any(samefile.same(dispatch.CHECKOUT, path) for path, _ in checkouts):
        owngit.repository(dispatch.CHECKOUT)  # an archive copy refuses so, before where it is
        checkouts.append(tool_checkout())
    for path, slug in checkouts:
        if not filesystem.probe(stat.S_ISDIR, path):  # not cloned here: nothing here to lose
            continue
        owngit.common_dir(path)  # first: a checkout with no repository refuses, named
        git = functools.partial(owngit.source_git, path, registrations=True)
        try:  # git reads a directory it cannot open as one holding nothing, and only warns
            changed = git("status", "--porcelain", "-z", "--untracked-files=normal", quiet=True)
        except gitrun.Warned as warned:
            unseen = f"git cannot see all of {path}, so it may hide changes there"
            step = Marked((f"{unseen}; make it readable by you, then hand off",))
            raise Refusal(*step.marked("Git said", warned.args[-1])) from None
        if changed:
            raise Refused(f"{path} has changes git has not committed; commit and push them, then hand off")
        # Git reads a branch it cannot open as one with no commit yet, so a HEAD with none refuses too
        if not git("rev-parse", "--verify", "--quiet", "HEAD", check=False):
            raise Refused(
                f"the HEAD of {path} names no commit git can read: HEAD's ref cannot be read, which may be a "
                "mode or permission problem; make the ref readable by you, or, if the repository has no "
                "commit yet, make one and push it, then hand off"
            )
        try:
            url = gitfetch.origin_url(path, slug)
            listed = git("ls-remote", url, "refs/heads/*", remote=url)
            # Of HEAD's history, the commits no branch origin has holds: none when one holds HEAD. A tip this
            # checkout lacks holds none of it until it is fetched, with no ref written, as a checkout only
            # behind origin lacks the tip of a branch that holds HEAD now
            # Of the refs whose tail the pattern matches, a glob, the branches alone (`refs/heads/<name>`),
            # never another ref whose name ends in one (`refs/tags/refs/heads/<name>`)
            refs = (line.partition("\t") for line in listed.split("\n"))
            tips = [sha for sha, _, ref in refs if ref.startswith("refs/heads/")]
            unheld = "\n".join(["HEAD", *(f"^{tip}" for tip in tips)])
            held = git("rev-list", "--count", "--ignore-missing", "--stdin", stdin=unheld) == "0"
            if not held and tips:
                git(*gitfetch.FETCH, url, *tips, remote=url)
                held = git("rev-list", "--count", "--stdin", stdin=unheld) == "0"
        except Refusal as error:
            cannot = Marked((f"steward cannot ask origin whether it holds the head of {path}: ",))
            raise Refusal(*cannot.then(*parts(error)).then("; reach origin, then hand off")) from None
        if not held:
            branch = branch_of(path)
            unpushed = Marked((f"no branch on origin holds the head of {path}; push it, then hand off",))
            raise Refusal(*unpushed.marked("Its branch", *([Written(branch)] if branch else [])))
    _say("code: every checkout is clean and origin holds its head")


def branch_of(checkout: Path) -> str:
    """The branch the checkout is on, through steward's own git directory for it, by HEAD's full ref less
    `refs/heads/`, never `--short`'s, which reads `heads/<name>` when a tag has the branch's name; empty when
    HEAD names no branch."""
    head = owngit.source_git(checkout, "symbolic-ref", "--quiet", "HEAD", check=False)
    return head.removeprefix("refs/heads/") if head.startswith("refs/heads/") else ""


def tool_checkout() -> tuple[Path, str]:
    """The tool's own checkout and its slug, which the project it is a repo of names: at
    `<project>/src/<name>`, that project's `[[repos]]` entry `<name>` (DESIGN §6.6 step 2), or, where none
    lists it, a clone of steward's own repository (#902); the project's root is one `install` knows
    (`syncplan.tool_root`). Refused anywhere else, as then only the checkout's own config names its origin,
    and a lane may write that (#122, #128), so it can name that one alone."""
    tool, top = dispatch.CHECKOUT, dispatch.CHECKOUT.parent.parent
    found = tool.parent.name == "src" and filesystem.probe(stat.S_ISREG, top / "project.toml")
    known = syncplan.tool_root(syncrules.projects(os.environ))
    listed = config.load(top).repos if known and found else ()
    if slug := next((repo.slug for repo in listed if repo.name == tool.name), None):
        return tool, slug
    if known and remote_slug(tool) == gitfetch.STEWARD:
        return tool, gitfetch.STEWARD
    raise Refused(
        f"{tool}, the tool's own checkout, is no `[[repos]]` entry of a project, so only its own config, "
        "which a lane may write, names its origin; keep it at <project>/src/<name>, listed as that project's "
        "`[[repos]]` entry <name>"
    )


def inbox_drained(root: Path) -> None:
    """Every entry is delivered and every delivery acknowledged, and no Orca Run may hold an unpulled one."""
    drain = "drain it with `steward inbox drain`, process each delivery and acknowledge it with `--ack`"
    if kept := inbox.kept(root):
        runs = Marked((f"the inbox: kept Orca Runs may hold messages; {drain}",))
        raise Refusal(*runs.marked("The Runs", Written(", ".join(sorted(kept)))))
    connection = cache.refresh(root)
    try:
        pending = [data["id"] for data, _ in inboxlog.deliveries(root, connection, pending=True)]
    finally:
        connection.close()
    if fresh := len(inboxlog.fresh(root)):
        raise Refused(f"the inbox: {fresh} entries are not delivered yet; {drain}")
    if pending:
        raise Refused(f"the inbox: deliveries not acknowledged: {', '.join(pending)}; {drain}")


def _resources(root: Path, environ: dict[str, str], parking: set[str]) -> None:
    """Nothing steward records of a lane but those `parking` still runs on this host: a plain lane's
    supervisor, an Orca lane's terminal, which one `terminal list` shows, however many lanes are on record, a
    parked one's too; and no parked lane's worktree is there (DESIGN §6.6)."""
    records = {lane: launch for lane, launch in lanerecord.records(root).items() if lane not in parking}
    for lane, launch in records.items():
        if launch["backend"] == "plain" and plainspawn.running(launch):
            pid = (launch.get("supervisor") or {}).get("pid")
            raise Refused(f"lane {lane}'s supervisor (pid {pid}) still runs; end it, then hand off")
    terminals = {
        lane: terminal
        for lane, launch in records.items()
        if launch["backend"] == "orca" and (terminal := launch.get("terminal"))
    }
    for lane, launch in records.items():  # each tree a park removed, once it was clean and pushed
        if (
            launch.get("parked")
            and launch.get("worktree")
            and filesystem.probe(bool, Path(launch["worktree"]), follow=False)
        ):
            raise Refused(
                f"lane {lane} is parked, but its worktree {launch['worktree']} is there again, which steward "
                "does not check; push what it holds to the lane's branch, then remove it and hand off"
            )
    if terminals:
        try:
            live = orcaterminals.terminals(environ)
        except orca.OrcaError as error:
            cannot = Marked(("steward cannot tell whether an Orca lane's terminal still runs: ",))
            remedy = "; hand off at the coordinator's terminal while Orca runs"
            raise Refusal(*cannot.then(*said(error)).then(remedy)) from None
        for lane, terminal in sorted(terminals.items()):
            if terminal in live:
                kept = Marked((f"lane {lane}'s Orca terminal still runs; close it, then hand off",))
                raise Refusal(*kept.marked("The terminal", Written(terminal)))
    _say("local resources: no lane's process or terminal runs here")


def vault_unconflicted(root: Path) -> None:
    """No Syncthing conflict copy of the agent vault exists (§6.5, one writer)."""
    vault = root / "vault" / "agents.kdbx"
    if copies := sorted(name for name in names_in(vault.parent) if syncrules.original(name) == vault.name):
        step = (
            "a Syncthing conflict copy of the vault is there; merge it at your own terminal with "
            f"`keepassxc-cli merge {vault} <the copy>`, adding `-k <key file>` if the vault still needs its "
            "key file (local/keys/agents.keyx) and `--key-file-from <key file>` if the copy does, and "
            "archive the copy"
        )
        raise Refusal(*Marked((step,)).marked("The copy", Written(str(vault.parent / copies[0]))))
