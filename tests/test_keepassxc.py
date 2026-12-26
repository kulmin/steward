"""The vault through `keepassxc-cli` (`keepassxc`): what the agent reads and writes with it, an entry's TOTP
code included, by the deadline its caller sends, and never once its session or idle hour ended."""

import datetime
import os
import re
import subprocess
import time
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
import secretfixtures
from helpers import CHECKOUT, TIMEOUT, soon, steward
from lanefixtures import build
from secretagentfixtures import keepassxc, nowhere, unlocked
from secretfixtures import (
    ALONE,
    KEYED,
    PASSWORD,
    READ,
    SEED,
    SHAPED,
    TOKEN,
    VALUE,
    configure,
    ended,
    given,
    keyfile,
    kinds,
    logged,
    secret_events,
)
from systemfixtures import write_script
from wording import keyless

from steward import cli, config, secretagent, secretsocket
from steward.keepassxc import KeePassXC
from steward.refusals import Refusal
from steward.scrub import SecretError

# The fixture of secret's tests
vault = secretfixtures.vault


# The fake vault's export as `keepassxc-cli export -f xml` prints it: agents/app/api alone, with a Notes
# field more than a pipe holds (64 KiB), so an import that reads none of it leaves the pipe's writer blocked
PIPEFUL = (
    "<KeePassFile><Root><Group><Name>Root</Name><Group><Name>agents</Name><Group><Name>app</Name><Entry>"
    f"<String><Key>Title</Key><Value>api</Value></String><String><Key>Notes</Key><Value>{'n' * 200000}"
    "</Value></String><Times><LastModificationTime>2026-10-01T10:00:00Z</LastModificationTime></Times>"
    "</Entry></Group></Group></Group></Root></KeePassFile>"
)


@pytest.mark.parametrize(
    "request_",
    [
        {"reads": [{"entry": f"agents/app/{TOKEN}", "field": "password"}], "lane": None},
        {"list": f"agents/app/{TOKEN}", "lane": None},
        {"write": f"agents/app/{TOKEN}", "value": VALUE, "lane": None},
    ],
    ids=["run", "list", "set"],
)
def test_the_agent_reads_nothing_when_the_log_refuses_the_event(vault, project, request_):
    # The agent writes each request's event before any read or write: a name under the prefix that no event
    # may hold refuses, and nothing is read or written, the export neither.
    configure(project, "keepassxc")
    with pytest.raises(SecretError):
        KeePassXC(config.load(project)).answer(request_, lambda: True, time.monotonic() + secretsocket.WAIT)
    assert not vault.exists()


@pytest.mark.parametrize(
    "request_, lives, calls",
    [
        ({"write": "agents/app/new", "value": VALUE}, 1, ["edit"]),
        ({"write": "agents/app/api", "totp": SEED}, 1, ["export"]),
        ({"write": "agents/app/api", "totp": SEED}, 2, ["export", "import"]),
    ],
    ids=["password, after edit", "TOTP secret, after the export", "TOTP secret, after the import"],
)
def test_a_write_starts_no_call_once_the_session_ended_during_the_last(
    vault, project, tmp_path, request_, lives, calls
):
    # `edit` refuses a missing entry; the session ended while it ran, so `add` never starts. A TOTP secret's
    # write, likewise, starts neither its import nor its merge once the session ended during the call before;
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
    assert [line.split()[1] for line in vault.read_text().splitlines()] == ["export", "import"]
    assert not list((project / "local" / "secret").iterdir())


@pytest.mark.parametrize(
    "request_, answer",
    [
        (READ, {"values": [], "files": []}),
        ({"list": "agents/app", "lane": None}, {"names": []}),
        ({"write": "agents/app/api", "value": VALUE, "lane": None}, {}),
    ],
    ids=["run", "list", "set"],
)
def test_the_agent_reads_nothing_once_its_session_or_idle_hour_ended(vault, project, request_, answer):
    # Once `live()` fails, as after the session's end or the idle hour, no keepassxc-cli call starts for a
    # request, the list's export and a write neither.
    configure(project, "keepassxc")
    assert (
        KeePassXC(config.load(project)).answer(request_, lambda: False, time.monotonic() + secretsocket.WAIT)
        == answer
    )
    assert not vault.exists()


def test_a_keepassxc_read_that_never_answers_reaches_the_caller_as_the_agent_s_refusal(
    vault, project, tmp_path, monkeypatch, capfd
):
    # The agent and its caller wait alike, but the agent ends a request's keepassxc-cli calls MARGIN seconds
    # before the caller's wait ends: so a read that never answers (`held`, which nothing writes) reaches the
    # caller as the agent's refusal, naming the tool and the entry, not as a socket that went quiet.
    configure(project, "keepassxc")
    monkeypatch.setattr(secretsocket, "WAIT", secretagent.MARGIN + 1)
    os.mkfifo(tmp_path / "held")
    with unlocked(project, tmp_path, wait=secretsocket.WAIT):
        assert cli.main(["secret", "run", "--env", "T=agents/app/held", "--", str(tmp_path / "cmd")]) == 1
    assert capfd.readouterr() == (
        "",
        "steward secret run: refused: keepassxc-cli gave no answer in time; it may be "
        "locked or waiting on a prompt. The entry: agents/app/held\n",
    )


def test_a_keepassxc_read_while_a_lease_push_is_in_flight_still_reaches_the_caller_as_the_agent_s_refusal(
    vault, project, tmp_path, fake_bin, monkeypatch, made, capfd
):
    # No writer holds the log's lock across a network call: so the agent logs a read at once while this host's
    # lease release waits in origin (`entered`, until the row writes `go`), and a read that never answers
    # (`held`) still reaches the caller as the agent's refusal, naming the tool and the entry, not as a socket
    # that went quiet. The release lands once, after it.
    lab = build(project, tmp_path, fake_bin, monkeypatch, made / "lab")  # its host holds the lease
    configure(project, "keepassxc")
    entered, go = tmp_path / "entered", tmp_path / "go"
    write_script(
        lab.origin / "hooks" / "pre-receive",
        f'touch "{entered}"\nfor _ in $(seq 600); do [ -e "{go}" ] && exit 0; sleep 0.05; done; exit 1',
    )
    monkeypatch.setattr(secretsocket, "WAIT", secretagent.MARGIN + 1)
    os.mkfifo(tmp_path / "held")
    release = [CHECKOUT / "bin" / "steward", "lease", "release"]
    with (
        unlocked(project, tmp_path, wait=secretsocket.WAIT),
        subprocess.Popen(release, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as released,
    ):
        try:
            soon(entered.exists, "the release's push at origin")
            code = cli.main(["secret", "run", "--env", "T=agents/app/held", "--", str(tmp_path / "cmd")])
        finally:
            go.touch()
        assert released.wait(timeout=TIMEOUT) == 0, released.communicate()
    assert (code, capfd.readouterr()) == (
        1,
        (
            "",
            "steward secret run: refused: keepassxc-cli gave no answer in time; it may be locked or waiting "
            "on a prompt. The entry: agents/app/held\n",
        ),
    )
    assert [event["kind"] for event in kinds(project)].count("lease.released") == 1


def test_a_request_s_reads_share_its_deadline(vault, project, tmp_path):
    # Every keepassxc-cli call of one request ends by the deadline it was given, so a read after one that
    # answered (`held`, which nothing writes, after `api`) is refused at that deadline, not later.
    configure(project, "keepassxc")
    os.mkfifo(tmp_path / "held")
    agent = KeePassXC(config.load(project))
    agent.password = PASSWORD.encode() + b"\n"
    reads = [{"entry": entry, "field": "password"} for entry in ("agents/app/api", "agents/app/held")]
    start = time.monotonic()
    with pytest.raises(Refusal, match="gave no answer in time"):
        agent.answer({**READ, "reads": reads}, lambda: True, start + 1)
    assert time.monotonic() - start < 10


def test_a_lane_gets_an_entry_s_current_totp_code_and_never_its_secret(vault, project, tmp_path):
    # `secret totp` prints the code alone, which the agent reckons from the secret KeePassXC's export shows
    # for the entry, after a `secret.read` event naming the entry and the field `totp`. An entry without a
    # secret, one whose secret is malformed and one the vault lacks each refuse, naming it and why. No read
    # hands out the secret itself, from any attribute KeePassXC 2.8 reads it from, under any case of its
    # name, and such a read refuses before any event. The field `totp` in any case, as keepassxc-cli matches
    # names, reads the code.
    configure(project, "keepassxc")
    names = ["api", "db/main", "bad", "gone"]
    forms = ("OTP", "TOTP Seed", "TOTP Settings", "TimeOtp-Secret-Base32")  # `Entry::updateTotp` reads them
    with unlocked(project, tmp_path):
        done = [steward("secret", "totp", f"agents/app/{name}", cwd=project) for name in names]
        script = 'printf %s "$C"'
        cased = steward(
            "secret", "run", "--env", "C=agents/app/api:TOTP", "--", "sh", "-c", script, cwd=project
        )
        seeds = [
            steward("secret", "run", "--env", f"S=agents/app/api:{field}", "--", "true", cwd=project)
            for field in forms
        ]
    refused = "steward secret totp: refused: "
    assert [(each.returncode, each.stdout, each.stderr) for each in done] == [
        (0, "755224\n", ""),
        (
            1,
            "",
            f"{refused}the entry has no TOTP secret, which `steward secret set <entry> --field totp` stores. "
            "The entry: agents/app/db/main\n",
        ),
        (
            1,
            "",
            f"{refused}the entry's TOTP secret is malformed: its digits are not 6 to 10. The entry: "
            "agents/app/bad\n",
        ),
        (1, "", f"{refused}the vault holds no such entry. The entry: agents/app/gone\n"),
    ]
    hidden = "refused: no read hands out a TOTP secret; `steward secret totp` prints its code. The field: "
    assert [(each.returncode, each.stdout, each.stderr) for each in seeds] == [
        (1, "", f"steward secret run: {hidden}{field}\n") for field in forms
    ]
    assert (cased.returncode, cased.stdout, cased.stderr) == (0, "755224", "")
    reads = [event["data"]["reads"] for event in kinds(project) if event["kind"] == "secret.read"]
    fields = [(name, "totp") for name in names] + [("api", "TOTP")]
    assert reads == [[{"entry": f"agents/app/{name}", "field": field}] for name, field in fields]
    export = keepassxc(project, "export", "-f", "csv", "")
    assert vault.read_text() == keepassxc(project, "ls", "") + export * len(fields)
    assert SEED.encode() not in logged(project)
    assert not [each for each in done + seeds if SEED in each.stdout + each.stderr]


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
    imported = calls[2].split()[-1]
    assert re.fullmatch(f"keepassxc-cli import -q -p /dev/fd/[0-9]+ {imported}", calls[2])
    assert Path(imported).parent.parent == project / "local" / "secret" and not Path(imported).exists()
    export = keepassxc(project, "export", "-f", "xml", "")
    rest = keepassxc(project, "ls", "") + export + keepassxc(project, "merge", imported) + export
    assert "".join(f"{call}\n" for call in calls[:2] + calls[3:]) == rest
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
    assert calls[2].startswith("keepassxc-cli import ") and url not in vault.read_text()
    assert f"{calls[-1]}\n" == keepassxc(project, "show", "-s", "-a", "URL", "agents/app/api")
    written = [event["data"] for event in secret_events(project) if event["kind"] == "secret.write"]
    assert written == [{"entry": "agents/app/api", "field": "url"}]


@pytest.mark.parametrize("key", ["stays", "goes"])
def test_a_running_agent_opens_the_vault_through_each_change_of_its_kind_a_sync_brings(
    vault, project, tmp_path, key
):
    # The owner unlocked an old vault, which needs its key file. Another machine takes the key file off it, an
    # older version comes back by sync, and it changes again, now while `set` is between its export and its
    # merge: each command goes on with no new unlock, whether the key file stays here or goes with the change.
    # The agent finds the kind once per change and keeps to it, so an old vault costs no second try each time.
    configure(project, "keepassxc")
    kdbx, path = project / "vault" / "agents.kdbx", keyfile(project)
    kdbx.write_bytes(KEYED)
    (tmp_path / "export.xml").write_text(PIPEFUL)
    show = ["show", "-s", "-a", "password", "agents/app/api"]

    def used():
        script = f'printf %s "$X" > "{tmp_path / "got"}"'
        for argv, stdin in (
            (["run", "--env", "X=agents/app/api", "--", "sh", "-c", script], ""),
            (["list", "agents/app"], ""),
            (["set", "agents/app/new"], SHAPED),
            (["set", "agents/app/api", "--field", "url"], "https://dokploy.example/api"),
        ):
            done = steward("secret", *argv, cwd=project, stdin=stdin)
            assert (done.returncode, done.stderr) == (0, ""), argv
        assert (tmp_path / "got").read_text() == VALUE and (tmp_path / "written").read_text() == SHAPED

    with unlocked(project, tmp_path):
        used()
        ls = keepassxc(project, "ls", "") + keepassxc(project, "ls", "", keyed=True)
        assert vault.read_text().startswith(
            ls + keepassxc(project, *show, keyed=True) + "keepassxc-cli export"
        )
        kdbx.write_bytes(ALONE)
        if key == "goes":
            path.unlink()
        used()
        keyfile(project)
        kdbx.write_bytes(KEYED)
        used()
        (tmp_path / "importing").write_text(f"printf alone > {kdbx}\n")  # the export was the old vault's
        used()
        (tmp_path / "importing").write_text(f"printf keyed > {kdbx}\n")
        used()


def test_a_read_from_a_vault_changed_back_with_no_key_file_here_says_so_and_a_missing_entry_does_not(
    vault, project, tmp_path
):
    # keepassxc-cli's exit 1 does not tell an entry the vault lacks from a vault that does not open. With no
    # key file here, steward looks which it is, so a lane that names a wrong entry is sent after no key file.
    configure(project, "keepassxc")
    kdbx, refused = project / "vault" / "agents.kdbx", "steward secret run: refused: keepassxc-cli could not "
    argv = ["secret", "run", "--env", "X=agents/app/gone", "--", "true"]
    with unlocked(project, tmp_path):
        missing = steward(*argv, cwd=project)
        kdbx.write_bytes(KEYED)
        shut = steward(*argv, cwd=project)
    assert missing.stderr == f"{refused}read it (exit 1). The entry: agents/app/gone\n"
    assert shut.stderr == f"{refused}read it (exit 1){keyless(project)}. The vault: {kdbx}\n"
