"""The agent vault through `keepassxc-cli` (`KeePassXC`), which the agent answers each request with, and
whether the project has a vault here yet (`unmade`)."""

from __future__ import annotations

import base64
import contextlib
import csv
import datetime
import io
import os
import re
import stat
import tempfile
import threading
import time
import uuid
import xml.etree.ElementTree as ET
from collections.abc import Callable
from pathlib import Path

from steward import (
    events,
    lanerecord,
    lanes,
    safefiles,
    secretrequest,
    secretsocket,
    secrettool,
    totpcode,
)
from steward.config import Config
from steward.filesystem import probe
from steward.refusals import Marked, Refusal, Refused, Written

COLUMNS = ("Group", "Title", "Last Modified", "TOTP")  # what the agent reads of an export

# The attributes, matched as keepassxc-cli matches them, regardless of case, that hold an entry's TOTP secret
# in KeePassXC 2.8 (`Entry::updateTotp`): `otp`, the legacy `TOTP Settings` (an otpauth URI, KeeOTP's form
# or a period beside `TOTP Seed`) and KeePass 2.x's `TimeOtp-Secret-Base32`. No read hands them out
SEEDS = ("otp", "totp seed", "totp settings", "timeotp-secret-base32")
# Each field `set` writes as an attribute through an import (`KeePassXC._attribute`), as keepassxc-cli takes
# none on stdin and a value never goes in argv: the attribute's key, whether KeePassXC protects it, and each
# attribute it replaces, matched regardless of case. The URL holds no secret, as KeePassXC publishes it on the
# desktop path (DESIGN §6.5), but the MCP catalog reads it (#661)
ATTRIBUTES = {totpcode.TOTP: ("otp", True, SEEDS), "url": ("URL", False, ("url",))}
WRITTEN = ("password", *ATTRIBUTES)  # every field `set` writes, so every one the MCP catalog may read (`mcp`)
VAULT = Path("vault", "agents.kdbx")  # below the root
UNMADE = (  # what resume and doctor say while `unmade`
    "the project has no vault here yet, so no lane reads a secret; where no other machine has one, the owner "
    "makes it with `steward secret create` at their own terminal"
)

CR = (b"\r", b"&#13;")  # as an XML export of keepassxc-cli's holds it, and as XML keeps it
# In UTF-8, each character that export drops (`KdbxXmlWriter::stripInvalidXml10Chars`)
DROPPED = re.compile(rb"[\0-\x08\x0b\x0c\x0e-\x1f\x7f]|\xc2[\x80-\x84\x86-\x9f]|\xef\xbf[\xbe\xbf]")

# A request's kind and what it may hold beside it and its lane: any other refuses by name (#664)
KINDS = {"reads": ("file", "reveal"), "list": (), "write": ("value", *ATTRIBUTES)}


def unmade(root: Path) -> bool:
    """Whether nothing is at the vault's path, not even a link to nothing: what resume, doctor and `create`
    ask (#584). A path steward cannot look at refuses (`filesystem.probe`), as does a folder that is a link to
    nothing, such as one on a disk not mounted, through which any look finds nothing."""
    vault = root / VAULT
    if probe(stat.S_ISLNK, vault.parent, follow=False) and not probe(lambda mode: True, vault.parent):
        raise Refused(
            f"{vault.parent} is a link to nothing, so steward cannot tell whether the project has a vault; "
            "restore what it links to"
        )
    return not probe(lambda mode: True, vault, follow=False)


def _saved(version: ET.Element) -> datetime.datetime:
    """When the `version` of an entry in an XML export was saved, to the second: in ISO 8601 or, where the
    vault is KDBX 4, in base64 of the seconds since the year 1."""
    text = version.findtext("Times/LastModificationTime") or ""
    if "-" in text:
        return datetime.datetime.fromisoformat(text)
    seconds = int.from_bytes(base64.b64decode(text), "little")
    return datetime.datetime(1, 1, 1, tzinfo=datetime.UTC) + datetime.timedelta(seconds=seconds)


def _versions(entry: ET.Element) -> list[datetime.datetime]:
    """When each version of an `entry` in an XML export was `_saved`: its history's in its order, then its
    own."""
    return [_saved(version) for version in (*entry.iterfind("History/Entry"), entry)]


def _pass(saved: list[datetime.datetime], by: float) -> None:
    """Wait until the clock has passed each second an entry's versions were `saved` in, so that a write of
    steward's never makes two of one second, which `KeePassXC._lost` refuses. One saved past the deadline
    `by`, as by a skewed clock, needs no wait, as no call of the request lasts that long."""
    ahead = [each.timestamp() - time.time() for each in saved]
    time.sleep(max([0, *(left + 1 for left in ahead if left < by - time.monotonic())]))


def _found(group: ET.Element, path: str, above: str = "") -> ET.Element | None:
    """The entry at `path` in the XML export's `group`, whose own path is `above`, by keepassxc-cli's rule
    (`Group::findEntryByPathRecursive`), so each of its commands means this entry, whatever names hold a `/`:
    the first whose group names and title, joined by `/`, are `path`, a group's entries before its groups."""
    for entry in group.iterfind("Entry"):
        if above + entry.findtext("String[Key='Title']/Value", "") == path:
            return entry
    for below in group.iterfind("Group"):
        found = _found(below, path, f"{above}{below.findtext('Name', '')}/")
        if found is not None:
            return found
    return None


class KeePassXC:
    """The agent vault (`<root>/vault/agents.kdbx`) through `keepassxc-cli`, with the password the
    agent holds, on its stdin, and, for an old vault that still needs it, the machine's key file
    (`<root>/local/keys/agents.keyx`, never synced): `call` alone decides which. Made at unlock: its
    prefix and tool are project.toml's then, so a caller cannot widen or replace them."""

    name = secrettool.KEEPASSXC_CLI

    def __init__(self, project: Config):
        self.path = secrettool.tool_path(self.name, "keepassxc_cli", project.keepassxc_cli)
        self.root, self.prefix = project.root, project.agent_prefix
        self.vault, self.password = self.root / VAULT, b""
        self.key_file: Path | None = self.root / "local" / "keys" / "agents.keyx"  # None: it never needs one
        self.keyed = False  # whether the key file opened it last
        self.live: Callable[[], bool] = lambda: True  # `answer`'s, for the request it answers

    def answer(self, request: dict, live: Callable[[], bool], by: float, held: int | None = None) -> dict:
        """A caller's request: the values of entries' fields, its current TOTP code for the field `totp` and
        never a TOTP secret (SEEDS), a group's names, modified times and TOTP marks, or an entry's field
        written (WRITTEN), each logged by name before the read or the write, with the lane the caller
        names, each call of it ended by the deadline `by`. No call starts once `live()` fails, as the agent's
        session or idle hour ended: the answer then holds fewer values or no names; `secretagent.serve` sends
        none. A read marked `fd` puts its value in a file the agent makes before the event
        (`secretrequest.unnamed_file`), in a folder no lane may write, and `secretagent.serve` sends its
        descriptor with the answer: its caller never writes there. The file a `get` made, which the caller
        sent open on `held`, is recorded after the event (`secretrequest.recorded`). A request of no kind it
        serves, or holding what its kind does not (KINDS), refuses by those names."""
        self.live = live
        kind = next((name for name in KINDS if name in request), None)
        unknown = sorted(map(str, set(request) - {"lane", kind, *KINDS.get(kind, ())}))
        if kind is None or unknown:
            refused = Marked(("refused: the vault's agent serves no request of these names",))
            raise Refusal(*refused.marked("The request names", Written(", ".join(unknown))))
        lane = request["lane"]
        if lane is not None and not lanerecord.NAME.fullmatch(secretrequest.text(lane)):
            raise ValueError("a request names no lane")
        if "list" in request:
            group = secretrequest.text(request["list"])
            secretrequest.allowed(self.prefix, f"{group}/", "group")
            events.append(
                self.root, "secret.list", actor=lanes.actor(lane), data={"group": group}, environ=os.environ
            )
            rows = self._rows("group", group, by) if live() else []
            names = [[modified, path, *([totpcode.TOTP] if totp else [])] for path, modified, totp in rows]
            return {"names": [name for name in names if name[1].startswith(f"{group}/")]}
        if "write" in request:
            entry = secretrequest.text(request["write"])
            field = next((name for name in ATTRIBUTES if name in request), "password")
            value = secretrequest.text(request[field if field in ATTRIBUTES else "value"])
            secretrequest.allowed(self.prefix, entry, "entry")
            # Its form refuses before the event
            value = totpcode.stored(entry, value) if field == totpcode.TOTP else value
            data = {"entry": entry, "field": field}
            events.append(self.root, "secret.write", actor=lanes.actor(lane), data=data, environ=os.environ)
            if not live():
                return {}
            if field in ATTRIBUTES:
                self._attribute(entry, field, value, by)
            else:
                self._write(entry, value, by)
            return {}
        kind, data = secretrequest.logged(request)
        for read in data["reads"]:
            secretrequest.allowed(self.prefix, read["entry"], "entry")
            if read["field"].casefold() in SEEDS:
                refused = (
                    f"refused: no read hands out a TOTP secret; `steward secret {totpcode.TOTP}` "
                    "prints its code"
                )
                raise Refusal(*Marked((refused,)).marked("The field", Written(read["field"])))
        filed = [read.get("fd") is True for read in request["reads"]]
        files = [
            secretrequest.unnamed_file(secretsocket.agent_folder(self.root)) for _ in range(filed.count(True))
        ]
        events.append(self.root, kind, actor=lanes.actor(lane), data=data, environ=os.environ)
        if "file" in data:
            secretrequest.recorded(self.root, data["file"], held)
        values, made = [], iter(files)
        for read, fd in zip(data["reads"], filed, strict=True):
            if not live():
                break
            if read["field"].casefold() == totpcode.TOTP:
                said = self._code(read["entry"], by).encode()
            else:
                entry, shown = read["entry"], ["show", "-s", "-a", read["field"]]
                said = self.call(shown, [entry], "entry", entry, by).removesuffix(b"\n")  # its line break
            if fd:
                secretrequest.filled(next(made), said)
            else:
                values.append(os.fsdecode(said))
        return {"values": values, "files": files}

    def _write(self, entry: str, value: str, by: float) -> None:
        """Make `value` the entry's password: `edit -p` keeps the one it replaces in the entry's history; an
        entry the vault lacks `add -p` makes in its path's group, which must exist. Each reads the value as
        the line after the vault's password, and starts only while `self.live()` holds, as the export did
        (`answer`)."""
        found = _found(self._export(entry, by).find("Root/Group"), entry)
        if found is not None:
            _pass(_versions(found), by)
        if self.live():
            command = "add" if found is None else "edit"
            self.call([command, "-p"], [entry], "entry", entry, by, value.encode() + b"\n")

    def _export(self, entry: str, by: float) -> ET.Element:
        """The vault's XML export, read for `entry`. The tool writes a CR as it is, which XML would read as a
        line feed."""
        return ET.fromstring(self.call(["export", "-f", "xml"], [], "entry", entry, by).replace(*CR))

    def _code(self, entry: str, by: float) -> str:
        """The entry's current TOTP code (`totpcode.code`), from the secret the export shows for it (`_rows`):
        an otpauth URI, KeePassXC's own reading of whichever form it keeps the secret in. An entry the export
        lacks, one without a secret and one whose secret is malformed each refuse, naming it and why."""
        found = [totp for path, _, totp in self._rows("entry", entry, by) if path == entry]
        why = "the vault holds no such entry"
        if found and not found[0]:
            why = (
                "the entry has no TOTP secret, which "
                f"`steward secret set <entry> --field {totpcode.TOTP}` stores"
            )
        elif found:
            try:
                return totpcode.code(found[0], time.time())
            except ValueError as error:  # its words are steward's (`totpcode._otp`)
                why = f"the entry's TOTP secret is malformed: {error}"
        raise Refusal(*Marked((f"refused: {why}",)).marked("The entry", Written(entry)))

    def _attribute(self, entry: str, field: str, value: str, by: float) -> None:
        """Make `value` the entry's `field` as KeePassXC's own setup keeps it (ATTRIBUTES), and change nothing
        else: the URL in `URL`; a TOTP secret, an otpauth URI, in the protected attribute `otp`, dropping
        every other attribute that holds a secret (SEEDS): KeePassXC reads the legacy `TOTP Settings` first,
        and an old secret must not stay beside the new one. keepassxc-cli writes no attribute, so the agent
        exports the vault as XML, sets it on the entry with a later modified time, imports that into a vault
        of its own, which the same password alone opens, and merges that in: the merge takes the newer entry
        whole, keeping the one it replaces in the entry's history, and the vault its kind. It would take this
        copy over a newer one a sync or the app saved since the export too, so a vault that changed since
        refuses (`call`). It rebuilds the history of each entry it is given, dropping versions
        (`_lost`), so it is given this entry alone, without its history, which the vault keeps. The
        export of a KDBX 4 vault holds no attachment's content, so the agent reads each of the entry's first.
        All that reaches the import through a pipe alone, never a file, whose blocks would keep it in plain
        text after its unlink; the imported vault is in a folder of its own beside the socket, removed after.
        An entry the export lacks refuses: `set` makes one with its password. Each call starts only while
        `self.live()` holds, as the export did (`answer`)."""
        exported = self.vault.read_bytes()
        tree = self._export(entry, by)
        found = _found(tree.find("Root/Group"), entry)
        if found is None:
            refused = "refused: the vault holds no such entry; `steward secret set` makes it with a password"
            raise Refusal(*Marked((refused,)).marked("The entry", Written(entry)))
        if not self.live():
            return
        saved = _versions(found)
        why = self._lost(entry, found, int(tree.findtext("Meta/HistoryMaxItems")), saved, by)
        if why:
            refused = f"refused: {why}; open the entry in the KeePassXC app and set the field there"
            raise Refusal(*Marked((refused,)).marked("The entry", Written(entry)))
        for group in list(tree.iter("Group")):
            for other in group.findall("Entry"):
                if other is not found:
                    group.remove(other)
        for history in found.findall("History"):
            found.remove(history)
        for attachment in found.iterfind("Binary"):
            if not self.live():
                return
            # Its own `--stdout` garbles what is not text; `--` as a name may start with a dash
            after = [entry, attachment.findtext("Key") or "", "/dev/stdout"]
            content = self.call(["attachment-export", "--"], after, "entry", entry, by)
            held = attachment.find("Value")
            held.attrib.clear()  # its reference to a content the export lacks
            held.text = base64.b64encode(content).decode()
        key, protected, replaced = ATTRIBUTES[field]
        for string in found.findall("String"):
            if (string.findtext("Key") or "").casefold() in replaced:
                found.remove(string)
        added = ET.SubElement(found, "String")
        ET.SubElement(added, "Key").text = key
        ET.SubElement(added, "Value", {"ProtectInMemory": "True"} if protected else {}).text = value
        _pass(saved, by)
        modified = max(max(saved) + datetime.timedelta(seconds=1), datetime.datetime.now(datetime.UTC))
        found.find("Times/LastModificationTime").text = modified.strftime("%Y-%m-%dT%H:%M:%SZ")
        xml, (read, write) = ET.tostring(tree).replace(*CR), os.pipe()
        with (
            open(read, "rb") as source,
            open(write, "wb") as pipe,
            tempfile.TemporaryDirectory(dir=secretsocket.agent_folder(self.root)) as made,
        ):

            def fed() -> None:
                with contextlib.suppress(BrokenPipeError), pipe:  # an import that ended reads no more
                    pipe.write(xml)

            feeder = threading.Thread(target=fed)  # the XML may be more than the pipe holds
            feeder.start()
            imported = str(Path(made, "entry.kdbx"))
            argv = [self.path, "import", "-q", "-p", f"/dev/fd/{read}"]
            try:
                if self.live():  # import reads the password twice, as typed and repeated
                    secrettool.called(
                        self.name, [*argv, imported], self.password * 2, "entry", entry, by, "write", (read,)
                    )
            finally:
                source.close()  # so a write the import never read ends, and the thread with it
                feeder.join()
            if self.live():  # merge reads the vault's password, then the imported one's
                self.call(["merge"], [imported], "entry", entry, by, self.password, exported)

    def _lost(
        self, entry: str, found: ET.Element, most: int, saved: list[datetime.datetime], by: float
    ) -> str:
        """What of the `entry`, which the export shows as `found`, `_attribute` would lose, where the app
        loses nothing; empty for nothing. KeePassXC's `Merger::mergeHistory` keeps no version where the vault
        keeps 1 history item an entry (`most`) or any number, which is below 0, and else one for each second
        they were `saved` in; at 0 the app keeps none either. And the export drops each control character of
        a protected value (DROPPED), a title's too, so another entry may then show at this path: the entry
        the tool itself finds there tells."""
        if most == 1 or most < 0:
            kept = "1 history item" if most == 1 else "any number of history items"
            return (
                f"the vault keeps {kept} an entry, with which keepassxc-cli would drop every earlier version"
            )
        if most and len(set(saved)) < len(saved):
            return "two versions of the entry were saved in one second, of which keepassxc-cli would drop one"
        strings = [each for each in found.iterfind("String") if each.find("Value").get("ProtectInMemory")]
        read = [part for key in ("Uuid", *(each.findtext("Key") for each in strings)) for part in ("-a", key)]
        shown = self.call(["show", "-s", *read], [entry], "entry", entry, by)
        shows = f"{{{uuid.UUID(bytes=base64.b64decode(found.findtext('UUID')))}}}\n".encode()
        if not shown.startswith(shows) or DROPPED.search(shown):
            return (
                "a value of the entry, or a title in the vault, holds a control character, which "
                "keepassxc-cli would drop"
            )
        return ""

    def _rows(self, what: str, name: str, by: float) -> list[tuple[str, str, str]]:
        """Each entry's path, modified time and TOTP secret, an otpauth URI or empty. `show` and `ls` print no
        time, so this reads the vault's CSV export, values too, into the agent, and keeps only these from it.
        An entry whose title holds a `/` is left out: its path would read as one in a group below (DESIGN
        §6.5). An export that does not parse refuses in words of steward's alone, quoting none of it."""
        said = self.call(["export", "-f", "csv"], [], what, name, by)
        csv.field_size_limit(max(len(said), csv.field_size_limit()))  # a Notes field may hold a PEM bundle
        try:
            rows = csv.DictReader(io.StringIO(said.decode(errors="replace")))
            if not set(COLUMNS) <= set(rows.fieldnames or ()):
                raise csv.Error
            listed = [[row[column] for column in COLUMNS] for row in rows]
            if any(None in row for row in listed):  # a row short of a column
                raise csv.Error
        except csv.Error:
            raise Refusal(
                f"refused: the CSV {self.name} exported does not hold {', '.join(COLUMNS)} in every row"
            ) from None
        # Each path without the root group's name, which the export writes first
        return [
            ("/".join([*parent.split("/")[1:], title]), modified, totp)
            for parent, title, modified, totp in listed
            if "/" not in title
        ]

    def call(
        self,
        command: list[str],
        after: list[str],
        what: str,
        name: str,
        by: float,
        entered: bytes = b"",
        exported: bytes | None = None,
    ) -> bytes:
        """What `keepassxc-cli <command> -q … <vault> <after>` printed by `by`, the password on its stdin and
        then what is `entered`, the value `edit` and `add` write (`secrettool.called`). Each call finds which
        kind the vault is, as a sync may change it under a running agent: opened by its password alone, or
        with the key file too, where one is here (`keyless`), first as it last opened. The tool exits 1 for
        the wrong kind as for a wrong password or an entry it lacks, and then has written nothing, so each
        such exit is tried the other way, once, while `self.live()` holds. Where no key file is here, `ls`
        tells an entry the vault lacks from a vault that does not open, whose refusal names each cause. A
        `merge` starts, each way, only while the vault is, byte for byte, the one that was `exported`."""
        verb = "write" if command[0] in ("edit", "add", "mkdir", "merge") else "read"
        keyless = self.keyless()
        for keyed in (self.keyed, not self.keyed) if self.key_file and not keyless else (False,):
            if exported is not None and self.vault.read_bytes() != exported:
                why = "the vault changed while steward read it, so nothing was written; run it again"
                raise Refusal(*Marked((f"refused: {why}",)).marked(f"The {what}", Written(name)))
            key = ["-k", str(self.key_file)] if keyed else []
            argv = [self.path, command[0], "-q", *key, *command[1:], str(self.vault), *after]
            try:
                said = secrettool.called(self.name, argv, self.password + entered, what, name, by, verb)
            except secrettool.Exited as error:
                refused = error
            else:
                self.keyed = keyed
                return said
            if not self.live():
                raise refused
        if keyless and what == "vault":
            raise secrettool.Exited(refused.code, *Marked(refused.args).then(keyless))
        if keyless:
            self.call(["ls"], [], "vault", str(self.vault), by)
        raise refused

    def keyless(self) -> str:
        """What the refusal of a vault that does not open adds where no key file steward can use is here:
        missing, empty (by its size, never a read) or one it cannot open. The tool's exit 1 tells none of
        the causes it names from another."""
        if self.key_file is None:
            return ""
        with contextlib.suppress(OSError), open(safefiles.regular(self.key_file, os.O_RDONLY), "rb") as key:
            if os.fstat(key.fileno()).st_size:
                return ""
        return (
            "; the password may be wrong, the vault may be missing, damaged or unreadable, or it may be an "
            f"old one that needs its key file: then copy that to {self.key_file}, mode 600, from a machine "
            "that has it"
        )
