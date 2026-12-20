"""What would stop an Orca lane's Claude at a dialog no one answers there: its one-time Bypass Permissions
warning, which only the owner accepts (`bypass_unaccepted`), and its trust dialog, which steward's record of
the folder in Claude's config skips (`trust`)."""

from __future__ import annotations

import contextlib
import os
import time
import unicodedata
from collections.abc import Mapping
from pathlib import Path

from steward import environment
from steward.refusals import Refusal, Refused, parts

# Claude's config lock as claude 2.1.330 takes it (`trust`): proper-lockfile's default stale threshold, a
# lock whose mtime is older is stale, and the longest its own config save waits for a held one, a backoff
# of 0.2+0.4+0.8+1.6+3.2+4 s, each up to doubled by its jitter; a writer keeping it fresh longer fails it too
CLAUDE_STALE = 10.0
TRUST_WAIT = 20.4

# The dialog Claude 2.1.346 stops at before its Bypass Permissions warning, by the file and what reading it
# found (`environment.ClaudeFileError`): seen live for a managed file or folder no one can read, settings
# nested too deep and a config in UTF-16LE, assumed for the rest of each kind (DESIGN, #572).
DIALOGS = {
    ("managed", "unreadable"): "Settings Error",
    ("managed", "too deep"): "Settings Warning",
    ("user", "too deep"): "Settings Warning",
    ("config", "no JSON"): "Configuration error",
}


def bypass_unaccepted(environ: Mapping[str, str]) -> str | None:
    """Why the Claude of an Orca lane (`orcaargv.launch_args`) would stop at its one-time "Bypass Permissions
    mode" warning, which no one answers there, with the owner's one-time step; None when the owner accepted
    it. Claude 2.1.346 shows it unless a settings file it reads in every folder
    (`environment.claude_settings`: the managed ones, the user's, which accepting it writes) holds
    `"skipDangerousModePermissionPrompt": true`, or its config the older `"bypassPermissionsModeAccepted":
    true`, which it moves into the user's as it starts, so only while the user's is missing or reads as an
    object: a boolean true, in a file read as Claude reads it (`environment.claude_json`, #572). A file read
    finds no value in is missing (no key) or skipped, as Claude skips it, but where Claude stops at a dialog
    before the warning (`DIALOGS`): that is why, by name. A file Claude skips for another field that fails its
    schema still counts here, as steward does not mirror that schema: there the lane still stops at the
    warning. Nor does it read the managed sources `environment.claude_settings` names as unread
    (server-managed settings, the macOS MDM profile, a policy helper): the key only there is missed, so this
    refuses though the lane would start, and the step then is the owner's own line in the user's file; the key
    only in `managed-settings.json` beside one of them counts here, though Claude ignores it, and the lane
    stops at the warning. Steward never accepts it for the owner: it writes no such file, and the lane's
    `--settings`, which would skip it too, never holds it."""
    settings, config = environment.claude_settings(environ), environment.claude_config(environ)
    held = []
    for path in [*settings, config]:
        try:
            read, _ = environment.claude_json(path, path == config)
        except environment.ClaudeFileError as error:
            role = "config" if path == config else "user" if path == settings[-1] else "managed"
            if dialog := DIALOGS.get((role, error.kind)):
                return (
                    f'Claude would stop each Orca lane at its "{dialog}" dialog, which no one answers there:'
                    f" {error}. Fix that file or remove it"
                )
            read = {} if error.kind == "missing" else None
        held.append(read if isinstance(read, dict) else None)
    *found, user, older = held
    if any(each and each.get("skipDangerousModePermissionPrompt") is True for each in [*found, user]) or (
        user is not None and older and older.get("bypassPermissionsModeAccepted") is True
    ):
        return None
    return (
        'Claude would stop each Orca lane at its one-time "Bypass Permissions mode" warning, which steward'
        f" never accepts for the owner: neither {settings[-1]} nor a managed settings file in"
        f' {environment.MANAGED} holds "skipDangerousModePermissionPrompt": true, nor {config} the older'
        ' "bypassPermissionsModeAccepted": true. Accept it once yourself: run `claude'
        ' --dangerously-skip-permissions` in a terminal, choose "Yes, I accept", which writes that setting to'
        f" {settings[-1]}, and quit it. If it shows no such warning, a source steward does not read (your"
        " organization's server-managed settings or a device profile) accepts it already: add"
        f' "skipDangerousModePermissionPrompt": true to {settings[-1]} yourself'
    )


def trust(environ: Mapping[str, str], folder: Path) -> None:
    """Record `folder` trusted in Claude's config (`projects[<folder>].hasTrustDialogAccepted`), as Orca does
    for every agent it launches (orca-ide 1.4.256's `claude-folder-trust-file`), so the Claude steward starts
    there shows no trust dialog: Claude reads no trust of the project root's for a lane's worktree, its own
    git root. The file is Orca's choice of Claude's config, and the change a read-modify-write of that one
    record under the lock Claude and Orca take on it (proper-lockfile's `<file>.lock` directory, read in the
    claude 2.1.330 bundle) and by its rule: a lock older than CLAUDE_STALE is a dead writer's, removed and
    taken, and a fresh one is waited for; the file replaced whole in its directory with its mode; nothing is
    written when a key of the folder (its path and its real path, NFC, as Orca keys it) is trusted already.
    The file is read as Claude reads it (`environment.claude_json`) and written as Claude 2.1.346's own save
    writes it (`environment.claude_dumps`), so Claude reads after the write whatever it read before, the
    record added (#578): an invalid UTF-8 byte comes back replaced, `1e999` or an integer of over 4300
    digits `null`, and a lone surrogate the escape it was (`\\ud800`). Refused, naming the file and why, for
    a folder whose path is not UTF-8, which steward cannot key as Claude does, for a file that read finds no
    value in, or that holds no object of projects, or that is nested deeper than Python's json writes,
    which it reads on Python 3.12 and 3.14, or that steward cannot write or lock within TRUST_WAIT.
    The one write of steward's outside a root (DESIGN §7 item 4)."""
    path = environment.claude_config(environ)
    keys = [os.path.normpath(os.path.abspath(folder)), os.path.realpath(folder)]
    keys = list(dict.fromkeys(unicodedata.normalize("NFC", key) for key in keys))
    why = f"steward cannot record {folder} trusted in Claude's config {path}, as Claude would show its trust "
    try:  # a byte that is not UTF-8, which Python reads as a surrogate (surrogateescape) and Claude does not
        for key in keys:
            key.encode()
    except UnicodeEncodeError:
        raise Refused(
            f"{why}dialog there: its path is not UTF-8, so steward cannot key it as Claude does"
        ) from None
    lock, deadline = Path(f"{path}.lock"), time.monotonic() + TRUST_WAIT
    try:
        while True:
            try:
                os.mkdir(lock)
                break
            except FileExistsError:
                pass
            try:
                if os.stat(lock).st_mtime < time.time() - CLAUDE_STALE:  # a dead writer's, as Claude takes it
                    os.rmdir(lock)
                    continue
            except FileNotFoundError:  # released meanwhile
                continue
            if time.monotonic() > deadline:
                raise Refused(f"{why}dialog there: {lock} stayed held, and fresh, for {TRUST_WAIT:g} s")
            time.sleep(0.05)
    except OSError as error:
        raise Refusal(why, "dialog there: its lock ", *parts(error)) from None
    try:
        target = Path(os.path.realpath(path))
        try:
            config, text = environment.claude_json(target, config=True)
        except environment.ClaudeFileError as error:
            raise Refused(f"{why}dialog there: it {error.why}") from None
        projects = config.get("projects", {}) if isinstance(config, dict) else None
        if not isinstance(projects, dict):
            raise Refused(f"{why}dialog there: it holds no object of projects")
        if any(
            isinstance(projects.get(key), dict) and projects[key].get("hasTrustDialogAccepted") is True
            for key in keys
        ):
            return
        for key in keys:
            held = projects.get(key)
            projects[key] = {**(held if isinstance(held, dict) else {}), "hasTrustDialogAccepted": True}
        try:
            written = environment.claude_dumps({**config, "projects": projects})
        except RecursionError:  # Python's json writes less deeply than it reads, on 3.12 and 3.14
            raise Refused(
                f"{why}dialog there: it is nested deeper than steward's JSON writer writes"
            ) from None
        staging = target.with_name(f"{target.name}.steward-{os.getpid()}.tmp")
        try:
            data = (written + ("\n" if text.endswith(b"\n") else "")).encode()
            mode = target.stat().st_mode & 0o7777
            descriptor = os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
            with os.fdopen(descriptor, "wb") as file:
                os.fchmod(file.fileno(), mode)
                file.write(data)
                file.flush()
                os.fsync(file.fileno())
            os.replace(staging, target)
        except OSError as error:
            with contextlib.suppress(OSError):
                os.unlink(staging)
            raise Refusal(why, "dialog there: writing it failed: ", *parts(error)) from None
    finally:
        with contextlib.suppress(OSError):
            os.rmdir(lock)
