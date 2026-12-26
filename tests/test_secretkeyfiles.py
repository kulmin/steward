"""`steward secret drop-key-files` (`secretkeyfiles.drop`): the key file off every vault of the machine by a
checked copy, a new password only once it was typed back, and each vault it cannot change left as it was."""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys

import pytest
import secretfixtures
from helpers import CHECKOUT, soon, steward
from secretagentfixtures import nowhere, os_keyring, terminal, unlocked
from secretfixtures import ALONE, PASSWORD, SEEN, configure, keyfile, owned
from systemfixtures import write_script

from steward import project as registry
from steward import secretkeyfiles

# The fixture of secret's tests
vault = secretfixtures.vault

XML = (
    "<KeePassFile><Meta><MasterKeyChanged>{}</MasterKeyChanged>{}</Meta>"
    "<Root>{}<Value>{}</Value></Root></KeePassFile>"
)
# keepassxc-cli as far as `drop` uses it, on vaults that hold, after KDBX's header, the hash of the password
# that opens them, whether they need the key file too, what they hold and how often their key was changed. As
# the real one, its export is indented and has custom data in any order, here another once changed, dated by
# the moment it is read, and no element for it where there is none, as in `Meta` here until a save's stamp;
# and its dry-run merge tells what an export does not show (`unseen`, an attachment's content) by a warning
# alone, on stderr only where Qt is told so. A row's `during` runs first, for each call.
TOOL = r"""#!@python -IS
import hashlib, json, os, sys, time
during = "@row/during.py"
if os.path.exists(during):
    exec(open(during).read())
command, args = sys.argv[1], sys.argv[2:]
lines = sys.stdin.buffer.read().split(b"\n")
flags = [arg for arg in args if arg in ("--unset-key-file", "-p", "--dry-run")]
keys = {arg: args[at + 1] for at, arg in enumerate(args) if arg in ("-k", "--key-file-from")}
paths = [arg for arg in args if arg.endswith(".kdbx")]
def opened(path, password, key):
    held = json.loads(open(path, "rb").read()[12:])
    if hashlib.sha256(password).hexdigest() != held["password"] or held["keyed"] != bool(key):
        sys.exit(1)
    return held
held = opened(paths[0], lines[0], keys.get("-k"))
if command == "export":
    def data(*names):
        item = "\n <Item><Key>{}</Key><Value>{}</Value><LastModificationTime>{}</LastModificationTime></Item>"
        now = time.time_ns()
        items = "".join(item.format(name, now if name == "_LAST_MODIFIED" else "", now) for name in names)
        return "<CustomData>" + items + "\n  </CustomData>" if names else ""
    stamp, own = data(*["_LAST_MODIFIED"][: held["changes"]]), ["own", "other", "_LAST_MODIFIED"]
    print("@xml".format(held["changes"], stamp, data(*own[:: -1 if held["changes"] else 1]), held["holds"]))
if command == "db-edit":
    assert "--unset-key-file" in flags
    held.update(keyed=False, changes=held["changes"] + 1)
    if "-p" in flags:
        assert lines[1] == lines[2]
        held["password"] = hashlib.sha256(lines[1]).hexdigest()
    held.update(globals().get("lost", {}))
    open(paths[0], "wb").write(bytes.fromhex("@header") + json.dumps(held).encode())
if command == "edit":  # reads the vault, then saves it once another is there, or after a while
    before = open(paths[0], "rb").read()
    open("@row/opened", "w").close()
    by = time.monotonic() + 2
    while time.monotonic() < by and open(paths[0], "rb").read() == before:
        time.sleep(0.01)
    open(paths[0], "wb").write(before[:12] + json.dumps({**held, "holds": lines[1].decode()}).encode())
if command == "merge":
    assert "--dry-run" in flags
    other = opened(paths[1], lines[1], keys.get("--key-file-from"))
    if other["unseen"] != held["unseen"] and os.environ.get("QT_FORCE_STDERR_LOGGING"):
        print("Entry of api[1] contains conflicting changes", file=sys.stderr)
"""


def holding(holds, keyed=True, password=PASSWORD):
    """A vault's bytes, as TOOL reads them."""
    known = {"password": hashlib.sha256(password.encode()).hexdigest(), "keyed": keyed, "holds": holds}
    return ALONE + json.dumps({**known, "changes": 0, "unseen": "file"}).encode()


@pytest.fixture
def old(vault, project, tmp_path, fake_bin, monkeypatch):
    """The project's vault, an old one that TOOL opens with its key file, and a `ps` that lists the KeePassXC
    app while the file `app` is there."""
    configure(project, "keepassxc")
    tool, names = TOOL, {"@python": sys.executable, "@row": tmp_path, "@xml": XML, "@header": ALONE.hex()}
    for name, value in names.items():
        tool = tool.replace(name, str(value))
    (tmp_path / "trusted" / "keepassxc-cli").write_text(tool)
    listed = (
        f'case "$*" in "-A -o uid=,comm=") [ ! -e "{tmp_path / "app"}" ] || echo "{os.getuid()} KeePassXC";;'
    )
    write_script(fake_bin / "ps", f'{listed} *) exec "{shutil.which("ps", path=os.defpath)}" "$@";; esac')
    monkeypatch.setenv("TERM", "xterm")
    kdbx = project / "vault" / "agents.kdbx"
    kdbx.write_bytes(holding("first"))
    keyfile(project)
    return kdbx


def second(project, content):
    """Another project of this machine, `other`, with `content` as its vault."""
    root = project.parent / "other"
    (root / "vault").mkdir(parents=True)
    shutil.copy(project / "project.toml", root)
    keyfile_folder = root / "local" / "keys"
    keyfile_folder.mkdir(parents=True)
    (keyfile_folder / "agents.keyx").write_bytes(b"key")
    (root / "vault" / "agents.kdbx").write_bytes(content)
    registry.register(root, os.environ)
    return root / "vault" / "agents.kdbx"


def held(kdbx):
    """What the vault at `kdbx` holds, as TOOL reads it."""
    return json.loads(kdbx.read_bytes()[12:])


def originals(kdbx):
    return [path.read_bytes() for path in (kdbx.parents[1] / "local" / "keys").glob("agents.2*.kdbx")]


def dropping(project, tmp_path, **settings):
    return terminal(project, tmp_path, "secret", "drop-key-files", **settings)


def test_each_vault_of_the_machine_is_changed_or_left_as_it_was_and_a_rerun_does_what_is_left(
    old, project, tmp_path
):
    # Started in one project, it changes the other's vault too. One whose password is typed wrong stays as it
    # was, says why and leaves the next to go on; the rerun finds the first done. The key files stay.
    other, first = second(project, holding("second")), old.read_bytes()
    with dropping(project, tmp_path) as session:
        session.type("not-" + PASSWORD, f"Password for {old}".encode())
        session.type(PASSWORD, f"Password for {other}".encode())
        session.type("", f"to keep the present one, for {other}".encode())
        status, out, err = session.done()
    assert (status, err) == (1, "") and out.startswith(f"vaults on this machine: 2\n  {old}\n  {other}\n")
    assert f"  {old}: stays as it was: the password typed does not open it\n" in out
    assert f"  {other}: done: its password alone opens it; the original is at {other.parents[1]}" in out
    assert old.read_bytes() == first and not originals(old)
    assert not held(other)["keyed"] and originals(other) == [holding("second")]
    with dropping(project, tmp_path) as session:
        session.type(PASSWORD, f"Password for {old}".encode())
        session.type("", f"to keep the present one, for {old}".encode())
        session.type(PASSWORD, f"Password for {other}".encode())
        status, out, err = session.done()
    assert (status, err) == (0, "") and f"  {other}: done already: its password alone opens it\n" in out
    assert not held(old)["keyed"] and originals(old) == [first] and len(originals(other)) == 1
    assert all((kdbx.parents[1] / "local" / "keys" / "agents.keyx").exists() for kdbx in (old, other))
    nowhere(tmp_path, out)


def made_password(session):
    """The password steward shows on the terminal, which its own screen holds and nothing after it."""
    session.asked(b"press Enter to hide it")
    return re.findall(rb"\n    ((?:[a-z2-9]{5}-){4}[a-z2-9]{5})\r", session.shown)[-1].decode()


def off_screen(shown):
    """What the terminal keeps of `shown` once the screen that shows a password is left."""
    return re.sub(rb"\x1b\[\?1049h.*?\x1b\[\?1049l", b"", shown, flags=re.DOTALL)


def test_a_new_password_is_used_once_typed_back_and_the_keyring_and_the_running_agent_then_hold_it(
    old, project, tmp_path
):
    # The present password comes from the OS keyring, with no prompt. The new one is shown on the terminal's
    # other screen alone, again after one that differs, and reaches no file, output or argv. A command that
    # needs the vault then goes through the agent, which was started anew with it.
    system = str(os_keyring(project, tmp_path, "stored"))
    with unlocked(project, tmp_path, system=system) as (_, before):
        with dropping(project, tmp_path, system=system) as session:
            session.type("y", b"to keep the present one, for ")
            new = made_password(session)
            session.type("", b"press Enter to hide it")
            session.type(PASSWORD, b"from where you saved it, for ")
            first, session.shown = session.shown, b""  # so the second showing's prompts are waited for
            assert made_password(session) == new
            session.type("", b"press Enter to hide it")
            session.type(new, b"That was not it, so it was shown again. Paste or type it from where")
            status, out, err = session.done()
            shown = first + session.shown
            agents = secretfixtures.agents(tmp_path)
            assert (status, err) == (0, "") and len(agents) == 1 and agents != [before[0]]
            assert steward("secret", "lock", cwd=project).returncode == 0
        assert new.encode() in shown and new.encode() not in off_screen(shown)
    assert (
        "its new password alone opens it" in out and "steward secret lock && steward secret remember" in out
    )
    assert held(old)["password"] == hashlib.sha256(new.encode()).hexdigest() and not held(old)["keyed"]
    kept = (tmp_path / "keyring" / "stored").read_text()
    octal = "".join(f"\\{byte:03o}" for byte in new.encode())
    assert kept == (new.encode().hex() if sys.platform == "darwin" else octal)
    nowhere(tmp_path, out)
    assert not [path for path in tmp_path.rglob("*") if path.is_file() and new.encode() in path.read_bytes()]


@pytest.mark.parametrize(
    "case",
    [
        "never typed back",
        "content lost",
        "blank lost",
        "attachment lost",
        "lost as the second turned",
        "app open",
        "app opened late",
        "changed late",
    ],
)
def test_a_vault_that_cannot_be_changed_safely_stays_as_it_was(old, project, tmp_path, case):
    # A new password the owner did not type back is never used; a copy that lost something, one only the
    # tool's own compare shows included, is never placed; nor is one while the KeePassXC app may have the
    # vault open, or over a version another put there after the compare. No copy is left behind.
    if case == "blank lost":  # a value of white space alone is content too
        old.write_bytes(holding(" "))
    first = old.read_bytes()
    if "lost" in case:
        lost = {"holds": ""} if case in ("content lost", "blank lost") else {"unseen": ""}
        during = f"lost = {lost}\n"
        if case == "lost as the second turned":  # the vault's own merge with itself warns, though only once
            during += (
                f"turned = {str(tmp_path / 'turned')!r}\n"
                "if 'merge' in sys.argv and not os.path.exists(turned):\n"
                "    open(turned, 'w')\n"
                "    print('Entry of api[1] contains conflicting changes', file=sys.stderr)\n"
            )
        (tmp_path / "during.py").write_text(during)
    if case == "app open":
        (tmp_path / "app").touch()
    if case == "app opened late":
        (tmp_path / "during.py").write_text(f"if 'merge' in sys.argv: open({str(tmp_path / 'app')!r}, 'w')")
    if case == "changed late":
        first = holding("theirs")
        during = f"if 'merge' in sys.argv: open({str(old)!r}, 'wb').write({first!r})"
        (tmp_path / "during.py").write_text(during)
    with dropping(project, tmp_path) as session:
        session.type(PASSWORD)
        session.type("y" if case == "never typed back" else "", b"to keep the present one, for ")
        if case == "never typed back":
            session.type("", b"press Enter to hide it")
            session.type("", b"from where you saved it, for ")
        if case == "app open":
            session.type("", b"quit the app, then press Enter")
        status, out, err = session.done()
    app = "the KeePassXC app still runs and may have it open; quit it and run this again"
    lost = "the changed copy does not hold exactly what the vault does now; run this again"
    why = {
        "never typed back": "refused: the new password was not typed back, so it is not used",
        "app open": app,
        "app opened late": app,
        "changed late": secretkeyfiles.MEANWHILE,
    }.get(case, lost)
    assert (status, err) == (1, "") and f"  {old}: stays as it was: {why}\n" in out
    assert old.read_bytes() == first and not originals(old)


@pytest.mark.parametrize("lost", [False, True], ids=["changed", "left as it was"])
def test_a_write_of_the_agent_never_crosses_the_exchange(old, project, tmp_path, lost):
    # The agent is in the middle of a lane's `secret set`, whose keepassxc-cli read the vault before the
    # change and saves it after: the command waits for it and then changes what it wrote. The agent runs again
    # afterwards, also where the vault stayed as it was. Its lock is held meanwhile, so none starts.
    lock = project / "local" / "secret" / "agent.lock"
    looked = f"""
import fcntl
if "merge" in sys.argv:
    try:
        fcntl.flock(open({str(lock)!r}), fcntl.LOCK_EX | fcntl.LOCK_NB)
        open({str(tmp_path / "free")!r}, "w")
    except BlockingIOError:
        pass
"""
    (tmp_path / "during.py").write_text(looked + ("lost = {'unseen': ''}" if lost else ""))
    with unlocked(project, tmp_path) as (_, before), dropping(project, tmp_path) as session:
        session.type(PASSWORD)
        session.asked(b"to keep the present one, for ")
        command = [CHECKOUT / "bin" / "steward", "secret", "set", "agents/app/api"]
        with subprocess.Popen(command, cwd=project, stdin=subprocess.PIPE, stderr=subprocess.PIPE) as write:
            write.stdin.write(b"written\n")
            write.stdin.close()
            soon((tmp_path / "opened").exists, "the write's read of the vault")
            session.type("", b"to keep the present one, for ")
            status, _, err = session.done()
            assert (write.wait(), write.stderr.read()) == (0, b"")
        [pid] = secretfixtures.agents(tmp_path)
        assert pid != before[0] and steward("secret", "lock", cwd=project).returncode == 0
    assert (status, err) == (int(lost), "") and held(old)["holds"] == "written"
    assert held(old)["keyed"] == lost and len(originals(old)) == (not lost)
    assert not (tmp_path / "free").exists(), "the vault's lock was free during the compare"


def test_the_line_for_another_machine_is_one_a_shell_reads(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert secretkeyfiles._from_home(tmp_path / "client app") == "~/'client app'"
    assert secretkeyfiles._from_home(tmp_path.parent / "client app") == f"'{tmp_path.parent}/client app'"


def test_a_version_that_lands_in_the_last_moment_is_put_back(old, project, monkeypatch):
    # No look can rule out a sync's rename right before the exchange: the version that comes out of it goes
    # back to its place, and the copy goes.
    exchange, typed = secretkeyfiles._exchange, iter([PASSWORD, ""])
    theirs = [holding("theirs")]

    def late(one, other):
        if theirs:
            other.write_bytes(theirs.pop())
        exchange(one, other)

    monkeypatch.setattr(secretkeyfiles, "_exchange", late)
    monkeypatch.setattr(secretkeyfiles.secretowner, "_typed", lambda *_: next(typed))
    with pytest.raises(secretkeyfiles.Refusal, match="changed meanwhile"):
        secretkeyfiles._dropped(project, dict(os.environ), [])
    assert old.read_bytes() == holding("theirs") and not originals(old)


@pytest.mark.parametrize("moment", ["db-edit", "merge"])
def test_a_kill_leaves_a_vault_its_password_opens_and_a_rerun_changes_it(old, project, tmp_path, moment):
    # A SIGKILL while the copy is changed or compared: the vault was not touched yet, and a rerun does it all.
    first = old.read_bytes()
    kill = f"import sys\nif sys.argv[1] == {moment!r}: os.kill(os.getppid(), 9)\n"
    (tmp_path / "during.py").write_text(kill)
    for status in (-9, 0):
        with dropping(project, tmp_path) as session:
            session.type(PASSWORD)
            session.type("", b"to keep the present one, for ")
            assert str(session.done()[0]) == str(status)
        assert status == 0 or old.read_bytes() == first
        (tmp_path / "during.py").unlink(missing_ok=True)
    assert not held(old)["keyed"] and first in originals(old)


@pytest.mark.parametrize("marker", ["CLAUDECODE", None])
def test_it_refuses_outside_the_owner_s_own_terminal(old, project, tmp_path, monkeypatch, marker):
    if marker:
        monkeypatch.setenv(marker, "1")
    command, first = "steward secret drop-key-files", old.read_bytes()
    refusal = owned(command, SEEN, marker) if marker else owned(command, "stdin is no terminal")
    with dropping(project, tmp_path, tty=bool(marker), prompt=False) as session:
        assert session.done() == (1, "", f"{command}: {refusal}\n")
    assert old.read_bytes() == first
