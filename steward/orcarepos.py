"""Repos and their worktrees in Orca: the project root and its clones, each registered and named under one
heading, and the lane worktrees steward makes with git under the root, which Orca discovers, shows by what
they work on and removes."""

from __future__ import annotations

import contextlib
import json
import os
import socket
import sys
import time
from collections.abc import Mapping
from pathlib import Path

from steward import orca, safefiles, samefile, shapes

SCAN_TTL = 30.0  # seconds Orca keeps a repo's worktree scan before it looks for new worktrees again
# How the name of a project's coordinators ends (`_share_heading`): no GitHub repo's name holds a space
COORDINATOR = " coordinator"


def ensure_repo(
    environ: Mapping[str, str], root: Path, path: Path, *, show: bool = False, slug: str | None = None
) -> str:
    """Register the git repository at `path`, the project root or one of its clones, as an Orca repo unless
    Orca has it already. Orca names a repo by its folder alone (`app`), so a clone it still names so, as it
    names one it adds and as it kept steward's earlier ones, is named `<project>/<repo>` (`freightcheck/app`),
    the project by its root's name; a name the owner gave it is kept (#443). Orca hides a repo's worktrees it
    did not make, so a clone this call adds is set to show them, and the lane worktrees steward makes under
    the root appear under it; a clone Orca had keeps the owner's setting unless `show`, which only `steward
    init`, the owner's setup step, passes. The root shares its heading with the project's other machines by
    `slug` (`_share_heading`). Returns `added`; for a clone Orca had, `shown` when this call set
    it to show, `hidden` while it hides; else `ok`. Only `path` is ever added or set, so no other Orca repo
    or project changes."""
    with orca._alone(root, f"it cannot check {path} in Orca"):
        row, held = _held(environ, path)
        added = row is None
        verb = "repo add" if added else "repo list"
        if added:
            row = orca.get(orca.call(environ, "repo", "add", "--path", held), "repo", dict, verb)
        if samefile.same(path, root):
            if slug:
                _share_heading(environ, row, slug)
            return "added" if added else "ok"
        if row.get("externalWorktreeVisibility") == "show":
            outcome = "added" if added else "ok"
        elif not (added or show):
            outcome = "hidden"
        else:
            orca.call(
                environ, "repo", "set", "--repo", f"path:{held}", "--external-worktree-visibility", "show"
            )
            outcome = "added" if added else "shown"
        if row.get("displayName") == Path(held).name:
            # Orca's CLI names a repo only through its project setup, whose id is the repo's and which writes
            # the name onto it (orca-ide 1.4.245). The name is a nicety: a refusal leaves Orca's, and the
            # next check tries again.
            with contextlib.suppress(orca.OrcaError):
                setup, name = orca.get(row, "id", str, verb), f"{root.name}/{path.name}"
                orca.call(environ, "project", "setup-update", "--setup", setup, "--display-name", name)
    return outcome


def _share_heading(environ: Mapping[str, str], root: dict, slug: str) -> None:
    """Give the project root, Orca's row `root`, a GitHub icon whose label names the coordinators of the repo
    `slug`, so that Orca's sidebar shows the roots of every machine under one heading: orca-ide 1.4.305 takes
    a project's id from that label before it makes a random one for a repo without a remote (#592). Orca asks
    GitHub nothing about the name, and the picture is the one Orca gives the clones. An identity or icon of
    the owner's stays, as does one the owner reset (null). A second root of one name on a host, compared as
    Orca does without case, is left apart, as Orca splits that host's heading for two and opens New Workspace
    in the first. It is a nicety: what Orca refuses, or no longer has, leaves its heading as it was, unsaid,
    and the next check tries again."""
    name = slug[: 80 - len(COORDINATOR)] + COORDINATOR  # Orca keeps 80 characters of it
    held = root.get("repoIcon", {"label": COORDINATOR})  # none yet: as one of steward's to renew
    label = (held or {}).get("label") or ""
    identity = root.get("upstream") or root.get("gitRemoteIdentity")
    if identity or label.lower() == name.lower() or not label.endswith(COORDINATOR):
        return
    with contextlib.suppress(orca.OrcaError, OSError, LookupError, TypeError, ValueError):
        rows = orca.get(orca.call(environ, "repo", "list"), "repos", list, "repo list")
        labels = [str((row.get("repoIcon") or {}).get("label")).lower() for row in rows]
        if name.lower() not in labels:
            picture = f"https://github.com/{slug.partition('/')[0]}.png?size=64"
            icon = {"type": "image", "source": "github", "src": picture, "label": name}
            _request(environ, "repo.update", {"repo": f"id:{root['id']}", "updates": {"repoIcon": icon}})


def _request(environ: Mapping[str, str], method: str, params: dict) -> None:
    """Send Orca a request its CLI has no command for, as that CLI sends its own (orca-ide 1.4.305's source):
    one line of JSON, with the token of `orca-runtime.json` in Orca's data directory, to the socket that file
    names. It returns once Orca begins to answer, and the answer is not read. The token goes to no socket in
    a directory another user may write to, as Orca's may be in /tmp."""
    config = Path(environ.get("XDG_CONFIG_HOME") or Path(environ["HOME"], ".config"))
    if sys.platform == "darwin":
        config = Path(environ["HOME"], "Library", "Application Support")
    data = Path(environ.get("ORCA_USER_DATA_PATH") or config / "orca")
    runtime = shapes.parsed(safefiles.contents(data / "orca-runtime.json"))
    endpoint = {way["kind"]: way for way in runtime["transports"]}["unix"]["endpoint"]
    directory = os.stat(os.path.dirname(endpoint))
    if directory.st_uid != os.getuid() or directory.st_mode & 0o022:
        return
    request = {"id": "steward", "authToken": runtime["authToken"], "method": method, "params": params}
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(orca.REACH_TIMEOUT)
        connection.connect(endpoint)
        connection.sendall(json.dumps(request).encode() + b"\n")
        connection.recv(1)


def repos_under(environ: Mapping[str, str], top: Path) -> list[str]:
    """The paths of Orca's repos at `top` or below it, by their text, as a root that moved away is no longer
    there to compare by identity."""
    verb = "repo list"
    rows = orca.get(orca.call(environ, "repo", "list"), "repos", list, verb)
    paths = [orca.get(row, "path", str, f"{verb}: repos[{index}]") for index, row in enumerate(rows)]
    return [path for path in paths if Path(path).is_relative_to(top)]


def _held(environ: Mapping[str, str], path: Path) -> tuple[dict | None, str]:
    """Orca's row of the repo at `path`, by identity (`samefile.same`), and the text that selects it: the
    row's path, which an owner may have added in another case, else `path`'s. Orca's `path:` selector of a
    repo compares text, NFC-normalized, case and all, on Linux and macOS (orca-ide 1.4.245), so the selector
    of a repo steward sends (`repo set`) names it by this one text (#228)."""
    verb = "repo list"
    for index, row in enumerate(orca.get(orca.call(environ, "repo", "list"), "repos", list, verb)):
        if samefile.same(held := orca.get(row, "path", str, f"{verb}: repos[{index}]"), path):
            return row, held
    return None, str(path)


# Worktrees: steward makes each with git under the root, and Orca discovers it.


def await_worktree(environ: Mapping[str, str], path: Path) -> None:
    """Wait until Orca has discovered the worktree at `path`, which `worker-start` refuses until then: Orca
    rescans a repo's worktrees once its scan is SCAN_TTL old (orca-ide 1.4.223)."""
    deadline = time.monotonic() + SCAN_TTL + orca.REACH_TIMEOUT
    while True:
        try:
            orca.call(environ, "worktree", "show", "--worktree", f"path:{path}")
            return
        except orca.OrcaError as error:
            if error.code != orca.NOT_FOUND or time.monotonic() > deadline:
                raise
        time.sleep(1.0)


def label_worktree(environ: Mapping[str, str], record: dict) -> None:
    """Have Orca's sidebar say what the new lane of the launch `record` works on (#612). Orca-ide 1.4.305
    shows a worktree on a branch, until somebody names it, by its linked issue's title, else by the title of
    its branch's PR, which Orca finds itself: so a new branch is linked to its issue and gets no name, and a
    PR's branch gets nothing. One on no branch, a PR reader's, it shows by name alone. It is a nicety: what
    Orca refuses, or does not answer in time, leaves the worktree as it was, unsaid."""
    if record["branch"] is None:
        label = ["--pr", str(record["pr"]), "--display-name", f"{record['kind']} PR #{record['pr']}"]
    elif record["pr"] is None and record["issue"] is not None:
        label = ["--issue", str(record["issue"])]
    else:
        return
    with contextlib.suppress(orca.OrcaError):
        worktree = f"path:{record['worktree']}"
        orca.call(environ, "worktree", "set", "--worktree", worktree, *label, timeout=orca.REACH_TIMEOUT)


def remove_worktree(environ: Mapping[str, str], path: Path) -> None:
    """Remove the worktree from Orca and git; OrcaError with code `orca.NOT_FOUND` when Orca has no record of
    it. orca-ide 1.4.269 on waits for the removal, and for a retry of one that failed, and answers once it is
    done, so steward never races it (#118); it answers one it or git refused, or that could not delete a file,
    as an error (`orca.REFUSED`). An answer that Orca still removes the tree (`removing`), as one before
    1.4.269 answers at once, is one steward does not read: what is left deleted meanwhile could make Orca
    prune the repo.
    Orca-ide 1.4.305 keeps the tree when git lists a checkout at its path once its removal ran, or it could
    not ask git (`replacementCheckoutAtPath`, exit 1, its source): OrcaError, so steward deletes none of
    it."""
    result = orca.call(environ, "worktree", "rm", "--worktree", f"path:{path}", "--force")
    if orca.get(result, "removing", bool, "worktree rm", optional=True):
        raise orca.ContractError("worktree rm: Orca still removes it in the background (result.removing)")
    if orca.get(result, "replacementCheckoutAtPath", bool, "worktree rm", optional=True):
        unconfirmed = orca.get(result, "replacementCheckoutUnconfirmed", bool, "worktree rm", optional=True)
        kept = "it could not check with git" if unconfirmed else "git lists a checkout at its path"
        raise orca.OrcaError(f"worktree rm: Orca kept the worktree, as {kept}")
