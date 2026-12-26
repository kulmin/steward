"""`secret set --field totp` and `--field url` (`keepassxc.KeePassXC._attribute`): that one field changes,
through an export, an import and a merge of the entry alone, and nothing else in the vault does."""

import base64
import datetime
import re
import time
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
import secretfixtures
from helpers import steward
from secretagentfixtures import keepassxc, nowhere, unlocked
from secretfixtures import (
    ATTACHED,
    PASSWORD,
    PIPEFUL,
    SEED,
    VALUE,
    configure,
    ended,
    given,
    keyfile,
    logged,
    secret_events,
)

from steward import config, secretsocket
from steward.keepassxc import KeePassXC
from steward.refusals import Refusal

# The fixture of secret's tests
vault = secretfixtures.vault

YEAR_1 = datetime.datetime(1, 1, 1, tzinfo=datetime.UTC)  # what a KDBX 4 vault counts its times from
LATE = datetime.datetime(2999, 1, 1, tzinfo=datetime.UTC)


@pytest.mark.parametrize(
    "request_, lives, calls",
    [
        ({"write": "agents/app/new", "value": VALUE}, 1, ["edit"]),
        ({"write": "agents/app/api", "totp": SEED}, 1, ["export"]),
        ({"write": "agents/app/api", "totp": SEED}, 2, ["export", "attachment-export"]),
        ({"write": "agents/app/api", "totp": SEED}, 3, ["export", "attachment-export", "import"]),
    ],
    ids=["password, after edit", "TOTP secret, after the export", "its attachment", "its import"],
)
def test_a_write_starts_no_call_once_the_session_ended_during_the_last(
    vault, project, tmp_path, request_, lives, calls
):
    # `edit` refuses a missing entry; the session ended while it ran, so `add` never starts. A TOTP secret's
    # write, likewise, starts no later call once the session ended during the one before, its merge included;
    # with no import, the export, more than a pipe holds, has no reader, and the write still ends. Nor does a
    # refused `edit` start again with the key file that is here.
    configure(project, "keepassxc")
    keyfile(project)
    (tmp_path / "export.xml").write_text(PIPEFUL)
    lived = iter([True] * lives)  # live before the first call (and the import), ended after
    by = time.monotonic() + secretsocket.WAIT
    held = KeePassXC(config.load(project))
    held.password = PASSWORD.encode() + b"\n"
    assert ended(lambda: held.answer({**request_, "lane": None}, lambda: next(lived, False), by)) == {}
    assert [line.split()[1] for line in vault.read_text().splitlines()] == calls


@pytest.mark.parametrize(
    "importing, wait, refused",
    [
        ("exit 1", secretsocket.WAIT, "could not write it (exit 1)"),
        ("sleep 60", 2, "gave no answer in time; it may be locked or waiting on a prompt"),
    ],
    ids=["the import refuses at once", "the import is killed at its deadline"],
)
def test_a_totp_write_whose_import_reads_nothing_refuses_and_ends(
    vault, project, tmp_path, importing, wait, refused
):
    # An import that ends without reading the export, more than a pipe holds, at once or killed at the
    # deadline, leaves the pipe's writer no reader: the write still ends, refusing, merges nothing and
    # removes the imported vault's folder. The agent answers one request at a time, so a write that hung
    # there would leave every lane unanswered.
    configure(project, "keepassxc")
    (tmp_path / "export.xml").write_text(PIPEFUL)
    (tmp_path / "importing").write_text(importing)
    held = KeePassXC(config.load(project))
    held.password = PASSWORD.encode() + b"\n"
    request_ = {"write": "agents/app/api", "totp": SEED, "lane": None}
    error = ended(lambda: held.answer(request_, lambda: True, time.monotonic() + wait))
    assert isinstance(error, Refusal)
    assert str(error) == f"refused: keepassxc-cli {refused}. The entry: agents/app/api"
    assert [line.split()[1] for line in vault.read_text().splitlines()] == [
        "export",
        "attachment-export",
        "import",
    ]
    assert not list((project / "local" / "secret").iterdir())


@pytest.mark.parametrize(
    "modified, stamped",
    [("2026-10-01T10:00:00Z", None), ("2999-01-01T00:00:00Z", "2999-01-01T00:00:01Z")],
    ids=["an earlier time", "a later time, as a skewed clock writes"],
)
def test_set_stores_a_totp_secret_as_keepassxc_keeps_it(vault, project, tmp_path, modified, stamped):
    # The owner pipes a bare base32 seed as a site shows it, in lower case and groups. The agent sets it on
    # the entry of the vault's XML export as KeePassXC's own setup does: an otpauth URI in the protected
    # attribute `otp`, dropping the legacy `TOTP Seed` and `TOTP Settings`, which KeePassXC reads first, and
    # KeePass 2.x's `TimeOtp-Secret-Base32`, so no old secret stays beside the new; and
    # with a modified time past both the old one and now, so the merge takes the entry. It imports that,
    # read from a pipe, never a file, though it is more than a pipe holds, with the vault's password alone
    # into a vault beside the socket, merges it in and removes it. The write is logged by entry and
    # field; the seed and the password reach no argv, output or log. A value that holds no TOTP secret
    # refuses before the event, an entry the vault lacks after it, each naming the entry and why.
    configure(project, "keepassxc")
    seeds = (
        '<String><Key>TOTP Seed</Key><Value ProtectInMemory="True">OLD</Value></String>'
        "<String><Key>TOTP Settings</Key><Value>30;6</Value></String>"
        '<String><Key>TimeOtp-Secret-Base32</Key><Value ProtectInMemory="True">OLD</Value></String>'
    )
    stale = PIPEFUL.replace("<Times>", f"{seeds}<Times>").replace("2026-10-01T10:00:00Z", modified)
    (tmp_path / "export.xml").write_text(stale)
    typed = " ".join(SEED.lower()[start : start + 4] for start in range(0, len(SEED), 4))
    with unlocked(project, tmp_path):
        before = int(time.time())
        done = steward("secret", "set", "agents/app/api", "--field", "totp", cwd=project, stdin=f"{typed}\n")
        after = time.time()
        refusals = [
            steward("secret", "set", entry, "--field", "totp", cwd=project, stdin=value)
            for entry, value in (("agents/app/api", "0189"), ("agents/app/new", SEED))
        ]
    assert (done.returncode, done.stdout, done.stderr) == (0, "", "")
    entry = ET.parse(tmp_path / "imported.xml").find("Root/Group/Group/Group/Entry")
    strings = {string.findtext("Key"): string.find("Value") for string in entry.iter("String")}
    assert sorted(strings) == ["Notes", "Title", "otp"]
    otp = (strings["otp"].text, strings["otp"].attrib)
    assert otp == (f"otpauth://totp/api?secret={SEED}", {"ProtectInMemory": "True"})
    stamp = entry.findtext("Times/LastModificationTime")
    at = datetime.datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.UTC).timestamp()
    assert stamp == stamped if stamped else before <= at <= after
    calls = vault.read_text().splitlines()
    imported = calls[3].split()[-1]
    assert re.fullmatch(f"keepassxc-cli import -q -p /dev/fd/[0-9]+ {imported}", calls[3])
    assert Path(imported).parent.parent == project / "local" / "secret" and not Path(imported).exists()
    export = keepassxc(project, "export", "-f", "xml", "")
    attached = keepassxc(project, "attachment-export", "--", "agents/app/api -key.der /dev/stdout")
    rest = keepassxc(project, "ls", "") + export + attached + keepassxc(project, "merge", imported) + export
    assert "".join(f"{call}\n" for call in calls[:3] + calls[4:]) == rest
    refused = "steward secret set: refused: "
    assert [(each.returncode, each.stdout, each.stderr) for each in refusals] == [
        (
            1,
            "",
            f"{refused}the value holds no TOTP secret: its secret is no base32 key. The entry: "
            "agents/app/api\n",
        ),
        (
            1,
            "",
            f"{refused}the vault holds no such entry; `steward secret set` makes it with a password. The "
            "entry: agents/app/new\n",
        ),
    ]
    writes = [event["data"] for event in secret_events(project) if event["kind"] == "secret.write"]
    assert writes == [{"entry": entry, "field": "totp"} for entry in ("agents/app/api", "agents/app/new")]
    assert SEED.encode() not in logged(project) + vault.read_bytes()
    nowhere(tmp_path, done.stdout, done.stderr)


def test_set_stores_a_url_that_secret_run_reads_back_by_its_field(vault, project, tmp_path):
    # The MCP catalog reads a server's URL from its entry's URL field (`<entry>:URL`), so `set --field url`
    # writes it (#661): as KeePassXC keeps it, in the unprotected attribute `URL`, replacing the old one, by
    # the import that stores a TOTP secret, so the value reaches no argv. The fake vault then serves it, and
    # `run` reads it into the command by that field. The entry's TOTP secret is kept.
    configure(project, "keepassxc")
    url = "https://dokploy.example/api"
    old = "<String><Key>URL</Key><Value>https://old.example</Value></String>"
    old += f'<String><Key>otp</Key><Value ProtectInMemory="True">otpauth://totp/api?secret={SEED}</Value></String>'
    (tmp_path / "export.xml").write_text(PIPEFUL.replace("<Times>", f"{old}<Times>"))
    with unlocked(project, tmp_path):
        done = steward("secret", "set", "agents/app/api", "--field", "url", cwd=project, stdin=f"{url}\n")
        entry = ET.parse(tmp_path / "imported.xml").find("Root/Group/Group/Group/Entry")
        strings = [(string.findtext("Key"), string.find("Value")) for string in entry.iter("String")]
        [stored] = [value for key, value in strings if key == "URL"]
        given(tmp_path, stored.text)
        script = f'printf %s "$X" > "{tmp_path / "got"}"'
        read = steward(
            "secret", "run", "--env", "X=agents/app/api:URL", "--", "sh", "-c", script, cwd=project
        )
    assert [(each.returncode, each.stdout, each.stderr) for each in (done, read)] == [(0, "", "")] * 2
    assert sorted(key for key, _ in strings) == ["Notes", "Title", "URL", "otp"] and stored.attrib == {}
    assert (tmp_path / "got").read_text() == url
    calls = vault.read_text().splitlines()
    assert calls[3].startswith("keepassxc-cli import ") and url not in vault.read_text()
    assert f"{calls[-1]}\n" == keepassxc(project, "show", "-s", "-a", "URL", "agents/app/api")
    written = [event["data"] for event in secret_events(project) if event["kind"] == "secret.write"]
    assert written == [{"entry": "agents/app/api", "field": "url"}]


def test_set_gives_the_merge_the_entry_alone_with_its_attachments_and_no_history(vault, project, tmp_path):
    # A merge replaces the entry whole and rebuilds the history of each entry it is given, losing versions
    # saved in one second; and a KDBX 4 vault's export writes each time in base64 and no attachment's content.
    # So the import holds the one entry, its attachment's content read apart, without its history, which the
    # vault keeps, and with a time past every version's; no other entry, though two of its versions share a
    # second; and the CR of a value, which XML reads as a line feed unless it is escaped (#885).
    configure(project, "keepassxc")
    late = base64.b64encode(int((LATE - YEAR_1).total_seconds()).to_bytes(8, "little")).decode()
    version = f"<Entry><Times><LastModificationTime>{late}</LastModificationTime></Times></Entry>"
    pem = "<String><Key>pem</Key><Value>a\r\nb</Value></String>"
    own = PIPEFUL.replace("<Times>", f"{pem}<History>{version}</History><Times>")
    other = f"<Entry><History>{version * 2}</History></Entry>"
    (tmp_path / "export.xml").write_bytes(own.replace("<Entry><String>", f"{other}<Entry><String>").encode())
    with unlocked(project, tmp_path):
        done = steward("secret", "set", "agents/app/api", "--field", "totp", cwd=project, stdin=SEED)
    assert (done.returncode, done.stderr) == (0, "")
    tree = ET.parse(tmp_path / "imported.xml")
    [entry] = tree.iter("Entry")
    held = entry.find("Binary/Value")
    assert (base64.b64decode(held.text), held.attrib) == (ATTACHED, {})
    assert entry.findtext("String[Key='pem']/Value") == "a\r\nb"
    assert entry.findtext("Times/LastModificationTime") == "2999-01-01T00:00:01Z"


@pytest.mark.parametrize(
    "most, second, why",
    [
        (10, "2026-10-01T10:00:00Z", "two versions of the entry were saved in the same second"),
        (-1, "2026-10-01T09:00:00Z", "the vault keeps under 2 history items an entry, or any number"),
        (1, "2026-10-01T09:00:00Z", "the vault keeps under 2 history items an entry, or any number"),
    ],
    ids=["two versions of one second", "a history without a limit", "a history of one"],
)
def test_set_refuses_an_entry_whose_history_a_merge_would_cut(vault, project, tmp_path, most, second, why):
    # keepassxc-cli's merge keeps one version a second, and drops the whole history where the vault's limit
    # is under 2 or none (-1). So `set` refuses before it writes, saying why and the app's step (#885).
    configure(project, "keepassxc")
    version = f"<Entry><Times><LastModificationTime>{second}</LastModificationTime></Times></Entry>"
    export = PIPEFUL.replace("<Times>", f"<History>{version}</History><Times>")
    (tmp_path / "export.xml").write_text(export.replace(">10<", f">{most}<"))
    with unlocked(project, tmp_path):
        done = steward("secret", "set", "agents/app/api", "--field", "totp", cwd=project, stdin=SEED)
    assert (done.returncode, done.stdout) == (1, "")
    assert done.stderr.startswith(f"steward secret set: refused: {why}") and "KeePassXC app" in done.stderr
    assert [line.split()[1] for line in vault.read_text().splitlines()] == ["ls", "export"]
