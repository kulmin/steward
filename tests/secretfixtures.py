"""What the tests of `steward secret` share: the vault fixture, with its fake `secret-tool` and
`keepassxc-cli` and the values they know, and the helpers two or more files use. Each test file binds the
fixtures it takes."""

import base64
import getpass
import json
import os
import re
import select
import signal
import subprocess
import threading

import pytest
from helpers import CHECKOUT, TIMEOUT
from systemfixtures import write_script

from steward import doctor, eventread, process

# Made at run time and shaped like no token the scrub knows, so only construction keeps it out of a record.
VALUE = "correct-horse-" + "battery-staple"
OTHER = "staple-battery-" + "horse-correct"  # the value of the fake vault's second entry, agents/app/db/main
PASSWORD = "tr0ub4dor-" + "and-three"  # the fake vault's, which the fake keepassxc-cli knows by its hex alone
ALONE = bytes.fromhex("03d9a29a67fb4bb5 01000400")  # KDBX 4.1's header: a vault its password alone opens
KEYED = ALONE + b"keyed"  # an old vault, which the fake keepassxc-cli opens with its key file alone
UNLOCKED = (
    "unlocked: the agent holds the vault until `steward secret lock`, an hour without a request, or the "
    "end of this terminal's session\n"
)
# Why an action at the owner's own terminal refuses under an agent's markers (`secretowner.owned`)
SEEN = "a terminal an agent can read would see the vault's password"


def owned(command, why, marker=None):
    """The refusal of `command`, as typed, outside the owner's own terminal: the fix, `why`, and `marker`."""
    fix = "open a terminal outside any agent, `cd` to the project root and run the same command there"
    named = f". The first agent marker: {marker}" if marker else ""
    return f"refused: {fix}; {why}. The command: {command}{named}"


# A token-shaped name, which no event may hold
TOKEN = "ghp_" + "A1b2" * 9
# The value a row of `set`, `get` or `show` gives the fake tools (`given`): token-shaped too, so the scrub
# refuses any record it would reach
SHAPED = "ghp_" + "S3cr" * 9
# The agent's request for the entry the fake vault knows, as `secret run --env T=agents/app/api` sends it
READ = {"reads": [{"entry": "agents/app/api", "field": "password"}], "lane": None}

# RFC 6238's SHA1 test key in base32, and agents/app/api's TOTP secret as KeePassXC exports it: an otpauth
# URI, here with a period that keeps the count at 0 until 2033, so its code is RFC 4226's for count 0
SEED = base64.b32encode(b"12345678901234567890").decode()
OTP = f"otpauth://totp/api?secret={SEED}&period=2000000000"
# The fake vault's entries (group, title, modified, notes, TOTP secret), each holding VALUE as its password;
# and its export as `keepassxc-cli export -f csv` prints it, its root group's name first in each group path
ENTRIES = [
    ("agents/app", "api", "2026-10-01T10:00:00Z", "", OTP),
    ("agents/app", "bad", "2026-10-01T11:00:00Z", "", f"{OTP}&digits=11"),
    ("agents/app/db", "main", "2026-10-02T10:00:00Z", "a\nnote", ""),
    ("agents/app", TOKEN, "2026-10-03T10:00:00Z", "", ""),
    ("agents/apple", "x", "2026-10-04T10:00:00Z", "", ""),
    ("agents/other", "key", "2026-10-05T10:00:00Z", "", ""),
    ("agents", "app/deploy-key", "2026-10-06T10:00:00Z", "", ""),
]
EXPORT = (
    '"Group","Title","Username","Password","URL","Notes","TOTP","Icon","Last Modified","Created"\n'
    + "".join(
        f'"Root/{group}","{title}","u","{VALUE}","","{notes}","{totp}","0","{modified}","2026-09-01T10:00:00Z"\n'
        for group, title, modified, notes, totp in ENTRIES
    )
)

# Its export as `keepassxc-cli export -f xml` prints it: agents/app/api alone, with a Notes field more than a
# pipe holds (64 KiB), so an import that reads none of it leaves the pipe's writer blocked, and an attachment,
# whose content (ATTACHED) the export of a KDBX 4 vault lacks; and that entry's UUID as `show` prints it
UUID = "{30313233-3435-3637-3839-616263646566}"
PIPEFUL = (
    "<KeePassFile><Meta><HistoryMaxItems>10</HistoryMaxItems></Meta><Root><Group><Name>Root</Name><Group>"
    "<Name>agents</Name><Group><Name>app</Name><Entry><UUID>MDEyMzQ1Njc4OWFiY2RlZg==</UUID><String><Key>Title</Key><Value>api</Value></String>"
    f"<String><Key>Notes</Key><Value>{'n' * 200000}</Value></String>"
    '<Binary><Key>-key.der</Key><Value Ref="0"/></Binary>'
    "<Times><LastModificationTime>2026-10-01T10:00:00Z</LastModificationTime></Times>"
    "</Entry></Group></Group></Group></Root></KeePassFile>"
)
ATTACHED = b"\x00\xff\r\nno text"  # which `attachment-export --stdout` would garble


@pytest.fixture
def vault(project, fake_bin, tmp_path, monkeypatch):
    """A project whose agents may read `agents/app/` through Secret Service; fakes of `secret-tool` and
    `keepassxc-cli` in `trusted/`, where project.toml names them, that log their argv: the first knowing
    `/app/api` (the entry `agents/app/api`, as Secret Service serves the `agents` group), the second, which
    keeps its environment in `keepassxc-env`, reading only with PASSWORD on its stdin, with `-k` for a
    vault that is KEYED and without it for any other, and knowing
    `agents/app/api`, `agents/other/key`, `agents/app/held` (once a row writes the FIFO `held`) and the
    export, each entry's value VALUE or the one a row gives (`given`), its UUID and more the file `shown`,
    and any attachment, ATTACHED; both
    know `agents/app/db/main`, whose value is OTHER; it edits `agents/app/api` and adds
    `agents/app/new`, keeping the line after the password in `written`; it exports `export.<format>`; on
    `import`, with the password repeated on the next line, it runs a row's `importing` script first, then
    keeps the XML it reads, from a pipe alone, in `imported.xml` and makes the vault it names, which `merge`
    must find, the imported vault's password on the next line; on `db-create`, with the password repeated on
    the next line, as keepassxc-cli does, it refuses a vault already there, else makes one with KDBX's
    signature; and then, while a file `hold` is there, writes its caller's PID to `caller` and waits; it
    makes any group but `agents/bad`; impostors of both first on PATH, which keep what they are given in
    `impostor` and must never run;
    and a password prompt that fails the row if steward asks in-process; a vault its password alone opens
    (ALONE), no real one, where unlock looks for it. A session bus is set, which says nothing of
    the backend. No agent outlives the row."""
    configure(project, "secret-service")
    trusted, argv, value, written = (
        tmp_path / "trusted",
        tmp_path / "argv",
        tmp_path / "value",
        tmp_path / "written",
    )
    trusted.mkdir()
    given(tmp_path, VALUE)
    located(project, trusted)
    for tool in ("secret-tool", "keepassxc-cli"):
        write_script(fake_bin / tool, f'cat > "{tmp_path / "impostor"}"; exit 1')
    write_script(
        trusted / "secret-tool",
        f'echo "secret-tool $*" >> "{argv}"; case "$*" in\n"lookup Path /app/api") cat "{value}";;\n'
        f'"lookup Path /app/db/main") printf %s {OTHER};; *) exit 1;; esac',
    )
    (tmp_path / "export.csv").write_text(EXPORT)
    (tmp_path / "export.xml").write_text(PIPEFUL)
    (tmp_path / "shown").write_text(f"{UUID}\n")
    (tmp_path / "attached").write_bytes(ATTACHED)
    kdbx = project / "vault" / "agents.kdbx"
    kdbx.parent.mkdir(exist_ok=True)
    kdbx.write_bytes(ALONE)
    write_script(
        trusted / "keepassxc-cli",
        f'echo "keepassxc-cli $*" >> "{argv}"; env > "{tmp_path / "keepassxc-env"}"; IFS= read -r typed\n'
        f'[ "$(printf %s "$typed" | od -An -tx1 | tr -d " \\n")" = "{PASSWORD.encode().hex()}" ] || exit 1\n'
        'key=; if [ "$3" = -k ]; then key="$4"; command="$1"; shift 4; set -- "$command" -q "$@"; fi\n'
        'for last; do case "$last" in */agents.kdbx) opened="$last";; esac; done\n'
        'if grep -qs keyed "$opened"; then [ -n "$key" ] || exit 1; else [ -z "$key" ] || exit 1; fi\n'
        f'case "$*" in "show -q -s -a Uuid "*) cat "{tmp_path / "shown"}"; exit;; esac\n'
        'case "$1 $last" in\n'
        f'"show agents/app/api"|"show agents/other/key") cat "{value}"; echo;;\n'
        f'"show agents/app/held") cat "{tmp_path / "held"}" > /dev/null; cat "{value}"; echo;;\n'
        f'"show agents/app/db/main") echo {OTHER};;\n'
        f'"edit agents/app/api"|"add agents/app/new") IFS= read -r line; printf %s "$line" > "{written}";;\n'
        f'show*|edit*|add*) exit 1;; export*) cat "{tmp_path}/export.$4";;\n'
        f'attachment-export*) cat "{tmp_path / "attached"}" > "$last";;\n'
        'import*) IFS= read -r again; [ "$again" = "$typed" ] || exit 1\n'
        f'[ -e "{tmp_path / "importing"}" ] && . "{tmp_path / "importing"}"\n'
        f'[ -p "$4" ] || exit 1; cat "$4" > "{tmp_path / "imported.xml"}"; : > "$last";;\n'
        'merge*) IFS= read -r again; [ "$again" = "$typed" ] && [ -e "$last" ] || exit 1;;\n'
        f'db-create*) IFS= read -r again; [ "$again" = "$typed" ] && [ ! -e "$last" ] || exit 1\n'
        "printf '\\003\\331\\242\\232\\147\\373\\113\\265' > \"$last\"\n"
        f'if [ -e "{tmp_path / "hold"}" ]; then echo $PPID > "{tmp_path / "caller.tmp"}"\n'
        f'mv "{tmp_path / "caller.tmp"}" "{tmp_path / "caller"}"; sleep 60; fi;;\n'
        '"mkdir agents/bad") exit 1;; esac',
    )

    def prompted(prompt):
        raise AssertionError("prompted for the vault's password")

    monkeypatch.setattr(getpass, "getpass", prompted)
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/nonexistent")
    monkeypatch.chdir(project)
    yield argv
    assert not (tmp_path / "impostor").exists(), "a tool on PATH ran"
    # An agent cannot be seen by conftest's leak check, which reads environments that it makes unreadable
    left = agents(tmp_path)
    for pid in left:
        os.kill(pid, signal.SIGKILL)
    assert not left, "an agent outlived its row"


def given(tmp_path, value=SHAPED):
    """`value` as the fake tools' value of each entry they know, from now on."""
    (tmp_path / "value").write_text(value)


def ended(call):
    """What `call()` returned or raised, in a thread the row waits 20 seconds for, so a call that hangs fails
    the row then, not at the suite's timeout."""
    done = []

    def run():
        try:
            done.append(call())
        except Exception as error:
            done.append(error)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(20)
    assert done, "the call still runs after 20 seconds"
    return done[0]


def configure(project, backend, prefix="agents/app/"):
    """`[secrets]` in project.toml: the backend and the agent prefix."""
    toml = project / "project.toml"
    text = re.sub(r'(?m)^agent_prefix = ".*"$', f'agent_prefix = "{prefix}"', toml.read_text())
    toml.write_text(re.sub(r'(?m)^backend = "(keepassxc|secret-service)"$', f'backend = "{backend}"', text))


def located(project, folder):
    """`[secrets] secret_tool` and `keepassxc_cli` in project.toml: the tools in `folder`, or none set."""
    toml = project / "project.toml"
    text = re.sub(r"(?m)^(secret_tool|keepassxc_cli) = .*\n", "", toml.read_text())
    keys = {"secret_tool": "secret-tool", "keepassxc_cli": "keepassxc-cli"} if folder else {}
    lines = "".join(f"{key} = {json.dumps(str(folder / tool))}\n" for key, tool in keys.items())
    toml.write_text(text.replace("[secrets]\n", f"[secrets]\n{lines}"))


def logged(project):
    return b"".join(path.read_bytes() for path in eventread.log_files(project))


def kinds(project):
    return [json.loads(line) for line in logged(project).splitlines() if line]


def agents(tmp_path):
    """The row's live agents, by the tmp_path in their argv (OWNER's), their leaders aside."""
    listed = subprocess.run(["ps", "-A", "-ww", "-o", "pid=,command="], capture_output=True, check=True)
    rows = (line.split(None, 1) for line in listed.stdout.decode(errors="replace").splitlines())
    shown = [row for row in rows if len(row) == 2 and str(tmp_path) in row[1] and "TIOCSCTTY" not in row[1]]
    return [int(pid) for pid, _ in shown if process.start_time(int(pid)) is not None]


def refused_on(monkeypatch, call, path, code):
    """os.`call` refused with `code` for `path`, or for any argument where `path` is None, as no row makes a
    read-only file system, another user's folder, a sandbox's rule or an I/O error without root; every other
    call as it is."""
    real = getattr(os, call)

    def refused(target, *args, **flags):
        if path is None or str(target) == str(path):
            raise OSError(code, os.strerror(code), *(() if path is None else (str(target),)))
        return real(target, *args, **flags)

    monkeypatch.setattr(os, call, refused)


READ_ONLY = (
    ": its file system is read-only here, as a Codex lane's sandbox makes it; run this where it can be "
    "written, as at the owner's own terminal"
)


def keyfile(project, data=b"key"):
    """The machine's key file at its path, where an old vault's is."""
    key = project / "local" / "keys" / "agents.keyx"
    key.parent.mkdir(exist_ok=True)
    key.write_bytes(data)
    return key


DEAD = (  # what `keepassxc.unmade` says of the vault's folder, a link to nothing
    "{} is a link to nothing, so steward cannot tell whether the project has a vault; restore what it "
    "links to"
)


def secret_events(project):
    return [event for event in kinds(project) if event["kind"].startswith("secret.")]


def revealed(project, entry="agents/app/api", *, tty_in=True, tty_out=True):
    """`steward secret show <entry> --reveal` with stdin and stdout each a pseudo-terminal or not: its exit
    status, what it showed on the terminal or stdout, and its stderr."""
    master, slave = os.openpty()
    pipes = {
        "stdin": slave if tty_in else subprocess.DEVNULL,
        "stdout": slave if tty_out else subprocess.PIPE,
        "stderr": subprocess.PIPE,
    }
    command = [CHECKOUT / "bin" / "steward", "secret", "show", entry, "--reveal"]
    try:
        with subprocess.Popen(command, cwd=project, env=os.environ, **pipes) as child:
            out, err = child.communicate(timeout=TIMEOUT)
        shown = out or b""
        while select.select([master], [], [], 0)[0] and (chunk := os.read(master, 4096)):
            shown += chunk
    finally:
        os.close(slave)  # only now: macOS drops what a terminal holds unread once its last user closes it
        os.close(master)
    return child.returncode, shown, err.decode()


def scanned(project):
    """doctor's `secret.scan` lines, each its status and detail."""
    report = doctor.diagnose(None, dict(os.environ), project)
    return [
        (check["status"], check["detail"]) for check in report["checks"] if check["name"] == "secret.scan"
    ]
