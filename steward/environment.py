"""What environment steward runs in (DESIGN §2): the agent, the role and the dispatch backend, and where
Claude Code keeps its config and settings."""

from __future__ import annotations

import json
import math
import os
import re
import sys
import unicodedata
from collections.abc import Mapping
from pathlib import Path

from steward import lanerecord, process, safefiles, samefile
from steward.config import AGENTS
from steward.dispatch import worktrees_dir
from steward.refusals import Written

# A command line that runs an agent, by its name or its path (Claude's own by version too, as a session hands
# its tools that one), or an interpreter's that runs its path: before any option, so no shell's script counts,
# and not split at spaces, which a home's path may hold
AGENT = re.compile(rf"(?:(?! -).)*?(?:^|/)({'|'.join(AGENTS)})(?:\.js|/versions/[^/ ]+)?(?: |$)", re.DOTALL)
CODEX_VARIABLES = ("CODEX_THREAD_ID", "CODEX_SESSION_ID")
# Where Claude Code reads its managed settings, which bind every user of the host
MANAGED = Path("/Library/Application Support/ClaudeCode" if sys.platform == "darwin" else "/etc/claude-code")
# What JavaScript's `trim()` strips: a settings file whose text holds only these is no settings to Claude
BLANK = (
    "\t\n\v\f\r \xa0\u1680"
    + "".join(map(chr, range(0x2000, 0x200B)))
    + "\u2028\u2029\u202f\u205f\u3000\ufeff"
)


def agent(environ: Mapping[str, str]) -> str:
    """`claude`, `codex` or `none`: the agent this process runs under."""
    if environ.get("CLAUDECODE"):
        return "claude"
    if any(environ.get(name) for name in CODEX_VARIABLES):
        return "codex"
    return "none"


def session() -> tuple[str, str, list[int]] | None:
    """The agent session whose tool runs this process: its agent, by the command's name and never by a
    variable, which a session inherits from one it was started in; its arguments, joined by spaces
    (`process.command`); and its process, the nearest above this one, then those above it that only started it
    (npm's `codex`, a node that waits for the binary), which hand it their own arguments. One with other
    arguments is a session of its own, whose tool started this one with no shell left between (`codex exec` in
    a root's). None when no agent's process is above this one, as in a sandbox that shows none."""
    runs, pids = None, []
    for pid in process.above():
        line = process.command(pid) or ""
        found = AGENT.match(line)
        its = (found[1], line[found.end() :]) if found else None
        if runs and its != runs:
            break
        if its:
            runs = its
            pids.append(pid)
    return (*runs, pids) if runs else None


def role(
    environ: Mapping[str, str], cwd: Path, root: Path | None, launches: Mapping[str, dict]
) -> tuple[str, str | None, tuple[str, ...]]:
    """`lane`, `coordinator` or `unknown`, the lane when it is `lane`, and why (a refusal's parts): who the
    caller is, for the write gate, `doctor`, a lane's own commands and the actor of `note`, which take it from
    here alone. The lane is `$STEWARD_LANE`, with which steward starts a plain lane, else the lane worktree
    (`<root>/local/worktrees/<lane>`) that `$ORCA_WORKTREE_ID` names, as Orca sets it (`<repo id>::<path>`) in
    an Orca lane's terminal, whose environment steward cannot set (#76); both hold wherever the lane cds. Else
    it is the one whose worktree in `launches` (the root's `lanerecord.records`) holds the cwd
    (`lanerecord.at`); every lane's worktree is under the root's `local/`, so that lookup comes first, and the
    rest of `local/` is never the coordinator's: a lane may cd up out of its worktree. The cwd is physical
    (getcwd), and `local/`, the root and the worktrees compare by identity past every link
    (`samefile.cwd_within`), so a symlinked `local/` never moves a cwd out of its lane or `local/`, nor a lane
    out of the worktree `$ORCA_WORKTREE_ID` names, in whatever case git recorded it. A linked git worktree
    that `$ORCA_WORKTREE_ID` names is a lane's whatever root owns it or a command targets (`_linked`, #136). A
    lane that clears the variable may init a root, and #124 still leaves Orca alone. A lane a variable names
    in another case is its record's own name (`lanerecord.named`, #482)."""
    if environ.get("STEWARD_LANE"):
        lane = lanerecord.named(launches, environ["STEWARD_LANE"])
        return "lane", lane, ("STEWARD_LANE=", Written(environ["STEWARD_LANE"]))
    path = Path(environ.get("ORCA_WORKTREE_ID", "").partition("::")[2])
    if lanerecord.NAME.fullmatch(path.name) and (
        path.parent.parts[-2:] == ("local", "worktrees")
        or (root is not None and samefile.same(path.parent, worktrees_dir(root)))
        or _linked(path)
    ):
        return (
            "lane",
            lanerecord.named(launches, path.name),
            ("ORCA_WORKTREE_ID names the lane worktree ", Written(str(path))),
        )
    lane = lanerecord.at(launches, cwd)
    if lane:
        return "lane", lane, (f"the cwd is the worktree of {lane}",)
    if root is not None and in_local(cwd, root):
        return "unknown", None, (f"the cwd is under {root / 'local'}, in no live lane's worktree",)
    if root is not None and samefile.cwd_within(cwd, root):
        return "coordinator", None, ("the cwd is at or below the project root",)
    return "unknown", None, ("not a lane, and the cwd is outside the project root",)


def _linked(worktree: Path) -> bool:
    """Whether `worktree` is a linked git worktree, as every lane's is: its `.git` is a file naming a
    `<common>/worktrees/<name>` git directory. That needs no root, so it holds wherever the lane's clone,
    `src/` or `local/` lie (#136); a project root and each clone in its `src/` are main worktrees, whose
    `.git` is a directory or, with `--separate-git-dir`, a file naming none."""
    try:
        text = safefiles.contents(worktree / ".git").decode(errors="surrogateescape")
    except OSError:  # no `.git`, a directory, or not a file a worktree has (`safefiles.contents`)
        return False
    return Path(text.removeprefix("gitdir:").strip()).parent.name == "worktrees"


def in_local(cwd: Path, root: Path) -> bool:
    """Whether the (physical) cwd is under the root's `local/`, by identity (`samefile.cwd_within`): only a
    lane process is there."""
    return samefile.cwd_within(cwd, root / "local")


def backend(configured: str, terminal: tuple[bool, tuple[str, ...]]) -> tuple[str, tuple[str, ...]]:
    """The backend `dispatch.backend` selects, and why (a refusal's parts). `auto` reads the terminal
    (`orcacoordinator.in_terminal`'s answer, whose reason it names), never reachability."""
    if configured != "auto":
        return configured, (f'dispatch.backend = "{configured}"',)
    if terminal[0]:
        return "orca", ("dispatch.backend = auto, in an Orca terminal: ", *terminal[1])
    return "plain", ("dispatch.backend = auto, not in an Orca terminal: ", *terminal[1])


def claude_dir(environ: Mapping[str, str]) -> Path:
    """Claude Code's config directory, `$CLAUDE_CONFIG_DIR`, else `~/.claude`, in NFC, where Claude 2.1.346
    reads its settings, its older `.config.json`, sessions and memory (#572); its `.claude.json` is at the
    path as given (`claude_config`)."""
    home = environ.get("HOME") or os.path.expanduser("~")
    given = environ.get("CLAUDE_CONFIG_DIR") or os.path.join(home, ".claude")
    return Path(unicodedata.normalize("NFC", given))


def claude_config(environ: Mapping[str, str]) -> Path:
    """Claude's config, as claude 2.1.346 chooses it: `.config.json` in `claude_dir` where that file is, else
    `.claude.json` (`-custom-oauth` with a custom OAuth URL) in `CLAUDE_CONFIG_DIR` or the home, as given, not
    in NFC. A `.config.json` that cannot be looked up is not there, for Claude as for `os.path.exists`; the
    pathlib `exists` of Python 3.11 to 3.13 raises PermissionError there instead."""
    legacy = claude_dir(environ) / ".config.json"
    folder = environ.get("CLAUDE_CONFIG_DIR") or environ.get("HOME") or os.path.expanduser("~")
    suffix = "-custom-oauth" if environ.get("CLAUDE_CODE_CUSTOM_OAUTH_URL") else ""
    return legacy if os.path.exists(legacy) else Path(folder, f".claude{suffix}.json")


def claude_settings(environ: Mapping[str, str]) -> list[Path]:
    """The settings files Claude Code reads in every folder (2.1.316, 2.1.346): the managed file and its
    `managed-settings.d/*.json` drop-ins in name order, but for a hidden one, then, last, the user's in
    `claude_dir`, which is `cowork_settings.json` instead of `settings.json` while
    `CLAUDE_CODE_USE_COWORK_PLUGINS` is true. A drop-in folder that is there but cannot be listed stands in
    the list itself, so its read fails by name (`claude_json`), where Claude stops at its "Settings Error"
    dialog, as for a managed file it cannot read (#572). Claude's managed tier has sources steward does not
    read: server-managed settings, the macOS MDM profile and a policy helper, of which, by default, the first
    present (server-managed, then MDM, then `managed-settings.json`) is the tier alone; their list and
    precedence are known only from Claude's strings, not run, so they are not mirrored. A setting only there
    is missed here, and where one of them is present, one only in `managed-settings.json` is read here,
    though Claude ignores it."""
    cowork = environ.get("CLAUDE_CODE_USE_COWORK_PLUGINS", "").strip().lower() in ("1", "true", "yes", "on")
    drop_ins = MANAGED / "managed-settings.d"
    try:  # not `glob`, which raises PermissionError under a folder it cannot search before Python 3.13
        found = [drop_ins / name for name in sorted(os.listdir(drop_ins)) if name.endswith(".json")]
    except (FileNotFoundError, NotADirectoryError):  # none
        found = []
    except OSError:
        found = [drop_ins]
    return [
        MANAGED / "managed-settings.json",
        *(path for path in found if path.name[:1] != "."),
        claude_dir(environ) / ("cowork_settings.json" if cowork else "settings.json"),
    ]


class ClaudeFileError(Exception):
    """A file of Claude's that `claude_json` read no value from, of a `kind`: `missing`, `unreadable` (any
    other OSError, or no regular file, or over `safefiles.MAX_FILE`), `no JSON` or `too deep`; its message
    names the file and `why`."""

    def __init__(self, path: Path, kind: str, why: str):
        super().__init__(f"{path} {why}")
        self.kind, self.why = kind, why


def _not_json(constant: str) -> None:
    raise ValueError(f"{constant} is no JSON")


def _number(text: str) -> int | float | None:
    """A JSON number as Claude reads it and its own save writes it back (#578): an integer of at most 4300
    digits as that int, written back as it was, so Claude reads it as before (as Infinity, too, past a
    double's range); any other number as a float; and one Python reads as infinite (`1e999`, `-1e999`), or
    an integer of over 4300 digits, which Python's int refuses, as None, the `null` Claude's save writes for
    the Infinity it read."""
    try:
        return int(text)
    except ValueError:
        value = float(text)
        return value if math.isfinite(value) else None


def claude_loads(text: str) -> object:
    """The JSON `text` of a file of Claude's as Claude reads it, its numbers as `_number` reads them;
    ValueError when it is no JSON, also for `NaN`, `Infinity` and `-Infinity`, which Python's json takes and
    Claude does not, and RecursionError when it is nested past what Python's json reads."""
    return json.loads(text, parse_constant=_not_json, parse_float=_number, parse_int=_number)


def claude_dumps(value: object) -> str:
    """A value `claude_loads` read, as Claude's own save writes it, `JSON.stringify(value, null, 2)`: past
    ASCII as it is, but a lone surrogate, which only a JSON string can hold, as its escape (`\\ud800`), so
    Claude reads back what it read (#578). Steward's two write-backs of a file of Claude's write through
    here: `claudedialogs.trust` and `noask.guarded`."""
    return json.dumps(value, indent=2, ensure_ascii=False).encode(errors="backslashreplace").decode()


def claude_value(data: bytes, config: bool = False) -> object:
    """The value the bytes of a settings file of Claude Code's hold, or with `config` its config's, as Claude
    2.1.346 reads them (#572): decoded as UTF-8, a UTF-8 BOM dropped and an invalid byte replaced, but for a
    settings file that starts with FF FE, which is UTF-16LE, an odd last byte dropped, so no decoding fails. A
    settings file whose text is only `BLANK` (empty, or only whitespace, BOMs or such spaces as U+00A0) is
    {}, as Claude reads it; else JSON (`claude_loads`): ValueError where that finds none, RecursionError for
    a value nested past what Python's json reads, which Claude reads. Steward's every read of a file of
    Claude's decodes here: `claude_json` and `noask.guarded`."""
    utf16 = not config and data[:2] == b"\xff\xfe"
    text = (
        data[2 : len(data) - len(data) % 2].decode("utf-16-le", "replace")
        if utf16
        else data.decode("utf-8-sig", "replace")
    )
    if not config and not text.strip(BLANK):
        return {}
    return claude_loads(text)


def claude_json(path: Path, config: bool = False) -> tuple[object, bytes]:
    """The value a settings file of Claude Code's (`claude_settings`) holds, or with `config` its config
    (`claude_config`), and its bytes, read as Claude reads it (`claude_value`), else ClaudeFileError, whatever
    the file's bytes or the filesystem holds: no other error leaves here. Read by one open that never blocks,
    through a link as Claude follows one, whose descriptor must be a regular file of at most
    `safefiles.MAX_FILE` (`safefiles.contents`), so a FIFO, a device or a folder there, or one swapped in
    after a listing or a lookup, is `unreadable`, and a file gone meanwhile `missing`; `no JSON` where
    Claude's read finds none, and `too deep` for a value nested past what Python's json reads, which Claude
    reads. Claude skips a settings file that is no JSON, and stops at its "Configuration error" dialog on such
    a config. Claude's schema is not mirrored: a file Claude skips for a field of the wrong type is taken."""
    try:
        data = safefiles.contents(path, follow=True)
    except OSError as error:
        missing = isinstance(error, FileNotFoundError)
        raise ClaudeFileError(
            path, "missing" if missing else "unreadable", f"cannot be read: {error.strerror or error}"
        ) from None
    try:
        return claude_value(data, config), data
    except ValueError:
        raise ClaudeFileError(path, "no JSON", "does not parse as JSON") from None
    except RecursionError:
        raise ClaudeFileError(path, "too deep", "is nested deeper than steward's JSON parser reads") from None
