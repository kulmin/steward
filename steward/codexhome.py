"""A Codex home of steward's own, a Codex Orca lane's or the Codex root's (`codex_home`): what runs Codex on
it (`codex_env`), its login, a link to the owner's (`link_login`), and the root's profile of the owner's user
MCP servers (`owner_servers`, `owner_config`)."""

from __future__ import annotations

import contextlib
import os
import tomllib
from collections.abc import Mapping
from pathlib import Path

from steward import safefiles
from steward.dispatch import OWNER_CODEX_HOME, owner_codex_home
from steward.mcp import _toml
from steward.project import _string
from steward.refusals import Refused, parts

OWNER = "owner"  # the Codex root's profile, `<OWNER>.config.toml` in its home (`owner_servers`)


def codex_home(root: Path, name: str) -> Path:
    """The `CODEX_HOME` of a Codex Orca lane, by its id, or of the root session (`name` "root", which no lane
    id is), in the root's `local/` as it resolves, the owner's link there followed and no other
    (`safefiles.beneath`), so the path on record has no link a removal refuses (`linkcheck.linked`) and none
    below `local/` leads it out: its login a link to the owner's, and no user config (`link_login`)."""
    return Path(os.path.realpath(safefiles.local_dir(root)), "codex", name)


def codex_env(environ: Mapping[str, str], home: Path) -> dict[str, str]:
    """What runs Codex on `home` (`codex_home`): it as `CODEX_HOME`, and the owner's home on record
    (`dispatch.OWNER_CODEX_HOME`) for the steward commands that Codex runs."""
    return {"CODEX_HOME": str(home), OWNER_CODEX_HOME: owner_codex_home(environ)}


def link_login(environ: Mapping[str, str], home: Path) -> None:
    """Make `home` (`codex_home`), private, with its `auth.json` a link to the owner's
    (`dispatch.owner_codex_home`), so a token Codex refreshes through it lands in the one file, never a copy
    that signs the other out, nor a link of steward's to it. A home made before, the root's, keeps its link to
    that login; anything else there is refused, as steward deletes no login and runs on none but the owner's
    own. So is a login that, its links followed, lies in a home of steward's (`<root>/local/codex/`), whose
    link would chain and which a retire deletes, or is no file, whose link would dangle (#517)."""
    owner = owner_codex_home(environ)
    login = os.path.join(owner, "auth.json")
    if any(Path(os.path.realpath(path)).is_relative_to(home.parent) for path in (owner, login)):
        raise Refused(
            f"the owner's Codex login, {login}, lies in a Codex home of steward's, under {home.parent}: start"
            " again with CODEX_HOME the owner's own home and STEWARD_OWNER_CODEX_HOME unset"
        )
    if not os.path.isfile(login):
        raise Refused(
            f"the owner's Codex login, {login}, is no file: log in with `codex login` there, or start again"
            " with CODEX_HOME the owner's home that holds it and STEWARD_OWNER_CODEX_HOME unset"
        )
    descriptor = safefiles.beneath(home.parents[1], home, make=True)
    try:
        os.fchmod(descriptor, 0o700)
        try:
            os.symlink(login, "auth.json", dir_fd=descriptor)
        except FileExistsError:
            with contextlib.suppress(OSError):  # no link
                if os.readlink("auth.json", dir_fd=descriptor) == login:
                    return
            raise Refused(
                f"{home / 'auth.json'} is no link to the owner's Codex login, {login}: steward runs Codex on"
                " that login alone, through a link, never a copy; remove it, then start again"
            ) from None
    finally:
        os.close(descriptor)


def owner_config(environ: Mapping[str, str]) -> tuple[dict, tuple[str, ...]]:
    """The MCP servers the owner's user Codex config names (`dispatch.owner_codex_home`), none where it is
    missing, and why steward gives a Codex root none of them, which is empty unless it cannot read that file
    as TOML or its mcp_servers is no table. That never refuses the start: the root runs on a home of its own,
    which that file is not in, and Codex reads forms of TOML 1.1 there (an inline table over several lines or
    with a trailing comma) that the `tomllib` of Python 3.14 refuses (#649)."""
    path = Path(owner_codex_home(environ), "config.toml")
    try:
        held = tomllib.loads(path.read_text(encoding="utf-8")).get("mcp_servers", {})
    except FileNotFoundError:
        return {}, ()
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        why: tuple[str, ...] = ("steward cannot read it as TOML: ", *parts(error))
    else:
        if isinstance(held, dict):
            return held, ()
        why = ("its mcp_servers is no table",)
    return {}, (f"the owner's Codex config, {path}, gives a Codex root none of its MCP servers, as ", *why)


def owner_servers(environ: Mapping[str, str], home: Path, names: set[str]) -> tuple[str, ...]:
    """Write the Codex root's profile (`OWNER`) in its `home` (`codex_home`): each MCP server the owner's
    user config names (`owner_config`), as a plain `codex` reads it, but one named as a server of the
    coordinator's set, `names`, which wins, as its `--mcp-config` does for a Claude root (#649), and return
    why it holds none, which `steward root` prints. Written anew at each start, through no link
    (`safefiles.replace`), so it holds what that config holds now and nothing reaches the owner's home; in a
    file, never in argv, as a server's table may hold a token."""
    held, unread = owner_config(environ)
    lines = [
        f"mcp_servers.{_string(name)} = {_toml(table)}\n" for name, table in held.items() if name not in names
    ]
    safefiles.replace(home / f"{OWNER}.config.toml", "".join(lines), top=home.parents[1])
    return unread
