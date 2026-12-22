"""Steward's own git common directory for a repository (`own_common`), which holds no config a lane may
write, and the gits that run against it: in the source checkout (`source_git`) and in a lane's tree
(`lane_git`, with the revisions of its work, `unpushed`); the repository it is made for (`repository`,
`common_dir`); and the owner's settings as git resolves them, none from a file a lane may write
(`settings`, `lane_written`)."""

from __future__ import annotations

import os
import re
import shutil
import tempfile
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path

from steward import dispatch, gitrun, linkcheck, safefiles, samefile
from steward.project import ProjectError, registered
from steward.refusals import Marked, Refusal, Refused, Written, parts

# What of the shared repository's config steward's own common directory (`own_common`) copies, by value: its
# format and extensions, which say how to read its objects and refs, from that file alone, as git's format
# check reads them; and, as the owner's git in the source checkout resolves them there, each file it includes
# too (`settings`), the settings that change only how a tree's files compare with its index (`COMPARED`),
# which git writes at clone for the filesystem or the owner sets, so steward's git sees a lane's tree as the
# lane's own git does. None names a program, a path, a URL or a file to include. As `git config
# --get-regexp` matches them: lowercase.
COPIED = r"^(core\.repositoryformatversion|extensions\..+)$"
COMPARED = r"^core\.(filemode|symlinks|ignorecase|precomposeunicode|autocrlf|eol|checkstat|trustctime)$"
# The keys git follows an include by, which every read of the owner's settings (`settings`) lists too, so a
# file git followed shows where it sets only another include.
INCLUDES = r"^include\.path$|^includeif\..+\.path$"


def common_dir(source: Path) -> Path:
    """The git common directory of the checkout `source`: its `.git`, or the directory a `.git` file names
    (`--separate-git-dir`). Read by a git that runs nothing (`gitrun.git`) and reads the repository's config
    and each file it includes, as only the reads of the owner's settings do besides (`settings`), and never
    through a link a lane made (`linkcheck.planted`). A checkout with no repository refuses, named
    (`repository`)."""
    repository(source)
    if cause := linkcheck.planted(source):
        raise Refusal(*cause)
    return Path(
        gitrun.git(
            "rev-parse", "--path-format=absolute", "--git-common-dir", cwd=source, errors="surrogateescape"
        )
    )


def repository(checkout: Path) -> None:
    """Refuses, naming it and the remedy, a checkout with no `.git`: git there reads no repository, or that of
    a directory above it; one not here at all names `steward init`, which clones it. A `.git` steward cannot
    look up, as in a checkout it cannot search, may be there, so it refuses with its cause instead."""
    try:
        os.lstat(checkout / ".git")
    except FileNotFoundError:
        if not os.path.lexists(checkout):  # a `[[repos]]` one this machine has yet to clone (#573)
            # Only the checkout is at hand here, not its project's root, so the step names no root
            raise Refused(
                f"{checkout} is not cloned here; run `steward init` at the project root, which clones it"
            ) from None
        raise Refused(
            f"{checkout} has no .git, so it is no checkout of a git repository; replace it with a clone of "
            "its repository"
        ) from None
    except OSError as error:
        raise Refused(f"{checkout / '.git'} cannot be read as git reads it ({error.strerror})") from None


def own_common(source: Path) -> Path:
    """Steward's own git common directory for the repository of the checkout `source` (`<root>/src/<name>`):
    `<root>/local/git/<name>`, outside every lane's sandbox, made once. Its config is steward's, what the
    repository's says of how to read it and how a tree's files compare copied by value (`COPIED`, not
    `worktreeConfig`, which reads a `config.worktree` a lane may write), a key set without a value as true:
    the compare settings as the owner's git in `source` resolves that config, each file it includes followed
    (`settings`, #429), once for every tree, so an include there by a condition, which may hold for some trees
    and not others, of a file that sets them refuses, named; a later change of the owner's applies once
    steward makes the directory again (`linkcheck.planted`'s remedy). All else git reads there links to the
    shared one (`linkcheck.LINKED`). So a git run against it reads no other config a lane may write, no file
    such config includes (`includeIf` too) and no `info/attributes`, while the owner's LFS filter,
    credential helper and ssh still apply (#132). The owner's global and system config applies, each
    `includeIf` of theirs matching as in the repository, save `"hasconfig:remote.*.url:"`, which git before
    2.36 never matches, and git 2.36 or newer matches on the remote URLs that config sets and, on a call that
    may reach origin, the URL steward asks origin by (`gitfetch.origin_url`), never one the repository's
    config sets."""
    own = source.parent.parent / "local" / "git" / source.name
    if own.is_dir():
        return own
    common = common_dir(source)
    shared = Written(str(common / "config"))  # read from the `.git`, as `linkcheck.planted` names it
    copied = ("config", "--file", shared, "-z", "--get-regexp", COPIED)
    found = gitrun.git(*copied, cwd=Path("/"), errors="surrogateescape")  # copied byte for byte
    root = source.parent.parent
    resolved = settings(root, source, f"{COMPARED}|{INCLUDES}", "--local", "--includes")
    for key, value, file in resolved:
        if not key.startswith("includeif."):
            continue
        # What it may include, matched here or not, by its path as git takes it: one that starts with ~ or
        # %(prefix)/ expanded by git, as `--type=path` expands it alike, any other as it is, relative to its
        # file, its bytes kept; one git cannot expand (`~nosuchuser/`) it follows from no tree, failing where
        # it holds
        path = value or ""
        if path.startswith(("~", "%(prefix)/")):
            expand = ("config", "--file", os.devnull, "--type=path", "--default", Written(path))
            path = gitrun.git(
                *expand, "--get", "include.path", cwd=Path("/"), ok=(0, 128), errors="surrogateescape"
            )
            if not path:
                continue
        target = file.parent / path
        # a setting there, or another include by a condition, which git follows only where it holds
        sets = settings(root, Path("/"), f"{COMPARED}|{INCLUDES}", "--includes", "--file", str(target))
        if any(not re.fullmatch(INCLUDES, each) or each.startswith("includeif.") for each, _, _ in sets):
            once = Marked(
                (
                    f"steward copies how git compares a tree of {source.name} once, for every tree, from the "
                    "repository's config and each file it includes, so it follows no include there by a "
                    "condition, which may hold for some trees and not others, of a file that sets how; set "
                    "that in the repository's config itself, or in a file a plain `include.path` names, or "
                    "keep the `includeIf` in your global config, where steward's git matches it for each "
                    "tree as yours does; then run this again",
                )
            )
            once = once.marked("The file", Written(str(file)))
            raise Refusal(*once.marked("The line", Written(f"{key} = {value or ''}")))
    partial = None
    try:
        # made with no link on the way (`safefiles.beneath`); what follows goes by path after the walk,
        # steward's steps as git's (DESIGN §2), and `linkcheck.planted` checks again before the first git
        # through the links
        os.close(safefiles.beneath(safefiles.local_dir(source.parent.parent), own.parent, make=True))
        partial = Path(tempfile.mkdtemp(prefix=f".{source.name}.", dir=own.parent))  # whole, or never `own`
        config = str(partial / "config")
        for key, valued, value in (entry.partition("\n") for entry in found.split("\0") if entry):
            if key != "extensions.worktreeconfig":
                value = Written(value) if valued else "true"
                gitrun.git("config", "--file", config, Written(key), value, cwd=Path("/"))
        for key, value, _ in resolved:
            if re.fullmatch(COMPARED, key):
                setting = "true" if value is None else Written(value)
                gitrun.git("config", "--file", config, Written(key), setting, cwd=Path("/"))
        (partial / "info").mkdir()
        (common / "logs").mkdir(exist_ok=True)  # which git makes only once it needs it, never through a link
        for name in linkcheck.LINKED.split():
            (partial / name).symlink_to(common / name)
        try:
            partial.rename(own)
        except OSError:
            if not own.is_dir():  # else another steward made it first
                raise
    except OSError as error:
        raise Refusal(f"steward's git directory {own} could not be made: ", *parts(error)) from None
    finally:
        if partial is not None:
            shutil.rmtree(partial, ignore_errors=True)
    return own


def source_git(
    source: Path,
    *args: str | tuple[str, ...],
    check: bool = True,
    errors: str = "replace",
    remote: str | None = None,
    writes: Iterable[tuple[str, ...]] = (),
    registrations: bool = False,
    stdin: str = "",
    quiet: bool = False,
    grows: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> str:
    """git in the source checkout `source`, against steward's own common directory for it (`own_common`),
    never through a link a lane made there, nor on the way to a ref of `writes` or its reflog, nor, for a git
    that reads every tree's registration, in one (`linkcheck.planted`); bounded by the growth of `grows`
    (`gitrun.git`)."""
    own = {**(env or {}), "GIT_COMMON_DIR": str(own_common(source))}
    if cause := linkcheck.planted(source, *writes, registrations=registrations):
        raise Refusal(*cause)
    return gitrun.git(
        *args,
        cwd=source,
        check=check,
        env=own,
        errors=errors,
        remote=remote,
        stdin=stdin,
        quiet=quiet,
        grows=grows,
    )


def settings(
    root: Path,
    at: Path,
    pattern: str,
    *how: str,
    kind: str | None = None,
    run: Callable[..., str] | None = None,
) -> list[tuple[str, str | None, Path]]:
    """Each key `pattern` matches, its value (None for a key set without one) as git converts it to `kind`
    (`--type`: `bool-or-str`, `path`), and the file git reads it from, in git's order, as git in `at`, a
    checkout of the project `root` or a submodule of one, reads them `how` (`--file <f>`, one file alone,
    whose includes git never follows; `--local --includes`, the repository's config and each file it
    includes, `own_common`), or as `run` does, a git in a lane's tree (`changes.changed`): the
    owner's settings by git's own resolution, each include and conditional include followed as git follows it
    there, so the last value is the one git takes. The one way steward reads config as the owner (#429).
    Following an include gives no power beyond a direct key: a lane that can write a config could set each
    key there itself. A lane that cannot, as a Codex lane cannot write the repository's config nor the
    owner's own, still writes files where it works (`lane_written`), its tree's `config.worktree` too, and an
    include that leads there would set what it could not: so a key, or an include line, git reads from such a
    file refuses, naming the file and the key, never followed. Read by a git that runs nothing, bounded
    (`gitrun.git`); a key on its command line, as steward's own `-c` (`gitrun.OFF`), none matches."""

    def listed(*query: str) -> list[tuple[str, str, str, str]]:
        shown = ("config", "-z", "--show-origin", *how, *query)
        asked = {"ok": (0, 1), "errors": "surrogateescape"}
        found = (run(*shown, **asked) if run else gitrun.git(*shown, cwd=at, **asked)).split("\0")[:-1]
        # Each entry is its origin (`file:<path>`, relative to `at` for the repository's own config), then
        # the key and, after a newline, its value
        return [
            (origin, *entry.partition("\n")) for origin, entry in zip(found[::2], found[1::2], strict=True)
        ]

    # Include lines apart from a `kind`, which git applies to each line it lists, followed or not: a path of
    # `~user/` that names no user fails `path`, though git never follows an include whose condition fails
    if kind:
        entries = listed(f"--type={kind}", "--get-regexp", pattern) + listed("--get-regexp", INCLUDES)
    else:
        entries = listed("--get-regexp", f"{pattern}|{INCLUDES}")
    # A file an include names may be any project's: the registry is read for that alone, so one steward
    # cannot read refuses a read of a config that holds an include line, followed or not, never one that holds
    # none
    roots = [root]
    if any(re.fullmatch(INCLUDES, key) for _, key, _, _ in entries):
        try:
            roots += registered(os.environ)
        except ProjectError as error:
            unread = Marked(
                (
                    f"the config git reads in {at} holds an include line, whose file steward judges against "
                    "the root of every project registered on this host, and it cannot read the registry; "
                    "correct it, so it "
                    "lists each project's root as `steward init` writes it",
                )
            )
            raise Refusal(*unread.marked("The error", Written(str(error)))) from None
    read = []
    for origin, key, valued, value in entries:
        file = at / origin.removeprefix("file:")
        if origin.startswith("file:") and lane_written(roots, file):
            # Never "move it into your own config": the lane may have written it
            planted = Marked(
                (
                    f"git in {at} reads a setting steward uses from a file a lane may write, which never "
                    "steers steward; unset it in that file, and point no include of yours where a lane "
                    "writes",
                )
            )
            raise Refusal(*planted.marked("The file", Written(str(file))).marked("The setting", Written(key)))
        if re.search(pattern, key):  # not an include line listed for this check alone
            read.append((key, value if valued else None, file))
    return read


def lane_written(roots: Iterable[Path], path: Path) -> bool:
    """Whether a lane that cannot write a git config may write the file `path`, as git names it, or swap it,
    or a directory on its way, for a link once git read it: whether `path` or any directory it names is,
    by its real path and its identity (`samefile.identity`), so no link, nor a name in another case or form
    that a filesystem folds, leads past it, where a Codex lane's sandbox grants it writes
    (`plainargv.launch_args`) below each project root of `roots`, those steward runs lanes of on this host
    (`project.registered`): `state/`, `local/cache`, every lane's tree and a plain lane's temporary directory
    (`local/t`); or, of any git directory, all `lanetree.git_dirs` grants there (`linkcheck.GIT_WRITTEN`). Not
    /tmp nor the TMPDIR it writes too, which every process of the host may write, nor a link of the owner's
    whose target a lane swaps once git read it (DESIGN, known limits)."""
    tops = [
        top
        for project in roots
        for local in (safefiles.local_dir(project),)
        for top in (project / "state", local / "cache", local / "t", dispatch.worktrees_dir(project))
    ]
    keys = [samefile.identity(top) for top in tops]
    for named in (path, *path.parents):
        real = Path(samefile.real(named))
        if any(samefile.identity(up) in keys for up in (real, *real.parents)) or any(
            os.path.isdir(up / "objects")
            and os.path.lexists(up / "HEAD")
            and any(samefile.same(below, up / name) for name in linkcheck.GIT_WRITTEN)
            for below, up in zip((real, *real.parents), real.parents, strict=False)
        ):
            return True
    return False


def lane_git(
    source: Path,
    launch: dict,
    *args: str,
    errors: str = "replace",
    index: str | None = None,
    common: Path | None = None,
    ok: tuple[int, ...] = (0,),
    stdin: str = "",
    quiet: bool = False,
    remote: str | None = None,
    grows: Path | None = None,
) -> str:
    """Run git in the worktree of the lane whose launch record is `launch`, from the coordinator's side: the
    one way every git of steward's in a lane's tree goes, on every backend, save the start's own two, which
    run in the tree it has just made, before any agent ran there (`lanetree.add_worktree`'s checkout and the
    start's `rev-parse --absolute-git-dir`). That git runs as the owner, outside any sandbox, so it never runs
    while a lane's link would lead it out of the tree and the repository (`linkcheck.followed`, #183). The git
    directory is the launch record's, never the one the worktree's `.git` pointer names, and the common
    directory git takes config, objects and the shallow file from is steward's own for the source checkout
    `source` (`own_common`), never the one the git directory's `commondir` names (a live lane may flip either
    at any time), so it reads no config the lane wrote, its own `config.worktree` neither. Refs are another
    matter: git's ref store takes its common directory from the git directory's own `commondir` file, never
    from GIT_COMMON_DIR, so a lane that rewrites or deletes that file makes this git read the shared refs and
    their reflogs, the tip of the branch HEAD names too, from a store it chose; the tree's own refs and
    reflogs, HEAD's among them, still come from the git directory. No caller loses work by it (#335): a forged
    tip shows no more than the lane's own checkout of that commit would, the shared refs it adds to a retire's
    count only count more, a retire's removal refuses a `commondir` that leads elsewhere
    (`linkcheck.followed`), and its count a ref planted in the git directory (`gitdirs.unclean`). As every git
    of steward's, it runs no command and reaches no host the lane's config chose (`gitrun.git`), so an object
    git lacks is never fetched lazily from a promisor remote the lane configured, nor by a command it names; a
    `remote` call fetches what a partial clone lacks from origin at steward's URL instead (`gitrun.git`,
    #144). Once the worktree's directory is gone, git runs in the git directory as its work tree too, for what
    needs none (`update-ref` on its HEAD), whatever is left of the worktree's path. An `index` file steward
    made stands in for the lane's own index, whole in that file: no split index, whose shared part git writes
    into, and reads from, the lane's git directory. A `common` directory steward made, linked to its own,
    stands in for that one. With `grows`, bounded by its growth, not by `gitrun.GIT_WAIT` (`gitrun.git`)."""
    worktree, gitdir = Path(launch["worktree"]), Path(launch["gitdir"])
    if cause := linkcheck.followed(launch):
        raise Refusal(f"the worktree {worktree}: ", *cause)
    tree = worktree if worktree.is_dir() else gitdir  # git dies on a work tree whose parent is gone, too
    pinned = {
        "GIT_DIR": str(gitdir),
        "GIT_COMMON_DIR": str(common or own_common(source)),
        "GIT_WORK_TREE": str(tree),
    }
    if index:
        pinned |= {
            "GIT_INDEX_FILE": index,
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "core.splitIndex",
            "GIT_CONFIG_VALUE_0": "false",
        }
    out = {"errors": errors, "stdin": stdin, "ok": ok, "quiet": quiet}
    return gitrun.git(*args, cwd=tree, env=pinned, remote=remote, grows=grows, **out)


def unpushed(record: dict, tips: Mapping[str, str] | None = None) -> list[str]:
    """The revisions of a lane's work, for `lane_git`, less what the caller counts as a remote's: its HEAD's
    commits that are not on its branch once a lane resumed it (`resumed_by`) and holds it now, which steward
    never deletes, nor, on no branch or while no agent was launched (`launched`), in what its start checked
    out (`checked_out`), as a PR's head or a resume's stopped lane's tip, so only commits made there since
    count. Each is one revision, so they read the same on argv and on `--stdin`. Given `tips`, each ref's tip
    by its name, the branch is its tip there, never its name, so it holds nothing where `tips` has none."""
    held = []
    if record.get("resumed_by"):
        branch = f"refs/heads/{record['branch']}"
        held.append(branch if tips is None else tips.get(branch, ""))
    # An older steward's record has no `checked_out`
    if not (record.get("launched", True) and record.get("branch")) and record.get("checked_out"):
        held.append(record["checked_out"])
    return ["HEAD", *(f"^{revision}" for revision in held if revision)]
