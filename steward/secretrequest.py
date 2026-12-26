"""What a request for vault entries names and leaves, whichever side of the agent's socket handles it: each
entry inside `secrets.agent_prefix` (`allowed`) and the caller's lane (`caller_lane`), its one event
(`logged`), the files a read fills (`unnamed_file`, `filled`), and this host's record of the files
`get --to-file` made (`recorded`, `left`)."""

from __future__ import annotations

import fcntl
import json
import os
import stat
import tempfile
from pathlib import Path
from typing import BinaryIO

from steward import environment, lanerecord, locks, safefiles, shapes
from steward.project import working_dir
from steward.refusals import Marked, Refusal, Written

# In `local/`, where no Codex lane writes: the resolved path of each file a `get --to-file` of this host
# made, which doctor flags while it names a file through no link (`left`): never a path a log names (#451)
MADE = "secret-files.json"
UNHELD = "refused: the request holds no descriptor, open for writing, of the file at the path it names"


def unnamed_file(folder: Path) -> BinaryIO:
    """A new file of mode 600 in `folder`, made before any read, that no name on disk reaches: O_TMPFILE
    never names it, and where the filesystem or the system (macOS) lacks that, mkstemp's random name, which a
    leftover or a reused PID never meets, is unlinked at once. The folder's links are resolved first, since
    O_TMPFILE refuses a link (O_NOFOLLOW) and would leave the named way. It ends with the last process
    holding it, whatever ends that, so nothing is left to remove (DESIGN §6.5)."""
    return tempfile.TemporaryFile(dir=os.path.realpath(folder))


def filled(file: BinaryIO, said: bytes) -> None:
    """`said` in `file`, rewound, so the command reads it from its start."""
    file.write(said)
    file.seek(0)  # which writes what the buffer holds


def logged(request: dict) -> tuple[str, dict]:
    """The kind and data of the event of a request's reads, each name checked as text, as the agent takes it
    from a caller: `secret.reveal` for `show`, else `secret.read`, with the path of the file `get` writes."""
    reads = [{"entry": text(read["entry"]), "field": text(read["field"])} for read in request["reads"]]
    data = {"reads": reads, **({"file": text(request["file"])} if "file" in request else {})}
    return ("secret.reveal" if request.get("reveal") is True else "secret.read"), data


def recorded(root: Path, path: str, held: int | None) -> None:
    """Add the file `get --to-file` made at `path` to this host's record (MADE) by that path resolved, under
    its lock, dropping each entry no longer there (`left`). A caller may name any path, so only `held` proves
    the file is the one it made: a descriptor of the regular file at that absolute path, open for writing,
    which a lane's sandbox opens only where the lane writes anyway, never the vault, project.toml or the
    agent's lock."""
    try:
        made = None if held is None else os.fstat(held)
        writable = made is not None and fcntl.fcntl(held, fcntl.F_GETFL) & os.O_ACCMODE != os.O_RDONLY
        resolved = os.path.realpath(path)
        there = writable and os.path.isabs(path) and os.path.samestat(made, os.lstat(resolved))
    except OSError:
        there = False
    if not there or not stat.S_ISREG(made.st_mode):
        raise Refusal(UNHELD)
    local = safefiles.local_dir(root)
    cause = "steward cannot take the lock of its record of the files `--to-file` makes, so it reads nothing"
    with locks.locked(local / f"{MADE}.lock", top=local, cause=cause):
        kept = [each for each in left(root) if each != resolved]
        safefiles.replace(local / MADE, json.dumps([*kept, resolved]), top=local)


def left(root: Path) -> list[str]:
    """Each path in this host's record of the files `get --to-file` made (`recorded`) that still resolves to
    itself, so no part of it is a link, and names a regular file: what doctor flags. A lane may swap a
    directory on its own path for a link to `vault/`, and a file's device and inode tell nothing then, as the
    vault's next save may take the inode of the file the lane removed (#451). A hand may write the record, so
    it counts only of its shape."""
    local = safefiles.local_dir(root)
    paths = shapes.stored(local / MADE, [Path], top=local) or []
    return [path for path in paths if os.path.realpath(path) == path and os.path.isfile(path)]


def allowed(prefix: str, name: str, what: str, why: str = "") -> None:
    """Refuse `name` (an entry, or a group with its slash) outside `secrets.agent_prefix`, before any read.
    The agent, whose prefix may be another than project.toml's now, says `why` (`keepassxc.EARLIER`)."""
    if not prefix or not name.startswith(prefix):
        why = why or ("" if prefix else ", which project.toml leaves empty")
        refused = Marked((f"refused: the {what} is outside secrets.agent_prefix{why}",))
        refused = refused.marked(f"The {what}", Written(name))
        raise Refusal(*refused.marked("secrets.agent_prefix", *((Written(prefix),) if prefix else ())))


def caller_lane(root: Path, environ: dict[str, str]) -> str | None:
    """The caller's lane by §2's role rule, which the caller's environment and cwd decide."""
    return environment.role(environ, working_dir(), root, lanerecord.records(root))[1]


def text(value: object) -> str:
    if not isinstance(value, str):
        raise TypeError("a request's names are text")
    return value
