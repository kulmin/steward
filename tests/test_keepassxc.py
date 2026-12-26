"""The vault through `keepassxc-cli` (`keepassxc`): what the agent reads and writes with it, an entry's TOTP
code included, by the deadline its caller sends, and never once its session or idle hour ended."""

import os
import subprocess
import time

import pytest
import secretfixtures
from helpers import CHECKOUT, TIMEOUT, soon, steward
from lanefixtures import build
from secretagentfixtures import keepassxc, unlocked
from secretfixtures import (
    ALONE,
    KEYED,
    PASSWORD,
    PIPEFUL,
    READ,
    SEED,
    SHAPED,
    TOKEN,
    VALUE,
    configure,
    keyfile,
    kinds,
    logged,
)
from systemfixtures import write_script
from wording import keyless

from steward import cli, config, secretagent, secretsocket
from steward.keepassxc import KeePassXC
from steward.refusals import Refusal
from steward.scrub import SecretError

# The fixture of secret's tests
vault = secretfixtures.vault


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
