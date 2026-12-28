"""Syncthing's REST API (`rest`), the one way steward asks Syncthing anything (DESIGN §6.6), at the address
and with the key its config.xml holds (`config_file`)."""

from __future__ import annotations

import ipaddress
import json
import os
import sys
import urllib.parse
import xml.etree.ElementTree as ElementTree
from collections.abc import Mapping
from pathlib import Path

from steward import filesystem
from steward.refusals import Marked, Refusal, Written

TIMEOUT = 5.0  # seconds a REST call may take, so a Syncthing that hangs never hangs steward
# The REST calls that walk the folder, a scan its files and the others its whole index (Syncthing v2 took
# over twice TIMEOUT to browse a large folder on a busy host, #530), and the seconds one of them may take,
# some ten times that browse
WALKS = frozenset({"/rest/db/scan", "/rest/db/browse", "/rest/db/need", "/rest/db/completion"})
WALK_WAIT = 120.0
# A GUI that listens on every address is asked at its loopback one
UNSPECIFIED = {"0.0.0.0": "127.0.0.1", "::": "::1", "": "127.0.0.1"}
SHAPE = (KeyError, TypeError, AttributeError, ValueError)  # what an answer in another shape raises
UNREAD = "Syncthing answers in a shape steward does not read"


class Unreachable(Refusal):
    """Syncthing cannot be asked: its config.xml is not found or not read, its GUI listens on no loopback
    address, or it does not answer as its REST API does."""


def config_file(environ: Mapping[str, str]) -> Path | None:
    """Syncthing's own config.xml, found as Syncthing finds it by default (lib/locations,
    `darwinConfigDataDir` and `unixConfigDir`, at v2.1.7, d6d0181, as at v1.27.0 and main): on macOS in
    `~/Library/Application Support/Syncthing`; on Linux in `$XDG_CONFIG_HOME/syncthing` when that is set, then
    `~/.config/syncthing` (where an install before 1.27 keeps it), each only when it holds one, else in
    `$XDG_STATE_HOME/syncthing` when that is an absolute path, else in `~/.local/state/syncthing`. Each is
    cleaned as Go's `filepath.Join` cleans it, lexically (`os.path.normpath`), so a `..` drops the name before
    it whether that is there or a link, and looked at by lstat, as Syncthing does, so a link to nothing is the
    one found, and reading it refuses. Only one not there is passed by: one steward cannot look at refuses
    (`filesystem.unlooked`), so an older config.xml beyond it is never asked in its place (DESIGN §6.6)."""
    home = Path(environ.get("HOME") or Path.home())
    if sys.platform == "darwin":
        found = [home / "Library" / "Application Support" / "Syncthing"]
    else:
        config, state = environ.get("XDG_CONFIG_HOME"), Path(environ.get("XDG_STATE_HOME", ""))
        found = [Path(config, "syncthing")] if config else []
        state = state if state.is_absolute() else home / ".local" / "state"
        found += [home / ".config" / "syncthing", state / "syncthing"]
    for file in (Path(os.path.normpath(folder / "config.xml")) for folder in found):
        try:
            file.lstat()
        except OSError as error:
            filesystem.unlooked(error, Unreachable)
            continue
        return file
    return None


def rest(
    environ: Mapping[str, str],
    path: str,
    *,
    post: bool = False,
    patch: bool = False,
    body: object = None,
    **query: str,
) -> object:
    """What Syncthing's REST API answers to `path` with `query`, and `body` sent as JSON, as JSON (None for an
    empty answer). The API key is read from config.xml for this call alone and sent only to a loopback
    address, never printed, logged or put in argv; a GUI that listens on any other address refuses, naming
    it. Unreachable for whatever stops the call, within TIMEOUT, or WALK_WAIT for one of the WALKS."""
    import http.client  # here alone, as every command loads this module (`bin/steward`)
    import ssl

    timeout = WALK_WAIT if path in WALKS else TIMEOUT
    file = config_file(environ)
    if file is None:
        raise Unreachable("Syncthing's config.xml is not found, so steward cannot ask Syncthing")
    try:
        gui = ElementTree.parse(file).getroot().find("gui")
        address, key = gui.findtext("address", "").strip(), gui.findtext("apikey", "").strip()
        tls = gui.get("tls") == "true"
    except (OSError, ElementTree.ParseError, AttributeError) as error:
        cannot = Marked((f"steward cannot read Syncthing's {file}",))
        raise Unreachable(*cannot.marked("The system said", Written(str(error)))) from None
    host, _, port = address.rpartition(":")
    host = UNSPECIFIED.get(host.strip("[]"), host.strip("[]"))
    try:
        loopback = host == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = False
    if not (loopback and port.isdigit() and key):
        refused = Marked(
            ("Syncthing's GUI address is no loopback address with an API key, so steward sends it no key",)
        )
        raise Unreachable(*refused.marked("Its address", Written(address)))
    if tls:  # Syncthing's own certificate, self-signed, on a loopback address
        connection = http.client.HTTPSConnection(
            host, int(port), timeout=timeout, context=ssl._create_unverified_context()
        )
    else:
        connection = http.client.HTTPConnection(host, int(port), timeout=timeout)
    verb = "POST" if post else "PATCH" if patch else "GET"
    called = f"{verb} {path}"
    try:
        target = f"{path}?{urllib.parse.urlencode(query)}" if query else path
        headers = {"X-API-Key": key} | ({} if body is None else {"Content-Type": "application/json"})
        data = None if body is None else json.dumps(body)
        connection.request(verb, target, body=data, headers=headers)
        answer = connection.getresponse()
        body = answer.read()
    except (OSError, http.client.HTTPException) as error:
        silent = Marked((f"Syncthing does not answer {called}",))
        raise Unreachable(*silent.marked("The system said", Written(str(error)))) from None
    finally:
        connection.close()
    if answer.status != 200:
        said = Written(body.decode(errors="replace").strip())
        raise Unreachable(
            *Marked((f"Syncthing answered {called} with HTTP {answer.status}",)).marked("It said", said)
        )
    try:
        return json.loads(body) if body.strip() else None
    except ValueError:
        raise Unreachable(f"Syncthing answered {called} with no JSON") from None
    except RecursionError:  # Python's reader recurses per level, the C one too on Python 3.11
        raise Unreachable(f"Syncthing answered {called} with JSON nested deeper than steward reads") from None
