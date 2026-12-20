"""The project's notes where each agent loads them (DESIGN §6.4): Claude's memory path for the root linked to
`<root>/memory/` (`link_memory`), and `steward memory`, which writes them where a Codex root loads them."""

from __future__ import annotations

import argparse
import contextlib
import errno
import os
import string
import sys
import time
from collections.abc import Mapping
from pathlib import Path

from steward import codexhome, environment, events, log, safefiles, samefile, syncrules
from steward.project import ProjectError, resolve, working_dir
from steward.refusals import Refused, parts

# The folder `link_memory` moves a machine's own notes aside into, by host id and UTC date; doctor finds it.
UNMERGED = "unmerged-{host}-{day}"


def configure(parser: argparse.ArgumentParser) -> None:
    from steward.cli import global_options

    actions = parser.add_subparsers(title="actions", dest="action", metavar="<action>", required=True)
    actions.add_parser(
        "export",
        parents=[global_options()],
        help="write the notes in <root>/memory/ where a Codex root loads them",
        description="Write the index and every note in <root>/memory/, whole, into the AGENTS.md of the "
        "Codex root's own home, which Codex loads at its start. `steward root --agent codex` runs it before "
        "each launch.",
    )


def run(args: argparse.Namespace) -> int:
    try:
        root = resolve(args.project, os.environ, working_dir()).root
        path, count = export(root)
    except log.ERRORS as error:
        print(log.inert(f"steward memory export: {log.recordable(*parts(error))}"), file=sys.stderr)
        return 1
    print(log.inert(f"exported: {count} notes from {root / 'memory'} to {path}"))
    return 0


def export(root: Path) -> tuple[Path, int]:
    """Write the project's facts where a Codex root loads them, returning the file and how many notes it
    holds: each note in `<root>/memory/`, the store a Claude coordinator's memory links to (DESIGN §6.4),
    whole and as its bytes, under its name, the index `MEMORY.md` first, into `AGENTS.md` of the root's Codex
    home (`codexhome.codex_home`), which codex-cli 0.167.2 loads whole at each start, ahead of the
    project's own (C7, #524). A note is a file named `*.md` there; a folder (init's `unmerged-<host>-<UTC
    date>/`), a link and a Syncthing conflict copy, which doctor names, are none. It reads the notes and
    writes the file below the root alone, through no link (`safefiles.contents`, `safefiles.replace`), so
    nothing else is read or written. A home holding `AGENTS.override.md`, which Codex loads in place of
    `AGENTS.md`, is refused, as a root started there would run without the notes."""
    shared, home = root / "memory", codexhome.codex_home(root, "root")
    descriptor = safefiles.beneath(home.parents[1], home, make=True)
    try:
        os.stat("AGENTS.override.md", dir_fd=descriptor, follow_symlinks=False)
        overridden = True
    except FileNotFoundError:
        overridden = False
    finally:
        os.close(descriptor)
    if overridden:
        raise Refused(
            f"{home / 'AGENTS.override.md'} is there, which Codex loads in place of the notes this export"
            f" writes to {home / 'AGENTS.md'}: move what it says into a note in {shared}, remove it, then"
            " start again"
        )
    with os.scandir(shared) as entries:
        names = [
            entry.name
            for entry in entries
            if entry.name.endswith(".md")
            and entry.is_file(follow_symlinks=False)
            and syncrules.original(entry.name) is None
        ]
    names.sort(key=lambda name: (name != "MEMORY.md", name))
    text = [
        b"# Project memory\n\nThe project's notes in ",
        os.fsencode(shared),
        b", written here by `steward memory export`, which each start of this root runs: the index,"
        b" MEMORY.md, first, then each note, whole. Save or change a fact in a note there, never here: the"
        b" next start writes this file again.\n",
    ]
    for name in names:
        body = safefiles.contents(shared / name, top=root)
        text += [b"\n## ", os.fsencode(name), b"\n\n", body, b"" if body.endswith(b"\n") else b"\n"]
    safefiles.replace(home / "AGENTS.md", b"".join(text), top=home.parents[1])
    return home / "AGENTS.md", len(names)


def claude_memory(root: Path, environ: Mapping[str, str]) -> Path:
    """Where Claude Code keeps the memory of sessions at the root, as Claude Code 2.1.316 computes it: in
    `environment.claude_dir`, at `projects/<slug>/memory`. The slug is the physical path of
    the session's git root, which for the root is the root itself, with each UTF-16 unit that is not an ASCII
    letter or digit made `-`; past 200 units it is cut there and ends in `-` and the path's 32-bit Java string
    hash, its absolute value in base 36. A lane's session is keyed by its clone's main checkout instead."""
    units = os.fsencode(samefile.real(root)).decode().encode("utf-16-le")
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
    return environment.claude_dir(environ) / "projects" / slug / "memory"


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
        *environment.claude_settings(environ),
        root / ".claude" / "settings.local.json",
        root / ".claude" / "settings.json",
    ]:
        try:
            read, _ = environment.claude_json(settings)
        except environment.ClaudeFileError:  # missing, or no value read finds: Claude skips it
            continue
        if isinstance(read, dict) and read.get("autoMemoryDirectory") is not None:
            named.append(f"autoMemoryDirectory in {settings}")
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
    if samefile.same(link, shared):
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
