"""Step 4 of `steward resume`, the code: each `[[repos]]` checkout cloned or fetched, its submodules
initialised and updated but for those the owner keeps, and its setup run (`set_up`); and each virtualenv
that a moved root left, whose scripts no longer run, named (`stale_virtualenvs`)."""

from __future__ import annotations

import functools
import os
import re
import subprocess
from pathlib import Path

from steward import (
    children,
    config,
    filesystem,
    gitfetch,
    gitrun,
    init,
    log,
    move,
    owngit,
    repositories,
    samefile,
)
from steward.refusals import Marked, Refusal, Refused, Written

SETUP_WAIT = 3600  # seconds a repo's `setup` may take, as long as a lane's whole checkout (`dispatch`)
_say = log.say
LOCKED = "steward cannot take its init lock, so it makes no repository here"  # `repositories.locked`


def stale_virtualenvs(root: Path, checkout: Path) -> bool:
    """Step 4, after a move (`move.move_record`) from a path that is not the root itself, whatever is there
    now (nothing, another directory, one above or below the root): each virtualenv in `checkout`, at any
    depth, its top or inside another, made where `checkout` was before the move, as a file in its `bin/`
    names `checkout`'s old path or one under it (a script's `#!` line, pip's `#!/bin/sh` trampoline for a long
    path or one with a space, the `VIRTUAL_ENV` of `activate`), none of whose scripts runs here (#626), named
    by a `todo:` line that gives no command; whether there is one. Resume changes none of them (#631). Never
    one a link below the root leads to."""
    if (old := move.move_record(root)) is None or samefile.same(old, root):  # else its scripts run here still
        return False
    # Where `checkout` was, as a whole path: never `/p/src/app` in `/home/u/p/src/app`, a root that moved
    # there from `/p`, nor `<old>` in the root's own paths, where `old` is above or below the root
    was = os.fsencode(old / checkout.relative_to(root))
    if len(was) >= samefile.PATH_MAX:  # the system opens none that long: no virtualenv was made there (#853)
        return False
    named = re.compile(rb"(?<![^\s!\"'=])" + re.escape(was) + rb"(?![^/\s\"')])")

    def made(env: Path) -> bool:
        for script in env.glob("bin/*"):
            if script.is_file():
                with script.open("rb") as file:
                    if named.search(file.read(4096)):
                        return True
        return False

    found = []
    # else a link
    if samefile.real(checkout) == os.path.join(samefile.real(root), checkout.relative_to(root)):
        for top, dirs, files in filesystem.walk(checkout):  # enters no link, by a stack, so no depth raises
            if "pyvenv.cfg" in files and made(Path(top)):
                found.append(top)
            dirs[:] = [name for name in dirs if name != ".git"]
    for env in sorted(found):
        _say(
            f"todo: {init.quoted(Path(env))}, a virtualenv made under {old}, where the root was, so its "
            "scripts fail here: make it again, with the repo's setup or by hand"
        )
    return bool(found)


def set_up(root: Path, repo: config.Repo, environ: dict[str, str]) -> bool:
    """One `[[repos]]` checkout, cloned when it is not here (`repositories.clone`), else, through steward's
    own git directory for it, its default branch fetched into its remote-tracking ref (`gitfetch.fetch`);
    then its submodules initialised and updated but for those the owner keeps as they are (`_submodules`),
    refused first where origin has several URLs, and its `setup` run. Its fetch and submodule updates are
    bounded by the growth of its git directory, which holds its submodules' (`modules/`), and each repository
    either makes is whole, as the owner's git needs it (`gitrun.git`'s `grows`). False where it skipped the
    setup, as the checkout holds a virtualenv made under the path the root moved from
    (`stale_virtualenvs`), whose scripts would end it with a bare exit 127 (#626)."""
    with repositories.locked(environ, LOCKED):
        checkout = repositories.clone(root, repo)
    common = owngit.common_dir(checkout)  # a checkout with no .git refuses
    url = gitfetch.origin_url(checkout, repo.slug)
    branch = Written(repo.default_branch)
    refs = (("refs/heads/", branch), ("refs/remotes/origin/", branch))
    gitfetch.fetch(checkout, url, *refs, grows=common)
    # Git resolves a submodule's relative URL against origin's last URL, which of several is no clear choice
    if len(urls := owngit.settings(root, checkout, r"^remote\.origin\.url$")) > 1:
        raise Refused(
            f"origin has {len(urls)} URLs in the config git reads in {checkout}, so which one a submodule's "
            f"relative URL resolves against is ambiguous; keep one, `git -C {checkout} config --show-origin "
            "--get-all remote.origin.url` naming the file of each"
        )
    _submodules(root, checkout, common)
    stale = stale_virtualenvs(root, checkout)
    if not repo.setup:
        return True
    if stale:
        _say(
            f"setup: skipped repo {repo.name}'s in {checkout}, as it may run the scripts of a virtualenv "
            "named above, whose interpreter is gone"
        )
        return False
    try:
        with children.group(["sh", "-c", repo.setup], cwd=checkout, stdin=subprocess.DEVNULL) as child:
            code = child.wait(timeout=SETUP_WAIT)
    except subprocess.TimeoutExpired:  # its group is killed as the block is left
        code = None
    if code != 0:
        ended = f"gave no answer in {SETUP_WAIT} s" if code is None else f"exited {code}"
        failed = Marked((f"repo {repo.name}'s setup {ended} in {checkout}; correct what it said above",))
        raise Refusal(*failed.marked("Its setup", Written(repo.setup)))
    _say(f"setup: ran repo {repo.name}'s in {checkout}")
    return True


def _submodules(root: Path, checkout: Path, common: Path) -> None:
    """The submodules of the checkout `checkout`, of the project `root`, whose git directory is `common`: each
    initialised and checked out at the commit it records by the owner's own git there, which registers it in
    their config as their own `git submodule update --init` does, by their settings (a fork's url, a
    `submodule.active` pathspec, an include, the remote a relative URL resolves against, whatever its name),
    with no remote URL of steward's, bounded by the growth of `common`; then each of theirs the same way, as
    git's `--recursive` goes; but for each the owner keeps as it is, which resume leaves alone and names, with
    why, as git's init would turn one they turned off on again. By the owner's settings, as their git in
    `checkout` reads them (`owngit.settings`): one they turned off (`submodule.<name>.active` false, or
    `submodule.active` set and not matching it), and one whose update mode, as git's update takes it (their
    `submodule.<name>.update`, else the `.gitmodules` one), is anything but checkout, but for merge or rebase
    on one not yet checked out, which git checks out (`none` keeps it; resume runs no rebase, merge or command
    of theirs), named by the key, its value and the file git reads it from, with no word of who wrote it,
    which git does not record. By its state (`_kept`): one whose HEAD is on a branch, or holds the owner's
    work."""
    git = functools.partial(gitrun.git, cwd=checkout)
    gitmodules = str(checkout / ".gitmodules")  # one file alone, as git never follows its includes
    found = owngit.settings(root, Path("/"), r"^submodule\..+\.(path|update)$", "--file", gitmodules)
    declared = {key: (value or "", where) for key, value, where in found}
    names = {
        path: key.removeprefix("submodule.").removesuffix(".path")
        for key, (path, _) in declared.items()
        if key.endswith(".path")
    }
    literal = [(":(literal)", Written(path)) for path in names]
    staged = git("ls-files", "--stage", "-z", "--", *literal, errors="surrogateescape") if literal else ""
    recorded = {}
    for entry in filter(None, staged.split("\0")):
        meta, _, path = entry.partition("\t")
        mode, sha, _ = meta.split(" ")
        if mode == "160000":  # a gitlink, which git checks out
            recorded[path] = sha
    bools = owngit.settings(root, checkout, r"^submodule\..+\.active$", kind="bool-or-str")
    active = {key: value for key, value, *_ in bools}
    updates = owngit.settings(root, checkout, r"^submodule\..+\.update$")
    modes = {key: (value or "", where) for key, value, where in updates}
    specs = [Written(spec) for _, spec, *_ in owngit.settings(root, checkout, r"^submodule\.active$") if spec]
    matched = git("ls-files", "-z", "--", *specs, errors="surrogateescape").split("\0") if specs else []
    updated = []
    for path, name in sorted(names.items()):
        if (sha := recorded.get(path)) is None:  # no gitlink there: git checks nothing out
            continue
        sub = checkout / path
        fresh = not os.path.lexists(sub / ".git")  # as git's update tells one it clones
        update = f"submodule.{name}.update"  # git's mode: the owner's key, else the .gitmodules one
        mode, where = modes.get(update) or declared.get(update) or ("checkout", None)
        if active.get(key := f"submodule.{name}.active") == "false":
            why = f"the owner turned it off ({key} is false)"
        elif key not in active and specs and path not in matched:
            why = "the owner's submodule.active does not match it"
        elif mode != "checkout" and not (fresh and mode in ("merge", "rebase")):  # git checks those out
            why = f"{update} is {mode} in {where}"  # what git shows, never a guess at who wrote it
        elif fresh or not (why := _kept(sub, sha)):
            updated.append(path)
            continue
        _say(f"submodules: {sub} is left as it is: {why}")
    if not updated:
        return
    paths = ((":(literal)", Written(path)) for path in updated)
    git("submodule", "update", "--init", "--", *paths, remote=True, grows=common)
    for path in updated:  # each of theirs, by its own git, which reads its own config, the owner's settings
        sub = checkout / path
        if os.path.lexists(sub / ".gitmodules"):
            asked = ("rev-parse", "--path-format=absolute", "--git-common-dir")
            own = gitrun.git(*asked, cwd=sub, errors="surrogateescape")
            _submodules(root, sub, Path(own))


def _kept(sub: Path, sha: str) -> str | None:
    """Why the owner keeps the checked-out submodule `sub` at its HEAD, which an update moves to its recorded
    commit `sha`: its HEAD is on a branch of theirs, named by its full ref less `refs/heads/`, never
    `--short`'s, which reads `heads/<name>` when a tag has the branch's name (as `handoffchecks.branch_of`),
    or holds a commit that neither `sha` nor any remote-tracking branch there holds, their own work; else
    None."""
    if ref := gitrun.git("symbolic-ref", "--quiet", "HEAD", cwd=sub, ok=(0, 1)):
        return f"its HEAD is on the owner's branch {ref.removeprefix('refs/heads/')}"
    head = gitrun.git("rev-parse", "--verify", "--quiet", "HEAD", cwd=sub, ok=(0, 1))
    listed = ("rev-list", "--max-count=1", "--ignore-missing", head, "--not", "--remotes", sha, "--")
    if head and head != sha and gitrun.git(*listed, cwd=sub):
        return f"its HEAD, {head[:12]}, holds commits no remote-tracking branch there has"
    return None
