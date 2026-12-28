"""A lane's agent's temporary directories, which a retire deletes (`agent_tmp`), and the scratchpads of its
sessions beside them (`scratchpads`)."""

from __future__ import annotations

import hashlib
import os
import re
import stat
import sys
from collections.abc import Callable, Mapping
from pathlib import Path

from steward import dispatch, environment, linkcheck, plaintmux, safefiles
from steward.refusals import Marked, Refusal, Written

# A Claude Code session's id, which names its transcript and its directory under its tree's slug
CLAUDE_SESSION = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
# The most bytes of a lane's own folder (`own_tmp`) that is its commands' temporary directory, so the longest
# socket path found under one fits plaintmux.SOCKET_MOST. The socket makers, each with the bytes it binds past
# the directory: Chromium's ProcessSingleton (Playwright's and Puppeteer's full Chromium, which aborts on a
# longer path), `/org.chromium.Chromium.XXXXXX/SingletonSocket`, 45; Claude Code 2.1.316's sandbox,
# `/claude-socks-<16 hex>.sock`, 35; Python's multiprocessing, `/pymp-XXXXXXXX/listener-XXXXXXXX`, 32. tmux
# and ssh-agent bind elsewhere (`plaintmux.server`, `~/.ssh/agent/`).
TMP_MOST = plaintmux.SOCKET_MOST - 45


def agent_tmp(launch: Mapping, environ: Mapping[str, str]) -> list[Path]:
    """The lane's agent's temporary directories, which a retire deletes: those its launch record names
    (`tmp`); else Claude Code's own for the tree, by 2.1.316's rule (DESIGN §2, `lane retire`), relative to
    the tree, under each temp root its environment may name, none for Codex, which keeps none, each by its
    backend's rule. A plain lane's agent has the environment its spawn gives it (`plainspawn.spawn`), as
    `environ` holds it, so its root is the one Claude Code takes. An Orca lane's has the Orca app's, but
    for its own folder (`own_env`), which `environ` holds but for what Claude Code's sandbox changed
    (`SANDBOX_RUNTIME`): on macOS, the per-user directory launchd gives every app as `TMPDIR`, by `confstr`,
    which no `TMPDIR` changes; on Linux, under the sandbox, whose `TMPDIR` is its own, each root the agent's
    may be."""
    if launch.get("tmp") is not None:
        return [Path(tmp) for tmp in launch["tmp"]]
    if launch.get("agent") != "claude" or not launch.get("worktree"):
        return []
    names, own = [environ.get(name) for name in dispatch.TMP_NAMES], launch.get("backend") == "plain"
    if not (names[0] or own) and sys.platform == "darwin":
        roots = [os.confstr(65537)]  # _CS_DARWIN_USER_TEMP_DIR, <unistd.h>
    elif not (names[0] or own) and environ.get("SANDBOX_RUNTIME"):
        roots = [*filter(None, names[2:]), "/tmp"]
    else:
        roots = [next(filter(None, names), "/tmp")]
    tree = str(dispatch.resolved(launch)[0])
    units = memoryview(os.fsencode(tree).decode("utf-8", "replace").encode("utf-16-le")).cast("H")
    slug = "".join(chr(unit) if chr(unit).isascii() and chr(unit).isalnum() else "-" for unit in units)
    if len(slug) > 200:
        code = 0
        for unit in units:
            code = (code * 31 + unit) % 2**32  # JavaScript's `(h << 5) - h + unit | 0`, as unsigned
        code = abs(code - 2**32 if code >= 2**31 else code)
        digits = ""
        while code or not digits:
            code, digit = divmod(code, 36)
            digits = "0123456789abcdefghijklmnopqrstuvwxyz"[digit] + digits
        slug = f"{slug[:200]}-{digits}"
    tops = {os.path.realpath(os.path.join(tree, root, f"claude-{os.getuid()}")): None for root in roots}
    return [Path(top, slug) for top in tops]


def own_tmp(root: Path, lane: str) -> Path:
    """The lane's own folder, inside the root, for what it makes outside its worktree, on either backend
    (#842): `<root>/local/t/` and the lane id's last 8 characters, 40 of its random bits, so short enough at
    most roots to be its commands' temporary directory too (`TMP_MOST`)."""
    return safefiles.local_dir(root) / "t" / lane[-8:]


def retired_tmp(root: Path, lane: str, launch: Mapping, environ: Mapping[str, str]) -> list[Path]:
    """What a retire deletes beside the lane's tree: its agent's temporary directories (`agent_tmp`), its own
    folder (`own_tmp`) where it is now, as the root may have moved since the record named it, but not while a
    retire was told to keep it (`keep_scratch`, #892). One no record names may be another lane's."""
    own = safefiles.real(root, own_tmp(root, lane))
    named = [own if tmp.parts[-2:] == own.parts[-2:] else tmp for tmp in agent_tmp(launch, environ)]
    return [tmp for tmp in named if tmp != own or not launch.get("keep_scratch")]


def own_env(launch: Mapping, environ: Mapping[str, str]) -> dict[str, str]:
    """What puts the temporary files of the lane's agent and its commands in its own folder (`own_tmp`), by
    its launch record, save where that is too long for a socket's path, or an older steward made none; and
    what stops a git of theirs outside any repository at the root's `local/`, below the root's own (#842).
    zsh keeps its here-documents at `TMPPREFIX`, whatever `TMPDIR` says (zsh 5.9, #898), so a lane
    with its own folder sets it there."""
    above = [str(Path(launch["worktree"]).parents[1]), environ.get("GIT_CEILING_DIRECTORIES")]
    env = {"GIT_CEILING_DIRECTORIES": os.pathsep.join(filter(None, above))}
    if not launch.get("tmp_own"):
        return env
    own = launch["tmp"][0]
    return env | dict.fromkeys(dispatch.TMP_NAMES[:2], own) | {"TMPPREFIX": f"{own}/zsh"}


def scratchpads(tmp: Path, environ: Mapping[str, str], *, restore: bool = False) -> list[Path]:
    """The directories `s/<12 digits>` Claude Code 2.1.346 keeps beside `tmp`, its own for a lane's tree
    (`agent_tmp`), for the sessions that ran there: a scratchpad each, named by the session's id alone
    (DESIGN §2, `lane retire`). Those sessions are the ones the tree's slug names, in `tmp` and in Claude's
    transcripts, which outlive it. A scratchpad is the lane's only on proof: one whose session another slug
    names too, in either place, may be someone else's and is left out, and while steward cannot tell, it
    raises Refusal, saying why: a look failed, once `restore`, a retire's, gave the owner's bits back on `tmp`
    alone, never through a link; or, only for a scratchpad whose session steward found, by `tmp` or by a
    transcript in `projects/<slug>/`, there is no `projects/` (so only `tmp` can have named it), or one folder
    holds every tree's transcripts. One that only a transcript names is not found, and not reported,
    from a config directory that lacks that transcript, or from that one folder. A config directory that is
    not the agent's but has a `projects/` can let another session's through, when `tmp` names that session and
    no other slug steward finds does. None for a directory in the root, a plain lane's own or a Codex home,
    which holds all of its agent's."""
    top, slug = tmp.parent, tmp.name
    if top.name != f"claude-{os.getuid()}":
        return []

    def untold(why: str, step: str, marker: str, path: Path) -> Refusal:
        said = f"steward could not tell which scratchpads are its sessions' ({why}), so it deletes nothing "
        cause = Marked((said, f"there; {step}, then retire the lane"))
        return Refusal(*cause.marked(marker, Written(str(path))))

    def look(how: Callable, path: Path, *missing: object):
        """`how(path)`, or `missing` where nothing is there; without one, that is a failed look too."""
        try:
            return how(path)
        except OSError as error:
            if missing and isinstance(error, (FileNotFoundError, NotADirectoryError)):
                return missing[0]
            step = "make what it could not look up readable, or set the CLAUDE_CONFIG_DIR its agent had"
            raise untold(str(error.strerror), step, "It could not look up", path) from None

    mode = getattr(look(os.lstat, tmp, None), "st_mode", 0)
    if restore and stat.S_ISDIR(mode) and mode & stat.S_IRWXU != stat.S_IRWXU and not linkcheck.linked([tmp]):
        look(lambda path: os.chmod(path, stat.S_IMODE(mode) | stat.S_IRWXU), tmp)
    projects, found = environment.claude_dir(environ) / "projects", []
    named = {
        name.removesuffix(".jsonl") for at in (tmp, projects / slug) for name in look(os.listdir, at, [])
    }
    for session in sorted(filter(CLAUDE_SESSION.fullmatch, named)):
        number = int.from_bytes(hashlib.sha256(session.encode()).digest()[:8], "big")
        if look(os.lstat, scratchpad := top / "s" / f"{number % 10**12:012}", None) is None:
            continue
        if environ.get("CLAUDE_CONFIG_DIR") and environ.get("CLAUDE_CODE_PROJECT_DIR_NAME"):
            why = "CLAUDE_CODE_PROJECT_DIR_NAME has Claude keep every tree's transcripts in one folder"
            raise untold(why, "delete the scratchpad if it is the lane's", "The scratchpad", scratchpad)
        others = [at / name for at in (projects, top) for name in look(os.listdir, at) if name != slug]
        names = (session, f"{session}.jsonl")
        if all(look(os.lstat, at / name, None) is None for at in others for name in names):
            found.append(scratchpad)
    return found
