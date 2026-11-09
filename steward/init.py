"""`steward init`: make a directory a project root, or register one that already has a `project.toml`."""

from __future__ import annotations

import argparse
import contextlib
import errno
import itertools
import json
import os
import shlex
import shutil
import stat
import string
import sys
import time
import unicodedata
from collections.abc import Mapping
from pathlib import Path

from steward import config, dispatch, events, log, orca, syncthing, watch
from steward.config import ConfigError
from steward.dispatch import Marked, Written
from steward.project import ProjectError, register, registered, registry_path, utf8

LAYOUT = ("state/log", "state/blobs", "rules")
# An allow-list: the code repos are their own clones, the state syncs by Syncthing and the rest (memory/,
# local/, archive/, drop/) is no config, so the root's repository has none of them.
GITIGNORE = "/*\n!/.gitignore\n!/project.toml\n!/rules/\n"
COMMIT = "steward init"
# The machine's attributes and ignore files, which git reads at their default paths even with no config file.
UNSHARED = ("-c", "core.attributesFile=/dev/null", "-c", "core.excludesFile=/dev/null")
# Where Claude Code reads its managed settings, which hold settings of the machine's administrator.
MANAGED = Path("/Library/Application Support/ClaudeCode" if sys.platform == "darwin" else "/etc/claude-code")
# The folder `link_memory` moves a machine's own notes aside into, by host id and UTC date; doctor finds it.
UNMERGED = "unmerged-{host}-{day}"


def configure(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("dir", nargs="?", help="the project root (default: --project, else the cwd)")
    parser.add_argument(
        "--new",
        action="store_true",
        help="start a project that exists on no other machine yet: write its skeleton project.toml, even in a"
        " Syncthing folder",
    )


def run(args: argparse.Namespace) -> int:
    try:
        root = utf8(Path(args.project))  # as `cli` resolved it
        return init(root, dict(os.environ), new=args.new)
    except (ConfigError, ProjectError, OSError, events.EventError, dispatch.Refused, orca.OrcaError) as error:
        print(log.inert(f"steward init: {log.recordable(*dispatch.parts(error))}"), file=sys.stderr)
        return 1


def init(root: Path, environ: dict[str, str], *, new: bool = False) -> int:
    # One at a time on this host: two inits of one root would each take the other's `.git.partial` for one an
    # init left, and two of any roots would each write the registry without the other's root.
    registry = registry_path(environ)
    cause = "steward cannot take its init lock, so it initialises no project"
    with watch.locked(registry.with_name("init.lock"), top=registry.parent, cause=cause):
        return _init(root, environ, new)


def _init(root: Path, environ: dict[str, str], new: bool) -> int:
    registered(environ)  # a registry it cannot read refuses the init before anything is written
    # A project root holds no code (decision 22): its code lives in src/<repo> checkouts, and its own
    # repository is the local one below, never a code checkout around it or in it.
    for directory in root.parents:
        if (directory / ".git").exists():
            raise ProjectError(f"{root} is inside the git working tree at {directory}")
    if (root / ".git").exists() and not made_by_steward(root):
        raise ProjectError(f"{root} is a git working tree with no `{COMMIT}` commit git can read")
    toml = root / "project.toml"
    if toml.exists() and new:
        raise ProjectError(
            f"{root} has a project.toml already, so it is no new project; run `steward init {quoted(root)}`"
        )
    if not toml.exists():
        # Only `--new` writes one under ~/Projects or in a Syncthing folder: a second machine waits for the
        # one that syncs in, with steward's block of ~/Projects/.stignore written before it accepts the
        # share, as Syncthing never syncs that file (#471). Each refusal of the root's sync comes first.
        projects = syncthing.projects(environ)
        plan = syncthing.planned(projects, root, new=True) if events.within(root, projects) else None
        if not new and (plan or syncthing.synced(root)):
            if plan:
                _blocked(projects, *plan[1:])
            raise ProjectError(
                f"{root} has no project.toml yet; wait for the first sync instead of writing a second one,"
                f" or, for a project on no other machine yet, run `steward init --new {quoted(root)}`"
            )
        root.mkdir(parents=True, exist_ok=True)
        with toml.open("x", encoding="utf-8") as file:
            file.write(config.skeleton())
        print(log.inert(f"created: {toml}"))
    # Every directory steward writes to, on a new root and on one that synced in, where nothing is: a link
    # there, `rules` one to shared rules too, is left as it is, and one on the way refuses (#208, #227).
    made = [path for path in LAYOUT if not os.path.lexists(root / path)]
    for path in made:
        os.close(events.beneath(root, root / path, make=True))
    if made:
        print(log.inert(f"created: {', '.join(f'{root / path}/' for path in made)}"))
    try:  # the owner's own folder for files between machines; one there already is left as it is
        (root / "drop").mkdir(mode=0o700)
        print(log.inert(f"created: {root / 'drop'}/"))
    except FileExistsError:
        pass
    project = config.load(root)
    _synced(root, environ)  # before `_repository`, whose `.git.partial` the block excludes
    _repository(root)
    if register(root, environ):
        print(log.inert(f"registered: {root}"))
    else:
        print(log.inert(f"ok: {root} is registered"))
    events.host_id(root, environ, create=True)  # made here, with the old one beside the registry if any
    link_memory(root, environ)
    for warning in memory_overrides(root, environ):
        print(log.inert(f"WARN: {warning}"))
    for guarded, said in guard_root(root):
        print(log.inert(said if guarded else f"WARN: {said}"))
    # Wherever Orca runs, the root is the coordinator's Orca project and each clone a lane-source Orca repo,
    # which only the coordinator registers, from its Orca terminal at the root (#124).
    at, why = orca.coordinator(environ)
    if at is None or not events.same(at, root):
        if orca.cli(environ):  # Orca may run here
            if at is not None:  # the root ORCA_WORKTREE_ID names
                why = ("this is the Orca terminal of ", Written(str(at)))
            said = Marked((f"not registered in Orca: {root}; run `steward init` in an Orca terminal there",))
            print(log.inert(log.recordable(*said.marked("Why", *why))))
    elif orca.probe(environ) is not None:
        for path in (root, *clones(project)):
            outcome = orca.ensure_repo(environ, root, path, show=True)
            said = {
                "added": f"registered in Orca: {path}",
                "shown": f"set to show its lane worktrees in Orca: {path}",
            }.get(outcome, f"ok: {path} is in Orca")
            print(log.inert(said))
    return 0


def _synced(root: Path, environ: Mapping[str, str]) -> None:
    """Steward's part of the root's sync (DESIGN §6.3), for a root under ~/Projects: every other project there
    registered, and steward's block of `~/Projects/.stignore` written anew where it differs
    (`syncthing.planned`), before any share, then ~/Projects made a Syncthing folder of its own where it is
    none and the root then syncs correctly (`syncthing.share`), against the file as written. A root elsewhere
    is synced by nothing of steward's, as doctor's `sync` line says."""
    projects = syncthing.projects(environ)
    if not events.within(root, projects):
        return
    roots, kept, text = syncthing.planned(projects, root)
    for found in roots:
        if not events.same(found, root) and register(found, environ):
            print(log.inert(f"registered: {found}"))
    _blocked(projects, kept, text)
    print(log.inert(log.recordable(*syncthing.share(projects, root, (roots, text, text), environ))))


def _blocked(projects: Path, kept: bytes, text: bytes) -> None:
    """Write `projects/.stignore` as `text`, with steward's block anew (`syncthing.planned`), unless it holds
    that already (`kept`), and say which."""
    path = projects / ".stignore"
    if kept == text:
        print(log.inert(f"ok: steward's block of {path} is as steward writes it"))
    else:
        events.replace(path, text, top=projects)
        print(log.inert(f"written: steward's block of {path}"))


def clones(project: config.Config) -> list[Path]:
    """The `src/<repo>` clones of the project's repos on this machine, the sources of lane worktrees."""
    sources = [project.root / "src" / repo.name for repo in project.repos]
    return [source for source in sources if (source / ".git").exists()]


def made_by_steward(root: Path) -> bool:
    """Whether the root's repository is the one `_repository` makes: its history starts at steward's own
    commit, never at a code checkout's or, with no commit at all, at a repository someone else began. A
    history git cannot read (a missing object, a damaged or unreadable .git) is not steward's either."""
    try:
        roots = root_git(root, "log", "--max-parents=0", "--format=%s", "HEAD", "--")
    except dispatch.Refused:
        return False
    return set(roots.splitlines()) == {COMMIT}


def root_git(root: Path, *args: str, check: bool = True, errors: str = "replace") -> str:
    """git on the project root, depending only on the root's own .git: no `GIT_*` variable of the machine's,
    no system or global config file, and none of the machine's attributes or ignore file (`_repository`
    also turns off git's template). So no setting of the user's (a `GIT_DIR`, an author, an output encoding,
    a remote, a hook, an ignore pattern) changes what init makes there or what init and doctor read."""
    env = {"GIT_CONFIG_SYSTEM": os.devnull, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_ATTR_NOSYSTEM": "1"}
    return dispatch.git(*UNSHARED, *args, cwd=root, check=check, env=env, errors=errors)


def _repository(root: Path) -> None:
    """Make the root a local git repository with a first commit, so Orca has a HEAD to host the coordinator
    in (decision 22). It tracks only project.toml and rules/, gets no remote, and a root with a commit is
    left as it is. It is built in a scratch git dir that becomes .git only once it has its commit, so an init
    that stops part way leaves no .git a rerun would refuse, and the rerun starts it again. The commit is
    steward's own: no identity, signing key or hook on this machine applies to it, since the root holds no
    code for a hook to check and a hook that refuses would leave the root without its repository."""
    if (root / ".git").exists():  # init accepted it, so it is one steward made
        return
    partial = root / syncthing.ROOT_STAGING
    if partial.is_dir() and not partial.is_symlink():  # left by an init that stopped part way
        shutil.rmtree(partial)
    try:  # so a link or FIFO a lane planted at its name refuses the init, never leads git (#208)
        partial.mkdir()
    except FileExistsError:
        raise ProjectError(
            f"{partial} is a link or another file init did not make: remove it, then init again"
        ) from None
    try:  # created new, so never through a link a lane planted (#208); a synced root may have one already
        with (root / ".gitignore").open("x", encoding="utf-8") as file:
            file.write(GITIGNORE)
    except FileExistsError:
        pass
    # git add reads the ignore and attributes files of each directory it walks, and the files of a repository
    # inside one, without O_NONBLOCK: a FIFO a lane planted at one would hang it, and a link lead it (#208).
    # It adds a link under rules/ as a link, so neither walks the directory one names: a clone of shared
    # rules, which main added as a repository, inits once it is linked there instead.
    rules = [] if (root / "rules").is_symlink() else dispatch.walk(root / "rules")
    for directory in [root, *(Path(top) for top, _, _ in rules)]:
        if directory != root and os.path.lexists(directory / ".git"):  # of any kind, a link to nothing too
            raise ProjectError(
                f"{directory} is a git repository, which init's git add would read: move it out of the root"
                f" and make {directory} a link to it, then init again"
            )
        for entry in (directory / ".gitignore", directory / ".gitattributes"):
            if os.path.lexists(entry) and not stat.S_ISREG(entry.lstat().st_mode):
                raise ProjectError(
                    f"{entry} is not a regular file, which init's git add would read: make it one or remove"
                    " it, then init again"
                )
    tracked = [name for name in ("project.toml", "rules", ".gitignore") if (root / name).exists()]
    pinned = ("--git-dir", str(partial), "--work-tree", str(root))
    own = ("-c", "user.name=steward", "-c", "user.email=steward@localhost")  # root_git leaves git no identity
    # No template: no hooks, config or excludes; and `main`, whatever git's own default is
    root_git(root, *pinned, "init", "--quiet", "--template=", "--initial-branch=main")
    root_git(root, *pinned, "add", "--", *tracked)
    root_git(root, *pinned, *own, "commit", "--quiet", "-m", COMMIT)
    root_git(root, *pinned, "config", "--unset", "core.worktree")  # as .git, it finds its root itself
    partial.rename(root / ".git")
    print(log.inert(f"created: {root / '.git'}, a local repository tracking {', '.join(tracked)}"))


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


def guard_root(root: Path, *, write: bool = True) -> list[tuple[bool, str]]:
    """Each agent's guard against interactive questions at the root (`dispatch.NO_ASK_FILES`), which a
    coordinator session there reads from its working directory: whether it holds, and a line that says so.
    One missing is written, beside what the file holds (`dispatch.guarded`), unless doctor only looks
    (`write`); a file steward cannot read as the agent's stays as it is."""
    said = []
    for agent, (name, _) in dispatch.NO_ASK_FILES.items():
        path = root / name
        try:
            try:
                held = events.contents(path, whose="owner", top=root).decode()
            except FileNotFoundError:
                held = None
            text = dispatch.guarded(agent, held)
        except (OSError, ValueError) as error:  # a link, not UTF-8, JSON or TOML, or of another shape
            said.append(
                (False, f"{path} cannot be read as {agent}'s settings ({error}); add its guard by hand")
            )
        else:
            if text == held:
                said.append(
                    (True, f"ok: {path} keeps the {agent} coordinator from asking the owner interactively")
                )
            elif not write:
                said.append((False, f"{path} lets the {agent} coordinator ask the owner interactively"))
            else:
                events.replace(path, text, top=root)
                done = "wrote" if held is None else "added the guard to"
                said.append(
                    (True, f"{done}: {path}, so the {agent} coordinator asks the owner nothing interactively")
                )
    return said


def claude_memory(root: Path, environ: Mapping[str, str]) -> Path:
    """Where Claude Code keeps the memory of sessions at the root, as Claude Code 2.1.316 computes it: in
    `$CLAUDE_CONFIG_DIR`, else `~/.claude`, at `projects/<slug>/memory`, NFC. The slug is the physical path of
    the session's git root, which for the root is the root itself, with each UTF-16 unit that is not an ASCII
    letter or digit made `-`; past 200 units it is cut there and ends in `-` and the path's 32-bit Java string
    hash, its absolute value in base 36. A lane's session is keyed by its clone's main checkout instead."""
    units = os.fsencode(events.real(root)).decode().encode("utf-16-le")
    codes = [int.from_bytes(units[at : at + 2], "little") for at in range(0, len(units), 2)]
    slug = "".join(chr(code) if chr(code) in string.ascii_letters + string.digits else "-" for code in codes)
    if len(slug) > 200:
        hashed = 0
        for code in codes:
            hashed = (hashed * 31 + code) & 0xFFFFFFFF
        hashed, digits = abs(hashed - (hashed >> 31 << 32)), ""
        while hashed or not digits:
            hashed, digit = divmod(hashed, 36)
            digits = (string.digits + string.ascii_lowercase)[digit] + digits
        slug = f"{slug[:200]}-{digits}"
    config_dir = environ.get("CLAUDE_CONFIG_DIR") or os.path.join(
        environ.get("HOME") or os.path.expanduser("~"), ".claude"
    )
    return Path(unicodedata.normalize("NFC", os.path.join(config_dir, "projects", slug, "memory")))


def memory_overrides(root: Path, environ: Mapping[str, str]) -> list[str]:
    """A warning for each of Claude Code's own overrides (2.1.316) in effect: each moves its memory for the
    root away from `claude_memory`'s path, so the link there shares nothing. Named, never followed, they are
    `autoMemoryDirectory` in any settings file it reads, and three variables a host may set."""
    link = claude_memory(root, environ)
    named = [
        name
        for name, value in [
            ("CLAUDE_COWORK_MEMORY_PATH_OVERRIDE", environ.get("CLAUDE_COWORK_MEMORY_PATH_OVERRIDE")),
            ("CLAUDE_CODE_REMOTE_MEMORY_DIR", environ.get("CLAUDE_CODE_REMOTE_MEMORY_DIR")),
            (
                "CLAUDE_CODE_PROJECT_DIR_NAME with CLAUDE_CONFIG_DIR",
                environ.get("CLAUDE_CONFIG_DIR") and environ.get("CLAUDE_CODE_PROJECT_DIR_NAME"),
            ),
        ]
        if value
    ]
    for settings in [
        MANAGED / "managed-settings.json",
        *sorted((MANAGED / "managed-settings.d").glob("*.json")),
        root / ".claude" / "settings.local.json",
        root / ".claude" / "settings.json",
        # The user's, in the config home: `cowork_settings.json` instead while this variable is true.
        link.parents[2]
        / (
            "cowork_settings.json"
            if environ.get("CLAUDE_CODE_USE_COWORK_PLUGINS", "").strip().lower() in ("1", "true", "yes", "on")
            else "settings.json"
        ),
    ]:
        try:
            if json.loads(settings.read_bytes()).get("autoMemoryDirectory") is not None:
                named.append(f"autoMemoryDirectory in {settings}")
        except (OSError, ValueError, AttributeError):  # missing, unreadable, no JSON object: Claude skips it
            pass
    return [
        f"{name} moves Claude's memory away from {link}, so it is not shared through {root / 'memory'};"
        " unset it to share it"
        for name in named
    ]


def link_memory(root: Path, environ: Mapping[str, str]) -> None:
    """Make Claude's memory path for the root a link to the root's `memory/`, which syncs, so every machine
    with the root recalls the same notes (DESIGN §6.4). A link there already must lead to it. An empty
    directory there, which Claude makes at each session start, is only removed. One with notes moves whole,
    never note by note, as Syncthing may write into `memory/` at any moment: into an empty `memory/` by one
    rename, else intact to `memory/unmerged-<host>-<UTC date>/`, to be merged by hand; across filesystems
    nothing moves. Only the root's path is linked: a lane's session keys its memory by its clone
    (`claude_memory`)."""
    shared, link = root / "memory", claude_memory(root, environ)
    shared.mkdir(exist_ok=True)
    # By identity, so a path that leads there through a link above it never moves a note onto itself.
    if events.same(link, shared):
        print(log.inert(f"ok: {link} leads to {shared}"))
        return
    link.parent.mkdir(parents=True, exist_ok=True)
    while True:  # until the link is made, as a running Claude session may make its directory again meanwhile
        try:
            link.symlink_to(shared, target_is_directory=True)
            break
        except FileExistsError:
            if link.is_symlink():
                raise ProjectError(
                    f"{link} is a link that does not lead to {shared}: move its notes there, then remove it"
                    " and init again"
                ) from None
        with contextlib.suppress(OSError):  # it removes only an empty directory, which holds no notes
            link.rmdir()
            continue
        try:
            os.rename(link, shared)  # replaces only an empty directory
            print(log.inert(f"moved: {link} to {shared}"))
        except OSError as error:
            if error.errno == errno.EXDEV:  # a copy would lose a note Claude writes during it
                raise ProjectError(
                    f"{link} is on another filesystem than {shared}, so init moves no note: with no Claude"
                    f" session at {root}, copy its notes into {shared}, merging any there, delete it, then"
                    " init again"
                ) from None
            if error.errno not in (errno.ENOTEMPTY, errno.EEXIST):
                raise
            aside = shared / UNMERGED.format(
                host=events.host_id(root, environ, create=True), day=time.strftime("%Y-%m-%d", time.gmtime())
            )
            os.rename(link, aside)
            warning = f"{shared} holds notes, so {link} moved to {aside}: merge its notes, then delete it"
            print(log.inert(f"WARN: {warning}"))
    print(log.inert(f"linked: {link} to {shared}"))
