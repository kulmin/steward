"""What environment steward runs in (DESIGN §2): the agent, the role and the dispatch backend, and where
Claude Code keeps its config and settings."""

from __future__ import annotations

import json
import os
import sys
import unicodedata
from collections.abc import Mapping
from pathlib import Path

from steward import events, lanes
from steward.dispatch import Written, worktrees_dir

CODEX_VARIABLES = ("CODEX_THREAD_ID", "CODEX_SESSION_ID")
# Where Claude Code reads its managed settings, which bind every user of the host
MANAGED = Path("/Library/Application Support/ClaudeCode" if sys.platform == "darwin" else "/etc/claude-code")


def agent(environ: Mapping[str, str]) -> str:
    """`claude`, `codex` or `none`: the agent this process runs under."""
    if environ.get("CLAUDECODE"):
        return "claude"
    if any(environ.get(name) for name in CODEX_VARIABLES):
        return "codex"
    return "none"


def role(
    environ: Mapping[str, str], cwd: Path, root: Path | None, launches: Mapping[str, dict]
) -> tuple[str, str | None, tuple[str, ...]]:
    """`lane`, `coordinator` or `unknown`, the lane when it is `lane`, and why (a refusal's parts): who the
    caller is, for the write gate, `doctor`, a lane's own commands and the actor of `note`, which take it from
    here alone. The lane is `$STEWARD_LANE`, with which steward starts a plain lane, else the lane worktree
    (`<root>/local/worktrees/<lane>`) that `$ORCA_WORKTREE_ID` names, as Orca sets it (`<repo id>::<path>`) in
    an Orca lane's terminal, whose environment steward cannot set (#76); both hold wherever the lane cds. Else
    it is the one whose worktree in `launches` (the root's `lanes.records`) holds the cwd (`lanes.at`); every
    lane's worktree is under the root's `local/`, so that lookup comes first, and the rest of `local/` is
    never the coordinator's: a lane may cd up out of its worktree. The cwd is physical (getcwd), and `local/`,
    the root and the worktrees compare by identity past every link (`events.within`), so a symlinked `local/`
    never moves a cwd out of its lane or `local/`, nor a lane out of the worktree `$ORCA_WORKTREE_ID` names,
    in whatever case git recorded it. A linked
    git worktree that `$ORCA_WORKTREE_ID` names is a lane's whatever root owns it or a command targets
    (`_linked`, #136). A lane that clears the variable may init a root, and #124 still leaves Orca alone. A
    lane a variable names in another case is its record's own name (`lanes.named`, #482)."""
    if environ.get("STEWARD_LANE"):
        lane = lanes.named(launches, environ["STEWARD_LANE"])
        return "lane", lane, ("STEWARD_LANE=", Written(environ["STEWARD_LANE"]))
    path = Path(environ.get("ORCA_WORKTREE_ID", "").partition("::")[2])
    if lanes.NAME.fullmatch(path.name) and (
        path.parent.parts[-2:] == ("local", "worktrees")
        or (root is not None and events.same(path.parent, worktrees_dir(root)))
        or _linked(path)
    ):
        return (
            "lane",
            lanes.named(launches, path.name),
            ("ORCA_WORKTREE_ID names the lane worktree ", Written(str(path))),
        )
    lane = lanes.at(launches, cwd)
    if lane:
        return "lane", lane, (f"the cwd is the worktree of {lane}",)
    if root is not None and in_local(cwd, root):
        return "unknown", None, (f"the cwd is under {root / 'local'}, in no live lane's worktree",)
    if root is not None and events.within(cwd, root):
        return "coordinator", None, ("the cwd is at or below the project root",)
    return "unknown", None, ("not a lane, and the cwd is outside the project root",)


def _linked(worktree: Path) -> bool:
    """Whether `worktree` is a linked git worktree, as every lane's is: its `.git` is a file naming a
    `<common>/worktrees/<name>` git directory. That needs no root, so it holds wherever the lane's clone,
    `src/` or `local/` lie (#136); a project root and each clone in its `src/` are main worktrees, whose
    `.git` is a directory or, with `--separate-git-dir`, a file naming none."""
    try:
        text = events.contents(worktree / ".git").decode(errors="surrogateescape")
    except OSError:  # no `.git`, a directory, or not a file a worktree has (`events.contents`)
        return False
    return Path(text.removeprefix("gitdir:").strip()).parent.name == "worktrees"


def in_local(cwd: Path, root: Path) -> bool:
    """Whether the (physical) cwd is under the root's `local/`, by identity (`events.within`): only a lane
    process is there."""
    return events.within(cwd, root / "local")


def backend(configured: str, terminal: tuple[bool, tuple[str, ...]]) -> tuple[str, tuple[str, ...]]:
    """The backend `dispatch.backend` selects, and why (a refusal's parts). `auto` reads the terminal
    (`orca.in_terminal`'s answer, whose reason it names), never reachability."""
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
    `CLAUDE_CODE_USE_COWORK_PLUGINS` is true. A drop-in folder steward cannot list adds none, where Claude
    stops at its "Settings Error" dialog, as for a managed file it cannot read (#572)."""
    cowork = environ.get("CLAUDE_CODE_USE_COWORK_PLUGINS", "").strip().lower() in ("1", "true", "yes", "on")
    drop_ins = MANAGED / "managed-settings.d"
    try:  # not `glob`, which raises PermissionError under a folder it cannot search before Python 3.13
        names = sorted(name for name in os.listdir(drop_ins) if name.endswith(".json") and name[:1] != ".")
    except OSError:
        names = []
    return [
        MANAGED / "managed-settings.json",
        *(drop_ins / name for name in names),
        claude_dir(environ) / ("cowork_settings.json" if cowork else "settings.json"),
    ]


def _not_json(constant: str) -> None:
    raise ValueError(f"{constant} is no JSON")


def claude_json(data: bytes, config: bool = False) -> object:
    """A settings file of Claude Code's (`claude_settings`), or with `config` its config (`claude_config`),
    parsed as Claude 2.1.346 parses it (#572): decoded as UTF-8, a UTF-8 BOM dropped and an invalid byte
    replaced, but for a settings file that starts with FF FE, which is UTF-16LE; then JSON, with ValueError
    also for `NaN`, `Infinity` and `-Infinity`, which Python's json takes. Claude skips such a settings file,
    and stops at its "Configuration error" dialog on such a config. Claude's schema is not mirrored: a file
    Claude skips for a field of the wrong type is taken."""
    utf16 = not config and data[:2] == b"\xff\xfe"
    text = data[2:].decode("utf-16-le", "replace") if utf16 else data.decode("utf-8-sig", "replace")
    return json.loads(text, parse_constant=_not_json)
