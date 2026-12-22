"""What keeps an agent from asking the owner (#448): the flags every lane and `steward root` take
(`NO_ASK_CLAUDE`, `NO_ASK_CODEX`), and the files a session the owner starts at the root reads them from
(`NO_ASK_FILES`, `guarded`), with what a Codex there needs to coordinate (`CODEX_ROOT`, `codex_lacks`)."""

from __future__ import annotations

import contextlib
import json
import re

from steward import environment

# No lane, nor a coordinator session at the root, may block on the owner with an interactive question
# (#448, DESIGN §2): Claude Code's AskUserQuestion is denied, and Codex's question tools are off
# (`request_user_input` and its async form, which `codex exec` offers too). Every lane and `steward root` take
# them as flags (`plainargv.launch_args`, `orcaargv.launch_args`); a session the owner launches at the root
# takes no flag of steward's, so it reads them from its file there (`init`). Probed on Claude Code 2.1.316
# and Codex 0.166.
NO_ASK_CLAUDE = {"permissions": {"deny": ["AskUserQuestion"]}}
NO_ASK_CODEX = "tools.experimental_request_user_input={enabled=false}"  # as Codex's `-c` takes it
NO_ASK_FILES = {"claude": ".claude/settings.local.json", "codex": ".codex/config.toml"}
# What a `codex` the owner starts at the root takes from that file to coordinate (#593), each key's value and
# what it means: its question tools off; full access, as `steward root --agent codex` gives too, since its
# default sandbox hides its process from steward, and a coordinator needs `gh`, git and the host outside the
# root; and no shared server started by it, which would run its tools and outlive it (codex 0.177.4)
CODEX_ROOT = {
    "tools.experimental_request_user_input.enabled": (False, "asks the owner nothing interactively"),
    "approval_policy": ("never", "asks for no approval"),
    "sandbox_mode": ("danger-full-access", "has full access to this machine, with no sandbox"),
    "features.daemon_auto_start": (False, "starts no shared server"),
}


def codex_lacks(held: bytes | None) -> dict[str, str | None]:
    """The keys of `CODEX_ROOT` that the Codex config `held` does not hold as needed, each with the key by
    which the owner set it otherwise, None where nothing sets it: `default_permissions` sets the sandbox too,
    and Codex takes no `sandbox_mode` beside it (0.177.4). ValueError when `held` is no UTF-8 TOML."""
    import tomllib  # here alone, as most commands that import this module read none (#441)

    config, lacks = tomllib.loads((held or b"").decode()), {}
    for key, (value, _) in CODEX_ROOT.items():
        at: object = config
        for part in key.split("."):
            at = at.get(part) if isinstance(at, dict) else None
        if key == "sandbox_mode" and "default_permissions" in config:
            lacks[key] = "default_permissions"
        elif at != value:
            lacks[key] = None if at is None else key
    return lacks


def guarded(agent: str, held: bytes | None) -> str | None:
    """The agent's guard file (`NO_ASK_FILES`) with its guard, from `held`, what the file holds (None: no
    file): None when steward has nothing it can add, else the text with that beside what it holds: Claude's
    deny in its JSON, and in Codex's TOML each key nothing sets (`codex_lacks`), so the owner's values stay.
    Steward writes no TOML, so a bare key goes above the first table, one of a table below that table's header
    or in a table appended, and the text is read back, as a table written inline takes none. Claude's is read
    as Claude reads it (`environment.claude_value`: a BOM, an invalid byte, UTF-16LE, a blank file), written
    as its own save writes it (`claude_dumps`), so Claude reads after whatever it read before, the deny added
    (#578). ValueError when `held` is no JSON as Claude reads it or of another shape, or no UTF-8 TOML;
    RecursionError when it is nested deeper than Python's json reads or writes."""
    if agent == "claude":
        found = environment.claude_value(held or b"")
        permissions = found.setdefault("permissions", {}) if isinstance(found, dict) else None
        deny = permissions.setdefault("deny", []) if isinstance(permissions, dict) else None
        if not isinstance(deny, list):
            raise ValueError("its permissions.deny is no list")
        if "AskUserQuestion" in deny:
            return None
        deny.append("AskUserQuestion")
        return environment.claude_dumps(found) + "\n"
    unset = [key for key, by in codex_lacks(held).items() if by is None]
    text = (held or b"").decode()
    text += "\n" if text and not text.endswith("\n") else ""
    for key in unset:
        table, _, name = key.rpartition(".")
        line = f"{name} = {json.dumps(CODEX_ROOT[key][0])}\n"
        if not table:
            text = line + text
        elif header := re.search(rf"(?m)^[ \t]*\[[ \t]*{re.escape(table)}[ \t]*\].*\n", text):
            text = text[: header.end()] + line + text[header.end() :]
        else:
            text += f"[{table}]\n{line}"
    with contextlib.suppress(ValueError):
        if unset and None not in codex_lacks(text.encode()).values():
            return text
    return None
